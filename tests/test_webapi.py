from concurrent.futures import ThreadPoolExecutor

import pytest

from chemcompass.webapi import WebAPI, WebAPIError, web_state_from_outcome
from chemcompass.worker import process_one


def run_ref(api, stages=("smiles",), project="project", run="run"):
    return api.submit_run(project_id=project, run_id=run, request="Web integration",
                          stages=stages)


def enqueue(api, ref, request="confirm-1", stage="smiles"):
    return api.enqueue_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                             stage=stage, request_id=request)


def view(api, ref, item):
    return api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage=item.stage, queue_item_id=item.queue_item_id)


def test_submission_and_enqueue_never_wait_or_compute(fake_env, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Web submission must not wait or execute")
    monkeypatch.setattr(fake_env.service, "run_stage", forbidden)
    monkeypatch.setattr(fake_env.service, "wait_for_item", forbidden)
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    item = enqueue(api, ref)
    assert view(api, ref, item).web_state == "queued"
    assert fake_env.log == []
    assert len(fake_env.store.queue_items()) == 1
    assert run_ref(api).lg_job_id == ref.lg_job_id


def test_confirmation_replay_after_completion_and_service_restart(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    first = enqueue(api, ref)
    assert process_one(fake_env.services, "worker")["state"] == "succeeded"
    replay = enqueue(WebAPI(fake_env.services), ref)
    assert replay.reused and replay.queue_item_id == first.queue_item_id
    assert len(fake_env.store.queue_items()) == 1
    assert fake_env.log == ["smiles"]
    assert view(api, ref, replay).validation.ok


def test_history_is_pinned_and_pending_retry_is_not_old_success(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    old = enqueue(api, ref)
    process_one(fake_env.services, "first")
    new = enqueue(api, ref, "confirm-2")
    assert new.queue_item_id != old.queue_item_id
    assert view(api, ref, new).web_state == "queued"
    fake_env.behaviour["smiles"] = {"rc": 1, "ok": False, "tail": "compute error"}
    process_one(fake_env.services, "second")
    assert view(api, ref, new).web_state == "failed"
    assert view(api, ref, old).web_state == "succeeded"


def test_two_confirmations_attach_to_one_open_item(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    first = enqueue(api, ref)
    second = enqueue(api, ref, "another-confirmation")
    assert second.reused and first.queue_item_id == second.queue_item_id
    assert len(fake_env.store.queue_items()) == 1


def test_concurrent_confirmation_is_atomic(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: enqueue(WebAPI(fake_env.services), ref), range(4)))
    assert len({r.queue_item_id for r in replies}) == 1
    assert len(fake_env.store.queue_items()) == 1


def test_queue_is_rolled_back_when_confirmation_cannot_be_saved(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    with fake_env.store._connect() as conn:
        conn.execute("CREATE TRIGGER reject_web_confirmation BEFORE INSERT ON web_stage_submissions "
                     "BEGIN SELECT RAISE(ABORT, 'test fault'); END")
    with pytest.raises(Exception, match="test fault"):
        enqueue(api, ref)
    assert fake_env.store.queue_items() == []


def test_confirmation_id_cannot_be_rebound(fake_env):
    api = WebAPI(fake_env.services)
    a = run_ref(api)
    b = run_ref(api, run="other")
    enqueue(api, a)
    with pytest.raises(WebAPIError) as err:
        enqueue(api, b)
    assert err.value.code == "idempotency_conflict"
    assert len(fake_env.store.queue_items()) == 1


def test_project_and_stage_scope_checks_have_no_side_effects(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    operations = [
        lambda: api.enqueue_stage(project_id="other", lg_job_id=ref.lg_job_id,
                                  stage="smiles", request_id="request"),
        lambda: api.run_status(project_id="other", lg_job_id=ref.lg_job_id),
        lambda: api.events_since(project_id="other", lg_job_id=ref.lg_job_id),
        lambda: api.approve_stage(project_id="other", lg_job_id=ref.lg_job_id,
                                  stage="smiles", approved_by="operator"),
        lambda: api.cancel_run(project_id="other", lg_job_id=ref.lg_job_id),
    ]
    for operation in operations:
        with pytest.raises(WebAPIError) as err:
            operation()
        assert err.value.code == "job_not_found"
    with pytest.raises(WebAPIError) as err:
        enqueue(api, ref, stage="selector")
    assert err.value.code == "stage_not_in_job_scope"
    assert fake_env.store.queue_items() == []
    assert fake_env.store.approvals_for_job(ref.lg_job_id) == []


@pytest.mark.parametrize("stages", [(), ("unknown",), ("cas", "smiles"),
                                    ("smiles", "smiles"), ("smiles", "suppliers")])
def test_invalid_stage_plans_are_refused(fake_env, stages):
    with pytest.raises(WebAPIError):
        run_ref(WebAPI(fake_env.services), stages=stages)
    assert fake_env.store.queue_items() == []


def test_path_identifiers_cannot_escape_workspace(fake_env):
    with pytest.raises(ValueError):
        run_ref(WebAPI(fake_env.services), project="../outside")


def test_pinned_item_must_match_the_run_and_stage(fake_env):
    api = WebAPI(fake_env.services)
    a, b = run_ref(api), run_ref(api, run="other")
    first = enqueue(api, a)
    with pytest.raises(WebAPIError) as err:
        api.stage_status(project_id=b.project_id, lg_job_id=b.lg_job_id,
                         stage="smiles", queue_item_id=first.queue_item_id)
    assert err.value.code == "queue_item_not_found"


def test_missing_queue_outcome_never_reuses_latest_success(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    enqueue(api, ref)
    process_one(fake_env.services, "worker")
    new = enqueue(api, ref, "retry")
    fake_env.store.complete_item(new.queue_item_id, "failed", "worker disappeared")
    state = view(api, ref, new)
    assert state.web_state == "failed" and state.error_code == "invalid_queue_outcome"


def test_claimed_item_is_preparing_until_process_pid_is_recorded(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    item = enqueue(api, ref)
    fake_env.store.claim("worker")
    assert view(api, ref, item).web_state == "preparing"
    fake_env.store.set_queue_pid(item.queue_item_id, 123456789)
    assert view(api, ref, item).web_state == "running"


@pytest.mark.parametrize("state,code,expected,cause", [
    ("blocked", "approval_required", "awaiting_confirmation", "approval_required"),
    ("blocked", "operator_opt_in_required", "awaiting_confirmation", "operator_opt_in"),
    ("blocked", "stage_budget_exhausted", "awaiting_confirmation", "stage8_budget"),
    ("blocked", "credentials_missing", "blocked", "config_missing"),
    ("blocked", "prerequisite_not_ready", "blocked", "dependency_not_met"),
    ("blocked", "scheduler_conflict", "blocked", "scheduler_conflict"),
    ("failed", "stage_timeout", "timed_out", None),
    ("failed", "queue_wait_timeout", "failed", None),
])
def test_web_mapping_keeps_nine_states_and_precise_error(state, code, expected, cause):
    assert web_state_from_outcome(state, code) == (expected, cause)


def test_approval_uses_lg_store_without_starting_work(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api, stages=("selector",))
    api.approve_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                      stage="selector", approved_by="local-operator")
    assert fake_env.store.is_approved(ref.lg_job_id, "selector")
    assert fake_env.store.queue_items() == [] and fake_env.log == []


def test_cancelled_run_replays_old_confirmation_but_refuses_new_work(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    first = enqueue(api, ref)
    api.cancel_stage_attempt(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                             stage="smiles", queue_item_id=first.queue_item_id)
    assert view(api, ref, first).web_state == "cancelled"
    assert enqueue(api, ref).queue_item_id == first.queue_item_id
    with pytest.raises(WebAPIError) as err:
        enqueue(api, ref, "new-request")
    assert err.value.code == "job_cancelled"


def test_stage_cancel_does_not_silently_cancel_a_multistage_run(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api, stages=("smiles", "cas"))
    item = enqueue(api, ref)
    with pytest.raises(WebAPIError) as err:
        api.cancel_stage_attempt(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                                 stage="smiles", queue_item_id=item.queue_item_id)
    assert err.value.code == "stage_cancel_not_supported"
    assert fake_env.store.get_job(ref.lg_job_id).state == "pending"
    assert view(api, ref, item).web_state == "queued"


def test_event_feed_is_ascending_replayable_and_project_scoped(fake_env):
    api = WebAPI(fake_env.services)
    ref = run_ref(api)
    other = run_ref(api, project="other")
    for i in range(205):
        fake_env.store.add_event(ref.lg_job_id, "example", {"i": i})
        if i % 20 == 0:
            fake_env.store.add_event(other.lg_job_id, "other", {})
    result, cursor = [], 0
    while batch := api.events_since(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                                    after_id=cursor, limit=17):
        result += batch
        cursor = batch[-1]["id"]
    assert len(result) == 206
    ids = [row["id"] for row in result]
    assert ids == sorted(set(ids))
    assert {row["job_id"] for row in result} == {ref.lg_job_id}
    assert api.events_since(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            after_id=cursor) == []
