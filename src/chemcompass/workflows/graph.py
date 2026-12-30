"""The LangGraph workflow: plan -> (approval) -> run -> deterministic gate -> ...

What the graph owns: order, branching, pause/resume, finite retries.
What it does **not** own: whether a stage succeeded. That answer comes from
``StageOutcome.validation``, produced by the release's own validator. A node that
returned "done" would be overruled by the gate.
"""
from __future__ import annotations

import json
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ..domain.stages import STAGE_ORDER, stage_spec
from .state import WorkflowState


def _current_stage(state: WorkflowState) -> str | None:
    stages = (state.get("plan") or {}).get("stages") or []
    cursor = state.get("cursor", 0)
    return stages[cursor] if 0 <= cursor < len(stages) else None


def build_graph(services, planner, *, auto_approve: bool = True,
                checkpointer=None, graph_retries: int = 1, dispatch: str = "inline",
                queue_timeout_s: int = 3600):
    store = services.store
    jobs = services.jobs

    # ---------------------------------------------------------------- nodes
    def plan_node(state: WorkflowState) -> dict:
        if state.get("plan"):
            # The plan may arrive pre-built (submit_and_run plans before creating the job so the
            # declared stages match what will run). Auto-approval still has to be recorded.
            if auto_approve:
                for stage in (state["plan"].get("stages") or []):
                    if stage_spec(stage).requires_approval and not store.is_approved(
                            state["job_id"], stage):
                        jobs.approve(state["job_id"], stage, "auto")
            return {}
        params = state.get("params") or {}
        plan = planner.plan(state["request"],
                            from_stage=params.get("from_stage", STAGE_ORDER[0]),
                            to_stage=params.get("to_stage", STAGE_ORDER[-1]),
                            systems=params.get("systems") or [])
        store.add_event(state["job_id"], "plan_built",
                        {"plan": plan.model_dump(), "auto_approve": auto_approve})
        if auto_approve:
            # auto_approve is an explicit, recorded decision -- not a skipped check. The service
            # refuses a paid stage without a row here, so every entry point sees the same rule.
            for stage in plan.stages:
                if stage_spec(stage).requires_approval:
                    jobs.approve(state["job_id"], stage, "auto")
        return {"plan": plan.model_dump(), "cursor": 0}

    def advance_node(state: WorkflowState) -> dict:
        return {"cursor": state.get("cursor", 0) + 1}

    def approve_node(state: WorkflowState) -> dict:
        stage = _current_stage(state)
        payload = {"kind": "stage_approval", "stage": stage, "job_id": state.get("job_id"),
                   "reason": "stage %r spends model budget; approve to continue" % stage}
        store.add_event(state["job_id"], "approval_requested", payload)
        decision = interrupt(payload)
        approved = bool(decision.get("approved")) if isinstance(decision, dict) else bool(decision)
        if approved:
            jobs.approve(state["job_id"], stage, "user")
        store.add_event(state["job_id"], "approval_decided", {"stage": stage, "approved": approved})
        approvals = dict(state.get("approvals") or {})
        approvals[stage] = approved
        return {"approvals": approvals, "pending_approval": None if approved else stage}

    def run_node(state: WorkflowState) -> dict:
        stage = _current_stage(state)
        job = store.get_job(state["job_id"])
        if job is None:
            raise KeyError("job disappeared: %s" % state.get("job_id"))
        if dispatch == "queue":
            # Plan section 7.2: the workflow submits, a separate worker executes, the
            # workflow reads the result back and the gate decides. No model call waits here.
            jobs.enqueue_stage(job, stage, priority=100 + state.get("cursor", 0))
            outcome = jobs.wait_for_item(job.job_id, stage, timeout_s=queue_timeout_s)
        else:
            outcome = jobs.run_stage(job, stage)
        outcomes = dict(state.get("stage_outcomes") or {})
        outcomes[stage] = outcome.model_dump(mode="json")
        return {"stage_outcomes": outcomes}

    def bump_retry_node(state: WorkflowState) -> dict:
        stage = _current_stage(state)
        retries = dict(state.get("retries") or {})
        retries[stage] = retries.get(stage, 0) + 1
        store.add_event(state["job_id"], "stage_retry", {"stage": stage, "graph_retry": retries[stage]})
        return {"retries": retries}

    def report_node(state: WorkflowState) -> dict:
        outcomes = state.get("stage_outcomes") or {}
        stages = (state.get("plan") or {}).get("stages") or []
        succeeded = [s for s in stages if (outcomes.get(s) or {}).get("state") == "succeeded"]
        failed = [s for s in stages if (outcomes.get(s) or {}).get("state") == "failed"]
        blocked = [s for s in stages if (outcomes.get(s) or {}).get("state") == "blocked"]
        cancelled = [s for s in stages if (outcomes.get(s) or {}).get("state") == "cancelled"]
        pending = [s for s in stages if s not in outcomes]
        artifacts = [a for o in outcomes.values() for a in (o.get("artifacts") or [])]
        summary = {
            "job_id": state.get("job_id"),
            "plan": state.get("plan"),
            "succeeded": succeeded,
            "failed_or_blocked": failed + blocked,
            "blocked": blocked,
            "cancelled": cancelled,
            "not_run": pending,
            "artifacts": [{"stage": a.get("stage"), "path": a.get("path"), "kind": a.get("kind"),
                           "n_files": a.get("n_files")} for a in artifacts],
            "stages": {s: {"state": (outcomes.get(s) or {}).get("state"),
                           "cached": (outcomes.get(s) or {}).get("cached"),
                           "attempts": (outcomes.get(s) or {}).get("attempts"),
                           "validation": (outcomes.get(s) or {}).get("validation"),
                           "error_code": (outcomes.get(s) or {}).get("error_code")} for s in stages},
        }
        if cancelled:
            # Cancelled outranks everything: a job the operator stopped must never be reported
            # as pending or succeeded (review F07, 2026-12-03).
            summary["error"] = {"stage": cancelled[0], "error_code": "cancelled",
                                "detail": "job cancelled"}
            state_name = "cancelled"
        elif failed:
            first = outcomes.get(failed[0]) or {}
            summary["error"] = {"stage": failed[0], "error_code": first.get("error_code"),
                                "detail": first.get("detail")}
            state_name = "failed"
        elif blocked:
            first = outcomes.get(blocked[0]) or {}
            summary["error"] = {"stage": blocked[0], "error_code": first.get("error_code"),
                                "detail": first.get("detail")}
            state_name = "blocked"
        elif pending:
            state_name = "pending" if not succeeded else "running"
        elif succeeded:
            state_name = "succeeded"
        else:
            state_name = "pending"
        # The store re-derives the state from the committed request views in one transaction;
        # this node passed a value computed from its own copy (review R12-01).
        state_name = store.refresh_job_state(state["job_id"])
        store.add_event(state["job_id"], "job_reported", {"state": state_name,
                                                          "succeeded": succeeded, "failed": failed})
        return {"summary": summary, "error": summary.get("error"),
                "result_state": state_name}

    # ------------------------------------------------------------- routing
    def route_next(state: WorkflowState) -> str:
        stage = _current_stage(state)
        if stage is None:
            return "report"
        approvals = state.get("approvals") or {}
        if auto_approve or approvals.get(stage) is True or not stage_spec(stage).requires_approval:
            return "run"
        if stage in approvals and not approvals[stage]:
            return "report"
        return "approve"

    def after_approve(state: WorkflowState) -> str:
        stage = _current_stage(state)
        return "run" if (state.get("approvals") or {}).get(stage) else "report"

    def after_run(state: WorkflowState) -> str:
        stage = _current_stage(state)
        outcome = (state.get("stage_outcomes") or {}).get(stage) or {}
        if outcome.get("state") == "succeeded":
            return "advance"
        transient = outcome.get("error_category") == "transient"
        spent = (state.get("retries") or {}).get(stage, 0)
        if transient and spent < graph_retries and outcome.get("error_code") != "retry_budget_exhausted":
            return "retry"
        return "stop"

    # --------------------------------------------------------------- graph
    graph = StateGraph(WorkflowState)
    graph.add_node("plan", plan_node)
    graph.add_node("advance", advance_node)
    graph.add_node("approve", approve_node)
    graph.add_node("run", run_node)
    graph.add_node("retry", bump_retry_node)
    graph.add_node("report", report_node)

    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", route_next, {"run": "run", "approve": "approve", "report": "report"})
    graph.add_conditional_edges("approve", after_approve, {"run": "run", "report": "report"})
    graph.add_conditional_edges("run", after_run, {"advance": "advance", "retry": "retry", "stop": "report"})
    graph.add_edge("retry", "run")
    graph.add_conditional_edges("advance", route_next, {"run": "run", "approve": "approve", "report": "report"})
    graph.add_edge("report", END)

    return graph.compile(checkpointer=checkpointer)


