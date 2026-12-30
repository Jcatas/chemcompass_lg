#!/usr/bin/env python3
"""Three-source supplier union report — ASKCOS + LookChem + ChemicalBook.

Answers "how many molecules can I actually buy?" after Stage 2b finishes. Quoting a
single source undercounts badly (ASKCOS alone finds 137 of 508 on the reference
dataset; the union finds ~330, a factor of 2.4), so the union is the only figure that
should be reported to a reader.

Read-only by default: printing the statistics never touches the disk. The persisted
``supplier_union_summary.json`` is written by the orchestrator/Observer at the moment
Stage 2b actually completes, or here with an explicit ``--write``.

Usage:
    python3 code/supplier_finder/stage2b_union_report.py
    python3 code/supplier_finder/stage2b_union_report.py --json
    python3 code/supplier_finder/stage2b_union_report.py --write
"""

# ── Path bootstrap ───────────────────────────────────────────────────────
import sys as _sys
from pathlib import Path as _Path
_CODE_ROOT = _Path(__file__).resolve().parent.parent
for _d in ("shared", "chemistry_checker", "supplier_finder",
           "synthesis_planner", "route_selector", "legacy"):
    _p = str(_CODE_ROOT / _d)
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

import sys  # noqa: E402
from _paths import WORK_DIR  # noqa: E402
from stage2b_common import (build_union_summary, format_union_line,  # noqa: E402
                            three_source_stats, write_union_summary)


def render(stats: dict) -> str:
    total = stats.get("batch_molecules") or 0
    pct = 100.0 * stats.get("union", 0) / total if total else 0.0
    def row(label, value):
        return f"  {label:<22s}{value}"
    lines = [
        "",
        "=" * 68,
        "  supplier_finder — three-source supplier union",
        f"  WORK_DIR: {WORK_DIR}",
        "=" * 68,
        row("Source", "molecules with suppliers"),
        "-" * 68,
    ]
    for key, label in (("askcos", "ASKCOS buyables"), ("lookchem", "LookChem"),
                       ("chemicalbook", "ChemicalBook")):
        value = stats.get(key)
        lines.append(row(label, "not scanned" if value is None else str(value)))
    lines += [
        "-" * 68,
        row("union (deduplicated)", f"{stats.get('union', 0)} / {total}  ({pct:.1f}%)"),
        row("no supplier at all", "-" if stats.get("no_supplier") is None else str(stats["no_supplier"])),
        row("fallback scope (CAS)", "-" if stats.get("fallback_scope_cas") is None else str(stats["fallback_scope_cas"])),
        "",
        "  overlap",
        row("  all three", str(stats.get("overlap_all3", 0))),
        row("  ASKCOS only", str(stats.get("only_askcos", 0))),
        row("  LookChem only", str(stats.get("only_lookchem", 0))),
        row("  ChemicalBook only", str(stats.get("only_chembook", 0))),
        row("  ASKCOS + LookChem", str(stats.get("askcos_and_lookchem", 0))),
        row("  ASKCOS + ChemBook", str(stats.get("askcos_and_chembook", 0))),
        row("  LookChem + ChemBook", str(stats.get("lookchem_and_chembook", 0))),
        "",
        f"  note: {stats.get('note', '')}",
        "=" * 68,
    ]
    if stats.get("errors"):
        lines.append(f"  ⚠️  {stats['errors']}")
        lines.append("=" * 68)
    return "\n".join(lines)


def main(argv=None) -> int:
    import argparse, json
    parser = argparse.ArgumentParser(prog="stage2b_union_report", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="print the raw payload instead")
    parser.add_argument("--write", action="store_true",
                        help="also persist supplier_union_summary.json (event-driven by default)")
    args = parser.parse_args(argv)
    suppliers_dir = WORK_DIR / "02_cas/suppliers"
    stats = write_union_summary(suppliers_dir) if args.write else build_union_summary(suppliers_dir)
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render(stats))
        print(f"  {format_union_line(stats)}")
    return 1 if stats.get("errors") else 0


if __name__ == "__main__":
    sys.exit(main())
