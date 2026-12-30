"""SQLite job store + durable stage queue: the authority for "was this submitted,
did it run, how often, and who owns it right now".

LangGraph checkpoints record where a conversation/workflow is; they are *not* a record of
external work. A checkpoint can be replayed, so "succeeded" in a checkpoint is not proof that
the compute ran. This store is, and its unique ``exec_key`` is what makes a replayed graph
attach to an existing execution instead of paying for it twice.

The queue is deliberately in the same file: a job and its pending work must not be able to
disagree across two stores, and SQLite gives us one atomic claim statement.
"""
from __future__ import annotations

import hashlib
import json
import os
import contextlib
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..domain.models import ExecutionRecord, JobRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id      TEXT PRIMARY KEY,
    project_id  TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    work_dir    TEXT NOT NULL,
    request     TEXT NOT NULL,
    spec_hash   TEXT NOT NULL,
    spec_json   TEXT NOT NULL,
    state       TEXT NOT NULL,
    error_code  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_identity ON jobs(project_id, run_id, spec_hash);

CREATE TABLE IF NOT EXISTS executions (
    exec_key    TEXT PRIMARY KEY,
    job_id      TEXT NOT NULL,
    stage       TEXT NOT NULL,
    work_dir    TEXT NOT NULL,
    state       TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    rc          INTEGER,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    latency_s   REAL,
    log_path    TEXT,
    outcome_json TEXT,
    pid         INTEGER,
    cancelled   INTEGER NOT NULL DEFAULT 0,
    failures    INTEGER NOT NULL DEFAULT 0,
    owner       TEXT
);
CREATE INDEX IF NOT EXISTS executions_job ON executions(job_id, stage);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id  TEXT NOT NULL,
    ts      TEXT NOT NULL,
    kind    TEXT NOT NULL,
    payload TEXT
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, id);

CREATE TABLE IF NOT EXISTS ledger (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    stage  TEXT NOT NULL,
    ts     TEXT NOT NULL,
    units  REAL NOT NULL DEFAULT 1.0,
    note   TEXT
);

CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS execution_attempts (
    attempt_id   TEXT PRIMARY KEY,
    exec_key     TEXT NOT NULL,
    job_id       TEXT NOT NULL,
    stage        TEXT NOT NULL,
    owner        TEXT NOT NULL,
    pid          INTEGER,
    state        TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    outcome_json TEXT
);
CREATE INDEX IF NOT EXISTS attempts_exec ON execution_attempts(exec_key);
CREATE INDEX IF NOT EXISTS attempts_job ON execution_attempts(job_id, state);

CREATE TABLE IF NOT EXISTS stage_requests (
    job_id       TEXT NOT NULL,
    stage        TEXT NOT NULL,
    ts           TEXT NOT NULL,
    state        TEXT NOT NULL,
    error_code   TEXT,
    detail       TEXT,
    outcome_json TEXT,
    exec_key     TEXT,
    generation   INTEGER,
    seq          INTEGER,
    req_seq      INTEGER,
    PRIMARY KEY (job_id, stage)
);

CREATE TABLE IF NOT EXISTS job_executions (
    job_id    TEXT NOT NULL,
    stage     TEXT NOT NULL,
    exec_key  TEXT NOT NULL,
    linked_at TEXT NOT NULL,
    PRIMARY KEY (job_id, stage)
);

CREATE TABLE IF NOT EXISTS approvals (
    job_id      TEXT NOT NULL,
    stage       TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    PRIMARY KEY (job_id, stage)
);

CREATE TABLE IF NOT EXISTS queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    stage       TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'pending',
    priority    INTEGER NOT NULL DEFAULT 100,
    enqueued_at TEXT NOT NULL,
    claimed_at  TEXT,
    finished_at TEXT,
    worker_id   TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    pid         INTEGER,
    last_error  TEXT,
    outcome_json TEXT
);
CREATE INDEX IF NOT EXISTS queue_state ON queue(state, priority, id);
CREATE UNIQUE INDEX IF NOT EXISTS queue_open_item
    ON queue(job_id, stage) WHERE state IN ('pending', 'claimed');
