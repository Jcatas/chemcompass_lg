"""Run the release's stage validator and print one JSON line.

Executed with the *compute* interpreter, so this file must stay dependency-free
(stdlib only) and must never import the agent package.

    python probe_validate.py <code-root> <stage>
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def main() -> int:
    code_root = Path(sys.argv[1]).resolve()
    stage = sys.argv[2]
    shared = code_root / "shared"
    for path in (str(shared), str(code_root)):
        if path not in sys.path:
            sys.path.insert(0, path)
    orchestrator = code_root / "chemcompass.py"
    spec = importlib.util.spec_from_file_location("_cc_orchestrator_probe", orchestrator)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)          # guarded: CLI runs only under __main__
    except SystemExit as exc:                     # pragma: no cover
        print(json.dumps({"ok": False, "detail": "orchestrator import exited rc=%s" % exc.code}))
        return 0
    ok, detail = module._safe_stage_check(stage)
    print(json.dumps({"ok": bool(ok), "detail": detail, "validator": "chemcompass._safe_stage_check"},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
