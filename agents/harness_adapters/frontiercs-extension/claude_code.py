"""Optional execution features for claude_code; default behaviour is inherited unchanged."""
from __future__ import annotations

from pathlib import PurePosixPath
from shlex import quote

from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harness_adapters.claude_code import FrontierClaudeCode as StandardAgent, FrontierClaudeCodeOptions as StandardOptions
from harness_adapters.claude_code import OUTPUT_FILE, TOOLS_DISABLED
from harness_adapters.common.runtime import GEMINI_PROXY_URL, PROXY_STOP
from .util.runtime import ExecutionOptions, ExecutionFeatures
from .util import checkpoint as ckpt
from .util.runtime import timed_base


class FrontierClaudeCodeOptions(ExecutionOptions, StandardOptions):
    pass


class FrontierClaudeCode(ExecutionFeatures, StandardAgent):
    options_model = FrontierClaudeCodeOptions

    async def _run_harness(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        if not self.extension_enabled:
            return await StandardAgent.run(self, instruction, environment, context)
        profile = self.options.profile
        self._timed_endpoint = await timed_base(self, environment, self.options.profile.anthropic_base_url)
        key_file = await self.frontier_upload_secret(environment)
        prompt_file = await self.frontier_upload_instruction(environment, instruction)
        model = profile.model_id
        config_dir = (self.environment_logs_dir / "sessions").as_posix()
        env = {
            "CLAUDE_CONFIG_DIR": config_dir,
            "ANTHROPIC_BASE_URL": GEMINI_PROXY_URL if self.via_proxy else getattr(self, "_timed_endpoint", profile.anthropic_base_url),
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
            "CLAUDE_CODE_SUBAGENT_MODEL": model,
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(self._max_output_tokens),
            # The parent's run settings (claude_code.py run()).
            "FORCE_AUTO_BACKGROUND_TASKS": "1",
            "ENABLE_BACKGROUND_TASKS": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "IS_SANDBOX": "1",
        }
        await self.exec_as_agent(
            environment,
            command=(
                "mkdir -p $CLAUDE_CONFIG_DIR/debug $CLAUDE_CONFIG_DIR/projects/-app "
                "$CLAUDE_CONFIG_DIR/shell-snapshots $CLAUDE_CONFIG_DIR/statsig "
                "$CLAUDE_CONFIG_DIR/todos $CLAUDE_CONFIG_DIR/skills"
            ),
            env=env,
        )
        config = PurePosixPath(config_dir)
        await self.frontier_inject(environment, config / "skills", config / "CLAUDE.md")
        effort = self._thinking_native["reasoning_effort"]
        checkpoint = await ckpt.restore(self, environment, instruction, f"{config_dir}/projects/-app")
        tail = (f"--resume {checkpoint[0]} --print {quote(ckpt.CONTINUE)} < /dev/null"
                if checkpoint else f"--print < {prompt_file}")
        claude = (
            f"{self.bin('claude')} --verbose --output-format=stream-json "
            f"--permission-mode=bypassPermissions --effort {effort} "
            f"--disallowedTools {','.join(TOOLS_DISABLED)} {tail}"
        )
        if checkpoint:
            claude = f"timeout -k 10 {checkpoint[1]}s {claude}"
        log = (self.environment_logs_dir / OUTPUT_FILE).as_posix()
        if self.via_proxy:
            proxy_file = await self.frontier_upload_proxy(environment)
            command = (
                self.proxy_start(proxy_file, key_file, "ANTHROPIC_API_KEY")
                + f"{self.soft_stop(claude)} 2>&1 | tee {log}; FCS_RC=$?; {PROXY_STOP}; "
                "exit $FCS_RC"
            )
        else:
            command = (
                self.key_export("ANTHROPIC_API_KEY", key_file)
                + f"{self.soft_stop(claude)} 2>&1 | tee {log}"
            )
        await self.exec_as_agent(environment, command=command, env=env)

        await ckpt.readable(self, environment, f"{config_dir}/projects")
