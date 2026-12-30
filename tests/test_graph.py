from __future__ import annotations

import pytest

from chemcompass.agent.planner import RulePlanner
from chemcompass.infrastructure.checkpoints import open_checkpointer
from chemcompass.workflows.graph import build_graph, resume, submit_and_run


def _run(env, **kwargs):
    kwargs.setdefault("request", "run the pipeline")
    kwargs.setdefault("project_id", "p")
    kwargs.setdefault("run_id", "r")
    kwargs.setdefault("work_dir", str(env.tmp / "ws"))
    return submit_and_run(env.services, RulePlanner(), **kwargs)


def test_graph_advances_through_a_contiguous_range(fake_env):
    result = _run(fake_env, from_stage="smiles", to_stage="cas")

    summary = result["state"]["summary"]
    assert result["interrupted"] is False
    assert summary["succeeded"] == ["smiles", "cas"]
    assert summary["failed_or_blocked"] == []
    assert fake_env.log == ["smiles", "cas"]


def test_failed_validation_stops_the_chain(fake_env):
    fake_env.behaviour["cas"] = {"rc": 0, "ok": False, "detail": "count mismatch"}
    result = _run(fake_env, from_stage="smiles", to_stage="routes")

    summary = result["state"]["summary"]
    assert summary["succeeded"] == ["smiles"]
    assert summary["error"]["stage"] == "cas"
    assert summary["error"]["error_code"] == "validation_failed:cas"
    assert "routes" in summary["not_run"]


def test_graph_pauses_before_a_paid_stage_and_resumes(fake_env):
    fake_env.state.update({stage: "succeeded" for stage in
                           ("smiles", "cas", "suppliers", "askcos", "routes", "conditions",
                            "format", "paroutes")})
    ckpt = open_checkpointer(fake_env.tmp / "ckpt.sqlite")

    paused = _run(fake_env, from_stage="selector", to_stage="selector", auto_approve=False,
                  checkpointer=ckpt)

    assert paused["interrupted"] is True
    assert fake_env.log == [], "nothing may run before approval"

    thread = paused["thread_id"]
    done = resume(fake_env.services, RulePlanner(), thread_id=thread,
                  decision={"approved": True}, checkpointer=open_checkpointer(fake_env.tmp / "ckpt.sqlite"))

    assert done["interrupted"] is False
    assert done["state"]["summary"]["succeeded"] == ["selector"]
    assert fake_env.log == ["selector"]


def test_declined_approval_does_not_run_the_stage(fake_env):
    fake_env.state.update({stage: "succeeded" for stage in
                           ("smiles", "cas", "suppliers", "askcos", "routes", "conditions",
                            "format", "paroutes")})
    ckpt = open_checkpointer(fake_env.tmp / "ckpt.sqlite")
    paused = _run(fake_env, from_stage="selector", to_stage="selector", auto_approve=False,
                  checkpointer=ckpt)

    done = resume(fake_env.services, RulePlanner(), thread_id=paused["thread_id"],
                  decision={"approved": False}, checkpointer=open_checkpointer(fake_env.tmp / "ckpt.sqlite"))

    assert done["state"]["summary"]["succeeded"] == []
    assert fake_env.log == []


def test_replaying_the_same_job_does_not_recompute(fake_env):
    first = _run(fake_env, from_stage="smiles", to_stage="smiles")
    second = _run(fake_env, from_stage="smiles", to_stage="smiles")

    assert second["job_created"] is False
    assert second["state"]["summary"]["stages"]["smiles"]["cached"] is True
    assert fake_env.log == ["smiles"]


def test_blocked_run_is_not_reported_as_a_failure(fake_env):
    result = _run(fake_env, from_stage="routes", to_stage="routes")

    summary = result["state"]["summary"]
    assert result["state"]["result_state"] == "blocked"
    assert summary["blocked"] == ["routes"]
    assert summary["failed_or_blocked"] == ["routes"]
    assert fake_env.store.get_job(result["job_id"]).state == "blocked"
