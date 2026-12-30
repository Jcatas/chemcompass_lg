#!/usr/bin/env python3
"""ChemCompass Pipeline Observer — monitor stage progress, optional auto-advancement.
All output is also written to pipeline_observer.log.

Usage:
  python3 code/shared/pipeline_observer.py                        # status only
  python3 code/shared/pipeline_observer.py --watch                # continuous monitoring
  python3 code/shared/pipeline_observer.py --auto                 # auto-advance next stage
  python3 code/shared/pipeline_observer.py --auto --from stage5-conditions
  python3 code/shared/pipeline_observer.py --watch --auto         # full auto

Web services: use `--json` (one-shot, read-only, launches nothing and writes nothing) or `--watch`.
NEVER `--auto` from a web request -- it drives Hermes with full control (--yolo, --accept-hooks), which
lets an agent edit source files and run arbitrary shell commands. See docs/WEB_INTEGRATION.md.
"""
import os, sys, json, re, time, subprocess
from pathlib import Path

# ── Path bootstrap ───────────────────────────────────────────────────────
_CODE_ROOT = Path(__file__).resolve().parent.parent
if str(_CODE_ROOT / "shared") not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT / "shared"))
from _paths import bootstrap, CODE_ROOT, MODULES

bootstrap()

# PaRoutes Top-30 template library — the variable / placeholder / consumer table lives in
# `external_tools` so a console can name the variable instead of a bogus path (E2E finding 1).
from external_tools import resolve as resolve_tool
PAROUTES_TEMPLATES = Path(resolve_tool("CHEMCOMPASS_PAROUTES_TEMPLATES"))

from stage1_smiles import load_stage1_sources, validate_stage1_output
from stage2_cas import build_retry_plan, validate_stage2_output
from stage2b_common import validate_stage2b_outputs
from stage_monitor import (summarize_fallback_progress, read_run_state, pid_alive,
                             inspect_lock, lock_is_removable, reclaim_lock,
                             LOCK_LIVE, LOCK_MIDWRITE, LOCK_UNKNOWN)
# Completion contract shared with the CLI -- a stage with no no-CAS work is vacuously
# complete. The Observer used to call the raw validators directly, so it disagreed with
# `chemcompass.py status` on an all-CAS workspace and auto-advance retried forever.
from pipeline_contract import is_vacuous_stage
import auto_remediate as remed
from stage3_askcos import validate_stage3_output
from stage4_routes import validate_stage4_output
from stage5_conditions import validate_stage5_output
from stage6_format import validate_stage6_output
from stage7_paroutes import validate_stage7_output
from stage8_full_eval import validate_stage8_output
from pathlib import Path
from datetime import datetime

# ── Config ──
from _paths import PROJECT_ROOT, WORK_DIR
PROJ = PROJECT_ROOT          # legacy alias for existing references
LOG_FILE = WORK_DIR / "observer_run.log"

# ═══════════════════════════════════════════════
#  Global logger
# ═══════════════════════════════════════════════

def log(msg: str, end: str = "\n"):
    """Write to stdout and log file WITHOUT double-writing when stdout is already
    redirected to the log file (which is how observers are usually launched via
    `python3 pipeline_observer.py --auto >> observer_run.log 2>&1`).

    Detect redirect once at first call: check /proc/<pid>/fd/1 target; if it points
    at LOG_FILE, skip the manual append and only print() (which reaches the log
    through fd 1). Otherwise do both print() and append.
    """
    global _stdout_is_log_file
    try:
        cached = _stdout_is_log_file
    except NameError:
        try:
            target = os.readlink(f"/proc/{os.getpid()}/fd/1")
            cached = os.path.abspath(target) == os.path.abspath(LOG_FILE)
        except Exception:
            cached = False
        _stdout_is_log_file = cached
    print(msg, end=end, flush=True)
    if not cached:
        with open(LOG_FILE, "a") as f:
            f.write(msg + end)

# ═══════════════════════════════════════════════
#  Stage 2 — count validation
# ═══════════════════════════════════════════════

def _stage2_report():
    return validate_stage2_output(WORK_DIR / "01_smiles/all_smiles.csv", WORK_DIR / "02_cas")


def _stage2_count_ok():
    valid, _ = _stage2_report()
    return valid

# ═══════════════════════════════════════════════
#  Stage 2 — worker progress
# ═══════════════════════════════════════════════

