"""FrontierDSH: DeepSeek Harness (DSH) as a Harbor installed agent (SPEC 5.1).

    export PYTHONPATH=<this repository>/agents
    harbor run -p <task> -a harness_adapters.dsh:FrontierDSH -m <provider>/<model_id> \\
        --ak models_file=<host models.yaml> --ak model_profile=<profile> \\
        --ak install_bundle=<dsh bundle from bundles/make_bundle.sh> --ak harness_version=0.2.2-rc.5 \\
        --allow-agent-host <the profile's anthropic_base_url host>

Harbor 0.23.0 has no DSH agent. This adapter runs DSH's own headless profile (D-21: the
headless CLI, not ACP), the route the DSH documentation gives for one task without a client:

    dsh --profile headless --patch <overlay> --json --permission-mode danger-full-access - < prompt

- install: the offline bundle (common.runtime);
- the model: DSH's DeepSeek Messages route (``llm-deepseek``, provider ``deepseek-official``)
  with ``baseURL`` = the profile's ``anthropic_base_url``, the key from ``DEEPSEEK_API_KEY``,
  which the run command fills from a 0600 file (D-36); ``maxTokens`` = the output cap (D-18);
  ``agent-default-model`` = the profile's ``model_id``. The overlay is a ``--patch`` file in
  ``/run/fcs-run``; DSH_HOME is ``/run/fcs-run/dsh-home`` and its ``sessions/`` is copied to
  ``/logs/agent/sessions`` after the run;
- thinking: ``reasoningEffort`` of ``llm-deepseek`` from thinking_map.yaml (D-15);
- web access off (I10): the ``tool-web`` entry and the web providers are disabled;
- off as well, because they are not part of solving the task: telemetry
  (``session-telemetry-otel``; the agent container has no route to it anyway) and the
  session-title model call (``session-title-llm``), whose tokens DSH does not record in the
  session log, so usage.json could not count them; DSH then titles the session from the first
  words of the prompt;
- ``danger-full-access`` = no sandbox and approval ``never``, as Claude Code's
  bypassPermissions and Codex's --dangerously-bypass-approvals-and-sandbox;
- the time-budget note before the instruction (D-17), the shared soft stop (D-16);
- usage.json from the session logs (USAGE_SOURCE); harness_meta.json; the scrub. DSH writes
  each session as ``session.v4.jsonl.zstd``, one zstd frame per append; after the run the
  bundle's Node decompresses it in the container (``dsh_unzstd.mjs``) into plain JSONL, so
  the parser, the scrub and the secret scanner read it. If no session log can be read, the
  ``step_end`` usage of the ``--json`` stream is summed instead, with a warning.

A profile with no ``anthropic_base_url`` but a ``google_base_url`` (gemini, D-22) runs through
``common/gemini_proxy.py`` in the container, as Claude Code does: the same ``llm-deepseek``
Messages route, with ``baseURL`` = the proxy on 127.0.0.1 and a placeholder key; the proxy has
the real key and sets the model's thinking and output cap, so DSH's ``reasoningEffort`` does
not reach gemini. usage.json then comes from the proxy's log and ``protocol`` names both ends.
DSH's own Google route (pi-ai's Google API) is not used: it knows the thinking levels minimal
to xhigh only, so it could not send the ``max`` the other harnesses get. With
``anthropic_base_url`` nothing changes.

``skill_dir`` or an ``agent_state_tar`` (T38, common.inject): the Skills go to
``$DSH_HOME/skills/``, the reader note to ``$DSH_HOME/AGENTS.md`` (DSH's user skill root and
user-global instructions: dsh-skill-filesystem and dsh-agent-instructions READMEs).
An ``inject_dir`` (T88) adds its Skills and its note the same way.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.options import InstalledAgentOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from pydantic import model_validator

from harness_adapters.common.options import FrontierOptions
from harness_adapters.common.runtime import (
    GEMINI_PROXY_URL,
    PROXY_STOP,
    RUN_DIR,
    FrontierInstalled,
    read_jsonl,
)
from harness_adapters.common.thinking import native

HARNESS = "dsh"
PROTOCOL = "anthropic-messages"
OUTPUT_FILE = "dsh.txt"
DSH_PROVIDER = "deepseek-official"
DSH_HOME = RUN_DIR / "dsh-home"
PATCH_FILE = "dsh-patch.yml"
UNZSTD_SCRIPT = Path(__file__).with_name("dsh_unzstd.mjs")
UNZSTD_LOG = "dsh-unzstd.txt"
KEY_VARIABLE = "DEEPSEEK_API_KEY"
TOOLS_DISABLED = ["tool-web"]
# Config entries of DSH 0.2.2-rc.5's headless profile (dsh --profile headless --dump-config)
# that the overlay disables (module docstring).
DISABLED_ENTRIES = (
    "tool-web",
    "web",
    "web-search-deepseek",
    "web-deepseek-api",
    "web-fetch-http",
    "session-telemetry-otel",
    "session-title-llm",
)
USAGE_SOURCE = (
    "dsh session logs ($DSH_HOME/sessions/**/session.v4.jsonl, decompressed from .zstd after "
    "the run): data.usage of every assistant/message and compaction/summary event, and the "
    "usage chunk of every assistant/attempt stream, summed (inputTokens + cacheReadTokens + "
    "cacheWriteTokens = n_input, DSH's counts being disjoint; outputTokens includes "
    "reasoningTokens); n_requests = those usage records"
)
STDOUT_SOURCE = (
    f"dsh --json stream ({OUTPUT_FILE}), used because no session log could be read: the usage "
    "of every status step_end event, summed as for the session logs; n_requests = those events"
)


class FrontierDSHOptions(FrontierOptions, InstalledAgentOptions):
    """The shared options on top of Harbor's installed-agent options."""

    @model_validator(mode="after")
    def _fixed_for_fairness(self) -> FrontierDSHOptions:
        if self.prompt_template_path is not None or self.config is not None:
            raise ValueError(
                "prompt_template_path and config are not allowed: every harness gets the same "
                "instruction and its stock configuration (I2)"
            )
        if self.version is not None and self.version != self.harness_version:
            raise ValueError("version must equal harness_version when given")
        if self.skill_dir is not None and self.agent_state_tar is not None:
            raise ValueError("give skill_dir or agent_state_tar, not both")
        return self


