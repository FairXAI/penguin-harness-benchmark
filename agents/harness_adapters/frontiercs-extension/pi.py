"""Optional execution features for pi; default behaviour is inherited unchanged."""
from __future__ import annotations

import json
from shlex import quote

from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harness_adapters.pi import FrontierPi as StandardAgent, FrontierPiOptions as StandardOptions
from harness_adapters.pi import PI_DIR, PI_API, PROVIDER_ID, OUTPUT_FILE
from harness_adapters.common.runtime import GEMINI_PROXY_URL, PROXY_STOP
from .util.runtime import ExecutionOptions, ExecutionFeatures
from .util import checkpoint as ckpt
from .util.runtime import timed_base


class FrontierPiOptions(ExecutionOptions, StandardOptions):
    pass


class FrontierPi(ExecutionFeatures, StandardAgent):
    options_model = FrontierPiOptions

    def models_json(self) -> str:
        profile = self.options.profile
        level = self._thinking_native["thinking"]
        model = {
            "id": profile.model_id,
            "reasoning": True,
            "maxTokens": self._max_output_tokens,
            # Pi's level -> the provider value of the unified level (module docstring).
            "thinkingLevelMap": {level: self.options.thinking},
        }
        config = {
            "providers": {
                PROVIDER_ID: {
                    "baseUrl": GEMINI_PROXY_URL + "/v1" if self.via_proxy else getattr(self, "_timed_endpoint", profile.openai_base_url),
                    "apiKey": "$OPENAI_API_KEY",
                    "api": PI_API,
                    "models": [model],
                }
            }
        }
        return json.dumps(config, indent=2) + "\n"

    async def _run_harness(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        if not self.extension_enabled:
            return await StandardAgent.run(self, instruction, environment, context)
        self._timed_endpoint = await timed_base(self, environment, self.options.profile.openai_base_url)
        key_file = await self.frontier_upload_secret(environment)
        prompt_file = await self.frontier_upload_instruction(environment, instruction)
        await self._upload_private(environment, PI_DIR, "models.json", self.models_json())
        await self.frontier_inject(environment, PI_DIR / "skills", PI_DIR / "AGENTS.md")
        logs = self.environment_logs_dir.as_posix()
        checkpoint = await ckpt.restore(self, environment, instruction, f"{logs}/pi/sessions")
        prompt = quote(ckpt.CONTINUE) if checkpoint else f'"$(cat {prompt_file})"'
        selector = f"--session {checkpoint[0]} " if checkpoint else ""
        pi = (
            f"{self.bin('pi')} --print --mode json --session-dir {logs}/pi/sessions "
            f"--provider {PROVIDER_ID} --model {self.options.profile.model_id} "
            f"--thinking {self._thinking_native['thinking']} "
            f"{selector}{prompt} < /dev/null"
        )
        if checkpoint:
            pi = f"timeout -k 10 {checkpoint[1]}s {pi}"
        piped = (
            f"{self.soft_stop(pi)} 2>&1 | grep --line-buffered -v "
            f"'\"type\":\"message_update\"' | tee {logs}/{OUTPUT_FILE}"
        )
        if self.via_proxy:
            proxy_file = await self.frontier_upload_proxy(environment)
            command = (self.proxy_start(proxy_file, key_file, "OPENAI_API_KEY")
                       + f"{piped}; FCS_RC=$?; {PROXY_STOP}; exit $FCS_RC")
        else:
            command = self.key_export("OPENAI_API_KEY", key_file) + piped
        await self.exec_as_agent(
            environment,
            command=command,
            env={"PI_CODING_AGENT_DIR": PI_DIR.as_posix()},
        )

        await ckpt.readable(self, environment, f"{logs}/pi/sessions")
