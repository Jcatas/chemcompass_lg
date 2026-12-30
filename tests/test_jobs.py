from __future__ import annotations

from chemcompass.domain.models import ErrorCategory


def _job(env, stages=("smiles",), work_dir=None):
    job, created = env.service.submit(project_id="p", run_id="r", request="test",
                                      stages=stages, work_dir=work_dir or env.tmp / "ws")
    assert created is True
    return job


def test_second_run_of_the_same_stage_is_cached(fake_env):
    job = _job(fake_env, ("smiles",))
    first = fake_env.service.run_stage(job, "smiles")
    second = fake_env.service.run_stage(job, "smiles")

    assert first.state == "succeeded" and first.cached is False
    assert second.state == "succeeded" and second.cached is True
    assert fake_env.log == ["smiles"], "compute must run exactly once"


def test_cache_verdict_survives_a_new_service_instance(fake_env):
    job = _job(fake_env, ("smiles",))
    fake_env.service.run_stage(job, "smiles")

    from chemcompass.application.jobs import JobService
    other = JobService(fake_env.store, fake_env.services.compute_for, max_attempts=2)
    outcome = other.run_stage(job, "smiles")

    assert outcome.cached is True
    assert fake_env.log == ["smiles"]


def test_validator_disagreement_is_never_relaxed(fake_env):
    fake_env.behaviour["smiles"] = {"rc": 0, "ok": False, "detail": "missing_output"}
    job = _job(fake_env, ("smiles",))

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "failed"
    assert outcome.error_category is ErrorCategory.VALIDATION_FAILED
    assert outcome.error_code == "validation_failed:smiles"
    assert outcome.validation.ok is False


def test_retry_budget_is_enforced(fake_env):
    fake_env.behaviour["smiles"] = {"rc": 0, "ok": False, "detail": "missing_output"}
    job = _job(fake_env, ("smiles",))

    attempts = [fake_env.service.run_stage(job, "smiles") for _ in range(3)]

    assert [a.attempts for a in attempts] == [1, 2, 2], "attempts count real executions"
    assert attempts[2].error_code == "retry_budget_exhausted"
    assert fake_env.log == ["smiles", "smiles"], "third call must not reach the compute"


def test_missing_prerequisite_blocks_without_running(fake_env):
    job = _job(fake_env, ("cas",))

    outcome = fake_env.service.run_stage(job, "cas")

    assert outcome.state == "blocked"
    assert outcome.error_code == "prerequisite_not_ready"
    assert fake_env.log == []


def test_network_failure_is_classified_transient(fake_env):
    fake_env.behaviour["smiles"] = {"rc": 1, "tail": "Connection reset by peer"}
    job = _job(fake_env, ("smiles",))

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.error_category is ErrorCategory.TRANSIENT


def test_unreachable_service_is_a_dependency_problem(fake_env):
    fake_env.behaviour["smiles"] = {"rc": 1, "tail": "Connection refused to localhost:9100"}
    job = _job(fake_env, ("smiles",))

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.error_category is ErrorCategory.DEPENDENCY_MISSING
    assert outcome.state == "blocked"
    assert outcome.error_code == "dependency_unreachable"


def test_changed_upstream_data_invalidates_the_cache(fake_env):
    import pathlib

    from chemcompass.application.jobs import JobService

    job = _job(fake_env, ("smiles", "cas"))
    fake_env.service.run_stage(job, "smiles")
    fake_env.service.run_stage(job, "cas")
    assert fake_env.log == ["smiles", "cas"]

    # the upstream artifact set changes -> a new execution key for the downstream stage
    extra = pathlib.Path(fake_env.tmp / "new.dat")
    extra.write_text("more data", encoding="utf-8")
    fake_env.behaviour.setdefault("smiles", {})["artifacts"] = [str(extra)]

    fresh = JobService(fake_env.store, fake_env.services.compute_for, max_attempts=2)
    outcome = fresh.run_stage(job, "cas")

    assert outcome.cached is False
    assert fake_env.log == ["smiles", "cas", "cas"]


