"""Publication state machine as a matrix.

Ten review rounds kept finding the same class of bug from different angles, so the rules are
pinned here as a table instead of one scenario at a time:

    outcome = f(existing claim/state, incoming claim/state, cancelled)
"""
from __future__ import annotations

import pytest

from chemcompass.infrastructure.db import JobStore


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs.sqlite")


def _job(store, job_id="job-x"):
    store.create_job(job_id=job_id, project_id="p", run_id="r", work_dir=str(store.path),
                     request="t", spec={"stages": ["smiles"]}, spec_hash="h")
    return job_id


def _publish(store, job_id, *, claim_key, claim_seq, state, req_seq, gen=1):
    return store.record_request(job_id, "smiles", {"stage": "smiles", "state": state},
                                exec_key=claim_key, generation=gen, seq=claim_seq, req_seq=req_seq)


def _claim(store, job_id, key):
    record, verdict = store.claim_execution(exec_key=key, job_id=job_id, stage="smiles",
                                            work_dir=str(store.path), max_attempts=9)
    assert verdict == "run"
    return record


@pytest.mark.parametrize("first,incoming,cancelled,expected", [
    # existing success, old incoming
    ("succeeded", "succeeded", False, "succeeded"),
    ("succeeded", "failed", False, "succeeded"),
    ("succeeded", "running", False, "succeeded"),
    # existing success, old incoming, cancelled -> cancel wins even over the success
    ("succeeded", "succeeded", True, "cancelled"),
    ("succeeded", "failed", True, "cancelled"),
    ("succeeded", "blocked", True, "cancelled"),
    # existing failure, old incoming
    ("failed", "succeeded", False, "failed"),
    ("failed", "succeeded", True, "cancelled"),
    # existing running, older incoming success
    ("running", "succeeded", False, "running"),
    ("running", "succeeded", True, "cancelled"),
])
def test_an_older_claim_can_never_publish(store, first, incoming, cancelled, expected):
    job_id = _job(store)
    old = _claim(store, job_id, "exec-old")
    new = _claim(store, job_id, "exec-new")
    assert new.claim_seq > old.claim_seq

    _publish(store, job_id, claim_key="exec-new", claim_seq=new.claim_seq, state=first, req_seq=2)
    if cancelled:
        store.cancel_job(job_id)
    _publish(store, job_id, claim_key="exec-old", claim_seq=old.claim_seq, state=incoming, req_seq=1)

    assert store.request_result(job_id, "smiles")["state"] == expected


@pytest.mark.parametrize("existing,existing_req,incoming,incoming_req,cancelled,expected", [
    # a late observation of a finished run never rolls it back
    ("succeeded", 1, "running", 5, False, "succeeded"),
    ("failed", 1, "running", 5, False, "failed"),
    # two competing terminals are ordered by request revision
    ("failed", 3, "succeeded", 2, False, "failed"),     # older success loses (R11-01)
    ("succeeded", 3, "failed", 2, False, "succeeded"),  # older failure loses
    ("succeeded", 2, "failed", 3, False, "failed"),     # newer re-validation wins
    ("failed", 2, "succeeded", 3, False, "succeeded"),  # newer re-validation wins
    ("succeeded", 2, "succeeded", 2, False, "succeeded"),
    # cancellation overrides any ordering
    ("failed", 3, "succeeded", 2, True, "cancelled"),
    ("succeeded", 3, "failed", 2, True, "cancelled"),
    ("succeeded", 1, "running", 5, True, "cancelled"),
])
def test_same_claim_rules(store, existing, existing_req, incoming, incoming_req, cancelled, expected):
    job_id = _job(store)
    claim = _claim(store, job_id, "exec-same")
    _publish(store, job_id, claim_key="exec-same", claim_seq=claim.claim_seq, state=existing,
             req_seq=existing_req)
    if cancelled:
        store.cancel_job(job_id)
    _publish(store, job_id, claim_key="exec-same", claim_seq=claim.claim_seq, state=incoming,
             req_seq=incoming_req)

    assert store.request_result(job_id, "smiles")["state"] == expected


@pytest.mark.parametrize("state,cancelled,expected", [
    ("blocked", False, "blocked"),      # a new refusal publishes
    ("cancelled", False, "cancelled"),
    ("succeeded", True, "cancelled"),   # cancel outranks any incoming state
])
def test_preclaim_results_have_their_own_order(store, state, cancelled, expected):
    job_id = _job(store)
    claim = _claim(store, job_id, "exec-k")
    _publish(store, job_id, claim_key="exec-k", claim_seq=claim.claim_seq, state="succeeded", req_seq=1)
    if cancelled:
        store.cancel_job(job_id)

    store.record_request(job_id, "smiles", {"stage": "smiles", "state": state}, req_seq=5)

    assert store.request_result(job_id, "smiles")["state"] == expected