"""

_EXTRA_COLUMNS = {
    "executions": (("pid", "INTEGER"), ("cancelled", "INTEGER NOT NULL DEFAULT 0"),
                   ("failures", "INTEGER NOT NULL DEFAULT 0"), ("owner", "TEXT")),
    "queue": (("outcome_json", "TEXT"),),
    "stage_requests": (("exec_key", "TEXT"), ("generation", "INTEGER"), ("seq", "INTEGER"),
                       ("req_seq", "INTEGER")),
    "executions": (("pid", "INTEGER"), ("cancelled", "INTEGER NOT NULL DEFAULT 0"),
                   ("failures", "INTEGER NOT NULL DEFAULT 0"), ("owner", "TEXT"),
                   ("claim_seq", "INTEGER")),
    "execution_attempts": (("seq", "INTEGER"),),
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._session() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    @contextlib.contextmanager
    def _session(self):
        """A connection that is CLOSED at the end, not just committed.

        `with sqlite3.connect(...) as conn` commits and rolls back -- it does not close. Every call
        written that way leaked one file descriptor (plus the WAL and shm handles) for the lifetime
        of the process: a worker polling once a second reached 108 open descriptors in two minutes,
        and a reader that runs for an hour would die with "unable to open database file". The
        context manager was the bug, not the schema.
        """
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Additive migration for stores created before the queue milestone."""
        for table, columns in _EXTRA_COLUMNS.items():
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}
            for name, decl in columns:
                if name not in existing:
                    conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, decl))

    # -- jobs ------------------------------------------------------------
    def create_job(self, *, job_id: str, project_id: str, run_id: str, work_dir: str,
                   request: str, spec: dict[str, Any], spec_hash: str) -> tuple[JobRecord, bool]:
        ts = now()
        with self._lock, self._session() as conn:
            existing = conn.execute(
                "SELECT * FROM jobs WHERE project_id=? AND run_id=? AND spec_hash=?",
                (project_id, run_id, spec_hash)).fetchone()
            if existing:
                return _job(existing), False
            conn.execute(
                "INSERT INTO jobs(job_id, project_id, run_id, work_dir, request, spec_hash, spec_json,"
                " state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (job_id, project_id, run_id, work_dir, request, spec_hash,
                 json.dumps(spec, sort_keys=True), "pending", ts, ts))
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return _job(row), True

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return _job(row) if row else None

    def set_job_state(self, job_id: str, state: str, error_code: str | None = None, *,
                      allow_regression: bool = False) -> None:
        """Record a lifecycle state, but never contradict the committed request views.

        The request views are the authority; a caller that computed an aggregate earlier may be
        stale by the time it writes. ``cancelled`` is written as given (it is terminal and always
        reflected by the aggregate anyway); any other state is replaced by a fresh in-transaction
        aggregate (review R12-01).
        """
        conn = self._connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return
            if row["state"] == "cancelled" and state != "cancelled":
                conn.execute("COMMIT")
                return
            if state == "cancelled":
                conn.execute("UPDATE jobs SET state='cancelled', error_code=?, updated_at=?"
                             " WHERE job_id=?", (error_code or "cancelled", now(), job_id))
            else:
                aggregated = self._aggregate_state_in_txn(conn, job_id)[0]
                if row["state"] == "succeeded" and aggregated in ("running", "pending") and not allow_regression:
                    conn.execute("COMMIT")
                    return
                conn.execute("UPDATE jobs SET state=?, error_code=?, updated_at=? WHERE job_id=?",
                             (aggregated, error_code, now(), job_id))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def list_jobs(self, limit: int = 20) -> list[JobRecord]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [_job(r) for r in rows]

    # -- executions (idempotency + retry budget) --------------------------
    def get_execution(self, exec_key: str) -> ExecutionRecord | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM executions WHERE exec_key=?", (exec_key,)).fetchone()
        return _execution(row) if row else None

    def claim_execution(self, *, exec_key: str, job_id: str, stage: str, work_dir: str,
                        max_attempts: int, stale_after_s: int = 24 * 3600) -> tuple[ExecutionRecord | None, str]:
        """Atomically decide whether this caller may run the stage.

        Returns ``(record, verdict)``: ``run`` | ``cached`` | ``in_flight`` | ``exhausted``.

        The read-decide-write block runs inside ``BEGIN IMMEDIATE``, which takes SQLite's write
        lock before the SELECT. A per-instance ``threading.Lock`` cannot do this: two workers are
        two processes. Without the write lock both read "no execution" and both upsert
        ``state='running'`` -- the second silently steals a paid run from the first
        (review F01, 2026-12-03).
        """
        ts = now()
        owner = uuid.uuid4().hex
        attempt_id = uuid.uuid4().hex
        conn = self._connect()
        conn.isolation_level = None          # explicit transaction control
        try:
            conn.execute("BEGIN IMMEDIATE")
            job_row = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if job_row is not None and job_row["state"] == "cancelled":
                # Checked in the same transaction as the claim: a cancel that lands between the
                # caller's read and this claim still wins (review R2-02, 2026-12-03).
                conn.execute("COMMIT")
                return None, "cancelled"
            row = conn.execute("SELECT * FROM executions WHERE exec_key=?", (exec_key,)).fetchone()
            if row and row["state"] == "succeeded":
                conn.execute("COMMIT")
                return _execution(row), "cached"
            if row and row["state"] == "running":
                alive = _pid_alive(row["pid"])
                age = _age_seconds(row["started_at"])
                if alive or (age is not None and age < stale_after_s):
                    conn.execute("COMMIT")
                    return _execution(row), "in_flight"
            conn.execute("INSERT INTO counters(name, value) VALUES ('claim', 0)"
                         " ON CONFLICT(name) DO NOTHING")
            seq = conn.execute("UPDATE counters SET value=value+1 WHERE name='claim'"
                               " RETURNING value").fetchone()["value"]
            if row is not None and row["state"] == "running":
                # This claim takes over an expired attempt. Close it here, in the same
                # transaction, so a later `cancel` on the old job cannot mistake it for the
                # current attempt (review R4-02).
                conn.execute("UPDATE execution_attempts SET state='superseded', finished_at=?"
                             " WHERE exec_key=? AND state='running'", (ts, exec_key))
            attempts = (row["attempts"] if row else 0) + 1
            failures = row["failures"] if row else 0
            # The budget is a FAILURE budget: a stage that legitimately waits (opt-in, running
            # fallback scan) is re-runnable, a stage that keeps failing is not.
            if failures >= max_attempts:
                conn.execute("COMMIT")
                return (_execution(row) if row else None), "exhausted"
            conn.execute(
                "INSERT INTO executions(exec_key, job_id, stage, work_dir, state, attempts,"
                " started_at, owner, claim_seq) VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(exec_key) DO UPDATE SET state='running', attempts=?, started_at=?,"
                " rc=NULL, finished_at=NULL, latency_s=NULL, log_path=NULL, outcome_json=NULL,"
                " pid=NULL, cancelled=0, owner=excluded.owner, claim_seq=excluded.claim_seq",
                (exec_key, job_id, stage, work_dir, "running", attempts, ts, owner, seq,
                 attempts, ts))
            conn.execute(
                "INSERT INTO execution_attempts(attempt_id, exec_key, job_id, stage, owner, state,"
                " started_at, seq) VALUES (?,?,?,?,?,?,?,?)",
                (attempt_id, exec_key, job_id, stage, owner, "running", ts, seq))
            row = conn.execute("SELECT * FROM executions WHERE exec_key=?", (exec_key,)).fetchone()
            conn.execute("COMMIT")
            record = _execution(row)
            record.attempt_id = attempt_id
            record.claim_seq = seq
            return record, "run"
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def record_failure(self, exec_key: str, owner: str | None = None) -> None:
        with self._lock, self._session() as conn:
            if owner:
                conn.execute("UPDATE executions SET failures=failures+1 WHERE exec_key=? AND owner=?",
                             (exec_key, owner))
            else:
                conn.execute("UPDATE executions SET failures=failures+1 WHERE exec_key=?", (exec_key,))

    def set_execution_pid(self, exec_key: str, pid: int, owner: str | None = None) -> None:
        with self._lock, self._session() as conn:
            if owner:
                conn.execute("UPDATE executions SET pid=? WHERE exec_key=? AND owner=?",
                             (pid, exec_key, owner))
                conn.execute("UPDATE execution_attempts SET pid=? WHERE exec_key=? AND owner=?",
                             (pid, exec_key, owner))
            else:
                conn.execute("UPDATE executions SET pid=? WHERE exec_key=?", (pid, exec_key))

    def execution_pid(self, exec_key: str) -> int | None:
        with self._session() as conn:
            row = conn.execute("SELECT pid FROM executions WHERE exec_key=?", (exec_key,)).fetchone()
        return row["pid"] if row else None

    def finish_execution(self, exec_key: str, *, state: str, rc: int | None, latency_s: float | None,
                         log_path: str | None, outcome: dict, owner: str | None = None) -> bool:
        """Record the verdict. ``owner`` must match the claim token, or the write is refused.

        Without the ownership check a stale worker (whose claim was reclaimed after a crash)
        could overwrite the verdict of the worker that actually owns the execution.
        """
        with self._lock, self._session() as conn:
            row = conn.execute("SELECT cancelled, owner FROM executions WHERE exec_key=?",
                              (exec_key,)).fetchone()
            if row is None:
                return False
            if owner is not None and row["owner"] != owner:
                return False
            if row["cancelled"]:
                # A cancel that landed while the stage was finishing wins -- including against a
                # locally successful gate. The column and the document are decided here, in one
                # transaction, so no caller can keep reporting `succeeded` (review R5-01).
                state = "cancelled"
                outcome = {**outcome, "state": "cancelled", "error_code": "cancelled",
                           "error_category": "cancelled",
                           "detail": outcome.get("detail") or "cancelled"}
            payload = json.dumps(outcome, ensure_ascii=False, default=str)
            conn.execute(
                "UPDATE executions SET state=?, rc=?, finished_at=?, latency_s=?, log_path=?, outcome_json=?"
                " WHERE exec_key=?",
                (state, rc, now(), latency_s, log_path, payload, exec_key))
            if owner:
                conn.execute("UPDATE execution_attempts SET state=?, finished_at=?, outcome_json=?"
                             " WHERE exec_key=? AND owner=?",
                             (state, now(), payload, exec_key, owner))
        return True

    def update_outcome(self, exec_key: str, outcome: dict) -> None:
        """Rewrite only the outcome document (artifact index refresh). Never the verdict."""
        with self._lock, self._session() as conn:
            conn.execute("UPDATE executions SET outcome_json=? WHERE exec_key=?",
                         (json.dumps(outcome, ensure_ascii=False, default=str), exec_key))

    TERMINAL_REQUEST_STATES = ("succeeded", "failed", "blocked", "cancelled")

    # -- job state derived from the committed request views ------------------
    def _aggregate_state_in_txn(self, conn, job_id: str) -> tuple[str, str | None]:
        """Lifecycle state implied by the request views, read inside the caller's transaction."""
        job = conn.execute("SELECT state, spec_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if job is None:
            return "pending", None
        if job["state"] == "cancelled":
            return "cancelled", "cancelled"
        stages = (json.loads(job["spec_json"]) or {}).get("stages") or []
        rows = {row["stage"]: row for row in conn.execute(
            "SELECT stage, state, error_code FROM stage_requests WHERE job_id=?", (job_id,))}
        states = [rows[stage]["state"] for stage in stages if stage in rows]
        if not states:
            return "pending", None
        if "failed" in states:
            errored = next(rows[s] for s in stages if s in rows and rows[s]["state"] == "failed")
            return "failed", errored["error_code"]
        if "blocked" in states:
            blocked = next(rows[s] for s in stages if s in rows and rows[s]["state"] == "blocked")
            return "blocked", blocked["error_code"]
        if "running" in states:
            return "running", None
        if len(states) == len(stages) and all(state == "succeeded" for state in states):
            return "succeeded", None
        return "pending", None

    def _apply_aggregate_in_txn(self, conn, job_id: str) -> str:
        state, error = self._aggregate_state_in_txn(conn, job_id)
        conn.execute("UPDATE jobs SET state=?, error_code=?, updated_at=? WHERE job_id=?",
                     (state, error, now(), job_id))
        return state

    def refresh_job_state(self, job_id: str) -> str:
        """Re-derive and store the job state from the current request views.

        One writer, one transaction: no caller may hand in an aggregate it computed earlier
        (review R12-01, 2026-12-07).
        """
        conn = self._connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = self._apply_aggregate_in_txn(conn, job_id)
            conn.execute("COMMIT")
            return state
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def next_request_seq(self) -> int:
        """Monotonic order for *requests*, allocated before any check runs.

        A request that is refused before it can claim still needs an identity: "cancelled" and
        "prerequisite not ready" are answers about *now*, not stale observations
        (review R9-01, 2026-12-03).
        """
        with self._lock, self._session() as conn:
            conn.execute("INSERT INTO counters(name, value) VALUES ('request', 0)"
                         " ON CONFLICT(name) DO NOTHING")
            row = conn.execute("UPDATE counters SET value=value+1 WHERE name='request'"
                               " RETURNING value").fetchone()
        return int(row["value"])

    def record_request(self, job_id: str, stage: str, outcome: dict, *,
                       exec_key: str | None = None, generation: int | None = None,
                       seq: int | None = None, req_seq: int | None = None) -> dict:
        """Commit the verdict of this request. Returns the authoritative document.

        The row is bound to the execution generation it describes, because a terminal verdict is
        only evidence for *its own* computation:

        * a job cancelled before the commit wins, even over a local `succeeded`;
        * within the **same** generation, a late non-terminal observation may not replace the
          committed terminal (round 6);
        * from a **new** generation (re-run after invalidation, new exec key), the current view
          must follow the new attempt — otherwise an old `succeeded` is reported while the new
          run is still going and later fails (review R7-01, 2026-12-03).
        """
        conn = self._connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            job_cancelled = job is not None and job["state"] == "cancelled"
            existing = conn.execute(
                "SELECT state, exec_key, generation, seq, req_seq, outcome_json FROM stage_requests"
                " WHERE job_id=? AND stage=?", (job_id, stage)).fetchone()
            # Cancellation is a global constraint, not a verdict that competes for publication
            # order: it must not be filtered out because the call that noticed it is old, and it
            # must not roll the current run's identity back (review R10-01, 2026-12-04).
            if job_cancelled:
                payload = {**outcome, "state": "cancelled", "error_code": "cancelled",
                           "error_category": "cancelled", "artifacts": [],
                           "detail": "job cancelled"}
                if existing is not None:
                    payload["exec_key"] = existing["exec_key"]
                    payload["generation"] = existing["generation"]
                    payload["seq"] = existing["seq"]
                    payload["req_seq"] = max(existing["req_seq"] or 0, req_seq or 0) or None
                    conn.execute(
                        "UPDATE stage_requests SET ts=?, state='cancelled', error_code='cancelled',"
                        " detail=?, outcome_json=? WHERE job_id=? AND stage=?",
                        (now(), payload["detail"],
                         json.dumps(payload, ensure_ascii=False, default=str), job_id, stage))
                else:
                    payload["exec_key"] = exec_key
                    payload["generation"] = generation
                    payload["seq"] = seq
                    payload["req_seq"] = req_seq
                    conn.execute(
                        "INSERT INTO stage_requests(job_id, stage, ts, state, error_code, detail,"
                        " outcome_json, exec_key, generation, seq, req_seq)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(job_id, stage) DO UPDATE SET ts=excluded.ts,"
                        " state='cancelled', error_code='cancelled', detail=excluded.detail,"
                        " outcome_json=excluded.outcome_json",
                        (job_id, stage, now(), "cancelled", "cancelled", payload["detail"],
                         json.dumps(payload, ensure_ascii=False, default=str), exec_key, generation,
                         seq, req_seq))
                self._apply_aggregate_in_txn(conn, job_id)
                conn.execute("COMMIT")
                return payload

            new_state = outcome.get("state")
            # Publication order, decided here so no caller can pick its own rule:
            #   * same claim -> the round-6 rule (a late non-terminal observation cannot roll
            #     back that claim's terminal verdict);
            #   * different claims -> claim order, so a request that read the cache before a
            #     newer run started cannot publish over it (R8-01);
            #   * either side without a claim -> request order, because "cancelled" or
            #     "prerequisite not ready" from a NEW request is a fact about now, while a
            #     delayed old request still loses to a newer revision (R9-01).
            publish = True
            if existing is not None:
                existing_seq = existing["seq"]
                existing_req = existing["req_seq"]
                existing_state = existing["state"]
                if existing_seq is not None and seq is not None:
                    if seq < existing_seq:
                        publish = False
                    elif seq == existing_seq:
                        # Same computation, two requests: the execution's own terminal beats a
                        # late observation, but two competing terminals are ordered by their
                        # request revisions -- a newer re-validation failure must not be
                        # overwritten by an older success (review R11-01, 2026-12-04).
                        incoming_terminal = new_state in self.TERMINAL_REQUEST_STATES
                        existing_terminal = existing_state in self.TERMINAL_REQUEST_STATES
                        if existing_terminal and not incoming_terminal:
                            publish = False
                        elif incoming_terminal and not existing_terminal:
                            publish = True
                        else:
                            publish = (req_seq is None or existing_req is None
                                       or req_seq >= existing_req)
                else:
                    publish = (req_seq is not None
                               and (existing_req is None or req_seq > existing_req))
                if not publish:
                    conn.execute("COMMIT")
                    payload = json.loads(existing["outcome_json"] or "{}")
                    payload.setdefault("state", existing_state)
                    payload["exec_key"] = existing["exec_key"]
                    payload["generation"] = existing["generation"]
                    payload["seq"] = existing_seq
                    payload["req_seq"] = existing_req
                    return payload
            conn.execute(
                "INSERT INTO stage_requests(job_id, stage, ts, state, error_code, detail,"
                " outcome_json, exec_key, generation, seq, req_seq)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(job_id, stage) DO UPDATE SET ts=excluded.ts, state=excluded.state,"
                " error_code=excluded.error_code, detail=excluded.detail,"
                " outcome_json=excluded.outcome_json, exec_key=excluded.exec_key,"
                " generation=excluded.generation, seq=excluded.seq, req_seq=excluded.req_seq",
                (job_id, stage, now(), new_state, outcome.get("error_code"),
                 outcome.get("detail"), json.dumps(outcome, ensure_ascii=False, default=str),
                 exec_key, generation, seq, req_seq))
            self._apply_aggregate_in_txn(conn, job_id)
            conn.execute("COMMIT")
            return outcome
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def request_result(self, job_id: str, stage: str) -> dict | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM stage_requests WHERE job_id=? AND stage=?",
                               (job_id, stage)).fetchone()
        if row is None:
            return None
        payload = json.loads(row["outcome_json"] or "{}") or {}
        payload.setdefault("state", row["state"])
        payload.setdefault("error_code", row["error_code"])
        payload.setdefault("detail", row["detail"])
        payload["exec_key"] = row["exec_key"]
        payload["generation"] = row["generation"]
        payload["seq"] = row["seq"]
        payload["req_seq"] = row["req_seq"]
        return payload

    def attempts_for_job(self, job_id: str, limit: int = 50) -> list[dict]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM execution_attempts WHERE job_id=?"
                                " ORDER BY started_at DESC LIMIT ?", (job_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def link_execution(self, job_id: str, stage: str, exec_key: str) -> None:
        """Associate this job's stage with an execution row (which may be shared).

        The execution key identifies *the computation*, not the job: a job that widens its stage
        list legitimately reuses an earlier run. The job must still be able to read that result
        back, so the association is recorded instead of rewriting the execution's job_id (which
        would destroy the original job's provenance).
        """
        with self._lock, self._session() as conn:
            conn.execute("INSERT INTO job_executions(job_id, stage, exec_key, linked_at)"
                         " VALUES (?,?,?,?) ON CONFLICT(job_id, stage) DO UPDATE SET"
                         " exec_key=excluded.exec_key, linked_at=excluded.linked_at",
                         (job_id, stage, exec_key, now()))

    def execution_for_stage(self, job_id: str, stage: str) -> str | None:
        with self._session() as conn:
            row = conn.execute("SELECT exec_key FROM job_executions WHERE job_id=? AND stage=?",
                               (job_id, stage)).fetchone()
        return row["exec_key"] if row else None

    def invalidate_execution(self, exec_key: str, reason: str) -> None:
        """Drop a cached verdict that no longer passes the gate, so the stage can re-run."""
        with self._lock, self._session() as conn:
            conn.execute("UPDATE executions SET state='invalid', outcome_json=?, cancelled=0"
                         " WHERE exec_key=? AND state='succeeded'",
                         (json.dumps({"_invalidated": reason}), exec_key))

    # -- approvals --------------------------------------------------------
    def approve(self, job_id: str, stage: str, approved_by: str = "user") -> None:
        with self._lock, self._session() as conn:
            conn.execute("INSERT INTO approvals(job_id, stage, approved_by, approved_at)"
                         " VALUES (?,?,?,?) ON CONFLICT(job_id, stage) DO UPDATE SET"
                         " approved_by=excluded.approved_by, approved_at=excluded.approved_at",
                         (job_id, stage, approved_by, now()))

    def is_approved(self, job_id: str, stage: str) -> bool:
        with self._session() as conn:
            row = conn.execute("SELECT 1 FROM approvals WHERE job_id=? AND stage=?",
                               (job_id, stage)).fetchone()
        return row is not None

    def approvals_for_job(self, job_id: str) -> list[dict]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM approvals WHERE job_id=? ORDER BY approved_at",
                                (job_id,)).fetchall()
        return [dict(r) for r in rows]

    def read_snapshot(self, job_id: str) -> dict | None:
        """One consistent read of everything a status response needs.

        Separate reads each get their own snapshot, so a status built from them can mix an old
        job row with a new stage verdict (review R13-01, 2026-12-07). One transaction, one
        snapshot, one response.
        """
        conn = self._connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN")
            job = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None:
                conn.execute("COMMIT")
                return None
            requests = {row["stage"]: dict(row) for row in conn.execute(
                "SELECT * FROM stage_requests WHERE job_id=?", (job_id,))}
            executions = [dict(row) for row in conn.execute(
                "SELECT e.* FROM executions e WHERE e.job_id=?"
                " OR e.exec_key IN (SELECT exec_key FROM job_executions WHERE job_id=?)"
                " ORDER BY e.started_at", (job_id, job_id))]
            budget = conn.execute("SELECT COALESCE(SUM(units), 0) AS total FROM ledger WHERE job_id=?",
                                  (job_id,)).fetchone()["total"]
            conn.execute("COMMIT")
            return {"job": dict(job), "requests": requests, "executions": executions,
                    "budget_used": float(budget)}
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def executions_for_job(self, job_id: str) -> list[ExecutionRecord]:
        """Executions this job owns OR reuses through the association table."""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT e.* FROM executions e WHERE e.job_id=?"
                " OR e.exec_key IN (SELECT exec_key FROM job_executions WHERE job_id=?)"
                " ORDER BY e.started_at", (job_id, job_id)).fetchall()
        return [_execution(r) for r in rows]

    def running_executions(self, job_id: str) -> list[dict]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT e.exec_key, e.stage, e.pid FROM executions e WHERE e.state='running' AND"
                " (e.job_id=? OR e.exec_key IN (SELECT exec_key FROM job_executions WHERE job_id=?))",
                (job_id, job_id)).fetchall()
        return [dict(r) for r in rows]

    def execution_cancelled(self, exec_key: str) -> bool:
        with self._session() as conn:
            row = conn.execute("SELECT cancelled FROM executions WHERE exec_key=?", (exec_key,)).fetchone()
        return bool(row and row["cancelled"])

    def mark_cancelled(self, exec_key: str) -> None:
        with self._lock, self._session() as conn:
            conn.execute("UPDATE executions SET cancelled=1, state='cancelled', finished_at=?"
                         " WHERE exec_key=? AND state='running'", (now(), exec_key))

    # -- queue ------------------------------------------------------------
    def enqueue(self, job_id: str, stage: str, *, priority: int = 100) -> tuple[int, bool]:
        """Add one stage of one job. Idempotent while an item is open."""
        with self._lock, self._session() as conn:
            row = conn.execute(
                "SELECT id FROM queue WHERE job_id=? AND stage=? AND state IN ('pending','claimed')",
                (job_id, stage)).fetchone()
            if row:
                return int(row["id"]), False
            cur = conn.execute(
                "INSERT INTO queue(job_id, stage, state, priority, enqueued_at) VALUES (?,?,?,?,?)",
                (job_id, stage, "pending", priority, now()))
            return int(cur.lastrowid), True

    def claim(self, worker_id: str, *, stale_after_s: int = 6 * 3600) -> dict | None:
        """Atomic claim of the next pending item (single statement, WAL).

        A ``claimed`` item is reclaimed only when its worker process is gone or the claim is
        older than ``stale_after_s`` -- a long stage must not be stolen just because it is slow.
        """
        ts = now()
        with self._lock, self._session() as conn:
            stale = conn.execute("SELECT id, pid, claimed_at FROM queue WHERE state='claimed'").fetchall()
            for row in stale:
                age = _age_seconds(row["claimed_at"])
                if _pid_alive(row["pid"]):
                    continue
                if age is not None and age < stale_after_s:
                    continue
                conn.execute("UPDATE queue SET state='pending', worker_id=NULL, claimed_at=NULL, pid=NULL"
                             " WHERE id=?", (row["id"],))
            row = conn.execute(
                "SELECT id, job_id, stage FROM queue WHERE state='pending'"
                " ORDER BY priority, id LIMIT 1").fetchone()
            if row is None:
                return None
            updated = conn.execute(
                "UPDATE queue SET state='claimed', worker_id=?, claimed_at=?, attempts=attempts+1"
                " WHERE id=? AND state='pending'", (worker_id, ts, row["id"])).rowcount
            if updated != 1:                      # lost the race to another worker
                return None
            item = conn.execute("SELECT * FROM queue WHERE id=?", (row["id"],)).fetchone()
            return dict(item)

    def set_queue_pid(self, item_id: int, pid: int) -> None:
        with self._lock, self._session() as conn:
            conn.execute("UPDATE queue SET pid=? WHERE id=?", (pid, item_id))

    def complete_item(self, item_id: int, state: str, last_error: str | None = None,
                      outcome: dict | None = None) -> None:
        """Finish a queue item. A `cancelled` item is never re-labelled as failed/succeeded."""
        with self._lock, self._session() as conn:
            row = conn.execute("SELECT state, job_id, stage FROM queue WHERE id=?", (item_id,)).fetchone()
            if row is not None and row["state"] == "cancelled":
                state = "cancelled"
                outcome = {**(outcome or {}), "state": "cancelled", "error_code": "cancelled",
                           "error_category": "cancelled",
                           "detail": (outcome or {}).get("detail") or "cancelled"}
            conn.execute(
                "UPDATE queue SET state = CASE WHEN state='cancelled' THEN 'cancelled' ELSE ? END,"
                " finished_at=?, last_error=COALESCE(?, last_error),"
                " outcome_json=COALESCE(?, outcome_json) WHERE id=?",
                (state, now(), last_error,
                 json.dumps(outcome, ensure_ascii=False, default=str) if outcome else None, item_id))
            if row is not None and row["state"] not in ("succeeded", "failed", "blocked",
                                                        "cancelled"):
                # The compute verdict and the queue terminal state are two different writes; a
                # projector that only sees `stage_finished` can mark a stage done while the item
                # is still claimed. This event is written in the same transaction as the item's
                # final state, so it is the reliable "this attempt is over" signal. Exactly one
                # is emitted per item: a late completion callback cannot add a second.
                self._emit_attempt_finished(conn, row["job_id"], item_id, row["stage"], state,
                                            last_error, (outcome or {}).get("core_version"))

    def queue_items(self, *, state: str | None = None, limit: int = 50) -> list[dict]:
        with self._session() as conn:
            if state:
                rows = conn.execute("SELECT * FROM queue WHERE state=? ORDER BY id LIMIT ?",
                                    (state, limit)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM queue ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def item_for(self, job_id: str, stage: str) -> dict | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM queue WHERE job_id=? AND stage=? ORDER BY id DESC LIMIT 1",
                               (job_id, stage)).fetchone()
        return dict(row) if row else None

    def queue_counts(self) -> dict[str, int]:
        with self._session() as conn:
            rows = conn.execute("SELECT state, COUNT(*) AS n FROM queue GROUP BY state").fetchall()
        return {row["state"]: row["n"] for row in rows}

    @staticmethod
    def _emit_attempt_finished(conn, job_id: str, item_id: int, stage: str, state: str,
                               error_code: str | None, core_version: str | None = None) -> None:
        payload = {"stage": stage, "queue_item_id": item_id, "state": state, "error_code": error_code}
        if core_version is not None:
            payload["core_version"] = core_version
        conn.execute("INSERT INTO events(job_id, ts, kind, payload) VALUES (?,?,?,?)",
                     (job_id, now(), "stage_attempt_finished", json.dumps(payload, ensure_ascii=False)))

    def _cancel_in_txn(self, conn, job_id: str, ts: str) -> dict:
        """Cancel one job completely, inside the caller's transaction."""
        open_items = conn.execute(
            "SELECT id, stage FROM queue WHERE job_id=? AND state IN ('pending','claimed')",
            (job_id,)).fetchall()
        for item in open_items:
            conn.execute("UPDATE queue SET state='cancelled', finished_at=?, last_error='cancelled'"
                         " WHERE id=?", (ts, item["id"]))
            # A cancelled item that never reaches a worker still needs its terminal event, or a
            # projector waiting on `stage_attempt_finished` never closes the stage (review P2-3,
            # 2026-12-07).
            self._emit_attempt_finished(conn, job_id, item["id"], item["stage"], "cancelled",
                                        "cancelled")
        attempts = conn.execute(
            "SELECT attempt_id, exec_key, stage, pid, owner FROM execution_attempts"
            " WHERE job_id=? AND state='running'", (job_id,)).fetchall()
        legacy = conn.execute(
            "SELECT e.exec_key, e.stage, e.pid FROM executions e WHERE e.state='running'"
            " AND e.job_id=? AND NOT EXISTS (SELECT 1 FROM execution_attempts a"
            " WHERE a.exec_key=e.exec_key AND a.state='running')", (job_id,)).fetchall()
        running = [dict(r) for r in attempts] + [dict(r) for r in legacy]
        for row in attempts:
            conn.execute("UPDATE execution_attempts SET state='cancelled', finished_at=?"
                         " WHERE attempt_id=?", (ts, row["attempt_id"]))
            conn.execute("UPDATE executions SET cancelled=1, state='cancelled', finished_at=?"
                         " WHERE exec_key=? AND owner=?", (ts, row["exec_key"], row["owner"]))
        for row in legacy:
            conn.execute("UPDATE executions SET cancelled=1, state='cancelled', finished_at=?"
                         " WHERE exec_key=? AND job_id=?", (ts, row["exec_key"], job_id))
        conn.execute("UPDATE jobs SET state='cancelled', error_code='cancelled', updated_at=?"
                     " WHERE job_id=?", (ts, job_id))
        return {"queue_items": len(open_items),
                "running": [{"exec_key": r["exec_key"], "stage": r["stage"], "pid": r["pid"],
                             "attempt_id": r.get("attempt_id")} for r in running]}

    def cancel_if_active(self, job_id: str) -> dict:
        """Cancel only if there is still something to cancel, decided in ONE write transaction.

        The Web needs this: checking `jobs.state` in one transaction and cancelling in another
        left two holes — a finished run with a freshly enqueued retry was reported as
        "already finished" (and the retry stayed pending), and a worker could finish between the
        check and the cancel, so `succeeded` was rewritten as `cancelled` (review P2-2).
        """
        ts = now()
        conn = self._connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None:
                conn.execute("COMMIT")
                return {"already_finished": False, "queue_items": 0, "running": [],
                        "job_state": None}
            open_items = conn.execute(
                "SELECT COUNT(*) AS n FROM queue WHERE job_id=? AND state IN ('pending','claimed')",
                (job_id,)).fetchone()["n"]
            live = conn.execute(
                "SELECT COUNT(*) AS n FROM execution_attempts WHERE job_id=? AND state='running'",
                (job_id,)).fetchone()["n"]
            if job["state"] in ("succeeded", "failed", "cancelled") and open_items == 0 and live == 0:
                conn.execute("COMMIT")
                return {"already_finished": True, "job_state": job["state"], "queue_items": 0,
                        "running": [], "killed": []}
            summary = self._cancel_in_txn(conn, job_id, ts)
            conn.execute("COMMIT")
            return {**summary, "already_finished": False}
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def cancel_job(self, job_id: str) -> dict:
        """Cancel a job unconditionally (operator kill switch). ``cancel_if_active`` is the
        conditional form the Web uses."""
        ts = now()
        with self._lock, self._session() as conn:
            return self._cancel_in_txn(conn, job_id, ts)

    # -- events / ledger --------------------------------------------------
    def add_event(self, job_id: str, kind: str, payload: dict | None = None) -> None:
        with self._lock, self._session() as conn:
            conn.execute("INSERT INTO events(job_id, ts, kind, payload) VALUES (?,?,?,?)",
                         (job_id, now(), kind, json.dumps(payload or {}, ensure_ascii=False, default=str)))

    def events(self, job_id: str, limit: int = 200) -> list[dict]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM events WHERE job_id=? ORDER BY id DESC LIMIT ?",
                                (job_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def charge(self, job_id: str, stage: str, units: float = 1.0, note: str | None = None) -> None:
        with self._lock, self._session() as conn:
            conn.execute("INSERT INTO ledger(job_id, stage, ts, units, note) VALUES (?,?,?,?,?)",
                         (job_id, stage, now(), units, note))

    def budget_used(self, job_id: str) -> float:
        with self._session() as conn:
            row = conn.execute("SELECT COALESCE(SUM(units), 0) AS total FROM ledger WHERE job_id=?",
                               (job_id,)).fetchone()
        return float(row["total"])


def spec_hash(project_id: str, run_id: str, stages: tuple[str, ...], params: dict[str, Any]) -> str:
    raw = json.dumps({"project": project_id, "run": run_id, "stages": list(stages),
                      "params": params}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _age_seconds(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds()
    except ValueError:
        return None


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, ValueError):
        return False
    except PermissionError:
        return True
    return True


def _job(row: sqlite3.Row) -> JobRecord:
    return JobRecord(job_id=row["job_id"], project_id=row["project_id"], run_id=row["run_id"],
                     work_dir=row["work_dir"], request=row["request"],
                     spec=json.loads(row["spec_json"]), state=row["state"],
                     created_at=row["created_at"], updated_at=row["updated_at"],
                     error_code=row["error_code"])


def _execution(row: sqlite3.Row) -> ExecutionRecord:
    keys = row.keys()
    return ExecutionRecord(exec_key=row["exec_key"], job_id=row["job_id"], stage=row["stage"],
                           work_dir=row["work_dir"], state=row["state"], attempts=row["attempts"],
                           rc=row["rc"], started_at=row["started_at"], finished_at=row["finished_at"],
                           latency_s=row["latency_s"], log_path=row["log_path"],
                           outcome=json.loads(row["outcome_json"] or "{}"),
                           pid=row["pid"] if "pid" in keys else None,
                           owner=row["owner"] if "owner" in keys else None,
                           attempt_id=None,
                           claim_seq=row["claim_seq"] if "claim_seq" in keys else None)
