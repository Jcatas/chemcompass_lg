"""Trusted, in-process Web adapter; no HTTP server and no compute in a request.

Run identity and stage-attempt identity are deliberately different. A Web attempt pins a
queue item, never the latest execution of a run. The Web database owns its Web IDs and SSE
sequence; this adapter exposes LG IDs and an internal, replayable event feed.

The small adapter-owned SQLite table makes a confirmation replay durable even AFTER a worker
finishes. Its insert and the queue insert share a transaction in the existing LG job store.
No second queue or execution controller is introduced. Do not enable Web execution routes
until the M1 legacy-worker cutover and reverse controller guard have both been implemented.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from pydantic import BaseModel, Field, ValidationError

from .domain.models import StageOutcome, ValidationReport
from .domain.stages import STAGE_ORDER
from .infrastructure.db import now
from .application.scan_watch import owned_and_shared
from .services import build_services, safe_identifier, validate_stage_env

CONTRACT = "chemcompass.webapi/1"
WEB_STATES = ("queued", "preparing", "running", "awaiting_confirmation", "blocked",
              "succeeded", "failed", "cancelled", "timed_out")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_stage_submissions (
    project_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    queue_item_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, request_id)
);
"""


class WebAPIError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class RunRef(BaseModel):
    contract: str = CONTRACT
    lg_job_id: str
    project_id: str
    run_id: str
    stages: list[str]
    created: bool


class StageRef(BaseModel):
    contract: str = CONTRACT
    lg_job_id: str
    stage: str
    queue_item_id: int
    request_id: str
    reused: bool


class StageView(BaseModel):
    contract: str = CONTRACT
    lg_job_id: str
    stage: str
    queue_item_id: int
    queue_state: str
    core_state: str
    web_state: str
    blocked_cause: str | None = None
    error_code: str | None = None
    detail: str | None = None
    validation: ValidationReport | None = None
    artifact_ids: list[str] = Field(default_factory=list)
    exec_key: str | None = None
    generation: int | None = None


def web_state_from_outcome(state: str, error_code: str | None = None) -> tuple[str, str | None]:
    """Keep the Web's nine states; recovery reasons are causes, not extra states."""
    if state == "failed" and error_code == "stage_timeout":
        return "timed_out", None
    if state == "blocked":
        if error_code in ("approval_required", "operator_opt_in_required"):
            return "awaiting_confirmation", "approval_required" if error_code == "approval_required" else "operator_opt_in"
        if error_code in ("stage_budget_exhausted", "budget_exhausted"):
            return "awaiting_confirmation", "stage8_budget"
        if error_code in ("credentials_missing", "config_missing"):
            return "blocked", "config_missing"
        if error_code == "prerequisite_not_ready":
            return "blocked", "dependency_not_met"
        if error_code == "scheduler_conflict":
            return "blocked", "scheduler_conflict"
        if error_code == "askcos_unreachable":
            # The service is down: an obstacle with a recovery step, not a data failure.
            return "blocked", "dependency_not_met"
        if error_code == "scan_blocked":
            # A site refused one CAS and the release will not hammer it again. The operator is given
            # the recovery command; the page must show an obstacle, not a failed stage.
            return "blocked", "scan_blocked"
        if error_code == "fallback_scan_running":
            # Nobody is waiting for a yes here: a detached scan owns the work, and the correct
            # action is to wait. Reported as an obstacle WITH its cause, never as `unknown`.
            return "blocked", "scan_running"
        return "blocked", "unknown"
    mapping = {"pending": "queued", "running": "running", "succeeded": "succeeded",
               "failed": "failed", "cancelled": "cancelled"}
    if state not in mapping:
        raise WebAPIError("invalid_state", "Unknown LG outcome state")
    return mapping[state], None


