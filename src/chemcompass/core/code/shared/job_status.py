"""One machine-readable job/status document for non-terminal callers.

A terminal reads the banner; a **web backend, a CI job or the Observer cannot**. They need a stable
JSON document and a defined state vocabulary. This module is the single implementation of both, so
the four module CLIs and the Observer cannot disagree about what "running" means.

Contract (docs/WEB_INTEGRATION.md):

    {
      "contract": "chemcompass.job_status/1",
      "job_id":   "<run id, or null when nothing has started>",
      "module":   "synthesis_planner",
      "work_dir": "/abs/path/to/workspace",
      "state":    "pending|running|succeeded|failed|blocked|cancelled",
      "progress": {"total": 3, "succeeded": 1, "running": 0, "pending": 2, ...},
      "stages":   [{"stage": "askcos", "state": "pending", "detail": null, "artifacts": []}],
      "error_code": null,   # non-null only after a failure ("stage_failed:<stage>")
      "artifacts": {"askcos": ["/abs/path/03_askcos_raw"]},
      "updated_at": "2026-09-28T16:00:00+00:00"
    }

Two rules this module exists to keep:

* **A read path never writes.** `build_job_status()` is pure; `write_status_file()` (the optional
  artifact a web backend can poll without running Python) is a separate, explicit call.
* **A state is one of six.** Anything the callers used to print (`done`, `waiting`, `ok`, `error`,
  `not started`) is normalised here, so a caller never has to know two vocabularies.
"""
from __future__ import annotations

import json
import os
import signal
import time
from datetime import datetime, timezone
from pathlib import Path

CONTRACT = "chemcompass.job_status/1"

#: The complete vocabulary. A caller may rely on these six and nothing else.
JOB_STATES = ("pending", "running", "succeeded", "failed", "blocked", "cancelled")
TERMINAL_STATES = ("succeeded", "failed", "cancelled")

#: How other parts of the codebase spell the same six states.
#:
#: Every canonical name maps to ITSELF first: `normalise_state("succeeded")` used to return
#: "pending", because the table listed only the other spellings (`done`, `ok`, `complete`).
#: Any caller writing the vocabulary this contract publishes -- a web backend storing
#: `state: "succeeded"` for example -- got "pending" back. Found 2026-09-29 while wiring the
#: orchestrator's `status --json`.
_STATE_ALIASES = {
    **{state: state for state in JOB_STATES},
    "done": "succeeded", "complete": "succeeded", "completed": "succeeded", "ok": "succeeded",
    "running": "running", "in_progress": "running", "stalled": "running", "started": "running",
    "pending": "pending", "not_started": "pending", "idle": "pending", "missing": "pending",
    "waiting": "blocked", "blocked": "blocked", "prereq": "blocked", "refused": "blocked",
    "failed": "failed", "error": "failed", "failure": "failed",
    "cancelled": "cancelled", "canceled": "cancelled",
}

#: Aggregate precedence: a failure outranks a block, which outranks work in flight.
_PRECEDENCE = ("failed", "cancelled", "blocked", "running", "pending", "succeeded")

#: The environment variable a service sets so that every status document of one job carries its id.
JOB_ID_ENV = "CHEMCOMPASS_JOB_ID"

REQUIRED_KEYS = ("contract", "job_id", "module", "work_dir", "state", "progress", "stages",
                 "error_code", "artifacts", "updated_at")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def state_from_check(ok, reason=None) -> str:
    """The tri-state behind a stage check — never collapse "not started" into "failed".

    `_safe_stage_check()` returns ``(False, None/'')`` when a validator found nothing because
    nothing exists yet (fresh clone, empty workspace), and ``(False, "<reason>")`` when it looked at
    real artifacts and refused them. Reporting the first as FAILED would tell a web backend that an
    untouched job is broken; reporting the second as PENDING would hide a real refusal. Both cases
    are tested.
    """
    if ok:
        return "succeeded"
    return "failed" if str(reason or "").strip() else "pending"


def normalise_state(raw, ok=None) -> str:
    """Map any internal spelling onto the six public states (never raise on an unknown one)."""
    state = _STATE_ALIASES.get(str(raw or "").strip().lower())
    if state is None:
        state = "succeeded" if ok is True else ("pending" if ok is None else "failed")
    if ok is True and state == "pending":
        state = "succeeded"
    return state


def aggregate_state(states) -> str:
    states = [s for s in states]
    if not states:
        return "pending"
    for state in _PRECEDENCE:
        if state in states:
            return state
    return "pending"


def _entry(stage, state, detail=None, artifacts=None) -> dict:
    spec = stage if isinstance(stage, dict) else {}
    name = spec.get("node_id") or spec.get("stage") or str(stage)
    if detail is None:
        detail = spec.get("detail")
    if artifacts is None:
        artifacts = spec.get("artifacts") or []
    if state is None and "ok" in spec:
        resolved = state_from_check(spec.get("ok"), detail)
    else:
        resolved = normalise_state(state, spec.get("ok"))
    return {"stage": name, "state": resolved,
            "detail": detail, "artifacts": [str(a) for a in artifacts]}


