"""Stage 2b's two pauses, and the detached scan a cancel cannot kill.

The release launches the slow supplier scan with `start_new_session=True` and returns "wait". Two
different sentences reach the caller:

* "set CHEMCOMPASS_START_SUPPLIER_FALLBACK=1" -- the operator has not opted in  -> awaiting_confirmation
* "the lookchem fallback scan is already running (pid N)"                     -> blocked + cause

Neither is a failure, and neither may spend the retry budget. And because the scan is outside the
stage's process group, `cancel` must say what it could NOT stop.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from chemcompass.webapi import WebAPI, web_state_from_outcome
from chemcompass.services import build_services, validate_stage_env
from chemcompass.worker import process_one

RELEASE = Path(__file__).resolve().parents[2] / "chemcompass_release"


def _ref(api, stages=("suppliers",), run="suppliers-run"):
    return api.submit_run(project_id="project", run_id=run, request="suppliers", stages=stages)


def _enqueue(api, ref, request="confirm", stage="suppliers"):
    return api.enqueue_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                             stage=stage, request_id=request)


def _ready(fake_env):
    fake_env.state.update({"cas": "succeeded"})


# --------------------------------------------------------------------------- the two pauses
def test_the_scan_running_refusal_is_a_pause_not_a_validation_failure(fake_env):
    _ready(fake_env)
    fake_env.behaviour["suppliers"] = {
        "rc": 1, "ok": False,
        "tail": ("[1/2] Stage 2b: the lookchem fallback scan is already running (pid 4242); "
                 "not launching a second copy\nStage 2b: 30 CAS to scan"),
    }
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    item = _enqueue(api, ref)

    result = process_one(fake_env.services, "w1")

    assert result["state"] == "blocked", result
    assert result["error_code"] == "fallback_scan_running", result
    view = api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="suppliers", queue_item_id=item.queue_item_id)
    assert view.web_state == "blocked"
    assert view.blocked_cause == "scan_running"


def test_the_opt_in_pause_asks_the_operator(fake_env):
    _ready(fake_env)
    fake_env.behaviour["suppliers"] = {
        "rc": 1, "ok": False,
        "tail": ("Stage 2b: ASKCOS complete; fallback plan prepared (30 CAS to scan). Not launched "
                 "-- this is the operator's opt-in: set CHEMCOMPASS_START_SUPPLIER_FALLBACK=1 to "
                 "run the slow scans."),
    }
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    item = _enqueue(api, ref)

    assert process_one(fake_env.services, "w1")["error_code"] == "operator_opt_in_required"
    view = api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="suppliers", queue_item_id=item.queue_item_id)
    assert view.web_state == "awaiting_confirmation"
    assert view.blocked_cause == "operator_opt_in"


def test_scan_running_is_an_obstacle_with_its_own_cause():
    """Never `unknown`: the UI owes the reader the reason, not a generic obstacle."""
    assert web_state_from_outcome("blocked", "fallback_scan_running") == ("blocked", "scan_running")
    assert web_state_from_outcome("blocked", "operator_opt_in_required") == (
        "awaiting_confirmation", "operator_opt_in")


def test_a_site_refusal_is_a_decision_for_a_human_not_a_failure(fake_env):
    """Measured 2026-12-11: both scans finished, one CAS came back blocked (HTTP 200, site refused).

    The release prints `--force-retry` commands and says an operator has to decide. Classified as
    `compute_failed`, the page offered a retry that would just be refused again and hid the recovery
    command the release had already printed. It is a pause with a cause.
    """
    _ready(fake_env)
    fake_env.behaviour["suppliers"] = {
        "rc": 1,
        "ok": False,
        "tail": (
            "Stage 2b: BLOCKED -- the fallback scans cannot progress automatically:\n"
            "  chemicalbook: 1 CAS (site refused, or attempt budget spent): 901199-31-3\n"
            "Stage suppliers did not complete: the fallback scans are BLOCKED and cannot progress "
            "automatically -- an operator has to decide"
        ),
    }
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    _enqueue(api, ref)
    assert process_one(fake_env.services, "w1")["state"] == "blocked"

    result = fake_env.store.request_result(ref.lg_job_id, "suppliers")
    assert result is not None, "the stage recorded no verdict"
    payload = json.dumps(result)
    assert "scan_blocked" in payload, payload[:400]

    assert web_state_from_outcome("blocked", "scan_blocked") == ("blocked", "scan_blocked")


def test_two_pauses_spend_no_failure_budget(fake_env):
    _ready(fake_env)
    fake_env.behaviour["suppliers"] = {"rc": 1, "ok": False,
                                       "tail": "the lookchem fallback scan is already running (pid 1)"}
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    for index in range(2):
        _enqueue(api, ref, request="confirm-%d" % index)
        assert process_one(fake_env.services, "w1")["state"] == "blocked"

    execution = fake_env.store.executions_for_job(ref.lg_job_id)[0]
    assert execution.attempts == 2, execution
    # `failures` is the budget the retry policy spends; a pause must not touch it.
    import sqlite3
    conn = sqlite3.connect(str(fake_env.tmp / "jobs.sqlite"))
    try:
        failures = conn.execute("SELECT failures FROM executions WHERE exec_key=?",
                                (execution.exec_key,)).fetchone()[0]
    finally:
        conn.close()
    assert failures == 0

    # Still runnable: a pause never exhausts the budget.
    _enqueue(api, ref, request="confirm-last")
    assert process_one(fake_env.services, "w1")["state"] == "blocked"


# --------------------------------------------------------------------------- opt-in plumbing
def test_the_allowlist_admits_only_the_supplier_flag():
    validate_stage_env(("suppliers",), {"suppliers": {"CHEMCOMPASS_START_SUPPLIER_FALLBACK": "1"}})
    for bad in ({"suppliers": {"CHEMCOMPASS_STAGE8_API_KEY": "x"}},
                {"cas": {"CHEMCOMPASS_START_SUPPLIER_FALLBACK": "1"}}):
        try:
            validate_stage_env(("suppliers",), bad)
        except ValueError:
            continue
        raise AssertionError("allowed %r" % bad)


def test_a_job_scoped_flag_reaches_the_compute_environment(tmp_path, fake_env):
    services = build_services(tmp_path, project_root=RELEASE, compute_python=sys.executable,
                              model_profile=None)
    ref = services.jobs.submit(project_id="p", run_id="r", request="x", stages=("suppliers",),
                               work_dir=tmp_path / "ws",
                               params={"stage_env": {"suppliers": {
                                   "CHEMCOMPASS_START_SUPPLIER_FALLBACK": "1"}}})
    job = ref[0]
    compute = services.jobs.compute_for_job(job, "suppliers")
    assert compute.env["CHEMCOMPASS_START_SUPPLIER_FALLBACK"] == "1"

    other = services.jobs.compute_for_job(job, "cas")
    assert "CHEMCOMPASS_START_SUPPLIER_FALLBACK" not in other.env


def test_a_run_refuses_an_env_outside_the_allowlist(fake_env):
    api = WebAPI(fake_env.services)
    try:
        api.submit_run(project_id="project", run_id="bad", request="x", stages=("suppliers",),
                       stage_env={"suppliers": {"CHEMCOMPASS_STAGE8_API_KEY": "leak"}})
    except Exception as exc:                      # WebAPIError
        assert getattr(exc, "code", "") == "invalid_params", exc
    else:
        raise AssertionError("an arbitrary environment variable was accepted")


# --------------------------------------------------------------------------- cancel vs the scan
def _spawn_scan(tmp_path, workspace, source="lookchem"):
    """A stand-in scanner, started the way the release starts one: its own session, its own root."""
    name = "stage2b_lookchem_scan.py" if source == "lookchem" else "stage2b_chemicalbook_slow.py"
    script = tmp_path / name
    script.write_text("import time\ntime.sleep(60)\n")
    env = {**os.environ}
    if workspace is not None:
        env["CHEMCOMPASS_ROOT"] = str(workspace)
    return subprocess.Popen([sys.executable, str(script), "--source", source],
                            env=env, start_new_session=True)


def _record_launch(workspace, entries):
    Path(workspace).mkdir(parents=True, exist_ok=True)
    (Path(workspace) / "scan_launch_record.json").write_text(json.dumps(
        {"contract": "chemcompass.lg.scan_launch/1", "workspace": str(workspace),
         "scans": [{"source": source, "pid": pid} for source, pid in entries]}))


def _entries(result, source="lookchem"):
    return [entry for entry in result["residual_scans"] if entry["source"] == source]


def test_cancel_reports_the_detached_scan_it_cannot_kill(fake_env, tmp_path):
    """The scan runs in its own session: cancel ends the ATTEMPT, not the scan. Say so."""
    _ready(fake_env)
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    _enqueue(api, ref)
    workspace = Path(fake_env.services.workspace_for("project", "suppliers-run")).resolve()
    (workspace / "02_cas" / "suppliers").mkdir(parents=True, exist_ok=True)
    (workspace / "02_cas" / "suppliers" / "lookchem_fallback.log").write_text("scan started\n")

    scanner = _spawn_scan(tmp_path, workspace)
    _record_launch(workspace, [("lookchem", scanner.pid)])
    try:
        time.sleep(0.3)
        result = api.cancel_run(project_id=ref.project_id, lg_job_id=ref.lg_job_id)

        assert not result.get("already_finished")
        owned = [entry for entry in _entries(result) if entry["owned"]]
        assert owned and scanner.pid in owned[0]["pids"]
        assert Path("/proc/%d" % scanner.pid).exists()   # the cancel did NOT stop it
        assert scanner.poll() is None
    finally:
        scanner.kill()
        scanner.wait(timeout=10)


def test_cancelling_a_parked_attempt_still_reports_the_scan(fake_env, tmp_path):
    """The attempt is over, so cancel is a no-op -- and the scan it launched is still running."""
    _ready(fake_env)
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    item = _enqueue(api, ref)
    fake_env.behaviour["suppliers"] = {"rc": 1, "ok": False,
                                       "tail": "the lookchem fallback scan is running in the background"}
    assert process_one(fake_env.services, "w1")["state"] == "blocked"
    workspace = Path(fake_env.services.workspace_for("project", "suppliers-run")).resolve()
    (workspace / "02_cas" / "suppliers").mkdir(parents=True, exist_ok=True)

    scanner = _spawn_scan(tmp_path, workspace)
    _record_launch(workspace, [("lookchem", scanner.pid)])
    try:
        time.sleep(0.3)
        result = api.cancel_stage_attempt(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                                          stage="suppliers", queue_item_id=item.queue_item_id)

        assert result["already_finished"] is True
        owned = [entry for entry in _entries(result) if entry["owned"]]
        assert owned and scanner.pid in owned[0]["pids"]
    finally:
        scanner.kill()
        scanner.wait(timeout=10)


def test_a_scan_this_attempt_never_recorded_is_shared(fake_env, tmp_path):
    """Name + `--source` is not ownership: without a launch record it is somebody else's scan."""
    _ready(fake_env)
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    _enqueue(api, ref)
    workspace = Path(fake_env.services.workspace_for("project", "suppliers-run")).resolve()

    scanner = _spawn_scan(tmp_path, None)          # no CHEMCOMPASS_ROOT of ours
    try:
        time.sleep(0.3)
        result = api.cancel_run(project_id=ref.project_id, lg_job_id=ref.lg_job_id)

        shared = [entry for entry in _entries(result) if not entry["owned"]]
        assert shared and scanner.pid in shared[0]["pids"]
        assert [entry for entry in _entries(result) if entry["owned"]] == []
    finally:
        if scanner is not None:
            scanner.kill()
            scanner.wait(timeout=10)


