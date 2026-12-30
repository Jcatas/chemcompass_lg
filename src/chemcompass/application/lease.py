"""Execution-ownership lease for the legacy Web worker.

The old worker runs jobs in a thread inside `uvicorn app.main:app`, so its command line says
nothing about what it is doing (M0 semantics review, P1-1). What matters for safety is not the
process's name but its *permission to execute*: while the legacy worker may launch stage compute
it holds this lease, and `chemcompass_lg` refuses to launch (fail-closed, `SchedulerConflict`).

Usage on the Web side (M1, until the worker is switched off):

    from chemcompass.application.lease import worker_lease

    with worker_lease():          # path from CHEMCOMPASS_LEGACY_WORKER_LEASE
        run_job(...)

The file is refreshed every ``ttl/3`` seconds and removed on exit, so a crashed worker stops
blocking LG after one TTL at the latest. Deleting the file by hand is safe too.
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .controller import LEASE_ENV, lease_path


def _write(path: Path, pid: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"pid": pid, "heartbeat": time.time(), "owner": "chemcompass-web-worker"}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def worker_lease(path: str | Path | None = None, *, ttl_s: int = 300, pid: int | None = None):
    target = Path(path) if path else lease_path()
    owner = int(pid or os.getpid())
    _write(target, owner)
    stop = threading.Event()

    def _refresh() -> None:
        while not stop.wait(max(1.0, ttl_s / 3.0)):
            try:
                _write(target, owner)
            except OSError:
                return

    thread = threading.Thread(target=_refresh, name="legacy-worker-lease", daemon=True)
    thread.start()
    try:
        yield target
    finally:
        stop.set()
        thread.join(timeout=2)
        try:
            if target.is_file():
                data = json.loads(target.read_text(encoding="utf-8"))
                if int(data.get("pid") or 0) == owner:
                    target.unlink()
        except (OSError, json.JSONDecodeError, ValueError):
            pass