def test_blocked_stage_is_recorded_but_spends_no_attempt(fake_env):
    job = _job(fake_env, ("cas",))

    fake_env.service.run_stage(job, "cas")
    status = fake_env.service.status(job.job_id)

    assert status.state == "blocked"
    assert status.result_summary["stages"]["cas"]["state"] == "blocked"
    assert status.error_code == "prerequisite_not_ready"
    assert fake_env.store.executions_for_job(job.job_id) == [], "a block is not an execution"


def test_cache_hit_refreshes_the_artifact_index(fake_env):
    from chemcompass.domain.models import ArtifactRef

    job = _job(fake_env, ("smiles",))
    fake_env.service.run_stage(job, "smiles")

    calls = []

    def compute_for(workspace):
        compute = fake_env.services.compute_for(workspace)
        compute.artifacts = lambda stage: calls.append(stage) or [
            ArtifactRef(artifact_id="a1", stage=stage, path=str(fake_env.tmp / "01_smiles"), kind="dir")]
        return compute

    from chemcompass.application.jobs import JobService
    outcome = JobService(fake_env.store, compute_for, max_attempts=2).run_stage(job, "smiles")

    assert outcome.cached is True
    assert calls == ["smiles"]
    assert [a.artifact_id for a in outcome.artifacts] == ["a1"]
    assert fake_env.service.status(job.job_id).artifact_ids == ["a1"]


def test_operator_opt_in_is_a_block_not_a_failure(fake_env):
    fake_env.behaviour["smiles"] = {
        "rc": 0, "ok": False,
        "tail": "Stage suppliers did not complete: fallback scans await the operator opt-in "
                "(CHEMCOMPASS_START_SUPPLIER_FALLBACK=1)"}
    job = _job(fake_env, ("smiles",))

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "blocked"
    assert outcome.error_category is ErrorCategory.OPERATOR_OPT_IN
    assert outcome.error_code == "operator_opt_in_required"


def test_job_state_uses_the_latest_verdict_per_stage(fake_env):
    job = _job(fake_env, ("smiles",))
    fake_env.behaviour["smiles"] = {"rc": 1, "tail": "Connection reset by peer"}
    assert fake_env.service.run_stage(job, "smiles").state == "failed"

    fake_env.behaviour["smiles"] = {"rc": 0, "ok": False,
                                    "tail": "fallback scans await the operator opt-in"}
    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "blocked"
    assert fake_env.store.get_job(job.job_id).state == "blocked"


def test_blocked_runs_do_not_spend_the_failure_budget(fake_env):
    """Opt-in / running-scan pauses must stay re-runnable."""
    fake_env.behaviour["smiles"] = {"rc": 0, "ok": False,
                                    "tail": "the lookchem fallback scan is running in the background"}
    job = _job(fake_env, ("smiles",))

    for _ in range(3):
        assert fake_env.service.run_stage(job, "smiles").state == "blocked"

    fake_env.behaviour["smiles"] = {"rc": 0, "ok": True}
    outcome = fake_env.service.run_stage(job, "smiles")
    assert outcome.state == "succeeded"
    assert outcome.error_code is None


def test_running_fallback_scan_has_its_own_code(fake_env):
    fake_env.behaviour["smiles"] = {"rc": 0, "ok": False,
                                    "tail": "the lookchem fallback scan is running in the background"}
    job = _job(fake_env, ("smiles",))
    outcome = fake_env.service.run_stage(job, "smiles")
    assert outcome.error_code == "fallback_scan_running"
    assert outcome.state == "blocked"


def test_configuration_placeholder_is_its_own_code(fake_env):
    fake_env.behaviour["smiles"] = {
        "rc": 1, "ok": False,
        "tail": "CHEMCOMPASS_BIND_ROOT is not configured (shipped placeholder '<HOST_SDF_DIR>')"}
    job = _job(fake_env, ("smiles",))

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "blocked"
    assert outcome.error_code == "config_missing"


def test_call_cap_is_a_budget_pause_not_a_failure(fake_env):
    fake_env.behaviour["smiles"] = {
        "rc": 1, "ok": False,
        "tail": "call budget reached (6 of 6 model calls); 207 evaluation(s) remain — "
                "raise CHEMCOMPASS_STAGE8_MAX_CALLS and re-run to continue"}
    job = _job(fake_env, ("smiles",))

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "blocked"
    assert outcome.error_code == "stage_budget_exhausted"
    assert outcome.error_category is ErrorCategory.BUDGET_BLOCKED