def _stage2_progress():
    """Count completed CAS workers in the latest parallel run and report real-time query metrics
    including Local Cache, PubChem and Cactus fallback hits."""
    valid, report = _stage2_report()
    fail_rate = report.get("fail_rate", 0.0)
    # The threshold comes from the validator's report (1% strict / 20% web mode). A local copy
    # made the Observer block at 1% even in the mode the validator tolerates.
    threshold = report.get("fail_threshold", 0.01)
    if not valid and report.get("failed_count", 0):
        if fail_rate >= threshold:
            plan = build_retry_plan(WORK_DIR / "02_cas", report)
            return (f"CAS={report['cas_count']} | no-CAS={report['no_cas_count']} | "
                    f"failed={report['failed_count']} ({fail_rate:.2%} >= {threshold:.0%}) — BLOCKED")
        # auto-merge under-1% failed into no_cas.txt
        out = WORK_DIR / "02_cas"
        failed_file = out / "failed.txt"
        no_cas_file = out / "no_cas.txt"
        failed_smiles = {l.strip() for l in failed_file.read_text(encoding="utf-8").splitlines() if l.strip()}
        existing = {l.strip() for l in no_cas_file.read_text(encoding="utf-8").splitlines() if l.strip()}
        merged = sorted(existing | failed_smiles)
        no_cas_file.write_text("\n".join(merged) + "\n", encoding="utf-8")
        failed_file.write_text("", encoding="utf-8")
        # re-validate after merge
        valid, report = _stage2_report()
        if valid:
            return (f"CAS={report['cas_count']} | no-CAS={report['no_cas_count']} | "
                    f"auto-merged {len(failed_smiles)} failed ({fail_rate:.2%} < {threshold:.0%}) ✓")
        return f"CAS={report['cas_count']} | no-CAS={report['no_cas_count']} | merge failed"
    if valid:
        return f"CAS={report['cas_count']} | no-CAS={report['no_cas_count']} | strict partition validated"
    tmp = WORK_DIR / "tmp"
    cas_dirs = sorted(tmp.glob("cas_parallel_*/"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not cas_dirs:
        return "?"
    latest = cas_dirs[0]
    workers = [d for d in latest.iterdir() if d.is_dir() and d.name.startswith("worker_")]
    if not workers:
        return "?"
    
    total_workers = len(workers)
    done_workers = sum(1 for w in workers if (w / "cas.json").exists())
    
    # Real-time metrics aggregated from all active worker logs
    total_smis = 0
    queried_smis = 0
    structured_workers = []
    cache_hits = 0
    cactus_hits = 0
    pubchem_hits = 0
    no_cas_count = 0
    failed_count = 0
    
    import re
    for w_dir in workers:
        progress_file = w_dir / "progress.json"
        if progress_file.is_file():
            try: structured_workers.append(json.loads(progress_file.read_text()))
            except Exception: pass
        log_file = w_dir / "cas_search.log"
        if log_file.exists():
            try:
                content = log_file.read_text()
                
                # Extract total molecules assigned to this worker
                m_tot = re.search(r"Total unique molecules to query: (\d+)", content)
                if m_tot:
                    total_smis += int(m_tot.group(1))
                
                # Count current queries initiated
                queried_smis += len(re.findall(r"Querying molecule:", content))
                
                # Count various types of hits/outcomes
                c_hits = len(re.findall(r"\[CACHE\] CAS found", content))
                cache_hits += c_hits
                
                f_hits = len(re.findall(r"\[CACTUS FALLBACK\] CAS found", content))
                cactus_hits += f_hits
                
                all_found = len(re.findall(r"CAS found for", content))
                pubchem_hits += (all_found - c_hits - f_hits)
                
                no_cas_count += len(re.findall(r"No CAS found", content))
                failed_count += len(re.findall(r"Query failed", content))
            except Exception:
                pass
                
    total_hits = cache_hits + cactus_hits + pubchem_hits
    processed_smis = queried_smis # rough estimation or we can use: total_hits + no_cas_count + failed_count
    
    if total_smis == 0:
        return f"Workers: {done_workers}/{total_workers} ({done_workers*100//total_workers}%)"
        
    # Workers historically checkpointed progress only at startup and completion.
    # While they are running, their append-only query logs are the newer live
    # evidence; prefer them whenever they advance beyond the stale checkpoint.
    if structured_workers:
        assigned=sum(x.get("assigned",0) for x in structured_workers)
        processed=sum(x.get("processed",0) for x in structured_workers)
        statuses=",".join(sorted({x.get("status","?") for x in structured_workers}))
        if processed_smis <= processed:
            return f"Workers: {done_workers}/{total_workers} | structured: {processed}/{assigned} | status=" + statuses
    pct_done = processed_smis * 100 // total_smis
    return (f"Workers: {done_workers}/{total_workers} | "
            f"Molecules: {processed_smis}/{total_smis} ({pct_done}%) | "
            f"Hits: {total_hits} (Cache={cache_hits}, PubChem={pubchem_hits}, Cactus={cactus_hits}) | "
            f"No-CAS: {no_cas_count} | Failures: {failed_count}")


# ═══════════════════════════════════════════════
#  Stage 2b — suppliers progress
# ═══════════════════════════════════════════════

def _stage2b_progress():
    """Real-time Stage 2b progress: reads checkpoint files and run_state for live updates."""
    s_dir = WORK_DIR / "02_cas/suppliers"
    cas_file = WORK_DIR / "02_cas/cas.json"

    if not cas_file.exists():
        return "No cas.json"

    if not s_dir.exists():
        return "Suppliers: initializing..."

    askcos_file = s_dir / "buyables_check.json"
    lookchem_progress = s_dir / "lookchem_scan_progress.json"
    lookchem_results = s_dir / "lookchem_scan_results.json"
    chembook_progress = s_dir / "chemicalbook_slow_progress.json"
    chembook_results = s_dir / "chemicalbook_slow_results.json"

    # Check run_state for live process info
    run_state_file = s_dir / "run_state.json"
    live_info = []
    if run_state_file.is_file():
        try:
            state = json.loads(run_state_file.read_text())
            for source in ("lookchem", "chemicalbook"):
                entry = state.get(source, {})
                pid = entry.get("pid")
                if pid:
                    status = "alive" if pid_alive(pid) else "exited"
                    live_info.append(f"{source} PID={pid} {status}")
        except Exception:
            pass

    # ASKCOS buyables status
    askcos_done = askcos_file.exists()
    askcos_count = 0
    if askcos_done:
        try:
            ac = json.loads(askcos_file.read_text())
            askcos_count = len(ac.get("buyable_results", {}))
        except Exception:
            pass

    # Fallback scan progress
    fallback_lines = []
    for source, label in (("lookchem", "LookChem"), ("chemicalbook", "ChemBook")):
        prog_file = lookchem_progress if source == "lookchem" else chembook_progress
        final_file = lookchem_results if source == "lookchem" else chembook_results
        if final_file.exists():
            try:
                data = json.loads(final_file.read_text())
                processed = data.get("processed_cas", 0)
                total = data.get("total_cas", 0)
                counts = data.get("status_counts", {})
                retry = counts.get("transient_error", 0) + counts.get("parse_error", 0)
                blocked = counts.get("blocked", 0)
                line = f"{label}: {processed}/{total} done | success={counts.get('success',0)} no-hit={counts.get('not_found',0)}"
                # A transient failure is recoverable but NOT finished, and a blocked CAS needs an
                # operator. Showing only success/no-hit made a stalled batch look complete.
                if retry: line += f" | retryable={retry}"
                if blocked: line += f" | ⛔blocked={blocked} (operator action)"
                fallback_lines.append(line)
            except Exception:
                fallback_lines.append(f"{label}: done (parse error)")
        elif prog_file.exists():
            try:
                data = json.loads(prog_file.read_text())
                processed = data.get("processed_count", 0)
                results = data.get("results", {})
                success = sum(1 for r in results.values() if r.get("status") == "success")
                not_found = sum(1 for r in results.values() if r.get("status") == "not_found")
                fallback_lines.append(f"{label}: {processed} scanned | success={success} no-hit={not_found}")
            except Exception:
                fallback_lines.append(f"{label}: scanning...")
        else:
            fallback_lines.append(f"{label}: pending")

    # Build progress string. The union is reported FIRST: it is the only figure that may be
    # quoted ("how many molecules can I buy?"), and a reader watching the log should never
    # have to add the per-source numbers up by hand. Read-only -- see stage2b_common.
    parts = []
    try:
        from stage2b_common import three_source_stats, format_union_line
        parts.append(format_union_line(three_source_stats(s_dir)))
    except Exception as e:
        log(f"  [DEBUG-S2B] union stats unavailable: {e}")
    if askcos_done:
        parts.append(f"ASKCOS: {askcos_count} buyable")
    else:
        parts.append("ASKCOS: running...")

    parts.extend(fallback_lines)

    if live_info:
        parts.append("; ".join(live_info))

    return " | ".join(parts)


def _stage2b_ok():
    """Only terminal, parse-valid, unresolved-free source outputs complete Stage 2b."""
    return validate_stage2b_outputs(WORK_DIR / "02_cas/suppliers")[0]


# Above this many CAS the LAUNCH prompt passes the scope through the scanner's default (which IS
# the plan scope) instead of listing every CAS on the command line.
# ── Stage 2b: phase 1 (prepare) / phase 2 (derive + launch) ────────────────
# The 13th external review (2026-09-28) found the two phases interleaved in the LAUNCH prompt: the
# scan command was rendered from the plan as it stood BEFORE the agent ran stage2b_prepare.py, so
# a refresh of the plan (a re-queried ASKCOS payload changes which molecules are unbuyable) left the
# prompt carrying a command for the OLD scope -- querying CAS no longer in `fallback_cas` and
# missing the new ones. Preparing the plan and deriving the command from it are therefore strictly
# ordered, and the derivation happens at RUN TIME via stage2b_launch_hint.py.
# The same review found the binding check FAILING OPEN: its `except: pass` turned "this batch cannot
# be verified" into "verified". `_stage2b_plan_state()` now delegates to the shared, fail-closed
# `stage2b_common.plan_state()`.

def _stage2b_prepare_commands():
    """Phase 1 + the phase-2 entry point, as the numbered commands the launch agent must run.

    ``1a`` ASKCOS buyables, ``1b`` the fallback plan (only valid after 1a), ``1c`` the derivation of
    the launch command from the plan 1b just wrote. One implementation, used by the prompt AND by
    the missing/stale-plan branch of `_stage2b_scan_plan_text()`, so the instruction and the refusal
    cannot drift apart.
    """
    return [
        ("1a", "ASKCOS buyables -- fast, idempotent, always run it first",
         "python3 %s/stage2b_suppliers.py" % MODULES["supplier_finder"],
         "Reads %s/02_cas/cas.json, writes buyables_check.json + buyable_smiles.txt + "
         "no_supplier_smiles.txt under 02_cas/suppliers/. Idempotent: skips work if "
         "buyables_check.json is complete." % WORK_DIR),
        ("1b", "the fallback plan -- REQUIRED, and only valid AFTER 1a",
         "python3 %s/stage2b_prepare.py" % MODULES["supplier_finder"],
         "Reads buyables_check.json and writes 02_cas/suppliers/fallback_scan_plan.json "
         "(fallback_cas + fallback_cas_count + fallback_scope_sha256 + manifest_sha256 bound to the "
         "CURRENT CAS batch). Fast and idempotent, and it REFRESHES a stale plan, so always run it. "
         "Without this file the scanners fall back to the WHOLE CAS batch and the stage never "
         "validates (`<source>_stale_scope`)."),
        ("1c", "phase 2 -- derive the launch command from the plan you JUST wrote",
         "python3 %s/stage2b_launch_hint.py" % MODULES["supplier_finder"],
         "Read-only. Prints the ONE scan command for this round, derived from the CURRENT plan. "
         "Use that command VERBATIM -- never a scan command from an earlier round or from this "
         "prompt: sub-step 1b may have just refreshed the plan, and a command frozen before that "
         "describes the OLD scope. It exits 2 and prints the reason when the plan is missing, "
         "unreadable or not bound to this batch; in that case do NOT launch anything."),
    ]


def _stage2b_prepare_text():
    """Render phase 1 + the phase-2 entry point as the numbered commands to run, in order."""
    rows = []
    for label, title, command, note in _stage2b_prepare_commands():
        rows.append("Sub-step %s (%s):\n    %s\n    %s" % (label, title, command, note))
    return "\n".join(rows)


def _stage2b_plan_state(s_dir):
    """``(plan, problems)`` -- READ-ONLY, FAIL-CLOSED, delegated to the one shared implementation.

    The 12th-review version wrapped its binding checks in ``except: pass``, so a batch that could
    not be verified at all (an unreadable ``cas.json``, a malformed counter) came back as verified
    and the prompt rendered a launch command from an unverified plan. Here even the import/lookup
    failing is a problem. (13th external review, 2026-09-28.)
    """
    try:
        from stage2b_common import plan_state
    except Exception as exc:                       # noqa: BLE001 -- fail CLOSED
        return None, ["the plan binding cannot be checked (%s)" % type(exc).__name__]
    return plan_state(s_dir, WORK_DIR / "02_cas/cas.json")


def _stage2b_scan_plan_text():
    """Phase 2: the LAUNCH prompt must DERIVE the command, not carry one (read-only).

    A command rendered here would be frozen before sub-step 1b runs, and 1b may rewrite the plan
    (the plan is derived from the ASKCOS payload, and 1a may have re-queried it) -- the result is a
    command for the OLD scope that queries CAS no longer in ``fallback_cas`` and misses the new
    ones. So the block names ``stage2b_launch_hint.py``, which reads the CURRENT plan and is the
    single place that refuses when it is not bound to this batch.

    History of this block: the 11th review made the scope explicit, the 12th made the prompt produce
    the plan, and the 13th made the command's derivation happen AFTER the plan is written.
    """
    s_dir = WORK_DIR / "02_cas/suppliers"
    plan, plan_problems = _stage2b_plan_state(s_dir)
    head = ("  1) Derive the launch command AT RUN TIME from the plan on disk -- sub-step 1c above.\n"
            "     Use its output VERBATIM. Do NOT reuse a scan command printed earlier, and do NOT\n"
            "     start a scan of your own invention: the plan may have been refreshed by sub-step\n"
            "     1b, and a command fixed before that describes the OLD scope (it would query CAS\n"
            "     that are no longer in `fallback_cas` and miss the ones that are).\n")
    if plan_problems:
        return (head +
                "     RIGHT NOW there is no usable plan (" + "; ".join(plan_problems) + "), so\n"
                "     sub-step 1c WILL refuse (exit code 2). Run sub-steps 1a + 1b first, then 1c.\n"
                "     Launching anywhere without a bound plan makes the scanner fall back to the\n"
                "     WHOLE CAS batch and the result can never validate (`<source>_stale_scope`),\n"
                "     so the stage would loop for ever.\n"
                "  2) Exactly ONE source this round: 1c prints the first source that still owes\n"
                "     work. Never both at once -- they share run_state.json and the anti-ban policy\n"
                "     forbids concurrency.\n"
                "  3) Run the printed command in the background (start_new_session). It is LONG\n"
                "     (hours) and applies its own random 15-40 s delays -- do NOT pass any custom\n"
                "     delay flags.\n"
                "  4) Verify the log shows `... pending fallback CAS out of N selected`, with N as\n"
                "     printed by sub-step 1c; if that number differs, kill the process and report it\n"
                "     instead of letting it run.\n"
                "  5) Do NOT add `--cas` for any CAS outside `fallback_cas`, and do NOT use\n"
                "     `--force-retry` (that flag is for an operator retrying one blocked CAS by hand).")
    scope = [str(c) for c in (plan.get("fallback_cas") or [])]
    return (head +
            f"     The plan on disk right now is bound to this batch and covers {len(scope)} CAS\n"
            f"     (`fallback_cas_count`={plan.get('fallback_cas_count')}) -- but re-derive it after\n"
            "     1a + 1b anyway, because 1b rewrites it.\n"
            "  2) Exactly ONE source this round: 1c prints the first source that still owes work.\n"
            "     Never both at once -- they share run_state.json and the anti-ban policy forbids\n"
            "     concurrency.\n"
            "  3) Run the printed command in the background (start_new_session). It is LONG\n"
            "     (hours) and applies its own random 15-40 s delays -- do NOT pass any custom delay\n"
            "     flags.\n"
            f"  4) Verify the log shows `... pending fallback CAS out of {len(scope)} selected`; if\n"
            "     that number differs, kill the process and report it instead of letting it run.\n"
            "  5) Do NOT add `--cas` for any CAS outside `fallback_cas`, and do NOT use\n"
            "     `--force-retry` (that flag is for an operator retrying one blocked CAS by hand).")



# ═══════════════════════════════════════════════════════════════════════════
#  Post-completion hooks
# ═══════════════════════════════════════════════════════════════════════════
# Fired ONCE when a stage's check first reports "done". These WRITE derived
# artifacts, which is exactly why they must not live inside a check(): a check
# is called by `status`/`validate` too, and a read-only command has to leave the
# workspace byte-identical. Two separate bugs of that class were fixed in this
# release (Stage 4 persisted a manifest, Stage 5 created a directory).

_completed_seen = set()


def _stage2b_on_complete():
    """Persist the three-source supplier union statistics once Stage 2b finishes."""
    from stage2b_common import write_union_summary, format_union_line
    stats = write_union_summary(WORK_DIR / "02_cas/suppliers")
    log(f"  📊 {format_union_line(stats)}")
    if stats.get("errors"):
        log(f"  ⚠️  union report warnings: {stats['errors']}")
    log("  💾 supplier union summary → 02_cas/suppliers/supplier_union_summary.json")


STAGE_ON_COMPLETE = {"stage2b-suppliers": _stage2b_on_complete}


def _fire_completion_hooks(results):
    """Run each stage's post-completion hook exactly once, on the done transition.

    A stage already finished before the Observer started still fires (first observation
    IS the transition), which backfills the union report for a completed workspace.
    """
    for stage, status in results:
        nid = stage.get("node_id")
        if status != "done" or nid in _completed_seen:
            continue
        _completed_seen.add(nid)
        hook = STAGE_ON_COMPLETE.get(nid)
        if hook:
            try:
                hook()
            except Exception as e:
                # Reporting must never break the observer -- so the error path itself may not
                # depend on log() succeeding (log writes to LOG_FILE, which can be unwritable).
                try:
                    log(f"  ⚠️  completion hook for {nid} failed: {e}")
                except Exception:
                    pass


# ═══════════════════════════════════════════════
#  Stage 3 — ASKCOS live progress
# ═══════════════════════════════════════════════

def _stage2b_complete():
    return _stage2b_ok()


def _stage3_progress():
    if is_vacuous_stage("askcos", WORK_DIR): return "empty batch: every molecule has a CAS - nothing to do"
    if not _stage2b_complete(): return "TBD (waiting for strict Stage 2b completion)"
    root=WORK_DIR / "03_askcos_raw"; no_cas=WORK_DIR / "02_cas/no_cas.txt"
    try:
        state_path=root / "run_state.json"
        state=json.loads(state_path.read_text()) if state_path.is_file() else {}
        workers=Path(state.get("worker_root", "__none__"))
        ps=[]
        for p in workers.glob('w_*/progress.json'):
            try: ps.append(json.loads(p.read_text()))
            except (OSError, ValueError): pass
        if ps:
            processed=sum(int(x.get('processed',0)) for x in ps); assigned=sum(int(x.get('assigned',0)) for x in ps)
            success=sum(int(x.get('success',0)) for x in ps); failed=sum(int(x.get('failed',0)) for x in ps)
            now=time.time(); ages=[max(0, now-float(x.get('updated_at',now))) for x in ps]
            pid=state.get("pid"); active=pid_alive(pid) if pid else False
            run_status="active" if active else "stopped"
            return f"run={run_status} pid={pid or '?'} workers={len(ps)} | processed={processed}/{assigned} | success={success} failed={failed} | last_update={int(max(ages))}s"
    except Exception as exc: return f"run-state error: {exc}"
    if not no_cas.is_file(): return "TBD (waiting for Stage 2 no-CAS output)"
    ok,r=validate_stage3_output(no_cas,root)
    return f"validated={r['valid_count']}/{r['input_count']} | failed={len(r['failed'])} missing={len(r['missing'])}"


def _stage3_ok():
    if is_vacuous_stage("askcos", WORK_DIR): return True
    input_file=WORK_DIR / "02_cas/no_cas.txt"
    return input_file.is_file() and validate_stage3_output(input_file, WORK_DIR / "03_askcos_raw")[0]


# ═══════════════════════════════════════════════
#  Stage 4/5/6 — count + content validation
# ═══════════════════════════════════════════════

def _stage4_route_count():
    d=WORK_DIR / "04_routes"
    return len(list(d.glob("**/*_standardized_route.json"))) if d.exists() else 0

def _stage4_progress():
    if is_vacuous_stage("routes", WORK_DIR): return "empty batch: every molecule has a CAS - nothing to do"
    raw=WORK_DIR / "03_askcos_raw" / "askcos_results"; out=WORK_DIR / "04_routes"
    ok,r=validate_stage4_output(raw,out)
    state={}
    try:
        p=out/'run_state.json'
        if p.is_file(): state=json.loads(p.read_text())
    except (OSError, ValueError): pass
    status=state.get('status')
    if status:
        pid=state.get('pid'); live=pid_alive(pid) if pid else False
        return f"run={'active' if live and status=='running' else status} pid={pid or '?'} | validated={r['valid_count']}/{r['input_count']} | no-route={r['no_route_count']} failed={len(r['failed'])}"
    return f"validated={r['valid_count']}/{r['input_count']} | no-route={r['no_route_count']} failed={len(r['failed'])}"

def _stage4_ok():
    if is_vacuous_stage("routes", WORK_DIR): return True
    return validate_stage4_output(WORK_DIR / "03_askcos_raw/askcos_results", WORK_DIR / "04_routes")[0]

def _stage5_progress():
    if is_vacuous_stage("conditions", WORK_DIR): return "empty batch: every molecule has a CAS - nothing to do"
    out=WORK_DIR / "05_routes_with_conditions"; ok,r=validate_stage5_output(WORK_DIR / "04_routes",out)
    state={}; progress={}
    try:
        if (out/'run_state.json').is_file(): state=json.loads((out/'run_state.json').read_text())
        if (out/'progress.json').is_file(): progress=json.loads((out/'progress.json').read_text())
    except (OSError, ValueError): pass
    prefix=''
    if state.get('status'):
        pid=state.get('pid'); prefix=f"run={'active' if state.get('status')=='running' and pid_alive(pid) else state.get('status')} pid={pid or '?'} | "
    if state.get('status')=='running' and progress and progress.get('manifest_sha256') == state.get('manifest_sha256'):
        return prefix+f"work={progress.get('processed',0)}/{progress.get('assigned',0)} failed={progress.get('failed',0)} | published={r['valid_count']}/{r['input_count']} zero-recommendation={r['zero_recommendation_routes']}"
    return prefix+f"validated={r['valid_count']}/{r['input_count']} | zero-recommendation={r['zero_recommendation_routes']} failed={len(r['failed'])}"

def _stage5_expected_names():
    return [x['flat_name'] for x in (_stage5_manifest_records())]

def _stage5_manifest_records():
    try:
        p=WORK_DIR/'05_routes_with_conditions/input_manifest.json'
        return json.loads(p.read_text()).get('records',[]) if p.is_file() else []
    except (OSError,ValueError): return []

def _has_condition_recommendation(step):
    ci=step.get("condition_information", {})
    return bool(isinstance(ci,dict) and ci.get('conditions_extracted') is True and ci.get('condition_status')=='predicted_by_askcos_context_recommender' and isinstance(ci.get('recommendations'),list) and ci.get('reaction_smiles')==step.get('reaction_smiles'))

def _stage5_ok():
    if is_vacuous_stage("conditions", WORK_DIR): return True
    return validate_stage5_output(WORK_DIR / "04_routes", WORK_DIR / "05_routes_with_conditions")[0]

def _stage6_progress():
    if is_vacuous_stage("format", WORK_DIR): return "empty batch: every molecule has a CAS - nothing to do"
    source=WORK_DIR / '05_routes_with_conditions/flat'; out=WORK_DIR / '06_for_chemrstrategist'; ok,r=validate_stage6_output(source,out)
    state={}
    try:
        if (out/'run_state.json').is_file(): state=json.loads((out/'run_state.json').read_text())
    except (OSError,ValueError): pass
    prefix=''
    if state.get('status'):
        pid=state.get('pid'); prefix='run=%s pid=%s | '%('active' if state.get('status')=='running' and pid_alive(pid) else state.get('status'),pid or '?')
    return prefix+'validated=%d/%d | zero-recommendation=%d failed=%d'%(r['valid_count'],r['input_count'],r['zero_recommendation_payloads'],len(r['failed']))
def _stage6_ok():
    if is_vacuous_stage("format", WORK_DIR): return True
    return validate_stage6_output(WORK_DIR / '05_routes_with_conditions/flat', WORK_DIR / '06_for_chemrstrategist')[0]

def _stage7_report():
    return validate_stage7_output(WORK_DIR/'05_routes_with_conditions/flat',WORK_DIR/'01_smiles/all_smiles.csv',PAROUTES_TEMPLATES,WORK_DIR/'07_paroutes_all_steps',strict_enrichment=True)
def _stage7_ok():
    if is_vacuous_stage("paroutes", WORK_DIR): return True
    return _stage7_report()[0]
def _stage7_progress():
    if is_vacuous_stage("paroutes", WORK_DIR): return "empty batch: every molecule has a CAS - nothing to do"
    ok,r=_stage7_report();out=WORK_DIR/'07_paroutes_all_steps';state={}
    try:
        if (out/'run_state.json').is_file():state=json.loads((out/'run_state.json').read_text())
    except (OSError,ValueError):pass
    prefix=''
    if state.get('status'):
        pid=state.get('pid');prefix='run=%s pid=%s | '%('active' if state.get('status')=='running' and pid_alive(pid) else state.get('status'),pid or '?')
    return prefix+'classified=%d/%d | accepted=%d rejected=%d invalid=%d'%(r['accepted_count']+r['rejected_count'],r['input_count'],r['accepted_count'],r['rejected_count'],len(r['invalid']))

# ═══════════════════════════════════════════════
#  Stage 8 — prerequisite check
# ═══════════════════════════════════════════════

def _stage8_report():
    return validate_stage8_output(WORK_DIR/'07_paroutes_all_steps',WORK_DIR/'08_route_selector_pro')
def _stage8_prereq_ok():
    return _stage7_ok()
def _stage8_ok():
    if is_vacuous_stage("selector", WORK_DIR): return True
    return _stage8_report()[0]
def _stage8_progress():
    if is_vacuous_stage("selector", WORK_DIR): return "empty batch: every molecule has a CAS - nothing to do"
    ok,r=_stage8_report(); out=WORK_DIR/'08_route_selector_pro'; state={}; progress={}
    try:
        if (out/'run_state.json').is_file(): state=json.loads((out/'run_state.json').read_text())
        if (out/'progress.json').is_file(): progress=json.loads((out/'progress.json').read_text())
    except (OSError, ValueError): pass
    if state.get('status')=='running' and progress and progress.get('manifest_sha256') == state.get('manifest_sha256'):
        pid=state.get('pid'); prefix='run=%s pid=%s | '%('active' if pid and pid_alive(pid) else 'running',pid or '?')
        return prefix+'calls=%d/%d completed=%d failed=%d | responses_published=%d/%d'%(progress.get('processed',0),progress.get('assigned',0),progress.get('completed',0),progress.get('failed',0),r['response_count'],3*r['input_count'])
    return 'validated=%d routes | responses=%d/%d | top=%d invalid=%d'%(r['input_count'],r['response_count'],3*r['input_count'],r['top_count'],len(r['invalid']))


# ═══════════════════════════════════════════════
#  Stage definitions
# ═══════════════════════════════════════════════

def _stage1_manifest_path():
    return Path(os.environ.get("CHEMCOMPASS_STAGE1_MANIFEST", WORK_DIR / "01_smiles/source_manifest.json"))


def _stage1_ok():
    manifest = _stage1_manifest_path()
    expected_sources = None
    if manifest.is_file():
        try:
            input_root = os.environ.get("CHEMCOMPASS_STAGE1_INPUT_ROOT")
            expected_sources = {label for label, _ in load_stage1_sources(manifest, input_root)}
        except (OSError, ValueError, json.JSONDecodeError):
            return False
    return validate_stage1_output(WORK_DIR / "01_smiles/all_smiles.csv", expected_sources)[0]


def _stage1_progress():
    manifest = _stage1_manifest_path()
    expected_sources = None
    if manifest.is_file():
        try:
            expected_sources = {label for label, _ in load_stage1_sources(manifest, os.environ.get("CHEMCOMPASS_STAGE1_INPUT_ROOT"))}
        except (OSError, ValueError, json.JSONDecodeError):
            return "invalid source manifest"
    ok, summary = validate_stage1_output(WORK_DIR / "01_smiles/all_smiles.csv", expected_sources)
    if not ok:
        return "invalid: " + ", ".join(summary["errors"])
    return f"{summary['rows']} unique SMILES | {summary['multi_source']} multi-source | validated"


STAGES = [
    {"name": "Stage 1: SMILES",       "node_id": "stage1-smiles",
     "check": _stage1_ok, "progress": _stage1_progress},
    {"name": "Stage 2: CAS Lookup",   "node_id": "stage2-cas",
     "check": lambda: _stage2_count_ok(),
     "progress": lambda: _stage2_progress()},
    {"name": "Stage 2b: Suppliers",    "node_id": "stage2b-suppliers",
     "check": _stage2b_ok,
     "progress": lambda: _stage2b_progress()},
    {"name": "Stage 3: ASKCOS",       "node_id": "stage3-askcos",
     "check": lambda: _stage3_ok(), "progress": lambda: _stage3_progress()},
    {"name": "Stage 4: Route Extract", "node_id": "stage4-routes",
     "check": lambda: _stage4_ok(), "progress": lambda: _stage4_progress()},
    {"name": "Stage 5: Conditions",    "node_id": "stage5-conditions",
     "check": lambda: _stage5_ok(), "progress": lambda: _stage5_progress()},
    {"name": "Stage 6: Format",       "node_id": "stage6-format",
     "check": lambda: _stage6_ok(), "progress": lambda: _stage6_progress()},
    {"name": "Stage 7: PaRoutes",     "node_id": "stage7-paroutes",
     "check": _stage7_ok,
     "progress": lambda: _stage7_progress()},
    {"name": "Stage 8: Full Evaluation", "node_id": "stage8-selector",
     "check": _stage8_ok, "progress": _stage8_progress,
     "prereq": _stage8_prereq_ok},
]

# ═══════════════════════════════════════════════
#  Dynamic polling intervals
# ═══════════════════════════════════════════════

STAGE_INTERVALS = {
    "stage1-smiles": 120, "stage2-cas": 1800, "stage2b-suppliers": 180,
    "stage3-askcos": 1800, "stage4-routes": 120, "stage5-conditions": 1800,
    "stage6-format": 120, "stage7-paroutes": 120, "stage8-selector": 600,
}

def get_sleep_interval(results):
    for stage, status in results:
        if status == "pending":
            return STAGE_INTERVALS.get(stage["node_id"], 120)
    return 120

# ═══════════════════════════════════════════════
#  Stage executor — Agent handles ALL execution
#
#  Strategy: Agent writes a Python wrapper script that uses
#  subprocess.Popen(start_new_session=True) to launch the real
#  task. The wrapper exits immediately but the task survives
#  hermes chat session termination (PROVEN 2026-07-28).
#
#  Phase 1: Agent PREP + LAUNCH (hermes chat, ~30s)
#    → loads skill → validates env → writes wrapper → runs wrapper → "Job started"
#  Phase 2: Observer MONITOR (polling, ~1-2h)
#    → tracks .bak count / output files → detects completion
#  Phase 3: Agent VERIFY (hermes chat, ~30s)
#    → loads skill → runs validation checks → confirms/denies
#
#  Agent = FULL CONTROL (setup, launch, verify)
#  Observer = MONITOR (watch output, detect completion/ stall)
# ═══════════════════════════════════════════════

LONG_STAGES = {"stage2-cas", "stage2b-suppliers", "stage3-askcos", "stage5-conditions", "stage8-selector"}


def _call_hermes_agent(stage, purpose, extra_prompt=""):
    """Call hermes chat for a specific agent task. Returns (ok, elapsed_s)."""
    skill = stage["node_id"]
    # hermes chat does NOT inherit parent env → must pass WORK_DIR explicitly in the prompt
    workdir_directive = (
        f"ENVIRONMENT OVERRIDE — STRICT WORKSPACE DISCIPLINE: "
        f"Before running ANY chemcompass or pipeline command, "
        f"export CHEMCOMPASS_ROOT='{WORK_DIR}' AND export TMPDIR='{WORK_DIR}/tmp' in your shell. "
        f"Every file you (or any child process / wrapper / worker) create MUST live under {WORK_DIR}/. "
        f"This includes: stage outputs, CAS chunks, worker logs, run_state.json, progress.json, "
        f"resume pools, checkpoints, lock files, and any ad-hoc debug/intermediate data. "
        f"FORBIDDEN paths: /tmp/* (except the wrapper script itself, /tmp/hermes_stage_launcher.py, "
        f"which is only a launcher and produces no data), system temp dirs, workspace/, or any path "
        f"outside {WORK_DIR}/. If any pipeline subprocess writes outside {WORK_DIR}/, treat it as a bug — "
        f"stop and report instead of silently accepting the stray output. "
        f"Verify with: python3 -c 'from _paths import WORK_DIR; print(WORK_DIR)' "
        f"(with the code tree on PYTHONPATH: {CODE_ROOT}/shared) — must print {WORK_DIR}. "
        f"When you write any wrapper script, embed BOTH exports at the top of the wrapper's shell "
        f"or pass them explicitly into subprocess.Popen(env={{**os.environ, 'CHEMCOMPASS_ROOT': '{WORK_DIR}', 'TMPDIR': '{WORK_DIR}/tmp'}}) "
        f"— never rely on inheriting your own shell env because hermes chat will not pass them to the wrapper's workers. "
        f"In your final reply, list the absolute path of every directory you wrote into AND confirm each is under {WORK_DIR}/. "
    )
    prompt = (
        f"[{purpose}] Load the {skill} skill. "
        f"MANDATORY STEP 0 (do this BEFORE anything else, in this order): "
        f"(a) call `skill_view(name='{skill}')` and read the ENTIRE returned SKILL.md body — do not skim, do not stop after the description or the first section; "
        f"(b) if the skill's front-matter or footer lists `linked_files` (references/, templates/, scripts/, assets/), you MUST call `skill_view(name='{skill}', file_path=...)` for EVERY listed file and read each one in full; "
        f"(c) only after you have read SKILL.md AND every linked file may you proceed to the actual [{purpose}] task. "
        f"State explicitly at the top of your final reply which skill files you read (one line per file) — if you cannot list them, you did not finish Step 0. "
        f"Follow the skill's instructions for this task. "
        f"{workdir_directive}"
        f"IMPORTANT: You are running autonomously inside an Observer. "
        f"There is NO human available to answer questions. "
        f"NEVER ask for confirmation or clarification — make the most reasonable decision and proceed. "
        f"If a stage is already running, report that fact and do NOT restart it. "
        f"CODE SAFETY RULES: "
        f"(1) NEVER modify pipeline source code files (*.py) unless there is a confirmed bug that blocks execution. "
        f"(2) If you must modify code, ALWAYS create a backup first: cp <file> <file>.bak_$(date +%Y%m%d_%H%M%S). "
        f"(3) Report every code modification you make in your output: what file, what changed, why. "
        f"(4) Do NOT modify data files unless the skill explicitly instructs it. "
        f"{extra_prompt}"
    )
    cmd = ["hermes", "chat", "-q", prompt, "-s", skill, "--yolo", "--accept-hooks",
           "--max-turns", "12", "-Q"]
    log(f"  🤖 Agent [{purpose}]: hermes chat -s {skill} ...")
    t0 = time.time()
    try:
        result = subprocess.run(cmd, timeout=900, cwd=str(PROJ),  # Stage 3 ASKCOS launch needs >5min for validate_stage3_output on 3566 SMILES
                                capture_output=True, text=True)
        elapsed = time.time() - t0
        ok = result.returncode == 0
        log(f"  {'✅' if ok else '❌'} Agent [{purpose}] done ({elapsed:.0f}s)")
        
        # Write the Agent's output to observer.log and also show it on the console
        if result.stdout or result.stderr:
            log(f"\n==================== Agent [{purpose}] Output ====================")
            if result.stdout:
                log(result.stdout.strip())
            if result.stderr:
                log("\n--- stderr ---")
                log(result.stderr.strip())
            log("=================================================================\n")
            
        return ok, elapsed, result.stdout or ""
    except subprocess.TimeoutExpired as e:
        log(f"  ⏰ Agent [{purpose}] timed out (15min)")
        # Even on timeout, print any partial output that was produced
        if e.stdout or e.stderr:
            log(f"\n==================== Agent [{purpose}] Timeout Partial Output ====================")
            if e.stdout:
                log(e.stdout.decode('utf-8', errors='ignore').strip())
            if e.stderr:
                log("\n--- stderr ---")
                log(e.stderr.decode('utf-8', errors='ignore').strip())
            log("=================================================================\n")
        return False, 300, (e.stdout or b"").decode("utf-8", errors="ignore") if isinstance(e.stdout, bytes) else (e.stdout or "")
    except Exception as e:
        log(f"  ❌ Agent [{purpose}] error: {e}")
        return False, 0, ""


def run_stage_via_hermes(stage):
    """Execute one stage. Agent handles ALL execution through
    start_new_session wrapper (survives hermes chat exit).
    Short stages run directly; long stages run via background."""
    nid = stage["node_id"]

    if nid in LONG_STAGES:
        # Agent launches via start_new_session wrapper → survives session exit
        launch_prompt = (
            "Verify the environment is ready. Then launch the stage's command "
            "via a wrapper script that uses subprocess.Popen(start_new_session=True) "
            "so the task survives this session ending. "
            "IMPORTANT: in the wrapper, use 'python3' (base conda) "
            "as the Python executable, NOT sys.executable. The hermes venv lacks RDKit/requests. "
            "Step 1: write_file a wrapper script /tmp/hermes_stage_launcher.py "
            "with the exact command from the skill inside "
            f"subprocess.Popen([...], start_new_session=True, "
            f"stdout=open('{WORK_DIR}/logs/' + stage_name + '.log', 'a'), stderr=subprocess.STDOUT). Create {WORK_DIR}/logs first. "
            "Step 2: terminal('python3 /tmp/hermes_stage_launcher.py', timeout=15). "
            "Step 3: Report 'Job started' — do NOT wait for completion."
        )
        # stage2-cas resume hint (2026-08-12): if a previous run left completed
        # workers behind, the new run should reuse them via --resume_dir
        if nid == "stage2b-suppliers":
            # The scope is derived HERE and passed explicitly; the prompt never relies on the
            # scanner's default query set, never launches both sources at once, and states the
            # log line that proves the scope was honoured. (11th external review, 2026-09-27.)
            launch_prompt += (
                "\n\nSTAGE2B SPECIFIC — PHASE 1 (prepare the plan), then PHASE 2 (derive the "
                "launch command from that plan and spawn it):\n"
                + _stage2b_prepare_text() + "\n"
                "Sub-step 2 (the slow fallback scan — ONE source per round, command taken from "
                "sub-step 1c):\n"
                + _stage2b_scan_plan_text() + "\n"
                "Run sub-steps 1a, 1b and 1c IN THAT ORDER and use 1c's command verbatim. If ANY "
                "of them exits non-zero (1a exits 2 when the ASKCOS lookup failed, 1b refuses "
                "without a usable ASKCOS result, 1c refuses without a usable plan), report the "
                "refusal and exit WITHOUT launching anything -- a failed ASKCOS step means the "
                "slow scans would run for hours against a batch that can never validate. "
                "After sub-step 2 is spawned, report 'Job started' and exit. Do NOT wait for completion."
            )
        if nid == "stage2-cas":
            launch_prompt += (
                "\n\nRESUME HINT (Stage 2 only): if a directory "
                f"'{WORK_DIR}/tmp/cas_parallel_resume' exists and contains "
                "worker_*/cas.json subdirs, append '--resume_dir "
                f"{WORK_DIR}/tmp/cas_parallel_resume' to the cas_search_parallel.py "
                "command. This makes the new run skip already-classified SMILES "
                "instead of re-querying PubChem for them. Do NOT pass "
                "--resume_include_failed (most Stage-2 failures are transient "
                "PubChem circuit-cooldown errors, not real terminal failures)."
            )
        _call_hermes_agent(stage, "LAUNCH", launch_prompt)
    else:
        # Short stage: agent runs directly (completes within session)
        _call_hermes_agent(stage, "EXEC",
            f"Execute {stage['name']}. Follow the skill's CLI commands exactly.")


def _verify_stage_completion(stage):
    """After a stage completes: first run the deterministic validator, then call the agent for a result review.
    Review passes -> return True (may continue to the next stage); review fails -> return False (block)."""
    log(f"  ✅ Deterministic validator confirmed: {stage['name']}")

    # Call the agent for a result review
    ok, elapsed, stdout = _call_hermes_agent(stage, "REVIEW",
        "This stage has PASSED its deterministic validator. "
        "Your job is to REVIEW the output quality before the pipeline advances. "
        "Check: (1) output files exist and are non-empty, "
        "(2) sample a few records to confirm data looks reasonable, "
        "(3) report any anomalies or concerns. "
        "End your response with exactly one line: REVIEW_PASS or REVIEW_FAIL: <reason>.")

    # Parse REVIEW_PASS / REVIEW_FAIL from the agent output
    review_passed = ok and "REVIEW_PASS" in stdout
    review_failed = "REVIEW_FAIL" in stdout

    if review_passed:
        log(f"  🔍 Agent REVIEW passed for {stage['name']} ({elapsed:.0f}s), advancing...")
        return True
    elif review_failed:
        # Extract the failure reason
        for line in stdout.splitlines():
            if "REVIEW_FAIL" in line:
                log(f"  ⚠️ Agent REVIEW failed: {line.strip()}")
                break
        log(f"  🚫 {stage['name']}: blocking auto-advance until review passes")
        return False
    else:
        # Agent call failed, or the output contained no explicit verdict
        log(f"  ⚠️ Agent REVIEW inconclusive for {stage['name']} (ok={ok}), blocking auto-advance")
        return False

# ═══════════════════════════════════════════════
#  Status checks
# ═══════════════════════════════════════════════

def check_all_stages():
    """Three states extended to four:
      - done    : data validation passed
      - running : data not done, but the process is alive (dual channel: pgrep or run_state.json)
      - waiting : preconditions not satisfied
      - pending : idle, waiting to be launched
    """
    results = []
    for stage in STAGES:
        if stage["check"]():
            results.append((stage, "done"))
        elif stage.get("prereq") and not stage["prereq"]():
            results.append((stage, "waiting"))
        elif _is_stage_process_running(stage):
            results.append((stage, "running"))
        else:
            results.append((stage, "pending"))
    return results

def print_status(results):
    # hourglass for running, padlock for waiting: cleanly separates "in flight" from "blocked on a precondition"
    icons = {"done": "✅", "running": "⏳", "waiting": "🔒", "pending": "⬜"}
    labels = {"waiting": "blocked by prereq", "running": "running"}
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    lines = []
    lines.append("=" * 70)
    lines.append(f"  ChemCompass Observer Dashboard | {now}")
    lines.append("=" * 70)

    for stage, status in results:
        icon = icons.get(status, "?")
        progress_fn = stage.get("progress")
        progress_str = progress_fn() if progress_fn else ""
        label = labels.get(status, status)
        
        # 1. Main stage node (keeps the classic, clean look)
        lines.append(f"  [{icon}]  {stage['name']:<25s} [{label}]")
        
        # 2. Gracefully expand sub-branches in a tree layout
        if progress_str and progress_str != "?":
            # Split the parallel progress field
            parts = [p.strip() for p in progress_str.split(" | ")]
            
            # Aggregate sub-sections so the output does not get too long
            grouped_parts = []
            for i in range(0, len(parts), 2):
                grouped_parts.append(" | ".join(parts[i:i+2]))
                
            for idx, g in enumerate(grouped_parts):
                connector = "└── " if idx == len(grouped_parts) - 1 else "├── "
                lines.append(f"        {connector}{g}")

    lines.append("=" * 70)

    skipped = [s["name"] for s, st in results if st == "done"]
    if skipped and len(skipped) < len(results):
        lines.append(f"  ⏭️  Skipped: {', '.join(skipped)}")

    if sum(1 for _, s in results if s == "done") == len(results):
        lines.append(f"  🎉 All stages complete!")
        lines.append("")

    for line in lines:
        log(line)

def find_next_pending(results):
    """Treat running as occupied: do not relaunch, but do not skip either (it is the current resident stage for auto-advance)."""
    for i, (stage, status) in enumerate(results):
        if status == "running":
            # Already running, do not launch again; return this stage so the caller only observes and does not launch
            if all(s == "done" for _, s in results[:i]):
                return stage
        elif status == "pending":
            if all(s == "done" for _, s in results[:i]):
                return stage
        elif status == "waiting":
            if all(s == "done" for _, s in results[:i]):
                return None
    return None

# ═══════════════════════════════════════════════
#  Main loop — stall detection + smart relaunch
# ═══════════════════════════════════════════════

_last_launch = {}
_progress_snapshot = {}   # node_id → last progress value
_stall_count = {}          # node_id → consecutive stall checks
_verified_stages = set()   # node_ids that agent has verified
_skip_review = False         # --skip-review: skip agent review of already-done stages (fast launch mode)


def _handle_stage_completion(results):
    """Phase 3: When a stage transitions pending→done, agent validates output.
    A stage is marked in _verified_stages only if its review passes; otherwise the review is retried
    in the next round. In --skip-review mode everything counts as verified and the agent is not called.
    Returns: True means at least one new stage passed verification this round (the main loop should
    continue immediately to chain into the next stage)."""
    if _skip_review:
        for stage, status in results:
            if status == "done":
                _verified_stages.add(stage["node_id"])
        return False
    prev_results = getattr(_handle_stage_completion, "_prev_results", None)
    _handle_stage_completion._prev_results = results

    newly_verified = False
    if prev_results is None:
        # First check after restart: review any done stage that hasn't been verified yet
        for stage, status in results:
            nid = stage["node_id"]
            if status == "done" and nid not in _verified_stages:
                log(f"  🔍 {stage['name']}: already done, running review...")
                if _verify_stage_completion(stage):
                    _verified_stages.add(nid)
                    newly_verified = True
                else:
                    log(f"  🚫 {stage['name']}: agent review failed, will retry next cycle")
        return newly_verified

    prev_map = {s["node_id"]: st for s, st in prev_results}
    for stage, status in results:
        nid = stage["node_id"]
        prev_st = prev_map.get(nid)
        if prev_st == "pending" and status == "done" and nid not in _verified_stages:
            if _verify_stage_completion(stage):
                _verified_stages.add(nid)
                newly_verified = True
            else:
                log(f"  🚫 {stage['name']}: agent review failed, will retry next cycle")
    return newly_verified


def _get_progress_vals(stage):
    """Return current progress values as a tuple (done, total) or (None, None).
    Capable of parsing any classic 'done/total' format string."""
    fn = stage.get("progress")
    if not fn:
        return None, None
    prog = fn()
    if not prog or prog == "?" or "TBD" in prog:
        return None, None
    
    # Clean up multi-part strings (take the first part like '137/508')
    first_part = prog.split("|")[0].strip()
    # Strip prefixes like 'Workers: ', 'Molecules: ' etc.
    if ":" in first_part:
        # e.g., 'Molecules: 149/4065 (3%)' -> look for '/' containing item
        subparts = first_part.split()
        for sp in subparts:
            if "/" in sp:
                first_part = sp
                break
    try:
        # Extract main ratio 'done/total'
        ratio = first_part.split("(")[0].strip()
        parts = ratio.split("/")
        return int(parts[0]), int(parts[1])
    except Exception:
        return None, None


def _get_progress_for_stage(stage):
    """Return current progress value (int), or None if no progress fn."""
    done, _ = _get_progress_vals(stage)
    return done


# Stage node_id -> directory holding run_state.json (for short-lived stages with no pgrep pattern)
STAGE_RUN_STATE_DIR = {
    "stage4-routes":    WORK_DIR / "04_routes",
    "stage6-format":    WORK_DIR / "06_for_chemrstrategist",
    "stage7-paroutes":  WORK_DIR / "07_paroutes_all_steps",
    # stage1/2/2b/3/5/8 already have a pgrep pattern; but stage3/5/8 also write run_state.json as a second line of defence:
    "stage3-askcos":    WORK_DIR / "03_askcos_raw" / "_active_run",
    "stage5-conditions":WORK_DIR / "05_routes_with_conditions",
    "stage8-selector":  WORK_DIR / "08_route_selector_pro",
}

def _is_stage_process_running(stage):
    """Check if a stage's pipeline process is actually alive via pgrep.
    If there is no pgrep pattern, or pgrep finds nothing, fall back to checking run_state.json
    (status=running and the pid still alive)."""
    nid = stage["node_id"]
    patterns = {
        "stage2-cas": "cas_search_parallel.py",
        "stage2b-suppliers": ("stage2b_suppliers.py", "stage2b_lookchem_scan.py", "stage2b_chemicalbook_slow.py"),
        "stage5-conditions": "pipeline_conditions.py",
        "stage3-askcos": "askcos_parallel.py",
        # Stage 8 (v2026-08-12, aligned with the stage8-selector skill):
        # Authoritative entry point: chemcompass.py run --from selector -> subprocess runs run_stage8_full_eval.py
        # route_selector.py is the legacy DPS and is no longer used (see the stage8-selector skill)
        "stage8-selector": (
            "run_stage8_full_eval.py",     # official launcher (subprocess child of the hermes wrapper)
            "stage8_full_eval.py",         # in case someone starts it directly with python
            "stage8-selector",             # hermes chat -s stage8-selector as fallback
        ),
    }
    pat = patterns.get(nid)
    if not pat:
        # No pgrep pattern -> fall back to run_state.json
        state_dir = STAGE_RUN_STATE_DIR.get(nid)
        if state_dir:
            try:
                state = read_run_state(state_dir / "run_state.json")
            except Exception:
                state = None
            if isinstance(state, dict) and state.get("status") == "running":
                pid = state.get("pid")
                if pid and pid_alive(pid):
                    return True
        return None
    try:
        patterns = (pat,) if isinstance(pat, str) else pat
        for pattern in patterns:
            result = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=5)
            if result.returncode != 0:
                continue
            for pid in result.stdout.split():
                state = subprocess.run(
                    ["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True, timeout=5
                ).stdout.strip()
                # A stopped/suspended process (T) cannot advance a pipeline stage.
                if state and not state.startswith("T"):
                    return True
        return False
    except Exception:
        return None



def _auto_heal_check(stage):
    """Tiered self-healing check: detect problem -> classify -> Set A is auto-fixed (backup first) /
    Set B notifies the maintainer. Returns True if the problem was handled (or escalated), False if no problem."""
    nid = stage["node_id"]
    log_file = WORK_DIR / "logs" / f"{nid.replace('-', '_')}.log"
    # Special-case the two stage2b logs
    log_candidates = [log_file]
    if nid == "stage2b-suppliers":
        log_candidates = [WORK_DIR / "logs" / "stage2b_lookchem.log", WORK_DIR / "logs" / "stage2b_chemicalbook.log"]

    # Check whether the process is alive
    running = _is_stage_process_running(stage)
    if running:
        return False  # alive means no problem

    # Process is dead -> classify the error
    for lf in log_candidates:
        if not lf.exists():
            continue
        category, error_key, detail, fixable = remed.classify_error(
            nid, str(lf), checkpoint_exists=True
        )
        if category == "none":
            continue

        if category == "human_required":
            log(f"  🚨 [HUMAN REQUIRED] {stage['name']}: {detail}")
            log(f"     ⛔ Set B error — not auto-fixed; needs the maintainer")
            return True

        if category == "auto_fixable":
            log(f"  🔧 [AUTO-FIX] {stage['name']}: {detail}")
            # Back up the relevant files before fixing
            backup_targets = [str(lf)]
            # Back up the lock file
            for name, path, pid in remed.check_stale_locks():
                backup_targets.append(path)
            bdir, backed = remed.backup_before_fix(backup_targets, tag=f"{nid}_{error_key}")
            log(f"     💾 Backup complete: {bdir}")

            ok, msg = remed.attempt_auto_fix(nid, error_key, detail)
            if ok:
                log(f"     ✅ Auto-fixed: {msg}")
                # Allow relaunch after a successful fix
                _last_launch.pop(nid, None)
                _progress_snapshot.pop(nid, None)
                return False  # let _should_relaunch decide again
            else:
                log(f"     ❌ Auto-fix failed: {msg}")
                return True

    return False


def _seed_last_launch(results):
    """Pre-seed _last_launch for pending stages.
    If the stage's process is NOT actually running, allow immediate launch."""
    now_ts = time.time()
    for stage, status in results:
        if status == "pending":
            nid = stage["node_id"]
            prog = _get_progress_for_stage(stage)
            if prog is not None:
                running = _is_stage_process_running(stage)
                if running:
                    _last_launch[nid] = now_ts
                    _progress_snapshot[nid] = prog
                    log(f"  🔍 {stage['name']}: process alive ({prog} done), monitoring...")
                else:
                    # Don't seed _last_launch → _should_relaunch fires on next check
                    _progress_snapshot[nid] = prog
                    if prog > 0:
                        log(f"  💀 {stage['name']}: no process running ({prog} stale), will re-launch")


def _should_relaunch(stage):
    """Determine if a pending stage should be (re-)launched.
    - Never launched → yes
    - Progress is moving → no (process alive)
    - Progress stalled 3+ consecutive checks → yes (process dead)
    """
    nid = stage["node_id"]
    last = _last_launch.get(nid, 0)
    interval = STAGE_INTERVALS.get(nid, 120)
    now_ts = time.time()

    # Never launched
    if last == 0:
        return True

    if nid == "stage2b-suppliers":
        # Fix (2026-08-13): the original always returned False — it kept waiting even when the
        # process had never started. Changed: a live process -> do not resend (respect the circuit
        # breaker / slow external network); no process and 5 minutes without progress -> resend.
        running = _is_stage_process_running(stage)
        prog = _get_progress_for_stage(stage)
        prev_dbg = _progress_snapshot.get(nid)
        log(f"  [DEBUG-S2B] running={running}, prog={prog!r}, prev={prev_dbg!r}, last={last}, now-last={now_ts - last:.0f}s")
        if running is True:
            return False
        # running is False/None: if it is still very soon after last_launch (<5min), give the wrapper time to start
        if now_ts - last < 300:
            return False
        prog = _get_progress_for_stage(stage)
        prev = _progress_snapshot.get(nid)
        if prog is not None and prev is not None and prog == prev and now_ts - last >= 900:
            # 15 minutes without progress + no process -> genuinely dead, resend
            log(f"  💀 {stage['name']}: process died, no progress for 15min → re-launching")
            return True
        # No progress data accumulated yet, or last_launch is old (>15min) with prev==None; conservatively resend once
        if prog in (None, 0) or prev is None:
            if now_ts - last >= 900:
                log(f"  💀 {stage['name']}: no process, no progress tracker → re-launching")
                return True
        return False

    # Launched recently (< interval) — give it time
    if now_ts - last < interval:
        return False

    # Check stall
    prog = _get_progress_for_stage(stage)
    if prog is None:
        return now_ts - last >= interval * 3

    prev = _progress_snapshot.get(nid)
    if prev is not None and prog == prev:
        _stall_count[nid] = _stall_count.get(nid, 0) + 1
        if _stall_count[nid] >= 3:
            log(f"  ⚠️  {stage['name']}: stalled at {prog} for {_stall_count[nid]} checks → re-launching")
            _stall_count[nid] = 0
            return True
        if _stall_count[nid] == 1:
            log(f"  ⚠️  {stage['name']}: progress stuck at {prog} — process may have died")
        return False
    else:
        _stall_count[nid] = 0
        _progress_snapshot[nid] = prog
        return False


def _stuck_warning(stage):
    """Return a warning string if a stage appears stuck."""
    nid = stage["node_id"]
    sc = _stall_count.get(nid, 0)
    if sc >= 2:
        return f"(STUCK for {sc} checks — process may have died)"
    prog = _get_progress_for_stage(stage)
    if prog is None:
        last = _last_launch.get(nid, 0)
        interval = STAGE_INTERVALS.get(nid, 120)
        if time.time() - last > interval * 2:
            return "(no progress tracker — may have died silently)"
    return ""


_LOG_FAMILY = re.compile(r"^(stage\d+[a-z]?)(?=$|[-_.])")


def _log_stage_key(name):
    """Stage family key of a log / lock / node name: 'stage2', 'stage2b', 'stage8'.

    Used to decide whether a log file still has a live producer. The family (not the exact file
    name) is the coarsest match allowed, so a stage2b lock protects stage2b logs while a
    stage2-cas lock never protects -- or deletes -- them. The suffix letter must be followed by a
    separator: 'stage2-cas' is family stage2, not family stage2c.
    """
    n = str(name).strip().lower().replace("_", "-")
    m = _LOG_FAMILY.match(n)
    return m.group(1) if m else n


def _startup_cleanup():
    """Cleanup at startup (2026-08-12 maintainer rule): clear .locks/ + logs/ + reset observer in-memory state.
    Guarantees the observer starts against a clean environment, not polluted by leftovers of the previous run.
    Note: stage data artifacts (cas.json / all_smiles.csv / etc) are left untouched; only runtime state is cleared."""
    import shutil as _sh
    cleaned = {"locks": 0, "logs": 0, "state": 0}
    kept_logs = []

    # 1) Remove ONLY the locks the shared policy has PROVEN stale. A lock whose owner is alive
    #    is kept (a zombie worker may still be running); so is a lock we cannot judge -- one that
    #    is unreadable and younger than the grace period, or whose owner pid we are not allowed
    #    to signal. Deleting an unjudged lock is exactly how two workers end up inside one
    #    critical section (23rd-review P1-1): the judgement lives in stage_monitor.inspect_lock()
    #    so the observer, auto_remediate and StageLock.acquire can never disagree about it.
    locks_dir = WORK_DIR / ".locks"
    active_keys, kept = set(), []
    if locks_dir.is_dir():
        for lf in sorted(locks_dir.glob("*.lock")):
            info = inspect_lock(lf)
            if info["state"] == LOCK_LIVE:
                kept.append(f"{lf.name} (live pid {info['pid']})")
                active_keys.add(_log_stage_key(lf.stem))
                continue
            if info["state"] in (LOCK_MIDWRITE, LOCK_UNKNOWN):
                kept.append(f"{lf.name} ({info['state']}: {info['reason']})")
                active_keys.add(_log_stage_key(lf.stem))
                continue
            if not lock_is_removable(info):          # vanished between glob() and stat()
                continue
            # Re-judged and deleted INSIDE the reclaim guard: a lock another process took over
            # between our inspect_lock() above and this line is seen as live and kept (P1-1).
            ok, msg, _fresh = reclaim_lock(lf, expect=info)
            if ok:
                cleaned["locks"] += 1
            else:
                kept.append(f"{lf.name} (not removable: {msg})")
    # A stage whose run_state.json still names a live pid is active even without a lock file.
    for _nid, _state_dir in STAGE_RUN_STATE_DIR.items():
        try:
            _state = read_run_state(_state_dir / "run_state.json")
        except Exception:
            _state = None
        if isinstance(_state, dict) and _state.get("pid") and pid_alive(_state.get("pid")):
            active_keys.add(_log_stage_key(_nid))

    # 2) ROTATE logs/*.log (keep the files, clear the contents -- so the agent does not mistake
    #    old logs for this run's output). Rotation, not truncation: an observer restart used to
    #    empty the log of a worker that was still running, losing its diagnostics mid-job
    #    (23rd-review P2-4). A log with a live producer family is kept verbatim; the observer's
    #    own log is managed separately in main() and never touched here.
    logs_dir = WORK_DIR / "logs"
    if logs_dir.is_dir():
        archive = logs_dir / "archive"
        for lf in sorted(logs_dir.glob("*.log")):
            if "observer" in lf.stem.lower():
                continue                                  # observer's own log: separate lifecycle
            key = _log_stage_key(lf.stem)
            if key in active_keys:
                kept_logs.append(f"{lf.name} (active {key})")
                continue
            try:
                if time.time() - lf.stat().st_mtime < 900:
                    kept_logs.append(f"{lf.name} (written <15 min ago)")
                    continue
                archive.mkdir(parents=True, exist_ok=True)
                os.replace(lf, archive / f"{lf.name}.{time.strftime('%Y%m%d_%H%M%S')}")
                cleaned["logs"] += 1
            except Exception:
                kept_logs.append(f"{lf.name} (could not rotate)")

    # 3) Reset observer in-memory state (prevents leftovers in hot-reload scenarios)
    # Fix (2026-08-13): _last_launch is not cleared — it is restored from the on-disk run_state instead,
    # so an observer restart does not immediately resend LAUNCH and interrupt the wrapper the agent just
    # started. If the stage data directory holds a run_state.json with a pid, use its mtime as
    # last_launch; if not, but the stage already has output files, conservatively treat it as launched
    # 30 min ago (prevents an immediate relaunch).
    global _last_launch, _progress_snapshot, _stall_count, _verified_stages
    _last_launch.clear()
    _progress_snapshot.clear()
    _stall_count.clear()
    _verified_stages.clear()
    # Give stage2b a known last_launch sentinel: if ASKCOS buyable output already exists, conservatively
    # set it to 20 minutes ago, letting the observer stay calm for 20 min; if it is running the alive
    # check overrides this, otherwise a relaunch triggers after 15 min.
    stage2b_suppliers_dir = WORK_DIR / "02_cas/suppliers"
    if (stage2b_suppliers_dir / "buyables_check.json").exists():
        _last_launch["stage2b-suppliers"] = time.time() - 600  # 10 min ago
        log("  🔧 Stage 2b: pre-existing buyables output detected, seeded last_launch=now-10min")
    cleaned["state"] = 1

    log(f"  🧹 Startup cleanup: {cleaned['locks']} stale locks removed, "
        f"{cleaned['logs']} log files rotated, in-memory state reset")
    for _line in kept:
        log(f"     🔒 kept {_line}")
    for _line in kept_logs:
        log(f"     📄 kept {_line}")


def main():
    auto = "--auto" in sys.argv
    watch = "--watch" in sys.argv or auto
    global _skip_review
    _skip_review = "--skip-review" in sys.argv

    if "--json" in sys.argv:
        # ONE-SHOT, READ-ONLY machine-readable status (web-readiness review, 2026-09-28). This
        # branch must run BEFORE the log truncation below: a query must not write anything, and a
        # web backend polls this several times a minute. It also never launches an agent, so a web
        # service can hold a read-only view of the pipeline without holding `--auto`.
        from job_status import build_job_status, dumps
        from external_tools import status_detail
        entries = []
        for spec, state in check_all_stages():
            # `stage8-selector` is the Observer's node id; the canonical stage name is the part
            # after the number. The detail comes from the same authority the two CLIs use, so this
            # third surface cannot lose the variable a stage is missing either (G5).
            node_id = spec.get("node_id") or spec.get("stage") or ""
            entries.append({"stage": node_id, "state": state,
                            "detail": status_detail(node_id.split("-", 1)[-1], state == "done")})
        print(dumps(build_job_status(work_dir=WORK_DIR, stages=entries, module="pipeline")))
        return 0

    # Truncate log on each start (keeps it clean)
    with open(LOG_FILE, "w") as f:
        f.write("")

    _startup_cleanup()

    from_node = None
    for i, arg in enumerate(sys.argv):
        if arg == "--from" and i + 1 < len(sys.argv):
            from_node = sys.argv[i + 1]
            break

    log(f"\n{'#'*65}")
    log(f"#  ChemCompass Observer started")
    mode = []
    if auto: mode.append("auto")
    if watch: mode.append("watch")
    log(f"#  Mode: {' '.join(mode) if mode else 'status-only'}")
    log(f"#  Log:  {LOG_FILE}")
    log(f"{'#'*65}")

    if watch:
        log("🔭 Continuous monitoring (Ctrl+C to stop)")

    while True:
        results = check_all_stages()
        _fire_completion_hooks(results)

        if from_node:
            from_idx = next((i for i, (s, _) in enumerate(results) if s["node_id"] == from_node), None)
            if from_idx is not None:
                results = [(s, "done") if i < from_idx else (s, st) for i, (s, st) in enumerate(results)]
                from_node = None

        print_status(results)

        if auto:
            # Phase 3: Agent validates any stage that just completed
            # Maintainer rule (2026-08-12): Stage X review passes -> chain into Stage X+1 immediately, no interval sleep
            if _handle_stage_completion(results):
                log(f"  ⚡ Chain on completion: stage verified, re-check immediately")
                continue

            _seed_last_launch(results)
            next_stage = find_next_pending(results)
            # If next_stage is already running, only observe; do not run healing/launch
            next_stage_status = None
            if next_stage:
                for _s, _st in results:
                    if _s["node_id"] == next_stage["node_id"]:
                        next_stage_status = _st
                        break
            if next_stage and next_stage_status == "running":
                prog = _get_progress_for_stage(next_stage)
                warn = _stuck_warning(next_stage)
                log(f"  ⏳ {next_stage['name']}: running ({prog} done), monitoring... {warn}")
            elif next_stage:
                # Self-healing check: if the process died, try to fix it first, then decide whether to relaunch
                healed = _auto_heal_check(next_stage)
                if healed:
                    # Set B error or a failed fix — do not auto-advance any further
                    pass
                elif _should_relaunch(next_stage):
                    log(f"  🚀 Advancing: {next_stage['name']}")
                    _last_launch[next_stage["node_id"]] = time.time()
                    _progress_snapshot[next_stage["node_id"]] = _get_progress_for_stage(next_stage)
                    run_stage_via_hermes(next_stage)
                    # Maintainer rule (2026-08-12): chain on completion — after a successful launch,
                    # continue immediately into the next check round; do not sleep the interval;
                    # the interval only paces polling for in-flight stages.
                    log(f"  ⚡ Chain on completion: {next_stage['name']} launched, re-check immediately")
                    continue
                else:
                    prog = _get_progress_for_stage(next_stage)
                    warn = _stuck_warning(next_stage)
                    if prog is not None:
                        log(f"  ⏳ {next_stage['name']}: running ({prog} done), waiting... {warn}")
                    else:
                        log(f"  ⏳ {next_stage['name']}: already launched, waiting for output... {warn}")
            else:
                waiting_stages = [s for s, st in results if st == "waiting"]
                if waiting_stages:
                    first_waiting = waiting_stages[0]
                    first_idx = next(i for i, (s, _) in enumerate(results) if s["name"] == first_waiting["name"])
                    all_prev_done = all(s == "done" for _, s in results[:first_idx])

                    if all_prev_done and "Stage 8" in first_waiting["name"]:
                        # Stage 8 is the blocker → show prereq details
                        _stage8_prereq_ok()  # prints per-source pass/fail
                        log(f"  ⚠️  Stage 8 prereq NOT met — blocking auto-advance")
                    else:
                        log(f"  ⏳ Waiting for prerequisites: {', '.join(w['name'] for w in waiting_stages)}")
                if sum(1 for _, s in results if s == "done") == len(results):
                    log(f"  🎉 Pipeline complete. Observer signing off.")
                    break

        if not watch:
            break

        # Refresh results after potential stage launch (EXEC may have completed a stage)
        if auto:
            results = check_all_stages()
            _fire_completion_hooks(results)

        interval = get_sleep_interval(results)
        log(f"  ⏲️  Next check in {interval//60} min")

        # Chunked sleep with lightweight progress logging
        chunks = max(1, interval // 120)
        chunk_sec = interval / chunks
        for _ in range(chunks):
            time.sleep(chunk_sec)
            early_exit = False
            # Prefer reporting the running stage (the one actually in flight); only report the first pending if none is running
            target_stage = None
            for stage, status in results:
                if status == "running":
                    target_stage = (stage, status)
                    break
            if target_stage is None:
                for stage, status in results:
                    if status == "pending":
                        target_stage = (stage, status)
                        break
            if target_stage is not None:
                stage, status = target_stage
                fn = stage.get("progress")
                if fn:
                    now = datetime.now().strftime("%H:%M:%S")
                    progress = fn()
                    if progress and progress != "?":
                        log(f"  📊 [{now}] {stage['name']}: {progress}")
                # Only break early when stage is near completion (>=99%)
                done_val, total_val = _get_progress_vals(stage)
                if done_val is not None and total_val is not None:
                    if total_val > 0 and done_val >= total_val * 0.99:
                        if stage["check"]():
                            log(f"  ⚡ {stage['name']}: just completed! Breaking sleep early.")
                            early_exit = True
            if early_exit:
                break  # broke out of sleep → full re-check next loop

if __name__ == "__main__":
    sys.exit(main())

