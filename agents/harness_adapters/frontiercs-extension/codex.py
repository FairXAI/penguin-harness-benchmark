"""Optional execution features for codex; default behaviour is inherited unchanged."""
from __future__ import annotations

import json
from shlex import quote

from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harness_adapters.codex import FrontierCodex as StandardAgent, FrontierCodexOptions as StandardOptions
from harness_adapters.codex import CODEX_HOME, OUTPUT_FILE, PROVIDER_ID
from harness_adapters.common.runtime import GEMINI_PROXY_URL, PROXY_STOP
from .util.runtime import ExecutionOptions, ExecutionFeatures
from .util import checkpoint as ckpt
from .util.runtime import timed_base


class FrontierCodexOptions(ExecutionOptions, StandardOptions):
    pass


class FrontierCodex(ExecutionFeatures, StandardAgent):
    options_model = FrontierCodexOptions

    def config_toml(self) -> str:
        """The whole config.toml: the custom provider and the fixed settings."""
        profile = self.options.profile
        lines = [
            f"model = {json.dumps(profile.model_id)}",
            f"model_provider = {json.dumps(PROVIDER_ID)}",
            f"model_reasoning_effort = {json.dumps(self._thinking_native['reasoning_effort'])}",
            'web_search = "disabled"',
            "",
            f"[model_providers.{PROVIDER_ID}]",
            'name = "FrontierCS model gateway"',
            f"base_url = {json.dumps(GEMINI_PROXY_URL + '/v1' if self.via_proxy else getattr(self, "_timed_endpoint", profile.openai_base_url))}",
            'env_key = "OPENAI_API_KEY"',
            'wire_api = "responses"',
            "",
        ]
        return "\n".join(lines)

    async def _run_harness(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        if not self.extension_enabled:
            return await StandardAgent.run(self, instruction, environment, context)
        self._timed_endpoint = await timed_base(self, environment, self.options.profile.openai_base_url)
        key_file = await self.frontier_upload_secret(environment)
        prompt_file = await self.frontier_upload_instruction(environment, instruction)
        home = CODEX_HOME.as_posix()
        await self._upload_private(
            environment, CODEX_HOME, "config.toml", self.config_toml()
        )
        await self.frontier_inject(environment, CODEX_HOME / "skills", CODEX_HOME / "AGENTS.md")
        logs = self.environment_logs_dir.as_posix()
        if self.via_proxy:
            proxy_file = await self.frontier_upload_proxy(environment)
            start = self.proxy_start(proxy_file, key_file, "OPENAI_API_KEY")
            stop = f"{PROXY_STOP}; "
        else:
            start, stop = self.key_export("OPENAI_API_KEY", key_file), ""
        if ckpt.preserve_sessions(self):
            await self.exec_as_agent(environment, command=(
                f"mkdir -p {logs}/sessions; if test -d {home}/sessions && test ! -L {home}/sessions; "
                f"then rmdir {home}/sessions 2>/dev/null || true; fi; if test ! -e {home}/sessions; then "
                f"ln -s {logs}/sessions {home}/sessions; fi"))
        checkpoint = await ckpt.restore(self, environment, instruction, f"{home}/sessions")
        prompt = quote(ckpt.CONTINUE) if checkpoint else f'"$(cat {prompt_file})"'
        verb = "exec resume" if checkpoint else "exec"
        selector = checkpoint[0] + " " if checkpoint else ""
        codex = (
            f"{self.bin('codex')} {verb} --dangerously-bypass-approvals-and-sandbox "
            f"--skip-git-repo-check --model {self.options.profile.model_id} --json "
            f"--enable unified_exec -- {selector}{prompt} < /dev/null"
        )
        if checkpoint:
            codex = f"timeout -k 10 {checkpoint[1]}s {codex}"
        await self.exec_as_agent(
            environment,
            command=(
                start
                + f"{{ {self.soft_stop(codex)} 2>&1 | tee {logs}/{OUTPUT_FILE}; }}; {stop}"
                f"if [ ! -L {home}/sessions ]; then mkdir -p {logs} && rm -rf {logs}/sessions && "
                f"if [ -d {home}/sessions ]; then cp -R {home}/sessions {logs}/sessions; fi; fi"
            ),
            env={"CODEX_HOME": home},
        )

        await ckpt.readable(self, environment, f"{logs}/sessions")
