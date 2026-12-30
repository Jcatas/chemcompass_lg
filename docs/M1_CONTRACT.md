# M1 — Interface contract of the agent layer

## 1. Stage table (single source of truth: `domain/stages.py`)

| Stage | Module CLI | Depends on | Timeout | Paid | Long |
|---|---|---|---|---|---|
| smiles | chemistry_checker/check.py | — | 900 s | no | no |
| cas | chemistry_checker/check.py | smiles | 7200 s | no | yes |
| suppliers | supplier_finder/find.py | cas | 7200 s | no | yes |
| askcos | synthesis_planner/plan.py | suppliers | 28800 s | no | yes |
| routes | synthesis_planner/plan.py | askcos | 3600 s | no | yes |
| conditions | synthesis_planner/plan.py | routes | 7200 s | no | yes |
| format | route_selector/select_routes.py | conditions | 1800 s | no | no |
| paroutes | route_selector/select_routes.py | format | 1800 s | no | no |
| selector | route_selector/select_routes.py | paroutes | 7200 s | **yes** | yes |

`suppliers → askcos` is an **ordering** edge. Stage 3's input is still exactly Stage 2's
`02_cas/no_cas.txt`; Stage 2b never rewrites it.

## 2. Tool result (every business tool returns this)

```json
{
  "job_id": "job-1a2b3c4d5e6f",
  "state": "succeeded|failed|blocked|running|pending|cancelled",
  "result_summary": {"stages": {"smiles": {"state": "succeeded", "attempts": 1,
                                            "duration_s": 0.21, "error_code": null}},
                      "budget_used": 0.0},
  "artifact_ids": ["5f0c…"],
  "validation": {"stage": "smiles", "ok": true, "detail": null,
                  "validator": "chemcompass._safe_stage_check", "checked_at": "…"},
  "error_code": null
}
```

`state` is the release vocabulary. `validation.validator` names the authority that produced
the verdict — always the release, never the agent.

## 3. Error taxonomy and retry policy

| Category | Example | Retried? | Job state |
|---|---|---|---|
| `input_error` | manifest missing, bad SMILES column | no | failed / blocked |
| `dependency_missing` | ASKCOS `:9100` refused, credentials absent | no (blocked) | blocked |
| `transient` | timeout, `429`, connection reset | yes — 1 graph retry + `max_attempts` (2) in the store | failed, then blocked on exhaustion |
| `validation_failed` | CLI rc=0 but validator refuses the output | **never auto-relaxed** | failed |
| `compute_failed` | any other non-zero exit | no | failed |
| `budget_blocked` | paid stage over budget | no | blocked |
| `config_missing` | a tool variable still at its shipped placeholder (`CHEMCOMPASS_BIND_ROOT`, …) | no | blocked |
| `operator_opt_in_required` | release asks before slow web scans | no (re-run after opting in) | blocked |
| `fallback_scan_running` | a detached LookChem/ChemicalBook scan is in flight | no (re-run later) | blocked |
| `scheduler_conflict` | `pipeline_observer.py --auto` is alive | no | blocked |
| `cancelled` | operator cancel | no | cancelled |

Retry budget is counted in the job store (`executions.attempts`), not in the graph, so it
survives restarts and cannot be reset by replaying a checkpoint.

## 4. Queue contract

| Concept | Implementation |
|---|---|
| durable item | `queue` table: `pending → claimed → succeeded/failed/blocked/cancelled` |
| atomic claim | single `UPDATE … WHERE state='pending'` after a `SELECT … LIMIT 1`; stale claims reclaimed only when the owning pid is gone or the claim is older than `--stale-after` |
| one item per (job, stage) | partial unique index `queue_open_item` on open states |
| worker | separate process: `python -m chemcompass.worker --once/--poll` |
| workflow dispatch | `dispatch="queue"`: the node enqueues, waits for the row to finish, then reads the verdict back from the store |
| retry budget | `executions.failures` (failed only); blocked states never spend it, so opt-in / running-scan pauses stay re-runnable |
| cancel | `cancel --job-id`: queue items → cancelled, running executions → cancelled, `SIGTERM`→`SIGKILL` to the compute process group |

## 5. Execution key (idempotency)

```
exec_key = sha256(project_id | run_id | stage | work_dir | input_signature | code_version)[:32]
input_signature = sha256 over the upstream stage's indexed artifacts (path, count, bytes)
code_version    = sha256(entry .py file)[:12]
```

Consequences, all covered by tests:

- same data, same code → replay attaches to the finished execution (`cached: true`);
- upstream artifact set changes → new key, stage re-runs;
- stage implementation edited → new key, stage re-runs;
- a fresh `JobService` in a new process still sees the cached verdict.

## 6. Completion gate (see `docs/GATES.md`)

```
advance = orchestrator validator AND the Observer's own stage check
```

Both are called per stage; disagreement is `gate_disagreement` (terminal). The Observer's
table in `shared/pipeline_observer.py` is the authoritative list of per-stage conditions and
is read through `compute/probe_observer_gate.py` rather than re-implemented.

## 7. Layer rules

1. `compute/` never imports release modules into the agent process — subprocess only.
2. `application/` may not declare a stage complete; it only forwards the validator's answer.
3. `workflows/` may not branch on logs or exit codes; it branches on `StageOutcome`.
4. `agent/` may not receive file paths from the model; paths come from the store/workspace.
5. Nothing in this layer writes into `chemcompass_release/`.
6. Only this layer launches compute; an auto-advancing Observer blocks every launch
   (`scheduler_conflict`).
