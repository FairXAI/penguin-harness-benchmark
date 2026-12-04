"""Tests for harness_adapters.penguin (FrontierPenguin).

Nothing here starts a container or calls a model. PenguinAgent's own methods that need
the host's PenguinHarness configuration or a container (``_host_model``, ``run``) are
replaced by fixtures; the files PenguinAgent reads after a run are fixtures shaped after
its parser (agents/penguin_agent/agent.py:345-379 and 758-824), not real CLI output.
"""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from pathlib import Path

import pytest
import yaml
from harbor.models.agent.context import AgentContext, ModelUsage

from harness_adapters.common.inject import AgentStateError
from harness_adapters.common.meta import META_FIELDS, SOFT_STOP_MARGIN_SEC, sha256_text
from harness_adapters.common.options import FrontierOptions
from harness_adapters.common.usage import USAGE_FIELDS
from harness_adapters.penguin import (
    HELPER_PUT_FIXED,
    HELPER_PUT_LINE,
    HELPER_RETRY_FIXED,
    HELPER_RETRY_LINE,
    PENGUIN_ABORT_WAIT_SEC,
    FrontierPenguin,
    FrontierPenguinOptions,
    entry_protocol,
    patched_helper,
)
from penguin_agent.agent import CLEANUP_MARGIN_SEC, PenguinAgent, PenguinOptions

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE_MODELS = FIXTURES / "models_fixture.yaml"
MODEL = "fixture-provider/fixture-model-a"
# Stands in for the key; long enough for read_api_key, never a real credential.
FIXTURE_KEY = "fixture-key-0123456789abcdef"
FIXTURE_BUNDLE_SHA = "a" * 64


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    monkeypatch.setenv("FIXTURE_API_KEY", FIXTURE_KEY)
    models = yaml.safe_load(FIXTURE_MODELS.read_text(encoding="utf-8"))
    models["profiles"]["fixture-openai"]["max_output_tokens"] = 64000
    models_file = tmp_path / "models-fixture.yaml"
    models_file.write_text(yaml.safe_dump(models, sort_keys=False), encoding="utf-8")
    bundle = tmp_path / "bundle-fixture.tar.gz"
    bundle.write_bytes(b"fixture")
    task = tmp_path / "task-fixture"
    task.mkdir()
    (task / "task.toml").write_text("[agent]\ntimeout_sec = 2700.0\n", encoding="utf-8")
    trial = tmp_path / "trial-fixture"
    (trial / "agent").mkdir(parents=True)
    (trial / "config.json").write_text(json.dumps({"task": {"path": str(task)}, "agent": {}}),
                                       encoding="utf-8")
    return {"models": models_file, "bundle": bundle, "trial": trial, "tmp": tmp_path}


def _kwargs(host: dict[str, Path], **extra) -> dict:
    kwargs = {
        "models_file": str(host["models"]),
        "model_profile": "fixture-openai",
        "install_bundle": str(host["bundle"]),
        "harness_version": "0.2.20",
    }
    kwargs.update(extra)
    return kwargs


def _agent(host: dict[str, Path], model: str = MODEL, **extra) -> FrontierPenguin:
    return FrontierPenguin(logs_dir=host["trial"] / "agent", model_name=model, **_kwargs(host, **extra))


def _entry(**changes) -> dict:
    entry = {
        "provider": "fixture-provider",
        "model_id": "fixture-model-a",
        "base_url": "https://fixture.invalid/openai/v1",
        "client_type": "openai-chat",
        "api_key": FIXTURE_KEY,
    }
    entry.update(changes)
    return {key: value for key, value in entry.items() if value is not None}


@pytest.fixture
def host_entry(monkeypatch: pytest.MonkeyPatch):
    """Replace PenguinAgent's read of the host configuration with a fixture entry."""
    holder = {"entry": _entry()}

    def fake(self):
        return dict(holder["entry"]), {"host_config": "providers", "base_url": "model",
                                       "client_type": "model", "api_key": "model"}

    monkeypatch.setattr(PenguinAgent, "_host_model", fake)
    return holder


