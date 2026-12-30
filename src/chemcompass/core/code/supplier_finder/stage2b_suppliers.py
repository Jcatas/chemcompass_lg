#!/usr/bin/env python3
"""
Stage 2b: precursor commercial availability query

Based on Stage 2's cas.json, queries every supplier of each molecule via the ASKCOS buyables search endpoint.
CAS availability results are written only to Stage 2b's own artifacts; Stage 2/no_cas.txt is never rewritten.

Usage:
    python3 code/supplier_finder/stage2b_suppliers.py [OUTPUT_DIR]

Idempotent: if ``buyables_check.json`` already describes this batch and is complete, the script
returns immediately without querying ASKCOS. Delete that file (with ``buyable_smiles.txt`` and
``no_supplier_smiles.txt``) to force a fresh query.

A re-query NEVER replaces a usable payload with a worse one: if the new result is unusable
(errors, inconsistent counters, wrong batch) while the existing payload is still content-valid,
the existing one is kept and the script says so. (14th external review, 2026-09-28: the step used
to re-query unconditionally and overwrite a valid payload with whatever the new round returned.)
"""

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

import json
import sys
import time
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from rdkit import Chem

from _paths import PROJECT_ROOT as PROJ, WORK_DIR
from askcos_endpoint import askcos_base_url, askcos_url
from stage2b_common import (write_zero_cas_batch, buyables_reuse_problems,
                            buyables_content_problems, buyables_sidecar_problems,
                            write_buyables_sidecars, cas_json_smiles, _atomic_json)
CAS_FILE = WORK_DIR / "02_cas/cas.json"
NO_CAS_FILE = WORK_DIR / "02_cas/no_cas.txt"
OUT_DIR = WORK_DIR / "02_cas/suppliers"
# The host comes from CHEMCOMPASS_ASKCOS_URL (shared/askcos_endpoint.py), read per query:
# the service is not always on this machine's loopback -- inside a container it is the host.
SEARCH_PATH = "/api/buyables/search/"
WORKERS = 20
TIMEOUT = 30

def log(msg: str):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

def canonicalize(smi: str) -> str:
    """RDKit canonical SMILES."""
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return smi
    return Chem.MolToSmiles(mol, canonical=True)

