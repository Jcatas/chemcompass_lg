"""Who owns a live fallback scan: the pids this attempt was observed launching.

A scan's argv carries no workspace, and the release starts it with `start_new_session=True`, so it
outlives the stage that launched it. Two weaker signals exist and neither is ownership:

* the scan's log / results in the workspace -- those prove PROVENANCE (this attempt's directory
  produced them, or an earlier attempt's did, and a resume copies them forward);
* the script name plus `--source` in the process table -- that proves a scan is running, not who
  started it.

Ownership therefore needs a launch record: pids observed while the stage was reporting "the scan is
running", PLUS the workspace the process was started against (its `CHEMCOMPASS_ROOT`). A pid that
is not in the record, or whose environment points elsewhere (a recycled pid), is a SHARED scan and
is reported as such.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..infrastructure.db import now

#: The detached scanners the release can launch, by source name.
SCAN_SCRIPTS = {"lookchem": "stage2b_lookchem_scan.py",
                "chemicalbook": "stage2b_chemicalbook_slow.py"}

#: At the WORKSPACE ROOT on purpose: a handoff copies `01_smiles` / `02_cas`, never this file, so a
#: resumed attempt cannot inherit a claim to a process it did not start.
RECORD_NAME = "scan_launch_record.json"


def _workspace_of(pid: int, proc_root: Path) -> str | None:
    """The `CHEMCOMPASS_ROOT` a live process was started with, or None if it is unreadable."""
    try:
        raw = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    for part in raw.split(b"\0"):
        if part.startswith(b"CHEMCOMPASS_ROOT="):
            value = part.split(b"=", 1)[1].decode("utf-8", "replace")
            return str(Path(value).resolve()) if value else None
    return None


def live_scans(proc_root: Path | None = None) -> list[dict]:
    """Every live fallback scan on this host: `[{source, pid, workspace}]`."""
    proc_root = Path(proc_root or "/proc")
    if not proc_root.is_dir():
        return []
    found: list[dict] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        for source, script in SCAN_SCRIPTS.items():
            if not any(script in part for part in argv):
                continue
            if "--source" not in argv:
                continue
            index = argv.index("--source")
            if index + 1 >= len(argv) or argv[index + 1] != source:
                continue
            found.append({"source": source, "pid": int(entry.name),
                          "workspace": _workspace_of(int(entry.name), proc_root)})
    return sorted(found, key=lambda item: (item["source"], item["pid"]))


def record_launch(work_dir: str | Path) -> dict:
    """Record the scans this attempt is launching, as observed at this moment.

    Called when the stage reports "the scan is running" -- that is the only moment the layer can
    see the process it is about to stop supervising.
    """
    workspace = str(Path(work_dir).resolve())
    scans = [entry for entry in live_scans() if entry["workspace"] == workspace]
    record = {"contract": "chemcompass.lg.scan_launch/1", "workspace": workspace,
              "recorded_at": now(),
              "scans": [{"source": entry["source"], "pid": entry["pid"]} for entry in scans]}
    path = Path(work_dir) / RECORD_NAME
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    return record


def read_launch(work_dir: str | Path) -> dict:
    try:
        payload = json.loads((Path(work_dir) / RECORD_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def owned_and_shared(work_dir: str | Path) -> tuple[list[dict], list[dict]]:
    """Split the live scans into (owned by THIS attempt, shared/attributable to nobody).

    Owned requires both halves: the pid is in this attempt's launch record, AND the process's
    `CHEMCOMPASS_ROOT` still points at this workspace. The second half is what makes a recycled
    pid harmless.
    """
    workspace = str(Path(work_dir).resolve())
    claimed = {(entry.get("source"), entry.get("pid"))
               for entry in read_launch(work_dir).get("scans", [])
               if isinstance(entry, dict)}
    scans = live_scans()
    owned = [entry for entry in scans
             if entry["workspace"] == workspace and (entry["source"], entry["pid"]) in claimed]
    # Everything else that is running is somebody else's (another attempt, another project, or a
    # pid this attempt never recorded): reportable as shared, never attributable to us.
    shared = [entry for entry in scans if entry not in owned]
    return owned, shared
