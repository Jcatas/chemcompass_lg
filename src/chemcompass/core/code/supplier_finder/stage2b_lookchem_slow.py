#!/usr/bin/env python3
"""
Stage 2b: LookChem slow scraper (anti-ban strategy)
- random 15-40s interval
- pause 10min every 50 CAS
- extract supplier info + FOB price + minimum order quantity

Usage:
    python3 code/supplier_finder/stage2b_lookchem_slow.py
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
import random
from pathlib import Path
from datetime import datetime
from collections import defaultdict

import requests

CAS_FILE = WORK_DIR / "02_cas/cas.json"
OUT_DIR = WORK_DIR / "02_cas/suppliers"
SEARCHDATA_URL = "https://www.lookchem.com/newsell/searchdata.aspx?key={}"
SUPPLIER_URL = "https://www.lookchem.com/newsell/search.aspx?key={}"
BATCH_SIZE = 50
PAUSE_SEC = 600  # 10min
MIN_DELAY, MAX_DELAY = 15, 40
TIMEOUT = 20
PROGRESS_FILE = OUT_DIR / "lookchem_slow_progress.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

def log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)

def parse_supplier_page(html: str) -> list[dict]:
    """Parse LookChem /newsell/search.aspx page for supplier + price data."""
    suppliers = []

    # Split into supplier blocks
    blocks = re.split(r'<div class="sf_box"|<div class="supplier', html)
    if len(blocks) <= 1:
        blocks = re.split(r'(?=<div[^>]*class="[^"]*sup[^"]*")', html)

    for block in blocks:
        # Company name
        name_m = re.search(r'<h3[^>]*>\s*(?:<a[^>]*>)?\s*([^<]{3,80})\s*(?:</a>)?\s*</h3>', block)
        if not name_m:
            name_m = re.search(r'Company Name[:\s]*</td>\s*<td[^>]*>([^<]+)', block, re.DOTALL)

        # FOB Price
        fob_m = re.search(r'FOB Price[:\s]*</td>.*?USD\s*\$?\s*([\d.,\-]+[\d.,\-]*)', block, re.DOTALL | re.IGNORECASE)
        if not fob_m:
            fob_m = re.search(r'FOB Price.*?USD\s*\$?\s*([\d.,\-]+)', block, re.DOTALL | re.IGNORECASE)

        # Min Order
        min_m = re.search(r'Min\.?Order[:\s]*</td>\s*<td[^>]*>([^<]+)', block, re.DOTALL)

        if name_m:
            name = re.sub(r'<[^>]+>', '', name_m.group(1)).strip()
            name = re.sub(r'\s+', ' ', name)
            if name and len(name) > 2:
                fob = fob_m.group(1).strip() if fob_m else ""
                min_order = min_m.group(1).strip() if min_m else ""
                if min_order:
                    min_order = re.sub(r'<[^>]+>', '', min_order).strip()
                suppliers.append({
                    "company": name,
                    "fob_price_usd": fob,
                    "min_order": min_order,
                })

    # Fallback: try broader pattern matching
    if not suppliers:
        fobs_all = re.findall(r'FOB Price[:\s]*USD\s*\$?\s*([\d.,\-]+[\d.,\-]*)', html, re.DOTALL | re.IGNORECASE)
        mins_all = re.findall(r'Min\.?Order[:\s]*</td>\s*<td[^>]*>([^<]+)', html, re.DOTALL)
        names_all = re.findall(r'<h3[^>]*>\s*(?:<a[^>]*>)?\s*([^<]{3,80})\s*(?:</a>)?\s*</h3>', html)
        # Filter out product names (keep only company-like names)
        company_names = [n.strip() for n in names_all
                         if not any(kw in n.lower() for kw in ['search', 'product', 'lookchem', 'cas', 'fob', 'order'])]
        for i, name in enumerate(company_names):
            fob = fobs_all[i] if i < len(fobs_all) else ""
            min_o = mins_all[i] if i < len(mins_all) else ""
            suppliers.append({
                "company": re.sub(r'\s+', ' ', name),
                "fob_price_usd": fob.strip(),
                "min_order": re.sub(r'<[^>]+>', '', min_o).strip(),
            })

    return suppliers

def fetch_cas(session: requests.Session, cas: str) -> dict:
    """Fetch LookChem supplier data for a CAS number."""
    try:
        # Step 1: SearchData page
        ref_url = SEARCHDATA_URL.format(cas)
        r1 = session.get(ref_url, timeout=TIMEOUT)
        if r1.status_code != 200:
            return {"cas": cas, "status": r1.status_code, "suppliers": [], "error": f"searchdata HTTP {r1.status_code}"}

        # Check if any results
        count_m = re.search(r'Suppliers\s*\((\d+)\)', r1.text)
        if not count_m or count_m.group(1) == "0":
            return {"cas": cas, "status": 200, "supplier_count": 0, "suppliers": []}

        # Step 2: Supplier page with Referer
        session.headers["Referer"] = ref_url
        r2 = session.get(SUPPLIER_URL.format(cas), timeout=TIMEOUT, allow_redirects=True)

        # Check for real captcha
        if "verification code" in r2.text.lower() and "robot.jpg" in r2.text.lower():
            return {"cas": cas, "status": 503, "suppliers": [], "error": "captcha"}

        if r2.status_code != 200:
            return {"cas": cas, "status": r2.status_code, "suppliers": [], "error": f"supplier HTTP {r2.status_code}"}

        suppliers = parse_supplier_page(r2.text)
        return {"cas": cas, "status": 200, "supplier_count": int(count_m.group(1)), "suppliers": suppliers}

    except requests.Timeout:
        return {"cas": cas, "status": 0, "suppliers": [], "error": "timeout"}
    except Exception as e:
        return {"cas": cas, "status": 0, "suppliers": [], "error": str(e)}

def save_progress(results: dict, done_count: int):
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(PROGRESS_FILE, "w") as f:
        json.dump({"done": done_count, "results": results}, f, ensure_ascii=False)

def load_progress() -> tuple[dict, int]:
    if PROGRESS_FILE.exists():
        with open(PROGRESS_FILE) as f:
            data = json.load(f)
        return data.get("results", {}), data.get("done", 0)
    return {}, 0

def main():
    # ── 1. Load CAS ──
    with open(CAS_FILE) as f:
        cas_data = json.load(f)

    cas_to_smiles = defaultdict(list)
    for smi, cas_list in cas_data.items():
        for cas in cas_list:
            cas_to_smiles[cas].append(smi)

    unique_cas = list(cas_to_smiles.keys())
    total = len(unique_cas)

    # ── 2. Session with homepage visit ──
    session = requests.Session()
    session.headers.update(HEADERS)
    try:
        session.get("https://www.lookchem.com/", timeout=15)
        log("Session initialized (homepage visited)")
    except Exception as e:
        log(f"WARNING: Homepage visit failed: {e}")

    # ── 3. Resume ──
    results, start_idx = load_progress()
    if start_idx > 0:
        log(f"Resuming from CAS {start_idx}/{total}")
    else:
        log(f"{total} unique CAS | {MIN_DELAY}-{MAX_DELAY}s delay | pause {PAUSE_SEC // 60}min every {BATCH_SIZE}")
        est = total * (MIN_DELAY + MAX_DELAY) / 2 + (total // BATCH_SIZE) * PAUSE_SEC
        log(f"Estimated: {est / 3600:.1f}h")

    t0 = time.time()
    found_count = sum(1 for r in results.values() if r.get("suppliers"))

    for i in range(start_idx, total):
        cas = unique_cas[i]
        done = i + 1

        # Pause every BATCH_SIZE
        if done > start_idx + 1 and (done - start_idx) % BATCH_SIZE == 0:
            pause_min = PAUSE_SEC // 60
            log(f"PAUSING {pause_min}min... (done {done}/{total}, found {found_count})")
            save_progress(results, done)
            time.sleep(PAUSE_SEC)
            # Refresh session
            try:
                session.get("https://www.lookchem.com/", timeout=15)
            except Exception:
                pass
            log("Resuming...")

        # Random delay
        delay = random.uniform(MIN_DELAY, MAX_DELAY)
        time.sleep(delay)

        result = fetch_cas(session, cas)
        results[cas] = result
        if result.get("suppliers"):
            found_count += 1

        elapsed = time.time() - t0
        if done % 10 == 0:
            rate = done / elapsed if elapsed > 0 else 0
            eta = (total - done) / rate if rate > 0 else 0
            n_sup = result.get("supplier_count", len(result.get("suppliers", [])))
            log(f"  [{done}/{total}] {elapsed / 60:.1f}min | {cas} → {n_sup} suppliers | "
                f"found={found_count} | eta={eta / 60:.1f}min")

    # ── 4. Save final ──
    save_progress(results, total)

    smi_suppliers = defaultdict(list)
    for cas, r in results.items():
        for smi in cas_to_smiles[cas]:
            for s in r.get("suppliers", []):
                smi_suppliers[smi].append({**s, "cas": cas})

    out_path = OUT_DIR / "lookchem_slow_results.json"
    with open(out_path, "w") as f:
        json.dump({
            "total_cas": total,
            "cas_with_suppliers": sum(1 for r in results.values() if r.get("suppliers")),
            "smi_with_suppliers": len(smi_suppliers),
            "suppliers_by_smi": dict(smi_suppliers),
        }, f, ensure_ascii=False, indent=2)

    elapsed = time.time() - t0
    log(f"DONE in {elapsed / 60:.1f}min")
    log(f"  CAS with suppliers: {sum(1 for r in results.values() if r.get('suppliers'))}/{total}")
    log(f"  SMILES with suppliers: {len(smi_suppliers)}")
    log(f"  Output: {out_path}")

    PROGRESS_FILE.unlink(missing_ok=True)

if __name__ == "__main__":
    main()
