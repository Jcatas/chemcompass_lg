"""CLI for the agent layer -- the migration's reference entry point.

    python -m chemcompass.cli plan   --request "..."
    python -m chemcompass.cli run    --request "..." --project p1 --run-id r1
    python -m chemcompass.cli status --job-id job-xxxx
    python -m chemcompass.cli resume --thread-id job-xxxx --approve
    python -m chemcompass.cli validate --stage smiles --work-dir /tmp/ws
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .agent.assistant import build_assistant
from .agent.planner import build_planner
from .domain.stages import STAGE_ORDER
from .infrastructure.checkpoints import open_checkpointer
from .integrations.model import build_chat_model
from .integrations.provider import ProviderConfigurationError, ProviderStore
from .model_api_cli import add_parser as add_model_api_parser, handle as handle_model_api
from .env import env_fallback
from .services import build_services
from .workflows.graph import ResumeError, resume, submit_and_run


def _print(payload) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="chemcompass-agent", description=__doc__)
    parser.add_argument("--runtime", default=None, help="runtime dir (sqlite + workspaces)")
    models = parser.add_mutually_exclusive_group()
    models.add_argument('--model-profile', default='default', help='your runtime-local model API profile')
    models.add_argument('--no-model', action='store_true', help='use deterministic planning without a model')
    sub = parser.add_subparsers(dest="command", required=True)
    add_model_api_parser(sub)

    p_plan = sub.add_parser("plan", help="show the structured plan for a request")
    p_plan.add_argument("--request", required=True)
    p_plan.add_argument("--from", dest="from_stage", default=STAGE_ORDER[0], choices=STAGE_ORDER)
    p_plan.add_argument("--to", dest="to_stage", default=STAGE_ORDER[-1], choices=STAGE_ORDER)

    p_run = sub.add_parser("run", help="submit and run a job through the LangGraph workflow")
    p_run.add_argument("--request", required=True)
    p_run.add_argument("--project", required=True)
    p_run.add_argument("--run-id", default="run-1")
    p_run.add_argument("--work-dir", default=None)
    p_run.add_argument("--from", dest="from_stage", default=STAGE_ORDER[0], choices=STAGE_ORDER)
    p_run.add_argument("--to", dest="to_stage", default=STAGE_ORDER[-1], choices=STAGE_ORDER)
    p_run.add_argument("--gated", action="store_true", help="pause before paid stages")
    p_run.add_argument("--dispatch", choices=("inline", "queue"), default="inline",
                       help="inline = run here; queue = enqueue and wait for a worker")
    p_run.add_argument("--max-attempts", type=int, default=2)
    p_run.add_argument("--systems", default="", help="comma separated host systems")

    p_ask = sub.add_parser("ask", help="answer a request with the assistant (model or scripted)")
    p_ask.add_argument("--request", required=True)
    p_ask.add_argument("--project", required=True)
    p_ask.add_argument("--run-id", default="run-1")
    p_ask.add_argument("--work-dir", default=None)
    p_ask.add_argument("--from", dest="from_stage", default=STAGE_ORDER[0], choices=STAGE_ORDER)
    p_ask.add_argument("--to", dest="to_stage", default=STAGE_ORDER[-1], choices=STAGE_ORDER)

    p_enq = sub.add_parser("enqueue", help="submit a job and put its stages on the durable queue")
    p_enq.add_argument("--request", required=True)
    p_enq.add_argument("--project", required=True)
    p_enq.add_argument("--run-id", default="run-1")
    p_enq.add_argument("--work-dir", default=None)
    p_enq.add_argument("--from", dest="from_stage", default=STAGE_ORDER[0], choices=STAGE_ORDER)
    p_enq.add_argument("--to", dest="to_stage", default=STAGE_ORDER[-1], choices=STAGE_ORDER)

    p_worker = sub.add_parser("worker", help="run the durable queue worker")
    p_worker.add_argument("--once", action="store_true")
    p_worker.add_argument("--max-items", type=int, default=0)
    p_worker.add_argument("--poll", type=float, default=2.0)
    p_worker.add_argument("--worker-id", default=None)
    p_worker.add_argument("--max-attempts", type=int, default=2)

    p_approve = sub.add_parser("approve", help="record an approval for a paid stage")
    p_approve.add_argument("--job-id", required=True)
    p_approve.add_argument("--stage", required=True, choices=STAGE_ORDER)
    p_approve.add_argument("--by", default="operator")

    p_cancel = sub.add_parser("cancel", help="cancel a job and kill its running process group")
    p_cancel.add_argument("--job-id", required=True)

    p_queue = sub.add_parser("queue", help="queue depth and open items")
    p_queue.add_argument("--state", default=None)
    p_queue.add_argument("--limit", type=int, default=20)

    p_status = sub.add_parser("status", help="job status from the job store")
    p_status.add_argument("--job-id", required=True)

    p_resume = sub.add_parser("resume", help="resume an interrupted workflow")
    p_resume.add_argument("--thread-id", required=True)
    p_resume.add_argument("--approve", action="store_true")

    p_val = sub.add_parser("validate", help="ask the release validator about one stage")
    p_val.add_argument("--stage", required=True, choices=STAGE_ORDER)
    p_val.add_argument("--work-dir", required=True)

    args = parser.parse_args(argv)
    if args.command == 'model-api':
        from .services import DEFAULT_RUNTIME
        return handle_model_api(args, args.runtime or env_fallback('CHEMCOMPASS_AGENT_RUNTIME') or DEFAULT_RUNTIME)
    services = build_services(args.runtime, max_attempts=getattr(args, "max_attempts", 2),
                              model_profile=None if args.no_model else args.model_profile)
    planner = None
    if args.command in ('plan', 'run', 'enqueue', 'resume'):
        try:
            ref = services.model_api_ref
            if not args.no_model and args.model_profile != 'default' and ref is None:
                raise ProviderConfigurationError('The selected user model API profile is not configured')
            provider = ProviderStore(services.runtime).load(ref) if ref else None
            model = build_chat_model(provider) if provider is not None else None
            planner = build_planner(model)
        except ProviderConfigurationError as exc:
            print(json.dumps({'error_code': 'model_api_configuration_error', 'detail': str(exc)}), file=sys.stderr)
            return 2

    if args.command == "plan":
        plan = planner.plan(args.request, from_stage=args.from_stage, to_stage=args.to_stage)
        _print(plan.model_dump())
        return 0

    if args.command == "run":
        systems = [s for s in args.systems.split(",") if s]
        params = {"systems": systems} if systems else {}
        result = submit_and_run(
            services, planner, request=args.request, project_id=args.project, run_id=args.run_id,
            work_dir=args.work_dir or str(services.workspace_for(args.project, args.run_id)),
            from_stage=args.from_stage, to_stage=args.to_stage, params=params,
            auto_approve=not args.gated, checkpointer=open_checkpointer(services.checkpoints_db),
            dispatch=args.dispatch)
        _print(result)
        return 0 if not result.get("interrupted") else 3

    if args.command == "ask":
        assistant = build_assistant(services)
        result = assistant.ask(args.request, project_id=args.project, run_id=args.run_id,
                               from_stage=args.from_stage, to_stage=args.to_stage)
        _print({"mode": assistant.mode, **result})
        return 0

    if args.command == "enqueue":
        plan = planner.plan(args.request, from_stage=args.from_stage, to_stage=args.to_stage)
        work_dir = args.work_dir or str(services.workspace_for(args.project, args.run_id))
        job, created = services.jobs.submit(project_id=args.project, run_id=args.run_id,
                                            request=args.request, stages=tuple(plan.stages),
                                            work_dir=work_dir,
                                            params={"from_stage": plan.from_stage,
                                                    "to_stage": plan.to_stage})
        items = []
        for index, stage in enumerate(plan.stages):
            item_id, fresh = services.store.enqueue(job.job_id, stage, priority=100 + index)
            items.append({"stage": stage, "item_id": item_id, "created": fresh})
        _print({"job_id": job.job_id, "job_created": created, "work_dir": work_dir,
                "plan": plan.model_dump(), "items": items})
        return 0

    if args.command == "worker":
        from .worker import main as worker_main
        argv = ["--once"] if args.once else []
        argv += ["--max-items", str(args.max_items), "--poll", str(args.poll),
                 "--max-attempts", str(args.max_attempts)]
        if args.worker_id:
            argv += ["--worker-id", args.worker_id]
        if args.runtime:
            argv += ["--runtime", args.runtime]
        return worker_main(argv)

    if args.command == "approve":
        services.jobs.approve(args.job_id, args.stage, args.by)
        _print({"job_id": args.job_id, "stage": args.stage, "approved_by": args.by,
                "approvals": services.store.approvals_for_job(args.job_id)})
        return 0

    if args.command == "cancel":
        _print(services.jobs.cancel(args.job_id))
        return 0

    if args.command == "queue":
        _print({"counts": services.store.queue_counts(),
                "items": services.store.queue_items(state=args.state, limit=args.limit)})
        return 0

    if args.command == "status":
        _print(services.jobs.status(args.job_id).model_dump(mode="json"))
        return 0

    if args.command == "resume":
        try:
            result = resume(services, planner, thread_id=args.thread_id,
                            decision={"approved": bool(args.approve)},
                            checkpointer=open_checkpointer(services.checkpoints_db))
        except ResumeError as exc:
            print("cannot resume: %s" % exc, file=sys.stderr)
            return 2
        _print(result)
        return 0 if not result.get("interrupted") else 3

    if args.command == "validate":
        compute = services.compute_for(args.work_dir)
        _print(compute.gate(args.stage).model_dump(mode="json"))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
