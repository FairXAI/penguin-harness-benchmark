"""FrontierPenguin: the existing PenguinAgent with the shared options and outputs (SPEC 5.1).

    export PYTHONPATH=<this repository>/agents
    harbor run -p <task> -a harness_adapters.penguin:FrontierPenguin -m <provider>/<model_id> \\
        --ak models_file=<host models.yaml> --ak model_profile=<profile> \\
        --ak install_bundle=<bundle from make_install_bundle.sh> --ak harness_version=<its version>

``agents/penguin_agent/`` is not changed (R4). On top of PenguinAgent this class:

- pins the options the fairness rules fix: ``run_timeout=task``, so ``penguin run`` stops at
  the shared soft stop (its abort_wait_sec 90 s + CLEANUP_MARGIN_SEC 120 s is D-16's 210 s
  margin, I7); ``max_turns=-1`` (I8); ``penguin_version`` = ``harness_version``; no prompt
  template (I2);
- checks before installing that ``-m``, the models.yaml profile and the host PenguinHarness
  entry agree: the same ``<provider>/<model_id>``, the entry's base_url is one of the
  profile's URLs, and the entry's key is the value of the profile's ``api_key_env``
  (compared in memory, never printed; R9's scans look for that variable's value). The
  parent then copies the entry into the container as before (D-28);
- writes the output cap into the copied entry as ``max_tokens``, which PenguinHarness 0.2.20
  prefers over the State's ``model.max_tokens`` (penguin-core ``dist/index.js:16894``):
  ``--ak max_output_tokens``, else the profile's ``max_output_tokens`` (D-18, I9);
- puts the shared time-budget note, with {minutes} filled in, before the instruction (D-17);
- runs `common.inject.check_agent_state` on ``agent_state_tar`` before it is installed;
- replaces the installed ``helper.mjs`` with a copy whose max_turns retry also waits for the
  503 penguin-server 0.2.20 answers while starting (``HELPER_RETRY_LINE``, T63a) and for a
  refused connection before it listens (``HELPER_PUT_LINE``, T63 A4);
- after the run writes usage.json (cost recomputed from models.yaml) and harness_meta.json,
  replaces the parent's ``cost_usd`` and ``model_usage`` with the recomputed ones, and sets
  ``metadata["infra_error"]`` when the run never reached the model (run.sh's
  ``server_failed`` or ``config_failed``). The token counts are re-read from
  ``penguin cost --by session``: the parent turns a missing field into 0
  (``agents/penguin_agent/agent.py:367-368``), usage.json needs null (SPEC 6);
- scrubs the whole trial directory with `common.scrub.scrub_dir` (the key's value and the
  scanner's patterns, SPEC 5.3 step 8) after the parent's literal-only scrub, and again at
  process exit for what the verifier writes; the report goes to ``metadata["log_scrub"]``.

``skill_dir`` and ``inject_dir`` are refused: pack them into an ``agent_state_tar`` with
``python -m harness_adapters.common.pack_state`` (T89), which builds the State's AGENTS.md
the way the other adapters build their instruction file. PenguinHarness 0.2.20 has no web tool to turn off: its built-in
tools are read_file, edit_file, write_file, exec_command, input_command, run_subagent and
input_subagent (penguin-core ``dist/index.js``, ``defaultBuiltinTools``), and run.sh passes
``--approve allow-all``.
"""

from __future__ import annotations

import atexit
import hmac
import math
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from pydantic import Field, model_validator

from harness_adapters.common.inject import AgentState, check_agent_state
from harness_adapters.common.meta import (
    SOFT_STOP_MARGIN_SEC,
    adapter_git_commit,
    build_meta,
    effective_work_sec,
    harbor_agent_timeout_sec,
    render_time_budget_note,
    sha256_text,
    write_meta,
)
from harness_adapters.common.models import ModelProfile, read_api_key
from harness_adapters.common.options import FrontierOptions
from harness_adapters.common.scrub import scrub_dir
from harness_adapters.common.thinking import native
from harness_adapters.common.usage import apply_to_context, build_usage, write_usage
from penguin_agent.agent import (
    ASSETS,
    CLEANUP_MARGIN_SEC,
    PREFIX,
    PenguinAgent,
    PenguinOptions,
    _read_json,
    _usage_groups,
)