def test_copied_logs_do_not_claim_a_process_this_attempt_did_not_start(fake_env, tmp_path):
    """A resume copies the previous attempt's scan log. Provenance is not ownership."""
    _ready(fake_env)
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    _enqueue(api, ref)
    workspace = Path(fake_env.services.workspace_for("project", "suppliers-run")).resolve()
    (workspace / "02_cas" / "suppliers").mkdir(parents=True, exist_ok=True)
    (workspace / "02_cas" / "suppliers" / "lookchem_fallback.log").write_text("copied\n")
    (workspace / "02_cas" / "suppliers" / "lookchem_scan_results.json").write_text("{}")

    other = tmp_path / "another-attempt"
    other.mkdir()
    scanner = _spawn_scan(tmp_path, other)         # started against a DIFFERENT workspace
    try:
        time.sleep(0.3)
        result = api.cancel_run(project_id=ref.project_id, lg_job_id=ref.lg_job_id)

        assert [entry for entry in _entries(result) if entry["owned"]] == []
        shared = [entry for entry in _entries(result) if not entry["owned"]]
        assert shared and scanner.pid in shared[0]["pids"]
    finally:
        scanner.kill()
        scanner.wait(timeout=10)


def test_a_recycled_pid_does_not_inherit_the_claim(fake_env, tmp_path):
    """The record names a pid, but that pid now runs against another workspace: not ours."""
    _ready(fake_env)
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    _enqueue(api, ref)
    workspace = Path(fake_env.services.workspace_for("project", "suppliers-run")).resolve()
    other = tmp_path / "another-attempt"
    other.mkdir()

    scanner = None
    try:
        scanner = _spawn_scan(tmp_path, other)
        _record_launch(workspace, [("lookchem", scanner.pid)])
        time.sleep(0.3)
        result = api.cancel_run(project_id=ref.project_id, lg_job_id=ref.lg_job_id)

        assert [entry for entry in _entries(result) if entry["owned"]] == []
    finally:
        if scanner is not None:
            scanner.kill()
            scanner.wait(timeout=10)
