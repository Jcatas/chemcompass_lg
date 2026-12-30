"""Regression tests for the seventh review round (R7-01), 2026-12-03."""
from __future__ import annotations

import pathlib
import threading
import time

import pytest

from conftest import FakeCompute
from chemcompass.application.jobs import JobService
from chemcompass.compute.release import RunResult
from chemcompass.domain.models import ValidationReport

STAGES = ("smiles", "cas")


class BlockingCompute(FakeCompute):
    """Holds the computation open so an attaching call lands while it is running."""

    def __init__(self, workspace, state, behaviour, log, release: threading.Event):
        super().__init__(workspace, state, behaviour, log)
        self.release = release

    def run_stage(self, stage, timeout_s=None, on_spawn=None):
        self.log.append(stage)
        if on_spawn:
            on_spawn(0)
        self.release.wait(10)
        return RunResult(stage=stage, rc=0, duration_s=0.0, timed_out=False,
                         log_path=str(self.workspace / "log"))

    def gate(self, stage):
        return ValidationReport(stage=stage, ok=False, detail="artifacts no longer verify")


def test_r7_01_attaching_call_sees_the_new_attempt_not_the_old_success(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r7a", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws")[0]
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"      # generation 1
    key = fake_env.store.executions_for_job(job.job_id)[0].exec_key

    fake_env.store.invalidate_execution(key, "artifacts changed")
    release = threading.Event()
    blocking = BlockingCompute(fake_env.tmp / "ws", fake_env.state, fake_env.behaviour,
                               fake_env.log, release)
    service = JobService(fake_env.store, lambda workspace: blocking, max_attempts=3)

    owner: dict = {}
    thread = threading.Thread(target=lambda: owner.setdefault(
        "outcome", service.run_stage(job, "smiles")))
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        executions = fake_env.store.executions_for_job(job.job_id)
        if executions and executions[-1].state == "running":
            break
        time.sleep(0.02)

    attached = service.run_stage(job, "smiles")        # generation 2 is running
    assert attached.state == "running", "the old success is not evidence for the new attempt"
    assert fake_env.store.get_job(job.job_id).state in ("running", "pending")

    release.set()
    thread.join(timeout=20)

    assert owner["outcome"].state == "failed"
    status = service.status(job.job_id)
    assert status.state == "failed"
    assert status.result_summary["stages"]["smiles"]["state"] == "failed"
    assert status.result_summary["stages"]["smiles"]["artifact_state"] == "failed"


def test_r7_01_a_new_generation_may_report_running_again(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r7b", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws2")[0]
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"

    # a new attempt (its own claim, sequence and request revision) legitimately reports running
    record, verdict = fake_env.store.claim_execution(
        exec_key="new-key", job_id=job.job_id, stage="smiles",
        work_dir=str(fake_env.tmp / "ws2"), max_attempts=3)
    assert verdict == "run"
    fake_env.store.record_request(job.job_id, "smiles",
                                  {"stage": "smiles", "state": "running"},
                                  exec_key="new-key", generation=record.attempts,
                                  seq=record.claim_seq,
                                  req_seq=fake_env.store.next_request_seq())

    assert fake_env.store.get_job(job.job_id).state == "running"


def test_r7_01_different_exec_key_never_reuses_the_old_verdict(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r7c", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws3")[0]
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"

    # a different execution key: a real claim, which allocates its own publication sequence
    record, verdict = fake_env.store.claim_execution(
        exec_key="other-exec-key", job_id=job.job_id, stage="smiles",
        work_dir=str(fake_env.tmp / "ws3"), max_attempts=3)
    assert verdict == "run"
    fake_env.store.record_request(job.job_id, "smiles",
                                  {"stage": "smiles", "state": "running"},
                                  exec_key="other-exec-key", generation=record.attempts,
                                  seq=record.claim_seq)

    request = fake_env.store.request_result(job.job_id, "smiles")
    assert request["state"] == "running"
    assert request["exec_key"] == "other-exec-key"


def test_r7_01_same_generation_late_running_is_still_ignored(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r7d", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws4")[0]
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"

    with fake_env.store._connect() as conn:
        row = conn.execute("SELECT exec_key, generation FROM stage_requests WHERE job_id=?",
                           (job.job_id,)).fetchone()
    committed = fake_env.store.record_request(job.job_id, "smiles",
                                              {"stage": "smiles", "state": "running"},
                                              exec_key=row["exec_key"],
                                              generation=row["generation"])

    assert committed["state"] == "succeeded", "a late observation cannot roll back its own attempt"