class FrontierDSH(FrontierInstalled, BaseInstalledAgent):
    """DSH headless with the shared options, checks and outputs (module docstring)."""

    HARNESS = HARNESS
    VERSION_COMMAND = "dsh"
    options_model = FrontierDSHOptions
    options: FrontierDSHOptions

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._thinking_native = native(HARNESS, self.options.thinking)

    @staticmethod
    def name() -> str:
        return "frontier-dsh"

    def get_version_command(self) -> str | None:
        return f"{self.bin('dsh')} --version"

    @property
    def via_proxy(self) -> bool:
        return self.uses_gemini_proxy(self.options.profile.anthropic_base_url)

    async def install(self, environment: BaseEnvironment) -> None:
        self.frontier_check()
        profile = self.options.profile
        if self.via_proxy:
            self.gemini_thinking_level()
            await self.frontier_install(environment)
            return
        if profile.provider != "deepseek":
            raise ValueError(
                f"profile {profile.name} is not a DeepSeek model: this adapter uses DSH's "
                "DeepSeek Messages route only (D-22)"
            )
        if not profile.anthropic_base_url:
            raise ValueError(
                f"profile {profile.name} has no anthropic_base_url: DSH's DeepSeek route "
                "speaks the Messages API (D-22)"
            )
        await self.frontier_install(environment)

    def patch_yaml(self) -> str:
        """The --patch overlay: model route, default model, disabled entries."""
        profile = self.options.profile
        entries: list[dict[str, Any]] = [
            {
                "id": "llm-deepseek",
                "config": {
                    "baseURL": GEMINI_PROXY_URL if self.via_proxy else profile.anthropic_base_url,
                    "apiKeyEnv": KEY_VARIABLE,
                    "reasoningEffort": self._thinking_native["reasoningEffort"],
                    "maxTokens": self._max_output_tokens,
                },
            },
            {
                "id": "agent-default-model",
                "config": {"provider": DSH_PROVIDER, "model": profile.model_id},
            },
        ]
        entries += [{"id": entry, "disabled": True} for entry in DISABLED_ENTRIES]
        return yaml.safe_dump(entries, sort_keys=False)

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        key_file = await self.frontier_upload_secret(environment)
        prompt_file = await self.frontier_upload_instruction(environment, instruction)
        patch_file = await self._upload_private(
            environment, RUN_DIR, PATCH_FILE, self.patch_yaml()
        )
        unzstd = await self._upload_private(
            environment, RUN_DIR, UNZSTD_SCRIPT.name, UNZSTD_SCRIPT.read_text(encoding="utf-8")
        )
        home = DSH_HOME.as_posix()
        await self.exec_as_agent(environment, command=f"mkdir -p {home}")
        await self.frontier_inject(environment, DSH_HOME / "skills", DSH_HOME / "AGENTS.md")
        logs = self.environment_logs_dir.as_posix()
        node = (self.prefix / "node" / "bin" / "node").as_posix()
        dsh = (
            f"{self.bin('dsh')} --profile headless --patch {patch_file} --json "
            f"--permission-mode danger-full-access - < {prompt_file}"
        )
        if self.via_proxy:
            proxy_file = await self.frontier_upload_proxy(environment)
            start = self.proxy_start(proxy_file, key_file, KEY_VARIABLE)
            stop = f"{PROXY_STOP}; "
        else:
            start, stop = self.key_export(KEY_VARIABLE, key_file), ""
        await self.exec_as_agent(
            environment,
            command=(
                start
                + f"mkdir -p {home} && "
                + f"{{ {self.soft_stop(dsh)} 2>&1 | tee {logs}/{OUTPUT_FILE}; }}; {stop}"
                f"mkdir -p {logs} && rm -rf {logs}/sessions && "
                f"if [ -d {home}/sessions ]; then cp -R {home}/sessions {logs}/sessions && "
                f"{node} {unzstd} {logs}/sessions > {logs}/{UNZSTD_LOG} 2>&1; fi"
            ),
            env={"DSH_HOME": home},
        )

    def populate_context_post_run(self, context: AgentContext) -> None:
        usage = dsh_usage(self.logs_dir / "sessions")
        source = USAGE_SOURCE
        if usage["n_requests"] is None:
            fallback = dsh_stdout_usage(read_jsonl(self.logs_dir / OUTPUT_FILE))
            if fallback["n_requests"] is not None:
                fallback["warnings"] = usage["warnings"] + fallback["warnings"]
                usage, source = fallback, STDOUT_SOURCE
        protocol, thinking_native = PROTOCOL, self._thinking_native
        if self.via_proxy:
            usage = self.proxy_usage(usage)
            protocol = self.proxy_protocol(PROTOCOL)
            thinking_native = {**thinking_native,
                               "gemini_thinking_level": self.gemini_thinking_level()}
            source = self.proxy_usage_source(source)
        self.frontier_finish(
            context,
            protocol=protocol,
            thinking_native=thinking_native,
            tools_disabled=TOOLS_DISABLED,
            source=source,
            parse_warnings=usage.pop("warnings"),
            **usage,
        )


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _is_usage(value: Any) -> bool:
    return isinstance(value, dict) and "inputTokens" in value and "outputTokens" in value


