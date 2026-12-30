"""Regression tests for the fifth review round (R5-01, R5-02), 2026-12-03."""
from __future__ import annotations

import pathlib
import subprocess

import pytest

from chemcompass.agent.assistant import ScriptedAssistant
from chemcompass.application.jobs import JobService
from chemcompass.compute.release import RunResult
from chemcompass.domain.models import ValidationReport
from chemcompass.worker import process_one

STAGES = ("smiles", "cas")


class GateRacer:
    """Gate that lets the caller inject an event (cancel / raise) while it is "running"."""

    def __init__(self, workspace, *, store=None, cancel_job: str | None = None,
                 raise_on_gate: int | None = None):
        self.workspace = pathlib.Path(workspace)
        self.config = type("C", (), {"project_root": self.workspace, "workspace": self.workspace})()
        self.store = store
        self.cancel_job = cancel_job
        self.raise_on_gate = raise_on_gate
        self.gate_calls = 0

    def code_version(self, stage):
        return "gate-racer"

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
        if self.raise_on_gate is not None and self.gate_calls >= self.raise_on_gate:
            raise subprocess.TimeoutExpired(cmd="probe", timeout=900)
        if self.cancel_job and self.store is not None:
            self.store.cancel_job(self.cancel_job)       # the race: cancel during the gate
        return ValidationReport(stage=stage, ok=True)     # ... and the gate still passes

    def artifacts(self, stage):
        return []

    def status_document(self, module):
        return {"stages": [{"stage": s, "state": "pending", "artifacts": []} for s in STAGES]}


# ---------------------------------------------------------------- R5-01
def test_r5_01_a_cancel_during_a_passing_gate_wins_everywhere(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r5a", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws")[0]
    racer = GateRacer(fake_env.tmp / "ws", store=fake_env.store, cancel_job=job.job_id)
    service = JobService(fake_env.store, lambda workspace: racer, max_attempts=2)
    services = type("S", (), {"store": fake_env.store, "jobs": service})()

    fake_env.store.enqueue(job.job_id, "smiles")
    summary = process_one(services, "w1")

    execution = fake_env.store.executions_for_job(job.job_id)[0]
    attempt = fake_env.store.attempts_for_job(job.job_id)[0]
    item = fake_env.store.queue_items()[0]
    waited = service.wait_for_item(job.job_id, "smiles", timeout_s=5)

    assert fake_env.store.get_job(job.job_id).state == "cancelled"
    assert execution.state == "cancelled"
    assert execution.outcome["state"] == "cancelled"
    assert attempt["state"] == "cancelled"
    assert item["state"] == "cancelled"
    assert (item.get("outcome_json") or "{}").find('"succeeded"') == -1, "queue document must be cancelled"
    assert summary["state"] == "cancelled"
    assert waited.state == "cancelled", "wait must not report success after a cancel"


def test_r5_01_inline_cancel_during_gate_returns_cancelled(fake_env):
    job = fake_env.service.submit(project_id="p", run_id="r5b", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws2")[0]
    racer = GateRacer(fake_env.tmp / "ws2", store=fake_env.store, cancel_job=job.job_id)
    service = JobService(fake_env.store, lambda workspace: racer, max_attempts=2)

    outcome = service.run_stage(job, "smiles")

    assert outcome.state == "cancelled"
    assert service.status(job.job_id).state == "cancelled"


# ---------------------------------------------------------------- R5-02
def test_r5_02_ask_reports_the_failed_revalidation_not_the_old_success(fake_env):
    racer = GateRacer(fake_env.tmp / "ws3", raise_on_gate=2)
    service = JobService(fake_env.store, lambda workspace: racer, max_attempts=2)
    assistant = ScriptedAssistant(service,
                                  lambda project, run: str(fake_env.tmp / "ws3" / project / run))

    first = assistant.ask("extract the structures", project_id="p", run_id="r",
                          from_stage="smiles", to_stage="smiles")
    assert first["state"] == "succeeded"

    second = assistant.ask("extract the structures", project_id="p", run_id="r",
                           from_stage="smiles", to_stage="smiles")

    assert second["job_id"] == first["job_id"], "same request continues the same job"
    assert "cache_revalidation_failed" in second["answer"]
    assert second["state"] == "failed", "top-level state must follow this request"
    assert second["status"]["error_code"] == "cache_revalidation_failed"
    assert second["status"]["validation"] is None or second["status"]["validation"]["ok"] is False
    # history is still queryable and still says the artifacts were produced
    artifact_state = second["status"]["result_summary"]["stages"]["smiles"]["artifact_state"]
    assert artifact_state == "succeeded"


def test_r5_02_status_distinguishes_request_verdict_from_history(fake_env):
    racer = GateRacer(fake_env.tmp / "ws4", raise_on_gate=2)
    service = JobService(fake_env.store, lambda workspace: racer, max_attempts=2)
    job = fake_env.service.submit(project_id="p", run_id="r5d", request="t",
                                  stages=("smiles",), work_dir=fake_env.tmp / "ws4")[0]

    service.run_stage(job, "smiles")
    service.run_stage(job, "smiles")

    status = service.status(job.job_id)
    stage = status.result_summary["stages"]["smiles"]
    assert status.state == "failed"
    assert stage["state"] == "failed"
    assert stage["artifact_state"] == "succeeded"
    assert status.error_code == "cache_revalidation_failed"