# -- options --------------------------------------------------------------------------------


def test_options_combine_shared_and_penguin_fields() -> None:
    fields = set(FrontierPenguinOptions.model_fields)
    assert set(FrontierOptions.model_fields) <= fields
    assert set(PenguinOptions.model_fields) <= fields
    # The shared definitions win where both classes have the field.
    for name in ("time_budget_note", "install_bundle", "agent_state_tar", "thinking",
                 "host_penguin_home", "host_project_id"):
        assert (FrontierPenguinOptions.model_fields[name].description
                == FrontierOptions.model_fields[name].description)
    assert FrontierPenguinOptions.model_fields["install_bundle"].is_required()


def test_fixed_options_and_version(host) -> None:
    opts = FrontierPenguin.parse_options(_kwargs(host))
    assert (opts.run_timeout, opts.max_turns, opts.abort_wait_sec) == ("task", -1, PENGUIN_ABORT_WAIT_SEC)
    assert opts.penguin_version == "0.2.20"
    assert PENGUIN_ABORT_WAIT_SEC + CLEANUP_MARGIN_SEC == SOFT_STOP_MARGIN_SEC
    # Explicitly giving the fixed values is fine.
    FrontierPenguin.parse_options(_kwargs(host, run_timeout="task", max_turns="-1",
                                          penguin_version="0.2.20", version="0.2.20"))


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"run_timeout": "25m"}, "run_timeout must be task"),
        ({"run_timeout": "unlimited"}, "run_timeout must be task"),
        ({"max_turns": "50"}, "max_turns must be -1"),
        ({"abort_wait_sec": "30"}, "abort_wait_sec must stay 90"),
        ({"penguin_version": "0.2.13"}, "penguin_version must equal harness_version"),
        ({"version": "0.2.13"}, "version must equal harness_version"),
        ({"prompt_template_path": "/fixture/template.j2"}, "prompt_template_path and config are not allowed"),
        ({"config": "{}"}, "prompt_template_path and config are not allowed"),
    ],
)
def test_options_that_break_fairness_are_refused(host, extra: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        FrontierPenguin.parse_options(_kwargs(host, **extra))


@pytest.mark.parametrize("name", ["skill_dir", "inject_dir"])
def test_skill_dir_and_inject_dir_are_refused_for_now(host, name: str) -> None:
    folder = host["tmp"] / f"{name}-fixture"
    folder.mkdir()
    with pytest.raises(ValueError, match="pack them into an agent_state_tar"):
        FrontierPenguin.parse_options(_kwargs(host, **{name: str(folder)}))


def test_unmapped_thinking_level_is_refused(host) -> None:
    # low remains unmapped; high and max are supported.
    with pytest.raises(Exception, match="penguin"):
        _agent(host, thinking="low")


# -- before the install --------------------------------------------------------------------


def test_check_run_inputs_takes_the_profile_cap(host) -> None:
    agent = _agent(host)
    agent.check_run_inputs()
    assert agent._max_output_tokens == 64000
    # 2700 s task timeout - 210 s margin, the same as PenguinAgent's run_timeout=task.
    assert agent.run_timeout_sec() == 2490


def test_option_cap_wins_over_the_profile(host) -> None:
    agent = _agent(host, max_output_tokens="1000")
    agent.check_run_inputs()
    assert agent._max_output_tokens == 1000


def test_no_cap_anywhere_is_refused(host) -> None:
    agent = _agent(host, model_profile="fixture.anthropic_2", model="fixture-provider/fixture-model-b")
    with pytest.raises(ValueError, match="no output-token cap"):
        agent.check_run_inputs()


def test_model_must_match_the_profile(host) -> None:
    agent = _agent(host, model="fixture-provider/fixture-model-b")
    with pytest.raises(ValueError, match="-m must be fixture-provider/fixture-model-a"):
        agent.check_run_inputs()


def test_task_without_timeout_is_refused(host) -> None:
    task_toml = Path(json.loads((host["trial"] / "config.json").read_text())["task"]["path"]) / "task.toml"
    task_toml.write_text("[agent]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sets no agent timeout"):
        _agent(host).check_run_inputs()


# -- the host entry ------------------------------------------------------------------------


def test_host_entry_gets_the_cap_and_its_protocol(host, host_entry) -> None:
    agent = _agent(host)
    agent.check_run_inputs()
    entry, _ = agent._host_model()
    assert entry["max_tokens"] == 64000
    assert agent._protocol == "openai-chat"


def test_host_entry_is_read_only_after_the_checks(host, host_entry) -> None:
    with pytest.raises(RuntimeError, match="check_run_inputs"):
        _agent(host)._host_model()


def test_host_entry_with_another_key_is_refused_without_printing_keys(host, host_entry) -> None:
    other = "fixture-other-key-9876543210"
    host_entry["entry"] = _entry(api_key=other)
    agent = _agent(host)
    agent.check_run_inputs()
    with pytest.raises(ValueError) as err:
        agent._host_model()
    message = str(err.value)
    assert "does not use the key in $FIXTURE_API_KEY" in message
    assert other not in message and FIXTURE_KEY not in message


def test_host_entry_without_key_is_refused(host, host_entry) -> None:
    host_entry["entry"] = _entry(api_key=None)
    agent = _agent(host)
    agent.check_run_inputs()
    with pytest.raises(ValueError, match="does not use the key"):
        agent._host_model()


def test_unset_key_variable_is_refused(host, host_entry, monkeypatch) -> None:
    monkeypatch.delenv("FIXTURE_API_KEY")
    agent = _agent(host)
    agent.check_run_inputs()
    with pytest.raises(ValueError, match="FIXTURE_API_KEY"):
        agent._host_model()


def test_entry_protocol() -> None:
    from harness_adapters.common.models import load_models

    models = load_models(FIXTURE_MODELS)
    openai, anthropic = models.profile("fixture-openai"), models.profile("fixture.anthropic_2")
    assert entry_protocol(_entry(), openai) == "openai-chat"
    assert entry_protocol(_entry(base_url="https://fixture.invalid/openai/v1/"), openai) == "openai-chat"
    assert entry_protocol(_entry(client_type="openai-responses"), openai) == "openai-responses"
    assert entry_protocol(_entry(base_url="https://fixture.invalid/anthropic"), anthropic) == "anthropic-messages"
    with pytest.raises(ValueError, match=r"host elsewhere.invalid\) is neither"):
        entry_protocol(_entry(base_url="https://elsewhere.invalid/v1"), openai)
    with pytest.raises(ValueError, match="has no base_url"):
        entry_protocol(_entry(base_url=None), openai)
    # The profile has no anthropic_base_url, so an Anthropic URL is not one of its URLs.
    with pytest.raises(ValueError, match="is neither"):
        entry_protocol(_entry(base_url="https://fixture.invalid/anthropic"), openai)


# -- the Agent State -----------------------------------------------------------------------


def _state_tar(tmp_path: Path, thinking: str = "high", **memory) -> Path:
    config = {"model": {"thinking_level": thinking}, "memory": {"enabled": False, **memory},
              "hooks": {"enabled": False}}
    path = tmp_path / "state-fixture.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name, data in (("./system_config.yaml", yaml.safe_dump(config).encode()),
                           ("./AGENTS.md", b"fixture note\n")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def test_agent_state_is_checked_before_the_install(host) -> None:
    bad = _state_tar(host["tmp"], enabled=True)
    with pytest.raises(AgentStateError, match="memory.enabled must be false"):
        _agent(host, agent_state_tar=str(bad)).check_run_inputs()


# -- the run and its outputs ---------------------------------------------------------------


def _run(agent: FrontierPenguin, monkeypatch: pytest.MonkeyPatch, instruction: str) -> dict:
    seen = {}

    async def fake_run(self, instruction, environment, context):
        seen["instruction"] = instruction
        seen["note"] = self.options.time_budget_note

    monkeypatch.setattr(PenguinAgent, "run", fake_run)
    asyncio.run(agent.run(instruction, None, AgentContext()))
    return seen


def _write_penguin_logs(logs: Path, status: str = "completed") -> None:
    # Shapes PenguinAgent.populate_context_post_run reads (agent.py:758-824); fixture values.
    (logs / "penguin-run.json").write_text(json.dumps({"sessionId": "fixture", "status": "completed",
                                                       "text": "done"}))
    (logs / "penguin-outcome.json").write_text(json.dumps({
        "exit_code": 0, "status": status, "timed_out": False, "server_ready": True,
        "started_at_ms": 1000, "finished_at_ms": 61000}))
    group = {"cacheRead": 400_000, "cacheWrite": 600_000, "output": 200_000, "requests": 12,
             "cost": 5.0, "hasUncosted": False}
    (logs / "penguin-cost-by-session.json").write_text(json.dumps({"groups": [group]}))
    (logs / "penguin-cost-by-model.json").write_text(json.dumps(
        {"groups": [{**group, "provider": "fixture-provider", "key": "fixture-model-a"}]}))


def _prepared(host, host_entry, monkeypatch, **extra) -> FrontierPenguin:
    agent = _agent(host, **extra)
    agent.check_run_inputs()
    agent._host_model()
    agent._bundle_sha256 = FIXTURE_BUNDLE_SHA  # set by PenguinAgent's bundle install
    return agent


def test_note_is_rendered_before_the_parent_adds_it(host, host_entry, monkeypatch) -> None:
    agent = _prepared(host, host_entry, monkeypatch)
    seen = _run(agent, monkeypatch, "Solve problem fixture.\n")
    # 2490 s of work = 41 whole minutes (D-17).
    assert seen == {"instruction": "Solve problem fixture.\n",
                    "note": "You have 41 minutes of wall-clock time for this task."}


@pytest.mark.parametrize("thinking", [None, "max"])
def test_outputs_after_a_run(host, host_entry, monkeypatch, thinking) -> None:
    level = thinking or "high"
    state = _state_tar(host["tmp"], thinking=level)
    extra = {} if thinking is None else {"thinking": thinking}
    agent = _prepared(host, host_entry, monkeypatch, agent_state_tar=str(state), **extra)
    _run(agent, monkeypatch, "Solve problem fixture.\n")
    logs = host["trial"] / "agent"
    _write_penguin_logs(logs)
    context = AgentContext()
    agent.populate_context_post_run(context)

    usage = json.loads((logs / "usage.json").read_text())
    assert tuple(usage) == USAGE_FIELDS
    assert (usage["n_input_tokens"], usage["n_cache_read_tokens"], usage["n_cache_write_tokens"],
            usage["n_output_tokens"], usage["n_requests"]) == (1_000_000, 400_000, None, 200_000, 12)
    # fixture-openai prices (input 10, cache_read 1, output 100 USD per million):
    # 600,000 x 10 + 400,000 x 1 + 200,000 x 100 = 6.0 + 0.4 + 20.0 = 26.4 USD.
    assert usage["cost_usd_recomputed"] == pytest.approx(26.4)
    assert usage["harness_reported_cost_usd"] == 5.0
    assert usage["parse_warnings"] == []

    assert context.cost_usd == pytest.approx(26.4)
    assert context.model_usage == {MODEL: ModelUsage(n_input_tokens=1_000_000, n_cache_tokens=400_000,
                                                     n_output_tokens=200_000, cost_usd=context.cost_usd)}
    assert context.metadata["status"] == "completed" and context.metadata["requests"] == 12
    assert context.metadata["infra_error"] is None
    assert context.metadata["harness_meta"] == "written"

    meta = json.loads((logs / "harness_meta.json").read_text())
    assert tuple(meta) == META_FIELDS
    assert meta["harness"] == "penguin" and meta["harness_version"] == "0.2.20"
    assert meta["install_bundle_sha256"] == FIXTURE_BUNDLE_SHA
    assert meta["model_profile"] == "fixture-openai" and meta["protocol"] == "openai-chat"
    assert meta["base_url_host"] == "fixture.invalid"
    assert meta["thinking_level"] == level and meta["thinking_native"] == {"thinking": level}
    assert meta["max_output_tokens"] == 64000 and meta["run_timeout_sec"] == 2490
    assert meta["instruction_sha256"] == sha256_text("Solve problem fixture.\n")
    assert meta["time_budget_note_sha256"] == sha256_text(
        "You have 41 minutes of wall-clock time for this task.")
    assert (meta["turn_cap"], meta["auto_approve"], meta["tools_disabled"], meta["mcp_servers"]) == (
        None, True, [], [])
    assert meta["injected"]["agent_state_tar_sha256"] == agent._state.sha256
    assert meta["injected"]["reader_note_sha256"] == sha256_text("fixture note\n")
    assert meta["injected"]["agent_state_not_applied"] == []


@pytest.mark.parametrize("status", ["server_failed", "config_failed"])
def test_infra_failures_are_marked(host, host_entry, monkeypatch, status: str) -> None:
    agent = _prepared(host, host_entry, monkeypatch)
    _run(agent, monkeypatch, "fixture\n")
    _write_penguin_logs(host["trial"] / "agent", status=status)
    context = AgentContext()
    agent.populate_context_post_run(context)
    assert context.metadata["infra_error"] == f"penguin run did not reach the model ({status})"


def test_missing_cost_file_gives_nulls_not_zeros(host, host_entry, monkeypatch) -> None:
    agent = _prepared(host, host_entry, monkeypatch)
    _run(agent, monkeypatch, "fixture\n")
    logs = host["trial"] / "agent"
    _write_penguin_logs(logs)
    (logs / "penguin-cost-by-session.json").unlink()
    (logs / "penguin-cost-by-model.json").unlink()
    context = AgentContext()
    agent.populate_context_post_run(context)
    usage = json.loads((logs / "usage.json").read_text())
    assert usage["n_input_tokens"] is None and usage["cost_usd_recomputed"] is None
    assert usage["parse_warnings"][0].startswith("penguin-cost-by-session.json missing")
    assert context.model_usage is None and context.cost_usd is None


@pytest.mark.parametrize("field, bad", [("output", None), ("cacheWrite", "many"), ("requests", True)])
def test_missing_session_field_gives_null_not_zero(host, host_entry, monkeypatch, field, bad) -> None:
    agent = _prepared(host, host_entry, monkeypatch)
    _run(agent, monkeypatch, "fixture\n")
    logs = host["trial"] / "agent"
    _write_penguin_logs(logs)
    group = json.loads((logs / "penguin-cost-by-session.json").read_text())["groups"][0]
    broken = {k: v for k, v in group.items() if k != field}
    if bad is not None:
        broken[field] = bad
    (logs / "penguin-cost-by-session.json").write_text(json.dumps({"groups": [group, broken]}))
    context = AgentContext()
    agent.populate_context_post_run(context)
    usage = json.loads((logs / "usage.json").read_text())
    expected = {
        "output": (2_000_000, 800_000, None, 24),
        "cacheWrite": (None, 800_000, 400_000, 24),
        "requests": (2_000_000, 800_000, 400_000, None),
    }[field]
    got = (usage["n_input_tokens"], usage["n_cache_read_tokens"], usage["n_output_tokens"],
           usage["n_requests"])
    assert got == expected
    assert usage["parse_warnings"][0] == (
        f"penguin-cost-by-session.json: {field} missing or not a number in a session group; "
        "written as null")
    assert context.metadata["requests"] == expected[3]
    if field == "requests":
        assert len(usage["parse_warnings"]) == 1 and usage["cost_usd_recomputed"] is not None
    else:
        # usage.py adds its own line when a null count leaves the cost unknown.
        assert usage["parse_warnings"][1].startswith("cost not recomputed")
        assert context.model_usage is None and usage["cost_usd_recomputed"] is None


def test_trial_is_scrubbed_by_pattern_after_the_run(host, host_entry, monkeypatch) -> None:
    agent = _prepared(host, host_entry, monkeypatch)
    _run(agent, monkeypatch, "fixture\n")
    logs = host["trial"] / "agent"
    _write_penguin_logs(logs)
    # Built at run time so this file itself holds no key-shaped text.
    shaped = "sk-" + "fixture" * 4
    (logs / "penguin-server.log").write_text(f"request failed with key {shaped}\n")
    (host["trial"] / "verifier-fixture.txt").write_text(f"Authorization: Bearer {shaped}\n")
    context = AgentContext()
    agent.populate_context_post_run(context)
    assert shaped not in (logs / "penguin-server.log").read_text()
    assert shaped not in (host["trial"] / "verifier-fixture.txt").read_text()
    report = context.metadata["log_scrub"]
    assert report["ok"] is True and report["failed"] == []
    assert report["files_changed"] == 2 and sum(report["pattern_hits"].values()) >= 2


def test_other_model_keys_are_reported(host, host_entry, monkeypatch) -> None:
    agent = _prepared(host, host_entry, monkeypatch)
    _run(agent, monkeypatch, "fixture\n")
    logs = host["trial"] / "agent"
    _write_penguin_logs(logs)
    group = json.loads((logs / "penguin-cost-by-model.json").read_text())["groups"][0]
    (logs / "penguin-cost-by-model.json").write_text(json.dumps(
        {"groups": [group, {**group, "key": "fixture-vision-model"}]}))
    context = AgentContext()
    agent.populate_context_post_run(context)
    usage = json.loads((logs / "usage.json").read_text())
    assert usage["parse_warnings"] == [
        "penguin cost --by model lists 2 model key(s), not just -m; all tokens are counted under -m"]
    assert list(context.model_usage) == [MODEL]


def test_no_meta_when_the_run_never_started(host, host_entry, monkeypatch) -> None:
    agent = _prepared(host, host_entry, monkeypatch)
    context = AgentContext()
    agent.populate_context_post_run(context)
    assert context.metadata["harness_meta"] == "not written: the run did not start"
    assert not (host["trial"] / "agent" / "harness_meta.json").exists()
    assert (host["trial"] / "agent" / "usage.json").exists()


# -- the helper copy (T63a) ----------------------------------------------------------------


def test_patched_helper_retries_the_starting_503_and_changes_nothing_else() -> None:
    source = Path(__file__).resolve().parents[2] / "penguin_agent" / "helper.mjs"
    text = source.read_text(encoding="utf-8")
    fixed = patched_helper(source)
    assert fixed.count(HELPER_RETRY_FIXED) == 1
    assert fixed.count(HELPER_PUT_FIXED) == 1
    assert HELPER_RETRY_LINE not in fixed
    restored = fixed.replace(HELPER_RETRY_FIXED, HELPER_RETRY_LINE)
    assert restored.replace(HELPER_PUT_FIXED, HELPER_PUT_LINE) == text
    assert patched_helper() == fixed


def test_patched_helper_refuses_a_changed_helper(tmp_path: Path) -> None:
    changed = tmp_path / "helper-fixture.mjs"
    changed.write_text("// fixture helper without the retry line\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="expects each of its max_turns retry lines"):
        patched_helper(changed)


def test_install_uploads_the_patched_helper_after_the_parent(host, host_entry, monkeypatch) -> None:
    agent = _agent(host)
    calls: list[tuple] = []

    async def parent_install(self, environment) -> None:
        calls.append(("parent",))

    async def exec_as_root(self, environment, command, **kwargs):
        calls.append(("root", command))

    class UploadFixture:
        async def upload_file(self, source, target) -> None:
            calls.append(("upload", target, Path(source).read_text(encoding="utf-8")))

    monkeypatch.setattr(PenguinAgent, "install", parent_install)
    monkeypatch.setattr(FrontierPenguin, "exec_as_root", exec_as_root)
    asyncio.run(agent.install(UploadFixture()))
    assert [c[0] for c in calls] == ["parent", "upload", "root"]
    assert calls[1][1] == "/opt/penguin-bench/helper.mjs"
    assert HELPER_RETRY_FIXED in calls[1][2]
    assert calls[2][1] == "chmod 644 /opt/penguin-bench/helper.mjs"
