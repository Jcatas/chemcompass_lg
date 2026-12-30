#!/usr/bin/env python3
"""Stage 2b phase 2: derive the ONE scan command from the CURRENT fallback plan.

Why this is a separate command (13th external review, 2026-09-28): the Observer's LAUNCH prompt
used to render the scan command from the plan as it stood BEFORE the agent ran
``stage2b_prepare.py``. If sub-step 1b then refreshed the plan (a re-queried ASKCOS payload changes
which molecules are unbuyable), the frozen command described the OLD scope -- it queried CAS no
longer in ``fallback_cas`` and missed the new ones, so the round made no progress. Preparing the
plan and deriving the command from it are therefore two strictly ordered phases:

    phase 1   stage2b_suppliers.py -> stage2b_prepare.py     produce/refresh the plan
    phase 2   stage2b_launch_hint.py                         derive the command, NOW

Read-only: it never writes. Exit codes: 0 = a command was printed (or the stage is genuinely
complete), 2 = refused because the plan is missing/unreadable/invalid/not proven bound to this
batch (run sub-steps 1a + 1b), 3 = refused because the stage is NOT complete and no automatic
launch is possible (blocked entries need an operator decision; anti-ban forbids retrying them).
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_CODE_ROOT = _Path(__file__).resolve().parent.parent
for _d in ("shared", "chemistry_checker", "supplier_finder", "synthesis_planner", "route_selector",
           "legacy"):
    _p = str(_CODE_ROOT / _d)
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from _paths import WORK_DIR  # noqa: E402

from stage2b_common import scan_launch_plan  # noqa: E402


def main(argv=None) -> int:
    argv = list(_sys.argv[1:] if argv is None else argv)
    suppliers = WORK_DIR / "02_cas/suppliers"
    cas_json = WORK_DIR / "02_cas/cas.json"
    plan = scan_launch_plan(suppliers, _CODE_ROOT / "supplier_finder", cas_json)
    if not plan["ok"]:
        print("REFUSED -- NO SCAN MAY BE LAUNCHED:")
        for line in plan["problems"]:
            print("  - " + line)
        if plan.get("blocked"):
            # Anti-ban: a site that refused us is NEVER re-hammered automatically. This is an
            # operator decision, and it is NOT "everything is complete".
            print("This needs a human decision -- nothing will be retried on its own.")
            return 3
        print("Run sub-step 1a (stage2b_suppliers.py) then sub-step 1b (stage2b_prepare.py), and "
              "run this command again.")
        return 2
    if not plan["explicit_scope"]:
        print("# scope not listed on the command line (%d CAS): the scanner defaults to the plan's "
              "`fallback_cas`" % plan["count"])
    if plan["complete_all"]:
        print("NOTHING TO LAUNCH: every fallback source is already complete for this scope.")
        return 0
    print("LAUNCH ONE SOURCE THIS ROUND (do NOT launch both -- they share run_state.json and the "
          "anti-ban policy forbids concurrency):")
    print("  " + plan["command"])
    print("CHECK: the log must show `... pending fallback CAS out of %d selected`; if that number "
          "differs, kill the process and report it instead of letting it run." % plan["count"])
    other = plan["others"][0] if plan["others"] else None
    if other is not None:
        state = "complete" if other["complete"] else "still owed -- next round, NOT now"
        print("The other source (%s) is %s." % (other["source"], state))
    print("Do NOT add `--cas` for any CAS outside `fallback_cas`, and do NOT use `--force-retry`.")
    return 0


if __name__ == "__main__":
    _sys.exit(main())
