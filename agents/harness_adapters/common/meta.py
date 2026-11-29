"""``harness_meta.json``, the effective work time (D-16) and the time-budget note (D-17).

Every adapter uses these functions, so the five harnesses stop at the same moment, read the
same note before the instruction and leave the same record (SPEC 4: I2, I7; SPEC 6.1).

Effective work time: Harbor's hard cap on ``agent.run()`` minus ``SOFT_STOP_MARGIN_SEC``.
The margin is PenguinAgent's own with ``run_timeout=task``: its default ``abort_wait_sec``
(90 s) plus its ``CLEANUP_MARGIN_SEC`` (120 s), so FrontierPenguin, which passes
``run_timeout=task``, stops at the same second as the other four adapters
(``agents/penguin_agent/agent.py``, ``run_timeout_sec``). At that moment an adapter sends
SIGTERM to its harness; Harbor's hard cap stays the backstop.

The hard cap follows Harbor 0.23.0's ``Trial._compute_agent_timeout_sec`` and
``_resolve_timeout_sec`` (``trial/trial.py``): ``override_timeout_sec``, else the task's
``[agent].timeout_sec``; capped by ``max_timeout_sec``; times ``agent_timeout_multiplier``,
else ``timeout_multiplier``. Harbor hands that number only to its oracle agent
(``Trial._init_agent``), so an adapter reads it back from the trial's ``config.json`` and
``task.toml``, the way PenguinAgent's ``harbor_agent_timeout_sec`` does. Single-step trials
only: Harbor computes multi-step budgets per step.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import string
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from harness_adapters.common.models import ModelProfile
from harness_adapters.common.usage import write_json_file

# D-16: PenguinAgent's default abort_wait_sec (90 s) + its CLEANUP_MARGIN_SEC (120 s).
SOFT_STOP_MARGIN_SEC = 210
# Shortest effective work time worth starting a trial for (PenguinAgent's MIN_RUN_TIMEOUT_SEC).
MIN_WORK_SEC = 60

# D-17. {minutes} is the effective work time rounded down to whole minutes.
DEFAULT_TIME_BUDGET_NOTE = "You have {minutes} minutes of wall-clock time for this task."

META_FILE = "harness_meta.json"
META_SCHEMA_VERSION = 1

# Names match the adapter modules of SPEC 5.1; the monitor groups trials by this field.
HARNESSES = ("penguin", "claude_code", "codex", "pi", "dsh")
# Protocol -> the models.yaml URL field it uses.
PROTOCOL_URL_FIELDS = {
    "anthropic-messages": "anthropic_base_url",
    "openai-chat": "openai_base_url",
    "openai-responses": "openai_base_url",
}

# A client protocol carried by common/gemini_proxy.py to Google's generateContent (D-22);
# its base_url_host is the profile's google_base_url. Built by `proxied_protocol`.
PROXIED_PROTOCOL = re.compile(
    r"^(anthropic-messages|openai-responses) via gemini-proxy [0-9a-f]{12} to google-generatecontent$"
)


def proxied_protocol(client_protocol: str, proxy_sha256: str) -> str:
    """``<client protocol> via gemini-proxy <sha256[:12]> to google-generatecontent``."""
    protocol = f"{client_protocol} via gemini-proxy {proxy_sha256[:12]} to google-generatecontent"
    if not PROXIED_PROTOCOL.fullmatch(protocol):
        raise ValueError("client_protocol or proxy_sha256 is not one the proxy carries")
    return protocol


# Field order of harness_meta.json (SPEC 6.1).
META_FIELDS = (
    "schema_version",
    "harness",
    "harness_version",
    "install_bundle_sha256",
    "adapter_git_commit",
    "model_profile",
    "model_id",
    "protocol",
    "base_url_host",
    "thinking_level",
    "thinking_native",
    "max_output_tokens",
    "run_timeout_sec",
    "instruction_sha256",
    "time_budget_note_sha256",
    "turn_cap",
    "auto_approve",
    "tools_disabled",
    "mcp_servers",
    "injected",
)
INJECTED_FIELDS = (
    "skill_dir_sha256",
    "inject_dir_sha256",
    "agent_state_tar_sha256",
    "agent_state_not_applied",
    "reader_note_sha256",
)

SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")


# -- Harbor's hard cap and the effective work time ------------------------------------------


def agent_timeout_from_config(
    trial_config: Mapping[str, Any], task_agent_timeout_sec: float | None
) -> float | None:
    """Harbor's hard cap on ``agent.run()`` in seconds, or None when Harbor sets none.

    ``trial_config`` is the trial's ``config.json``; ``task_agent_timeout_sec`` is the
    task's ``[agent].timeout_sec``. Falsy values fall through as in Harbor (``x or y``).
    """
    agent = trial_config.get("agent") or {}
    base = agent.get("override_timeout_sec") or task_agent_timeout_sec
    if not base:
        return None
    capped = min(float(base), float(agent.get("max_timeout_sec") or math.inf))
    multiplier = trial_config.get("agent_timeout_multiplier")
    if multiplier is None:
        multiplier = trial_config.get("timeout_multiplier", 1.0)
    return capped * float(multiplier)


def harbor_agent_timeout_sec(trial_dir: str | Path) -> float | None:
    """Read the hard cap for the trial whose directory is ``trial_dir`` (``logs_dir.parent``).

    Raises ValueError when ``config.json`` or the task's ``task.toml`` cannot be read.
    """
    trial_dir = Path(trial_dir)
    try:
        config = json.loads((trial_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{trial_dir}: cannot read the trial's config.json ({exc})") from None
    task_timeout = None
    if not (config.get("agent") or {}).get("override_timeout_sec"):
        task_path = (config.get("task") or {}).get("path")
        if not task_path:
            raise ValueError(f"{trial_dir}: config.json names no task path")
        try:
            task = tomllib.loads((Path(task_path) / "task.toml").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"{task_path}: cannot read task.toml ({exc})") from None
        task_timeout = (task.get("agent") or {}).get("timeout_sec")
    return agent_timeout_from_config(config, task_timeout)


def effective_work_sec(hard_cap_sec: float | None) -> int:
    """The shared soft stop (D-16): the hard cap minus ``SOFT_STOP_MARGIN_SEC``, in seconds."""
    if hard_cap_sec is None:
        raise ValueError(
            "Harbor sets no agent timeout for this trial; the shared soft stop (D-16) needs "
            "one (override_timeout_sec or the task's [agent].timeout_sec)."
        )
    work = int(hard_cap_sec) - SOFT_STOP_MARGIN_SEC
    if work < MIN_WORK_SEC:
        raise ValueError(
            f"Harbor's agent timeout of {hard_cap_sec:g} s leaves {work} s of work after the "
            f"{SOFT_STOP_MARGIN_SEC} s soft-stop margin; at least {MIN_WORK_SEC} s are needed."
        )
    return work


# -- the time-budget note -------------------------------------------------------------------


def check_time_budget_note(template: str) -> None:
    """Raise ValueError unless ``template`` is non-blank and uses no placeholder but {minutes}."""
    if not isinstance(template, str) or not template.strip():
        raise ValueError("time_budget_note must be a non-empty string")
    try:
        fields = list(string.Formatter().parse(template))
    except ValueError:
        raise ValueError(
            "time_budget_note has an unmatched brace; write {{ or }} for a literal brace"
        ) from None
    for _, name, spec, conversion in fields:
        if name is not None and (name != "minutes" or spec or conversion):
            raise ValueError(
                "time_budget_note may use only the placeholder {minutes} (no format spec); "
                "write {{ or }} for a literal brace"
            )


def render_time_budget_note(template: str, work_sec: int) -> str:
    """The note with {minutes} = ``work_sec`` rounded down to whole minutes (D-17)."""
    check_time_budget_note(template)
    if isinstance(work_sec, bool) or not isinstance(work_sec, int) or work_sec < 0:
        raise ValueError("work_sec must be an int >= 0")
    return template.format(minutes=work_sec // 60)


def compose_instruction(note: str, instruction: str) -> str:
    """What the harness receives: the note, a blank line, then the task's instruction.

    Same text as PenguinAgent builds from its ``time_budget_note``
    (``agents/penguin_agent/agent.py:697-698``), so I2's hashes agree across harnesses.
    """
    return f"{note.strip()}\n\n{instruction}"


# -- harness_meta.json ----------------------------------------------------------------------


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def adapter_git_commit() -> str | None:
    """HEAD of the repository holding this package, or None when git cannot tell."""
    try:
        result = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = result.stdout.strip()
    return commit if COMMIT_PATTERN.fullmatch(commit) else None


def build_meta(
    *,
    harness: str,
    harness_version: str,
    install_bundle_sha256: str,
    adapter_git_commit: str | None,
    profile: ModelProfile,
    protocol: str,
    thinking_level: str,
    thinking_native: Mapping[str, Any],
    max_output_tokens: int | None,
    run_timeout_sec: int,
    instruction: str,
    time_budget_note: str,
    turn_cap: int | None = None,
    auto_approve: bool,
    tools_disabled: Sequence[str],
    mcp_servers: Sequence[str],
    injected: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the harness_meta.json content (SPEC 6.1).

    ``instruction`` is the task's instruction.md as given to the adapter, before the note
    is added; ``time_budget_note`` is the rendered note. ``base_url_host`` comes from the
    profile's URL for ``protocol`` and is the host name only, never a path or a query.
    ``mcp_servers`` lists the names of the MCP servers the harness was given (I10: none).
    """
    if harness not in HARNESSES:
        raise ValueError(f"harness must be one of {', '.join(HARNESSES)}")
    _nonblank("harness_version", harness_version)
    _sha256("install_bundle_sha256", install_bundle_sha256)
    if adapter_git_commit is not None and not (
        isinstance(adapter_git_commit, str) and COMMIT_PATTERN.fullmatch(adapter_git_commit)
    ):
        raise ValueError("adapter_git_commit must be a 40-character commit hash or None")
    if PROXIED_PROTOCOL.fullmatch(protocol):
        url_field = "google_base_url"
    elif protocol in PROTOCOL_URL_FIELDS:
        url_field = PROTOCOL_URL_FIELDS[protocol]
    else:
        raise ValueError(
            f"protocol must be one of {', '.join(PROTOCOL_URL_FIELDS)}, or one built by "
            "proxied_protocol"
        )
    base_url = getattr(profile, url_field)
    if base_url is None:
        raise ValueError(f"profile {profile.name!r} has no {url_field} for protocol {protocol}")
    _nonblank("thinking_level", thinking_level)
    if not isinstance(thinking_native, Mapping) or not all(
        isinstance(key, str) for key in thinking_native
    ):
        raise TypeError("thinking_native must be a mapping with string keys")
    _optional_positive_int("max_output_tokens", max_output_tokens)
    if run_timeout_sec is None:
        raise ValueError("run_timeout_sec is required")
    _optional_positive_int("run_timeout_sec", run_timeout_sec)
    _optional_positive_int("turn_cap", turn_cap)
    if not isinstance(instruction, str):
        raise TypeError("instruction must be a string")
    _nonblank("time_budget_note", time_budget_note)
    if not isinstance(auto_approve, bool):
        raise TypeError("auto_approve must be a bool")
    tools = _string_list("tools_disabled", tools_disabled)
    servers = _string_list("mcp_servers", mcp_servers)
    return {
        "schema_version": META_SCHEMA_VERSION,
        "harness": harness,
        "harness_version": harness_version,
        "install_bundle_sha256": install_bundle_sha256,
        "adapter_git_commit": adapter_git_commit,
        "model_profile": profile.name,
        "model_id": profile.model_id,
        "protocol": protocol,
        "base_url_host": urlsplit(base_url).hostname,
        "thinking_level": thinking_level,
        "thinking_native": dict(thinking_native),
        "max_output_tokens": max_output_tokens,
        "run_timeout_sec": run_timeout_sec,
        "instruction_sha256": sha256_text(instruction),
        "time_budget_note_sha256": sha256_text(time_budget_note.strip()),
        "turn_cap": turn_cap,
        "auto_approve": auto_approve,
        "tools_disabled": tools,
        "mcp_servers": servers,
        "injected": _injected(injected or {}),
    }


