"""No models or containers: exercise option selection and emitted run commands."""
import asyncio
import importlib
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

selected_checkpoint = importlib.import_module("harness_adapters.frontiercs-extension.util.checkpoint").selected_checkpoint
checkpoint_signature = importlib.import_module("harness_adapters.frontiercs-extension.util.checkpoint").checkpoint_signature

ADAPTERS = [("codex", "FrontierCodex"), ("pi", "FrontierPi"),
            ("claude_code", "FrontierClaudeCode"), ("dsh", "FrontierDSH")]


def agent_for(module, cls, logs, **options):
    agent = object.__new__(getattr(importlib.import_module(module), cls))
    agent.logs_dir = logs
    agent.environment_logs_dir = PurePosixPath("/logs/agent")
    agent.options = SimpleNamespace(
        profile=SimpleNamespace(name="fixture", model_id="fixture", provider="deepseek",
                                openai_base_url="https://model.example/v1",
                                anthropic_base_url="https://model.example/anthropic",
                                google_base_url=None),
        thinking="max", harness_version="1.0.0",
        record_request_timing=False, preserve_sessions=False, resume_from_trial=None,
        retry_transport_errors=False,
    )
    for name, value in options.items():
        setattr(agent.options, name, value)
    agent._thinking_native = {"reasoning_effort": "max", "thinking": "xhigh", "reasoningEffort": "max"}
    agent._max_output_tokens = 1000
    agent._work_sec = 500
    agent._bundle_sha256 = "bundle"
    agent._injected = {}
    agent.frontier_upload_secret = AsyncMock(return_value="/run/key")
    agent.frontier_upload_instruction = AsyncMock(return_value="/run/prompt")
    agent.frontier_inject = AsyncMock()
    agent._upload_private = AsyncMock(side_effect=lambda env, folder, name, text: str(folder / name))
    agent.exec_as_agent = AsyncMock()
    agent.exec_as_root = AsyncMock()
    return agent


@pytest.mark.parametrize("module,cls", ADAPTERS)
@pytest.mark.parametrize("folder", ["ordinary", "aaa-results-task2", "aaa-results-task6"])
def test_no_options_preserves_original_run_for_any_results_path(tmp_path, module, cls, folder):
    original = agent_for(f"harness_adapters.{module}", cls, tmp_path / folder / "agent")
    extended = agent_for(f"harness_adapters.frontiercs-extension.{module}", cls, original.logs_dir)
    asyncio.run(original.run("any task", None, None))
    asyncio.run(extended.run("any task", None, None))
    assert extended.exec_as_agent.call_args_list == original.exec_as_agent.call_args_list
    assert extended._upload_private.call_args_list == original._upload_private.call_args_list


@pytest.mark.parametrize("module,cls", ADAPTERS)
def test_timing_is_enabled_by_option_for_any_endpoint(tmp_path, module, cls):
    agent = agent_for(f"harness_adapters.frontiercs-extension.{module}", cls, tmp_path / "agent",
                      record_request_timing=True)
    env = SimpleNamespace(exec=AsyncMock(return_value=SimpleNamespace(stdout="42123")))
    asyncio.run(agent.run("unrelated task", env, None))
    uploads = {call.args[2] for call in agent._upload_private.call_args_list}
    if module == "dsh":
        assert "dsh_request_timing.cjs" in uploads
        assert "NODE_OPTIONS" in agent.exec_as_agent.call_args.kwargs["env"]
    else:
        assert "latency.cjs" in uploads
        assert agent._timed_endpoint.startswith("http://127.0.0.1:42123/")


@pytest.mark.parametrize("module,cls", ADAPTERS)
def test_extensions_keep_gemini_proxy_path(tmp_path, module, cls):
    agent = agent_for(f"harness_adapters.frontiercs-extension.{module}", cls, tmp_path / "agent",
                      record_request_timing=True)
    agent.options.profile.openai_base_url = None
    agent.options.profile.anthropic_base_url = None
    agent.options.profile.google_base_url = "https://google.example/api"
    agent.frontier_upload_proxy = AsyncMock(return_value="/run/gemini_proxy.py")
    asyncio.run(agent.run("proxy task", None, None))
    assert agent.frontier_upload_proxy.await_count == 1
    assert "gemini_proxy.py" in agent.exec_as_agent.call_args.kwargs["command"]


