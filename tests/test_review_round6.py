"""Regression tests for the sixth review round (R6-01, R6-02), 2026-12-03."""
from __future__ import annotations

import pathlib
import subprocess
import threading
import time

import pytest

from chemcompass.application.jobs import JobService
from chemcompass.compute.release import RunResult
from chemcompass.domain.models import ValidationReport
from chemcompass.worker import process_one

from conftest import FakeCompute

STAGES = ("smiles", "cas")


class CancelInGate(FakeCompute):
    """Same compute version as the priming run (so the cache really hits), but the gate cancels."""

    def __init__(self, workspace, store, job_id, state, behaviour, log):
        super().__init__(workspace, state, behaviour, log)
        self.store = store
        self.job_id = job_id

    def gate(self, stage):
        self.store.cancel_job(self.job_id)       # cancel while the cache is being revalidated
        return ValidationReport(stage=stage, ok=True)


# ---------------------------------------------------------------- R6-01
def test_r6_01_cache_hit_cancelled_during_gate_returns_cancelled(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r6a", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws")[0]
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"   # prime the cache

    racer = CancelInGate(fake_env.tmp / "ws", fake_env.store, job.job_id,
                         fake_env.state, fake_env.behaviour, fake_env.log)
    service = JobService(fake_env.store, lambda workspace: racer, max_attempts=2)
    fake_env.store.enqueue(job.job_id, "smiles")
    summary = process_one(type("S", (), {"store": fake_env.store, "jobs": service})(), "w1")

    outcome = service.last_outcome(job.job_id, "smiles")
    request = fake_env.store.request_result(job.job_id, "smiles")
    waited = service.wait_for_item(job.job_id, "smiles", timeout_s=5)

    assert summary["state"] == "cancelled"
    assert outcome.state == "cancelled", "last_outcome must follow the committed verdict"
    assert request["state"] == "cancelled"
    assert waited.state == "cancelled"
    assert fake_env.store.queue_items()[0]["state"] == "cancelled"
    # history: the artifacts really were produced by the earlier run
    assert fake_env.store.executions_for_job(job.job_id)[0].state == "succeeded"


def test_r6_01_inline_cache_hit_cancelled_during_gate_returns_cancelled(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r6b", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws2")[0]
    fake_env.service.run_stage(job, "smiles")

    racer = CancelInGate(fake_env.tmp / "ws2", fake_env.store, job.job_id,
                         fake_env.state, fake_env.behaviour, fake_env.log)
    service = JobService(fake_env.store, lambda workspace: racer, max_attempts=2)

    outcome = service.run_stage(job, "smiles")

    assert outcome.state == "cancelled"
    assert outcome.cached is True, "it was still a cache hit, just a cancelled request"
    assert service.status(job.job_id).state == "cancelled"


# ---------------------------------------------------------------- R6-02
def test_r6_02_a_late_in_flight_observation_cannot_overwrite_a_success(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r6c", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws3")[0]
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"

    with fake_env.store._connect() as conn:
        row = conn.execute("SELECT exec_key, generation FROM stage_requests WHERE job_id=?",
                           (job.job_id,)).fetchone()
    stale_observation = {"stage": "smiles", "state": "running", "cached": False,
                         "attempts": 1, "detail": "another worker holds a fresh claim"}
    committed = fake_env.store.record_request(job.job_id, "smiles", stale_observation,
                                              exec_key=row["exec_key"],
                                              generation=row["generation"])

    assert committed["state"] == "succeeded", "a running observation must not replace a verdict"
    assert fake_env.store.request_result(job.job_id, "smiles")["state"] == "succeeded"
    assert fake_env.service.status(job.job_id).result_summary["stages"]["smiles"]["state"] == "succeeded"


def test_r6_02_job_state_never_rolls_back_to_running(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r6d", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws4")[0]
    fake_env.service.run_stage(job, "smiles")

    fake_env.store.set_job_state(job.job_id, "running")

    assert fake_env.store.get_job(job.job_id).state == "succeeded"


def test_r6_02_concurrent_request_does_not_flip_the_finished_stage(fake_env):
    """A holds the execution, B observes in_flight, A finishes last-in-write order."""
    job = fake_env.service.submit(project_id="p", run_id="r6e", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws5")[0]

    release = threading.Event()
    result: dict = {}

    class SlowFake:
        config = type("C", (), {"project_root": fake_env.tmp, "workspace": fake_env.tmp})()
        def code_version(self, stage):
            return "slow-fake"
        def run_stage(self, stage, timeout_s=None, on_spawn=None):
            if on_spawn:
                on_spawn(0)
            release.wait(10)
            return RunResult(stage=stage, rc=0, duration_s=0.0, timed_out=False,
                             log_path=str(fake_env.tmp / "log"))
        def validate_stage(self, stage):
            return ValidationReport(stage=stage, ok=True)
        def observer_gate(self, stage):
            return ValidationReport(stage=stage, ok=True)
        def gate(self, stage):
            return ValidationReport(stage=stage, ok=True)
        def artifacts(self, stage):
            return []
        def status_document(self, module):
            return {"stages": [{"stage": s, "state": "pending", "artifacts": []} for s in STAGES]}

    service = JobService(fake_env.store, lambda ws: SlowFake(), max_attempts=2)
    owner = threading.Thread(target=lambda: result.setdefault("owner", service.run_stage(job, "smiles")))
    owner.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        if fake_env.store.executions_for_job(job.job_id):
            break
        time.sleep(0.02)

    observer = service.run_stage(job, "smiles")     # in_flight, records "running"
    assert observer.state == "running"

    release.set()
    owner.join(timeout=20)

    status = service.status(job.job_id)
    assert result["owner"].state == "succeeded"
    assert status.state == "succeeded", "the late/attached observation must not win"
    assert status.result_summary["stages"]["smiles"]["state"] == "succeeded"
    assert fake_env.store.get_job(job.job_id).state == "succeeded"