def build_job_status(*, work_dir, stages, module="pipeline", job_id=None,
                     error_code=None, updated_at=None) -> dict:
    """Build the document. PURE -- it reads nothing and writes nothing.

    ``stages`` accepts what the existing callers already have: ``(stage_dict, raw_state)`` pairs
    (the Observer's ``check_all_stages()``), plain dicts, or bare stage names. Pass ``raw_state``
    explicitly for those that only have a boolean.
    """
    # A backend that runs one job per subprocess can pass the id through the environment; the
    # document then carries it without the caller having to thread it through every call site
    # (docs/WEB_INTEGRATION.md section 2). An explicit argument still wins.
    if job_id is None:
        job_id = (os.environ.get(JOB_ID_ENV) or "").strip() or None

    entries = []
    for item in stages:
        if isinstance(item, tuple) and len(item) == 2:
            spec, state = item
            entries.append(_entry(spec, state))
        elif isinstance(item, dict):
            if "state" in item or "status" in item:
                entries.append(_entry(item, item.get("state", item.get("status"))))
            else:                                    # {"stage": ..., "ok": bool, "detail": ...}
                entries.append(_entry(item, None))
        else:
            entries.append(_entry(str(item), "pending"))

    states = [e["state"] for e in entries]
    progress = {"total": len(entries)}
    for state in JOB_STATES:
        progress[state] = states.count(state)
    # `error_code` means "something went wrong", so it is set by FAILURE only. A stage that is
    # `blocked` because the stages before it have not run yet is the normal state of a fresh
    # workspace -- a web UI reads that from `progress.blocked` / `stages[].state`, and setting an
    # error there would paint an untouched job red.
    if not error_code:
        for e in entries:
            if e["state"] == "failed":
                error_code = "stage_failed:%s" % e["stage"]
                break
    return {
        "contract": CONTRACT,
        "job_id": job_id,
        "module": module,
        "work_dir": str(work_dir),
        "work_dir_exists": Path(work_dir).is_dir(),
        "state": aggregate_state(states),
        "progress": progress,
        "stages": entries,
        "error_code": error_code,
        "artifacts": {e["stage"]: e["artifacts"] for e in entries if e["artifacts"]},
        "updated_at": updated_at or now(),
    }


def render(status: dict) -> str:
    """A one-line-per-stage summary for humans (the JSON is the contract, this is for the console)."""
    lines = ["%s — %s  [%s]" % (status["module"], status["work_dir"], status["state"])]
    for e in status["stages"]:
        lines.append("  %-14s %-10s%s" % (e["stage"], e["state"],
                                          ("  (%s)" % e["detail"]) if e["detail"] else ""))
    if status.get("error_code"):
        lines.append("  error_code: %s" % status["error_code"])
    return "\n".join(lines)


def dumps(status: dict, indent: int = 2) -> str:
    return json.dumps(status, ensure_ascii=False, indent=indent, sort_keys=False)


def validate_status(status) -> list:
    """The document must satisfy its own contract -- a caller should never have to guess."""
    problems = []
    if not isinstance(status, dict):
        return ["status is not a mapping"]
    for key in REQUIRED_KEYS:
        if key not in status:
            problems.append("missing key: %s" % key)
    if status.get("contract") != CONTRACT:
        problems.append("contract must be %r" % CONTRACT)
    if status.get("state") not in JOB_STATES:
        problems.append("state %r is not one of %s" % (status.get("state"), list(JOB_STATES)))
    for e in status.get("stages") or []:
        if not isinstance(e, dict) or e.get("state") not in JOB_STATES:
            problems.append("stage entry with an invalid state: %r" % (e,))
    progress = status.get("progress") or {}
    if progress.get("total") != len(status.get("stages") or []):
        problems.append("progress.total does not match the stage list")
    return problems


def write_status_file(work_dir, status: dict) -> Path:
    """Persist the document as ``<work_dir>/.job_status.json`` so a poller need not run Python.

    This is a WRITE, so it is a separate call from ``build_job_status()`` -- completion hooks and
    explicit CLI flags use it; validators and read paths never do.
    """
    from stage_monitor import atomic_json               # one atomic-write implementation
    path = Path(work_dir) / ".job_status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, status)
    return path


def terminate_process_group(pid, timeout=10.0, grace=0.1) -> dict:
    """Cancel a job: SIGTERM its whole process group, SIGKILL what is left.

    The stage launchers start their own session (`start_new_session=True`), so killing the group is
    what actually stops the *work* -- signalling only the parent leaves the MCTS workers running.
    Returns a small report rather than raising, so a web backend can always answer "what happened".
    """
    report = {"pid": int(pid), "group_signalled": False, "terminated": False, "error": None}
    try:
        pgid = os.getpgid(int(pid))
    except (ProcessLookupError, ValueError):
        return report                                    # already gone
    except OSError as exc:
        report["error"] = str(exc)
        return report
    try:
        os.killpg(pgid, signal.SIGTERM)
        report["group_signalled"] = True
    except ProcessLookupError:
        return report
    except OSError as exc:
        report["error"] = str(exc)
        return report
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        try:
            os.kill(int(pid), 0)
        except OSError:
            report["terminated"] = True
            return report
        time.sleep(grace)
    try:
        os.killpg(pgid, signal.SIGKILL)
        report["terminated"] = True
    except OSError as exc:
        report["error"] = str(exc)
    return report