def test_standard_imports_do_not_load_extensions():
    subprocess.run([sys.executable, "-c", """
import sys
from harness_adapters import dsh, pi, codex, claude_code, penguin, penguin_recorded
assert not any(n.startswith(('harness_adapters.frontiercs-extension',
                             'harness_adapters.frontiercs-common')) for n in sys.modules)
"""], check=True)


@pytest.mark.parametrize("folder", ["ordinary", "aaa-results-task2", "aaa-results-task6"])
def test_penguin_without_manifest_delegates_without_loading_measurement(tmp_path, monkeypatch, folder):
    module = importlib.import_module("harness_adapters.frontiercs-extension.penguin")
    runtime = importlib.import_module("harness_adapters.frontiercs-extension.util.runtime")
    agent = object.__new__(module.FrontierPenguin)
    agent.logs_dir = tmp_path / folder / "agent"
    agent.options = SimpleNamespace(frontiercs_measurement_manifest=None)
    native_run = AsyncMock(return_value="native result")
    monkeypatch.setattr(module.StandardAgent, "run", native_run)

    def unexpected_import(name):
        pytest.fail(f"disabled measurement loaded {name}")

    monkeypatch.setattr(runtime, "import_module", unexpected_import)
    environment, context = object(), object()
    assert asyncio.run(agent.run("task", environment, context)) == "native result"
    native_run.assert_awaited_once_with(agent, "task", environment, context)
    assert not agent.logs_dir.exists()


@pytest.mark.parametrize("solver_fails", [False, True])
def test_penguin_manifest_wraps_native_run_and_exports(tmp_path, monkeypatch, solver_fails):
    module = importlib.import_module("harness_adapters.frontiercs-extension.penguin")
    workspace = importlib.import_module("harness_adapters.frontiercs-common.workspace")
    evidence = importlib.import_module("harness_adapters.frontiercs-common.evidence")
    agent = object.__new__(module.FrontierPenguin)
    agent.logs_dir = tmp_path
    agent.options = SimpleNamespace(frontiercs_measurement_manifest="manifest.json")
    manifest = {"mode": "fresh"}
    environment, context = object(), object()
    calls = []

    async def prepare(*args):
        assert args == (agent, environment, manifest)
        calls.append("prepare")

    async def solve(*args):
        assert args == (agent, "task", environment, context)
        calls.append("solve")
        if solver_fails:
            raise RuntimeError("native failure")
        return "native result"

    async def export(*args):
        assert args == (agent, environment, manifest)
        calls.append("export")

    monkeypatch.setattr(workspace, "read_manifest", lambda path: manifest)
    monkeypatch.setattr(workspace, "prepare", prepare)
    monkeypatch.setattr(module.StandardAgent, "run", solve)
    monkeypatch.setattr(evidence, "export_answers", export)
    if solver_fails:
        with pytest.raises(RuntimeError, match="native failure"):
            asyncio.run(agent.run("task", environment, context))
    else:
        assert asyncio.run(agent.run("task", environment, context)) == "native result"
    assert calls == ["prepare", "solve", "export"]


def test_penguin_measurement_options_do_not_change_standard_or_legacy_options():
    module = importlib.import_module("harness_adapters.frontiercs-extension.penguin")
    from harness_adapters.penguin_recorded import FrontierPenguinRecorded

    field = "frontiercs_measurement_manifest"
    assert field not in module.StandardOptions.model_fields
    assert field not in FrontierPenguinRecorded.options_model.model_fields
    assert module.FrontierPenguinOptions.model_fields[field].default is None
    assert module.FrontierPenguin.install is module.StandardAgent.install


@pytest.mark.parametrize("module,cls", ADAPTERS)
def test_extended_options_are_separate_and_resume_enables_accounting(tmp_path, module, cls):
    fixture = Path(__file__).resolve().parents[2] / "tests/fixtures/models_fixture.yaml"
    bundle = tmp_path / "bundle.tar"
    bundle.touch()
    standard = getattr(importlib.import_module(f"harness_adapters.{module}"), cls)
    extended = getattr(importlib.import_module(f"harness_adapters.frontiercs-extension.{module}"), cls)
    assert "resume_from_trial" not in standard.options_model.model_fields
    options = extended.parse_options(dict(models_file=str(fixture), model_profile="fixture-openai",
        install_bundle=str(bundle), harness_version="1.0.0", resume_from_trial=str(tmp_path)))
    assert options.preserve_sessions and options.record_request_timing


