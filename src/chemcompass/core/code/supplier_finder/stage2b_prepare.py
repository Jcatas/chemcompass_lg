#!/usr/bin/env python3
"""Prepare Stage 2b fallback CAS work only after ASKCOS buyables has completed."""

from __future__ import annotations

# ── Path bootstrap ───────────────────────────────────────────────────────
# Runnable directly (python3 code/<module>/<script>.py) as well as through the
# orchestrator: put every sibling module directory on sys.path before importing
# project modules by bare name.
import sys as _sys
from pathlib import Path as _Path
_CODE_ROOT = _Path(__file__).resolve().parent.parent
for _d in ("shared", "chemistry_checker", "supplier_finder",
           "synthesis_planner", "route_selector", "legacy"):
    _p = str(_CODE_ROOT / _d)
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from _paths import WORK_DIR  # noqa: E402

import os
import json
from pathlib import Path
from stage2b_common import (build_cas_manifest, fallback_cas_from_askcos, scope_sha256,
                            buyables_reuse_problems)
CAS = WORK_DIR/"02_cas/cas.json"; OUT = WORK_DIR/"02_cas/suppliers"
def prepare() -> dict:
    askcos=OUT/"buyables_check.json"
    if not askcos.is_file(): raise ValueError("ASKCOS buyables_check.json must complete before supplier fallback preparation")
    # Refuse to plan a fallback scope from an ASKCOS result that is not usable for this batch.
    # Without this the chain leaked: every ASKCOS request could fail, stage2b_suppliers.py would
    # publish an `errors>0` payload, and this step still wrote a plan covering the whole CAS batch,
    # so the Observer started multi-hour LookChem/ChemicalBook scans for a batch that could never
    # validate. (15th external review, 2026-09-28.)
    unusable=buyables_reuse_problems(askcos,CAS)
    if unusable:
        raise ValueError("ASKCOS buyables_check.json is not usable for this batch (%s); fix sub-step 1a before preparing a fallback plan" % ", ".join(unusable))
    data=json.loads(askcos.read_text(encoding="utf-8")); missing=data.get("no_supplier_smiles")
    if not isinstance(missing,list): raise ValueError("ASKCOS result lacks no_supplier_smiles")
    manifest=build_cas_manifest(CAS,OUT); fallback=fallback_cas_from_askcos(manifest,missing)
    plan={"manifest_sha256":manifest["manifest_sha256"],"askcos_total_smiles":len(data.get("buyable_results",{}))+len(missing),"askcos_no_supplier_smiles":len(missing),"fallback_cas":fallback,"fallback_cas_count":len(fallback),"fallback_scope_sha256":scope_sha256(fallback),"scope_mode":"fallback","policy":"LookChem and ChemicalBook query only CAS belonging to ASKCOS no-supplier SMILES."}
    (OUT/"fallback_scan_plan.json").write_text(json.dumps(plan,ensure_ascii=False,indent=2,sort_keys=True),encoding="utf-8")
    return plan
if __name__=="__main__":
    import sys as _sys
    try:
        print(json.dumps(prepare(),ensure_ascii=False,indent=2))
    except ValueError as exc:
        # A clean, non-zero refusal: the chain must NOT continue to the slow scans. (15th review.)
        print("Stage 2b fallback plan REFUSED: %s" % exc, file=_sys.stderr)
        _sys.exit(2)
