"""Scrub API keys out of a log directory after a run (SPEC 5.3 step 8).

Every regular file under the directory gets two passes:
- the literal values of the keys the adapter used, replaced wherever they occur, in text and
  binary files alike;
- the patterns of ``tools/monitor/scan_secrets.py`` (copied below; a unit test checks that the
  two lists are identical), line by line, in the files that scanner reads as text: those with
  no NUL byte in their first 4 KB.

Each hit becomes ``[REDACTED]``, the marker that Harbor's own end-of-trial scrub and the
existing PenguinAgent write. For the "key assignment" pattern only the value is replaced, so
``api_key = [REDACTED]`` still shows which field held a key. A directory scrubbed here passes
``scan_secrets.py`` run with the same keys in ``--env-keys``. The scanner lets placeholder-like
matches through (for example ones containing ``example``); the scrubber replaces them too,
since a log is not documentation.

Call it only when nothing is writing to the directory any more (the harness has exited). A
file that changes while it is being scrubbed can lose the new content. A file swapped for a
symbolic link after it was checked is refused rather than followed, but a parent directory
swapped the same way is not caught.

Not covered: keys that were encoded (base64, URL-encoded) or compressed before being written,
keys split across lines, pattern-shaped keys inside binary files, and keys in file names.
Replacing a key inside a binary file changes the file's length, so a structured format such
as SQLite may no longer open; the key is gone either way. Each file is read into memory
whole. Symbolic links are never followed and files with more than one hard link are not
rewritten, so apart from the swapped parent directory above nothing outside the directory is
changed; both are listed in the report, as are files and directories that cannot be read or
written back. Nothing here prints or returns a key.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

REDACTED = "[REDACTED]"
# scan_secrets.py ignores --env-keys values shorter than this; a real key is never that short.
MIN_SECRET_LENGTH = 8
# scan_secrets.py reads a file as text when its first 4096 bytes contain no NUL.
TEXT_SNIFF_BYTES = 4096

# Copied from tools/monitor/scan_secrets.py; tests/test_scrub.py checks that they are equal.
PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("anthropic-style key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai/deepseek-style key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    ("google api key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    # The model gateway's keys. Without this a machine that does not hold the key (no literal
    # to compare with) could not see one in a file.
    ("gateway-style key", re.compile(r"\bep_[A-Za-z0-9_\-]{30,}")),
    (
        "key assignment",
        re.compile(
            r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token)\b"
            r"\s*[:=]\s*['\"]?([A-Za-z0-9_\-\.]{24,})"
        ),
    ),
    ("bearer header", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9_\-\.]{24,}")),
]
# The group to replace for each pattern; 0 is the whole match.
_REPLACED_GROUP = {"key assignment": 2}


@dataclass
class ScrubReport:
    """What `scrub_dir` did. Paths are relative to the scrubbed directory; the hit counts
    cover the files that were written back."""

    files_scanned: int = 0
    files_changed: int = 0
    literal_hits: int = 0
    pattern_hits: dict[str, int] = field(default_factory=dict)
    symlinks: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when every file could be read and, if needed, written back."""
        return not self.failed


def scrub_bytes(data: bytes, secrets: Iterable[str] = ()) -> tuple[bytes, int, dict[str, int]]:
    """Return (scrubbed data, literal hits, pattern hits by name) for one file's content."""
    return _scrub(data, _needles(secrets))


def scrub_dir(root: str | Path, secrets: Iterable[str] = ()) -> ScrubReport:
    """Scrub every regular file under root in place and report what was done."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise NotADirectoryError(f"{root}: not a directory")
    needles = _needles(secrets)
    report = ScrubReport()

    def walk_error(exc: OSError) -> None:
        where = _relative(root, exc.filename) if exc.filename else "."
        report.failed.append(f"{where}: cannot list ({exc.strerror})")

    # followlinks=False (the default): a symlinked directory is listed, never entered.
    for dirpath, dirnames, filenames in os.walk(root, onerror=walk_error):
        dirnames.sort()
        for name in dirnames:
            if (Path(dirpath) / name).is_symlink():
                report.symlinks.append(_relative(root, Path(dirpath) / name))
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = _relative(root, path)
            if path.is_symlink():
                report.symlinks.append(rel)
                continue
            if not path.is_file():
                continue
            report.files_scanned += 1
            try:
                data, links = _read_regular_file(path)
            except OSError as exc:
                report.failed.append(f"{rel}: cannot read ({exc.strerror})")
                continue
            scrubbed, literal_hits, pattern_hits = _scrub(data, needles)
            if scrubbed == data:
                continue
            if links > 1:
                # Rewriting it would change the other names too, which may be outside root.
                report.failed.append(f"{rel}: has {links} hard links; not rewritten")
                continue
            try:
                _write_back(path, scrubbed)
            except OSError as exc:
                report.failed.append(f"{rel}: cannot write ({exc.strerror})")
                continue
            report.files_changed += 1
            report.literal_hits += literal_hits
            for pattern_name, count in pattern_hits.items():
                report.pattern_hits[pattern_name] = report.pattern_hits.get(pattern_name, 0) + count
    return report


def _read_regular_file(path: Path) -> tuple[bytes, int]:
    """Return (content, hard link count). O_NOFOLLOW: a symlink put here since the check fails."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError(0, "no longer a regular file")
        return handle.read(), info.st_nlink


