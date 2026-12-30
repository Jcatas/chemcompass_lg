from __future__ import annotations

import json

from chemcompass.agent.tools import build_tools


def test_tools_are_structured_and_never_claim_success_by_themselves(fake_env):
    tools = {t.name: t for t in build_tools(
        fake_env.service, lambda project, run: str(fake_env.tmp / "ws" / project / run))}
    assert set(tools) == {"submit_pipeline", "run_pipeline_stage", "job_status"}

    submitted = json.loads(tools["submit_pipeline"].invoke(
        {"project_id": "p", "request": "check structures", "run_id": "r", "stages": ["smiles"]}))
    assert submitted["created"] is True

    outcome = json.loads(tools["run_pipeline_stage"].invoke(
        {"job_id": submitted["job_id"], "stage": "smiles"}))
    assert outcome["state"] == "succeeded"
    assert outcome["validation"]["ok"] is True

    status = json.loads(tools["job_status"].invoke({"job_id": submitted["job_id"]}))
    assert status["result_summary"]["stages"]["smiles"]["state"] == "succeeded"