class WebAPI:
    """Server-side facade. ``project_id`` must come from a trusted Web project mapping.

    Project matching is an ownership consistency check, NOT user authentication. The caller
    owns identity, project access, action confirmation and the legacy-worker cutover.
    """

    def __init__(self, services):
        self.services = services
        with self._connection(write=True) as conn:
            conn.execute(_SCHEMA)

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator:
        # Same SQLite file, connection policy and durable queue as JobStore. A private
        # connection is needed to publish queue+confirmation atomically, not two commits.
        conn = self.services.store._connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _job(conn, project_id: str, lg_job_id: str):
        row = conn.execute("SELECT * FROM jobs WHERE job_id=? AND project_id=?",
                           (lg_job_id, project_id)).fetchone()
        if row is None:
            raise WebAPIError("job_not_found", "No run in this project")
        return row

    @staticmethod
    def _stage(job, stage: str) -> None:
        if stage not in STAGE_ORDER or stage not in json.loads(job["spec_json"])["stages"]:
            raise WebAPIError("stage_not_in_job_scope", "Stage is outside the run's declared scope")

    def attempt_workspace(self, *, project_id: str, lg_job_id: str) -> str:
        """The directory THIS attempt's stages wrote into.

        The Web reads artifacts from it (report, result bundles) instead of guessing a path: in LG
        mode the compute workspace belongs to the LG runtime, not to the Web's project directory.
        """
        with self._connection() as conn:
            job = self._job(conn, project_id, lg_job_id)
        return str(job["work_dir"])

    def model_profiles(self) -> list[dict]:
        """The user's model profiles, PUBLIC view only (never the key)."""
        from .integrations.provider import ProviderStore
        return ProviderStore(self.services.runtime).profiles()

    def bind_profile(self, *, project_id: str, lg_job_id: str, ref: dict) -> dict:
        """Bind a model profile to an idle run; a rebind revokes the old stage approval."""
        from .integrations.provider import ProviderConfigurationError, bind_job_profile
        with self._connection() as conn:
            self._job(conn, project_id, lg_job_id)
        try:
            return bind_job_profile(self.services.store, lg_job_id, ref)
        except ProviderConfigurationError as exc:
            raise WebAPIError("invalid_model_profile", str(exc)) from exc

    def submit_run(self, *, project_id: str, run_id: str, request: str,
                   stages: tuple[str, ...], stage_env: dict | None = None,
                   model_api_ref: dict | None = None) -> RunRef:
        """Persist a run, but do not enqueue, plan, wait, or launch any computation.

        ``stage_env`` carries a job-scoped permission, not arbitrary configuration: it is checked
        against the per-stage allowlist in `services`, and refused with `invalid_params` otherwise.
        """
        safe_identifier(project_id, "project_id")
        safe_identifier(run_id, "run_id")
        if not stages or any(stage not in STAGE_ORDER for stage in stages):
            raise WebAPIError("invalid_stages", "At least one known stage is required")
        indices = [STAGE_ORDER.index(stage) for stage in stages]
        if indices != list(range(indices[0], indices[-1] + 1)):
            raise WebAPIError("invalid_stages", "Stages must be unique, contiguous and in pipeline order")
        params: dict = {"from_stage": stages[0], "to_stage": stages[-1], "dispatch": "queue"}
        if model_api_ref is not None:
            # Fail at submit, not inside the compute: an unusable profile must not create a job.
            from .integrations.provider import ProviderConfigurationError, ProviderStore
            try:
                config = ProviderStore(self.services.runtime).load(model_api_ref)
            except ProviderConfigurationError as exc:
                raise WebAPIError("invalid_model_profile", str(exc)) from exc
            params["model_api_ref"] = config.ref
        if stage_env:
            try:
                validate_stage_env(tuple(stages), stage_env)
            except ValueError as exc:
                raise WebAPIError("invalid_params", str(exc)) from exc
            params["stage_env"] = stage_env
        job, created = self.services.jobs.submit(
            project_id=project_id, run_id=run_id, request=request, stages=tuple(stages),
            work_dir=self.services.workspace_for(project_id, run_id), params=params)
        return RunRef(lg_job_id=job.job_id, project_id=project_id, run_id=run_id,
                      stages=list(stages), created=created)

    def enqueue_stage(self, *, project_id: str, lg_job_id: str, stage: str,
                      request_id: str) -> StageRef:
        """Non-blocking, durable confirmation replay; worker launch is external.

        Reusing a request ID with another run/stage is an error. A new request ID is required
        for an intentional retry after completion. An already-open item is attached, not cloned.
        Approval and prerequisites remain enforced by JobService in the worker.
        """
        safe_identifier(request_id, "request_id")
        with self._connection(write=True) as conn:
            job = self._job(conn, project_id, lg_job_id)
            self._stage(job, stage)
            previous = conn.execute(
                "SELECT * FROM web_stage_submissions WHERE project_id=? AND request_id=?",
                (project_id, request_id)).fetchone()
            if previous is not None:
                if previous["job_id"] != lg_job_id or previous["stage"] != stage:
                    raise WebAPIError("idempotency_conflict", "Confirmation ID already names another action")
                return StageRef(lg_job_id=lg_job_id, stage=stage,
                                queue_item_id=previous["queue_item_id"], request_id=request_id, reused=True)
            if job["state"] == "cancelled":
                raise WebAPIError("job_cancelled", "A cancelled run cannot accept another stage")
            item = conn.execute("SELECT id FROM queue WHERE job_id=? AND stage=?"
                                " AND state IN ('pending','claimed')", (lg_job_id, stage)).fetchone()
            reused = item is not None
            if item is None:
                cur = conn.execute("INSERT INTO queue(job_id,stage,state,priority,enqueued_at)"
                                   " VALUES (?,?,'pending',100,?)", (lg_job_id, stage, now()))
                item_id = int(cur.lastrowid)
            else:
                item_id = int(item["id"])
            conn.execute("INSERT INTO web_stage_submissions VALUES (?,?,?,?,?,?)",
                         (project_id, request_id, lg_job_id, stage, item_id, now()))
            conn.execute("INSERT INTO events(job_id,ts,kind,payload) VALUES (?,?,?,?)",
                         (lg_job_id, now(), "web_stage_enqueued", json.dumps(
                             {"stage": stage, "queue_item_id": item_id, "request_id": request_id})))
            return StageRef(lg_job_id=lg_job_id, stage=stage, queue_item_id=item_id,
                            request_id=request_id, reused=reused)

    def run_status(self, *, project_id: str, lg_job_id: str):
        """LG aggregate result, NOT a projection of a particular Web stage attempt."""
        with self._connection() as conn:
            self._job(conn, project_id, lg_job_id)
        return self.services.jobs.status(lg_job_id)

    def stage_status(self, *, project_id: str, lg_job_id: str, stage: str,
                     queue_item_id: int) -> StageView:
        with self._connection() as conn:
            job = self._job(conn, project_id, lg_job_id)
            self._stage(job, stage)
            item = conn.execute("SELECT * FROM queue WHERE id=? AND job_id=? AND stage=?",
                                (queue_item_id, lg_job_id, stage)).fetchone()
            if item is None:
                raise WebAPIError("queue_item_not_found", "No matching stage attempt")
            item = dict(item)
        base = dict(lg_job_id=lg_job_id, stage=stage, queue_item_id=queue_item_id,
                    queue_state=item["state"])
        if item["state"] in ("pending", "claimed"):
            web = "queued" if item["state"] == "pending" else ("running" if item["pid"] else "preparing")
            return StageView(**base, core_state="pending" if web == "queued" else "running", web_state=web)
        if item["state"] == "cancelled":
            return StageView(**base, core_state="cancelled", web_state="cancelled", error_code="cancelled")
        try:
            outcome = StageOutcome.model_validate_json(item["outcome_json"] or "null")
            if outcome.stage != stage or outcome.state != item["state"]:
                raise ValueError("Queue outcome does not match the pinned attempt")
            if outcome.state == "succeeded" and not (outcome.validation and outcome.validation.ok):
                raise ValueError("Success has no passing validation")
        except (ValidationError, ValueError, TypeError):
            # Never substitute last_outcome(): it may be a later request or an older success.
            return StageView(**base, core_state="failed", web_state="failed",
                             error_code="invalid_queue_outcome", detail="The pinned attempt has no usable verdict")
        web, cause = web_state_from_outcome(outcome.state, outcome.error_code)
        return StageView(**base, core_state=outcome.state, web_state=web, blocked_cause=cause,
                         error_code=outcome.error_code, detail=outcome.detail, validation=outcome.validation,
                         artifact_ids=[a.artifact_id for a in outcome.artifacts],
                         exec_key=outcome.exec_key, generation=outcome.generation)

    def approve_stage(self, *, project_id: str, lg_job_id: str, stage: str,
                      approved_by: str) -> None:
        if not approved_by.strip():
            raise WebAPIError("invalid_actor", "An operator identity is required")
        with self._connection() as conn:
            job = self._job(conn, project_id, lg_job_id)
            self._stage(job, stage)
            if job["state"] == "cancelled":
                raise WebAPIError("job_cancelled", "A cancelled run cannot be approved")
        self.services.jobs.approve(lg_job_id, stage, approved_by)

    def cancel_run(self, *, project_id: str, lg_job_id: str) -> dict:
        """Explicit whole-run cancellation, including other stages owned by this run.

        A run that already reached a terminal state has nothing to cancel: the Web asks for a
        cancel because a button was pressed, and rewriting `succeeded` into `cancelled` would
        turn a finished experiment into a cancelled one.
        """
        with self._connection() as conn:
            self._job(conn, project_id, lg_job_id)
        # Conditional cancellation, decided in one transaction: a finished run is a no-op, but a
        # finished run with a freshly enqueued retry still has work to cancel.
        result = self.services.jobs.cancel(lg_job_id, only_if_active=True)
        job = self.services.store.get_job(lg_job_id)
        if job is not None:
            # A detached scan is outside our process group, and it can outlive the attempt that
            # launched it -- including after the attempt itself was parked or had finished. The
            # question "is anything of mine still running?" is always answerable, so it is always
            # answered; silence here would let a page claim a stop that never happened.
            result["residual_scans"] = residual_scans(job.work_dir)
        return result

    def cancel_stage_attempt(self, *, project_id: str, lg_job_id: str, stage: str,
                             queue_item_id: int) -> dict:
        """M1 supports cancellation only when the run itself contains exactly one stage."""
        view = self.stage_status(project_id=project_id, lg_job_id=lg_job_id,
                                 stage=stage, queue_item_id=queue_item_id)
        with self._connection() as conn:
            job = self._job(conn, project_id, lg_job_id)
            if json.loads(job["spec_json"])["stages"] != [stage]:
                raise WebAPIError("stage_cancel_not_supported", "Use explicit whole-run cancellation for a multi-stage run")
        if view.queue_state not in ("pending", "claimed"):
            # The attempt is over (succeeded / failed / parked). Nothing to stop -- but a scan it
            # launched is still somebody else's process, and that question is still answerable.
            job = self.services.store.get_job(lg_job_id)
            result = {"already_finished": True, "queue_item_id": queue_item_id,
                      "residual_scans": residual_scans(job.work_dir) if job is not None else []}
            return _with_remote_compute(result, stage)
        return _with_remote_compute(
            self.cancel_run(project_id=project_id, lg_job_id=lg_job_id), stage)

    def events_since(self, *, project_id: str, lg_job_id: str, after_id: int = 0,
                     limit: int = 200) -> list[dict]:
        """Internal source cursor for the Web projector, never the browser's SSE cursor."""
        if type(after_id) is not int or after_id < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise WebAPIError("invalid_cursor", "Use a non-negative cursor and a limit from 1 to 1000")
        with self._connection() as conn:
            self._job(conn, project_id, lg_job_id)
            return [dict(row) for row in conn.execute(
                "SELECT * FROM events WHERE job_id=? AND id>? ORDER BY id ASC LIMIT ?",
                (lg_job_id, after_id, limit))]


