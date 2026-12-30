"""Durable queue worker: a separate process that owns stage execution.

    python -m chemcompass.worker --once
    python -m chemcompass.worker --poll 5            # keep polling
    python -m chemcompass.worker --worker-id w1 --max-items 3

Why a separate process and not a thread: the workflow must survive an API restart, and a
stage that is killed must not take the graph down with it. The queue row is the durable
record; this process is disposable.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import uuid
from typing import Any

from .services import build_services


def default_worker_id() -> str:
    return "%s-%s" % (socket.gethostname().split(".")[0], uuid.uuid4().hex[:6])


def process_one(services, worker_id: str, *, stale_after_s: int = 6 * 3600) -> dict[str, Any] | None:
    """Claim and execute at most one queue item. Returns a summary or None when idle."""
    item = services.store.claim(worker_id, stale_after_s=stale_after_s)
    if item is None:
        return None
    job = services.store.get_job(item["job_id"])
    if job is None:
        services.store.complete_item(item["id"], "failed", "unknown_job")
        return {"item_id": item["id"], "job_id": item["job_id"], "stage": item["stage"],
                "state": "failed", "error_code": "unknown_job"}
    if job.state == "cancelled":
        services.store.complete_item(item["id"], "cancelled", "cancelled")
        return {"item_id": item["id"], "job_id": job.job_id, "stage": item["stage"],
                "state": "cancelled", "error_code": "cancelled"}

    try:
        outcome = services.jobs.run_stage(job, item["stage"], queue_item_id=item["id"])
    except Exception as exc:                          # noqa: BLE001 - one bad item must not stop the queue
        import traceback
        services.store.complete_item(item["id"], "failed", "%s: %s" % (type(exc).__name__, exc),
                                     outcome={"stage": item["stage"], "state": "failed",
                                              "error_code": "worker_exception",
                                              "error_category": "internal",
                                              "detail": "%s: %s" % (type(exc).__name__, exc)})
        services.store.add_event(job.job_id, "worker_exception",
                                 {"stage": item["stage"], "error": "%s: %s" % (type(exc).__name__, exc),
                                  "traceback": traceback.format_exc()[-3000:]})
        return {"item_id": item["id"], "job_id": job.job_id, "stage": item["stage"],
                "state": "failed", "error_code": "worker_exception",
                "duration_s": None}
    state = outcome.state if outcome.state in ("succeeded", "failed", "blocked", "cancelled") else "failed"
    services.store.complete_item(item["id"], state, outcome.error_code,
                                 outcome=outcome.model_dump(mode="json"))
    return {"item_id": item["id"], "job_id": job.job_id, "stage": item["stage"], "state": state,
            "cached": outcome.cached, "error_code": outcome.error_code,
            "duration_s": outcome.duration_s}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="chemcompass.worker", description=__doc__)
    parser.add_argument("--runtime", default=None)
    parser.add_argument("--worker-id", default=None)
    parser.add_argument("--once", action="store_true", help="drain one item and exit")
    parser.add_argument("--max-items", type=int, default=0, help="0 = unlimited")
    parser.add_argument("--poll", type=float, default=2.0, help="seconds between empty polls")
    parser.add_argument("--stale-after", type=int, default=6 * 3600,
                        help="seconds before a claim from a dead worker is reclaimed")
    parser.add_argument("--max-attempts", type=int, default=2)
    args = parser.parse_args(argv)

    services = build_services(args.runtime, max_attempts=args.max_attempts)
    worker_id = args.worker_id or default_worker_id()
    processed = 0
    while True:
        try:
            summary = process_one(services, worker_id, stale_after_s=args.stale_after)
        except Exception as exc:                      # noqa: BLE001
            import traceback
            print(json.dumps({"worker_id": worker_id, "state": "failed",
                              "error": "%s: %s" % (type(exc).__name__, exc),
                              "traceback": traceback.format_exc()[-2000:]}, ensure_ascii=False),
                  flush=True)
            if args.once:
                return 1
            time.sleep(args.poll)
            continue
        if summary is None:
            if args.once or (args.max_items and processed >= args.max_items):
                print(json.dumps({"worker_id": worker_id, "processed": processed, "idle": True}))
                return 0
            time.sleep(args.poll)
            continue
        processed += 1
        print(json.dumps({"worker_id": worker_id, **summary}, ensure_ascii=False, default=str),
              flush=True)
        if args.once or (args.max_items and processed >= args.max_items):
            return 0


if __name__ == "__main__":
    sys.exit(main())
