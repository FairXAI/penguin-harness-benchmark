"""Optional execution features for dsh; default behaviour is inherited unchanged."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harness_adapters.dsh import FrontierDSH as StandardAgent, FrontierDSHOptions as StandardOptions
from harness_adapters.dsh import DSH_HOME, PATCH_FILE, KEY_VARIABLE, UNZSTD_SCRIPT, UNZSTD_LOG, OUTPUT_FILE, USAGE_SOURCE, STDOUT_SOURCE, PROTOCOL, TOOLS_DISABLED, dsh_stdout_usage, _is_usage, _stream_usage, _sum_usage
from harness_adapters.common.runtime import PROXY_STOP, RUN_DIR, read_jsonl
from .util.runtime import ExecutionOptions, ExecutionFeatures
from .util.checkpoint import restore_dsh


class FrontierDSHOptions(ExecutionOptions, StandardOptions):
    pass


class FrontierDSH(ExecutionFeatures, StandardAgent):
    options_model = FrontierDSHOptions

    async def _run_harness(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        if not self.extension_enabled:
            return await StandardAgent.run(self, instruction, environment, context)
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
        launch_env = {"DSH_HOME": home}
        if not self.via_proxy and self.options.record_request_timing:
            hook = Path(__file__).parent / "util" / "dsh_request_timing.cjs"
            preload = await self._upload_private(environment, RUN_DIR, hook.name, hook.read_text())
            endpoint = urlsplit(self.options.profile.anthropic_base_url)
            launch_env.update(
                NODE_OPTIONS=f"--require={preload}",
                FCS_LLM_TIMING_PATH=f"{logs}/llm-http.jsonl",
                FCS_LLM_TIMING_ORIGIN=f"{endpoint.scheme}://{endpoint.netloc}",
            )
        node = (self.prefix / "node" / "bin" / "node").as_posix()
        dsh = (
            f"{self.bin('dsh')} --profile headless --patch {patch_file} --json "
            f"--permission-mode danger-full-access"
        )
        if self.options.retry_transport_errors or self.options.resume_from_trial:
            helper = Path(__file__).parent / "util" / "dsh_resume.py"
            remote = await self._upload_private(environment, RUN_DIR, helper.name, helper.read_text())
            checkpoint = await restore_dsh(self, environment, instruction)
            launch_env["FCS_DSH_RETRY_TRANSPORT"] = "1" if self.options.retry_transport_errors else "0"
            dsh = f"python3 {remote} {prompt_file} {dsh}"
            if checkpoint:
                launch_env["FCS_DSH_RESUME_SESSION"] = checkpoint["session_id"]
                remaining = self._work_sec - checkpoint["prior_agent_s"]
                dsh = f"timeout -k 10 {remaining}s {dsh}"
        else:
            dsh += f" - < {prompt_file}"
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
            env=launch_env,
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


def dsh_usage(sessions: Path) -> dict[str, Any]:
    """Token counts from DSH's session logs (USAGE_SOURCE)."""
    warnings: list[str] = []
    records: list[dict[str, Any]] = []
    missing = 0
    files = sorted(Path(sessions).rglob("*.jsonl")) if Path(sessions).is_dir() else []
    marker = Path(sessions).parent / "checkpoint-source.json"
    inherited = json.loads(marker.read_text())["inherited_seq"] if marker.is_file() else {}
    for path in files:
        for event in read_jsonl(path):
            if event.get("seq", -1) <= inherited.get(path.parent.name, -2):
                continue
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
