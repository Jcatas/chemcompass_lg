"""The conversational entry point.

Two modes, one contract:

* model configured  -> a real LangChain tool-calling agent (``create_agent``) whose
  only tools are the three structured business tools;
* no model          -> ``ScriptedAssistant``, which executes the same tool sequence
  deterministically. The pipeline is fully usable without a paid key, and the
  regression suite can assert behaviour without mocking a model.

Both modes answer from ``ToolResult``/``validation`` only. The system prompt forbids
claiming a stage succeeded: the validator's boolean is the only allowed evidence.
"""
from __future__ import annotations

from typing import Any

from ..application.jobs import JobService
from ..domain.stages import stage_spec, stages_between
from .tools import build_tools

SYSTEM_PROMPT = """You are the ChemCompass pipeline assistant.

You help a chemist go from molecules to a ranked, evidence-backed route shortlist.

Hard rules:
1. A stage succeeded only if run_pipeline_stage returned validation.ok == true.
   Never describe a stage as done from logs, file counts or your own expectation.
2. Never invent CAS numbers, suppliers, prices, routes or scores. If a tool result
   does not contain a value, say it is unknown and name the stage that would produce it.
3. Call submit_pipeline before run_pipeline_stage; pass the returned job_id through.
4. Run stages in pipeline order, one call per stage, and stop at the first failed or
   blocked stage. Explain the error_code instead of retrying blindly.
5. Report artifacts by path from the tool result. Do not paste large payloads.
"""


class ScriptedAssistant:
    """Deterministic fallback: same tools, no model."""

    mode = "scripted"

    def __init__(self, service: JobService, workspace_for):
        self.service = service
        self.workspace_for = workspace_for

    def ask(self, request: str, *, project_id: str, run_id: str = "run-1",
            from_stage: str = "smiles", to_stage: str = "selector") -> dict[str, Any]:
        stages = stages_between(from_stage, to_stage)
        job, created = self.service.submit(project_id=project_id, run_id=run_id, request=request,
                                           stages=stages, work_dir=self.workspace_for(project_id, run_id),
                                           params={"from_stage": from_stage, "to_stage": to_stage})
        lines: list[str] = ["Job %s (%s)." % (job.job_id, "new" if created else "attached")]
        for stage in stages:
            outcome = self.service.run_stage(job, stage)
            if outcome.state == "succeeded" and outcome.validation and outcome.validation.ok:
                cached = " (cached)" if outcome.cached else ""
                paths = ", ".join(a.path for a in outcome.artifacts) or "no indexed artifact"
                lines.append("%s: validated%s -> %s" % (stage, cached, paths))
                continue
            lines.append("%s: %s (%s) %s" % (stage, outcome.state, outcome.error_code,
                                             outcome.detail or ""))
            if outcome.error_code == "approval_required":
                lines.append("Approve with: python -m chemcompass.cli approve --job-id %s --stage %s"
                             % (job.job_id, stage))
                lines.append("Then re-run this request (same --run-id) to continue; finished "
                             "stages are reused from the cache.")
            break
        status = self.service.status(job.job_id)
        return {"job_id": job.job_id, "state": status.state,
                "answer": "\n".join(lines), "status": status.model_dump(mode="json")}


class LangChainAssistant:
    """Model-backed agent; identical tool surface."""

    mode = "langchain"

    def __init__(self, agent, service: JobService):
        self.agent = agent
        self.service = service

    def ask(self, request: str, *, project_id: str, run_id: str = "run-1", **kwargs) -> dict[str, Any]:
        prompt = ("Project %s, run %s. Stages must stay inside %s..%s.\nRequest: %s"
                  % (project_id, run_id, kwargs.get("from_stage", "smiles"),
                     kwargs.get("to_stage", "selector"), request))
        result = self.agent.invoke({"messages": [{"role": "user", "content": prompt}]})
        messages = result.get("messages", [])
        answer = ""
        for message in reversed(messages):
            content = getattr(message, "content", None)
            if content:
                answer = content if isinstance(content, str) else str(content)
                break
        return {"answer": answer, "raw_messages": len(messages)}


def build_assistant(services, model=None):
    model = model if model is not None else _default_model(services)
    tools = build_tools(services.jobs,
                        lambda project, run: str(services.workspace_for(project, run)))
    if model is None:
        return ScriptedAssistant(services.jobs, lambda p, r: services.workspace_for(p, r))
    from langchain.agents import create_agent

    agent = create_agent(model=model, tools=tools, system_prompt=SYSTEM_PROMPT)
    return LangChainAssistant(agent, services.jobs)


def _default_model(services):
    from ..integrations.model import build_chat_model
    from ..integrations.provider import ProviderStore
    ref = getattr(services, 'model_api_ref', None)
    if ref is None:
        return None
    return build_chat_model(ProviderStore(services.runtime).load(ref))
