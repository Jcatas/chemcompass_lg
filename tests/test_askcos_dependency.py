"""Stage 3 failing with zero results: bad data, or a dead service?

`askcos_parallel` records each molecule's exception in its own payload and the stage log only says
"runner failed with exit=3", so the text cannot tell the two apart. The layer probes the service;
"nothing listens" is a pause with a recovery step, a reachable service leaves the failure alone.
"""

from __future__ import annotations

import chemcompass.application.jobs as jobs_module
from chemcompass.webapi import WebAPI, web_state_from_outcome
from chemcompass.worker import process_one

OUTPUT_TAIL = "Stage 3: runner failed with exit=3; see logs/stage3-askcos.log"


def _ready(fake_env):
    fake_env.state.update({"smiles": "succeeded", "cas": "succeeded", "suppliers": "succeeded"})
    fake_env.behaviour["askcos"] = {"rc": 1, "ok": False, "tail": OUTPUT_TAIL}


def test_a_dead_service_is_a_pause_with_a_recovery_step(fake_env, monkeypatch):
    _ready(fake_env)
    monkeypatch.setattr(jobs_module, "askcos_base_url", lambda: "http://127.0.0.1:9")
    monkeypatch.setattr(jobs_module, "reachable", lambda url, **_: False)
    api = WebAPI(fake_env.services)
    ref = api.submit_run(project_id="project", run_id="askcos-dead", request="r", stages=("askcos",))
    item = api.enqueue_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                             stage="askcos", request_id="r1")

    result = process_one(fake_env.services, "w1")

    assert result["state"] == "blocked", result
    assert result["error_code"] == "askcos_unreachable", result
    view = api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="askcos", queue_item_id=item.queue_item_id)
    assert view.web_state == "blocked"
    assert view.blocked_cause == "dependency_not_met"
    assert "http://127.0.0.1:9" in (view.detail or "")
    # A pause: no failure was recorded against the retry budget.
    assert fake_env.store.executions_for_job(ref.lg_job_id)[0].attempts == 1


def test_a_reachable_service_leaves_a_data_failure_alone(fake_env, monkeypatch):
    _ready(fake_env)
    monkeypatch.setattr(jobs_module, "askcos_base_url", lambda: "http://127.0.0.1:9100")
    monkeypatch.setattr(jobs_module, "reachable", lambda url, **_: True)
    api = WebAPI(fake_env.services)
    ref = api.submit_run(project_id="project", run_id="askcos-bad", request="r",
                         stages=("askcos",))
    item = api.enqueue_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                             stage="askcos", request_id="r1")

    result = process_one(fake_env.services, "w1")

    assert result["state"] == "failed", result
    assert result["error_code"] != "askcos_unreachable", result
    view = api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="askcos", queue_item_id=item.queue_item_id)
    assert view.web_state == "failed"


def test_the_unreachable_cause_is_an_obstacle():
    assert web_state_from_outcome("blocked", "askcos_unreachable") == ("blocked", "dependency_not_met")
