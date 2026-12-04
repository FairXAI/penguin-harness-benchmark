# Optional execution features

All new execution code lives here. The standard DSH, Pi, Codex, Claude Code and
shared runtime remain unchanged. These adapters subclass the standard adapters;
with every extension option disabled, `run()` delegates directly to the original.
There are no Task 2/Task 6 names, results-directory triggers, fixed model profiles,
lane numbers or gateway hosts in the implementation.

## One checkout for every task

Replace `{repo_root}` with your checkout directory and `{projects_root}` with
your selected Penguin projects directory. These placeholders contain no local username.

Use `{repo_root}/agents/harbor.sh` in place of
`uvx --from harbor==0.23.0 harbor`. It selects this checkout's `agents/` before
any inherited `PYTHONPATH`, independently of the current working directory.
The wrapper accepts all Harbor arguments unchanged; tasks, models, bundles and
output locations remain explicit caller inputs. It does not launch a run on its own.

Standard entry points still work, for example `harness_adapters.dsh:FrontierDSH`.
For optional features, choose one of:

| Harness | Extension entry point |
|---|---|
| DSH | `harness_adapters.frontiercs-extension.dsh:FrontierDSH` |
| Pi | `harness_adapters.frontiercs-extension.pi:FrontierPi` |
| Codex | `harness_adapters.frontiercs-extension.codex:FrontierCodex` |
| Claude Code | `harness_adapters.frontiercs-extension.claude_code:FrontierClaudeCode` |

The hyphenated directory is loaded by Harbor through `importlib`. Inside Python
code use `importlib.import_module("harness_adapters.frontiercs-extension.dsh")`;
a literal `from ...frontiercs-extension... import ...` is not valid Python syntax.

Keep the same task, model, bundle and other `--ak` arguments as the existing run.
Add only the features needed:

| Option | Default | Behaviour |
|---|---|---|
| `--ak record_request_timing=true` | false | Write `llm-http.jsonl`. DSH uses a Node diagnostic hook; the other direct clients use a local HTTPS forwarding meter. Gemini keeps its existing proxy and usage log. |
| `--ak preserve_sessions=true` | false | Preserve native session exports for later continuation; Codex writes sessions into the exported log directory while running. DSH uses its existing end-of-run session export. |
| `--ak retry_transport_errors=true` | false | DSH only: retry the same session after transport/timeout/503 failures, at most twice, within the existing time budget. Other adapters reject this option. |
| `--ak resume_from_trial=/absolute/path/to/previous/trial` | none | Restore the selected conversation and exported `/app/submission`, then continue with the original time budget minus previous attempts. Enables session preservation and attempt accounting. |

Checkpoint selection is explicit. The source must have finished exporting and
match the task configuration, harness/version, model profile, instruction,
bundle and initial Agent State. An invalid or exhausted checkpoint raises an
error instead of silently starting again. No neighbouring jobs are searched.
Only exported submission files and sessions are restored, not arbitrary workspace
files. DSH restoration also requires `zstd` on the host. Direct metering for Pi,
Codex and Claude Code requires an HTTPS model endpoint.

Credentials continue to use the existing `models.yaml` profile's `api_key_env`.
For lane credentials, the launcher can explicitly read its chosen project:

```bash
export GATEWAY_API_KEY="$(python3 "{repo_root}/agents/harness_adapters/frontiercs-extension/util/project_key.py" \
  "{projects_root}" --provider deepseek --model-id deepseek-flash)"
```

Use the variable named by your profile. The helper never infers a lane from the
job directory or environment. Do not run it uncaptured if its output could be logged.

Existing external scripts and archived `.harbor/adapters/` snapshots are not
rewritten by this wrapper. New launches must use this wrapper, or explicitly set
`PYTHONPATH={repo_root}/agents`, to select this checkout.
Historical results and their recorded import paths remain historical evidence.

## Verification

From this checkout's `agents/`, with the existing external secret scanner configured:

```bash
PYTHONPATH=. uvx --from harbor==0.23.0 --with pytest==9.2.0 python -m pytest -q \
  harness_adapters/tests harness_adapters/frontiercs-extension/tests
```

Tests exercise ordinary paths and both historical task-directory names, option
validation, request-timing setup, Gemini routing, checkpoint compatibility and
accounting. They use fixture data and mocked container execution, not paid model calls.

## File layout

Adapter entry points stay at the top level. Shared execution helpers and the scripts
uploaded into task containers live in `util/`; public Harbor entry points are unchanged.

- `dsh.py`, `pi.py`, `codex.py`, `claude_code.py`: the four adapter entry points.
- `util/checkpoint.py`: checkpoint validation, budget accounting and session restoration.
- `util/runtime.py`: options, shared execution checks, meter startup and usage accounting.
- `util/dsh_resume.py`: standalone DSH retry helper uploaded into the task container.
- `util/latency.cjs`, `util/dsh_request_timing.cjs`: container-side Node helpers; one is a proxy,
  the other a preload hook, so their entry points remain separate.
- `util/project_key.py`: standalone credential reader for launchers.
- `__init__.py`, `util/__init__.py`, `tests/test_execution.py`, `README.md`: package, tests and documentation.
