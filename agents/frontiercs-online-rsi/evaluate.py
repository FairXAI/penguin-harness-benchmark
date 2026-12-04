"""One request, one fresh Harbor trial. Selection belongs to the original algorithm."""
from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, model_validator
from harness_adapters.common.inject import check_skill_folder
from harness_adapters.common.pack_state import build, write_state, normalized_skill_md
from .artifacts import validate_solver_state, conditions, append_record, copy_tree, digest, evidence, freeze, write_json
from .config import ADAPTERS, AGENTS

workspace = importlib.import_module("harness_adapters.frontiercs-common.workspace")


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skill: Path
    role: str
    parent: str = "initial"
    code_snapshot: Path | None = None
    state: Path | None = None
    source: Path | None = None
    install_bundle: Path | None = None
    harness_version: str | None = None
    build_command: list[str] | None = None
    build_record: Path | None = None

    @model_validator(mode="after")
    def source_binding(self):
        if not self.parent or Path(self.parent).name != self.parent or self.parent in (".", ".."):
            raise ValueError("parent must be a version id")
        if not self.role.strip():
            raise ValueError("measurement role is required")
        if self.install_bundle is not None and (self.source is None or not self.build_record or not self.harness_version):
            raise ValueError("custom bundle requires its source, build record and harness version")
        if self.source is not None and self.install_bundle is None:
            raise ValueError("source candidate must supply the actual built install bundle")
        return self


def answer_layout(config):
    if config.answers is not None:
        return config.answers
    # Resolve the task's actual verifier input, not a hard-coded /app/submission.
    source = config.task / "tests/evaluate.py"
    if source.is_file():
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "SOLUTION_PATH" for t in node.targets):
                value = node.value
                if isinstance(value, ast.Call) and len(value.args) == 1 and isinstance(value.args[0], ast.Constant):
                    return [{"path": value.args[0].value, "kind": "file", "initial_sha256": None}]
    raise ValueError("declare answers: this task has no literal SOLUTION_PATH in its verifier")


def task_copy(config, target):
    """Only a private task copy gets source capture; original task/grader are preserved."""
    copy_tree(config.task, target)
    judge = target / "environment/judge_proxy.py"
    capture = evidence.instrument_judge(judge)
    task = tomllib.loads((target / "task.toml").read_text())
    if not any(a.get("source") == "/logs/judge" and a.get("service") == "judge" for a in task.get("artifacts", [])):
        raise ValueError("task must export judge /logs/judge artifacts after the verifier")
    compose = yaml.safe_load((target / "environment/docker-compose.yaml").read_text())
    inputs = {}
    for volume in compose["services"]["main"].get("volumes", []):
        if not isinstance(volume, str):
            raise ValueError("unsupported main mount; declare a relative read-only task input")
        fields = volume.split(":")
        if len(fields) != 3 or fields[2] != "ro" or not fields[0].startswith("./"):
            raise ValueError("main input mounts must be read-only task-relative files")
        src = (target / "environment" / fields[0]).resolve()
        if not src.is_file() or target.resolve() not in src.parents:
            raise ValueError("main input mount escapes the task copy")
        inputs[fields[1]] = str(src)
    return inputs, capture


def make_manifest(config, task, inputs, code_snapshot=None):
    manifest = {"schema_version": 1, "mode": config.mode, "answers": answer_layout(config),
                "input_mounts": inputs, "code_snapshot": str(code_snapshot) if code_snapshot else None}
    if config.mode == "fresh" and code_snapshot:
        raise ValueError("fresh must not import any code")
    return manifest


def harbor_command(config, task, manifest, state, job, bundle=None, version=None):
    options = {"models_file": str(config.models_file), "model_profile": config.model_profile,
               "install_bundle": str(bundle or config.install_bundle),
               "harness_version": version or config.harness_version, "thinking": config.thinking,
               "host_penguin_home": str(config.host_penguin_home), "host_project_id": config.host_project_id,
               "frontiercs_measurement_manifest": str(manifest)}
    if state:
        options["agent_state_tar"] = str(state)
    command = [str(AGENTS / "harbor.sh"), "run", "-p", str(task),
               "-a", f"harness_adapters.frontiercs-extension.{config.harness}:{ADAPTERS[config.harness]}",
               "-m", f"{config.profile.provider}/{config.profile.model_id}", "-n", "1", "-k", "1", "-r", "0",
               "--no-delete", "--ek", "keep_containers=true",
               "--job-name", job.name, "-o", str(job.parent), "-y",
               "--agent-setup-timeout-multiplier", str(config.agent_setup_timeout_multiplier)]
    for name, value in options.items():
        command.extend(["--ak", f"{name}={value}"])
    for host in config.allow_agent_hosts:
        command.extend(["--allow-agent-host", host])
    return command


