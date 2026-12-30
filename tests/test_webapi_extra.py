"""Edges the M0 adapter tests do not cover: cancel of a finished run, approval projection."""
from __future__ import annotations

import json

from chemcompass.application.controller import parse_web_worker_lines
from chemcompass.webapi import WebAPI
from chemcompass.worker import process_one


def _ref(api, stages=("smiles",), run="run"):
    return api.submit_run(project_id="project", run_id=run, request="t", stages=stages)


def _enqueue(api, ref, request="confirm", stage="smiles"):
    return api.enqueue_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                             stage=stage, request_id=request)


def test_cancelling_a_finished_run_does_not_rewrite_its_state(fake_env):
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    _enqueue(api, ref)
    assert process_one(fake_env.services, "w1")["state"] == "succeeded"

    result = api.cancel_run(project_id=ref.project_id, lg_job_id=ref.lg_job_id)

    assert result["already_finished"] is True
    assert fake_env.store.get_job(ref.lg_job_id).state == "succeeded"


def test_cancelling_a_queued_run_still_cancels(fake_env):
    api = WebAPI(fake_env.services)
    ref = _ref(api)
    item = _enqueue(api, ref)

    result = api.cancel_run(project_id=ref.project_id, lg_job_id=ref.lg_job_id)

    assert not result.get("already_finished")
    assert fake_env.store.get_job(ref.lg_job_id).state == "cancelled"
    assert fake_env.store.queue_items()[0]["state"] == "cancelled"
    assert api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="smiles", queue_item_id=item.queue_item_id).web_state == "cancelled"


def test_a_paid_stage_projects_as_awaiting_confirmation(fake_env):
    fake_env.state.update({s: "succeeded" for s in
                           ("smiles", "cas", "suppliers", "askcos", "routes", "conditions",
                            "format", "paroutes")})
    api = WebAPI(fake_env.services)
    ref = _ref(api, stages=("selector",), run="paid")
    item = _enqueue(api, ref, stage="selector")

    assert process_one(fake_env.services, "w1")["state"] == "blocked"
    view = api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="selector", queue_item_id=item.queue_item_id)

    assert view.web_state == "awaiting_confirmation"
    assert view.blocked_cause == "approval_required"


def test_another_project_cannot_read_the_run(fake_env):
    api = WebAPI(fake_env.services)
    ref = _ref(api)

    try:
        api.run_status(project_id="other", lg_job_id=ref.lg_job_id)
    except Exception as exc:                       # WebAPIError
        assert getattr(exc, "code", "") == "job_not_found"
    else:
        raise AssertionError("a foreign project read another project's run")


def test_web_worker_process_is_recognised_as_a_competing_controller():
    listing = "\n".join([
        "111 python3 -m uvicorn app.main:app",
        "222 python3 /x/chemcompass-web/backend/app/worker/supervisor.py",
        "333 sh -c python3 chemcompass-web/backend/app/worker/supervisor.py",
    ])
    found = parse_web_worker_lines(listing)
    assert len(found) == 1 and found[0].startswith("222 ")


def test_the_queue_terminal_event_is_written_after_the_compute_verdict(fake_env):
    """A projector needs a signal that the pinned attempt is over, not just the verdict."""
    api = WebAPI(fake_env.services)
    ref = _ref(api, run="events")
    item = _enqueue(api, ref)
    process_one(fake_env.services, "w1")

    events = fake_env.store.events(ref.lg_job_id, limit=50)
    kinds = [e["kind"] for e in events]
    assert "stage_attempt_finished" in kinds
    payload = next(json.loads(e["payload"]) for e in events if e["kind"] == "stage_attempt_finished")
    assert payload["queue_item_id"] == item.queue_item_id
    assert payload["state"] == "succeeded"
    assert kinds.index("stage_attempt_finished") < kinds.index("stage_finished")  # newest first


def test_a_retry_enqueued_after_success_is_still_cancellable(fake_env):
    """A finished run with new pending work is not 'already finished'."""
    api = WebAPI(fake_env.services)
    ref = _ref(api, run="retry")
    _enqueue(api, ref, request="confirm-1")
    assert process_one(fake_env.services, "w1")["state"] == "succeeded"
    second = _enqueue(api, ref, request="confirm-2")

    result = api.cancel_run(project_id=ref.project_id, lg_job_id=ref.lg_job_id)

    assert not result.get("already_finished")
    assert result["queue_items"] == 1
    assert fake_env.store.queue_items()[0]["state"] == "cancelled"
    assert api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="smiles", queue_item_id=second.queue_item_id).web_state == "cancelled"


def test_cancelling_an_unclaimed_item_emits_its_terminal_event(fake_env):
    """No worker will ever complete a cancelled pending item, so cancel must publish the event."""
    api = WebAPI(fake_env.services)
    ref = _ref(api, run="cancel-events")
    item = _enqueue(api, ref)

    api.cancel_run(project_id=ref.project_id, lg_job_id=ref.lg_job_id)

    events = [e for e in fake_env.store.events(ref.lg_job_id, limit=50)
              if e["kind"] == "stage_attempt_finished"]
    payloads = [json.loads(e["payload"]) for e in events]
    assert any(p["queue_item_id"] == item.queue_item_id and p["state"] == "cancelled"
               for p in payloads), payloads
