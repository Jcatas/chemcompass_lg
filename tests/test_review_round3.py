"""Regression tests for the third review round (R3-01, R3-02), 2026-12-03."""
from __future__ import annotations

import os
import pathlib
import subprocess
import threading
import time

import pytest

from chemcompass.application.jobs import JobService
from chemcompass.compute.release import RunResult
from chemcompass.domain.models import ValidationReport
from chemcompass.worker import process_one

UPSTREAM = ("smiles", "cas", "suppliers", "askcos", "routes", "conditions", "format", "paroutes")


def _submit(env, stages=("smiles",), run_id="r"):
    job, _ = env.service.submit(project_id="p", run_id=run_id, request="t", stages=stages,
                                work_dir=env.tmp / "ws" / run_id)
    return job


class SlowCompute:
    """A real process group, so cancellation has something to kill."""

    def __init__(self, workspace):
        self.workspace = pathlib.Path(workspace)
        self.config = type("C", (), {"project_root": self.workspace, "workspace": self.workspace})()
        self.pid = None

    def code_version(self, stage):
        return "slow-r3"

    def run_stage(self, stage, timeout_s=None, on_spawn=None):
        proc = subprocess.Popen(["sleep", "8"], start_new_session=True)
        self.pid = proc.pid
        if on_spawn:
            on_spawn(proc.pid)
        return RunResult(stage=stage, rc=proc.wait(), duration_s=0.0, timed_out=False,
                         log_path=str(self.workspace / "slow.log"))

    def validate_stage(self, stage):
        return ValidationReport(stage=stage, ok=True)

    def observer_gate(self, stage):
        return ValidationReport(stage=stage, ok=True)

    def gate(self, stage):
        return ValidationReport(stage=stage, ok=True)

    def artifacts(self, stage):
        return []

    def status_document(self, module):
        return {"stages": [{"stage": s, "state": "pending", "artifacts": []} for s in UPSTREAM]}


# ---------------------------------------------------------------- R3-01
def test_r3_01_cancel_reaches_a_reexecution_started_by_the_new_job(fake_env):
    """A shares the exec key, B invalidates the cache and re-runs; cancelling B must kill B's process."""
    first = _submit(fake_env, ("smiles",), run_id="shared")
    assert fake_env.service.run_stage(first, "smiles").state == "succeeded"
    key = fake_env.store.executions_for_job(first.job_id)[0].exec_key

    second = _submit(fake_env, ("smiles", "cas"), run_id="shared")
    fake_env.store.invalidate_execution(key, "gate_failed_on_cache_hit")

    slow = SlowCompute(fake_env.tmp / "ws" / "shared")
    service = JobService(fake_env.store, lambda workspace: slow, max_attempts=2)
    result: dict = {}

    def run():
        result["outcome"] = service.run_stage(second, "smiles")

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline:
        attempts = fake_env.store.attempts_for_job(second.job_id)
        if attempts and attempts[0]["pid"]:
            break
        time.sleep(0.05)

    summary = service.cancel(second.job_id)
    thread.join(timeout=30)

    assert summary["killed"], "cancel found no running attempt for the job that started it"
    assert summary["killed"][0]["killed"] is True
    assert result["outcome"].state == "cancelled"
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(slow.pid, 0)

    # provenance: the execution still belongs to the original job
    execution = fake_env.store.executions_for_job(first.job_id)[0]
    assert execution.job_id == first.job_id
    assert fake_env.store.attempts_for_job(second.job_id)[0]["job_id"] == second.job_id


def test_r3_01_cancel_does_not_kill_a_computation_it_only_reuses(fake_env):
    """B waits on A's in-flight run; cancelling B must not touch A's process."""
    first = _submit(fake_env, ("smiles",), run_id="reuse")
    slow = SlowCompute(fake_env.tmp / "ws" / "reuse")
    service = JobService(fake_env.store, lambda workspace: slow, max_attempts=2)
    result: dict = {}

    thread = threading.Thread(target=lambda: result.setdefault(
        "outcome", service.run_stage(first, "smiles")))
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline:
        attempts = fake_env.store.attempts_for_job(first.job_id)
        if attempts and attempts[0]["pid"]:
            break
        time.sleep(0.05)

    second = _submit(fake_env, ("smiles", "cas"), run_id="reuse")
    summary = service.cancel(second.job_id)

    assert summary["killed"] == [], "cancelling a waiting job must not kill the owner's compute"
    time.sleep(0.2)
    os.kill(slow.pid, 0)                     # still alive
    os.killpg(os.getpgid(slow.pid), subprocess.signal.SIGKILL)
    thread.join(timeout=30)


# ---------------------------------------------------------------- R3-02
class BoomCompute(SlowCompute):
    def __init__(self, workspace, *, fail_on_run=False, fail_on_gate=False):
        super().__init__(workspace)
        self.fail_on_run = fail_on_run
        self.fail_on_gate = fail_on_gate
        self.calls = 0

    def run_stage(self, stage, timeout_s=None, on_spawn=None):
        self.calls += 1
        if self.fail_on_run:
            raise FileNotFoundError("compute entry missing: check.py")
        return super().run_stage(stage, timeout_s=timeout_s, on_spawn=on_spawn)

    def gate(self, stage):
        if self.fail_on_gate:
            raise subprocess.TimeoutExpired(cmd="probe", timeout=900)
        return ValidationReport(stage=stage, ok=True)


def test_r3_02_a_raising_compute_leaves_a_terminal_record(fake_env):
    job = _submit(fake_env, ("smiles",))
    boom = BoomCompute(fake_env.tmp / "ws" / "r", fail_on_run=True)
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)
    fake_env.store.enqueue(job.job_id, "smiles")

    summary = process_one(type("S", (), {"store": fake_env.store, "jobs": service})(), "w1")

    assert summary["state"] == "failed"
    assert summary["error_code"] == "compute_exception"
    item = fake_env.store.queue_items()[0]
    assert item["state"] == "failed", "the queue item must not stay claimed"
    execution = fake_env.store.executions_for_job(job.job_id)[0]
    assert execution.state == "failed"
    assert fake_env.store.get_job(job.job_id).state == "failed"


def test_r3_02_a_raising_gate_is_a_transient_failure(fake_env):
    job = _submit(fake_env, ("smiles",))
    boom = BoomCompute(fake_env.tmp / "ws" / "g", fail_on_gate=True)
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)

    outcome = service.run_stage(job, "smiles")

    assert outcome.state == "failed"
    assert outcome.error_code == "stage_timeout"
    assert outcome.error_category.value == "transient"
    assert fake_env.store.executions_for_job(job.job_id)[0].state == "failed"


def test_r3_02_worker_survives_one_bad_item(fake_env):
    first = _submit(fake_env, ("smiles",), run_id="bad")
    second = _submit(fake_env, ("smiles",), run_id="good")
    boom = BoomCompute(fake_env.tmp / "ws", fail_on_run=True)
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)
    services = type("S", (), {"store": fake_env.store, "jobs": service})()

    fake_env.store.enqueue(first.job_id, "smiles")
    fake_env.store.enqueue(second.job_id, "smiles")
    first_summary = process_one(services, "w1")
    boom.fail_on_run = False                      # the next item gets a working compute
    second_summary = process_one(services, "w1")

    assert first_summary["state"] == "failed"
    assert second_summary is not None and second_summary["state"] == "succeeded"
