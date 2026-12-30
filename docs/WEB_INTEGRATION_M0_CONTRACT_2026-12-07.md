# Web integration M0 contract

Version: 1.0. Date: 2026-12-07. Status: M0 interface and contract; NOT an M1 Web rollout.

This contract defines the LG Python adapter for Web deployments. Verify the controller
cutover, job mapping and event bridge before enabling LG-backed Web execution.

## 1. Frozen decisions

1. Use an **in-process Python adapter** at `chemcompass.webapi`. M1 does not add an LG HTTP server.
2. An LG run is a project/run with a fixed stage plan. A Web job remains a **stage submission**.
   A particular Web job pins a particular LG queue item; it is not the run's aggregate result.
3. Keep the Web's nine state names. Derive them from a pinned queue item's lifecycle and outcome,
   with separate cause and error-code fields. Do not create new states for budget/authentication.
4. v1 is **local, single-operator only**. Bind services to loopback; remote use goes through an
   authenticated SSH tunnel. `X-Actor` is an audit label, not authentication. A11 is deferred to
   a real identity/authorization milestone and must pass before any shared/public deployment.
5. The LG integration owner defines the GuestGen job/validated-output contract. The Web owner
   consumes it. Until that adapter exists, publish an explicit `guestgen.available=false` with
   reason `not_implemented`; do not infer availability from a missing tool or process.

## 2. Identity and mapping

| Identity | Meaning / owner |
|---|---|
| Web project ID | Existing Web project; mapped to a safe LG project ID |
| LG run ID | Persisted batch/plan identity; server-generated and stable on confirmation replay |
| `lg_job_id` | One LG run obligation: `spec.stages`, aggregate result and run-wide cancellation |
| `(lg_job_id, stage)` | A live stage view, whose latest request may change after a retry |
| `queue_item_id` | One durable stage submission; can finish without launching a compute attempt |
| execution attempt | A particular compute claim; a cache hit or precondition block is different |
| Web job ID | Existing browser/API stage-job identity, mapped to one pinned queue item |
| `request_id` | Stable confirmation/action ID; replay must return the same queue item after finish |

M1 adds a Web-side mapping equivalent to:

```text
web_job_lg_links(
    web_job_id PRIMARY KEY,
    lg_runtime_id,
    lg_job_id,
    stage,
    queue_item_id,
    request_id,
    UNIQUE(lg_runtime_id, queue_item_id)
)
```

The logical stage is `(lg_job_id, stage)`, but history needs `queue_item_id` too. A deliberate
retry creates a new request ID and, after the old item closes, a new queue item/Web job row.
Replaying an old confirmation returns the old row even after success, failure or cancellation.
Two confirmations that attach to the same open queue item attach to the same Web row.

The adapter's `web_stage_submissions` table lives in LG's existing `jobs.sqlite`. It is only a
durable idempotency receipt, not a second task store. Receipt + queue insert + enqueue event commit
together. A Web database crash after enqueue can recover the same mapping by replaying the same
request ID. Reusing that ID for a different run/stage returns `idempotency_conflict`.

All Web processes and LG workers use one server-configured runtime directory per deployment.
The browser cannot select a runtime path, arbitrary workspace, interpreter or command.

## 3. Non-blocking entry points

`submit_and_run(dispatch="queue")` is STILL BLOCKING: its graph calls `wait_for_item` after
enqueueing each stage. It must not be called by an HTTP handler to get a quick 202 response.
Neither `wait_for_item`, `run_stage`, `graph.invoke` nor the conversational assistant's blocking
execution tools belong in that request path.

M1 uses two small persistence operations:

```python
from chemcompass.webapi import build_web_api

# Created once from deployment configuration, not from an HTTP request body.
api = build_web_api(runtime=deployment_runtime)
run = api.submit_run(
    project_id=mapped_project_id,
    run_id=persisted_run_id,
    request="Extract structures",
    stages=("smiles",),
)
submission = api.enqueue_stage(
    project_id=mapped_project_id,
    lg_job_id=run.lg_job_id,
    stage="smiles",
    request_id=persisted_confirmation_id,
)
# Persist/find the Web mapping and return its Web job ID (HTTP 202), without waiting.
```

An independently supervised `chemcompass.cli --runtime ... worker` executes the existing queue.
`submit_run` does not plan with an LLM, launch a process or enqueue a whole plan. `enqueue_stage`
submits exactly one stage. M1 only exposes the one-stage `smiles` slice. A later multi-stage
coordinator runs outside the HTTP request and advances only after the preceding stage passes.
Do not eagerly queue every stage of a plan in the Web request.

### Adapter surface

