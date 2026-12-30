"""Regression tests for the tenth review round (R10-01), 2026-12-04.

Cancellation is a global constraint on publication, not a verdict that competes for order.
"""
from __future__ import annotations

import pytest

from chemcompass.application.jobs import JobService


def _job(env, run_id="r", stages=("smiles",)):
    return env.service.submit(project_id="p", run_id=run_id, request="t", stages=stages,
                              work_dir=env.tmp / "ws" / run_id)[0]


def _view(env, job):
    return env.store.request_result(job.job_id, "smiles")


def test_r10_01_late_old_commit_after_cancel_reports_cancelled(fake_env):
    """Newer generation succeeded, the old call commits late, then the job is cancelled."""
    job = _job(fake_env, "r10a")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"   # generation 1
    old = _view(fake_env, job)

    fake_env.store.invalidate_execution(old["exec_key"], "artifacts changed")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"   # generation 2
    newer = _view(fake_env, job)
    assert newer["seq"] == old["seq"] + 1

    fake_env.store.cancel_job(job.job_id)                                   # cancel before A commits
    committed = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "succeeded"},
        exec_key=old["exec_key"], generation=old["generation"], seq=old["seq"],
        req_seq=old["req_seq"])

    assert committed["state"] == "cancelled", "a cancel must not be filtered out by order"
    view = _view(fake_env, job)
    assert view["state"] == "cancelled"
    assert view["seq"] == newer["seq"], "the current run's identity must not roll back"
    assert view["generation"] == newer["generation"]
    assert fake_env.service.last_outcome(job.job_id, "smiles").state == "cancelled"
    assert fake_env.service.status(job.job_id).state == "cancelled"


def test_r10_01_late_old_commit_after_cancel_when_newer_failed(fake_env):
    job = _job(fake_env, "r10b")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    old = _view(fake_env, job)

    fake_env.behaviour["smiles"] = {"ok": False, "detail": "artifacts invalid"}
    fake_env.store.invalidate_execution(old["exec_key"], "artifacts changed")
    assert fake_env.service.run_stage(job, "smiles").state == "failed"
    newer = _view(fake_env, job)

    fake_env.store.cancel_job(job.job_id)
    committed = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "succeeded"},
        exec_key=old["exec_key"], generation=old["generation"], seq=old["seq"],
        req_seq=old["req_seq"])

    assert committed["state"] == "cancelled"
    assert _view(fake_env, job)["state"] == "cancelled"
    assert _view(fake_env, job)["seq"] == newer["seq"]
    assert fake_env.service.status(job.job_id).state == "cancelled"


def test_r10_01_preclaim_late_commit_after_cancel_is_cancelled(fake_env):
    job = _job(fake_env, "r10c")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    view = _view(fake_env, job)

    fake_env.store.cancel_job(job.job_id)
    committed = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "blocked",
                               "error_code": "prerequisite_not_ready"},
        req_seq=1)                                   # older than the stored revision

    assert committed["state"] == "cancelled"
    assert _view(fake_env, job)["state"] == "cancelled"
    assert view["exec_key"] == _view(fake_env, job)["exec_key"], "identity preserved"


def test_r10_01_cancel_does_not_restart_compute(fake_env):
    job = _job(fake_env, "r10d")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    fake_env.store.cancel_job(job.job_id)
    before = len(fake_env.log)

    fake_env.service.run_stage(job, "smiles")

    assert len(fake_env.log) == before