HARNESS = "penguin"
# PenguinOptions' default abort_wait_sec; with CLEANUP_MARGIN_SEC it is SOFT_STOP_MARGIN_SEC.
PENGUIN_ABORT_WAIT_SEC = 90
# run.sh's statuses for a run that never reached the model (docs/notes/penguin_agent.md 7).
INFRA_STATUSES = ("server_failed", "config_failed")
# PenguinAgent's helper.mjs retries a 404 from the Agent config API while the server creates
# the stock Agent, but not the 503 penguin-server 0.2.20 answers while its platform is still
# starting ("penguin-server is starting", retry-after 1; penguin-server dist/index.js,
# src/hmr/starting.ts). `server status` already says running then, and under load the gap
# lasts seconds: T63a's first trial ended in config_failed (put_status and get_status 503).
# The container gets a copy of the helper that waits for that 503 the same way.
HELPER_RETRY_LINE = "      if (put.status !== 404) break;\n"
HELPER_RETRY_FIXED = (
    "      if (put.status !== 404 && put.status !== 503) break;  "
    "// FrontierPenguin: 0.2.20 answers 503 while starting\n"
)
# Earlier still, server.lock can name the port before the server accepts connections; fetch
# then throws ("fetch failed") and the helper gave up at once: T63 A4 (t63-a4-penguin-0-1,
# three trials starting together, load 10) ended in config_failed with that error. The copy
# retries a refused PUT within the same one-minute loop.
HELPER_PUT_LINE = (
    '      put = await api(root, "PUT", configPath, { config: { maxTurns: Number(value) } });\n'
)
HELPER_PUT_FIXED = (
    "      try {\n"
    '        put = await api(root, "PUT", configPath, { config: { maxTurns: Number(value) } });\n'
    "      } catch (err) {  // FrontierPenguin: the server may not accept connections yet\n"
    "        if (attempt === 59) throw err;\n"
    "        await sleep(1000);\n"
    "        continue;\n"
    "      }\n"
)
HELPER_PATCHES = ((HELPER_PUT_LINE, HELPER_PUT_FIXED), (HELPER_RETRY_LINE, HELPER_RETRY_FIXED))

USAGE_SOURCE = (
    "penguin cost --by session (penguin-cost-by-session.json, read by PenguinAgent): "
    "n_input = cacheRead + cacheWrite, as 0.2.20's cacheWrite is the uncached input "
    "(penguin-core usageToTokenCounts: cache_write = prompt_tokens); n_cache_read = cacheRead; "
    "n_output = output (thoughts + response tokens); no separate cache-write count"
)


def patched_helper(source: Path = ASSETS / "helper.mjs") -> str:
    """PenguinAgent's helper.mjs with the max_turns retry also covering a refused connection
    and the starting 503 (HELPER_PATCHES)."""
    text = source.read_text(encoding="utf-8")
    for line, fixed in HELPER_PATCHES:
        if text.count(line) != 1:
            raise RuntimeError(
                f"{source} changed: FrontierPenguin expects each of its max_turns retry lines "
                "exactly once"
            )
        text = text.replace(line, fixed)
    return text


