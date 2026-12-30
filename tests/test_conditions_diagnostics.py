"""Stage 5's four outcomes: missing config, unusable tooling, real compute failure, success.

The core refuses a missing tool BEFORE shelling out and names the variable; an unusable tool fails
inside the batch and leaves its reason in `logs/stage5-conditions.log`; a genuine compute failure
must keep its own verdict. The layer's job is to keep those three apart -- never to relabel a
configuration problem as a data failure, or the reverse.
"""

from __future__ import annotations

from pathlib import Path

from chemcompass.webapi import WebAPI, web_state_from_outcome
from chemcompass.worker import process_one

MISSING_PYTHON = (
    "Stage conditions cannot run: CHEMCOMPASS_ASKCOS_PYTHON is not configured "
    "(shipped placeholder 'askcos-env-python'): set it to the python binary of your ASKCOS "
    "environment"
)
MISSING_RECOMMENDER = (
    "Stage conditions cannot run: CHEMCOMPASS_ASKCOS_RECOMMENDER is not configured "
    "(shipped placeholder '<ASKCOS_RECOMMENDER>'): set it to the directory holding "
    "batch_add_conditions.py (the ASKCOS context recommender)"
)


def _ready(fake_env):
    fake_env.state.update({"smiles": "succeeded", "cas": "succeeded", "suppliers": "succeeded",
                           "askcos": "succeeded", "routes": "succeeded"})


def _run(fake_env, tail, *, log=None):
    _ready(fake_env)
    fake_env.behaviour["conditions"] = {"rc": 1, "ok": False, "tail": tail}
    api = WebAPI(fake_env.services)
    ref = api.submit_run(project_id="project", run_id="conditions-run", request="r",
                         stages=("conditions",))
    item = api.enqueue_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                             stage="conditions", request_id="r1")
    if log is not None:
        logs = Path(fake_env.services.workspace_for("project", "conditions-run")) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "stage5-conditions.log").write_text(log)
    result = process_one(fake_env.services, "w1")
    view = api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="conditions", queue_item_id=item.queue_item_id)
    return result, view


def test_a_missing_interpreter_is_a_config_pause_that_names_it(fake_env):
    result, view = _run(fake_env, MISSING_PYTHON)

    assert result["state"] == "blocked", result
    assert result["error_code"] == "config_missing", result
    assert view.web_state == "blocked"
    assert view.blocked_cause == "config_missing"
    assert "CHEMCOMPASS_ASKCOS_PYTHON" in (view.detail or "")
    assert view.detail and "is not configured" in view.detail


def test_a_missing_recommender_is_the_same_kind_of_pause(fake_env):
    result, view = _run(fake_env, MISSING_RECOMMENDER)

    assert result["state"] == "blocked", result
    assert result["error_code"] == "config_missing"
    assert "CHEMCOMPASS_ASKCOS_RECOMMENDER" in (view.detail or "")


def test_an_unusable_recommender_keeps_its_own_failure_and_diagnostic(fake_env):
    """The tool exists but cannot run: the batch exits non-zero, and the reason is in its log."""
    result, view = _run(
        fake_env, "Stage 5: 67 retryable targets; see /tmp/ws/logs/stage5-conditions.log",
        log="=== Stage 5 batch batch_0005 exit=127 ===\n")

    assert result["state"] == "failed", result
    assert result["error_code"] != "config_missing", result
    assert "exit=127" in (view.detail or ""), view.detail


def test_a_compute_failure_is_not_relabelled_as_configuration(fake_env):
    result, view = _run(fake_env, "Stage 5 ERROR: ValueError: no routes to condition")

    assert result["state"] == "failed", result
    assert result["error_code"] != "config_missing"
    assert "config" not in (view.detail or "").lower()


def test_the_config_cause_is_an_obstacle_not_a_confirmation():
    assert web_state_from_outcome("blocked", "config_missing") == ("blocked", "config_missing")


def test_a_recommender_that_cannot_load_is_diagnosed_from_its_own_message(fake_env):
    """A present-but-broken recommender directory: the batch says exactly which file is missing."""
    result, view = _run(
        fake_env, "Stage 5: 67 retryable targets; see /tmp/ws/logs/stage5-conditions.log",
        log=("=== Stage 5 batch batch_0005 exit=2 ===\n"
             "/opt/askcos/bin/python3: can't open file '/srv/rec/batch_add_conditions.py': "
             "[Errno 2] No such file or directory\n"))

    assert result["state"] == "failed", result
    assert "batch_add_conditions.py" in (view.detail or ""), view.detail


