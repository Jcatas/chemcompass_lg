"""Business service: submit work, run one stage, never decide success by itself.

Every rule that matters lives outside this file:

* completion  -> ``ReleaseCompute.validate_stage`` (the release's validator)
* execution   -> ``ReleaseCompute.run_stage`` (the release's module CLI)
* idempotency -> ``JobStore.claim_execution`` (unique execution key)

What this file adds is orchestration policy: prerequisite gating, retry budget,
error classification and the job lifecycle.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import traceback
import os
import signal
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ..compute.release import ReleaseCompute
from ..domain.models import (ErrorCategory, ExecutionRecord, JobRecord, StageOutcome,
                             ToolResult, ValidationReport)
from ..domain.stages import STAGE_ORDER, stage_spec, stages_between
from .dependencies import askcos_base_url, reachable
from .scan_watch import record_launch
from ..infrastructure.db import JobStore, spec_hash
from .controller import SchedulerConflict, assert_single_controller
from ..integrations.provider import ProviderConfigurationError

TRANSIENT_PATTERNS = ("timed out", "timeout", "temporarily unavailable", "rate limit",
                      "too many requests", "connection reset", "connection aborted",
                      " 429", " 500", " 502", " 503", " 504", "max retries exceeded")
DEPENDENCY_PATTERNS = ("connection refused", "failed to establish a new connection",
                       "no route to host", "askcos service", "localhost:9100",
                       "could not connect", "service unavailable")
INPUT_PATTERNS = ("filenotfounderror", "no such file", "manifest", "input_root",
                  "missing required", "is not a directory")
CREDENTIAL_PATTERNS = ("api key", "apikey", "unauthorized", " 401", "credential",
                       "no model configured", "missing token")
#: A tool variable left at its shipped placeholder. The operator can fix it; retrying cannot.
CONFIG_PATTERNS = ("is not configured", "shipped placeholder", "set it to", "<host_sdf_dir>",
                   "variable not set")
#: The release deliberately stops and asks the operator before slow web scans. That is a
#: pause for input, not a compute failure -- retrying it would just stop again.
OPT_IN_PATTERNS = ("operator opt-in", "operator's opt-in", "await the operator",
                   "chemcompass_start_supplier_fallback")
#: The release launches the slow scan detached and tells the caller to re-run later. The stage
#: is neither done nor broken: it is waiting on an external process we do not own.
#: `stage_suppliers` refuses to start a second copy while one is alive, and says so with a
#: different sentence than the "I just launched it" case. Both mean the same thing to the caller:
#: the scan is somebody else's process, so wait and re-run -- never a validation failure.
SCAN_RUNNING_PATTERNS = ("fallback scan is running in the background",
                         "re-run this stage to pick it up",
                         "fallback scan is already running",
                         "not launching a second copy")
#: Both fallback sites finished and one CAS was REFUSED (HTTP 200 with a block page). The release
#: says "the fallback scans are BLOCKED and cannot progress automatically ... an operator has to
#: decide", prints the `--force-retry` commands, and exits non-zero. Retrying it automatically would
#: hammer a site that just refused us, so this is a pause with a decision for a human -- measured
#: 2026-12-11: it used to land in `compute_failed`, i.e. the page offered a pointless retry instead
#: of the recovery command the release had just printed.
SCAN_BLOCKED_PATTERNS = ("fallback scans are blocked", "cannot progress automatically",
                         "an operator has to decide",
                         "site refused, or attempt budget spent")
#: Stage 8 stops cleanly at CHEMCOMPASS_STAGE8_MAX_CALLS and is resumable by raising it.
#: That is a budget pause, not a failure: retrying at the same cap would stop identically.
BUDGET_PATTERNS = ("call budget reached", "budget_exhausted", "raise chemcompass_stage8_max_calls")
#: `_need_external` refuses BEFORE shelling out and says which variable is unusable:
#: "Stage conditions cannot run: CHEMCOMPASS_ASKCOS_PYTHON is not configured (...)" /
#: "... is not an executable on PATH" / "... is not a directory". A missing tool is not a data
#: failure: the same workspace will pass once the deployment is fixed.
CONFIG_PATTERNS = ("cannot run:", "is not configured", "is not an executable",
                   "which is not a directory", "did not complete: chemcompass_",
                   # Stage 8 with a rejected key: a credential problem, not a data failure. The
                   # release stops after the first 401 and names the provider.
                   "rejected the credentials")


def execution_key(job: JobRecord, stage: str, code_version: str, input_sig: str) -> str:
    """Deterministic identity of *this* computation.

    Includes the code version and the upstream artifact signature so that editing a
    stage implementation, or feeding it different data, produces a new key instead of
    replaying a stale cached verdict.
    """
    raw = "|".join([job.project_id, job.run_id, stage, job.work_dir, input_sig, code_version])
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


class JobService:
    def __init__(self, store: JobStore, compute_for: Callable[[Path], ReleaseCompute], *,
                 max_attempts: int = 2, budget_units: float | None = None,
                 compute_for_job=None, model_api_ref: dict | None = None):
        self.store = store
        self.compute_for = compute_for
        self.max_attempts = max_attempts
        self.budget_units = budget_units
        self.compute_for_job = compute_for_job
        self.model_api_ref = model_api_ref

    # ------------------------------------------------------------------ submit
    def submit(self, *, project_id: str, run_id: str, request: str, stages: tuple[str, ...],
               work_dir: str | Path, params: dict[str, Any] | None = None) -> tuple[JobRecord, bool]:
        params = dict(params or {})
        if self.model_api_ref is not None:
            params.setdefault('model_api_ref', dict(self.model_api_ref))
        for stage in stages:
            stage_spec(stage)                       # fail fast on typos
        job_id = "job-" + uuid.uuid4().hex[:12]
        job, created = self.store.create_job(
            job_id=job_id, project_id=project_id, run_id=run_id, work_dir=str(work_dir),
            request=request, spec={"stages": list(stages), "params": params},
            spec_hash=spec_hash(project_id, run_id, stages, params))
        self.store.add_event(job.job_id, "job_submitted" if created else "job_attached",
                             {"request": request, "stages": list(stages)})
        return job, created

    # ------------------------------------------------------------------ execute
    def run_stage(self, job: JobRecord, stage: str, *, queue_item_id: int | None = None) -> StageOutcome:
        """Run one stage and persist the verdict of THIS request.

        Every return path (success, failure, block, cancel, exception) ends up in
        ``stage_requests``, so a caller never has to infer the outcome from the artifact
        history -- which is what made `ask` report `succeeded` after a failed revalidation
        (review R5-02, 2026-12-03).
        """
        meta: dict[str, Any] = {"req_seq": self.store.next_request_seq()}
        outcome = self._execute_stage(job, stage, queue_item_id=queue_item_id, meta=meta)
        # ONE commit point for every branch (fresh run, cache hit, block, cancel, exception):
        # the store decides the authoritative verdict, then the job state follows it. The row is
        # bound to (exec_key, generation) so an old terminal verdict is never evidence for a new
        # attempt (review R7-01).
        committed = self.store.record_request(job.job_id, stage, outcome.model_dump(mode="json"),
                                              exec_key=meta.get("exec_key"),
                                              generation=meta.get("generation"),
                                              seq=meta.get("seq"), req_seq=meta.get("req_seq"))
        if committed.get("state") != outcome.state:
            outcome = StageOutcome(**committed)
        # The job state was already updated inside the publishing transaction; publishing it from
        # here would race a newer request (review R12-01).
        return outcome

    def _execute_stage(self, job: JobRecord, stage: str, *, queue_item_id: int | None = None,
                       meta: dict[str, Any] | None = None) -> StageOutcome:
        meta = meta if meta is not None else {}
        spec = stage_spec(stage)
        # Re-read the lifecycle state: the caller may hold a JobRecord from before a cancel
        # (review R2-02). The claim then re-checks it inside its own transaction.
        fresh = self.store.get_job(job.job_id)
        if fresh is not None:
            job = fresh
        if job.state == "cancelled":
            return StageOutcome(stage=stage, state="cancelled", error_code="cancelled",
                                error_category=ErrorCategory.CANCELLED,
                                detail="job was cancelled before this stage started")
        # The job's declared stage list is the server-side scope. A tool call that names a
        # stage outside it must be refused here -- the model's arguments are not a policy
        # (review F05, 2026-12-03).
        declared = tuple(job.spec.get("stages") or ())
        if declared and stage not in declared:
            outcome = StageOutcome(stage=stage, state="blocked", error_code="stage_not_in_job_scope",
                                   error_category=ErrorCategory.INPUT_ERROR,
                                   detail="stage %r is not part of this job (%s)"
                                          % (stage, ", ".join(declared)))
            self._note_blocked(job, outcome)
            return outcome
        # Paid stages need a recorded approval, whoever the caller is: the graph's approve node,
        # an auto-approve submission, or an operator. Serving this check here means no entry
        # point can skip it.
        if spec.requires_approval and not self.store.is_approved(job.job_id, stage):
            outcome = StageOutcome(stage=stage, state="blocked", error_code="approval_required",
                                   error_category=ErrorCategory.OPERATOR_OPT_IN,
                                   detail="stage %r spends model budget; approve the job first" % stage)
            self._note_blocked(job, outcome)
            return outcome
        try:
            compute = (self.compute_for_job(job, stage) if self.compute_for_job is not None
                       else self.compute_for(Path(job.work_dir)))
        except ProviderConfigurationError as exc:
            outcome = StageOutcome(stage=stage, state='blocked', error_code='credentials_missing',
                                   error_category=ErrorCategory.DEPENDENCY_MISSING, detail=str(exc))
            self._note_blocked(job, outcome)
            return outcome

        blocked = self._prerequisite_outcome(compute, stage)
        if blocked is not None:
            self._note_blocked(job, blocked)
            return blocked

        if spec.paid and self.budget_units is not None:
            if self.store.budget_used(job.job_id) >= self.budget_units:
                outcome = StageOutcome(stage=stage, state="blocked", error_code="budget_exhausted",
                                       error_category=ErrorCategory.BUDGET_BLOCKED,
                                       detail="budget of %s units exhausted" % self.budget_units)
                self._note_blocked(job, outcome)
                return outcome

        try:
            assert_single_controller()
        except SchedulerConflict as exc:
            outcome = StageOutcome(stage=stage, state="blocked", error_code="scheduler_conflict",
                                   error_category=ErrorCategory.DEPENDENCY_MISSING,
                                   detail=str(exc))
            self._note_blocked(job, outcome)
            return outcome

        input_sig = self.input_signature(compute, stage)
        key = execution_key(job, stage, compute.code_version(stage), input_sig)
        record, verdict = self.store.claim_execution(
            exec_key=key, job_id=job.job_id, stage=stage, work_dir=job.work_dir,
            max_attempts=self.max_attempts)
        meta["exec_key"] = key
        meta["generation"] = record.attempts if record is not None else None
        meta["seq"] = record.claim_seq if record is not None else None

        if verdict == "cached":
            # A cache hit is a claim, not a verdict: re-run the deterministic gate against the
            # artifacts that exist NOW. Deleting or editing an output must not keep returning
            # "succeeded" (review F02, 2026-12-03). The revalidation can itself fail -- a probe
            # timeout must not escape and let the workflow reuse the old success (review R4-01).
            try:
                live = compute.gate(stage)
            except subprocess.TimeoutExpired as exc:
                outcome = StageOutcome(stage=stage, state="failed", attempts=record.attempts,
                                       error_code="cache_revalidation_failed",
                                       error_category=ErrorCategory.TRANSIENT,
                                       detail="revalidating the cached verdict timed out: %s" % exc)
                self.store.add_event(job.job_id, "stage_cache_revalidation_failed",
                                     {"stage": stage, "exec_key": key, "error": str(exc)})
                return outcome
            except Exception as exc:                       # noqa: BLE001
                outcome = StageOutcome(stage=stage, state="failed", attempts=record.attempts,
                                       error_code="cache_revalidation_failed",
                                       error_category=ErrorCategory.VALIDATION_FAILED,
                                       detail="%s: %s" % (type(exc).__name__, exc))
                self.store.add_event(job.job_id, "stage_cache_revalidation_failed",
                                     {"stage": stage, "exec_key": key,
                                      "error": "%s: %s" % (type(exc).__name__, exc)})
                return outcome
            if live.ok:
                self.store.link_execution(job.job_id, stage, key)
                self.store.add_event(job.job_id, "stage_cached", {"stage": stage, "exec_key": key})
                outcome = StageOutcome(**{**record.outcome, "cached": True})
                outcome.validation = live
                outcome.artifacts = compute.artifacts(stage)
                self.store.update_outcome(key, outcome.model_dump(mode="json"))
                return outcome
            self.store.invalidate_execution(key, live.detail or "gate_failed_on_cache_hit")
            self.store.add_event(job.job_id, "stage_cache_invalidated",
                                 {"stage": stage, "exec_key": key, "detail": live.detail})
            record, verdict = self.store.claim_execution(
                exec_key=key, job_id=job.job_id, stage=stage, work_dir=job.work_dir,
                max_attempts=self.max_attempts)
            meta["generation"] = record.attempts if record is not None else None
            meta["seq"] = record.claim_seq if record is not None else None
            if verdict != "run":
                return StageOutcome(stage=stage, state="failed", attempts=record.attempts if record else 0,
                                    error_code="cache_invalidated",
                                    error_category=ErrorCategory.VALIDATION_FAILED,
                                    detail="cached verdict no longer passes the gate; re-run refused (%s)"
                                           % verdict, validation=live)
        if verdict == "cancelled":
            self.store.add_event(job.job_id, "stage_start_refused",
                                 {"stage": stage, "reason": "job cancelled"})
            return StageOutcome(stage=stage, state="cancelled", error_code="cancelled",
                                error_category=ErrorCategory.CANCELLED,
                                detail="job was cancelled before the execution was claimed")
        if verdict == "in_flight":
            self.store.add_event(job.job_id, "stage_in_flight", {"stage": stage, "exec_key": key})
            return StageOutcome(stage=stage, state="running", attempts=record.attempts if record else 0,
                                detail="another worker holds a fresh claim")
        if verdict == "exhausted":
            attempts = record.attempts if record else self.max_attempts
            self.store.add_event(job.job_id, "stage_retry_budget_exhausted",
                                 {"stage": stage, "attempts": attempts})
            return StageOutcome(stage=stage, state="failed", attempts=attempts,
                                error_code="retry_budget_exhausted",
                                error_category=ErrorCategory.TRANSIENT,
                                detail="retry budget (%s) spent" % self.max_attempts,
                                validation=ValidationReport(**record.outcome["validation"])
                                if record and record.outcome.get("validation") else None)

        attempts = record.attempts
        owner = record.owner
        self.store.link_execution(job.job_id, stage, key)
        self.store.add_event(job.job_id, "stage_started",
                             {"stage": stage, "attempt": attempts, "exec_key": key})
        dependency_detail: str | None = None
        spawned: dict[str, int | None] = {"pid": None}

        def _on_spawn(pid: int) -> None:
            spawned["pid"] = pid
            self.store.set_execution_pid(key, pid, owner)
            if queue_item_id is not None:
                self.store.set_queue_pid(queue_item_id, pid)
            # A cancel can land between claim and this callback; if so, do not let the process
            # run at all (review R2-02).
            if self.store.execution_cancelled(key) or self._job_is_cancelled(job.job_id):
                terminate_process_group(pid)
                self.store.add_event(job.job_id, "stage_spawn_cancelled",
                                     {"stage": stage, "pid": pid})

        # Everything past the claim is wrapped: an exception must leave a terminal record, not a
        # permanent "running" row and a dead worker (review R3-02, 2026-12-03).
        try:
            run = compute.run_stage(stage, on_spawn=_on_spawn)
            cancelled = self._is_cancelled(job.job_id, key)
            validation = (ValidationReport(stage=stage, ok=False, validator="cancelled",
                                           detail="job cancelled during this stage")
                          if cancelled else compute.gate(stage))
            artifacts = [] if cancelled else compute.artifacts(stage)
            if cancelled:
                state, category, error_code = "cancelled", ErrorCategory.CANCELLED, "cancelled"
            else:
                state, category, error_code = self._classify(run, validation)
                if error_code == "fallback_scan_running":
                    # The one moment this layer can see the process it is about to stop
                    # supervising: record which pids this attempt launched, so a later cancel can
                    # tell "ours" from "a shared scan with the same name".
                    record_launch(job.work_dir)
                if stage == "askcos" and state == "failed" and not validation.ok:
                    # "Zero results" alone cannot distinguish bad data from a dead service. Ask the
                    # service; a definite "nothing listens" is a pause (start it and re-run), and a
                    # reachable service leaves the failure exactly as classified.
                    service = askcos_base_url()
                    if not reachable(service):
                        state, category, error_code = "blocked", ErrorCategory.DEPENDENCY_MISSING, \
                            "askcos_unreachable"
                        dependency_detail = (
                            "the ASKCOS service at %s is not reachable; start it, then run this "
                            "stage again" % service)
        except subprocess.TimeoutExpired as exc:
            if spawned["pid"]:
                terminate_process_group(int(spawned["pid"]))
            if self._is_cancelled(job.job_id, key):
                outcome = StageOutcome(stage=stage, state="cancelled", attempts=attempts,
                                       error_code="cancelled",
                                       error_category=ErrorCategory.CANCELLED,
                                       detail="job cancelled while the stage was finishing")
                self.store.finish_execution(key, state="cancelled", rc=None, latency_s=None,
                                            log_path=None, outcome=outcome.model_dump(mode="json"),
                                            owner=owner)
                self.store.add_event(job.job_id, "stage_cancelled", {"stage": stage, "exec_key": key})
                self.store.set_job_state(job.job_id, "cancelled", "cancelled")
                return outcome
            outcome = StageOutcome(
                stage=stage, state="failed", attempts=attempts, error_code="stage_timeout",
                error_category=ErrorCategory.TRANSIENT,
                validation=ValidationReport(stage=stage, ok=False, validator="exception",
                                            detail="%s: %s" % (type(exc).__name__, exc)),
                detail="%s: %s" % (type(exc).__name__, exc))
            self.store.finish_execution(key, state="failed", rc=None, latency_s=None,
                                        log_path=None, outcome=outcome.model_dump(mode="json"),
                                        owner=owner)
            self.store.record_failure(key, owner)
            self.store.add_event(job.job_id, "stage_finished",
                                 {"stage": stage, "state": "failed", "error_code": "stage_timeout"})
            return outcome
        except Exception as exc:                       # noqa: BLE001 - must not escape
            if spawned["pid"]:
                terminate_process_group(int(spawned["pid"]))
            if self._is_cancelled(job.job_id, key):
                outcome = StageOutcome(stage=stage, state="cancelled", attempts=attempts,
                                       error_code="cancelled",
                                       error_category=ErrorCategory.CANCELLED,
                                       detail="job cancelled while the stage was finishing")
                self.store.finish_execution(key, state="cancelled", rc=None, latency_s=None,
                                            log_path=None, outcome=outcome.model_dump(mode="json"),
                                            owner=owner)
                self.store.add_event(job.job_id, "stage_cancelled", {"stage": stage, "exec_key": key})
                self.store.set_job_state(job.job_id, "cancelled", "cancelled")
                return outcome
            tb = traceback.format_exc()
            self.store.add_event(job.job_id, "stage_exception",
                                 {"stage": stage, "exec_key": key, "error": "%s: %s"
                                  % (type(exc).__name__, exc), "traceback": tb[-3000:]})
            outcome = StageOutcome(stage=stage, state="failed", attempts=attempts,
                                   error_code="compute_exception", error_category=ErrorCategory.INTERNAL,
                                   validation=ValidationReport(stage=stage, ok=False,
                                                               validator="exception",
                                                               detail="%s: %s" % (type(exc).__name__, exc)),
                                   detail="%s: %s" % (type(exc).__name__, exc))
            self.store.finish_execution(key, state="failed", rc=None, latency_s=None,
                                        log_path=None, outcome=outcome.model_dump(mode="json"),
                                        owner=owner)
            self.store.record_failure(key, owner)
            self.store.add_event(job.job_id, "stage_finished",
                                 {"stage": stage, "state": "failed",
                                  "error_code": "compute_exception"})
            return outcome

        if state == "cancelled":
            outcome = StageOutcome(stage=stage, state="cancelled", attempts=attempts, rc=run.rc,
                                   duration_s=run.duration_s, log_path=run.log_path, core_version=run.core_version,
                                   validation=validation, artifacts=[],
                                   error_code="cancelled", error_category=ErrorCategory.CANCELLED,
                                   detail="process group terminated by cancel")
            self.store.finish_execution(key, state="cancelled", rc=run.rc, latency_s=run.duration_s,
                                        log_path=run.log_path, outcome=outcome.model_dump(mode="json"),
                                        owner=owner)
            self.store.add_event(job.job_id, "stage_cancelled", {"stage": stage, "exec_key": key})
            return outcome

        outcome = StageOutcome(
            stage=stage, state=state, cached=False, attempts=attempts, rc=run.rc,
            duration_s=run.duration_s, log_path=run.log_path, validation=validation,
            core_version=run.core_version,
            artifacts=artifacts, error_code=error_code, error_category=category,
            detail=(dependency_detail or validation.detail
                    or _stage_log_hint(job.work_dir, stage)
                    or _last_meaningful_line(run.stdout_tail)))

        owned = self.store.finish_execution(key, state=state, rc=run.rc, latency_s=run.duration_s,
                                            log_path=run.log_path,
                                            outcome=outcome.model_dump(mode="json"), owner=owner)
        if not owned:
            # Our claim was reclaimed (we were presumed dead). Do not overwrite the owner's row.
            self.store.add_event(job.job_id, "stage_result_discarded",
                                 {"stage": stage, "exec_key": key, "reason": "claim ownership lost"})
            return outcome

        # The transaction above may have turned our success into `cancelled` (a cancel can land
        # while the gate runs). Return what was actually persisted, not what we computed.
        persisted = self.store.get_execution(key)
        if persisted is not None and persisted.state != outcome.state and persisted.outcome:
            outcome = StageOutcome(**persisted.outcome)
            if outcome.state == "cancelled":
                self.store.add_event(job.job_id, "stage_cancel_won",
                                     {"stage": stage, "exec_key": key})
        if state == "failed":
            self.store.record_failure(key, owner)
        self.store.add_event(job.job_id, "stage_finished",
                             {"stage": stage, "state": state, "error_code": error_code,
                              "duration_s": run.duration_s, "cached": False})
        if spec.paid:
            self.store.charge(job.job_id, stage, 1.0, note="stage:%s" % stage)
        return outcome

    def _note_blocked(self, job: JobRecord, outcome: StageOutcome) -> None:
        """A block is not an execution: no attempt is spent, and it must not read as failed."""
        self.store.add_event(job.job_id, "stage_blocked",
                             {"stage": outcome.stage, "error_code": outcome.error_code,
                              "detail": outcome.detail})

    # ------------------------------------------------------------------ probes
    def input_signature(self, compute: ReleaseCompute, stage: str) -> str:
        """Digest of the actual bytes this stage will read.

        Size alone is not enough: replacing a file with different content of the same size kept
        the cached verdict alive (review F02). Files are hashed by content, each file's content
        capped so one huge artifact cannot stall the check.
        """
        spec = stage_spec(stage)
        parts: list[Any] = []
        if not spec.depends_on:
            parts.append(["input", _digest_inputs(compute.config.project_root, compute.config.workspace)])
        else:
            index = self._status_index(compute)
            for dep in spec.depends_on:
                entry = index.get(dep) or {}
                for artifact in sorted(entry.get("artifacts", []) or []):
                    parts.append([dep, artifact, _digest_path(Path(artifact))])
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]

    def _status_index(self, compute: ReleaseCompute) -> dict[str, dict]:
        cached = getattr(compute, "_status_index_cache", None)
        if cached is not None:
            return cached
        index: dict[str, dict] = {}
        seen_modules: set[str] = set()
        for stage in STAGE_ORDER:
            module = stage_spec(stage).module
            if module in seen_modules:
                continue
            seen_modules.add(module)
            doc = compute.status_document(module)
            for entry in doc.get("stages", []) or []:
                index[entry.get("stage")] = entry
        setattr(compute, "_status_index_cache", index)
        return index

    def _prerequisite_outcome(self, compute: ReleaseCompute, stage: str) -> StageOutcome | None:
        index = self._status_index(compute)
        for dep in stage_spec(stage).depends_on:
            entry = index.get(dep) or {}
            if entry.get("state") != "succeeded":
                return StageOutcome(
                    stage=stage, state="blocked", error_code="prerequisite_not_ready",
                    error_category=ErrorCategory.INPUT_ERROR,
                    detail="stage %r is %r; %r cannot start" % (dep, entry.get("state", "missing"), stage))
        return None

    def _classify(self, run, validation: ValidationReport) -> tuple[str, ErrorCategory | None, str | None]:
        text = ((run.stdout_tail or "") + "\n" + (run.stderr_tail or "")).lower()
        if validation.ok:
            return "succeeded", None, None
        if run.timed_out:
            return "failed", ErrorCategory.TRANSIENT, "stage_timeout"
        # The release stops cleanly (rc=0) and asks a human before slow web scans; that is a
        # pause for input, so it is checked before the "rc=0 but invalid" branch.
        if any(p in text for p in CONFIG_PATTERNS):
            return "blocked", ErrorCategory.DEPENDENCY_MISSING, "config_missing"
        if any(p in text for p in BUDGET_PATTERNS):
            return "blocked", ErrorCategory.BUDGET_BLOCKED, "stage_budget_exhausted"
        if any(p in text.lower() for p in SCAN_BLOCKED_PATTERNS):
            return "blocked", ErrorCategory.OPERATOR_ACTION, "scan_blocked"
        if any(p in text for p in SCAN_RUNNING_PATTERNS):
            return "blocked", ErrorCategory.OPERATOR_OPT_IN, "fallback_scan_running"
        if any(p in text for p in OPT_IN_PATTERNS):
            return "blocked", ErrorCategory.OPERATOR_OPT_IN, "operator_opt_in_required"
        if validation.detail and validation.detail.startswith("gate_disagreement"):
            return "failed", ErrorCategory.VALIDATION_FAILED, "gate_disagreement:%s" % validation.stage
        if run.rc == 0:
            # The tool claims success; the gate disagrees. Never auto-relax this.
            return "failed", ErrorCategory.VALIDATION_FAILED, "validation_failed:%s" % validation.stage
        if any(p in text for p in CONFIG_PATTERNS):
            return "blocked", ErrorCategory.DEPENDENCY_MISSING, "config_missing"
        if any(p in text for p in CREDENTIAL_PATTERNS):
            return "blocked", ErrorCategory.DEPENDENCY_MISSING, "credentials_missing"
        if any(p in text for p in DEPENDENCY_PATTERNS):
            return "blocked", ErrorCategory.DEPENDENCY_MISSING, "dependency_unreachable"
        if any(p in text for p in INPUT_PATTERNS):
            return "failed", ErrorCategory.INPUT_ERROR, "input_invalid"
        if any(p in text for p in TRANSIENT_PATTERNS):
            return "failed", ErrorCategory.TRANSIENT, "transient_failure"
        return "failed", ErrorCategory.COMPUTE_FAILED, "compute_failed:%s" % validation.stage

    def _aggregate_state(self, job_id: str) -> str:
        """Job state from the LATEST execution of each stage.

        A stage that failed once and then legitimately blocked (e.g. the release asked for an
        operator opt-in) must not keep the whole job red forever -- the newest verdict wins.
        """
        latest: dict[str, ExecutionRecord] = {}
        for record in self.store.executions_for_job(job_id):
            latest[record.stage] = record          # executions are ordered by started_at
        states = [record.state for record in latest.values()]
        if not states:
            return "pending"
        if any(s == "running" for s in states):
            return "running"
        if any(s == "failed" for s in states):
            return "failed"
        if any(s == "blocked" for s in states):
            return "blocked"
        if all(s == "succeeded" for s in states):
            return "succeeded"
        return "pending"

    def approve(self, job_id: str, stage: str, approved_by: str = "user") -> None:
        """Record an approval. The only way a paid stage becomes runnable."""
        self.store.approve(job_id, stage, approved_by)
        self.store.add_event(job_id, "stage_approved", {"stage": stage, "approved_by": approved_by})

    # ------------------------------------------------------------------ queue mode
    def enqueue_stage(self, job: JobRecord, stage: str, *, priority: int = 100) -> int:
        item_id, _ = self.store.enqueue(job.job_id, stage, priority=priority)
        self.store.add_event(job.job_id, "stage_enqueued", {"stage": stage, "item_id": item_id})
        return item_id

    def wait_for_item(self, job_id: str, stage: str, *, timeout_s: int = 3600,
                      poll_s: float = 0.5) -> StageOutcome:
        """Block until the worker finishes this stage, then return the stored verdict."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            item = self.store.item_for(job_id, stage)
            if item is not None and item["state"] in ("succeeded", "failed", "blocked", "cancelled"):
                # The queue row carries the verdict of THIS request. Reading the execution
                # history instead reported an old success after a failed revalidation
                # (review R4-01).
                stored = item.get("outcome_json")
                if stored:
                    try:
                        return StageOutcome(**json.loads(stored))
                    except (json.JSONDecodeError, TypeError, ValueError):
                        pass
                return self.last_outcome(job_id, stage)
            if item is None:
                return StageOutcome(stage=stage, state="failed", error_code="queue_item_missing",
                                    error_category=ErrorCategory.INTERNAL,
                                    detail="no queue item for this stage")
            time.sleep(poll_s)
        self.store.add_event(job_id, "stage_wait_timeout", {"stage": stage})
        return StageOutcome(stage=stage, state="failed", error_code="queue_wait_timeout",
                            error_category=ErrorCategory.TRANSIENT,
                            detail="worker did not finish within %ss" % timeout_s)

    def last_outcome(self, job_id: str, stage: str) -> StageOutcome:
        request = self.store.request_result(job_id, stage)
        if request is not None:
            try:
                return StageOutcome(**request)
            except (TypeError, ValueError):
                pass
        executions = [e for e in self.store.executions_for_job(job_id) if e.stage == stage]
        if executions:
            record = executions[-1]
            if record.outcome:
                return StageOutcome(**record.outcome)
            return StageOutcome(stage=stage, state=record.state if record.state in
                                ("succeeded", "failed", "blocked", "cancelled") else "pending",
                                attempts=record.attempts, rc=record.rc,
                                duration_s=record.latency_s, log_path=record.log_path)
        for event in self.store.events(job_id, limit=500):
            if event.get("kind") == "stage_blocked":
                payload = json.loads(event.get("payload") or "{}")
                if payload.get("stage") == stage:
                    return StageOutcome(stage=stage, state="blocked",
                                        error_code=payload.get("error_code"),
                                        error_category=ErrorCategory.DEPENDENCY_MISSING,
                                        detail=payload.get("detail"))
        return StageOutcome(stage=stage, state="failed", error_code="no_record",
                            error_category=ErrorCategory.INTERNAL,
                            detail="no execution or block record for this stage")

    def _job_is_cancelled(self, job_id: str) -> bool:
        job = self.store.get_job(job_id)
        return bool(job and job.state == "cancelled")

    def _is_cancelled(self, job_id: str, exec_key: str) -> bool:
        job = self.store.get_job(job_id)
        if job is not None and job.state == "cancelled":
            return True
        return self.store.execution_cancelled(exec_key)

    def cancel(self, job_id: str, *, only_if_active: bool = False) -> dict:
        """Stop everything this job owns: queue items, running process groups, job state.

        The compute runs in its own session (``start_new_session=True``), so the CLI's
        children die with it only if the whole group is signalled -- that is what
        ``terminate_process_group`` does. A cancelled job never advances afterwards: the
        worker marks its item cancelled and no new item is enqueued.
        """
        summary = (self.store.cancel_if_active(job_id) if only_if_active
                   else self.store.cancel_job(job_id))
        if summary.get("already_finished"):
            return summary
        killed = []
        for entry in summary.get("running", []):
            pid = entry.get("pid")
            if pid:
                ok = terminate_process_group(int(pid))
                killed.append({"stage": entry.get("stage"), "pid": pid, "killed": ok})
            self.store.mark_cancelled(entry["exec_key"])
            self.store.add_event(job_id, "stage_cancel_requested",
                                 {"stage": entry.get("stage"), "pid": pid})
        self.store.add_event(job_id, "job_cancelled", {"queue_items": summary.get("queue_items"),
                                                       "killed": killed})
        return {**summary, "killed": killed}

    # ------------------------------------------------------------------ report
    def status(self, job_id: str) -> ToolResult:
        """Build the response from ONE database snapshot.

        Reading the job row and the stage verdicts in separate transactions can return
        "job succeeded, stage failed" in a single response (review R13-01).
        """
        snapshot = self.store.read_snapshot(job_id)
        if snapshot is None:
            raise KeyError("unknown job %s" % job_id)
        job_row = snapshot["job"]
        spec = json.loads(job_row["spec_json"])
        stages = list(spec.get("stages") or [])
        summary: dict[str, Any] = {"stages": {}, "budget_used": snapshot["budget_used"]}
        artifact_ids: list[str] = []
        last_validation = None
        error_code = job_row["error_code"]

        executions_by_stage: dict[str, dict] = {}
        for row in snapshot["executions"]:
            executions_by_stage[row["stage"]] = row          # ordered by started_at

        for stage in stages:
            record = executions_by_stage.get(stage)
            request = snapshot["requests"].get(stage)
            if request is not None:
                payload = json.loads(request["outcome_json"] or "{}") or {}
                payload.setdefault("state", request["state"])
                summary["stages"][stage] = {
                    "state": payload.get("state"),
                    "error_code": payload.get("error_code"),
                    "detail": payload.get("detail"),
                    "artifact_state": record["state"] if record else None,
                }
                if payload.get("state") == "succeeded" and payload.get("validation"):
                    last_validation = ValidationReport(**payload["validation"])
                elif payload.get("error_code") and not error_code:
                    error_code = payload["error_code"]
                for artifact in payload.get("artifacts", []) or []:
                    artifact_ids.append(artifact.get("artifact_id"))
                continue
            if record is None:
                summary["stages"][stage] = {"state": "pending"}
                continue
            outcome = json.loads(record["outcome_json"] or "{}")
            summary["stages"][stage] = {
                "state": record["state"],
                "attempts": record["attempts"],
                "duration_s": record["latency_s"],
                "error_code": outcome.get("error_code"),
                "detail": outcome.get("detail"),
            }
            for artifact in outcome.get("artifacts", []) or []:
                artifact_ids.append(artifact.get("artifact_id"))
            if outcome.get("validation"):
                last_validation = ValidationReport(**outcome["validation"])
            if record["state"] == "failed" and not error_code:
                error_code = outcome.get("error_code")
        return ToolResult(job_id=job_id, state=job_row["state"], result_summary=summary,
                          artifact_ids=[a for a in artifact_ids if a],
                          validation=last_validation, error_code=error_code)


