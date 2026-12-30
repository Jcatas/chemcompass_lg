"""Regression tests for the ninth review round (R9-01), 2026-12-03.

A refusal that happens *before* a claim still has to be published: "cancelled" and
"prerequisite not ready" are facts about now, not stale observations.
"""
from __future__ import annotations

from chemcompass.application.jobs import JobService

UPSTREAM = ("smiles", "cas", "suppliers", "askcos", "routes", "conditions", "format", "paroutes")


def _job(env, stages=("smiles",), run_id="r"):
    return env.service.submit(project_id="p", run_id=run_id, request="t", stages=stages,
                              work_dir=env.tmp / "ws" / run_id)[0]


def test_r9_01_a_cancelled_job_reports_cancelled_not_the_old_success(fake_env):
    job = _job(fake_env, ("smiles",), "r9a")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"

    fake_env.store.cancel_job(job.job_id)
    before = len(fake_env.log)
    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "cancelled"
    assert outcome.error_code == "cancelled"
    assert fake_env.service.status(job.job_id).state == "cancelled"
    assert fake_env.store.request_result(job.job_id, "smiles")["state"] == "cancelled"
    assert len(fake_env.log) == before, "no compute after a cancel"


def test_r9_01_a_new_prerequisite_block_is_published(fake_env):
    job = _job(fake_env, ("smiles", "cas"), "r9b")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    assert fake_env.service.run_stage(job, "cas").state == "succeeded"

    fake_env.state["smiles"] = "failed"              # upstream no longer validates
    outcome = fake_env.service.run_stage(job, "cas")

    assert outcome.state == "blocked"
    assert outcome.error_code == "prerequisite_not_ready"
    assert outcome.validation is None or outcome.validation.ok is False
    request = fake_env.store.request_result(job.job_id, "cas")
    assert request["state"] == "blocked"
    assert request["error_code"] == "prerequisite_not_ready"
    # history: the earlier successful execution is still there for audit
    states = [e.state for e in fake_env.store.executions_for_job(job.job_id) if e.stage == "cas"]
    assert "succeeded" in states


def test_r9_01_a_budget_block_is_published_over_an_old_success(fake_env):
    job = _job(fake_env, ("selector",), "r9c")
    fake_env.state.update({s: "succeeded" for s in UPSTREAM})
    fake_env.service.approve(job.job_id, "selector", "test")                    # paid stage
    assert fake_env.service.run_stage(job, "selector").state == "succeeded"     # no budget set

    tight = JobService(fake_env.store, fake_env.services.compute_for, max_attempts=2,
                       budget_units=0.0)
    outcome = tight.run_stage(job, "selector")

    assert outcome.state == "blocked"
    assert outcome.error_code == "budget_exhausted"
    assert fake_env.store.request_result(job.job_id, "selector")["state"] == "blocked"


def test_r9_01_a_delayed_old_preclaim_request_cannot_publish(fake_env):
    job = _job(fake_env, ("smiles",), "r9d")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    view = fake_env.store.request_result(job.job_id, "smiles")

    stale = fake_env.store.record_request(
        job.job_id, "smiles", {"stage": "smiles", "state": "blocked",
                               "error_code": "prerequisite_not_ready"},
        req_seq=view["req_seq"] - 1)

    assert stale["state"] == "succeeded", "an older request revision must not publish"
    assert fake_env.store.request_result(job.job_id, "smiles")["state"] == "succeeded"


def test_r9_01_cancel_still_wins_over_a_newer_request_revision(fake_env):
    """A cancelled job reports cancelled even if a later request would publish otherwise."""
    job = _job(fake_env, ("smiles",), "r9e")
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"
    fake_env.store.cancel_job(job.job_id)

    fake_env.store.record_request(job.job_id, "smiles",
                                  {"stage": "smiles", "state": "succeeded"},
                                  req_seq=fake_env.store.next_request_seq())

    assert fake_env.store.request_result(job.job_id, "smiles")["state"] == "cancelled"
