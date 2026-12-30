#!/usr/bin/env python3
"""
Stage 2b+ : ChemicalBook supplier scraper (supplements ASKCOS buyables)

Queries ChemicalBook for every CAS in cas.json and extracts supplier information.
Focuses on molecules that ASKCOS buyables missed.

Usage:
    python3 code/supplier_finder/stage2b_chemicalbook.py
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

from _paths import PROJECT_ROOT, WORK_DIR  # noqa: E402

import os
import json
import re
import sys
import time
from pathlib import Path
from datetime import datetime
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

CAS_FILE = WORK_DIR / "02_cas/cas.json"
ASKCOS_FILE = WORK_DIR / "02_cas/suppliers/buyables_check.json"
OUT_DIR = WORK_DIR / "02_cas/suppliers"
CB_URL = "https://www.chemicalbook.com/CASEN_{}.htm"
WORKERS = 5  # do not go too fast; be respectful of their servers
TIMEOUT = 20

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
}

def log(msg: str):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

def parse_suppliers(html: str) -> list[dict]:
    """Parse ChemicalBook CAS page HTML for supplier info."""
    suppliers = []
    # Each supplier block: <tbody> with Company Name:, Tel:, Website:
    blocks = re.split(r'<tbody>', html)
    for block in blocks:
        name_m = re.search(
            r'Company Name:</td>\s*<td>(?:<a[^>]*>)?(.*?)(?:</a>)?</td>',
            block, re.DOTALL
        )
        tel_m = re.search(
            r'Tel:</td>\s*<td>(.*?)</td>',
            block, re.DOTALL
        )
        web_m = re.search(
            r'(?:Website:</td>|href=")(https?://[^"]+)',
            block, re.DOTALL
        )
        if name_m:
            name = re.sub(r'<[^>]+>', '', name_m.group(1)).strip()
            name = re.sub(r'\s+', ' ', name)
            if name and len(name) > 2:  # filter garbage
                tel = ''
                if tel_m:
                    tel = re.sub(r'<[^>]+>', '', tel_m.group(1)).strip()
                    tel = re.sub(r'\s+', ' ', tel)
                web = web_m.group(1) if web_m else ''
                suppliers.append({
                    "company": name,
                    "phone": tel,
                    "website": web,
                })
    return suppliers

def fetch_cas(cas: str) -> dict:
    """Fetch ChemicalBook page for a CAS number."""
    url = CB_URL.format(cas)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        if resp.status_code != 200:
            return {"cas": cas, "status": resp.status_code, "suppliers": [], "error": f"HTTP {resp.status_code}"}
        suppliers = parse_suppliers(resp.text)
        return {"cas": cas, "status": 200, "suppliers": suppliers}
    except requests.Timeout:
        return {"cas": cas, "status": 0, "suppliers": [], "error": "timeout"}
    except Exception as e:
        return {"cas": cas, "status": 0, "suppliers": [], "error": str(e)}

def main():
    # ── 1. Load CAS data ──
    with open(CAS_FILE) as f:
        cas_data = json.load(f)

    # Map CAS → list of SMILES
    cas_to_smiles = defaultdict(list)
    for smi, cas_list in cas_data.items():
        for cas in cas_list:
            cas_to_smiles[cas].append(smi)

    unique_cas = list(cas_to_smiles.keys())
    log(f"📥 Loaded {len(unique_cas)} unique CAS from {len(cas_data)} SMILES")

    # ── 2. Load ASKCOS results to identify "no supplier" molecules ──
    askcos_no_supplier = set()
    if ASKCOS_FILE.exists():
        with open(ASKCOS_FILE) as f:
            askcos_data = json.load(f)
        askcos_no_supplier = set(askcos_data.get("no_supplier_smiles", []))
        log(f"   ASKCOS no-supplier SMILES: {len(askcos_no_supplier)}")

    # Identify CAS that correspond to ASKCOS no-supplier molecules
    rescue_cas = set()
    for smi in askcos_no_supplier:
        if smi in cas_data:
            for cas in cas_data[smi]:
                rescue_cas.add(cas)
    log(f"   Rescue CAS (ASKCOS no-supplier): {len(rescue_cas)}")

    # ── 3. Fetch all CAS from ChemicalBook ──
    log(f"🌐 Fetching ChemicalBook for {len(unique_cas)} CAS (workers={WORKERS})...")
    t0 = time.time()

    results = {}  # cas → result dict
    done = 0
    found = 0
    rescue_found = 0

    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        futures = {executor.submit(fetch_cas, cas): cas for cas in unique_cas}
        for future in as_completed(futures):
            done += 1
            cas = futures[future]
            try:
                result = future.result()
                results[cas] = result
                n = len(result.get("suppliers", []))
                if n > 0:
                    found += 1
                    if cas in rescue_cas:
                        rescue_found += 1
            except Exception as e:
                results[cas] = {"cas": cas, "status": 0, "suppliers": [], "error": str(e)}

            if done % 50 == 0:
                elapsed = time.time() - t0
                log(f"   {done}/{len(unique_cas)} ({elapsed:.1f}s) | "
                    f"hit: {found}, rescue: {rescue_found}")

    elapsed = time.time() - t0
    log(f"✅ Done in {elapsed:.1f}s")
    log(f"   CAS with ChemicalBook suppliers: {found}/{len(unique_cas)} ({100*found/len(unique_cas):.1f}%)")
    log(f"   Rescue CAS found: {rescue_found}/{len(rescue_cas)}")

    # ── 4. Re-map back to SMILES ──
    smi_suppliers = defaultdict(list)  # SMILES → list of supplier dicts
    for cas, result in results.items():
        for smi in cas_to_smiles[cas]:
            for s in result.get("suppliers", []):
                smi_suppliers[smi].append({**s, "cas": cas})

    # Count which SMILES got new data
    new_buyable = 0
    for smi in askcos_no_supplier:
        if smi in smi_suppliers and smi_suppliers[smi]:
            new_buyable += 1

    log(f"   SMILES with ChemicalBook suppliers: {len(smi_suppliers)}")
    log(f"   NEWLY rescued (ASKCOS no-supplier → CB has): {new_buyable}")

    # ── 5. Save results ──
    # 5a. Full dump
    cb_path = OUT_DIR / "chemicalbook_results.json"
    with open(cb_path, "w") as f:
        json.dump({
            "total_cas": len(unique_cas),
            "cas_with_suppliers": found,
            "smi_with_suppliers": len(smi_suppliers),
            "rescue_count": new_buyable,
            "elapsed_seconds": round(elapsed, 1),
            "results": {cas: {k: v for k, v in r.items() if k != "suppliers"}
                       for cas, r in results.items()},
            "suppliers_by_smi": dict(smi_suppliers),
        }, f, ensure_ascii=False, indent=2)
    log(f"📄 Full results: {cb_path}")

    # 5b. Rescue list: SMILES that ASKCOS missed but ChemicalBook found
    rescue_path = OUT_DIR / "chemicalbook_rescue.txt"
    rescue_count_written = 0
    with open(rescue_path, "w") as f:
        for smi in sorted(askcos_no_supplier):
            if smi in smi_suppliers and smi_suppliers[smi]:
                suppliers = smi_suppliers[smi]
                companies = [s["company"] for s in suppliers[:3]]
                f.write(f"{smi}\t{len(suppliers)} suppliers\t{' | '.join(companies)}\n")
                rescue_count_written += 1
    log(f"📄 Rescue list: {rescue_path} ({rescue_count_written} SMILES)")

    # 5c. Supplier summary by SMILES (all)
    summary_path = OUT_DIR / "chemicalbook_summary.txt"
    with open(summary_path, "w") as f:
        for smi in sorted(smi_suppliers.keys()):
            suppliers = smi_suppliers[smi]
            companies = [s["company"] for s in suppliers]
            f.write(f"{smi}\t{len(suppliers)} suppliers\t{' | '.join(companies[:5])}\n")
    log(f"📄 Summary: {summary_path} ({len(smi_suppliers)} SMILES)")

    # ── 6. Summary ──
    print()
    log("=" * 60)
    log("ChemicalBook crawl complete!")
    log(f"  🏪 Total CAS queried: {len(unique_cas)}")
    log(f"  📦 CAS with suppliers: {found} ({100*found/len(unique_cas):.1f}%)")
    log(f"  🧬 SMILES with suppliers: {len(smi_suppliers)}")
    log(f"  🆘 Newly rescued (ASKCOS no -> CB yes): {new_buyable}/{len(askcos_no_supplier)} ASKCOS-missed")
    log(f"  ⏱️  Elapsed: {elapsed:.1f}s")
    log("=" * 60)

if __name__ == "__main__":
    main()
