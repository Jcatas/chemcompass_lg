"""Durable queue, worker process, cancellation."""
from __future__ import annotations

import os
import pathlib
import subprocess
import threading
import time

import pytest

from chemcompass.compute.release import RunResult
from chemcompass.worker import process_one


def _submit(env, stages=("smiles",), run_id="r"):
    job, _ = env.service.submit(project_id="p", run_id=run_id, request="t", stages=stages,
                                work_dir=env.tmp / "ws" / run_id)
    return job


# ------------------------------------------------------------------ queue semantics
def test_enqueue_is_idempotent_while_the_item_is_open(fake_env):
    job = _submit(fake_env)

    first, created_first = fake_env.store.enqueue(job.job_id, "smiles")
    second, created_second = fake_env.store.enqueue(job.job_id, "smiles")
    assert (first, created_first) == (second, True)
    assert created_second is False

    fake_env.store.complete_item(first, "done")
    third, created_third = fake_env.store.enqueue(job.job_id, "smiles")
    assert third != first and created_third is True


def test_two_workers_never_claim_the_same_item(fake_env):
    job = _submit(fake_env)
    fake_env.store.enqueue(job.job_id, "smiles")
    fake_env.store.enqueue(job.job_id, "cas")

    one = fake_env.store.claim("w1")
    two = fake_env.store.claim("w2")
    three = fake_env.store.claim("w3")

    assert one["id"] != two["id"]
    assert three is None
    assert {one["worker_id"], two["worker_id"]} == {"w1", "w2"}


def test_claim_from_a_dead_worker_is_reclaimed(fake_env):
    job = _submit(fake_env)
    item_id, _ = fake_env.store.enqueue(job.job_id, "smiles")
    claimed = fake_env.store.claim("w-dead")
    assert claimed["id"] == item_id

    # worker died: no pid, claim is old
    with fake_env.store._connect() as conn:
        conn.execute("UPDATE queue SET pid=NULL, claimed_at='2020-01-01T00:00:00+00:00' WHERE id=?",
                     (item_id,))

    again = fake_env.store.claim("w-alive", stale_after_s=60)
    assert again is not None and again["id"] == item_id
    assert again["attempts"] == 2


def test_a_live_claim_is_not_stolen(fake_env):
    job = _submit(fake_env)
    item_id, _ = fake_env.store.enqueue(job.job_id, "smiles")
    fake_env.store.claim("w1")
    with fake_env.store._connect() as conn:
        conn.execute("UPDATE queue SET pid=?, claimed_at='2020-01-01T00:00:00+00:00' WHERE id=?",
                     (os.getpid(), item_id))

    assert fake_env.store.claim("w2", stale_after_s=60) is None


# ------------------------------------------------------------------ worker
def test_worker_runs_the_item_and_records_the_verdict(fake_env):
    job = _submit(fake_env, ("smiles",))
    fake_env.store.enqueue(job.job_id, "smiles")

    summary = process_one(fake_env.services, "w1")

    assert summary["state"] == "succeeded"
    assert fake_env.store.queue_items()[0]["state"] == "succeeded"
    assert fake_env.store.get_job(job.job_id).state == "succeeded"
    assert process_one(fake_env.services, "w1") is None


def test_worker_does_not_run_a_cancelled_job(fake_env):
    job = _submit(fake_env, ("smiles",))
    fake_env.store.enqueue(job.job_id, "smiles")
    fake_env.service.cancel(job.job_id)

    summary = process_one(fake_env.services, "w1")

    assert fake_env.log == [], "no compute for a cancelled job"
    assert summary is None, "the pending item was cancelled, so there is nothing to claim"
    assert fake_env.store.queue_items()[0]["state"] == "cancelled"


def test_queue_depth_is_visible(fake_env):
    job = _submit(fake_env, ("smiles", "cas"))
    fake_env.store.enqueue(job.job_id, "smiles")
    fake_env.store.enqueue(job.job_id, "cas")
    fake_env.store.claim("w1")

    counts = fake_env.store.queue_counts()
    assert counts.get("pending") == 1
    assert counts.get("claimed") == 1


