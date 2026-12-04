"""Explicit experiment inputs; paths are relative to the configuration file."""
from __future__ import annotations

import json
import hashlib
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from harness_adapters.common.models import load_models

PLATFORM_COMMIT = "e7f50c2197da0d3d1581df98c36a883bcf9d551d"
AGENTS = Path(__file__).resolve().parents[1]
ADAPTERS = {"penguin": "FrontierPenguin", "codex": "FrontierCodex", "claude_code": "FrontierClaudeCode",
            "pi": "FrontierPi", "dsh": "FrontierDSH"}


class NativeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prefix: Path
    model_profile: str
    timeout_sec: int = Field(default=10800, gt=0)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: Path
    task_commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    harness: Literal["penguin", "codex", "claude_code", "pi", "dsh"]
    models_file: Path
    model_profile: str
    install_bundle: Path
    harness_version: str
    thinking: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    host_penguin_home: Path
    host_project_id: str = "default_project"
    base_config: Path | None = None
    base_state: Path | None = None
    baseline: list[Path] = Field(default_factory=list)
    initial_skill: Path | None = None
    output: Path
    algorithm: Literal["skilladam", "skillopt", "rrsi", "rsiagent"] = "skilladam"
    mode: Literal["fresh", "continue_code"] = "fresh"
    native: NativeConfig
    generator: NativeConfig | None = None
    platform_root: Path
    parameters: dict = Field(default_factory=dict)
    answers: list[dict] | None = None
    allow_agent_hosts: list[str] = Field(default_factory=list)
    agent_setup_timeout_multiplier: float = Field(default=2.5, gt=0)
    source: Path | None = None
    source_build_command: list[str] | None = None
    max_measurements: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_inputs(self):
        if self.output == self.task or self.task in self.output.parents:
            raise ValueError("output must be outside the original task")
        if (self.base_state is None) == (self.base_config is None):
            raise ValueError("supply exactly one of base_state and base_config")
        for p in (self.models_file, self.install_bundle, self.base_state or self.base_config):
            if not p.is_file():
                raise ValueError(f"missing input file: {p}")
        if not (self.task / "task.toml").is_file() or not (self.task / "instruction.md").is_file():
            raise ValueError("task must be an executable Harbor task")
        if self.algorithm == "rrsi" and not self.task_commit:
            raise ValueError("RRSI requires task_commit: the task-data source's full Git commit")
        profiles = load_models(self.models_file)
        for name in (self.model_profile, self.native.model_profile,
                     (self.generator or self.native).model_profile):
            profiles.profile(name)
        if self.algorithm != "rrsi" and self.source is not None:
            raise ValueError("source evolution is supported only by the original RRSI method")
        if self.source is not None and not self.source_build_command:
            raise ValueError("source mode requires the actual source_build_command")
        if self.base_state:
            from .artifacts import validate_solver_state
            state = validate_solver_state(self.base_state, self.thinking)
            if any(n.startswith("skills/") for n in state.files):
                raise ValueError("common base State must not contain learned Skills")
        if self.source_build_command and not any("{bundle}" in arg for arg in self.source_build_command):
            raise ValueError("source_build_command must write to the {bundle} output placeholder")
        return self

    @property
    def profile(self):
        return load_models(self.models_file).profile(self.model_profile)

    @property
    def identity(self):
        import tomllib
        task = tomllib.loads((self.task / "task.toml").read_text())
        return {"task": task.get("task", {}).get("name", self.task.name), "harness": self.harness,
                "provider": self.profile.provider, "model_id": self.profile.model_id,
                "thinking": self.thinking}

    @property
    def initial_skill_name(self):
        """A task-specific name shared by all methods using the same solver."""
        identity = self.identity
        raw = "-".join(identity[key] for key in ("task", "harness", "provider", "model_id"))
        name = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
        if len(name) > 64:
            name = name[:51].rstrip("-") + "-" + hashlib.sha256(raw.encode()).hexdigest()[:12]
        return name

    @classmethod
    def load(cls, path):
        path = Path(path).resolve()
        data = yaml.safe_load(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("configuration must be a mapping")
        def absolute(value):
            p = Path(value).expanduser()
            return str(p.resolve() if p.is_absolute() else (path.parent / p).resolve())
        for key in ("task", "models_file", "install_bundle", "host_penguin_home", "base_config",
                    "base_state", "initial_skill", "output", "platform_root", "source"):
            if data.get(key) is not None:
                data[key] = absolute(data[key])
        data["baseline"] = [absolute(p) for p in data.get("baseline", [])]
        for name in ("native", "generator"):
            if data.get(name):
                data[name]["prefix"] = absolute(data[name]["prefix"])
        return cls.model_validate(data)

    def save(self, path):
        Path(path).write_text(json.dumps(self.model_dump(mode="json"), indent=2) + "\n")