def _write_back(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def secret_problem(secret: str) -> str | None:
    """Say why `secret` cannot be scrubbed reliably, or return None when it can.

    This is the only definition of the rule. `models.read_api_key` applies it when the key is
    read, so a key that `scrub_dir` would refuse after the run is refused before it. The
    reason never contains the value.
    """
    if len(secret) < MIN_SECRET_LENGTH:
        return f"has fewer than {MIN_SECRET_LENGTH} characters"
    # A trailing newline would take the log's own line break with it.
    if secret != secret.strip() or not secret.isprintable():
        return "starts or ends with whitespace or holds a non-printable character"
    return None


def _needles(secrets: Iterable[str]) -> list[bytes]:
    if isinstance(secrets, (str, bytes)):
        raise TypeError("secrets must be a collection of strings, not one string")
    values: set[bytes] = set()
    for secret in secrets:
        if not isinstance(secret, str):
            raise TypeError("secrets must contain strings only")
        problem = secret_problem(secret)
        if problem is not None:
            raise ValueError(f"a secret {problem}")
        values.add(secret.encode("utf-8"))
    # Longest first, so a key that contains another key is replaced whole; ties in a fixed order.
    return sorted(values, key=lambda value: (-len(value), value))


def _scrub(data: bytes, needles: list[bytes]) -> tuple[bytes, int, dict[str, int]]:
    literal_hits = 0
    for needle in needles:
        count = data.count(needle)
        if count:
            data = data.replace(needle, REDACTED.encode("ascii"))
            literal_hits += count
    pattern_hits: dict[str, int] = {}
    # Sniff after the literal pass, on the bytes the scanner will later read: replacing an
    # 8-character key with the 10-character marker can push a NUL out of the first 4 KB.
    if b"\0" in data[:TEXT_SNIFF_BYTES]:
        return data, literal_hits, pattern_hits
    # surrogateescape keeps invalid UTF-8 bytes intact on the way back. Like the "replace"
    # decoding the scanner uses, it turns them into characters that are neither word
    # characters nor whitespace, so the patterns match the same places.
    text = data.decode("utf-8", errors="surrogateescape")
    # Line by line, as the scanner reads; splitlines(keepends=True) loses nothing on the join.
    lines = [_scrub_line(line, pattern_hits) for line in text.splitlines(keepends=True)]
    if not pattern_hits:
        return data, literal_hits, pattern_hits
    return "".join(lines).encode("utf-8", errors="surrogateescape"), literal_hits, pattern_hits


def _scrub_line(line: str, hits: dict[str, int]) -> str:
    # Repeat until nothing matches. This ends: every match is longer than the marker that
    # replaces it, so each replacement shortens the line.
    changed = True
    while changed:
        changed = False
        for name, pattern in PATTERNS:
            group = _REPLACED_GROUP.get(name, 0)
            line, count = pattern.subn(lambda match: _replace(match, group), line)
            if count:
                hits[name] = hits.get(name, 0) + count
                changed = True
    return line


def _replace(match: re.Match[str], group: int) -> str:
    whole = match.group(0)
    start = match.start(group) - match.start(0)
    end = match.end(group) - match.start(0)
    return whole[:start] + REDACTED + whole[end:]


def _relative(root: Path, path: str | os.PathLike[str]) -> str:
    try:
        return Path(path).relative_to(root).as_posix()
    except ValueError:
        return str(path)