class FrontierPenguinOptions(FrontierOptions, PenguinOptions):
    """The shared options (common.options) on top of PenguinAgent's own. Where both define a
    field, the shared definition wins (it comes first in the MRO)."""

    run_timeout: str | None = Field(
        default="task",
        description="Fixed to task: the shared soft stop (D-16, I7). Any other value is refused.",
    )
    max_turns: int | None = Field(
        default=-1, description="Fixed to -1, no turn cap (I8). Any other value is refused."
    )

    @model_validator(mode="after")
    def _fixed_for_fairness(self) -> FrontierPenguinOptions:
        if self.run_timeout != "task":
            raise ValueError(
                "run_timeout must be task: every harness stops at the shared soft stop (D-16, I7)"
            )
        if self.max_turns != -1:
            raise ValueError("max_turns must be -1: no harness has a turn cap (I8)")
        if self.abort_wait_sec != PENGUIN_ABORT_WAIT_SEC:
            raise ValueError(
                f"abort_wait_sec must stay {PENGUIN_ABORT_WAIT_SEC}: with PenguinAgent's "
                f"{CLEANUP_MARGIN_SEC} s cleanup it makes the shared {SOFT_STOP_MARGIN_SEC} s "
                "soft-stop margin (D-16)"
            )
        # Harbor passes version=None when no version was asked for.
        if self.version is not None and self.version != self.harness_version:
            raise ValueError("version must equal harness_version when given")
        if "penguin_version" in self.model_fields_set and self.penguin_version != self.harness_version:
            raise ValueError("penguin_version must equal harness_version when given")
        self.penguin_version = self.harness_version
        if self.prompt_template_path is not None or self.config is not None:
            raise ValueError(
                "prompt_template_path and config are not allowed: every harness gets the same "
                "instruction and its stock configuration (I2)"
            )
        if self.skill_dir is not None or self.inject_dir is not None:
            raise ValueError(
                "skill_dir and inject_dir are not supported by FrontierPenguin; pack them "
                "into an agent_state_tar with python -m harness_adapters.common.pack_state"
            )
        return self


