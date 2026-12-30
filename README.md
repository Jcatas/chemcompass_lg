# chemcompass_lg — LangChain agent + LangGraph workflow over the ChemCompass core

**The compute core is bundled** in the source checkout and the Python wheel. LG executes each
stage in a separate compute process through its module CLI and verifies completion with the
core's validator and Observer check.

```
 web / CLI / future API
        │
   LangChain agent        request → structured plan → tool calls → explanation
        │
   LangGraph workflow     order, branch, pause/resume, finite retries, checkpoints
        │
   application (JobService)   submit, claim, classify, status     ← idempotency lives here
        │
   compute adapter         subprocess → module CLI → validator
        │
   ChemCompass core        chemistry_checker · supplier_finder · synthesis_planner · route_selector
```

## What this layer guarantees

| Guarantee | Where it is enforced |
|---|---|
| A stage is complete only if the validator **and** the Observer's stage check agree | `ReleaseCompute.gate` → `probe_validate.py` + `probe_observer_gate.py` |
| One controller launches stage compute | The [controller guard](docs/GATES.md#3-single-controller) blocks conflicting schedulers |
| Replaying a workflow never re-runs a finished stage | unique `exec_key` in `jobs.sqlite` (`JobStore.claim_execution`) |
| Data-integrity failures are never "fixed" by relaxing a check | `ErrorCategory.VALIDATION_FAILED` is terminal; retries only for `TRANSIENT` |
| A pause is not a failure | `blocked` state, recorded as an event and reported as `blocked` |
| One job cannot read another job's files | workspace per (project, run); one subprocess per stage |
| No model key is required for planning or for the free stages | `RulePlanner` + `ScriptedAssistant` fall back deterministically |
| Work survives an API restart; a cancelled job stops running | durable queue + worker process; cancel signals the compute process group |

## Install

Use Linux and Python 3.11 or newer. Install the agent and core dependencies together:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[compute,dev]'
```

The same interpreter runs the agent and compute by default. If RDKit and the other compute
dependencies are installed in a separate environment, use that environment's Python through
`CHEMCOMPASS_COMPUTE_PYTHON`. Add the `browser` extra and install Chromium when using
the optional browser-based lookup tools.

Use `CHEMCOMPASS_AGENT_RUNTIME` to share a writable runtime across the CLI, Web API and workers.
A source checkout defaults to `./runtime` at the checkout root. An installed wheel uses
`$XDG_STATE_HOME/chemcompass/runtime` or `~/.local/state/chemcompass/runtime`.

The default core root is `chemcompass.core.ROOT`. An explicit Python API argument or
`CHEMCOMPASS_PROJECT` selects an alternative core. `CHEMCOMPASS_CODE_ROOT` can override
the selected core's `code/` directory.

The core includes the pipeline, validators, local CAS cache and mol100 input fixtures. Set up the
ASKCOS service for retrosynthesis and configure the local recommender for conditions using
`CHEMCOMPASS_ASKCOS_URL`, `CHEMCOMPASS_ASKCOS_PYTHON` and `CHEMCOMPASS_ASKCOS_RECOMMENDER`.
Stage 7 needs `CHEMCOMPASS_PAROUTES_TEMPLATES` and `CHEMCOMPASS_BIND_ROOT`. Stage 8 uses the
operator's model profile and approval.

## Use

```bash
# plan only (deterministic planner when no model is configured)
python -m chemcompass.cli plan --request "check what we can buy, then pick the top five routes" --from suppliers --to selector

# extract SMILES from the bundled mol100 inputs
SAMPLE=$(python -c 'from chemcompass.core import ROOT; print(ROOT / "examples/mol100")')
export CHEMCOMPASS_STAGE1_MANIFEST="$SAMPLE/source_manifest.json"
export CHEMCOMPASS_STAGE1_INPUT_ROOT="$SAMPLE/input"
python -m chemcompass.cli run --request "extract molecules from the SDF" --project mol100 --run-id r1 --from smiles --to smiles

# durable queue: enqueue, then run a worker in another process
python -m chemcompass.cli enqueue --request "..." --project mol100 --run-id r1 --from smiles --to cas
python -m chemcompass.cli worker --poll 1          # separate process

python -m chemcompass.cli run ... --dispatch queue # workflow submits and waits
python -m chemcompass.cli cancel --job-id <job-id> # kills the compute process group

# pause before the paid stage, then resume
python -m chemcompass.cli run ... --gated --to selector
python -m chemcompass.cli resume --thread-id <job-id> --approve

# status / validator
python -m chemcompass.cli status --job-id <job-id>
python -m chemcompass.cli validate --stage smiles --work-dir <workspace>
```

A Web deployment adds one more process: the Web's own projector
(`python -m app.worker.projector`, in the `chemcompass-web` repository). Three processes, three
jobs -- web API (reads and submits), this worker (executes), projector (writes the Web's stage
state). Without the projector every LG stage stays `queued` on the Web board forever, because no
one copies the verdicts across.

The Web API and worker must share the runtime, compute interpreter and any core override:

| Meaning | Native name here | The Web passes |
|---|---|---|
| runtime directory | `CHEMCOMPASS_AGENT_RUNTIME` | `CHEMCOMPASS_LG_RUNTIME` |
| optional core override | `CHEMCOMPASS_PROJECT` | `CHEMCOMPASS_LG_PROJECT_ROOT` |
| interpreter with RDKit | `CHEMCOMPASS_COMPUTE_PYTHON` | `CHEMCOMPASS_LG_COMPUTE_PYTHON` |

Since 2026-12-11 either name works for either process (`env.ENV_ALIASES`): setting only the Web's
names and starting a worker by hand used to leave it polling a different runtime with an
interpreter that has no RDKit, reported as `compute_failed` with a nested `ModuleNotFoundError`.

The Web API can import an installed LG wheel. When using source checkouts instead, set
`CHEMCOMPASS_LG_SRC` to the LG checkout's `src/` directory. Leave the optional core override blank
to use the bundled core. Set Web's `CHEMCOMPASS_WEB_CORE_ROOT` separately when Web needs the core
for health checks, export provenance or legacy execution.

## Your model API

Configure your own base URL, model and masked API key. The CLI and Python API do not silently
use developer keys, home credential files or OpenAI/DeepSeek environment fallbacks.

```bash
python -m chemcompass.cli --runtime ./runtime model-api configure
python -m chemcompass.cli --runtime ./runtime model-api show  # metadata only
python -m chemcompass.cli --runtime ./runtime model-api test  # one explicit minimal request
```

Named/versioned profiles bind to jobs and are resolved independently by workers. Without a
profile, deterministic planning still works; scoring pauses with `credentials_missing`.
See [User model API configuration](docs/USER_MODEL_API.md) for Python use, task binding, private
storage, migration and protocol limits.

Direct Stage 8 scripts accept the three Stage 8 environment variables. Generate an env
file from a saved model profile with `tools/stage8_env.py`.

```bash
eval "$(python tools/stage8_env.py)"           # CHEMCOMPASS_STAGE8_API_URL / _API_KEY / _MODEL
python tools/stage8_env.py --print-model       # what would be used
python tools/stage8_env.py --write runtime/stage8.env   # 0600 file to `source` in scripts
source runtime/stage8.env                      # what the retest scripts should use
python -m chemcompass.cli --runtime ./runtime model-api import-stage8-env # explicit LG import
```

## Language policy

The public surface is **English only**: CLI help, error codes, docs, tool descriptions and
explanations. A chemist may still phrase a request in Chinese — that vocabulary is data, kept in
one place (`src/chemcompass/agent/aliases.py`), so a Chinese request for
"check what we can buy" maps to the same stage as the English one. Enforce it anywhere:

```bash
python tools/check_english.py .                    # this package
python tools/check_english.py ../chemcompass-web/backend/app --allow ''   # any tree
```

## Tests

```bash
python -m pytest -q
```

The mol100 integration tests use the bundled fixtures and the configured compute interpreter.
They skip if RDKit is unavailable. To run the core regression tests in a separate test process,
use an interpreter with the compute dependencies and pytest installed:

```bash
python -m pytest -q src/chemcompass/core/code
```

The core's standalone scripts retain their original module names, so run their tests separately
from the LG suite.

## Docs

- [Stage validation and controller policy](docs/GATES.md)
- [Agent interface contract](docs/M1_CONTRACT.md)
- [Configure a model API](docs/USER_MODEL_API.md)
- [Web integration and worker cutover](docs/WEB_INTEGRATION_M0_CONTRACT_2026-12-07.md)
- [Web model configuration contract](docs/WEB_MODEL_API_BYOK_CONTRACT_2026-12-07.md)
- [Record and verify a local integration baseline](docs/INTEGRATION_BASELINE.md)
