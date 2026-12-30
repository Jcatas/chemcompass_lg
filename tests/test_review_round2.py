"""Regression tests for the second review round (R2-01 … R2-05), 2026-12-03."""
from __future__ import annotations

import os
import pathlib
import subprocess
import time

import pytest

from chemcompass.agent.assistant import ScriptedAssistant
from chemcompass.agent.planner import RulePlanner
from chemcompass.compute.release import RunResult
from chemcompass.infrastructure.checkpoints import open_checkpointer
from chemcompass.workflows.graph import ResumeError, resume, submit_and_run
from chemcompass.worker import process_one

UPSTREAM = ("smiles", "cas", "suppliers", "askcos", "routes", "conditions", "format", "paroutes")


def _submit(env, stages, run_id="r"):
    job, _ = env.service.submit(project_id="p", run_id=run_id, request="t", stages=stages,
                                work_dir=env.tmp / "ws" / run_id)
    return job


# ---------------------------------------------------------------- R2-01
def test_r2_01_a_new_job_can_read_a_reused_execution(fake_env):
    """A widened job reuses the earlier computation AND can report it."""
    first = _submit(fake_env, ("smiles",), run_id="shared")
    assert fake_env.service.run_stage(first, "smiles").state == "succeeded"

    second = _submit(fake_env, ("smiles", "cas"), run_id="shared")
    fake_env.store.enqueue(second.job_id, "smiles")
    summary = process_one(fake_env.services, "w1")

    assert summary["state"] == "succeeded" and summary["cached"] is True
    outcome = fake_env.service.wait_for_item(second.job_id, "smiles", timeout_s=5)
    assert outcome.state == "succeeded", "wait_for_item lost a reused execution"
    assert outcome.cached is True
    status = fake_env.service.status(second.job_id)
    assert status.result_summary["stages"]["smiles"]["state"] == "succeeded"
    assert status.state in ("succeeded", "pending", "running")


def test_r2_01_provenance_of_the_original_job_is_untouched(fake_env):
    first = _submit(fake_env, ("smiles",), run_id="prov")
    fake_env.service.run_stage(first, "smiles")
    second = _submit(fake_env, ("smiles", "cas"), run_id="prov")
    fake_env.service.run_stage(second, "smiles")

    assert [e.job_id for e in fake_env.store.executions_for_job(first.job_id)] == [first.job_id]


# ---------------------------------------------------------------- R2-02
def test_r2_02_a_stale_job_record_cannot_start_compute(fake_env):
    job = _submit(fake_env, ("smiles",))
    stale = fake_env.store.get_job(job.job_id)          # snapshot taken before the cancel

    fake_env.store.cancel_job(job.job_id)
    outcome = fake_env.service.run_stage(stale, "smiles")

    assert outcome.state == "cancelled"
    assert fake_env.log == [], "no compute may start after the cancel"


def test_r2_02_cancel_between_spawn_and_pid_registration_kills_the_group(fake_env):
    """A cancel landing inside run_stage kills the child before it can produce anything."""
    from chemcompass.application.jobs import JobService
    from chemcompass.domain.models import ValidationReport

    job = _submit(fake_env, ("smiles",))
    pid_box: dict[str, int] = {}

    class RacingCompute:
        config = type("C", (), {"project_root": fake_env.tmp, "workspace": fake_env.tmp})()

        def code_version(self, stage):
            return "race-v1"

        def run_stage(self, stage, timeout_s=None, on_spawn=None):
            proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
            pid_box["pid"] = proc.pid
            fake_env.store.cancel_job(job.job_id)        # the race: cancel while running
            if on_spawn:
                on_spawn(proc.pid)                      # our handler must kill it here
            rc = proc.wait(timeout=20)
            return RunResult(stage=stage, rc=rc, duration_s=0.0, timed_out=False,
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
            return {"stages": [{"stage": s, "state": "pending", "artifacts": []} for s in UPSTREAM]}

    service = JobService(fake_env.store, lambda workspace: RacingCompute(), max_attempts=2)
    outcome = service.run_stage(job, "smiles")

    assert outcome.state == "cancelled"
    pid = pid_box["pid"]
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# ---------------------------------------------------------------- R2-03
def test_r2_03_buy_only_branch_cannot_widen_the_range():
    plan = RulePlanner().plan("check CAS and suppliers", from_stage="suppliers", to_stage="suppliers")

    assert plan.stages == ["suppliers"], plan
    assert any("clamped" in note or "outside the allowed range" in note for note in plan.notes)


@pytest.mark.parametrize("request_text,lo,hi", [
    ("check CAS and suppliers", "suppliers", "suppliers"),
    ("select the top routes", "smiles", "smiles"),
    ("retrosynthesis and ranking", "routes", "format"),
])
def test_r2_03_every_branch_stays_inside_the_range(request_text, lo, hi):
    plan = RulePlanner().plan(request_text, from_stage=lo, to_stage=hi)
    assert set(plan.stages) <= set(RulePlanner().plan("x", from_stage=lo, to_stage=hi).stages)


# ---------------------------------------------------------------- R2-04
def test_r2_04_resume_with_custom_thread_id_keeps_queue_dispatch(fake_env):
    fake_env.state.update({s: "succeeded" for s in UPSTREAM})
    ckpt_dir = fake_env.tmp / "ckpt.sqlite"
    paused = submit_and_run(fake_env.services, RulePlanner(), request="rank", project_id="p",
                            run_id="conv", work_dir=str(fake_env.tmp / "ws"),
                            from_stage="selector", to_stage="selector", auto_approve=False,
                            checkpointer=open_checkpointer(ckpt_dir), dispatch="queue",
                            queue_timeout_s=2, thread_id="conversation-1")
    assert paused["interrupted"] is True

    resume(fake_env.services, RulePlanner(), thread_id="conversation-1",
           decision={"approved": True}, checkpointer=open_checkpointer(ckpt_dir))

    item = fake_env.store.item_for(paused["job_id"], "selector")
    assert item is not None, "resume must enqueue for a worker, not run inline"
    assert fake_env.log == []


def test_r2_04_unknown_thread_is_refused(fake_env):
    ckpt = open_checkpointer(fake_env.tmp / "ckpt2.sqlite")
    with pytest.raises(ResumeError):
        resume(fake_env.services, RulePlanner(), thread_id="never-existed",
               decision={"approved": True}, checkpointer=ckpt)


# ---------------------------------------------------------------- R2-05
def test_r2_05_ask_pauses_and_the_public_approve_path_continues(fake_env):
    fake_env.state.update({s: "succeeded" for s in UPSTREAM})
    assistant = ScriptedAssistant(fake_env.service,
                                  lambda project, run: str(fake_env.tmp / "ws" / project / run))

    first = assistant.ask("rank the routes", project_id="p", run_id="r",
                          from_stage="selector", to_stage="selector")
    assert first["state"] == "blocked"
    assert "approve --job-id" in first["answer"]
    assert fake_env.log == []

    # the public, controlled approval action
    fake_env.service.approve(first["job_id"], "selector", "operator")

    second = assistant.ask("rank the routes", project_id="p", run_id="r",
                           from_stage="selector", to_stage="selector")
    assert second["state"] == "succeeded"
    assert fake_env.log == ["selector"]