def write_meta(logs_dir: str | Path, meta: dict[str, Any]) -> Path:
    """Write harness_meta.json into the agent's log directory and return its path."""
    if tuple(meta) != META_FIELDS or tuple(meta["injected"]) != INJECTED_FIELDS:
        raise ValueError("meta must come from build_meta (fields or their order differ)")
    return write_json_file(Path(logs_dir) / META_FILE, meta)


def _injected(raw: Mapping[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(raw) - set(INJECTED_FIELDS))
    if unknown:
        raise ValueError(f"unknown injected field(s) {', '.join(map(str, unknown))}")
    injected: dict[str, Any] = {}
    for name in INJECTED_FIELDS:
        value = raw.get(name)
        if name == "agent_state_not_applied":
            injected[name] = _string_list(name, value or [])
        else:
            if value is not None:
                _sha256(name, value)
            injected[name] = value
    return injected


def _nonblank(name: str, value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _sha256(name: str, value: Any) -> None:
    if not isinstance(value, str) or not SHA256_PATTERN.fullmatch(value):
        raise ValueError(f"{name} must be a lower-case hex sha256")


def _optional_positive_int(name: str, value: Any) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an int >= 1 or None")


def _string_list(name: str, value: Any) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise TypeError(f"{name} must be a list of strings")
    if not all(isinstance(item, str) for item in value):
        raise TypeError(f"{name} must contain strings only")
    return list(value)