# ------------------------------------------------------------------ cancellation
class SlowCompute:
    """Real subprocess in its own session, like the production adapter."""

    def __init__(self, workspace, log):
        self.workspace = workspace
        self.log = log
        self.pid = None
        self.config = type("C", (), {"project_root": pathlib.Path(workspace),
                                     "workspace": pathlib.Path(workspace)})()

    def code_version(self, stage):
        return "slow-v1"

    def run_stage(self, stage, timeout_s=None, on_spawn=None):
        self.log.append(stage)
        proc = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.pid = proc.pid
        if on_spawn:
            on_spawn(proc.pid)
        rc = proc.wait()
        return RunResult(stage=stage, rc=rc, duration_s=0.0, timed_out=False,
                         log_path=str(pathlib.Path(self.workspace) / "slow.log"))

    def validate_stage(self, stage):
        from chemcompass.domain.models import ValidationReport
        return ValidationReport(stage=stage, ok=True)

    def observer_gate(self, stage):
        from chemcompass.domain.models import ValidationReport
        return ValidationReport(stage=stage, ok=True)

    def gate(self, stage):
        from chemcompass.domain.models import ValidationReport
        return ValidationReport(stage=stage, ok=True)

    def artifacts(self, stage):
        return []

    def status_document(self, module):
        return {"stages": [{"stage": "smiles", "state": "pending", "artifacts": []}]}


def test_cancel_kills_the_running_process_group(fake_env):
    from chemcompass.application.jobs import JobService

    log: list[str] = []
    slow = SlowCompute(fake_env.tmp / "ws", log)
    service = JobService(fake_env.store, lambda workspace: slow, max_attempts=2)
    services = type("S", (), {"store": fake_env.store, "jobs": service})()
    job, _ = service.submit(project_id="p", run_id="slow", request="t", stages=("smiles",),
                            work_dir=fake_env.tmp / "ws")

    result: dict = {}

    def run():
        result["outcome"] = service.run_stage(job, "smiles")

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline and fake_env.store.execution_pid(
            fake_env.store.executions_for_job(job.job_id)[0].exec_key if fake_env.store.executions_for_job(job.job_id) else "") is None:
        time.sleep(0.05)

    summary = service.cancel(job.job_id)
    thread.join(timeout=30)

    assert summary["killed"] and summary["killed"][0]["killed"] is True
    assert result["outcome"].state == "cancelled"
    assert fake_env.store.get_job(job.job_id).state == "cancelled"
    pid = slow.pid
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_late_finish_cannot_overwrite_cancelled(fake_env):
    job = _submit(fake_env, ("smiles",))
    fake_env.store.enqueue(job.job_id, "smiles")
    fake_env.store.claim("w1")
    exec_key = "k1"
    fake_env.store.claim_execution(exec_key=exec_key, job_id=job.job_id, stage="smiles",
                                   work_dir=str(fake_env.tmp / "ws"), max_attempts=2)
    fake_env.store.mark_cancelled(exec_key)

    fake_env.store.finish_execution(exec_key, state="failed", rc=1, latency_s=1.0,
                                    log_path=None, outcome={})

    row = fake_env.store.get_execution(exec_key)
    assert row.state == "cancelled"


def test_workflow_dispatches_to_the_queue_and_reads_the_verdict_back(fake_env):
    from chemcompass.agent.planner import RulePlanner
    from chemcompass.workflows.graph import submit_and_run

    stop = threading.Event()

    def worker_loop():
        while not stop.is_set():
            if process_one(fake_env.services, "w-test") is None:
                time.sleep(0.02)

    thread = threading.Thread(target=worker_loop, daemon=True)
    thread.start()
    try:
        result = submit_and_run(fake_env.services, RulePlanner(), request="run",
                                project_id="p", run_id="q", work_dir=str(fake_env.tmp / "ws"),
                                from_stage="smiles", to_stage="cas", dispatch="queue")
    finally:
        stop.set()
        thread.join(timeout=5)

    summary = result["state"]["summary"]
    assert summary["succeeded"] == ["smiles", "cas"]
    assert all(item["state"] == "succeeded" for item in fake_env.store.queue_items())
    assert fake_env.store.queue_counts().get("succeeded") == 2
