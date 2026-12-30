#!/usr/bin/env python3
"""Safe sequential supplier fallback scanner for ASKCOS-unavailable molecules."""
from __future__ import annotations
import sys
from pathlib import Path

# Runnable directly: this is how the Observer's launch hint and the operator's recovery
# command start it, so it must work without a hand-set PYTHONPATH -- exactly like the four
# module CLIs. It used to die with `ModuleNotFoundError: No module named 'stage_monitor'`,
# which is what a copied hint command produced (E2E finding 4, 2026-09-29).
_CODE_ROOT = Path(__file__).resolve().parent.parent
for _d in ("shared", "chemistry_checker", "supplier_finder", "synthesis_planner",
           "route_selector"):
    _p = str(_CODE_ROOT / _d)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import argparse, json, random, re, shlex, time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import requests
from stage2b_common import (build_cas_manifest, classify_http_response, load_checkpoint, pending_cas,
                            scope_sha256, status_counts, write_checkpoint, fallback_source_state,
                            apply_attempts, RETRYABLE_STATUSES, MAX_SCAN_ATTEMPTS,
                            CONSECUTIVE_ERROR_STATUSES, scan_scope, scan_query_set, scan_todo,
                            scan_recovery_hint)
from stage_monitor import StageLock, read_run_state, write_run_state
from _paths import PROJECT_ROOT as PROJ, WORK_DIR; CAS_FILE=WORK_DIR/"02_cas/cas.json"; OUT_DIR=WORK_DIR/"02_cas/suppliers"
HEADERS={"User-Agent":"ChemCompass supplier availability research", "Accept":"text/html,application/xhtml+xml", "Accept-Language":"en-US,en;q=0.9"}
def log(x): print(f"[{datetime.now().strftime('%H:%M:%S')}] {x}",flush=True)
def classify_chemicalbook_page(http_status: int, text: str, suppliers: list[dict]) -> str:
    """A known product page with its supplier-list placeholder empty is a real no-hit."""
    base=classify_http_response(http_status,text)
    if suppliers: return "success"
    if base != "parse_error": return base
    if "ContentPlaceHolder1_ProvinceName" in text: return "not_found"
    return "parse_error"

def parse_cb(text):
    """Parse Company Name table rows; accept attributes/classes on the value td."""
    ans=[]
    pattern=r"Company Name:</td>\s*<td[^>]*>(.*?)(?=</td>)"
    for hit in re.finditer(pattern,text,re.S|re.I):
        cell=hit.group(1)
        name=re.sub(r"\s+"," ",re.sub(r"<[^>]+>","",cell)).strip().replace("&nbsp;", " ").strip()
        if len(name)>2 and name not in {item["company"] for item in ans}: ans.append({"company":name})
    return ans
