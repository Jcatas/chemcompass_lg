"""Fixes from the mol100 retest (2026-12-07): stale interrupt state and auth reporting."""
from __future__ import annotations

from chemcompass.agent.planner import RulePlanner
from chemcompass.domain.models import ErrorCategory
from chemcompass.infrastructure.checkpoints import open_checkpointer
from chemcompass.workflows.graph import resume, submit_and_run

UPSTREAM = ("smiles", "cas", "suppliers", "askcos", "routes", "conditions", "format", "paroutes")


def test_resume_clears_a_stale_result_state(fake_env):
    """A paused workflow must not keep reporting the previous run's `failed`."""
    fake_env.state.update({s: "succeeded" for s in UPSTREAM})
    ckpt = fake_env.tmp / "ckpt.sqlite"
    paused = submit_and_run(fake_env.services, RulePlanner(), request="rank", project_id="p",
                            run_id="retest", work_dir=str(fake_env.tmp / "ws"),
                            from_stage="selector", to_stage="selector", auto_approve=False,
                            checkpointer=open_checkpointer(ckpt))
    assert paused["interrupted"] is True

    from chemcompass.workflows.graph import build_graph
    graph = build_graph(fake_env.services, RulePlanner(), auto_approve=False,
                        checkpointer=open_checkpointer(ckpt))
    config = {"configurable": {"thread_id": paused["thread_id"]}}
    graph.update_state(config, {"result_state": "failed"})     # what an older run left behind

    result = resume(fake_env.services, RulePlanner(), thread_id=paused["thread_id"],
                    decision={"approved": False},
                    checkpointer=open_checkpointer(ckpt))

    assert result["state"].get("result_state") != "failed"


def test_a_401_is_reported_as_credentials_not_a_budget_pause(fake_env):
    fake_env.behaviour["smiles"] = {
        "rc": 1, "ok": False,
        "tail": "401 Client Error: Unauthorized for url: https://example.invalid/chat/completions"}
    job, _ = fake_env.service.submit(project_id="p", run_id="r", request="t",
                                     stages=("smiles",), work_dir=fake_env.tmp / "ws")

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "blocked"
    assert outcome.error_code == "credentials_missing"
    assert outcome.error_category is ErrorCategory.DEPENDENCY_MISSING
