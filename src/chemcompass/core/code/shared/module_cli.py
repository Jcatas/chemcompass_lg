"""Generic CLI scaffolding shared by the four ChemCompass modules.

Each module ships a thin entry point — ``check.py`` / ``find.py`` / ``plan.py``
/ ``select.py`` — that exposes the same three verbs:

    run       run this module's stages (optionally a sub-range)
    validate  run this module's deterministic validators (read-only)
    status    show this module's completion state

``run`` and ``status`` delegate to the single orchestrator in
``code/chemcompass.py``, so every pipeline rule has exactly one implementation.
Nothing here re-implements validation logic.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# ── Path bootstrap ───────────────────────────────────────────────────────
# code/shared/module_cli.py → code/shared and code/
_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
for _p in (str(_HERE), str(_CODE_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _paths import bootstrap, WORK_DIR, CODE_ROOT  # noqa: E402

bootstrap()

# Which orchestrator stages belong to which module.
MODULE_STAGES = {
    "chemistry_checker": ["smiles", "cas"],
    "supplier_finder": ["suppliers"],
    "synthesis_planner": ["askcos", "routes", "conditions"],
    "route_selector": ["format", "paroutes", "selector"],
}

MODULE_ENTRY = {
    "chemistry_checker": "check.py",
    "supplier_finder": "find.py",
    "synthesis_planner": "plan.py",
    "route_selector": "select_routes.py",
}

MODULE_STATUS = {
    "chemistry_checker": "input validation: SDF → unique SMILES, CAS resolution",
    "supplier_finder": "commercial availability: ASKCOS + LookChem + ChemicalBook union",
    "synthesis_planner": "retrosynthesis: ASKCOS MCTS → routes → reaction conditions",
    "route_selector": "route ranking: A1 format → PaRoutes filter → 3-run scoring",
}


def _orchestrator():
    """Import the single orchestrator module (safe: it only runs under __main__)."""
    import chemcompass
    return chemcompass


def module_run(module: str, from_stage=None, to_stage=None) -> int:
    stages = MODULE_STAGES[module]
    start = from_stage or stages[0]
    end = to_stage or stages[-1]
    if start not in stages or end not in stages:
        print(f"[{module}] stages must be one of {stages}; got --from {start} --to {end}",
              file=sys.stderr)
        return 2
    if stages.index(start) > stages.index(end):
        print(f"[{module}] --from {start} comes after --to {end}", file=sys.stderr)
        return 2
    return _orchestrator().cmd_run(start, end)


def module_validate(module: str) -> int:
    orch = _orchestrator()
    stages = MODULE_STAGES[module]
    print(f"\n{module} — deterministic validation ({WORK_DIR})")
    print("-" * 66)
    all_ok = True
    for stage in stages:
        ok, err = orch._safe_stage_check(stage)
        all_ok = all_ok and ok
        line = f"  {'✅' if ok else '❌'}  {stage:12s}"
        if err:
            line += f"   ({err})"
        print(line)
    print("-" * 66)
    print("  ✅ all checks passed" if all_ok else "  ❌ module incomplete — see stages above")
    return 0 if all_ok else 1


def job_status_document(module: str) -> dict:
    """The machine-readable status document for one module (pure: reads, never writes).

    Every entry is built by ``chemcompass.stage_status_entry()`` -- the orchestrator's own
    construction -- so a module CLI and the pipeline CLI cannot publish a different state or a
    different reason for the same stage. This function used to publish the validator's reason
    only, which dropped the configuration sentence outright: a web backend saw a bare `failed`
    where the core had named the three variables it needed (G5). It is also what
    ``docs/WEB_INTEGRATION.md`` promises -- "both print the same document".
    """
    from job_status import build_job_status
    orch = _orchestrator()
    try:
        report_dir = orch.STAGE_REPORT_DIRS
    except Exception:                       # pragma: no cover - defensive only
        report_dir = {}
    entries = []
    for stage in MODULE_STAGES[module]:
        entry = orch.stage_status_entry(stage)
        if stage in report_dir:
            candidate = WORK_DIR / report_dir[stage]
            if candidate.exists():
                entry["artifacts"] = [str(candidate)]
        entries.append(entry)
    return build_job_status(work_dir=WORK_DIR, stages=entries, module=module)


def module_status(module: str, as_json: bool = False) -> int:
    if as_json:
        # Exit code says "the query worked"; the job's completion state is `state` in the document.
        # A web backend must read the JSON -- an empty workspace is a valid query about a job that
        # has not started (`state: pending`), not an error.
        from job_status import dumps, validate_status
        document = job_status_document(module)
        problems = validate_status(document)
        if problems:                        # pragma: no cover - a broken contract is a bug
            import json as _json
            print(_json.dumps({"error": "status contract violated", "problems": problems}))
            return 3
        print(dumps(document))
        return 0
    orch = _orchestrator()
    stages = MODULE_STAGES[module]
    print(f"\n{'=' * 66}")
    print(f"  {module} — {MODULE_STATUS[module]}")
    print(f"  WORK_DIR: {WORK_DIR}")
    print(f"{'=' * 66}")
    for stage in stages:
        ok, err = orch._safe_stage_check(stage)
        print(f"  {'✅' if ok else '⬜'}  {stage:12s}" + (f"  ({err[:50]})" if err else ""))
    print(f"{'=' * 66}")
    if not WORK_DIR.is_dir():
        print(f"  ⚠️  WORK_DIR does not exist yet.")
    entry = MODULE_ENTRY[module]
    print(f"  Next: python3 {CODE_ROOT / module / entry} run")
    print(f"{'=' * 66}\n")
    return 0


def module_report(module: str, write: bool = False) -> int:
    """Print this module's derived report.

    Read-only by default -- computing statistics must never create files. ``--write``
    persists the artifact explicitly; the orchestrator and the Observer write it
    themselves at the moment the stage actually completes.
    """
    if module != "supplier_finder":
        print(f"[{module}] no derived report is defined for this module", file=sys.stderr)
        return 0
    from stage2b_common import build_union_summary, write_union_summary
    sys.path.insert(0, str(CODE_ROOT / "supplier_finder"))
    import importlib
    reporter = importlib.import_module("stage2b_union_report")
    suppliers_dir = WORK_DIR / "02_cas/suppliers"
    stats = write_union_summary(suppliers_dir) if write else build_union_summary(suppliers_dir)
    print(reporter.render(stats))
    print(f"  {reporter.format_union_line(stats)}")
    return 1 if stats.get("errors") else 0


def build_parser(module: str, description: str) -> argparse.ArgumentParser:
    stages = MODULE_STAGES[module]
    parser = argparse.ArgumentParser(
        prog=f"{module}",
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help=f"run this module's stages (default: {' → '.join(stages)})")
    run_p.add_argument("--from", dest="from_stage", choices=stages, default=stages[0],
                       help=f"start stage (default: {stages[0]})")
    run_p.add_argument("--to", dest="to_stage", choices=stages, default=stages[-1],
                       help=f"end stage (default: {stages[-1]})")

    sub.add_parser("validate", help="run this module's deterministic validators (read-only)")
    status_p = sub.add_parser("status", help="show this module's completion state")
    status_p.add_argument("--json", action="store_true", dest="as_json",
                          help="emit the machine-readable job/status document "
                               "(docs/WEB_INTEGRATION.md) instead of the terminal view")
    report_p = sub.add_parser("report", help="print derived statistics (read-only)")
    report_p.add_argument("--write", action="store_true",
                          help="also persist the report artifact under WORK_DIR")
    return parser


def main(module: str, description: str) -> int:
    parser = build_parser(module, description)
    args = parser.parse_args()
    if args.command == "run":
        return module_run(module, args.from_stage, args.to_stage)
    if args.command == "status":
        return module_status(module, as_json=getattr(args, "as_json", False))
    if args.command == "validate":
        return module_validate(module)
    if args.command == "report":
        return module_report(module, args.write)
    parser.print_help()
    return 0
