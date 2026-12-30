"""Regression tests for the eighth review round (R8-01), 2026-12-03."""
from __future__ import annotations

import pytest

from chemcompass.application.jobs import JobService
from chemcompass.domain.models import ValidationReport


def _job(env, run_id="r"):
    return env.service.submit(project_id="p", run_id=run_id, request="t",
                              stages=("smiles",), work_dir=env.tmp / "ws" / run_id)[0]


def _seq(env, job):
    return env.store.request_result(job.job_id, "smiles")


def test_r8_01_late_old_success_cannot_overwrite_a_newer_failure(fake_env):
    job = _job(fake_env, "r8a")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"   # generation 1
    old = _seq(fake_env, job)

    # generation 2: a new claim that fails
    fake_env.behaviour["smiles"] = {"ok": False, "detail": "artifacts invalid"}
    fake_env.store.invalidate_execution(old["exec_key"], "artifacts changed")
    newer = fake_env.service.run_stage(job, "smiles")
    assert newer.state == "failed"
    new_view = _seq(fake_env, job)

    # the generation-1 request commits late, with its own (older) sequence
    committed = fake_env.store.record_request(
        job.job_id, "smiles",
        {"stage": "smiles", "state": "succeeded", "error_code": None},
        exec_key=old["exec_key"], generation=old["generation"], seq=old["seq"])

    assert committed["state"] == "failed", "an older generation must not publish over a newer one"
    assert _seq(fake_env, job)["state"] == "failed"
    assert _seq(fake_env, job)["seq"] == new_view["seq"]
    assert fake_env.service.status(job.job_id).state == "failed"


def test_r8_01_late_old_success_cannot_overwrite_a_newer_running(fake_env):
    job = _job(fake_env, "r8b")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    old = _seq(fake_env, job)

    fake_env.store.invalidate_execution(old["exec_key"], "artifacts changed")
    # a new claim is in flight
    record, verdict = fake_env.store.claim_execution(
        exec_key=old["exec_key"], job_id=job.job_id, stage="smiles",
        work_dir=str(fake_env.tmp / "ws" / "r8b"), max_attempts=3)
    assert verdict == "run"
    fake_env.store.record_request(job.job_id, "smiles", {"stage": "smiles", "state": "running"},
                                  exec_key=old["exec_key"], generation=record.attempts,
                                  seq=record.claim_seq)

    committed = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "succeeded"},
        exec_key=old["exec_key"], generation=old["generation"], seq=old["seq"])

    assert committed["state"] == "running"
    assert _seq(fake_env, job)["state"] == "running"


def test_r8_01_late_old_failure_cannot_overwrite_a_newer_success(fake_env):
    job = _job(fake_env, "r8c")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    old_exec = _seq(fake_env, job)

    fake_env.store.invalidate_execution(old_exec["exec_key"], "artifacts changed")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"   # generation 2
    new_view = _seq(fake_env, job)

    committed = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "failed", "error_code": "x"},
        exec_key=old_exec["exec_key"], generation=old_exec["generation"], seq=old_exec["seq"])

    assert committed["state"] == "succeeded"
    assert _seq(fake_env, job)["seq"] == new_view["seq"]


def test_r8_01_same_generation_late_observation_still_cannot_roll_back(fake_env):
    job = _job(fake_env, "r8d")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    view = _seq(fake_env, job)

    committed = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "running"},
        exec_key=view["exec_key"], generation=view["generation"], seq=view["seq"])

    assert committed["state"] == "succeeded"


def test_r8_01_a_preclaim_block_cannot_replace_a_committed_verdict(fake_env):
    job = _job(fake_env, "r8e")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"

    committed = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "blocked", "error_code": "prerequisite_not_ready"})

    assert committed["state"] == "succeeded"
