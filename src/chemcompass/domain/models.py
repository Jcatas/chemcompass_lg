"""Domain types shared by the compute adapter, the job service and the graph.

The state vocabulary is the release's own (``chemcompass.job_status/1``): six states,
no synonyms. Keeping one vocabulary is what lets a web UI, a CLI and a LangGraph
checkpoint describe the same job without translation tables.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

JOB_STATES = ("pending", "running", "succeeded", "failed", "blocked", "cancelled")
TERMINAL_STATES = ("succeeded", "failed", "cancelled")


class ErrorCategory(str, Enum):
    """Why a stage did not succeed. Drives retry policy in the graph.

    Only ``TRANSIENT`` is retried. ``VALIDATION_FAILED`` is never "fixed" by relaxing
    the validator -- that is a data-integrity signal, not an infrastructure hiccup.
    """
    INPUT_ERROR = "input_error"
    DEPENDENCY_MISSING = "dependency_missing"
    TRANSIENT = "transient"
    COMPUTE_FAILED = "compute_failed"
    VALIDATION_FAILED = "validation_failed"
    BUDGET_BLOCKED = "budget_blocked"
    OPERATOR_OPT_IN = "operator_opt_in"
    #: A site refused us (or a budget is spent) and the release refuses to retry by itself.
    #: An operator has to decide -- printed recovery commands, not a data failure.
    OPERATOR_ACTION = "operator_action"
    CANCELLED = "cancelled"
    INTERNAL = "internal"


class ArtifactRef(BaseModel):
    artifact_id: str
    stage: str
    path: str
    exists: bool = True
    kind: Literal["file", "dir", "unknown"] = "unknown"
    n_files: int | None = None
    bytes: int | None = None


class ValidationReport(BaseModel):
    """Deterministic verdict. Produced by the release's own stage validator."""
    stage: str
    ok: bool
    detail: str | None = None
    validator: str = "chemcompass.stage_check"
    checked_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class StageOutcome(BaseModel):
    stage: str
    state: Literal["succeeded", "failed", "blocked", "cancelled", "pending", "running"]
    cached: bool = False
    attempts: int = 0
    rc: int | None = None
    core_version: str | None = None
    duration_s: float | None = None
    log_path: str | None = None
    validation: ValidationReport | None = None
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    error_code: str | None = None
    error_category: ErrorCategory | None = None
    detail: str | None = None
    #: which computation this verdict belongs to: ``(exec_key, generation)``. The generation is
    #: the execution's attempt counter, so a new claim is a new generation.
    exec_key: str | None = None
    generation: int | None = None


class ToolResult(BaseModel):
    """The single return shape of every business tool (plan section 6.1)."""
    job_id: str
    state: Literal["pending", "running", "succeeded", "failed", "blocked", "cancelled"]
    result_summary: dict[str, Any] | None = None
    artifact_ids: list[str] = Field(default_factory=list)
    validation: ValidationReport | None = None
    error_code: str | None = None


@dataclass
class JobRecord:
    job_id: str
    project_id: str
    run_id: str
    work_dir: str
    request: str
    spec: dict[str, Any]
    state: str
    created_at: str
    updated_at: str
    error_code: str | None = None


@dataclass
class ExecutionRecord:
    exec_key: str
    job_id: str
    stage: str
    work_dir: str
    state: str
    attempts: int
    rc: int | None
    started_at: str
    finished_at: str | None
    latency_s: float | None
    log_path: str | None
    outcome: dict[str, Any] = field(default_factory=dict)
    pid: int | None = None
    owner: str | None = None
    attempt_id: str | None = None
    claim_seq: int | None = None