| Method | Contract |
|---|---|
| `submit_run` | Validate identifiers/ordered contiguous stage scope; persist/attach an LG run |
| `enqueue_stage` | Persist one stage submission with durable confirmation replay; no computation |
| `stage_status` | Read exactly `(project, LG run, stage, queue item)`; never substitute latest history |
| `run_status` | Read the LG aggregate publication; not the status of a particular Web attempt |
| `approve_stage` | Reuse LG approvals; an approval does not enqueue work or establish a Web user identity |
| `cancel_run` | Explicit whole-run cancellation, including all owned stage work |
| `cancel_stage_attempt` | M1 single-stage runs only; refuse multi-stage scope rather than cancel siblings |
| `events_since` | Internal ascending LG event feed for the Web projector; not a browser SSE endpoint |

`WebAPIError.code` is stable and English; the Web translates it to its HTTP error contract and i18n.
The adapter checks project/run ownership consistency. It does not authenticate the caller.
The Web must retain its logging redaction and response filtering when exposing adapter results.

Cancellation of a finished pinned item is a no-op. In a multi-stage run the existing LG primitive
can cancel the WHOLE run, not one stage. A future Web button must either explicitly confirm that
whole-run scope or add a separately tested stage-cancellation primitive; it cannot silently map
an old single-stage cancel endpoint to `cancel_run`.

## 4. Exact state mapping

The adapter returns `core_state`, `web_state`, `blocked_cause`, `error_code` and the pinned queue
identity. It does not use the run's aggregate state to label a Web attempt.

| Queue/outcome evidence | Web state | Cause / retained error |
|---|---|---|
| queue `pending` | `queued` | No compute has been claimed |
| queue `claimed`, no compute PID | `preparing` | Worker owns the submission |
| queue `claimed`, compute PID recorded | `running` | Compute was spawned |
| validated `succeeded` outcome on that item | `succeeded` | Passing validation required |
| `failed`, error `stage_timeout` | `timed_out` | Worker timeout/termination, not an HTTP wait timeout |
| other `failed` | `failed` | Preserve exact error code |
| `cancelled` item | `cancelled` | Cancellation takes precedence |
| `blocked`, `approval_required` | `awaiting_confirmation` | `approval_required` |
| `blocked`, `operator_opt_in_required` | `awaiting_confirmation` | `operator_opt_in` |
| `blocked`, `stage_budget_exhausted` / `budget_exhausted` | `awaiting_confirmation` | `stage8_budget` |
| `blocked`, `credentials_missing` / `config_missing` | `blocked` | `config_missing`; retain exact error code |
| `blocked`, `prerequisite_not_ready` or `askcos_unreachable` | `blocked` | `dependency_not_met` |
| `blocked`, `scheduler_conflict` | `blocked` | `scheduler_conflict` |
| `blocked`, `fallback_scan_running` | `blocked` | `scan_running` |
| `blocked`, `scan_blocked` | `blocked` | `scan_blocked` |
| other `blocked` | `blocked` | `unknown`; preserve error code for recovery guidance |
| closed item with unusable/missing outcome | `failed` | `invalid_queue_outcome`; never reuse an earlier success |

`queue_wait_timeout` alone is not a worker timeout and must not become `timed_out`.
The existing Web `web_state_from_core` remains the UI vocabulary authority; M1 makes its cause
normalization agree with this table and adds contract parity tests, not new state names.

An LG aggregate publication may still describe the last attempt while a new queue item is
pending. The pinned attempt view is authoritative for the Web job row. An older Web attempt can
remain historically successful even when a later attempt fails; its validation timestamp is kept.

## 5. Single-controller deployment

