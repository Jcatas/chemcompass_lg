"""Regression tests for the 2026-12-03 code review (F01-F08).

Each test fails on the reviewed snapshot and passes after the fix; the finding id is in the
test name so the report stays traceable.
"""
from __future__ import annotations

import json
import pathlib
import threading

import pytest

from chemcompass.agent.planner import RulePlanner
from chemcompass.agent.tools import build_tools
from chemcompass.application.jobs import JobService
from chemcompass.infrastructure.checkpoints import open_checkpointer
from chemcompass.services import InvalidIdentifier, build_services
from chemcompass.workflows.graph import resume, submit_and_run


def _job(env, stages=("smiles",), run_id="r"):
    job, _ = env.service.submit(project_id="p", run_id=run_id, request="t", stages=stages,
                                work_dir=env.tmp / "ws" / run_id)
    return job


# ---------------------------------------------------------------- F01
def test_f01_two_workers_cannot_both_claim_the_same_execution(fake_env):
    """BEGIN IMMEDIATE: a second claim sees 'running' instead of overwriting it."""
    from chemcompass.infrastructure.db import JobStore

    stores = [JobStore(fake_env.store.path), JobStore(fake_env.store.path)]
    verdicts: list[str] = []
    barrier = threading.Barrier(2)

    def worker(store):
        barrier.wait()
        _, verdict = store.claim_execution(exec_key="k", job_id="j", stage="smiles",
                                           work_dir=str(fake_env.tmp / "ws"), max_attempts=2)
        verdicts.append(verdict)

    threads = [threading.Thread(target=worker, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(verdicts) == ["in_flight", "run"], verdicts


# ---------------------------------------------------------------- F02
def test_f02_cache_hit_is_revalidated_and_reruns_when_the_gate_fails(fake_env):
    job = _job(fake_env)
    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"

    fake_env.behaviour["smiles"] = {"ok": False, "detail": "artifact removed"}
    outcome = fake_env.service.run_stage(job, "smiles")

    assert fake_env.log == ["smiles", "smiles"], "the stale verdict must not be reused"
    assert outcome.state == "failed"
    assert outcome.validation.ok is False


def test_f02_same_size_input_change_invalidates_the_cache(fake_env):
    job = _job(fake_env, ("smiles", "cas"))
    fake_env.service.run_stage(job, "smiles")
    fake_env.service.run_stage(job, "cas")
    assert fake_env.log == ["smiles", "cas"]

    # upstream artifact content changes, size stays identical
    artifact = fake_env.tmp / "upstream.json"
    artifact.write_text('{"a": 1}', encoding="utf-8")
    fake_env.behaviour.setdefault("smiles", {})["artifacts"] = [str(artifact)]
    fake_env.service.run_stage(job, "cas")
    artifact.write_text('{"a": 2}', encoding="utf-8")

    outcome = JobService(fake_env.store, fake_env.services.compute_for, max_attempts=2).run_stage(job, "cas")

    assert outcome.cached is False
    assert fake_env.log == ["smiles", "cas", "cas", "cas"]


# ---------------------------------------------------------------- F03
def test_f03_tools_bind_the_project_into_the_workspace(fake_env):
    tools = {t.name: t for t in build_tools(
        fake_env.service, lambda project, run: str(fake_env.tmp / "ws" / project / run))}

    first = json.loads(tools["submit_pipeline"].invoke(
        {"project_id": "p1", "request": "x", "run_id": "same", "stages": ["smiles"]}))
    second = json.loads(tools["submit_pipeline"].invoke(
        {"project_id": "p2", "request": "x", "run_id": "same", "stages": ["smiles"]}))

    dirs = {fake_env.store.get_job(first["job_id"]).work_dir,
            fake_env.store.get_job(second["job_id"]).work_dir}
    assert len(dirs) == 2, dirs


# ---------------------------------------------------------------- F04
def test_f04_identifiers_cannot_escape_the_workspace_root(tmp_path, monkeypatch):
    monkeypatch.setenv("CHEMCOMPASS_AGENT_RUNTIME", str(tmp_path / "runtime"))
    services = build_services(tmp_path / "runtime")
    root = (tmp_path / "runtime" / "workspaces").resolve()

    for bad in ("../..", "/etc", "a/b", "..", ".hidden/../x"):
        with pytest.raises(InvalidIdentifier):
            services.workspace_for(bad, "run")
    for bad_run in ("../escape", "/tmp/x", "r/../../x"):
        with pytest.raises(InvalidIdentifier):
            services.workspace_for("ok", bad_run)

    ok = services.workspace_for("p1", "r1")
    assert ok.is_relative_to(root)


# ---------------------------------------------------------------- F05
def test_f05_stage_outside_the_job_scope_is_refused(fake_env):
    job = _job(fake_env, ("smiles",))
    fake_env.state.update({"smiles": "succeeded"})

    outcome = fake_env.service.run_stage(job, "selector")

    assert outcome.state == "blocked"
    assert outcome.error_code == "stage_not_in_job_scope"
    assert fake_env.log == []


def test_f05_paid_stage_needs_a_recorded_approval(fake_env):
    job = _job(fake_env, ("selector",))
    fake_env.state.update({s: "succeeded" for s in
                           ("smiles", "cas", "suppliers", "askcos", "routes", "conditions",
                            "format", "paroutes")})

    blocked = fake_env.service.run_stage(job, "selector")
    assert blocked.state == "blocked" and blocked.error_code == "approval_required"
    assert fake_env.log == []

    fake_env.service.approve(job.job_id, "selector", "user")
    assert fake_env.service.run_stage(job, "selector").state == "succeeded"


def test_f05_auto_approve_is_recorded_not_skipped(fake_env):
    fake_env.state.update({s: "succeeded" for s in
                           ("smiles", "cas", "suppliers", "askcos", "routes", "conditions",
                            "format", "paroutes")})
    result = submit_and_run(fake_env.services, RulePlanner(), request="rank", project_id="p",
                            run_id="auto", work_dir=str(fake_env.tmp / "ws"),
                            from_stage="selector", to_stage="selector", auto_approve=True)

    approvals = fake_env.store.approvals_for_job(result["job_id"])
    assert [a["stage"] for a in approvals] == ["selector"]
    assert approvals[0]["approved_by"] == "auto"
    assert result["state"]["summary"]["succeeded"] == ["selector"]


# ---------------------------------------------------------------- F06
def test_f06_planner_never_widens_an_explicit_range():
    plan = RulePlanner().plan("select the top routes", from_stage="smiles", to_stage="smiles")

    assert plan.stages == ["smiles"]
    assert any("outside the allowed range" in note for note in plan.notes)


# ---------------------------------------------------------------- F07
def test_f07_cancelled_job_stays_cancelled_through_the_report_node(fake_env):
    job = _job(fake_env)
    fake_env.store.cancel_job(job.job_id)

    from chemcompass.workflows.graph import build_graph
    graph = build_graph(fake_env.services, RulePlanner(), auto_approve=True)
    result = graph.invoke({"job_id": job.job_id, "project_id": "p", "run_id": job.run_id,
                           "request": "t", "work_dir": job.work_dir, "params": {},
                           "cursor": 0, "stage_outcomes": {}, "retries": {}, "approvals": {}},
                          {"configurable": {"thread_id": job.job_id}})

    assert result["result_state"] == "cancelled"
    assert fake_env.store.get_job(job.job_id).state == "cancelled"


def test_f07_set_job_state_cannot_overwrite_cancelled(fake_env):
    job = _job(fake_env)
    fake_env.store.set_job_state(job.job_id, "cancelled", "cancelled")
    fake_env.store.set_job_state(job.job_id, "succeeded")
    assert fake_env.store.get_job(job.job_id).state == "cancelled"


# ---------------------------------------------------------------- F08
def test_f08_resume_keeps_queue_dispatch(fake_env):
    fake_env.state.update({s: "succeeded" for s in
                           ("smiles", "cas", "suppliers", "askcos", "routes", "conditions",
                            "format", "paroutes")})
    ckpt = open_checkpointer(fake_env.tmp / "ckpt.sqlite")
    paused = submit_and_run(fake_env.services, RulePlanner(), request="rank", project_id="p",
                            run_id="q", work_dir=str(fake_env.tmp / "ws"),
                            from_stage="selector", to_stage="selector",
                            auto_approve=False, checkpointer=ckpt, dispatch="queue",
                            queue_timeout_s=2)
    assert paused["interrupted"] is True

    resume(fake_env.services, RulePlanner(), thread_id=paused["thread_id"],
           decision={"approved": True}, checkpointer=open_checkpointer(fake_env.tmp / "ckpt.sqlite"))

    item = fake_env.store.item_for(paused["job_id"], "selector")
    assert item is not None, "resume must enqueue, not run inline"
    assert fake_env.log == [], "no inline compute during a queue-dispatched resume"