def search_single(smi: str) -> dict:
    """Query buyables/search for a single SMILES. Returns {"smiles": ..., "suppliers": [...]}."""
    try:
        resp = requests.post(
            askcos_url(SEARCH_PATH),
            json={"q": smi},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        suppliers = data.get("result", [])
        return {"smiles": smi, "suppliers": suppliers}
    except Exception as e:
        return {"smiles": smi, "suppliers": [], "error": str(e)}

def _publish_buyables(out_dir: Path, payload: dict):
    """Write the ASKCOS triple: the DERIVED sidecars first, the AUTHORITATIVE JSON last.

    Both parts are atomic (temp file + fsync + replace, see stage2b_common._atomic_text), and the
    authoritative file goes last so a crash cannot leave a JSON that claims a state its sidecars do
    not have. Three files still cannot be committed as ONE unit, which is why the JSON is declared
    authoritative and the next run regenerates the sidecars from it when they disagree (see the
    reuse branch in main()). (15th external review, 2026-09-28.)
    """
    write_buyables_sidecars(out_dir, payload)
    _atomic_json(out_dir / "buyables_check.json", payload)


def main():
    # A positional output directory supports isolated demos/tests.
    if len(sys.argv) > 1 and sys.argv[1] in {"-h", "--help"}:
        print("Usage: python3 code/supplier_finder/stage2b_suppliers.py [OUTPUT_DIR]")
        return
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    # ── 0. REUSE: this step must be idempotent ──
    # The Observer's launch block (and chemcompass.py) call this every round; before the 14th
    # external review it re-queried ASKCOS unconditionally, which is both wasteful and destructive
    # (see the publish step below). One shared decision: buyables_reuse_problems().
    detail_path = out_dir / "buyables_check.json"
    if not buyables_reuse_problems(detail_path, CAS_FILE):
        # The JSON is authoritative and usable; the two sidecars are DERIVED, so a missing or stale
        # one is REPAIRED here from the JSON instead of being re-queried -- and instead of being
        # skipped, which is what used to leave the inconsistency in place for ever.
        # (15th external review, 2026-09-28.)
        payload = json.loads(detail_path.read_text(encoding="utf-8"))
        problems = buyables_sidecar_problems(out_dir, payload)
        if problems:
            write_buyables_sidecars(out_dir, payload)
            log("🔧 buyables_check.json is valid for this batch but its derived sidecars were %s "
                "-- regenerated them from the JSON (no ASKCOS re-query)" % ", ".join(problems))
        else:
            log("⏭️  buyables_check.json already describes this batch and is complete "
                "-- nothing to query (delete it to force a fresh query)")
        return 0

    # ── 1. Load SMILES from cas.json ──
    with open(CAS_FILE) as f:
        cas_data = json.load(f)

    smiles_list = list(cas_data.keys())
    log(f"📥 Loaded {len(smiles_list)} SMILES from {CAS_FILE}")

    if not smiles_list:
        # Zero CAS molecules is a legitimate Stage 2 outcome (nothing matched, or every
        # molecule was resolved elsewhere). The summary below divides by len(smiles_list), so
        # this used to die with ZeroDivisionError and take Stage 2b down with it. Write the
        # empty ASKCOS artifacts -- which the validator accepts for a zero-CAS batch -- and stop.
        log("⚠️  cas.json is empty — Stage 2b has nothing to look up; writing empty artifacts")
        # Shared with the orchestrator's zero-CAS short-circuit so both paths produce an
        # IDENTICAL, complete state (including input_cas_manifest.json, which is what the
        # next stage binds against). Two hand-written copies drifted apart once already.
        write_zero_cas_batch(out_dir, CAS_FILE)
        return 0

    # ── 2. Canonicalize SMILES for query ──
    smi_map = {}
    for smi in smiles_list:
        can = canonicalize(smi)
        smi_map[can] = smi  # canonical → original

    unique_can = list(smi_map.keys())
    log(f"   Unique canonical SMILES: {len(unique_can)}")

    # ── 3. Concurrent search ──
    log(f"🔍 Querying ASKCOS buyables/search at {askcos_base_url()} (workers={WORKERS})...")
    t0 = time.time()

    buyable_results = {}   # original_smi → list of supplier dicts
    no_supplier_smis = []  # SMILES with CAS but no suppliers
    errors = []

    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        futures = {executor.submit(search_single, can): can for can in unique_can}
        done_count = 0
        for future in as_completed(futures):
            done_count += 1
            can = futures[future]
            orig = smi_map[can]
            try:
                result = future.result()
                suppliers = result.get("suppliers", [])
                error = result.get("error")

                if error:
                    # A lookup that ERRORED is not a molecule "without a supplier": its buyability
                    # is UNKNOWN. Adding it to both lists made the counters contradict themselves
                    # (total=2, no_supplier=2, errors=2 -> askcos_total_mismatch) and, worse, made
                    # stage2b_prepare.py build a fallback scope out of molecules ASKCOS never
                    # answered for. The two states are mutually exclusive. (15th external review.)
                    errors.append({"smiles": orig, "error": error})
                elif suppliers:
                    buyable_results[orig] = suppliers
                else:
                    no_supplier_smis.append(orig)

            except Exception as e:
                errors.append({"smiles": orig, "error": str(e)})

            if done_count % 50 == 0:
                elapsed = time.time() - t0
                log(f"   {done_count}/{len(unique_can)} ({elapsed:.1f}s) | "
                    f"buyable: {len(buyable_results)}, no_supplier: {len(no_supplier_smis)}")

    elapsed = time.time() - t0
    log(f"✅ Query done in {elapsed:.1f}s")
    log(f"   Buyable: {len(buyable_results)}/{len(smiles_list)} "
        f"({100*len(buyable_results)/len(smiles_list):.1f}%)")
    log(f"   No supplier (retained separately): {len(no_supplier_smis)}")
    if errors:
        log(f"   Errors: {len(errors)}")

    # ── 4/5/6. Publish -- but never destroy a usable payload with a worse one ──
    # Until the 14th external review this wrote straight over buyables_check.json, so a transient
    # ASKCOS failure during a re-query replaced a complete result with an `errors>0` one and the
    # stage then blocked on `askcos_errors_present`. Decide first, write once.
    new_payload = {
        "total": len(smiles_list),
        "buyable": len(buyable_results),
        "no_supplier": len(no_supplier_smis),
        "errors": len(errors),
        "elapsed_seconds": round(elapsed, 1),
        "buyable_results": buyable_results,
        "no_supplier_smiles": no_supplier_smis,
        "errors_detail": errors,
    }
    expected = cas_json_smiles(CAS_FILE)
    new_problems = buyables_content_problems(new_payload, expected or None)
    # NOTE on data safety: the REUSE short-circuit above is the single guard that keeps a good
    # payload alive -- whenever the existing payload still describes this batch, this step returns
    # before querying, so a later failed query cannot overwrite anything. Reaching this line means
    # there was NO usable payload to protect (a fresh batch, a stale one, or an explicit refresh
    # after deleting the file), so the current state is published and, if it is unusable, it is
    # published LOUDLY rather than silently trusted.
    if new_problems:
        # Publish (so the state is visible and the validator can refuse it), report loudly, and EXIT
        # NON-ZERO: returning 0 here let an orchestrator carry on and start the multi-hour fallback
        # scans against a batch that can never validate. (15th external review, 2026-09-28.)
        log("❌ the new ASKCOS result is NOT usable (%s); publishing it so the current state is "
            "visible and the validator can refuse it" % ", ".join(new_problems))
        _publish_buyables(out_dir, new_payload)
        log(f"📄 Full details: {detail_path}")
        log("=" * 50)
        log("Stage 2b ASKCOS step FAILED -- do NOT prepare a fallback plan or start any scan.")
        log("  Errors: %d of %d molecule(s); no-supplier: %d" % (len(errors), len(smiles_list),
                                                                 len(no_supplier_smis)))
        log("=" * 50)
        return 2
    _publish_buyables(out_dir, new_payload)
    log(f"📄 Full details: {detail_path}")
    log(f"📄 Buyable list: {out_dir / 'buyable_smiles.txt'}")
    log(f"📄 No-supplier list: {out_dir / 'no_supplier_smiles.txt'}")

    # ── 7. Preserve Stage 2 boundaries ──
    # no_supplier_smiles.txt remains an optional Stage 3 candidate input.
    # Stage 2/no_cas.txt means only “CAS lookup found no CAS” and is immutable here.
    new_count = 0
    log("🔀 No-supplier SMILES retained separately; Stage 2 no_cas.txt unchanged")

    # ── 8. Summary ──
    print()
    log("=" * 50)
    log("Stage 2b complete!")
    log(f"  📦 Buyable: {len(buyable_results)}/{len(smiles_list)} ({100*len(buyable_results)/len(smiles_list):.1f}%)")
    log(f"  🔀 Optional ASKCOS candidates (Stage 2 not rewritten): {len(no_supplier_smis)}")
    log(f"  📂 Output directory: {out_dir}")
    log("=" * 50)

if __name__ == "__main__":
    # sys.exit(): main() returning 2 used to be DISCARDED, so a completely failed ASKCOS step still
    # exited 0 and the orchestrator carried on to the multi-hour fallback scans.
    # (15th external review, 2026-09-28.)
    sys.exit(main())
