"""Integration test against the untouched compute core and the mol100 sample.

Run with:  pytest -m integration -q
Skipped automatically when the release tree or the sample is absent.
"""
from __future__ import annotations

import pathlib

import pytest

from chemcompass.agent.planner import RulePlanner
from chemcompass.compute.release import ReleaseCompute, ReleaseConfig
from chemcompass.workflows.graph import submit_and_run

from release_support import SAMPLE, mol100_available

pytestmark = pytest.mark.integration


@pytest.mark.skipif(not mol100_available(), reason="mol100 sample or compute RDKit unavailable")
def test_stage1_extracts_and_validates_the_real_sample(tmp_path, monkeypatch):
    monkeypatch.setenv("CHEMCOMPASS_STAGE1_MANIFEST", str(SAMPLE / "source_manifest.json"))
    monkeypatch.setenv("CHEMCOMPASS_STAGE1_INPUT_ROOT", str(SAMPLE / "input"))

    from types import SimpleNamespace
    from chemcompass.application.jobs import JobService
    from chemcompass.infrastructure.db import JobStore

    store = JobStore(tmp_path / "jobs.sqlite")
    workspaces = tmp_path / "ws"

    def compute_for(workspace):
        return ReleaseCompute(ReleaseConfig.from_env(pathlib.Path(workspace)),
                              log_dir=pathlib.Path(workspace) / "logs")

    services = SimpleNamespace(store=store, jobs=JobService(store, compute_for),
                               workspace_for=lambda project, run: workspaces / project / run)

    result = submit_and_run(services, RulePlanner(), request="SDF to SMILES",
                            project_id="mol100", run_id="r1",
                            work_dir=str(workspaces / "mol100" / "r1"),
                            from_stage="smiles", to_stage="smiles")
    summary = result["state"]["summary"]
    assert summary["succeeded"] == ["smiles"]
    assert summary["stages"]["smiles"]["validation"]["ok"] is True

    csv = workspaces / "mol100" / "r1" / "01_smiles" / "all_smiles.csv"
    lines = csv.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "SMILES,sources"
    assert len(lines) == 101, "mol100 has 100 unique molecules"