def evaluate(config, request, run_dir):
    run_dir = Path(run_dir).resolve()
    request = Request.model_validate(request)
    retained_path = run_dir / "retained.json"
    if retained_path.exists() and json.loads(retained_path.read_text()).get("pending_initialization"):
        raise ValueError("register the native RRSI H_0 before any calibration or task measurement")
    if config.algorithm == "rrsi" and request.state is None:
        raise ValueError("RRSI measurements require the complete native State, not a bare Skill")
    if config.source is not None and request.source is None:
        raise ValueError("source mode requires the version's recorded source build; no stock fallback")
    fixed = run_dir / "input-conditions.json"
    if fixed.exists() and json.loads(fixed.read_text()) != conditions(config):
        raise ValueError("fixed solver inputs changed since run initialization")
    if config.mode == "fresh" and request.code_snapshot:
        raise ValueError("fresh never imports an answer snapshot")
    if config.mode == "continue_code" and not request.code_snapshot:
        raise ValueError("continue_code requires an explicit parent code snapshot")
    if (request.state or request.source) and config.algorithm != "rrsi":
        raise ValueError("this method evolves Skills only")
    if request.source and config.source is None:
        raise ValueError("source evolution was not configured for this run")
    if request.code_snapshot:
        evidence.verify_snapshot(request.code_snapshot)
        parent = json.loads((run_dir / "versions" / f"{request.parent}.json").read_text())
        if digest(request.code_snapshot) != parent["code"]["sha256"]:
            raise ValueError("code snapshot is not the explicitly selected parent's code")
    measurements = run_dir / "measurements"
    measurements.mkdir(exist_ok=True)
    # Lock only allocation, not Harbor; independent original-method workers may run.
    import fcntl
    with (run_dir / ".measurement-lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if config.max_measurements is not None and len(list(measurements.iterdir())) >= config.max_measurements:
            raise ValueError("explicit measurement budget exhausted")
        ident = uuid.uuid4().hex
        out = measurements / ident
        out.mkdir()
    store = run_dir / "artifacts"
    record = {"schema_version": 1, "id": ident, "status": "preparing", "mode": config.mode,
              "started_at": datetime.now(timezone.utc).isoformat(),
              "request": request.model_dump(mode="json"), "identity": config.identity}
    write_json(out / "result.json", record)
    try:
        folder = check_skill_folder(request.skill.resolve(), "candidate Skill")
        _, _, added = normalized_skill_md((folder / "SKILL.md").read_text(), "online-rsi")
        if added:
            raise ValueError("candidate Skill must preserve valid name/description frontmatter")
        skill = freeze(folder, store, "skills")
        record["skill"] = skill
        code = freeze(request.code_snapshot.resolve(), store, "code") if request.code_snapshot else None
        record["starting_code"] = code
        if request.state:
            state = Path(freeze(request.state.resolve(), store, "states")["path"])
            validate_solver_state(state, config.thinking)
            # A request cannot name one Skill and silently install another.
            import tarfile
            with tarfile.open(state) as tar:
                installed = {m.name.removeprefix("./"): tar.extractfile(m).read() for m in tar if m.isfile()}
            from harness_adapters.common.pack_state import front_matter
            name = front_matter((Path(skill["path"]) / "SKILL.md").read_text())["name"]
            prefix = f"skills/{name}/"
            expected_files = {prefix + p.relative_to(skill["path"]).as_posix(): p.read_bytes()
                              for p in Path(skill["path"]).rglob("*") if p.is_file()}
            if {k: v for k, v in installed.items() if k.startswith(prefix)} != expected_files:
                raise ValueError("request Skill does not match the measured State")
        else:
            files, _ = build(base_state=config.base_state, base_config=config.base_config,
                             thinking=config.thinking, skills=[Path(skill["path"])], inject_dir=None)
            write_state(files, out / "state.tar.gz")
            validate_solver_state(out / "state.tar.gz", config.thinking)
            state = Path(freeze(out / "state.tar.gz", store, "states")["path"])
        record["state"] = {"path": str(state), "sha256": digest(state)}
        if request.source:
            if request.build_command is not None and request.build_command != config.source_build_command:
                raise ValueError("candidate changed the fixed source build recipe")
            record["source"] = freeze(request.source, store, "source")
            from .build_runtime import recorded_build
            bundle = recorded_build(config, run_dir, request, record["source"])
            record["build_record"] = freeze(request.build_record, store, "build-records")
        else:
            bundle = freeze(config.install_bundle, store, "builds")
        record["build"] = bundle
        task = out / "task"
        inputs, capture = task_copy(config, task)
        record.update(task_sha256=digest(task), capture=capture)
        manifest = out / "measurement.json"
        write_json(manifest, make_manifest(config, task, inputs, Path(code["path"]) if code else None))
        workspace.read_manifest(manifest)
        job = out / "jobs" / ident
        command = harbor_command(config, task, manifest, state, job, Path(bundle["path"]), request.harness_version)
        write_json(out / "command.json", command)
        record["status"] = "running"
        write_json(out / "result.json", record)
        env = {k: v for k, v in os.environ.items() if k not in ("PENGUIN_API_URL", "PENGUIN_API_TOKEN", "PENGUIN_SESSION_ID")}
        with (out / "harbor.log").open("w") as log:
            process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=env)
        record["exit_code"] = process.returncode
        trials = list(job.glob("*/config.json"))
        if len(trials) != 1:
            raise RuntimeError(f"expected one Harbor trial, found {len(trials)}")
        trial = trials[0].parent
        record["trial"] = str(trial)
        try:
            evidence.capture_after_verifier(trial)
        except Exception as exc:
            record["post_verifier_capture_error"] = f"{type(exc).__name__}: {exc}"
        collected = evidence.collect(trial)
        write_json(out / "evidence.json", collected)
        record["evidence"] = str(out / "evidence.json")
        native = collected["native_result"]
        if not native or not native.get("finished_at"):
            raise RuntimeError("Harbor did not finish the trial")
        record["native_exception"] = native.get("exception_info")
        record["rewards"] = (native.get("verifier_result") or {}).get("rewards")
        record["score"] = (record["rewards"] or {}).get("reward")
        record["final_code"] = collected["final_code"]
        usage_file = trial / "agent/usage.json"
        record["usage"] = json.loads(usage_file.read_text()) if usage_file.exists() else None
        snapshot = trial / "agent/measurement"
        if (snapshot / "snapshot.json").exists():
            snap = evidence.verify_snapshot(snapshot)
            record["output_code"] = freeze(snapshot, store, "code")
            record["answer_present"] = any(a["sha256"] is not None for a in snap["answers"])
            record["solver_output_matches_final_submission"] = (
                snap["answers"][0]["sha256"] == collected["final_code"]["sha256"]
                if len(snap["answers"]) == 1 and collected["final_code"] else None)
        audit = json.loads((trial / "agent/workspace-start.json").read_text())
        record["container_id"] = audit["container_id"]
        # New IDs, in addition to an empty session store, guard accidental container reuse.
        for previous in measurements.glob("*/result.json"):
            if previous.parent != out and json.loads(previous.read_text()).get("container_id") == audit["container_id"]:
                raise RuntimeError("a previous solver container was reused")
        if not audit["passed"]:
            raise RuntimeError("solver start audit failed")
        if digest(bundle["path"]) != bundle["sha256"]:
            raise RuntimeError("frozen runtime build changed during measurement")
        if digest(task) != record["task_sha256"] or digest(state) != record["state"]["sha256"]:
            raise RuntimeError("task or frozen State changed during measurement")
        record["evidence_complete"] = not (record.get("post_verifier_capture_error") or collected["errors"]
            or not record.get("output_code") or (trial / "agent/measurement-export-error.txt").exists()
            or (record.get("answer_present") and not collected["final_code"])
            or any(s["record"].get("status") == "done" and not s.get("code")
                   for s in collected["scores"] if s["kind"] in ("online", "final")))
        record["status"] = "ok" if process.returncode == 0 and not record["native_exception"] and record["score"] is not None and record["evidence_complete"] else "failed"
    except Exception as exc:
        record.update(status="failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        record["finished_at"] = datetime.now(timezone.utc).isoformat()
        write_json(out / "result.json", record)
        append_record(run_dir / "measurements.jsonl", {"id": ident, "result": str(out / "result.json"),
                                                      "status": record["status"]})
    return record