# ------------------------------------------------------------------ entry points
def submit_and_run(services, planner, *, request: str, project_id: str, run_id: str,
                   work_dir: str, from_stage: str = STAGE_ORDER[0],
                   to_stage: str = STAGE_ORDER[-1], params: dict | None = None,
                   auto_approve: bool = True, checkpointer=None,
                   thread_id: str | None = None, dispatch: str = "inline",
                   queue_timeout_s: int = 3600) -> dict[str, Any]:
    from ..domain.stages import stages_between

    allowed = stages_between(from_stage, to_stage)
    # Plan BEFORE creating the job: the job's declared stage list is the obligation set, and a
    # legitimate narrowing (e.g. "suppliers only") must shrink it. Declaring the whole allowed
    # range left the unselected stages pending forever (review R13-02, 2026-12-07).
    plan = planner.plan(request, from_stage=from_stage, to_stage=to_stage,
                        systems=(params or {}).get("systems") or [])
    planned = tuple(plan.stages) or allowed
    all_params = {"from_stage": from_stage, "to_stage": to_stage,
                  "allowed_stages": list(allowed),
                  "dispatch": dispatch, "queue_timeout_s": queue_timeout_s, **(params or {})}
    job, created = services.jobs.submit(project_id=project_id, run_id=run_id, request=request,
                                        stages=planned, work_dir=work_dir, params=all_params)
    initial: WorkflowState = {
        "job_id": job.job_id, "project_id": project_id, "run_id": run_id,
        "request": request, "work_dir": work_dir, "params": all_params,
        "plan": plan.model_dump(), "cursor": 0,
        "stage_outcomes": {}, "retries": {}, "approvals": {},
        "pending_approval": None, "error": None, "summary": None,
    }
    graph = build_graph(services, planner, auto_approve=auto_approve, checkpointer=checkpointer,
                        dispatch=dispatch, queue_timeout_s=queue_timeout_s)
    config = {"configurable": {"thread_id": thread_id or job.job_id}, "recursion_limit": 100}
    result = graph.invoke(initial, config)
    return {"job_created": created, "job_id": job.job_id, "thread_id": thread_id or job.job_id,
            "interrupted": "__interrupt__" in result, "state": _jsonable(result)}