MAX_HASH_BYTES = 64 * 1024 * 1024          # per artifact tree; beyond this we fall back to names+sizes


def _digest_path(path: Path) -> list[Any]:
    """Content digest of a file or a directory tree (bounded), for cache invalidation."""
    if not path.exists():
        return ["missing", str(path)]
    files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
    total = sum(p.stat().st_size for p in files)
    if total > MAX_HASH_BYTES:
        return ["big", len(files), total]   # content hashing is not worth it here
    h = hashlib.sha256()
    for file in files:
        h.update(str(file.relative_to(path) if path.is_dir() else file.name).encode())
        h.update(b"\0")
        try:
            h.update(file.read_bytes())
        except OSError:
            h.update(b"<unreadable>")
        h.update(b"\0")
    return ["digest", len(files), total, h.hexdigest()[:32]]


def _digest_inputs(project_root: Path, workspace: Path) -> list[Any]:
    """Stage 1 has no upstream stage: bind the declared manifest and its input directory."""
    manifest = os.environ.get("CHEMCOMPASS_STAGE1_MANIFEST")
    candidates = []
    if manifest:
        candidates.append(Path(manifest))
    candidates.append(Path(workspace) / "01_smiles/source_manifest.json")
    for candidate in candidates:
        if candidate.is_file():
            parts: list[Any] = ["manifest", str(candidate), _digest_path(candidate)]
            root = os.environ.get("CHEMCOMPASS_STAGE1_INPUT_ROOT")
            if root and Path(root).is_dir():
                parts.append(["input_root", str(root), _digest_path(Path(root))])
            return parts
    return ["manifest", "absent"]


