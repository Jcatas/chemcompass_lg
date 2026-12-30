"""Single-controller policy.

Decision (2026-11-19): **this layer is the only component that launches stage compute.**
The Observer keeps its per-stage pass conditions and stays read-only (`--json`,
`--watch`); the web worker is untouched for now and will be upgraded separately.

The policy needs a runtime check, not just a sentence in a document: an Observer started
with `--auto` shells out to `hermes chat --yolo` and advances stages on its own, which is
exactly the collision this layer exists to remove. A stage launch is therefore refused
while an auto-advancing Observer is alive.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path

OVERRIDE_ENV = "CHEMCOMPASS_ALLOW_SECOND_CONTROLLER"
#: The legacy Web worker runs inside the uvicorn process (a thread, not a separate script), so
#: no command line identifies it. It registers a lease while it may execute, and this layer
#: refuses to launch while that lease is alive.
LEASE_ENV = "CHEMCOMPASS_LEGACY_WORKER_LEASE"
LEASE_TTL_S = 300
_SHELLS = ("sh", "bash", "dash", "zsh")


class SchedulerConflict(RuntimeError):
    """Another component is allowed to launch stages right now."""


def parse_auto_lines(text: str) -> list[str]:
    """Filter ``pgrep -af`` output down to real auto-advancing Observers.

    A shell wrapper (`sh -c "... --auto"`) is skipped on purpose: its python child shows up
    in the same listing, and matching the wrapper would keep the guard tripped by the
    monitoring command itself.
    """
    found: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        pid, _, rest = line.partition(" ")
        try:
            argv = shlex.split(rest)
        except ValueError:
            argv = rest.split()
        if not argv:
            continue
        binary = argv[0].rsplit("/", 1)[-1]
        if binary in _SHELLS or binary.startswith("pgrep"):
            continue
        if any(token.endswith("pipeline_observer.py") for token in argv) and "--auto" in argv:
            found.append(line)
    return found


def lease_path() -> Path:
    override = os.environ.get(LEASE_ENV)
    if override:
        return Path(override).expanduser()
    runtime = os.environ.get("CHEMCOMPASS_AGENT_RUNTIME")
    base = Path(runtime).expanduser() if runtime else Path(__file__).resolve().parents[3] / "runtime"
    return base / "legacy_worker.lease"


def legacy_worker_lease(path: Path | None = None) -> list[str]:
    """Live legacy-Web-worker leases.

    Process matching cannot see it: the old worker is a thread inside `uvicorn app.main:app`
    (review P1-1). The worker registers `{"pid":…, "heartbeat":…}` while it may execute, so this
    checks the permission to execute, not the process's name.
    """
    path = path or lease_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    heartbeat = float(payload.get("heartbeat") or 0)
    pid = payload.get("pid")
    fresh = (time.time() - heartbeat) <= LEASE_TTL_S
    alive = _pid_alive(pid)
    if fresh and alive:
        return ["legacy-web-worker pid=%s lease=%s" % (pid, path)]
    return []


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, ValueError, TypeError):
        return False
    except PermissionError:
        return True
    return True


def probe_controllers() -> tuple[list[str], list[str]]:
    """``(found, probe_errors)`` — each probe independent, so one failure cannot hide another.

    An empty ``found`` with a non-empty ``probe_errors`` means "cannot tell", which the launch
    guard treats as unsafe rather than as "no controller" (review P2-4).
    """
    found: list[str] = []
    errors: list[str] = []
    for label, argv, parser in (
        ("observer", ["pgrep", "-af", "pipeline_observer.py"], parse_auto_lines),
        ("web-worker", ["pgrep", "-af", "chemcompass-web/backend/app/worker"],
         parse_web_worker_lines),
    ):
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append("%s probe failed: %s: %s" % (label, type(exc).__name__, exc))
            continue
        found.extend(parser(proc.stdout))
    try:
        found.extend(legacy_worker_lease())
    except Exception as exc:                       # noqa: BLE001 - a lease we cannot read is unknown
        errors.append("legacy lease probe failed: %s: %s" % (type(exc).__name__, exc))
    return found, errors


def competing_controllers() -> list[str]:
    return probe_controllers()[0]


def parse_web_worker_lines(text: str) -> list[str]:
    """Legacy Web worker processes (``.../chemcompass-web/backend/app/worker/...``)."""
    found: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        pid, _, rest = line.partition(" ")
        try:
            argv = shlex.split(rest)
        except ValueError:
            argv = rest.split()
        if not argv:
            continue
        binary = argv[0].rsplit("/", 1)[-1]
        if binary in _SHELLS or binary.startswith("pgrep"):
            continue
        if any("chemcompass-web/backend/app/worker" in token for token in argv):
            found.append(line)
    return found


def observer_auto_processes() -> list[str]:
    """Live `pipeline_observer.py --auto` processes (read-only inspection)."""
    try:
        proc = subprocess.run(["pgrep", "-af", "pipeline_observer.py"], capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_auto_lines(proc.stdout)


def assert_single_controller() -> None:
    if os.environ.get(OVERRIDE_ENV):
        return
    running, probe_errors = probe_controllers()
    if running:
        raise SchedulerConflict(
            "another component may launch this stage (%s). One run has one controller: stop the "
            "auto Observer (keep `--watch`) or the legacy Web worker, or set %s=1."
            % (running[0][:160], OVERRIDE_ENV))
    if probe_errors:
        # Fail closed: "I could not look" is not "nobody is there".
        raise SchedulerConflict(
            "cannot determine whether another controller is running (%s). Refusing to launch; "
            "fix the probe or set %s=1." % ("; ".join(probe_errors)[:200], OVERRIDE_ENV))