class FrontierPenguin(PenguinAgent):
    """PenguinAgent with the shared options, checks and outputs (module docstring)."""

    options_model = FrontierPenguinOptions
    options: FrontierPenguinOptions

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._note_template = self.options.time_budget_note
        self._thinking_native = native(HARNESS, self.options.thinking)
        if self._thinking_native != {"thinking": self.options.thinking}:
            raise ValueError(
                "thinking_map.yaml must map PenguinHarness's levels to its own thinking option"
            )
        self._max_output_tokens: int | None = None
        self._protocol: str | None = None
        self._state: AgentState | None = None
        self._instruction: str | None = None
        self._note: str | None = None

    @staticmethod
    def name() -> str:
        return "frontier-penguin"

    def model_key(self) -> str:
        """``<provider>/<model_id>`` of model_profile: what ``-m`` must be."""
        profile = self.options.profile
        return f"{profile.provider}/{profile.model_id}"

    # -- before the install ------------------------------------------------------------------

    def check_run_inputs(self) -> None:
        """Refuse a run that would not be fair or comparable, before anything is installed."""
        profile = self.options.profile
        if self.model_name != self.model_key():
            raise ValueError(
                f"-m must be {self.model_key()}, the provider/model_id of model_profile "
                f"{profile.name}"
            )
        cap = self.options.max_output_tokens or profile.max_output_tokens
        if cap is None:
            raise ValueError(
                f"no output-token cap: set --ak max_output_tokens or max_output_tokens of "
                f"profile {profile.name} in models_file (D-18)"
            )
        self._max_output_tokens = cap
        work = effective_work_sec(harbor_agent_timeout_sec(self.trial_dir))
        if self.run_timeout_sec() != work:
            raise RuntimeError(
                "PenguinAgent's run_timeout=task and the shared soft stop disagree; "
                "check SOFT_STOP_MARGIN_SEC against PenguinAgent's margins (D-16)"
            )
        if self.options.agent_state_tar is not None:
            self._state = check_agent_state(self.options.agent_state_tar, self.options.thinking)

    async def install(self, environment: BaseEnvironment) -> None:
        self.check_run_inputs()
        await super().install(environment)
        helper = patched_helper()
        with tempfile.TemporaryDirectory(prefix="frontier-penguin-") as tmp:
            local = Path(tmp) / "helper.mjs"
            local.write_text(helper, encoding="utf-8")
            await environment.upload_file(local, str(PREFIX / "helper.mjs"))
        await self.exec_as_root(environment, command=f"chmod 644 {PREFIX}/helper.mjs")

    def _host_model(self) -> tuple[dict[str, Any], dict[str, str]]:
        entry, sources = super()._host_model()
        if self._max_output_tokens is None:
            raise RuntimeError("check_run_inputs() must run before the host entry is read")
        profile = self.options.profile
        self._protocol = entry_protocol(entry, profile)
        entry_key = entry.get("api_key")
        key = read_api_key(profile)
        if not (
            isinstance(entry_key, str)
            and hmac.compare_digest(entry_key.encode("utf-8"), key.encode("utf-8"))
        ):
            raise ValueError(
                f"the host PenguinHarness entry for {self.model_key()} does not use the key in "
                f"${profile.api_key_env}; give it that key, so the log scrub and the secret "
                "scan look for the key the run uses (R9)"
            )
        entry = dict(entry)
        entry["max_tokens"] = self._max_output_tokens
        return entry, sources

    # -- the run -----------------------------------------------------------------------------

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        work = self.run_timeout_sec()
        self._instruction = instruction
        self._note = render_time_budget_note(self._note_template, work)
        # PenguinAgent puts options.time_budget_note before the instruction as given.
        self.options.time_budget_note = self._note
        await super().run(instruction, environment, context)

    # -- after the run -----------------------------------------------------------------------

    def populate_context_post_run(self, context: AgentContext) -> None:
        super().populate_context_post_run(context)
        # PenguinAgent keys model_usage by `penguin cost --by model`'s groups.
        reported = sorted((context.model_usage or {}).keys())
        metadata = dict(context.metadata or {})
        warnings = []
        totals, missing = session_totals(self.logs_dir)
        if totals is None:
            warnings.append("penguin-cost-by-session.json missing or unreadable: no token counts")
            totals = dict.fromkeys(SESSION_FIELDS)
        else:
            metadata["requests"] = totals["requests"]
            if missing:
                warnings.append(
                    "penguin-cost-by-session.json: " + ", ".join(missing)
                    + " missing or not a number in a session group; written as null"
                )
        cache_read, cache_write = totals["cacheRead"], totals["cacheWrite"]
        if reported and reported != [self.model_key()]:
            warnings.append(
                f"penguin cost --by model lists {len(reported)} model key(s), not just -m; "
                "all tokens are counted under -m"
            )
        profile = self.options.profile
        usage = build_usage(
            harness=HARNESS,
            profile=profile,
            price_table_version=self.options.models.price_table_version,
            source=USAGE_SOURCE,
            # cacheWrite is the input that missed the cache (notes 11): input = read + write.
            n_input_tokens=(
                None if cache_read is None or cache_write is None else cache_read + cache_write
            ),
            n_cache_read_tokens=cache_read,
            n_cache_write_tokens=None,
            n_output_tokens=totals["output"],
            n_requests=totals["requests"],
            harness_reported_cost_usd=context.cost_usd,
            parse_warnings=warnings,
        )
        write_usage(self.logs_dir, usage)
        apply_to_context(context, usage, self.model_key())

        status = metadata.get("status")
        metadata["infra_error"] = (
            f"penguin run did not reach the model ({status})" if status in INFRA_STATUSES else None
        )
        metadata["time_budget_note"] = self._note
        metadata["max_output_tokens"] = self._max_output_tokens
        metadata["cost_source"] = "recomputed from models_file (usage.json)"
        if self._instruction is None or self._protocol is None:
            metadata["harness_meta"] = "not written: the run did not start"
        else:
            write_meta(self.logs_dir, self._meta())
            metadata["harness_meta"] = "written"
        metadata["log_scrub"] = self._scrub_trial()
        context.metadata = metadata

    def _scrub_trial(self) -> dict[str, Any]:
        """SPEC 5.3 step 8 over the trial directory, now and again at process exit."""
        secrets = tuple(self._secrets)
        atexit.register(_scrub_quietly, self.trial_dir, secrets)
        try:
            report = scrub_dir(self.trial_dir, secrets)
        except OSError as exc:
            return {"ok": False, "failed": [f".: cannot scrub ({type(exc).__name__})"]}
        return {
            "ok": report.ok,
            "files_scanned": report.files_scanned,
            "files_changed": report.files_changed,
            "literal_hits": report.literal_hits,
            "pattern_hits": dict(report.pattern_hits),
            "failed": report.failed,
        }

    def _meta(self) -> dict[str, Any]:
        state = self._state
        injected: dict[str, Any] = {}
        if state is not None:
            injected = {
                "agent_state_tar_sha256": state.sha256,
                "reader_note_sha256": (
                    None if state.reader_note is None else sha256_text(state.reader_note)
                ),
                # PenguinHarness runs the whole State.
                "agent_state_not_applied": [],
            }
        return build_meta(
            harness=HARNESS,
            harness_version=self.options.harness_version,
            install_bundle_sha256=self._bundle_sha256,
            adapter_git_commit=adapter_git_commit(),
            profile=self.options.profile,
            protocol=self._protocol,
            thinking_level=self.options.thinking,
            thinking_native=self._thinking_native,
            max_output_tokens=self._max_output_tokens,
            run_timeout_sec=self.run_timeout_sec(),
            instruction=self._instruction,
            time_budget_note=self._note,
            turn_cap=None,
            auto_approve=True,
            tools_disabled=[],
            mcp_servers=[],
            injected=injected,
        )


