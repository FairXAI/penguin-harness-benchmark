"""The ``--ak key=value`` options every harness adapter shares (SPEC 5.2).

`FrontierOptions` is a Harbor 0.23.0 options model (``harbor.agents.options.AgentOptions``):
an adapter's own options class inherits from it and from its parent agent's options, e.g.
``class FrontierClaudeCodeOptions(FrontierOptions, ClaudeCodeOptions)``, and sets
``options_model``. Harbor then validates the options on the host before any trial is queued
(``BaseAgent.preflight``) and again in the agent's constructor (``BaseAgent.parse_options``),
refuses unknown keys (``extra="forbid"``) and lists the fields in ``harbor agent schema``.

Checks here need nothing but the host's files: paths exist and have the right kind, the
model profile is in ``models_file``, ``harness_version`` is an exact version and the
time-budget note has no placeholder but {minutes}. Whether ``harness_version`` matches the
bundle, and whether the profile's key variable is set, are checked when the agent runs.

Error messages name the option, never its value, in case a credential was pasted into the
wrong option. One exception: an unknown ``model_profile`` that is a valid profile name (at
most 24 characters, models.PROFILE_NAME_PATTERN) is repeated by the lookup error; a longer
value, which a pasted key usually is, is refused without being repeated.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from harbor.agents.options import AgentOptions
from pydantic import Field, PrivateAttr, field_validator, model_validator

from harness_adapters.common.meta import DEFAULT_TIME_BUDGET_NOTE, check_time_budget_note
from harness_adapters.common.models import (
    PROFILE_NAME_PATTERN,
    ModelProfile,
    ModelsFile,
    load_models,
)

# The unified thinking levels, the same set PenguinAgent's `thinking` option accepts
# (agents/penguin_agent/agent.py:100). thinking_map.yaml translates them per harness (D-15).
ThinkingLevel = Literal["low", "medium", "high", "xhigh", "max"]

# An exact release such as 2.1.3 or 0.2.13-beta.1: no ranges, tags or "latest".
VERSION_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?(?:\+[0-9A-Za-z][0-9A-Za-z.-]*)?$"
)


class FrontierOptions(AgentOptions):
    """Options shared by the five harness adapters (SPEC 5.2)."""

    models_file: str = Field(
        description="Host path of models.yaml (SPEC 7). Required, no default.",
    )
    model_profile: str = Field(
        description="Name of the profile in models_file that this run uses.",
    )
    thinking: ThinkingLevel = Field(
        default="high",
        description="Unified thinking level (D-15); thinking_map.yaml translates it per harness.",
    )
    time_budget_note: str = Field(
        default=DEFAULT_TIME_BUDGET_NOTE,
        description=(
            "Sentence put before the instruction, followed by a blank line; the same for every "
            "harness (D-17). {minutes} becomes the effective work time in whole minutes."
        ),
    )
    install_bundle: str = Field(
        description="Host path of this harness's offline install bundle.",
    )
    harness_version: str = Field(
        description="Exact harness version, e.g. 2.1.3; it must equal the bundle's version.",
    )
    max_output_tokens: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Output-token cap per model call. Default: the largest value this harness and "
            "model allow (D-18), recorded in harness_meta.json."
        ),
    )
    skill_dir: str | None = Field(
        default=None,
        description="Host directory of a Skill (with SKILL.md) to install for this run (SPEC 5.4).",
    )
    inject_dir: str | None = Field(
        default=None,
        description="Host directory of the method notes and training request to install (SPEC 5.4).",
    )
    agent_state_tar: str | None = Field(
        default=None,
        description=(
            "Host path of an Agent State .tar.gz. PenguinHarness runs it as is; the other "
            "harnesses install its skills/ and AGENTS.md (SPEC 5.4, D-04)."
        ),
    )
    host_penguin_home: str | None = Field(
        default=None,
        description=(
            "Inserted by the rsi evaluation worker. PenguinHarness uses it as PenguinAgent "
            "does; the other harnesses accept it and ignore it."
        ),
    )
    host_project_id: str | None = Field(
        default=None,
        description=(
            "Inserted by the rsi evaluation worker. PenguinHarness uses it as PenguinAgent "
            "does; the other harnesses accept it and ignore it."
        ),
    )

    _models: ModelsFile | None = PrivateAttr(default=None)

    @field_validator("models_file", "install_bundle", "agent_state_tar")
    @classmethod
    def _existing_file(cls, value: str | None) -> str | None:
        return _host_path(value, want_dir=False)

    @field_validator("skill_dir", "inject_dir")
    @classmethod
    def _existing_dir(cls, value: str | None) -> str | None:
        return _host_path(value, want_dir=True)

    @field_validator("model_profile")
    @classmethod
    def _profile_name(cls, value: str) -> str:
        # Checked before the lookup, whose error repeats the name: a value that cannot be a
        # profile name (it may be a pasted key) is refused without being repeated.
        if not PROFILE_NAME_PATTERN.fullmatch(value):
            raise ValueError(f"must match {PROFILE_NAME_PATTERN.pattern}")
        return value

    @field_validator("harness_version")
    @classmethod
    def _exact_version(cls, value: str) -> str:
        if len(value) > 64 or not VERSION_PATTERN.fullmatch(value):
            raise ValueError(
                "must be an exact version such as 2.1.3 (no range, tag or 'latest')"
            )
        return value

    @field_validator("time_budget_note")
    @classmethod
    def _note(cls, value: str) -> str:
        check_time_budget_note(value)
        return value

    @model_validator(mode="after")
    def _load_profile(self) -> FrontierOptions:
        models = load_models(self.models_file)
        models.profile(self.model_profile)
        self._models = models
        return self

    @property
    def models(self) -> ModelsFile:
        """The parsed models_file."""
        if self._models is None:
            raise RuntimeError("options were not validated; build them with model_validate")
        return self._models

    @property
    def profile(self) -> ModelProfile:
        """The model_profile entry of models_file."""
        return self.models.profile(self.model_profile)


def _host_path(value: str | None, *, want_dir: bool) -> str | None:
    """Absolute form of a host path that must exist; None stays None. Harbor prefixes the
    message with the option's name."""
    if value is None:
        return None
    if not value.strip():
        raise ValueError("must be a non-empty path")
    path = Path(value).expanduser().absolute()
    if want_dir:
        if not path.is_dir():
            raise ValueError("must be an existing directory on the host")
    elif not path.is_file():
        raise ValueError("must be an existing file on the host")
    return str(path)
