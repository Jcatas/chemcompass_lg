"""Regression tests for the fourth review round (R4-01 … R4-03), 2026-12-03."""
from __future__ import annotations

import pathlib
import subprocess

import pytest

from chemcompass.application.jobs import JobService
from chemcompass.compute.release import RunResult
from chemcompass.domain.models import ValidationReport
from chemcompass.worker import process_one

STAGES = ("smiles", "cas")


def _compute_config(tmp: pathlib.Path):
    return type("C", (), {"project_root": tmp, "workspace": tmp})()


class GateBoom:
    """Gate succeeds once (the original run), then raises (the cache revalidation)."""

    def __init__(self, workspace, *, cancel_on_gate: str | None = None, store=None,
                 fail_from_gate: int = 2):
        self.workspace = pathlib.Path(workspace)
        self.config = _compute_config(self.workspace)
        self.gate_calls = 0
        self.cancel_on_gate = cancel_on_gate
        self.store = store
        self.fail_from_gate = fail_from_gate

    def code_version(self, stage):
        return "gate-boom"

    def run_stage(self, stage, timeout_s=None, on_spawn=None):
        if on_spawn:
            on_spawn(0)
        return RunResult(stage=stage, rc=0, duration_s=0.0, timed_out=False,
                         log_path=str(self.workspace / "log"))

    def validate_stage(self, stage):
        return ValidationReport(stage=stage, ok=True)

    def observer_gate(self, stage):
        return ValidationReport(stage=stage, ok=True)

    def gate(self, stage):
        self.gate_calls += 1
        if self.gate_calls < self.fail_from_gate:
            return ValidationReport(stage=stage, ok=True)
        if self.cancel_on_gate and self.store is not None:
            self.store.cancel_job(self.cancel_on_gate)
        raise subprocess.TimeoutExpired(cmd="probe", timeout=900)

    def artifacts(self, stage):
        return []

    def status_document(self, module):
        return {"stages": [{"stage": s, "state": "pending", "artifacts": []} for s in STAGES]}


# ---------------------------------------------------------------- R4-01
def test_r4_01_failed_cache_revalidation_does_not_inherit_the_old_success(fake_env):
    job = _submit = fake_env.service.submit(project_id="p", run_id="r", request="t",
                                            stages=("smiles",), work_dir=fake_env.tmp / "ws")[0]
    boom = GateBoom(fake_env.tmp / "ws")
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)
    services = type("S", (), {"store": fake_env.store, "jobs": service})()

    assert service.run_stage(job, "smiles").state == "succeeded"     # first run: gate ok
    fake_env.store.enqueue(job.job_id, "smiles")
    summary = process_one(services, "w1")                            # cache hit: gate raises

    assert summary["state"] == "failed"
    assert summary["error_code"] == "cache_revalidation_failed"
    waited = service.wait_for_item(job.job_id, "smiles", timeout_s=5)
    assert waited.state == "failed", "wait_for_item must not report the historical success"
    assert waited.validation is None or waited.validation.ok is False
    # history is preserved, not rewritten
    assert fake_env.store.executions_for_job(job.job_id)[0].state == "succeeded"


def test_r4_01_inline_cache_revalidation_failure_is_returned_not_raised(fake_env):
    job, _ = fake_env.service.submit(project_id="p", run_id="r2", request="t",
                                     stages=("smiles",), work_dir=fake_env.tmp / "ws2")
    boom = GateBoom(fake_env.tmp / "ws2")
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)

    assert service.run_stage(job, "smiles").state == "succeeded"
    outcome = service.run_stage(job, "smiles")

    assert outcome.state == "failed"
    assert outcome.error_code == "cache_revalidation_failed"


# ---------------------------------------------------------------- R4-02
def test_r4_02_reclaim_supersedes_the_expired_attempt(fake_env):
    first = fake_env.service.submit(project_id="p", run_id="r3", request="t",
                                    stages=("smiles",), work_dir=fake_env.tmp / "ws3")[0]
    record, verdict = fake_env.store.claim_execution(
        exec_key="k", job_id=first.job_id, stage="smiles", work_dir=str(fake_env.tmp / "ws3"),
        max_attempts=3)
    assert verdict == "run"

    # the worker died: no pid, old claim
    with fake_env.store._connect() as conn:
        conn.execute("UPDATE executions SET pid=NULL, started_at='2020-01-01T00:00:00+00:00'")
        conn.execute("UPDATE execution_attempts SET pid=NULL, started_at='2020-01-01T00:00:00+00:00'")

    second = fake_env.service.submit(project_id="p", run_id="r3", request="t",
                                     stages=("smiles", "cas"), work_dir=fake_env.tmp / "ws3")[0]
    _, verdict = fake_env.store.claim_execution(
        exec_key="k", job_id=second.job_id, stage="smiles", work_dir=str(fake_env.tmp / "ws3"),
        max_attempts=3)
    assert verdict == "run"

    old = [a for a in fake_env.store.attempts_for_job(first.job_id)]
    assert old[0]["state"] == "superseded"

    # cancelling the old job must not touch the new owner
    summary = fake_env.service.store.cancel_job(first.job_id)
    assert summary["running"] == []
    execution = fake_env.store.get_execution("k")
    assert execution.state == "running" and fake_env.store.execution_cancelled("k") is False
    new_attempt = fake_env.store.attempts_for_job(second.job_id)[0]
    assert new_attempt["state"] == "running"


def test_r4_02_cancelling_the_current_owner_still_works(fake_env):
    first = fake_env.service.submit(project_id="p", run_id="r4", request="t",
                                    stages=("smiles",), work_dir=fake_env.tmp / "ws4")[0]
    fake_env.store.claim_execution(exec_key="k2", job_id=first.job_id, stage="smiles",
                                   work_dir=str(fake_env.tmp / "ws4"), max_attempts=3)

    summary = fake_env.store.cancel_job(first.job_id)

    assert len(summary["running"]) == 1
    assert fake_env.store.get_execution("k2").state == "cancelled"
    assert fake_env.store.attempts_for_job(first.job_id)[0]["state"] == "cancelled"


# ---------------------------------------------------------------- R4-03
def test_r4_03_cancel_racing_a_gate_exception_stays_cancelled_everywhere(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r5", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws5")[0]
    boom = GateBoom(fake_env.tmp / "ws5", cancel_on_gate=job.job_id, store=fake_env.store,
                    fail_from_gate=1)
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)
    services = type("S", (), {"store": fake_env.store, "jobs": service})()

    fake_env.store.enqueue(job.job_id, "smiles")
    summary = process_one(services, "w1")

    execution = fake_env.store.executions_for_job(job.job_id)[0]
    assert fake_env.store.get_job(job.job_id).state == "cancelled"
    assert execution.state == "cancelled"
    assert execution.outcome["state"] == "cancelled"
    assert execution.outcome["error_code"] == "cancelled"
    assert fake_env.store.attempts_for_job(job.job_id)[0]["state"] == "cancelled"
    assert fake_env.store.queue_items()[0]["state"] == "cancelled"
    assert summary["state"] == "cancelled"
