"""The gate is the Observer's pass condition AND the orchestrator validator.

These tests pin the two authorities together: if either side drifts, a stage stops
advancing instead of silently passing on one opinion.
"""
from __future__ import annotations

import pathlib

import pytest

from chemcompass.application.controller import parse_auto_lines

from release_support import RELEASE, mol100_available


def test_validator_and_observer_disagreement_is_terminal(fake_env):
    fake_env.behaviour["smiles"] = {"rc": 0, "ok": True, "observer_ok": False,
                                    "observer_detail": "invalid: 0 rows"}
    job, _ = fake_env.service.submit(project_id="p", run_id="r", request="t",
                                     stages=("smiles",), work_dir=fake_env.tmp / "ws")

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "failed"
    assert outcome.error_code == "gate_disagreement:smiles"
    assert outcome.validation.ok is False
    assert fake_env.log == ["smiles"]


def test_both_gates_agreeing_is_the_only_success_path(fake_env):
    job, _ = fake_env.service.submit(project_id="p", run_id="r", request="t",
                                     stages=("smiles",), work_dir=fake_env.tmp / "ws")

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "succeeded"
    assert outcome.validation.validator == "validator+observer"


def test_stage_is_refused_while_an_auto_observer_is_alive(fake_env, monkeypatch):
    import chemcompass.application.controller as controller

    monkeypatch.setattr(controller, "probe_controllers",
                        lambda: (["4242 python3 pipeline_observer.py --auto"], []))
    job, _ = fake_env.service.submit(project_id="p", run_id="r", request="t",
                                     stages=("smiles",), work_dir=fake_env.tmp / "ws")

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "blocked"
    assert outcome.error_code == "scheduler_conflict"
    assert fake_env.log == [], "no compute may start while the Observer auto-advances"


def test_read_only_observer_does_not_block(fake_env, monkeypatch):
    import chemcompass.application.controller as controller

    monkeypatch.setattr(controller, "probe_controllers", lambda: ([], []))
    job, _ = fake_env.service.submit(project_id="p", run_id="r", request="t",
                                     stages=("smiles",), work_dir=fake_env.tmp / "ws")

    assert fake_env.service.run_stage(job, "smiles").state == "succeeded"


def test_auto_detection_parsing():
    listing = "\n".join([
        "101 python3 /x/code/shared/pipeline_observer.py --watch",
        "102 python3 /x/code/shared/pipeline_observer.py --auto",
        "103 sh -c cd /x && python3 pipeline_observer.py --auto",
        "104 /usr/bin/pgrep -af pipeline_observer.py",
        "105 python3 /x/code/shared/pipeline_observer.py --auto --from stage5-conditions",
    ])
    found = parse_auto_lines(listing)
    assert len(found) == 2
    assert found[0].startswith("102 ")
    assert "--from stage5-conditions" in found[1]


@pytest.mark.integration
@pytest.mark.skipif(not mol100_available(), reason="mol100 sample or compute RDKit unavailable")
def test_real_parity_on_the_mol100_workspace(tmp_path, monkeypatch):
    """For every stage: orchestrator validator and Observer check agree on real data."""
    from chemcompass.compute.release import ReleaseCompute, ReleaseConfig
    from chemcompass.domain.stages import STAGE_ORDER

    monkeypatch.setenv("CHEMCOMPASS_STAGE1_MANIFEST",
                       str(RELEASE / "examples/mol100/source_manifest.json"))
    monkeypatch.setenv("CHEMCOMPASS_STAGE1_INPUT_ROOT", str(RELEASE / "examples/mol100/input"))

    workspace = tmp_path / "ws"
    compute = ReleaseCompute(ReleaseConfig.from_env(workspace), log_dir=workspace / "logs")
    run = compute.run_stage("smiles")
    assert run.rc == 0

    disagreements = []
    for stage in STAGE_ORDER:
        validator = compute.validate_stage(stage)
        observer = compute.observer_gate(stage)
        if validator.ok != observer.ok:
            disagreements.append((stage, validator.ok, observer.ok,
                                  validator.detail, observer.detail))
    assert disagreements == [], "validator and Observer must agree on real artifacts"

    assert compute.gate("smiles").ok is True
    assert compute.gate("cas").ok is False


def test_relative_workspace_is_resolved_before_use(tmp_path, monkeypatch):
    """The compute subprocess runs with cwd=release root, so a relative workspace breaks it."""
    from chemcompass.compute.release import ReleaseConfig

    monkeypatch.chdir(tmp_path)
    config = ReleaseConfig.from_env("rel/ws")
    assert config.workspace.is_absolute()
    assert config.workspace == (tmp_path / "rel" / "ws").resolve()


def test_an_unavailable_probe_blocks_the_launch(fake_env, monkeypatch):
    """'I could not look' is not 'nobody is there'."""
    import chemcompass.application.controller as controller

    monkeypatch.setattr(controller, "probe_controllers",
                        lambda: ([], ["observer probe failed: TimeoutExpired"]))
    job, _ = fake_env.service.submit(project_id="p", run_id="r", request="t",
                                     stages=("smiles",), work_dir=fake_env.tmp / "ws")

    outcome = fake_env.service.run_stage(job, "smiles")

    assert outcome.state == "blocked"
    assert outcome.error_code == "scheduler_conflict"
    assert fake_env.log == []


def test_a_live_legacy_worker_lease_is_detected(tmp_path, monkeypatch):
    """The old Web worker is a thread inside uvicorn: only its lease can be seen."""
    import json
    import os
    import time

    import chemcompass.application.controller as controller

    lease = tmp_path / "legacy_worker.lease"
    lease.write_text(json.dumps({"pid": os.getpid(), "heartbeat": time.time()}))
    monkeypatch.setenv(controller.LEASE_ENV, str(lease))
    empty = type("Proc", (), {"stdout": ""})()
    monkeypatch.setattr(controller.subprocess, "run", lambda *a, **k: empty)

    found, errors = controller.probe_controllers()
    assert not errors
    assert any("legacy-web-worker" in line for line in found), found

    lease.write_text(json.dumps({"pid": os.getpid(), "heartbeat": time.time() - 10_000}))
    found, errors = controller.probe_controllers()
    assert found == [] and errors == [], "a stale lease is not a conflict"

    lease.write_text(json.dumps({"pid": 999_999_999, "heartbeat": time.time()}))
    assert controller.legacy_worker_lease(lease) == [], "a dead pid is not a conflict"
