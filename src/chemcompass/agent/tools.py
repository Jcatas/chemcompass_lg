"""LangChain tools -- thin, structured wrappers over the job service.

Rules these tools keep (plan section 6.1):

* structured arguments, structured results (``ToolResult``), never a shell string;
* resources are addressed by ``project_id`` / ``job_id`` / ``artifact_id``;
* a tool never reports success on its own -- ``validation`` in the result is the
  release validator's verdict.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from ..application.jobs import JobService
from ..domain.stages import STAGE_ORDER


class RunStageArgs(BaseModel):
    job_id: str = Field(description="Job returned by submit_pipeline")
    stage: str = Field(description="One of: %s" % ", ".join(STAGE_ORDER))


class JobIdArgs(BaseModel):
    job_id: str = Field(description="Job id, e.g. job-1a2b3c4d5e6f")


class SubmitArgs(BaseModel):
    project_id: str
    request: str
    run_id: str = Field(default="run-1", description="Reference run / batch identifier")
    stages: list[str] = Field(default_factory=list, description="Empty = the whole pipeline")


def build_tools(service: JobService,
                workspace_for: Callable[[str, str], str]) -> list[StructuredTool]:
    """``workspace_for(project_id, run_id)`` -- two arguments, always.

    The one-argument form collapsed every project into ``default/<run>``, so two projects with
    the same run id shared inputs, artifacts and locks (review F03, 2026-12-03). A callback
    that ignores the project cannot type-check against this signature, which is the point.
    """
    def _run_stage(job_id: str, stage: str) -> str:
        job = service.store.get_job(job_id)
        if job is None:
            return json.dumps({"job_id": job_id, "state": "failed", "error_code": "unknown_job"})
        outcome = service.run_stage(job, stage)
        return outcome.model_dump_json()

    def _status(job_id: str) -> str:
        return service.status(job_id).model_dump_json()

    def _submit(project_id: str, request: str, run_id: str = "run-1",
                stages: list[str] | None = None) -> str:
        chosen = tuple(stages or STAGE_ORDER)
        job, created = service.submit(project_id=project_id, run_id=run_id, request=request,
                                      stages=chosen, work_dir=workspace_for(project_id, run_id))
        return json.dumps({"job_id": job.job_id, "state": job.state, "created": created})

    return [
        StructuredTool.from_function(
            func=_submit, name="submit_pipeline",
            description="Register a ChemCompass job for a project/run. Returns a job_id. "
                        "Does not run anything.",
            args_schema=SubmitArgs),
        StructuredTool.from_function(
            func=_run_stage, name="run_pipeline_stage",
            description="Run ONE stage of a job through the compute core and return the "
                        "deterministic validator's verdict plus artifact ids.",
            args_schema=RunStageArgs),
        StructuredTool.from_function(
            func=_status, name="job_status",
            description="Read a job's stage states, attempts, artifacts and last validation.",
            args_schema=JobIdArgs),
    ]