#: Stages whose compute happens inside a SYNCHRONOUS call to a service we do not control.
REMOTE_SYNCHRONOUS_STAGES = {"askcos", "conditions"}

#: Detached scans the release launches with `start_new_session=True`. A cancel terminates the
#: stage's process group and nothing else, so these can outlive the attempt -- the caller must be
#: told, because "cancelled" is a statement about the ATTEMPT, not about the scan.
def _with_remote_compute(result: dict, stage: str) -> dict:
    """Our process is gone; the service's work may not be.

    The core calls the SYNCHRONOUS ASKCOS endpoint, so there is no task id to revoke: this is a fact
    about the API, not a guess about the server's state. Saying nothing would let a page claim a stop
    that only happened on this side.
    """
    if stage in REMOTE_SYNCHRONOUS_STAGES:
        result["remote_compute"] = {
            "service": "askcos", "cancellable": False,
            "note": ("the ASKCOS service runs this prediction inside the request; cancelling the "
                     "client cannot stop it"),
        }
    return result


def residual_scans(work_dir: str | Path) -> list[dict]:
    """Live scans around this attempt: `[{source, pids, owned}]`, split by OWNERSHIP.

    Ownership is not provenance: a resumed attempt carries the previous attempt's scan logs and
    results (they prove where the artifacts came from), and it certainly did not start that
    process. It is the launch record -- pids observed when the stage reported "the scan is
    running" -- plus the process's own `CHEMCOMPASS_ROOT`, read from /proc. Anything else that is
    running is a SHARED scan: it exists, it is not ours, and the page must not attribute it.
    """
    owned, shared = owned_and_shared(work_dir)
    grouped: dict[tuple[str, bool], list[int]] = {}
    for entry in owned:
        grouped.setdefault((entry["source"], True), []).append(entry["pid"])
    for entry in shared:
        grouped.setdefault((entry["source"], False), []).append(entry["pid"])
    return [{"source": source, "pids": sorted(pids), "owned": flag}
            for (source, flag), pids in sorted(grouped.items())]


def build_web_api(runtime: str | Path, *, project_root: str | Path | None = None,
                  compute_python: str | None = None) -> WebAPI:
    """Runtime is deployment configuration, not an HTTP request parameter."""
    return WebAPI(build_services(Path(runtime).expanduser().resolve(),
                                project_root=project_root, compute_python=compute_python,
                                model_profile=None))
