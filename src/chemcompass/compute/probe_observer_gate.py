"""Ask the Observer's own completion check about one stage, print one JSON line.

The Observer is the human-facing definition of "this stage is done": its STAGES table
holds the check, the progress counter and the Stage 8 prerequisite. Rather than
re-implement those conditions, the agent layer calls them here and requires agreement
with the orchestrator's validator before a stage may advance.

    python probe_observer_gate.py <code-root> <stage>
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

#: agent stage name -> Observer node id (pipeline_observer.STAGES[]["node_id"])
NODE_ID = {
    "smiles": "stage1-smiles",
    "cas": "stage2-cas",
    "suppliers": "stage2b-suppliers",
    "askcos": "stage3-askcos",
    "routes": "stage4-routes",
    "conditions": "stage5-conditions",
    "format": "stage6-format",
    "paroutes": "stage7-paroutes",
    "selector": "stage8-selector",
}


def main() -> int:
    code_root = Path(sys.argv[1]).resolve()
    stage = sys.argv[2]
    for path in (str(code_root / "shared"), str(code_root)):
        if path not in sys.path:
            sys.path.insert(0, path)
    spec = importlib.util.spec_from_file_location(
        "_cc_observer_probe", code_root / "shared" / "pipeline_observer.py")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:                      # noqa: BLE001
        print(json.dumps({"ok": False, "detail": "observer import failed: %s: %s"
                                              % (type(exc).__name__, exc)}))
        return 0
    node = NODE_ID.get(stage)
    entry = next((s for s in module.STAGES if s.get("node_id") == node), None)
    if entry is None:
        print(json.dumps({"ok": False, "detail": "no observer entry for %r" % stage}))
        return 0
    detail = None
    try:
        ok = bool(entry["check"]())
        prereq = entry.get("prereq")
        prereq_ok = bool(prereq()) if prereq else True
        progress = entry.get("progress")
        detail = progress() if (not ok and progress) else None
    except Exception as exc:                      # noqa: BLE001 - the Observer degrades the same way
        ok, prereq_ok, detail = False, True, "%s: %s" % (type(exc).__name__, exc)
    print(json.dumps({"ok": ok and prereq_ok, "check_ok": ok, "prereq_ok": prereq_ok,
                      "node_id": node, "detail": detail, "validator": "pipeline_observer.STAGES"},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
