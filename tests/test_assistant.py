from __future__ import annotations

from chemcompass.agent.assistant import ScriptedAssistant


def test_scripted_assistant_reports_only_validator_verdicts(fake_env):
    assistant = ScriptedAssistant(fake_env.service,
                                  lambda project, run: str(fake_env.tmp / "ws" / project / run))

    result = assistant.ask("check the structures", project_id="p", run_id="r",
                           from_stage="smiles", to_stage="cas")

    assert result["state"] == "succeeded"
    assert "smiles: validated" in result["answer"]
    assert "cas: validated" in result["answer"]
    assert result["status"]["result_summary"]["stages"]["smiles"]["state"] == "succeeded"


def test_scripted_assistant_stops_and_explains_a_validation_failure(fake_env):
    fake_env.behaviour["cas"] = {"rc": 0, "ok": False, "detail": "count mismatch"}
    assistant = ScriptedAssistant(fake_env.service,
                                  lambda project, run: str(fake_env.tmp / "ws" / project / run))

    result = assistant.ask("check the structures", project_id="p", run_id="r",
                           from_stage="smiles", to_stage="routes")

    assert result["state"] == "failed"
    assert "cas: failed (validation_failed:cas)" in result["answer"]
    assert "routes: validated" not in result["answer"]
    assert fake_env.log == ["smiles", "cas"], "no stage after a failed gate"