def _stream_usage(records: Any) -> list[dict[str, Any]]:
    """The ``{type: "usage", usage}`` chunks anywhere inside an attempt's stream records."""
    found: list[dict[str, Any]] = []
    stack = [records]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if item.get("type") == "usage" and _is_usage(item.get("usage")):
                found.append(item["usage"])
                continue
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


def dsh_usage(sessions: Path) -> dict[str, Any]:
    """Token counts from DSH's session logs (USAGE_SOURCE)."""
    warnings: list[str] = []
    records: list[dict[str, Any]] = []
    missing = 0
    files = sorted(Path(sessions).rglob("*.jsonl")) if Path(sessions).is_dir() else []
    for path in files:
        for event in read_jsonl(path):
            kind = event.get("type")
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            if kind in ("assistant/message", "compaction/summary"):
                if _is_usage(data.get("usage")):
                    records.append(data["usage"])
                elif kind == "assistant/message":
                    missing += 1
            elif kind == "assistant/attempt":
                records.extend(_stream_usage(data.get("stream")))
    compressed = sorted(Path(sessions).rglob("*.jsonl.zstd")) if Path(sessions).is_dir() else []
    if compressed:
        warnings.append(f"{len(compressed)} session log(s) left compressed (see {UNZSTD_LOG})")
    if not files:
        warnings.append("no session log found")
    if missing:
        warnings.append(f"{missing} assistant message(s) carry no usage; not counted")
    if not records:
        warnings.append("no usage record in the session logs")
    return _sum_usage(records, warnings)


def dsh_stdout_usage(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Token counts from the ``--json`` stream's step_end events (STDOUT_SOURCE)."""
    records = [
        event["usage"]
        for event in events
        if event.get("type") == "status" and event.get("phase") == "step_end"
        and _is_usage(event.get("usage"))
    ]
    warnings = [] if records else [f"no step_end usage in {OUTPUT_FILE}"]
    return _sum_usage(records, warnings)


def _sum_usage(records: list[dict[str, Any]], warnings: list[str]) -> dict[str, Any]:
    if not records:
        return {"n_input_tokens": None, "n_cache_read_tokens": None, "n_cache_write_tokens": None,
                "n_output_tokens": None, "n_reasoning_tokens": None, "n_requests": None,
                "harness_reported_cost_usd": None, "warnings": warnings}
    totals = {"inputTokens": 0, "cacheReadTokens": 0, "cacheWriteTokens": 0, "outputTokens": 0}
    complete = True
    reasoning: int | None = 0
    for usage in records:
        for name in totals:
            value = _int(usage.get(name, 0))
            if value is None:
                complete = False
            else:
                totals[name] += value
        value = _int(usage.get("reasoningTokens"))
        reasoning = None if value is None or reasoning is None else reasoning + value
    if not complete:
        warnings.append("a token count is missing or not a number; the totals are written as null")
    keep = (lambda name: totals[name] if complete else None)
    n_input = (
        totals["inputTokens"] + totals["cacheReadTokens"] + totals["cacheWriteTokens"]
        if complete else None
    )
    return {
        "n_input_tokens": n_input,
        "n_cache_read_tokens": keep("cacheReadTokens"),
        "n_cache_write_tokens": keep("cacheWriteTokens"),
        "n_output_tokens": keep("outputTokens"),
        "n_reasoning_tokens": reasoning,
        "n_requests": len(records),
        "harness_reported_cost_usd": None,
        "warnings": warnings,
    }