SESSION_FIELDS = ("cacheRead", "cacheWrite", "output", "requests")


def session_totals(logs: Path) -> tuple[dict[str, int | None] | None, list[str]]:
    """Totals of ``penguin cost --by session``'s groups, one field at a time.

    Returns (None, []) when the file is missing or unreadable, as PenguinAgent decides it.
    A total is None when some group lacks that field or holds something other than a finite
    number; the list names those fields.
    """
    groups = _usage_groups(_read_json(Path(logs) / "penguin-cost-by-session.json"))
    if groups is None:
        return None, []
    totals: dict[str, int | None] = {}
    missing = []
    for name in SESSION_FIELDS:
        values = [group.get(name) for group in groups]
        if all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            for v in values
        ):
            totals[name] = sum(int(v) for v in values)
        else:
            totals[name] = None
            missing.append(name)
    return totals, missing


def _scrub_quietly(root: Path, secrets: tuple[str, ...]) -> None:
    try:
        scrub_dir(root, secrets)
    except OSError:
        pass


def entry_protocol(entry: dict[str, Any], profile: ModelProfile) -> str:
    """The wire protocol of the host entry, from which of the profile's URLs it uses.

    The entry must name its base_url explicitly and it must be the profile's
    ``anthropic_base_url`` (anthropic-messages) or ``openai_base_url`` (openai-responses for a
    responses client type, else openai-chat); only host names appear in errors.
    """
    base = entry.get("base_url")
    if not isinstance(base, str) or not base.strip():
        raise ValueError(
            f"the host PenguinHarness entry has no base_url; it must use one of the URLs of "
            f"profile {profile.name}"
        )
    base = base.strip().rstrip("/")
    if profile.anthropic_base_url and base == profile.anthropic_base_url.rstrip("/"):
        return "anthropic-messages"
    if profile.openai_base_url and base == profile.openai_base_url.rstrip("/"):
        client = str(entry.get("client_type") or "").lower()
        return "openai-responses" if "responses" in client else "openai-chat"
    raise ValueError(
        f"the host PenguinHarness entry's base_url (host {urlsplit(base).hostname}) is neither "
        f"openai_base_url nor anthropic_base_url of profile {profile.name}"
    )
