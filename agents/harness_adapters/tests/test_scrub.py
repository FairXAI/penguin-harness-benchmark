"""Tests for harness_adapters.common.scrub (removing keys from a log directory).

Two tests run the workspace's secret scanner, which lives outside this repository: by default
at ~/frontiercs/tools/monitor/scan_secrets.py, or wherever FRONTIERCS_SCAN_SECRETS points.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness_adapters.common.models import ModelsConfigError, load_models, read_api_key
from harness_adapters.common.scrub import (
    MIN_SECRET_LENGTH,
    PATTERNS,
    REDACTED,
    TEXT_SNIFF_BYTES,
    _read_regular_file,
    _write_back,
    scrub_bytes,
    scrub_dir,
)

MODELS_FIXTURE = Path(__file__).parent / "fixtures" / "models_fixture.yaml"

SCANNER = Path(
    os.environ.get(
        "FRONTIERCS_SCAN_SECRETS", Path.home() / "frontiercs" / "tools" / "monitor" / "scan_secrets.py"
    )
)

# Stand-ins for credentials. FIXTURE_SECRET_LONG contains FIXTURE_SECRET on purpose.
FIXTURE_SECRET = "fixture-value-7f3a9c"
FIXTURE_SECRET_LONG = FIXTURE_SECRET + "-and-more"
# One sample per scanner pattern. Each is split in the source so that this file itself does
# not match the patterns: the pre-commit hook scans it.
SAMPLES = {
    "anthropic-style key": "sk-" + "ant-" + "Fixture0" * 3,
    "openai/deepseek-style key": "sk-" + "Fixture0" * 3,
    "google api key": "AIza" + ("Fixture0" * 5)[:35],
    "github token": "gh" + "p_" + "Fixture0" * 5,
    "slack token": "xox" + "b-" + "Fixture0" * 2,
    "gateway-style key": "ep" + "_" + "Fixture0" * 4,
    "key assignment": "api_key = " + "Fixture0" * 4,
    "bearer header": "Authorization: Bearer " + "Fixture0" * 4,
}
# What each sample line becomes.
SCRUBBED = {
    "anthropic-style key": REDACTED,
    "openai/deepseek-style key": REDACTED,
    "google api key": REDACTED,
    "github token": REDACTED,
    "slack token": REDACTED,
    "gateway-style key": REDACTED,
    "key assignment": "api_key = " + REDACTED,
    "bearer header": "Authorization: " + REDACTED,
}


def _scanner_path() -> Path:
    assert SCANNER.is_file(), (
        f"scan_secrets.py not found at {SCANNER}; set FRONTIERCS_SCAN_SECRETS to its path"
    )
    return SCANNER


def _run_scanner(
    path: Path, secrets: tuple[str, ...] = (FIXTURE_SECRET, FIXTURE_SECRET_LONG)
) -> subprocess.CompletedProcess[str]:
    # A minimal environment: the fixture values only, never the host's real keys.
    names = [f"FIXTURE_SCRUB_KEY_{index}" for index in range(len(secrets))]
    env = {"PATH": os.environ.get("PATH", ""), **dict(zip(names, secrets))}
    return subprocess.run(
        [sys.executable, "-I", str(_scanner_path()), str(path), "--env-keys", ",".join(names)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_patterns_are_the_scanners() -> None:
    spec = importlib.util.spec_from_file_location("scan_secrets_under_test", _scanner_path())
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ours = [(name, pattern.pattern, pattern.flags) for name, pattern in PATTERNS]
    theirs = [(name, pattern.pattern, pattern.flags) for name, pattern in module.PATTERNS]
    assert ours == theirs


def test_every_pattern_has_a_sample() -> None:
    assert sorted(SAMPLES) == sorted(name for name, _ in PATTERNS)
    for name, pattern in PATTERNS:
        assert pattern.search(SAMPLES[name]), name


def _log_tree(root: Path) -> None:
    (root / "nested" / "deeper").mkdir(parents=True)
    (root / "agent.log").write_text(
        "".join(f"{SAMPLES[name]} end\n" for name, _ in PATTERNS), encoding="utf-8"
    )
    (root / "nested" / "trajectory.json").write_text(
        f'{{"key": "{FIXTURE_SECRET_LONG}", "other": "{FIXTURE_SECRET}"}}\n', encoding="utf-8"
    )
    (root / "nested" / "deeper" / "raw.bin").write_bytes(
        b"\0\x01binary " + FIXTURE_SECRET.encode() + b" tail"
    )
    (root / "nested" / "latin1.txt").write_bytes(
        b"caf\xe9 " + FIXTURE_SECRET.encode() + b"\n" + SAMPLES["slack token"].encode() + b"\n"
    )
    (root / "clean.txt").write_text("nothing to see\n", encoding="utf-8")


def test_scrubbed_directory_passes_the_scanner(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    _log_tree(root)

    before = _run_scanner(root)
    assert before.returncode == 1, before.stdout + before.stderr
    for name, _ in PATTERNS:
        assert f": {name}: " in before.stdout, name
    assert "value of a key from the environment" in before.stdout

    report = scrub_dir(root, [FIXTURE_SECRET, FIXTURE_SECRET_LONG])
    assert report.ok

    after = _run_scanner(root)
    assert after.returncode == 0, after.stdout + after.stderr
    assert after.stdout.strip() == "OK: no secrets found"
    # The binary file is skipped by the scanner, so check the literal pass there directly.
    raw = (root / "nested" / "deeper" / "raw.bin").read_bytes()
    assert raw == b"\0\x01binary " + REDACTED.encode() + b" tail"


def test_report_counts(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    _log_tree(root)
    report = scrub_dir(root, [FIXTURE_SECRET, FIXTURE_SECRET_LONG])
    assert report.files_scanned == 5
    # agent.log, trajectory.json, raw.bin, latin1.txt; clean.txt is left alone.
    assert report.files_changed == 4
    # trajectory.json 2, raw.bin 1, latin1.txt 1.
    assert report.literal_hits == 4
    # The anthropic-style sample is replaced by its own pattern first, so the openai-style
    # pattern counts only its own sample; latin1.txt adds a second slack token.
    assert report.pattern_hits == {name: 1 for name, _ in PATTERNS} | {"slack token": 2}
    assert report.symlinks == []
    assert report.failed == []


def test_each_sample_line_is_scrubbed_as_expected() -> None:
    for name, _ in PATTERNS:
        data, literal_hits, pattern_hits = scrub_bytes(f"{SAMPLES[name]} end\n".encode())
        assert data.decode() == f"{SCRUBBED[name]} end\n", name
        assert literal_hits == 0
        assert pattern_hits == {name: 1}, name


def test_literal_values_longest_first() -> None:
    text = f"a {FIXTURE_SECRET_LONG} b {FIXTURE_SECRET} c"
    data, literal_hits, _ = scrub_bytes(text.encode(), [FIXTURE_SECRET, FIXTURE_SECRET_LONG])
    # Shortest first would leave "-and-more" behind.
    assert data.decode() == f"a {REDACTED} b {REDACTED} c"
    assert literal_hits == 2


def test_placeholder_like_matches_are_scrubbed_too() -> None:
    # The scanner lets "xxxx" through as a documentation placeholder; a log gets no pass.
    data, _, hits = scrub_bytes(("sk-" + "x" * 24 + "\n").encode())
    assert data.decode() == f"{REDACTED}\n"
    assert hits == {"openai/deepseek-style key": 1}


def test_invalid_utf8_bytes_are_kept() -> None:
    data = b"\xff\xfe " + FIXTURE_SECRET.encode() + b"\n\xc3(" + SAMPLES["slack token"].encode()
    scrubbed, literal_hits, hits = scrub_bytes(data, [FIXTURE_SECRET])
    assert scrubbed == b"\xff\xfe " + REDACTED.encode() + b"\n\xc3(" + REDACTED.encode()
    assert literal_hits == 1
    assert hits == {"slack token": 1}


def test_line_endings_are_kept() -> None:
    data = ("one\r\n" + SAMPLES["github token"] + "\r\ntwo\rthree\n").encode()
    scrubbed, _, _ = scrub_bytes(data)
    assert scrubbed == ("one\r\n" + REDACTED + "\r\ntwo\rthree\n").encode()


def test_binary_files_get_the_literal_pass_only() -> None:
    # The scanner does not read files with a NUL in their first 4 KB; the pattern pass skips
    # them the same way, since rewriting a binary format by pattern could break it.
    data = b"\0" + FIXTURE_SECRET.encode() + b" " + SAMPLES["github token"].encode()
    scrubbed, literal_hits, hits = scrub_bytes(data, [FIXTURE_SECRET])
    assert scrubbed == b"\0" + REDACTED.encode() + b" " + SAMPLES["github token"].encode()
    assert literal_hits == 1
    assert hits == {}


def test_nul_after_the_first_4096_bytes_is_still_text() -> None:
    data = b"a" * 4096 + b"\0 " + SAMPLES["github token"].encode()
    scrubbed, _, hits = scrub_bytes(data)
    assert scrubbed == b"a" * 4096 + b"\0 " + REDACTED.encode()
    assert hits == {"github token": 1}


def test_literal_pass_can_move_a_nul_out_of_the_sniff_window(tmp_path: Path) -> None:
    # An 8-character key becomes the 10-character marker, so a NUL at the last sniffed byte
    # moves 2 bytes later and the scanner then reads the file as text. The pattern pass
    # must decide on the bytes after the literal pass, or the token below would be left.
    short_secret = "fixture8"
    assert len(short_secret) == MIN_SECRET_LENGTH
    padding = b"a" * (TEXT_SNIFF_BYTES - 1 - len(short_secret))
    data = short_secret.encode() + padding + b"\0 " + SAMPLES["github token"].encode() + b"\n"
    assert data.index(b"\0") == TEXT_SNIFF_BYTES - 1

    scrubbed, literal_hits, hits = scrub_bytes(data, [short_secret])
    assert scrubbed == REDACTED.encode() + padding + b"\0 " + REDACTED.encode() + b"\n"
    assert scrubbed.index(b"\0") == TEXT_SNIFF_BYTES + 1
    assert literal_hits == 1 and hits == {"github token": 1}

    root = tmp_path / "logs"
    root.mkdir()
    (root / "agent.log").write_bytes(data)
    assert scrub_dir(root, [short_secret]).ok
    after = _run_scanner(root, (short_secret,))
    assert after.returncode == 0, after.stdout + after.stderr


def test_nul_at_the_last_sniffed_byte_means_binary() -> None:
    data = b"a" * (TEXT_SNIFF_BYTES - 1) + b"\0 " + SAMPLES["github token"].encode()
    scrubbed, _, hits = scrub_bytes(data)
    assert scrubbed == data
    assert hits == {}


def test_clean_files_are_not_rewritten(tmp_path: Path) -> None:
    path = tmp_path / "clean.txt"
    path.write_text("nothing to see\n", encoding="utf-8")
    mtime = path.stat().st_mtime_ns
    report = scrub_dir(tmp_path, [FIXTURE_SECRET])
    assert report.files_scanned == 1 and report.files_changed == 0
    assert path.stat().st_mtime_ns == mtime


def test_symlinks_are_listed_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text(FIXTURE_SECRET + "\n", encoding="utf-8")
    root = tmp_path / "logs"
    root.mkdir()
    (root / "file-link").symlink_to(outside / "secret.txt")
    (root / "dir-link").symlink_to(outside, target_is_directory=True)

    report = scrub_dir(root, [FIXTURE_SECRET])
    assert (outside / "secret.txt").read_text(encoding="utf-8") == FIXTURE_SECRET + "\n"
    assert sorted(report.symlinks) == ["dir-link", "file-link"]
    assert report.files_scanned == 0
    assert report.ok


def test_hard_linked_file_is_not_rewritten(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    inside = root / "shared.txt"
    inside.write_text(FIXTURE_SECRET + "\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    os.link(inside, outside)

    report = scrub_dir(root, [FIXTURE_SECRET])
    assert outside.read_text(encoding="utf-8") == FIXTURE_SECRET + "\n"
    assert report.failed == ["shared.txt: has 2 hard links; not rewritten"]
    assert report.files_changed == 0


def test_a_symlink_swapped_in_after_the_check_is_refused(tmp_path: Path) -> None:
    # scrub_dir checks for symlinks first; the read and the write refuse one that appears
    # in between instead of following it.
    target = tmp_path / "target.txt"
    target.write_text(FIXTURE_SECRET + "\n", encoding="utf-8")
    link = tmp_path / "swapped"
    link.symlink_to(target)
    with pytest.raises(OSError):
        _read_regular_file(link)
    with pytest.raises(OSError):
        _write_back(link, b"overwritten")
    assert target.read_text(encoding="utf-8") == FIXTURE_SECRET + "\n"


def test_unwritable_file_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "read-only.txt"
    path.write_text(FIXTURE_SECRET + "\n", encoding="utf-8")
    path.chmod(0o400)
    try:
        report = scrub_dir(tmp_path, [FIXTURE_SECRET])
    finally:
        path.chmod(0o600)
    assert not report.ok
    assert report.failed == ["read-only.txt: cannot write (Permission denied)"]
    assert report.files_changed == 0 and report.literal_hits == 0


def test_unreadable_directory_is_reported(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "inside.txt").write_text(FIXTURE_SECRET + "\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        report = scrub_dir(tmp_path, [FIXTURE_SECRET])
    finally:
        locked.chmod(0o700)
    assert report.failed == ["locked: cannot list (Permission denied)"]


@pytest.mark.parametrize("bad", ["short", "1234567"])
def test_short_secret_is_refused_without_echo(bad: str) -> None:
    assert len(bad) < MIN_SECRET_LENGTH
    with pytest.raises(ValueError) as err:
        scrub_bytes(b"data", [bad])
    assert bad not in str(err.value)


@pytest.mark.parametrize(
    "bad", [FIXTURE_SECRET + "\n", " " + FIXTURE_SECRET, FIXTURE_SECRET[:10] + "\x00" + "tail"]
)
def test_secret_with_whitespace_or_control_characters_is_refused_without_echo(bad: str) -> None:
    with pytest.raises(ValueError) as err:
        scrub_bytes(b"data", [bad])
    assert FIXTURE_SECRET[:10] not in str(err.value)


def test_equal_length_secrets_give_the_same_result_in_any_order() -> None:
    # The two overlap ("...gh12" / "gh12..."); only one of them can be replaced.
    first, second = "abcdefgh12", "gh12345678"
    data = b"x abcdefgh12345678 y"
    one = scrub_bytes(data, [first, second])
    other = scrub_bytes(data, [second, first])
    assert one == other
    assert one[0] == b"x " + REDACTED.encode() + b"345678 y"


def test_secrets_must_be_a_collection_of_strings() -> None:
    with pytest.raises(TypeError, match="not one string"):
        scrub_bytes(b"data", FIXTURE_SECRET)
    with pytest.raises(TypeError, match="strings only"):
        scrub_bytes(b"data", [FIXTURE_SECRET.encode()])


def test_secrets_are_checked_before_any_file_is_touched(tmp_path: Path) -> None:
    path = tmp_path / "agent.log"
    path.write_text(SAMPLES["github token"] + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        scrub_dir(tmp_path, ["short"])
    assert path.read_text(encoding="utf-8") == SAMPLES["github token"] + "\n"


def test_root_must_be_a_real_directory(tmp_path: Path) -> None:
    file_path = tmp_path / "a-file"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        scrub_dir(file_path)
    with pytest.raises(NotADirectoryError):
        scrub_dir(tmp_path / "absent")
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(NotADirectoryError):
        scrub_dir(link)


def test_no_secrets_still_runs_the_pattern_pass(tmp_path: Path) -> None:
    (tmp_path / "agent.log").write_text(SAMPLES["bearer header"] + "\n", encoding="utf-8")
    report = scrub_dir(tmp_path)
    assert report.pattern_hits == {"bearer header": 1}
    assert (tmp_path / "agent.log").read_text(encoding="utf-8") == SCRUBBED["bearer header"] + "\n"


@pytest.mark.parametrize(
    "value",
    [
        FIXTURE_SECRET,
        "fx-7f3a9c",  # exactly MIN_SECRET_LENGTH + 1
        "fx-7f3a9",  # exactly MIN_SECRET_LENGTH
        "fx-7f3a",  # one short
        "fixture value 7f3a",  # inner space is fine
        " " + FIXTURE_SECRET,
        FIXTURE_SECRET + "\n",
        "fx-7f3a\x07c9",
    ],
)
def test_read_api_key_and_scrub_accept_the_same_keys(value: str) -> None:
    profile = load_models(MODELS_FIXTURE).profile("fixture-openai")
    try:
        read_api_key(profile, {"FIXTURE_API_KEY": value})
        read_accepts = True
    except ModelsConfigError:
        read_accepts = False
    try:
        scrub_bytes(b"data", [value])
        scrub_accepts = True
    except ValueError:
        scrub_accepts = False
    assert read_accepts == scrub_accepts


def test_a_key_from_read_api_key_is_scrubbed_and_passes_the_scanner(tmp_path: Path) -> None:
    profile = load_models(MODELS_FIXTURE).profile("fixture-openai")
    key = read_api_key(profile, {"FIXTURE_API_KEY": FIXTURE_SECRET})
    logs = tmp_path / "fixture_logs"
    logs.mkdir()
    log = logs / "agent.log"
    log.write_text(f"request sent with {key}\n", encoding="utf-8")
    assert _run_scanner(logs, (key,)).returncode == 1
    report = scrub_dir(logs, [key])
    assert report.ok and report.files_changed == 1 and report.literal_hits == 1
    assert log.read_text(encoding="utf-8") == f"request sent with {REDACTED}\n"
    after = _run_scanner(logs, (key,))
    assert after.returncode == 0, after.stdout + after.stderr
    assert after.stdout.strip() == "OK: no secrets found"
