"""Tests for harness_adapters.common.meta: the soft stop (D-16), the note (D-17), harness_meta.json."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from penguin_agent.agent import CLEANUP_MARGIN_SEC, PenguinAgent, PenguinOptions

from harness_adapters.common import meta
from harness_adapters.common.meta import (
    DEFAULT_TIME_BUDGET_NOTE,
    INJECTED_FIELDS,
    META_FIELDS,
    SOFT_STOP_MARGIN_SEC,
    agent_timeout_from_config,
    build_meta,
    compose_instruction,
    effective_work_sec,
    harbor_agent_timeout_sec,
    render_time_budget_note,
    write_meta,
)
from harness_adapters.common.models import load_models

FIXTURE_MODELS = load_models(Path(__file__).parent / "fixtures" / "models_fixture.yaml")
OPENAI = FIXTURE_MODELS.profile("fixture-openai")
ANTHROPIC = FIXTURE_MODELS.profile("fixture.anthropic_2")
# sha256("abc") and sha256("") from FIPS 180-2 / common test vectors.
SHA_ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
SHA_EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
COMMIT = "0123456789abcdef0123456789abcdef01234567"


# -- Harbor's hard cap ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "task_timeout", "expected"),
    [
        ({}, 2700, 2700.0),
        ({"agent": {"override_timeout_sec": 600}}, 2700, 600.0),
        ({"agent": {"max_timeout_sec": 1000}}, 2700, 1000.0),
        ({"agent": {"override_timeout_sec": 600, "max_timeout_sec": 1000}}, 2700, 600.0),
        ({"agent_timeout_multiplier": 2.0, "timeout_multiplier": 3.0}, 100, 200.0),
        ({"timeout_multiplier": 3.0}, 100, 300.0),
        ({"agent_timeout_multiplier": None, "timeout_multiplier": 1.5}, 100, 150.0),
        ({}, None, None),
        ({"agent": {"override_timeout_sec": 0}}, 0, None),
    ],
)
def test_agent_timeout_follows_harbor(config, task_timeout, expected) -> None:
    assert agent_timeout_from_config(config, task_timeout) == expected


def _trial(tmp_path: Path, config: dict, task_toml: str | None) -> Path:
    task = tmp_path / "task-fixture"
    task.mkdir()
    if task_toml is not None:
        (task / "task.toml").write_text(task_toml, encoding="utf-8")
    trial = tmp_path / "trial-fixture"
    (trial / "agent").mkdir(parents=True)
    config = {"task": {"path": str(task)}, **config}
    (trial / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return trial


def test_reads_the_cap_from_config_and_task(tmp_path) -> None:
    trial = _trial(tmp_path, {"timeout_multiplier": 1.0}, "[agent]\ntimeout_sec = 2700.0\n")
    assert harbor_agent_timeout_sec(trial) == 2700.0


def test_override_does_not_need_the_task(tmp_path) -> None:
    trial = _trial(tmp_path, {"agent": {"override_timeout_sec": 900}}, None)
    assert harbor_agent_timeout_sec(trial) == 900.0


def test_unreadable_files_raise(tmp_path) -> None:
    trial = _trial(tmp_path, {}, None)
    with pytest.raises(ValueError, match="cannot read task.toml"):
        harbor_agent_timeout_sec(trial)
    with pytest.raises(ValueError, match="cannot read the trial's config.json"):
        harbor_agent_timeout_sec(tmp_path / "no-trial-fixture")


def _penguin_view(trial: Path) -> SimpleNamespace:
    """Just enough of a PenguinAgent to call its timeout methods on ``trial``."""
    default_wait = PenguinOptions.model_fields["abort_wait_sec"].default
    fake = SimpleNamespace(
        logs_dir=trial / "agent",
        options=SimpleNamespace(run_timeout="task", abort_wait_sec=default_wait),
    )
    fake._trial_config = lambda: PenguinAgent._trial_config(fake)
    fake._timeout_mode = lambda: PenguinAgent._timeout_mode(fake)
    fake.harbor_agent_timeout_sec = lambda: PenguinAgent.harbor_agent_timeout_sec(fake)
    return fake


def test_margin_is_penguin_agents_own() -> None:
    assert PenguinOptions.model_fields["abort_wait_sec"].default + CLEANUP_MARGIN_SEC == (
        SOFT_STOP_MARGIN_SEC
    )


@pytest.mark.parametrize(
    ("config", "task_toml"),
    [
        ({}, "[agent]\ntimeout_sec = 2700.0\n"),
        ({"agent_timeout_multiplier": 1.5}, "[agent]\ntimeout_sec = 2700.0\n"),
        ({"agent": {"max_timeout_sec": 1800}}, "[agent]\ntimeout_sec = 2700.0\n"),
        ({"agent": {"override_timeout_sec": 1234.7}}, None),
    ],
)
def test_same_soft_stop_as_penguin_agent_with_run_timeout_task(tmp_path, config, task_toml) -> None:
    trial = _trial(tmp_path, config, task_toml)
    penguin = _penguin_view(trial)
    cap = harbor_agent_timeout_sec(trial)
    assert cap == PenguinAgent.harbor_agent_timeout_sec(penguin)[0]
    assert effective_work_sec(cap) == PenguinAgent.run_timeout_sec(penguin)


# -- effective work time and the note ---------------------------------------------------------


@pytest.mark.parametrize(
    ("cap", "work"), [(2700, 2490), (2700.9, 2490), (270, 60), (4050.0, 3840)]
)
def test_effective_work_sec(cap, work) -> None:
    assert effective_work_sec(cap) == work


def test_effective_work_sec_needs_a_usable_cap() -> None:
    with pytest.raises(ValueError, match="no agent timeout"):
        effective_work_sec(None)
    with pytest.raises(ValueError, match="at least 60 s"):
        effective_work_sec(269)


@pytest.mark.parametrize(
    ("work", "text"),
    [
        (2490, "You have 41 minutes of wall-clock time for this task."),  # 2490 / 60 = 41.5
        (2460, "You have 41 minutes of wall-clock time for this task."),
        (59, "You have 0 minutes of wall-clock time for this task."),
    ],
)
def test_default_note_rounds_down(work, text) -> None:
    assert render_time_budget_note(DEFAULT_TIME_BUDGET_NOTE, work) == text


def test_custom_notes() -> None:
    assert render_time_budget_note("No number here.", 2490) == "No number here."
    assert render_time_budget_note("{{x}} {minutes}", 120) == "{x} 2"
    with pytest.raises(ValueError, match="only the placeholder"):
        render_time_budget_note("{hours} hours", 120)
    with pytest.raises(ValueError, match="work_sec"):
        render_time_budget_note(DEFAULT_TIME_BUDGET_NOTE, -1)


def test_compose_instruction_matches_penguin_agent() -> None:
    note, instruction = "  You have 41 minutes.\n", "# Task\nSolve it.\n"
    # PenguinAgent: f"{opts.time_budget_note.strip()}\n\n{instruction}" (agent.py:697-698).
    assert compose_instruction(note, instruction) == f"{note.strip()}\n\n{instruction}"
    assert compose_instruction(note, instruction) == "You have 41 minutes.\n\n# Task\nSolve it.\n"


# -- harness_meta.json ------------------------------------------------------------------------


def _meta(**override):
    kwargs = dict(
        harness="claude_code",
        harness_version="2.1.3",
        install_bundle_sha256=SHA_ABC,
        adapter_git_commit=COMMIT,
        profile=ANTHROPIC,
        protocol="anthropic-messages",
        thinking_level="max",
        thinking_native={"effort": "max"},
        max_output_tokens=64000,
        run_timeout_sec=2490,
        instruction="abc",
        time_budget_note=" abc \n",
        auto_approve=True,
        tools_disabled=["WebSearch", "WebFetch"],
        mcp_servers=[],
    )
    kwargs.update(override)
    return build_meta(**kwargs)


def test_meta_fields_and_values() -> None:
    record = _meta()
    assert tuple(record) == META_FIELDS
    assert tuple(record["injected"]) == INJECTED_FIELDS
    assert record["schema_version"] == 1
    assert record["model_profile"] == "fixture.anthropic_2"
    assert record["model_id"] == "fixture-model-b"
    assert record["base_url_host"] == "fixture.invalid"
    assert record["instruction_sha256"] == SHA_ABC
    # The note is hashed as placed before the instruction, i.e. stripped.
    assert record["time_budget_note_sha256"] == SHA_ABC
    assert record["turn_cap"] is None
    assert record["injected"] == {
        "skill_dir_sha256": None,
        "inject_dir_sha256": None,
        "agent_state_tar_sha256": None,
        "agent_state_not_applied": [],
        "reader_note_sha256": None,
    }


def test_base_url_host_follows_the_protocol() -> None:
    assert _meta(profile=OPENAI, protocol="openai-chat")["base_url_host"] == "fixture.invalid"
    with pytest.raises(ValueError, match="no anthropic_base_url"):
        _meta(profile=OPENAI)
    with pytest.raises(ValueError, match="protocol must be one of"):
        _meta(protocol="grpc")


def test_injected_record() -> None:
    record = _meta(injected={"skill_dir_sha256": SHA_EMPTY, "agent_state_not_applied": ["tools/"]})
    assert record["injected"]["skill_dir_sha256"] == SHA_EMPTY
    assert record["injected"]["agent_state_not_applied"] == ["tools/"]
    with pytest.raises(ValueError, match="unknown injected field"):
        _meta(injected={"skills": SHA_EMPTY})
    with pytest.raises(ValueError, match="reader_note_sha256 must be a lower-case hex sha256"):
        _meta(injected={"reader_note_sha256": "ABC"})


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"harness": "claude"}, "harness must be one of"),
        ({"harness_version": " "}, "harness_version must be a non-empty string"),
        ({"install_bundle_sha256": SHA_ABC.upper()}, "install_bundle_sha256 must be"),
        ({"install_bundle_sha256": None}, "install_bundle_sha256 must be"),
        ({"adapter_git_commit": "abc"}, "adapter_git_commit must be"),
        ({"thinking_level": ""}, "thinking_level must be"),
        ({"max_output_tokens": 0}, "max_output_tokens must be"),
        ({"run_timeout_sec": None}, "run_timeout_sec is required"),
        ({"run_timeout_sec": 2490.0}, "run_timeout_sec must be"),
        ({"turn_cap": True}, "turn_cap must be"),
        ({"time_budget_note": "  "}, "time_budget_note must be"),
    ],
)
def test_meta_refuses_bad_values(override, message) -> None:
    with pytest.raises(ValueError, match=message):
        _meta(**override)


@pytest.mark.parametrize(
    "override",
    [
        {"thinking_native": [("effort", "max")]},
        {"auto_approve": "yes"},
        {"tools_disabled": "WebSearch"},
        {"mcp_servers": [{"name": "x"}]},
        {"instruction": b"abc"},
    ],
)
def test_meta_refuses_bad_types(override) -> None:
    with pytest.raises(TypeError):
        _meta(**override)


def test_null_commit_and_output_cap_are_allowed() -> None:
    record = _meta(adapter_git_commit=None, max_output_tokens=None)
    assert record["adapter_git_commit"] is None
    assert record["max_output_tokens"] is None


def test_write_meta_round_trip(tmp_path) -> None:
    record = _meta()
    path = write_meta(tmp_path, record)
    assert path == tmp_path / "harness_meta.json"
    assert json.loads(path.read_text(encoding="utf-8")) == record


def test_write_meta_refuses_hand_made_records(tmp_path) -> None:
    record = _meta()
    record.pop("turn_cap")
    with pytest.raises(ValueError, match="must come from build_meta"):
        write_meta(tmp_path, record)


def test_write_meta_does_not_follow_a_symlink(tmp_path) -> None:
    outside = tmp_path / "outside-fixture.json"
    outside.write_text("untouched\n", encoding="utf-8")
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "harness_meta.json").symlink_to(outside)
    with pytest.raises(OSError):
        write_meta(logs, _meta())
    assert outside.read_text(encoding="utf-8") == "untouched\n"


def test_write_meta_does_not_block_on_a_fifo(tmp_path) -> None:
    fifo = tmp_path / "harness_meta.json"
    os.mkfifo(fifo)
    # No reader: opening for writing without blocking fails at once (ENXIO).
    with pytest.raises(OSError):
        write_meta(tmp_path, _meta())
    # With a reader the open succeeds, and the regular-file check refuses it.
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(OSError, match="not a regular file"):
            write_meta(tmp_path, _meta())
    finally:
        os.close(reader)


def test_adapter_git_commit() -> None:
    # The tests run inside the benchmark repository.
    assert meta.COMMIT_PATTERN.fullmatch(meta.adapter_git_commit())


def test_adapter_git_commit_without_git(monkeypatch) -> None:
    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", no_git)
    assert meta.adapter_git_commit() is None
