"""Regression tests for the thirteenth review round (R13-01, R13-02), 2026-12-07."""
from __future__ import annotations

import pytest

from chemcompass.agent.planner import RulePlanner
from chemcompass.workflows.graph import submit_and_run

UPSTREAM = ("smiles", "cas", "suppliers", "askcos", "routes", "conditions", "format", "paroutes")


# ---------------------------------------------------------------- R13-01
def test_r13_01_status_reads_one_snapshot(fake_env):
    job, _ = fake_env.service.submit(project_id="p", run_id="r13a", request="t",
                                     stages=("smiles",), work_dir=fake_env.tmp / "ws")
    fake_env.service.run_stage(job, "smiles")

    calls = {"n": 0}
    original = type(fake_env.store)._connect

    def counting(self):
        calls["n"] += 1
        return original(self)

    type(fake_env.store)._connect = counting
    try:
        status = fake_env.service.status(job.job_id)
    finally:
        type(fake_env.store)._connect = original

    assert calls["n"] == 1, "a status response must come from a single read transaction"
    assert status.state == "succeeded"


def test_r13_01_status_cannot_mix_snapshots(fake_env):
    """A write that lands between the job read and the stage read used to produce a mixed answer."""
    job, _ = fake_env.service.submit(project_id="p", run_id="r13b", request="t",
                                     stages=("smiles",), work_dir=fake_env.tmp / "ws")
    fake_env.service.run_stage(job, "smiles")

    fake_env.behaviour["smiles"] = {"ok": False, "detail": "artifacts invalid"}
    fake_env.store.invalidate_execution(
        fake_env.store.request_result(job.job_id, "smiles")["exec_key"], "test")
    fake_env.service.run_stage(job, "smiles")          # newer failure, atomically published

    status = fake_env.service.status(job.job_id)
    stage = status.result_summary["stages"]["smiles"]
    assert (status.state, stage["state"]) == ("failed", "failed")
    assert status.error_code == stage["error_code"], "the response must come from one snapshot"


# ---------------------------------------------------------------- R13-02
def test_r13_02_a_narrowed_plan_completes(fake_env):
    fake_env.state.update({s: "succeeded" for s in ("smiles", "cas")})

    result = submit_and_run(fake_env.services, RulePlanner(), request="find suppliers only",
                            project_id="p", run_id="r13c", work_dir=str(fake_env.tmp / "ws"),
                            from_stage="suppliers", to_stage="selector")

    job = fake_env.store.get_job(result["job_id"])
    assert job.spec["stages"] == ["suppliers"], "the declared obligation is what will run"
    assert result["state"]["summary"]["succeeded"] == ["suppliers"]
    assert result["state"]["result_state"] == "succeeded"
    assert job.state == "succeeded"


def test_r13_02_the_allowed_range_is_still_recorded(fake_env):
    fake_env.state.update({s: "succeeded" for s in ("smiles", "cas")})

    result = submit_and_run(fake_env.services, RulePlanner(), request="find suppliers only",
                            project_id="p", run_id="r13d", work_dir=str(fake_env.tmp / "ws"),
                            from_stage="suppliers", to_stage="selector")

    params = fake_env.store.get_job(result["job_id"]).spec["params"]
    assert params["allowed_stages"] == list(("suppliers", "askcos", "routes", "conditions",
                                             "format", "paroutes", "selector"))
    assert params["from_stage"] == "suppliers" and params["to_stage"] == "selector"


def test_r13_02_an_unnarrowed_plan_still_runs_the_whole_range(fake_env):
    result = submit_and_run(fake_env.services, RulePlanner(), request="run the pipeline",
                            project_id="p", run_id="r13e", work_dir=str(fake_env.tmp / "ws"),
                            from_stage="smiles", to_stage="cas")

    assert result["state"]["summary"]["succeeded"] == ["smiles", "cas"]
    assert fake_env.store.get_job(result["job_id"]).state == "succeeded"


def test_r13_02_a_stage_outside_the_planned_range_is_still_refused(fake_env):
    fake_env.state.update({s: "succeeded" for s in ("smiles", "cas")})
    result = submit_and_run(fake_env.services, RulePlanner(), request="find suppliers only",
                            project_id="p", run_id="r13f", work_dir=str(fake_env.tmp / "ws"),
                            from_stage="suppliers", to_stage="selector")
    job = fake_env.store.get_job(result["job_id"])

    outcome = fake_env.service.run_stage(job, "selector")

    assert outcome.state == "blocked"
    assert outcome.error_code == "stage_not_in_job_scope"