Disable the legacy Web worker for LG-backed projects. Run the Web API, the LG worker and the
Web projector as separate processes. Use the same runtime for all three and align the compute
interpreter and core override according to the [deployment settings](../README.md#use).

Apply these checks before cutover or rollback.

1. Old Web worker startup/claim paths refuse LG-owned work. Freeze the engine choice server-side,
   and filter claim queries as well as startup. Keep legacy historical rows readable.
2. LG stage launch rejects an active legacy Web execution controller for the same deployment,
   analogous to the existing Observer `--auto` guard. Merely stopping today's PID is insufficient.
3. Use a shared deployment ownership mechanism or equivalent mutual exclusion, with checks at
   both execution boundaries. Process detection must verify identity/scope rather than match any
   unrelated Python worker. Do not rely solely on UI flags or a preflight check vulnerable to a
   second controller starting later.
4. Tests start/imitate the legacy claimant and prove zero LG compute launches; reverse tests prove
   that the legacy claimant cannot consume an LG-owned request. Keep the Observer conflict test.
5. A cutover/rollback must not leave both engines enabled for the same workspace. Record the
   selected engine and do not bypass controller guards to make an acceptance test pass.

During a legacy-worker handover, wrap the legacy worker's execution in
`chemcompass.application.lease.worker_lease()`.

```python
from chemcompass.application.lease import worker_lease

with worker_lease():
    run_job(...)
```

Configure both controllers on the same host to use the same lease path with
`CHEMCOMPASS_LEGACY_WORKER_LEASE`. The default is `legacy_worker.lease` in the configured LG
runtime. The lease is refreshed every third of its 300-second lifetime and removed on exit. LG
blocks its own launches while the lease is fresh and the worker PID is alive.

## 6. One browser event log

Reuse `backend/app/api/sse.py`: browser event IDs remain `job_events.seq`; `Last-Event-ID` keeps
its existing meaning. The browser never receives LG event IDs as a second stream cursor.

M1 introduces a projector with durable LG source offsets and a uniqueness constraint equivalent
to `(lg_runtime_id, lg_event_id, web_job_id)`. In one Web transaction it updates the projection,
appends the Web event and advances the offset. Delivery is at-least-once; replay is deduplicated.
Creating a mapping after its LG item finishes must still initialize the Web row from a pinned
snapshot rather than miss an already-acknowledged source event.

Project the terminal state from `stage_attempt_finished`. LG writes the event with its
`queue_item_id` in the same transaction as the terminal queue state, including cancellation
before a worker claims the item. The compute event `stage_finished` can arrive before that
transaction. Test this ordering to verify the Web row reaches its terminal state.

The internal `events_since` is ascending, paginated and project-scoped; unlike the existing
`events(limit=...)` recent-history helper it cannot drop old events on a long run.

## 7. Approval and budget boundaries (M2)

Reuse LG `approvals`, queue outcomes and core `08_route_selector_pro/retry_plan.json`. Project
`attempted/succeeded/failed/budget_skipped/remaining/auth_error` directly; do not recalculate
remaining evaluations in JavaScript. Get route totals from the matching core manifest/report.
If reports are missing or belong to different manifest/config versions, show unavailable/stale,
not invented zeroes.

The existing approval row is stage-scoped. It does not by itself bind a per-confirmation model
configuration or spending cap. M2 must add/verify that scope and propagate the approved request
cap into the worker/core; a React card or `JobService.budget_units` is not a per-model-call meter.
Do not enable paid execution based on this M0 wrapper alone.

Both future assistant actions and button actions must call this same service/confirmation path.
The assistant cannot introduce a direct `run_stage` path around queueing, approvals or cutover.

## 8. Corrected acceptance gates

| ID | Required assertion |
|---|---|
| A06 | With the same source, model, endpoint, prompt and cache configuration, six valid scores remain reusable. On a healthy-provider fixture with no early error/cancel, new request count is exactly `min(cap, 207)`. Also test cache invalidation when bound inputs/config change. Fault tests allow early stop and never exceed the cap. |
| A09 | Every one of 71 routes has three valid, matching evaluations; analysis succeeds; final tables/ranking and the Stage 8 validator pass. With 213 responses but failed analysis, the stage stays failed and no final ranking is advertised. |
| A10 | Existing SSE sequence/Last-Event-ID works after LG-to-Web projection; retries/crashes do not duplicate events or skip queue completion. |
| A11 | Deferred for local-only v1. Passing requires real authenticated identity plus project authorization before shared/public deployment; `X-Actor` does not count. |
| A12 | Explicit capability source says unavailable until the LG GuestGen adapter is implemented and tested. |
| M1-C1 | Legacy Web worker cannot claim LG-owned work; LG refuses legacy controller overlap; Observer guard still passes. |
| M1-C2 | One-stage Web submission returns without a compute wait, external LG worker executes, refresh finds the same Web job/mapping and validation. |
| M1-C3 | Confirm replay after worker completion returns the original queue item; a new deliberate retry preserves historical Web job rows. |

## 9. Handoff and remaining work

- M0 delivered here: Python facade, durable confirmation replay, pinned state projection, source
  event feed and tests, including actual mol100 Stage 1 with a separate one-shot worker.
- Web owner (M1): mapping migration, route wiring, projector, old-worker disable/claim exclusion,
  nine-state contract parity and local-only deployment enforcement.
- LG owner (M1): reverse controller exclusion and the queue-completion publication boundary.
- M2: approval/budget scope and core counter projection.
- M3: CopilotKit over the same business tools, never a second execution path.
- M4/M5: result pages, ranking, deployment; all added user-facing text uses i18n with English and
  Chinese resources. Real authentication is a separate prerequisite for external/shared release.
- GuestGen: separate adapter milestone; no capability advertisement before it is implemented.

No model calls, credential rotation, full Stage 8 rerun or production worker cutover is required
to test or import this M0 interface.
