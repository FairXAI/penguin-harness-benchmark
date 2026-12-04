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

## Experiment names

Use `util/experiment_name.py` for every new experiment's output path:

```text
<runs-root>/<harness>/<rsi-method>-<model>/T<task>--rsi<iterations>--<MMDD-HHMM>-r<run-index>/
```

`model` is the configured nickname: `deepseek-flash` → `ds`,
`gemini-4-hydrogen` → `gm4`, and `gpt-6.2-sol` → `gpt62`.
Provider-prefixed model IDs also work. Use `claudecode` in paths;
`claude_code` remains the configuration value and is normalized by the helper.
The task prefix is uppercase `T`; use double hyphens before `rsi` and the stamp.
Baseline requires `rsi0`. For RSI methods, the number is the configured maximum
update count, not the repetition index or the number of inner measurements.

```bash
python3 "{repo_root}/agents/harness_adapters/frontiercs-extension/util/experiment_name.py" \
  --method skilladam --harness penguin --problem 309 --model deepseek/deepseek-flash \
  --rsi-iterations 2 --stamp 1204-1430 --run-index 1
# penguin/skilladam-ds/T309--rsi2--1204-1430-r1

python3 "{repo_root}/agents/harness_adapters/frontiercs-extension/util/experiment_name.py" \
  --method baseline --harness penguin --problem 212 --model openai/gpt-6.2-sol \
  --rsi-iterations 0 --stamp 1204-1919 --run-index 1
# penguin/baseline-gpt62/T212--rsi0--1204-1919-r1
```

The CLI defaults to `--format path`, returning the relative three-level path.
Python callers use `experiment_path(...)` for that path and `experiment_name(...)`
for only the leaf name. Set Harbor's top-level `--job-name` to the leaf name
(`T212--rsi0--1204-1919-r1`) and `-o` to `<experiment-directory>/harbor`.
The CLI also accepts `--format name` for that leaf name; never use a relative path
containing slashes as a Harbor job name.

Without `--stamp`, the helper uses the current UTC minute (`MMDD-HHMM`). For three
independent runs in one batch, pass the same stamp and indices 1, 2 and 3.
Create each experiment directory exclusively (fail if it exists) before preparing
its State. Keep logs, State snapshots, all measured Skill versions and their
solutions inside it. New online RSI runs validate the output suffix against the
harness, method, model, task and configured update count before creating output.
Baseline launchers use this same helper. Internal measurement IDs remain scoped
inside the experiment directory; they are not separate top-level experiments.
The helper never starts a run or migrates results. Existing running experiments
and historical paths remain untouched; rename them separately after completion.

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
- `util/experiment_name.py`: model nicknames, short UTC batch stamps and run indices.
- `__init__.py`, `util/__init__.py`, `tests/test_execution.py`, `README.md`: package, tests and documentation.

## Independent RSI measurement

The new `penguin:FrontierPenguin` and the four existing extensions accept the optional
`frontiercs_measurement_manifest=/absolute/manifest.json` argument. The
[online RSI evaluator](../../frontiercs-online-rsi/README.md) generates the manifest
and explicitly selects the extension entry point.

Shared hooks check C_init, read-only task mounts and empty session directories before
the native solver runs. `continue_code` imports only the specified answer snapshot.
After the solver exits or raises an exception, configured answer paths are exported
before container teardown. Final scores are collected separately after the Harbor
verifier finishes; the last online submission score is not used as the final score.

Measurement cannot be combined with `resume_from_trial`. The Penguin extension only
adds checks and exports; native installation, run commands, timeouts and usage accounting
remain handled by `FrontierPenguin`.

### Penguin entry points and compatibility

| Purpose | Harbor `-a` entry point | Behaviour |
|---|---|---|
| Standard benchmarks | `harness_adapters.penguin:FrontierPenguin` | Uses the standard solver without loading FrontierCS extension or audit modules. |
| Historical Test-All runs | `harness_adapters.penguin_recorded:FrontierPenguinRecorded` | Preserves the fixed input-mount and path-visibility audit; requires the corresponding task layout. |
| FrontierCS independent RSI measurement | `harness_adapters.frontiercs-extension.penguin:FrontierPenguin` | Checks the workspace and exports answers when `frontiercs_measurement_manifest` is supplied; otherwise delegates directly to the standard solver. |

`penguin_recorded.py` remains independent of `frontiercs-common`, preserving historical
audit behaviour when measurement code is refactored. Add new adaptations in the extension
directory; standard benchmarks can keep their existing entry points.