class ResumeError(RuntimeError):
    """The workflow cannot be resumed safely (unknown job or missing configuration)."""


def resume(services, planner, *, thread_id: str, decision: dict, auto_approve: bool = False,
           checkpointer=None, dispatch: str | None = None,
           queue_timeout_s: int | None = None) -> dict[str, Any]:
    """Resume a paused workflow with the configuration it was created with.

    Rebuilding the graph with defaults silently switched a queue-dispatched job to inline
    execution, so the resumed process ran the long compute itself (review F08, 2026-12-03).
    """
    config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 100}
    # The job id is in the checkpoint, not necessarily in the thread id: a caller may resume a
    # named conversation. Reading it from the state is what keeps the stored execution mode
    # (review R2-04).
    job_id = thread_id
    if checkpointer is not None:
        probe = build_graph(services, planner, auto_approve=auto_approve, checkpointer=checkpointer)
        try:
            snapshot = probe.get_state(config)
            values = dict(getattr(snapshot, "values", None) or {})
        except Exception:                             # noqa: BLE001 - unknown thread, handled below
            values = {}
        job_id = values.get("job_id") or thread_id
    job = services.store.get_job(job_id)
    if job is None:
        raise ResumeError("no job state for thread %r (job %r); refusing to resume" % (thread_id, job_id))
    params = job.spec.get("params") or {}
    dispatch = dispatch or params.get("dispatch") or "inline"
    queue_timeout_s = queue_timeout_s or int(params.get("queue_timeout_s") or 3600)
    if job and params.get("dispatch") and dispatch != params.get("dispatch"):
        services.store.add_event(thread_id, "resume_dispatch_override",
                                 {"stored": params.get("dispatch"), "used": dispatch})
    graph = build_graph(services, planner, auto_approve=auto_approve, checkpointer=checkpointer,
                        dispatch=dispatch, queue_timeout_s=queue_timeout_s)
    # A checkpoint can carry the previous run's terminal result (e.g. result_state="failed" after
    # an upstream failure was fixed). Interrupting at an approval would then return "failed" while
    # every upstream stage is succeeded (live mol100 retest, 2026-12-07).
    graph.update_state(config, {"result_state": None, "summary": None, "error": None})
    result = graph.invoke(Command(resume=decision), config)
    return {"thread_id": thread_id, "interrupted": "__interrupt__" in result, "state": _jsonable(result)}


def _jsonable(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return value