def checkpoint_fixture(tmp_path, module="codex", cls="FrontierCodex"):
    agent = agent_for(f"harness_adapters.frontiercs-extension.{module}", cls, tmp_path / "new/agent")
    old = tmp_path / "arbitrary-export"
    (old / "agent").mkdir(parents=True)
    agent.logs_dir.mkdir(parents=True)
    signature = checkpoint_signature(agent, "instruction")
    (old / "agent/harness_meta.json").write_text(json.dumps(signature))
    (old / "result.json").write_text(json.dumps({"finished_at": "2026-12-01"}))
    for root in [old, agent.trial_dir]:
        (root / "config.json").write_text(json.dumps({"task": {"path": "/tasks/any-problem"}}))
    agent.options.resume_from_trial = str(old)
    return agent, old


def test_checkpoint_explicit_selection_does_not_require_special_directory(tmp_path):
    agent, old = checkpoint_fixture(tmp_path)
    assert selected_checkpoint(agent, "instruction") == old
    agent.options.resume_from_trial = None
    assert selected_checkpoint(agent, "instruction") is None


@pytest.mark.parametrize("mismatch", ["instruction", "task", "unfinished"])
def test_checkpoint_refuses_incompatible_or_unfinished_export(tmp_path, mismatch):
    agent, old = checkpoint_fixture(tmp_path)
    if mismatch == "task":
        (old / "config.json").write_text('{"task": {"path": "/tasks/other"}}')
    if mismatch == "unfinished":
        (old / "result.json").write_text('{}')
    with pytest.raises(ValueError):
        selected_checkpoint(agent, "wrong" if mismatch == "instruction" else "instruction")


def test_only_extension_excludes_inherited_dsh_usage(tmp_path):
    from harness_adapters.dsh import dsh_usage as original
    resumed = importlib.import_module("harness_adapters.frontiercs-extension.dsh").dsh_usage
    sessions = tmp_path / "sessions"
    path = sessions / "--app--/session-one/session.v4.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(dict(type="assistant/message", seq=i,
        data={"usage": {"inputTokens": 10, "outputTokens": 5}})) + "\n" for i in [1, 2]))
    (tmp_path / "checkpoint-source.json").write_text('{"inherited_seq": {"session-one": 1}}')
    assert original(sessions)["n_requests"] == 2
    assert resumed(sessions)["n_requests"] == 1


@pytest.mark.parametrize("module,cls", ADAPTERS)
def test_resume_packages_exports_and_preserves_remaining_budget(tmp_path, module, cls):
    agent, old = checkpoint_fixture(tmp_path, module, cls)
    agent.options.record_request_timing = True
    agent.options.preserve_sessions = True
    (old / "result.json").write_text(json.dumps({"finished_at": "2026-12-01",
        "agent_execution": {"started_at": "2026-12-01T00:00:00+00:00",
                            "finished_at": "2026-12-01T00:02:00+00:00"}}))
    (old / "agent/checkpoint-source.json").write_text('{"prior_agent_s": 30}')
    submission = old / "artifacts/submission"
    submission.mkdir(parents=True)
    (submission / "solution.cpp").write_text("saved solution")
    sid = "01234567-89ab-cdef-0123-456789abcdef"
    if module == "dsh":
        sid = "session-one"
        output = "dsh.txt"
        event = {"type": "final", "sessionId": sid}
        transcript = old / f"agent/sessions/--app--/{sid}/session.v4.jsonl"
    else:
        LOG = importlib.import_module("harness_adapters.frontiercs-extension.util.checkpoint").LOG
        output, kind, key = LOG[module]
        event = {"type": kind, key: sid, "subtype": "init"}
        roots = {"codex": f"sessions/rollout-{sid}.jsonl",
                 "pi": f"pi/sessions/{sid}.jsonl",
                 "claude_code": f"sessions/projects/-app/{sid}.jsonl"}
        transcript = old / "agent" / roots[module]
    (old / "agent" / output).write_text(json.dumps(event, separators=(",", ":")) + "\n")
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"id": sid}) + '\n' + json.dumps({"seq": 7}) + '\n')
    captured = []

    async def capture(package, remote):
        with tarfile.open(package) as archive:
            captured.extend(archive.getnames())
            assert archive.extractfile("submission/solution.cpp").read() == b"saved solution"
            if module == "dsh":
                data = archive.extractfile(f"sessions/--app--/{sid}/session.v4.jsonl.zstd").read()
                assert subprocess.check_output(["zstd", "-dq"], input=data) == transcript.read_bytes()

    env = SimpleNamespace(upload_file=AsyncMock(side_effect=capture),
                          exec=AsyncMock(return_value=SimpleNamespace(stdout="42123")))
    asyncio.run(agent.run("instruction", env, None))
    marker = json.loads((agent.logs_dir / "checkpoint-source.json").read_text())
    assert marker["prior_agent_s"] == 150 and marker["session_id"] == sid
    assert captured and env.upload_file.await_count == 1
    command = agent.exec_as_agent.call_args.kwargs["command"]
    assert "timeout -k 10 350s" in command
    if module == "dsh":
        assert marker["inherited_seq"] == {sid: 7}
        assert agent.exec_as_agent.call_args.kwargs["env"]["FCS_DSH_RETRY_TRANSPORT"] == "0"
    elif module == "codex":
        assert "exec resume" in command
    elif module == "pi":
        assert "--session " in command
    else:
        assert "--resume " in command


