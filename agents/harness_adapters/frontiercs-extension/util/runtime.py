"""Shared extension options, request metering and current-attempt accounting."""
import shlex
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from harness_adapters.common.options import FrontierOptions, _host_path
from harness_adapters.common.runtime import RUN_DIR
from .checkpoint import attempt_usage


class MeasurementOptions(FrontierOptions):
    frontiercs_measurement_manifest: str | None = Field(default=None)

    @field_validator("frontiercs_measurement_manifest")
    @classmethod
    def _measurement_file(cls, value):
        value = _host_path(value, want_dir=False)
        if value:
            import_module("harness_adapters.frontiercs-common.workspace").read_manifest(value)
        return value


class MeasurementFeatures:
    async def run(self, instruction, environment, context):
        path = getattr(self.options, "frontiercs_measurement_manifest", None)
        if not path:
            return await self._run_harness(instruction, environment, context)
        workspace = import_module("harness_adapters.frontiercs-common.workspace")
        evidence = import_module("harness_adapters.frontiercs-common.evidence")
        manifest = workspace.read_manifest(path)
        try:
            await workspace.prepare(self, environment, manifest)
            return await self._run_harness(instruction, environment, context)
        finally:
            # A collector failure must never replace the original solver failure.
            try:
                await evidence.export_answers(self, environment, manifest)
            except Exception as exc:
                self.logs_dir.mkdir(parents=True, exist_ok=True)
                (self.logs_dir / "measurement-export-error.txt").write_text(str(exc))


class ExecutionOptions(MeasurementOptions):
    record_request_timing: bool = Field(default=False)
    preserve_sessions: bool = Field(default=False)
    retry_transport_errors: bool = Field(default=False, description="DSH transport retries only.")
    resume_from_trial: str | None = Field(
        default=None, description="Explicit completed Harbor trial export to continue."
    )

    @field_validator("resume_from_trial")
    @classmethod
    def _checkpoint_directory(cls, value):
        return _host_path(value, want_dir=True)

    @model_validator(mode="after")
    def _resume_accounting(self):
        if self.resume_from_trial and self.frontiercs_measurement_manifest:
            raise ValueError("measurement cannot resume a previous session")
        if self.resume_from_trial:
            self.preserve_sessions = True
            # Non-DSH transcripts contain inherited usage; meter this attempt separately.
            self.record_request_timing = True
        return self


async def timed_base(agent, environment, upstream):
    if not upstream or not agent.options.record_request_timing or agent.via_proxy:
        return upstream
    addr = urlsplit(upstream)
    if addr.scheme != "https" or not addr.hostname:
        raise ValueError("request timing requires an HTTPS model endpoint")
    helper = Path(__file__).with_name("latency.cjs")
    script = await agent._upload_private(environment, RUN_DIR, helper.name, helper.read_text())
    node = (agent.prefix / "node/bin/node").as_posix()
    ready = (RUN_DIR / "request-meter.port").as_posix()
    log = (agent.environment_logs_dir / "llm-http.jsonl").as_posix()
    command = (
        f"nohup {node} {script} {shlex.quote(upstream)} {log} {ready} </dev/null >/dev/null 2>&1 & "
        f"for i in $(seq 1 50); do if test -s {ready}; then cat {ready}; exit 0; fi; sleep .1; done; exit 1"
    )
    result = await environment.exec(command=command)
    port = int(result.stdout.strip())
    if not 1 <= port <= 65535:
        raise ValueError("invalid trial meter port")
    return f"http://127.0.0.1:{port}{addr.path}"


class ExecutionFeatures(MeasurementFeatures):
    @property
    def extension_enabled(self):
        opts = self.options
        return bool(opts.record_request_timing or opts.preserve_sessions
                    or opts.resume_from_trial or opts.retry_transport_errors)

    async def install(self, environment):
        if self.HARNESS != "dsh" and self.options.retry_transport_errors:
            raise ValueError("retry_transport_errors is supported only by the DSH extension")
        await super().install(environment)

    def frontier_finish(self, context, **kwargs):
        if (self.HARNESS != "dsh" and not self.via_proxy
                and (self.logs_dir / "checkpoint-source.json").is_file()):
            usage = attempt_usage(self.logs_dir)
            kwargs["parse_warnings"] = [*(kwargs.get("parse_warnings") or []),
                                        *usage.pop("warnings")]
            kwargs.update(usage, source="current-attempt gateway usage")
        return super().frontier_finish(context, **kwargs)
