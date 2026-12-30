"""LangGraph state.

Deliberately small and JSON-serialisable: the checkpoint is a resume point, not a
data store. Artifacts live on disk and are referenced by id; verdicts live in the job
store and are referenced by stage name.
"""
from __future__ import annotations

from typing import Any, TypedDict


class WorkflowState(TypedDict, total=False):
    job_id: str
    project_id: str
    run_id: str
    request: str
    work_dir: str
    params: dict[str, Any]

    plan: dict[str, Any]          # {"stages": [...], "intent": ..., "source": "rule|llm"}
    cursor: int                   # index into plan["stages"]
    current: str | None

    stage_outcomes: dict[str, dict[str, Any]]
    retries: dict[str, int]
    approvals: dict[str, bool]

    pending_approval: str | None  # set when the graph paused before a paid stage
    error: dict[str, Any] | None
    summary: dict[str, Any] | None
    result_state: str
