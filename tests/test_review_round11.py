"""Regression tests for the eleventh review round (R11-01), 2026-12-04.

Same computation, two requests: a newer re-validation failure must not be undone by an older
success that commits late.
"""
from __future__ import annotations

import subprocess

from conftest import FakeCompute
from chemcompass.application.jobs import JobService
from chemcompass.domain.models import ValidationReport


class GateBoom(FakeCompute):
    """Gate passes once (the priming run), then raises (the newer re-validation)."""

    def __init__(self, workspace, state, behaviour, log, fail_from=1):
        super().__init__(workspace, state, behaviour, log)
        self.fail_from = fail_from
        self.calls = 0

    def gate(self, stage):
        self.calls += 1
        if self.calls >= self.fail_from:
            raise subprocess.TimeoutExpired(cmd="probe", timeout=900)
        return ValidationReport(stage=stage, ok=True)


def test_r11_01_older_success_cannot_undo_a_newer_revalidation_failure(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r11a", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws")[0]
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"      # claim 1
    old = fake_env.store.request_result(job.job_id, "smiles")

    boom = GateBoom(fake_env.tmp / "ws", fake_env.state, fake_env.behaviour, fake_env.log)
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)
    newer = service.run_stage(job, "smiles")                                   # cache re-validation fails

    assert newer.state == "failed"
    assert newer.error_code == "cache_revalidation_failed"

    late = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "succeeded", "error_code": None},
        exec_key=old["exec_key"], generation=old["generation"], seq=old["seq"],
        req_seq=old["req_seq"])

    assert late["state"] == "failed", "an older request must not clear a newer failure"
    view = fake_env.store.request_result(job.job_id, "smiles")
    assert view["state"] == "failed"
    assert view["error_code"] == "cache_revalidation_failed"
    assert view["req_seq"] > old["req_seq"], "the request revision must not go backwards"
    assert fake_env.service.status(job.job_id).state == "failed"
    assert fake_env.store.get_job(job.job_id).state == "failed"


def test_r11_01_older_failure_cannot_undo_a_newer_success(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r11b", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws2")[0]
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    view = fake_env.store.request_result(job.job_id, "smiles")

    late = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "failed", "error_code": "old"},
        exec_key=view["exec_key"], generation=view["generation"], seq=view["seq"],
        req_seq=view["req_seq"] - 1)

    assert late["state"] == "succeeded"
    assert fake_env.store.request_result(job.job_id, "smiles")["state"] == "succeeded"


def test_r11_01_cancel_still_wins_over_both_terminals(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r11c", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws3")[0]
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    old = fake_env.store.request_result(job.job_id, "smiles")

    boom = GateBoom(fake_env.tmp / "ws3", fake_env.state, fake_env.behaviour, fake_env.log)
    service = JobService(fake_env.store, lambda workspace: boom, max_attempts=2)
    assert service.run_stage(job, "smiles").state == "failed"

    fake_env.store.cancel_job(job.job_id)
    late = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "succeeded"},
        exec_key=old["exec_key"], generation=old["generation"], seq=old["seq"],
        req_seq=old["req_seq"])

    assert late["state"] == "cancelled"
    assert fake_env.store.request_result(job.job_id, "smiles")["state"] == "cancelled"