def terminate_process_group(pid: int, grace_s: float = 5.0) -> bool:
    """SIGTERM the group, then SIGKILL. Returns True when the group is gone."""
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return True
    for sig, wait in ((signal.SIGTERM, 0.1), (signal.SIGKILL, 0.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        deadline = time.time() + (grace_s if sig == signal.SIGTERM else 2.0)
        while time.time() < deadline:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return True
            time.sleep(wait or 0.05)
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


_LOG_HINTS = ("exit=", "error", "traceback", "no such file", "not found", "refused",
              "permission denied", "cannot", "failed")


def _stage_log_hint(work_dir, stage: str, *, tail: int = 8192) -> str | None:
    """The last diagnostic line from this stage's own child log, if there is one.

    A stage that fails without a validator detail ("Stage 5: 67 retryable targets") leaves the
    REASON in `logs/stage*-*.log` (a batch `exit=127`, an import error, a refusal). The page shows
    the detail, so that is where it has to come from.
    """
    logs = Path(work_dir) / "logs"
    if not logs.is_dir():
        return None
    candidates = sorted(logs.glob("stage%s*.log" % stage)) or sorted(logs.glob("stage*.log"))
    for path in reversed(candidates):
        try:
            with path.open("rb") as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - tail))
                text = handle.read().decode("utf-8", "replace")
        except OSError:
            continue
        for line in reversed(text.splitlines()):
            stripped = line.strip()
            if stripped and any(hint in stripped.lower() for hint in _LOG_HINTS):
                return "%s: %s" % (path.name, stripped[:300])
    return None


def _last_meaningful_line(text: str | None) -> str | None:
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line:
            return line[:400]
    return None