def test_transport_retries_require_explicit_option(monkeypatch, tmp_path):
    dsh_resume = importlib.import_module("harness_adapters.frontiercs-extension.util.dsh_resume")
    from unittest.mock import Mock
    prompt = tmp_path / "prompt"
    prompt.write_text("task")
    failure = (1, {"sessionId": "session-one", "reason": {
        "kind": "error", "error": {"code": "SERVER", "status": 503}}})
    run = Mock(side_effect=[failure, failure, (0, {})])
    monkeypatch.setattr(dsh_resume, "run_turn", run)
    monkeypatch.setattr(dsh_resume.time, "sleep", Mock())
    monkeypatch.delenv("FCS_DSH_RESUME_SESSION", raising=False)
    monkeypatch.delenv("FCS_DSH_RETRY_TRANSPORT", raising=False)
    assert dsh_resume.main(str(prompt), ["dsh"]) == 1
    assert run.call_count == 1
    run.reset_mock(side_effect=True)
    run.side_effect = [failure, (0, {})]
    monkeypatch.setenv("FCS_DSH_RETRY_TRANSPORT", "1")
    assert dsh_resume.main(str(prompt), ["dsh"]) == 0
    assert run.call_count == 2
    assert run.call_args.args[0][1:3] == ["--session-id", "session-one"]


def test_launcher_selects_this_checkout_and_preserves_arguments(tmp_path):
    fake = tmp_path / "uvx"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$PYTHONPATH" "$@"\n')
    fake.chmod(0o755)
    agents = Path(__file__).resolve().parents[3]
    result = subprocess.run([str(agents / "harbor.sh"), "run", "-p", "task with spaces"],
        cwd=tmp_path, env={**os.environ, "PATH": str(tmp_path) + ":" + os.environ["PATH"],
                          "PYTHONPATH": "/old/snapshot"}, capture_output=True, text=True, check=True)
    assert result.stdout.splitlines() == [str(agents) + ":/old/snapshot", "--from",
        "harbor==0.23.0", "harbor", "run", "-p", "task with spaces"]


def test_project_credential_is_explicit_and_model_independent(tmp_path):
    project_key = importlib.import_module("harness_adapters.frontiercs-extension.util.project_key").project_key
    project = tmp_path / "custom-project"
    project.mkdir()
    (project / ".project_config.toml").write_text(
        '[[models]]\nprovider="fixture"\nmodel_id="any-model"\napi_key="fixture-key"\n')
    assert project_key(tmp_path, project_id="custom-project", provider="fixture",
                       model_id="any-model") == "fixture-key"
    with pytest.raises(ValueError):
        project_key(tmp_path, project_id="custom-project", provider="fixture", model_id="missing")
