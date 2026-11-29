"""pack_state: the Agent State that carries Skills and an inject_dir to all five adapters (T89, T88).

The configurations, Skills, States and inject_dirs here are fixtures built in a temporary
directory.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest
import yaml

from harness_adapters.common import pack_state
from harness_adapters.common.inject import (
    READER_NOTE_TEXT,
    check_agent_state,
    combine_notes,
    stage_injection,
)

FIXTURE_CONFIG = {
    "version": 1,
    "system_prompt": "fixture system prompt",
    "max_turns": -1,
    "model": {"max_tokens": 32000, "thinking_level": "medium", "timeoutMs": 600000},
    "compaction": {"max_context_length": 100000, "max_session_turns": -1, "mode": "summarize"},
    "memory": {"enabled": True, "prompt": "fixture"},
    "hooks": {"enabled": True, "fixture": True},
    "vault": {"enabled": True, "prompt": "fixture"},
    "skills": {"enabled": True, "prompt": "fixture"},
    "tools": {"builtin": [], "mcpServers": []},
}
STATE_NOTE = "The fixture State's own reader note. (fixture note)\n"
INJECT_NOTE = "Method notes for the fixture: write a marker first. (fixture note)\n"


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "penguin-default-config-fixture.json"
    path.write_text(json.dumps(FIXTURE_CONFIG))
    return path


def _exported_skill(tmp_path: Path, name: str = "skill") -> Path:
    root = tmp_path / "trial-fixture" / name
    (root / "scripts").mkdir(parents=True)
    (root / "SKILL.md").write_text("# Packing fixture polyominoes\n\nSteps. (fixture)\n")
    (root / "scripts" / "gen.py").write_text("print('fixture')\n")
    return root


def _inject(tmp_path: Path) -> Path:
    root = tmp_path / "inject-fixture"
    (root / "skills" / "method-skill").mkdir(parents=True)
    (root / "AGENTS.md").write_text(INJECT_NOTE)
    (root / "skills" / "method-skill" / "SKILL.md").write_text(
        "---\nname: method-skill\ndescription: fixture\n---\n# method fixture\n")
    return root


def _base_state(tmp_path: Path) -> Path:
    config = dict(FIXTURE_CONFIG, model={"thinking_level": "max"}, memory={"enabled": False},
                  hooks={"enabled": False})
    files = {
        "system_config.yaml": yaml.safe_dump(config).encode(),
        "AGENTS.md": STATE_NOTE.encode(),
        "skills/state-skill/SKILL.md": b"---\nname: state-skill\ndescription: fixture\n---\n",
        "tools/fixture_tool.json": b"{}\n",
    }
    path = tmp_path / "base-state-fixture.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for member, data in files.items():
            info = tarfile.TarInfo("./" + member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def _members(path: Path) -> dict[str, bytes]:
    with tarfile.open(path, "r:*") as tar:
        return {m.name.removeprefix("./"): tar.extractfile(m).read()
                for m in tar.getmembers() if m.isfile()}


def _run(tmp_path: Path, *args: str) -> tuple[int, Path]:
    out = tmp_path / "out" / "state-fixture.tar.gz"
    return pack_state.main([*args, "--thinking", "max", "--out", str(out)]), out


def test_exported_skill_becomes_a_state_every_adapter_takes(tmp_path: Path, capsys) -> None:
    code, out = _run(tmp_path, "--base-config", str(_config(tmp_path)),
                     "--skill", str(_exported_skill(tmp_path)))
    assert code == 0
    state = check_agent_state(out, "max")
    files = _members(out)
    assert files["AGENTS.md"].decode() == READER_NOTE_TEXT
    assert files["skills/exported-skill/SKILL.md"].decode().startswith(
        "---\nname: exported-skill\ndescription: Packing fixture polyominoes\n---\n\n# Packing")
    assert files["skills/exported-skill/scripts/gen.py"] == b"print('fixture')\n"
    config = yaml.safe_load(files["system_config.yaml"])
    assert (config["model"]["thinking_level"], config["memory"]["enabled"], config["hooks"]) == (
        "max", False, {"enabled": False})
    summary = json.loads(capsys.readouterr().out)
    assert summary["sha256"] == state.sha256
    assert summary["skills_added"] == [{"skill_name": "exported-skill", "front_matter_added": True,
                                        "files": 2}]


def test_inject_dir_gives_penguin_the_text_the_other_adapters_install(tmp_path: Path) -> None:
    base = _base_state(tmp_path)
    inject = _inject(tmp_path)
    code, out = _run(tmp_path, "--base-state", str(base), "--inject-dir", str(inject))
    assert code == 0
    files = _members(out)
    work = tmp_path / "work"
    work.mkdir()
    staged = stage_injection(skill_dir=None, inject_dir=inject, agent_state_tar=base,
                             thinking="max", workdir=work)
    assert files["AGENTS.md"].decode() == staged.reader_note == combine_notes(STATE_NOTE, INJECT_NOTE)
    assert sorted(p for p in files if p.startswith("skills/")) == [
        "skills/method-skill/SKILL.md", "skills/state-skill/SKILL.md"]
    assert files["tools/fixture_tool.json"] == b"{}\n"
    assert check_agent_state(out, "max").reader_note == staged.reader_note


def test_inject_dir_alone_on_the_default_config(tmp_path: Path) -> None:
    code, out = _run(tmp_path, "--base-config", str(_config(tmp_path)),
                     "--inject-dir", str(_inject(tmp_path)))
    assert code == 0
    assert _members(out)["AGENTS.md"].decode() == INJECT_NOTE


def test_a_state_with_no_note_and_no_skill_has_no_agents_md(tmp_path: Path) -> None:
    code, out = _run(tmp_path, "--base-config", str(_config(tmp_path)))
    assert code == 0
    assert "AGENTS.md" not in _members(out)


def test_both_bases_are_refused(tmp_path: Path) -> None:
    code, out = _run(tmp_path, "--base-config", str(_config(tmp_path)),
                     "--base-state", str(_base_state(tmp_path)))
    assert code == 2 and not out.exists()


def test_an_existing_out_is_never_overwritten(tmp_path: Path) -> None:
    out = tmp_path / "out" / "state-fixture.tar.gz"
    out.parent.mkdir()
    out.write_bytes(b"fixture")
    code, _ = _run(tmp_path, "--base-config", str(_config(tmp_path)))
    assert code == 2 and out.read_bytes() == b"fixture"


def test_two_skills_with_one_name_are_refused(tmp_path: Path) -> None:
    inject = _inject(tmp_path)
    code, out = _run(tmp_path, "--base-config", str(_config(tmp_path)),
                     "--skill", str(inject / "skills" / "method-skill"), "--inject-dir", str(inject))
    assert code == 2 and not out.exists()


def test_front_matter_without_a_description_is_refused(tmp_path: Path) -> None:
    skill = _exported_skill(tmp_path)
    (skill / "SKILL.md").write_text("---\nname: fixture\n---\n# fixture\n")
    code, out = _run(tmp_path, "--base-config", str(_config(tmp_path)), "--skill", str(skill))
    assert code == 2 and not out.exists()


def test_a_base_state_with_another_thinking_level_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "low-fixture.tar.gz"
    code = pack_state.main(["--base-state", str(_base_state(tmp_path)), "--thinking", "low",
                            "--out", str(out)])
    assert code == 2 and not out.exists()