def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--source",choices=("lookchem","chemicalbook"),required=True); ap.add_argument("--cas",action="append",default=[]); ap.add_argument("--delay-min",type=float,default=15); ap.add_argument("--delay-max",type=float,default=40); ap.add_argument("--checkpoint-every",type=int,default=5); ap.add_argument("--max-consecutive-errors",type=int,default=3); ap.add_argument("--max-items",type=int); ap.add_argument("--force-retry",action="store_true",help="with --cas: query these CAS even if blocked or out of automatic retry budget (operator override; nothing is forced automatically)"); a=ap.parse_args()
    if a.source=="lookchem": url,prog,final="https://www.lookchem.com/newsell/searchdata.aspx?key={}","lookchem_scan_progress.json","lookchem_scan_results.json"
    else: url,prog,final="https://www.chemicalbook.com/CASEN_{}.htm","chemicalbook_slow_progress.json","chemicalbook_slow_results.json"
    manifest=build_cas_manifest(CAS_FILE,OUT_DIR)
    # SCOPE (the CAS set the RESULT FILE describes; the validator recomputes exactly this) versus
    # QUERY SET (what this launch may touch). An explicit --cas narrows the query set only, so a
    # one-CAS manual retry cannot shrink the published scope/count. (10th external review.)
    try: plan=json.loads((OUT_DIR/"fallback_scan_plan.json").read_text(encoding="utf-8"))
    except (OSError,json.JSONDecodeError): plan=None
    scope=scan_scope(manifest,plan); queried=scan_query_set(manifest,a.cas,scope); unknown=set(queried)-set(manifest["unique_cas"])
    if unknown: raise SystemExit("unknown CAS: "+",".join(sorted(unknown)))
    lock=StageLock(WORK_DIR / ".locks" / f"stage2b_{a.source}.lock", f"stage2b_{a.source}", manifest["manifest_sha256"])
    lock.acquire()
    checkpoint=OUT_DIR/prog; results=load_checkpoint(checkpoint,manifest)
    if a.force_retry and not a.cas: raise SystemExit("--force-retry requires --cas <CAS>")
    _outside=[c for c in queried if c not in set(scope)]
    if _outside:
        # Anti-ban policy: the fallback scan covers the ASKCOS no-supplier subset. Querying beyond
        # it re-looks-up molecules ASKCOS already showed as buyable. Loud, because a silent widening
        # is how this shipped once. (11th external review, 2026-09-27.)
        log(f"{a.source}: WARNING this launch queries {len(_outside)} CAS OUTSIDE the fallback plan scope ({len(scope)}), e.g. {_outside[:3]}")
    todo=scan_todo(manifest,results,queried,force=bool(a.cas and a.force_retry))
    state_path=OUT_DIR / "run_state.json"
    previous={}
    try: previous=read_run_state(state_path,manifest["manifest_sha256"]) or {}
    except ValueError: previous={}
    previous.update({"run_id":previous.get("run_id", f"stage2b-{int(time.time())}"),"manifest_sha256":manifest["manifest_sha256"],a.source:{"pid":__import__("os").getpid(),"started_at":datetime.now(timezone.utc).isoformat(),"target_count":len(todo),"log":str(OUT_DIR / f"{a.source}_fallback.log")}})
    write_run_state(state_path,previous)
    if a.max_items is not None: todo=todo[:a.max_items]
    log(f"{a.source}: {len(todo)} pending fallback CAS out of {len(scope)} selected")
    sess=requests.Session(); sess.headers.update(HEADERS); consecutive=0
    for pos,cas in enumerate(todo,1):
        if pos>1: time.sleep(random.uniform(a.delay_min,a.delay_max))
        try:
            r=sess.get(url.format(cas),timeout=20); text=r.text; status=classify_http_response(r.status_code,text)
            if a.source=="lookchem":
                match=re.search(r"Suppliers\s*\((\d+)\)",text); count=int(match.group(1)) if match else 0
                if match: status="success" if count else "not_found"
                item={"status":status,"http_status":r.status_code,"supplier_count":count}
            else:
                suppliers=parse_cb(text)
                status=classify_chemicalbook_page(r.status_code, text, suppliers)
                item={"status":status,"http_status":r.status_code,"suppliers":suppliers}
        except requests.RequestException as e:
            # transient_error: automatic retry up to 3 times, exponential backoff
            item={"status":"transient_error","http_status":0,"error":str(e)}
            for retry in range(1, 4):
                wait = 30 * retry
                log(f"{a.source}: {pos}/{len(todo)} {cas} → transient_error, retry {retry}/3 in {wait}s")
                time.sleep(wait)
                try:
                    r=sess.get(url.format(cas),timeout=20); text=r.text; status=classify_http_response(r.status_code,text)
                    if a.source=="lookchem":
                        match=re.search(r"Suppliers\s*\((\d+)\)",text); count=int(match.group(1)) if match else 0
                        if match: status="success" if count else "not_found"
                        item={"status":status,"http_status":r.status_code,"supplier_count":count}
                    else:
                        suppliers=parse_cb(text)
                        if suppliers: status="success"
                        elif status=="success": status="parse_error"
                        item={"status":status,"http_status":r.status_code,"suppliers":suppliers}
                    if item["status"] not in ("transient_error",):
                        break
                except requests.RequestException as e2:
                    item={"status":"transient_error","http_status":0,"error":str(e2)}
        item=apply_attempts(results,cas,item)      # launch counter (shared with the tests)
        if item.get("attempts",0)>=MAX_SCAN_ATTEMPTS:
            log(f"{a.source}: {cas} → {item['status']}; attempt budget {item['attempts']}/{MAX_SCAN_ATTEMPTS} exhausted -- NOT retried automatically")
        results[cas]=item; consecutive=consecutive+1 if item["status"] in CONSECUTIVE_ERROR_STATUSES else 0
        if pos % a.checkpoint_every==0 or consecutive: write_checkpoint(checkpoint,manifest,results)
        log(f"{a.source}: {pos}/{len(todo)} {cas} → {item['status']}")
        if consecutive>=a.max_consecutive_errors:
            write_checkpoint(checkpoint,manifest,results); lock.release(); raise SystemExit("circuit breaker: checkpoint saved")
    write_checkpoint(checkpoint,manifest,results); by_smi=defaultdict(list)
    # Aggregate over the SCOPE, never over what this launch happened to query: a one-CAS manual
    # retry must republish the whole scope's accounting, or the validator sees a smaller
    # total_cas/scope and reports the stage incomplete. (10th external review, 2026-09-27.)
    subset={cas:results[cas] for cas in scope if cas in results}; counts=status_counts(subset)
    # suppliers_by_smi is the BUYABLE EVIDENCE and feeds the three-source union report, so it is
    # built from EVERY result we hold: an out-of-scope retry must not subtract a real hit from the
    # union. The counters above describe the SCOPE the validator recomputes; in the normal case
    # (results within the scope) the two coincide. (11th external review, 2026-09-27.)
    for cas,item in results.items():
        has=item.get("supplier_count",0)>0 or bool(item.get("suppliers"))
        if item.get("status")=="success" and has:
            for smi in manifest["cas_to_smiles"][cas]: by_smi[smi].append({"cas":cas,**item})
    payload={"source":a.source,"manifest_sha256":manifest["manifest_sha256"],"fallback_scope_sha256":scope_sha256(scope),"total_cas":len(scope),"processed_cas":len(subset),"status_counts":counts,"suppliers_by_smi":dict(by_smi),"smi_with_suppliers":len(by_smi),"completed_at":datetime.now(timezone.utc).isoformat()}
    (OUT_DIR/final).write_text(json.dumps(payload,ensure_ascii=False,indent=2,sort_keys=True),encoding="utf-8")
    unresolved=sum(counts.get(x,0) for x in ("blocked","transient_error","parse_error"))
    if unresolved or len(subset)!=len(scope):
        state=fallback_source_state(OUT_DIR,a.source)
        if len(subset)!=len(scope):
            log(f"{a.source}: {len(scope)-len(subset)} of {len(scope)} scoped CAS have no result yet -- re-launch without --cas to finish them")
        if state['retryable']:
            log(f"{a.source}: {len(state['retryable'])} CAS are retryable -- re-launch this scanner to retry them")
        if state['blocked']:
            # Anti-ban: never retried automatically. Give the operator the exact recovery action.
            log(f"{a.source}: {len(state['blocked'])} CAS need an OPERATOR DECISION (not retried automatically): "+", ".join(state['blocked'][:5]))
            # The FULL path, not just the file name: `python3 stage2b_lookchem_scan.py ...` is not a
            # command anybody can run from the repo root. (15th external review, same class as the
            # launch hint's arguments-only message.)
            # Quoted via shlex.join: an unquoted path breaks as soon as it contains a space.
            log("  recovery: " + scan_recovery_hint(a.source, __file__)
                + "   # retry one on demand")
            log(f"            or delete {OUT_DIR/prog} to re-look-up everything")
        lock.release(); raise SystemExit("scan incomplete; checkpoint retained")
    checkpoint.unlink(missing_ok=True); lock.release(); log(f"{a.source}: complete; {len(by_smi)} SMILES with fallback suppliers")
if __name__=="__main__": main()