# --------------------------------------------------------------------------- paroutes config
PAROUTES_TEMPLATE = (
    "Stage paroutes did not complete: CHEMCOMPASS_PAROUTES_TEMPLATES is not configured "
    "(shipped placeholder '<DEBATE_AGENT_PACKAGE>/data/processed/paroutes/"
    "paroutes_template_types_proportional_fraction_top30.json'): set it to the PaRoutes Top-30 "
    "template library JSON"
)
PAROUTES_BIND = (
    "Stage paroutes did not complete: CHEMCOMPASS_BIND_ROOT is not configured "
    "(shipped placeholder '<HOST_SDF_DIR>'): set it to the directory holding "
    "<system>/{output.sdf,MetricsGFN2.xlsx} per host"
)


def _run_paroutes(fake_env, tail):
    fake_env.state.update({"smiles": "succeeded", "cas": "succeeded", "suppliers": "succeeded",
                           "askcos": "succeeded", "routes": "succeeded",
                           "conditions": "succeeded", "format": "succeeded"})
    fake_env.behaviour["paroutes"] = {"rc": 1, "ok": False, "tail": tail}
    api = WebAPI(fake_env.services)
    ref = api.submit_run(project_id="project", run_id="paroutes-run", request="r",
                         stages=("paroutes",))
    item = api.enqueue_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                             stage="paroutes", request_id="r1")
    result = process_one(fake_env.services, "w1")
    view = api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="paroutes", queue_item_id=item.queue_item_id)
    return result, view


def test_a_missing_template_is_a_config_pause_naming_it(fake_env):
    result, view = _run_paroutes(fake_env, PAROUTES_TEMPLATE)

    assert result["state"] == "blocked", result
    assert result["error_code"] == "config_missing"
    assert "CHEMCOMPASS_PAROUTES_TEMPLATES" in (view.detail or "")
    assert view.blocked_cause == "config_missing"


def test_a_missing_bind_root_is_the_same_kind_of_pause(fake_env):
    result, view = _run_paroutes(fake_env, PAROUTES_BIND)

    assert result["state"] == "blocked", result
    assert "CHEMCOMPASS_BIND_ROOT" in (view.detail or "")


def test_a_corrupt_template_keeps_the_cores_own_failure(fake_env):
    """A present-but-unparseable template is the core's failure, not a configuration pause."""
    result, view = _run_paroutes(
        fake_env, "Stage 7 ERROR: Expecting property name enclosed in double quotes: line 1 "
                  "column 2 (char 1)")

    assert result["state"] == "failed", result
    assert result["error_code"] != "config_missing"


def test_a_rejected_stage8_key_is_a_credential_pause(fake_env):
    """Stage 8 stops after the first 401 and says so; that is a pause, not a failed batch."""
    fake_env.state.update({"smiles": "succeeded", "cas": "succeeded", "suppliers": "succeeded",
                           "askcos": "succeeded", "routes": "succeeded",
                           "conditions": "succeeded", "format": "succeeded",
                           "paroutes": "succeeded"})
    fake_env.behaviour["selector"] = {
        "rc": 1, "ok": False,
        "tail": "Stage selector did not complete: the Stage 8 provider rejected the credentials "
                "(1 of 213 evaluations attempted)",
    }
    api = WebAPI(fake_env.services)
    ref = api.submit_run(project_id="project", run_id="sel", request="r", stages=("selector",))
    item = api.enqueue_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                             stage="selector", request_id="r1")
    # A paid stage needs a recorded approval; without one the worker refuses before spending.
    api.approve_stage(project_id=ref.project_id, lg_job_id=ref.lg_job_id, stage="selector",
                      approved_by="tester")

    result = process_one(fake_env.services, "w1")

    assert result["state"] == "blocked", result
    assert result["error_code"] == "config_missing", result
    view = api.stage_status(project_id=ref.project_id, lg_job_id=ref.lg_job_id,
                            stage="selector", queue_item_id=item.queue_item_id)
    assert "credentials" in (view.detail or "")
