"""Regression tests for the twelfth review round (R12-01), 2026-12-07.

The request views are the authority for the job state. A caller that computed an aggregate
earlier must not be able to write it back.
"""
from __future__ import annotations

import subprocess

from conftest import FakeCompute
from chemcompass.application.jobs import JobService
from chemcompass.domain.models import ValidationReport


class GateBoom(FakeCompute):
    def gate(self, stage):
        raise subprocess.TimeoutExpired(cmd="probe", timeout=900)


def _job(env, run_id="r12"):
    return env.service.submit(project_id="p", run_id=run_id, request="t",
                              stages=("smiles",), work_dir=env.tmp / "ws" / run_id)[0]


def test_r12_01_a_stale_aggregate_cannot_overwrite_a_newer_failure(fake_env):
    job = _job(fake_env, "r12a")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"

    boom = GateBoom(fake_env.tmp / "ws" / "r12a", fake_env.state, fake_env.behaviour, fake_env.log)
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)
    assert service.run_stage(job, "smiles").state == "failed"      # newer re-validation failure

    # the round-12 interleaving: an older caller writes the aggregate it computed before
    fake_env.store.set_job_state(job.job_id, "succeeded", allow_regression=True)

    assert fake_env.store.get_job(job.job_id).state == "failed"
    assert service.status(job.job_id).state == "failed"


def test_r12_01_a_newer_success_still_restores_the_job(fake_env):
    job = _job(fake_env, "r12b")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    boom = GateBoom(fake_env.tmp / "ws" / "r12b", fake_env.state, fake_env.behaviour, fake_env.log)
    failing = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)
    assert failing.run_stage(job, "smiles").state == "failed"

    recovered = fake_env.service.run_stage(job, "smiles")   # the artifacts verify again

    assert recovered.state == "succeeded"
    assert fake_env.store.get_job(job.job_id).state == "succeeded"


def test_r12_01_status_reads_one_view(fake_env):
    job = _job(fake_env, "r12c")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    boom = GateBoom(fake_env.tmp / "ws" / "r12c", fake_env.state, fake_env.behaviour, fake_env.log)
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)
    service.run_stage(job, "smiles")

    status = service.status(job.job_id)
    stage = status.result_summary["stages"]["smiles"]

    assert status.state == "failed"
    assert stage["state"] == "failed"
    assert status.error_code == stage["error_code"] == "cache_revalidation_failed"


def test_r12_01_refresh_ignores_a_bad_job_row(fake_env):
    """Even if something wrote a wrong row, the derived state is what status reports."""
    job = _job(fake_env, "r12d")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"

    with fake_env.store._connect() as conn:                 # force a contradiction
        conn.execute("UPDATE jobs SET state='failed' WHERE job_id=?", (job.job_id,))

    assert fake_env.store.refresh_job_state(job.job_id) == "succeeded"
    assert fake_env.store.get_job(job.job_id).state == "succeeded"
