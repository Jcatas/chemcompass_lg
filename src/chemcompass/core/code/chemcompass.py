#!/usr/bin/env python3
"""ChemCompass CLI — end-to-end retrosynthetic pipeline orchestrator.

Usage:
  python3 code/chemcompass.py run [--from STAGE] [--to STAGE]
  python3 code/chemcompass.py status
  python3 code/chemcompass.py validate [--stage STAGE]
  ./code/chemcompass.sh run --from cas --to routes     # wrapper that sets PYTHONPATH

External tool locations (all env-overridable, see docs/CONFIGURATION.md):
  CHEMCOMPASS_ASKCOS_PYTHON        python binary of the ASKCOS env
  CHEMCOMPASS_ASKCOS_RECOMMENDER   dir holding batch_add_conditions.py
  CHEMCOMPASS_PAROUTES_TEMPLATES   PaRoutes Top-30 template library JSON

Stages (in pipeline order):
  smiles     Stage 1  — SMILES input (already in place, skip)
  cas        Stage 2  — CAS lookup via PubChem
  suppliers  Stage 2b — ChemicalBook + LookChem dual-source search
  askcos     Stage 3  — ASKCOS MCTS retrosynthetic analysis
  routes     Stage 4  — Route extraction from ASKCOS results
  conditions Stage 5  — Reaction condition prediction
  format     Stage 6  — A1 agent payload formatting
  paroutes   Stage 7  — PaRoutes 30-class template matching
  selector   Stage 8  — Dual-Pathway Scoring (DPS) route selection
"""
import os, sys, subprocess, time, json
from pathlib import Path

# ── Path bootstrap ───────────────────────────────────────────────────────
# Make the orchestrator runnable directly (python3 code/chemcompass.py) by
# putting every module directory on sys.path before the bare-name imports.
_CODE_ROOT = Path(__file__).resolve().parent
if str(_CODE_ROOT / "shared") not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT / "shared"))

from _paths import PROJECT_ROOT, WORK_DIR, CODE_ROOT, MODULES, bootstrap
from external_tools import (resolve as resolve_tool, stage_detail, stage_problems, status_detail,
                            problems as tool_problems, summary as tools_summary,
                            report_lines as tools_report_lines)
from pipeline_contract import (EMPTY_BATCH_STAGES, NO_CAS_EMPTY, NO_CAS_MISSING,
                               is_vacuous_stage, no_cas_state, no_cas_smiles)

bootstrap()

from stage1_smiles import load_stage1_sources, validate_stage1_output as _validate_stage1_csv
from stage2_cas import build_retry_plan, validate_stage2_output, write_run_manifest
from stage2b_common import (validate_stage2b_outputs, build_union_summary,
                            write_union_summary, format_union_line, write_zero_cas_batch,
                            buyables_reuse_problems, fallback_reuse_problems,
                            fallback_source_state, SCAN_FILES)
from stage_monitor import StageLock
from job_status import build_job_status, dumps, state_from_check, terminate_process_group
from stage3_askcos import build_retry_plan as build_stage3_retry_plan, validate_stage3_output
from stage4_routes import build_retry_plan as build_stage4_retry_plan, run_stage4, validate_stage4_output
from stage5_conditions import build_retry_plan as build_stage5_retry_plan, run_stage5, validate_stage5_output
from stage6_format import build_retry_plan as build_stage6_retry_plan, run_stage6, validate_stage6_output
from stage7_paroutes import run_stage7, validate_stage7_output
from stage8_full_eval import validate_stage8_output, zero_candidate_batch
from datetime import datetime

PROJ = PROJECT_ROOT          # data root (where 01_smiles/, 02_cas/, ... live)
TMP = WORK_DIR / "tmp"


def _scan_timeout_seconds(n_items, delay_min, delay_max):
    """How long one fallback scan may run: derived from the work it was asked to do.

    The scanners sleep a random delay_min..delay_max seconds between CAS on purpose (anti-ban),
    so the budget is (mean delay x 1.5 + 5s per item) + 5 min of slack, with the old fixed
    600 s as a floor. A 600 s cap for a 300-CAS scan guarantees a false timeout; the same cap for
    a 2-CAS retry is generous (23rd review P1-2).
    """
    try:
        n = max(0, int(n_items))
    except (TypeError, ValueError):
        n = 0
    try:
        mean_delay = (float(delay_min) + float(delay_max)) / 2.0
    except (TypeError, ValueError):
        mean_delay = 30.0
    return int(max(600.0, n * (mean_delay * 1.5 + 5.0) + 300.0))


def _wait_for_scanner(source, proc, log_handle, timeout_s, retry_round=None):
    """Wait for one detached fallback scanner. Returns (rc, failure); exactly one is set.

    The scanners run with start_new_session=True, so they survive their parent: on timeout the
    whole PROCESS GROUP is terminated (a bare p.terminate() leaves the scan -- and its stage
    lock -- alive, and a job reported as failed then keeps writing into the workspace). The log
    handle is closed on every path, including the timeout and an unexpected error (23rd review
    P1-2: the retry path called p.wait(timeout=600) with no except/finally at all).
    """
    tag = f"{source} retry round {retry_round}" if retry_round else source
    try:
        rc = proc.wait(timeout=timeout_s)
        log(f"  {tag} exited rc={rc}")
        return rc, (None if rc == 0 else f"{source}_rc{rc}")
    except subprocess.TimeoutExpired:
        log(f"  {tag} TIMEOUT after {timeout_s}s; terminating its process group")
        report = terminate_process_group(proc.pid, timeout=10.0)
        if not report.get("terminated"):
            try: proc.kill()
            except Exception: pass
            try: proc.wait(timeout=10)
            except Exception: pass
        log(f"  {tag} stopped (group_signalled={report.get('group_signalled')}, "
            f"terminated={report.get('terminated')}, error={report.get('error')})")
        return None, f"{source}_timeout"
    finally:
        try: log_handle.close()
        except Exception: pass

# External ASKCOS / PaRoutes locations — placeholders in the public release,
# overridden by environment variables on a real deployment.
# The variable / placeholder / consumer table lives in `external_tools`, so the console can
# say "CHEMCOMPASS_X is not configured" before a subprocess dies on a bogus path. An
# unconfigured machine used to print a bare `[Errno 2] No such file or directory:
# '<ASKCOS_RECOMMENDER>'`, which names a path but not the variable (E2E finding 1/6).
CONDA_PYTHON = resolve_tool("CHEMCOMPASS_ASKCOS_PYTHON")
CONDA_CTX = Path(resolve_tool("CHEMCOMPASS_ASKCOS_RECOMMENDER"))
PAROUTES_TEMPLATES = Path(resolve_tool("CHEMCOMPASS_PAROUTES_TEMPLATES"))

STAGES = ["smiles", "cas", "suppliers", "askcos", "routes", "conditions", "format", "paroutes", "selector"]

def log(msg):
    print(f"  [{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

def child_env(extra=None):
    """Build the environment for a stage subprocess.

    Stage scripts import each other by bare module name (``from stage_monitor
    import ...``, ``from _paths import ...``), and PYTHONPATH is the only
    mechanism that survives into a fresh interpreter. The orchestrator therefore
    owns the child environment instead of relying on the caller's shell — so
    ``python3 code/chemcompass.py run`` works without any wrapper.
    """
    parts = [str(CODE_ROOT)]
    parts += [str(MODULES[name]) for name in
              ("shared", "chemistry_checker", "supplier_finder",
               "synthesis_planner", "route_selector", "legacy")]
    existing = os.environ.get("PYTHONPATH", "")
    if existing:
        parts.append(existing)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(parts)}
    if extra:
        env.update(extra)
    return env


def run_cmd(cmd, cwd=None, timeout=600):
    """Run a shell command, return (success, output)."""
    log(f"  CMD: {' '.join(cmd) if isinstance(cmd, list) else cmd[:120]}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              cwd=cwd, env=child_env())
        if proc.returncode != 0:
            # Show whichever stream has something to say, from its END: the reason a stage failed is
            # the last thing it printed, and these stages print to STDOUT. Reporting only `stderr`
            # produced a failure line that ended in a colon -- "FAIL (exit=2): " -- for a stage that
            # had printed ten lines explaining itself, which is how the first in-container Stage 2b
            # run (M7 acceptance, 2026-10-11) looked like a stage that said nothing.
            detail = (proc.stderr or "").strip() or (proc.stdout or "").strip()
            log(f"  FAIL (exit={proc.returncode}): {detail[-600:]}")
            return False, detail
        return True, proc.stdout
    except subprocess.TimeoutExpired:
        log(f"  TIMEOUT after {timeout}s")
        return False, "timeout"
    except Exception as e:
        log(f"  ERROR: {e}")
        return False, str(e)


# ══════════════════════════════════════════════════════════
#  STAGE EXECUTORS
# ══════════════════════════════════════════════════════════

def _stage8_plan():
    """(read-only) What the next Stage 8 run costs, from Stage 7's own validation report.

    The web layer shows the same numbers on the confirmation card before it spends anything;
    the run itself is bounded by CHEMCOMPASS_STAGE8_MAX_CALLS (optional).
    """
    try:
        _rep = json.loads((WORK_DIR / "07_paroutes_all_steps/validation.json").read_text(encoding="utf-8"))
        _n = int(_rep.get("accepted_count") or 0)
    except Exception:
        return None
    return {"routes": _n, "runs_per_route": 3, "calls": 3 * _n}


def _budget_stop_reason():
    """Why Stage 8 stopped, with numbers that separate attempts from a budget pause.

    A cap that stopped Stage 8 is a PAUSE; six 401s are a credential failure. Reporting both as
    "budget reached, N remain" told the operator to raise the cap against a rejected key, and
    under-reported the outstanding work (live mol100 run, 2026-12-07).
    """
    try:
        _plan = json.loads((WORK_DIR / "08_route_selector_pro/retry_plan.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    attempted = _plan.get("attempted")
    succeeded = _plan.get("succeeded")
    failed = _plan.get("failed")
    remaining = _plan.get("remaining")
    if _plan.get("auth_error"):
        return ("the Stage 8 provider rejected the credentials (%s); %s attempt(s), %s valid "
                "score(s), %s evaluation(s) still outstanding — fix CHEMCOMPASS_STAGE8_API_KEY / "
                "_API_URL / _MODEL before spending more"
                % (str(_plan.get("auth_error"))[:120], attempted, succeeded, remaining))
    if _plan.get("budget_exhausted"):
        detail = ""
        if attempted is not None:
            detail = (" (%s attempt(s), %s valid score(s), %s failed)"
                      % (attempted, succeeded, failed))
        return ("call budget reached (%s of %s model calls)%s; %s evaluation(s) remain — raise %s "
                "and re-run to continue"
                % (_plan.get("model_calls"), _plan.get("max_calls"), detail,
                   remaining if remaining is not None else _plan.get("stopped_by_budget"),
                   "CHEMCOMPASS_STAGE8_MAX_CALLS"))
    return None


def _need_external(stage):
    """Configuration check AT THE POINT OF USE -- never ahead of a stage's own cheap gates.

    `cmd_run` used to preflight every stage with `stage_problems()` BEFORE calling its executor.
    That made the check stricter than the work itself: a stage that is already complete can be
    *validated and reused* without its external tool, and Stage 8 legitimately evaluates a
    zero-candidate batch without credentials -- yet neither branch was ever reached. On a machine
    with the Stage 8 variables unset, `run --from selector --to selector` refused a finished
    workspace, and a zero-candidate batch demanded a model key for a batch that calls no model
    (29th external review, 2026-09-29, P1).

    Each stage calls this AFTER its reuse / no-work gates and immediately BEFORE it shells out.
    Returns False -- and records the reason for `cmd_run` -- when a location is unusable.
    """
    missing = stage_problems(stage)
    if not missing:
        return True
    for _var, why in missing:
        log(f"Stage {stage} cannot run: {why}")
    STOP_REASONS[stage] = "; ".join(why for _var, why in missing)
    return False


def stage1_manifest_path():
    """Override per task with CHEMCOMPASS_STAGE1_MANIFEST."""
    return Path(os.environ.get("CHEMCOMPASS_STAGE1_MANIFEST", WORK_DIR / "01_smiles/source_manifest.json"))


def stage1_input_root():
    """Optional override for relative SDF paths; no source path is hard-coded."""
    value = os.environ.get("CHEMCOMPASS_STAGE1_INPUT_ROOT")
    return Path(value) if value else None


def validate_stage1_output(expected_sources=None):
    manifest = stage1_manifest_path()
    if expected_sources is None and manifest.is_file():
        try:
            expected_sources = {label for label, _ in load_stage1_sources(manifest, stage1_input_root())}
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    return _validate_stage1_csv(WORK_DIR / "01_smiles/all_smiles.csv", expected_sources)


def stage_smiles():
    """Validate output, or regenerate it from manifest-defined SDF sources."""
    manifest = stage1_manifest_path()
    try:
        sources = load_stage1_sources(manifest, stage1_input_root())
    except Exception as exc:
        log(f"Stage 1 (SMILES): invalid source manifest {manifest}: {exc}"); return False
    expected_sources = {label for label, _ in sources}
    valid, summary = validate_stage1_output(expected_sources)
    if valid:
        log(f"Stage 1 (SMILES): validated {summary['rows']} unique SMILES, {summary['multi_source']} multi-source ✓")
        return True
    log(f"Stage 1 (SMILES): invalid output ({', '.join(summary['errors'])}); regenerating")
    command = [sys.executable, str(MODULES["chemistry_checker"] / "stage1_smiles.py"), "--manifest", str(manifest), "--output", str(WORK_DIR / "01_smiles/all_smiles.csv")]
    if stage1_input_root() is not None: command.extend(["--input-root", str(stage1_input_root())])
    ok, _ = run_cmd(command, cwd=CODE_ROOT, timeout=600)
    if not ok: return False
    valid, summary = validate_stage1_output(expected_sources)
    if not valid:
        log(f"Stage 1 (SMILES): regenerated output failed validation: {summary['errors']}"); return False
    log(f"Stage 1 (SMILES): regenerated and validated {summary['rows']} unique SMILES ✓")
    return True

def _stage2_resolve_unresolved(out, input_csv, report=None, *, valid=None, write_plan_if_unretryable=False):
    """Finish or refuse a Stage 2 state that is not yet valid.

    ONE policy, TWO call sites: the pre-run check and the post-run check. They used to differ --
    the runner exits 3 whenever its own strict validation fails, and the parent returned on ANY
    non-zero exit BEFORE reaching the merge branch. A fresh run whose only problem was one
    transient CAS lookup below the threshold therefore failed on the first attempt and only
    completed on a second invocation. (7th external review, 2026-09-27.)

    Under the threshold the unresolved records are merged into no_cas.txt (they fall back to
    retrosynthesis); at or above it the stage refuses and leaves a retry plan.
    """
    if report is None:
        valid, report = validate_stage2_output(input_csv, out)
    if valid:
        # The state is ALREADY COMPLETE -- the normal outcome when the runner just succeeded.
        # Returning "False" here (by discarding this result) made a fully successful Stage 2
        # report failure, write a bogus cas_retry_plan.json ('no_retry_needed') and skip
        # run_manifest.json. A regression introduced by the 7th review's rewrite.
        # (8th external review, 2026-09-27.)
        return True
    failed_file = out / "failed.txt"
    has_failed = failed_file.is_file() and bool(failed_file.read_text(encoding="utf-8").strip())
    fail_rate = report.get("fail_rate", 0.0)
    threshold = report.get("fail_threshold", 0.01)      # 1% strict / 20% web mode, from the validator
    if has_failed and fail_rate < threshold:
        failed_smiles = {l.strip() for l in failed_file.read_text(encoding="utf-8").splitlines() if l.strip()}
        no_cas_file = out / "no_cas.txt"
        existing = {l.strip() for l in no_cas_file.read_text(encoding="utf-8").splitlines() if l.strip()}
        merged = sorted(existing | failed_smiles)
        no_cas_file.write_text("\n".join(merged) + "\n", encoding="utf-8")
        failed_file.write_text("", encoding="utf-8")
        log(f"Stage 2 (CAS): auto-merged {len(failed_smiles)} failed ({fail_rate:.2%} < {threshold:.0%}) into no_cas.txt -> {len(merged)} total")
        valid, report = validate_stage2_output(input_csv, out)
        if not valid:
            log(f"Stage 2 (CAS): post-merge validation failed: {report['errors']}")
            return False
        log(f"Stage 2 (CAS): validated {report['cas_count']} CAS + {report['no_cas_count']} no-CAS (merged) ✓")
        return True
    if has_failed:
        plan = build_retry_plan(out, report)
        (out / "cas_retry_plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"Stage 2 (CAS): {report['failed_count']} unresolved records ({fail_rate:.2%} >= {threshold:.0%}), refusing to advance")
        return False
    if write_plan_if_unretryable:
        plan = build_retry_plan(out, report)
        # Only a plan that actually names retryable molecules is worth writing: an empty
        # 'no_retry_needed' plan told the operator nothing and hid the real error list.
        if plan.get("failed_count"):
            (out / "cas_retry_plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"Stage 2 (CAS): strict validation failed: {report['errors']}")
    return False


def stage_cas():
    """Stage 2: strict, resumable CAS lookup; failed records <1% auto-merge to no_cas, >=1% block."""
    input_csv = WORK_DIR / "01_smiles/all_smiles.csv"
    out = WORK_DIR / "02_cas"
    valid, report = validate_stage2_output(input_csv, out)
    if valid:
        log(f"Stage 2 (CAS): validated {report['cas_count']} CAS + {report['no_cas_count']} no-CAS ✓")
        return True
    # Unresolved failures left by an earlier pass are resolved by the same policy as ones this
    # pass produces; if they are retryable this returns False and the runner below runs.
    if _stage2_resolve_unresolved(out, input_csv, report):
        return True
    if not input_csv.is_file():
        log("Stage 2 (CAS): Stage 1 all_smiles.csv is missing")
        return False
    workers_raw = os.environ.get("CHEMCOMPASS_CAS_WORKERS", "20")
    try:
        workers = max(1, min(int(workers_raw), 20))
    except ValueError:
        log(f"Stage 2 (CAS): invalid CHEMCOMPASS_CAS_WORKERS={workers_raw!r}")
        return False
    TMP.mkdir(parents=True, exist_ok=True)
    try:
        stage_lock = StageLock(WORK_DIR / ".locks" / "stage2-cas.lock", "stage2-cas")
        stage_lock.acquire()
    except RuntimeError as exc:
        log(f"Stage 2 (CAS): {exc}"); return False
    env = child_env({"TMPDIR": str(TMP), "CONDA_NO_PLUGINS": "true"})
    command = [sys.executable, str(MODULES["chemistry_checker"] / "cas_search_parallel.py"), "--csv_file", str(input_csv), "--workers", str(workers), "--output_dir", str(out)]
    resume_dir = _stage2_resume_dir(out, input_csv)
    if resume_dir:
        command += ["--resume_dir", str(resume_dir)]
        log(f"Stage 2 (CAS): resuming from {resume_dir}; only unclassified SMILES are queried")
    log(f"Stage 2 (CAS): rebuilding invalid partition with {workers} workers")
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=7200, cwd=CODE_ROOT, env=env)
    except subprocess.TimeoutExpired:
        stage_lock.release(); log("Stage 2 (CAS): timeout after 7200s"); return False
    # The runner exits 3 when its own strict validation fails -- which, since a non-empty
    # failed.txt is never a complete state, happens for ANY below-threshold failure too. That is
    # a "partition written, not complete" signal, not a crash: hand it to the same resolver as
    # the pre-run check. 2 (all workers failed) and anything else are real runner failures.
    if proc.returncode not in (0, 3):
        stage_lock.release()
        log(f"Stage 2 (CAS): runner failed (exit={proc.returncode}): {proc.stderr[-500:]}")
        return False
    ok = _stage2_resolve_unresolved(out, input_csv, write_plan_if_unretryable=True)
    if ok:
        _valid, _report = validate_stage2_output(input_csv, out)
        write_run_manifest(out, input_csv, workers=workers, request_delay=0.5, validation=_report)
        log(f"Stage 2 (CAS): validated {_report['cas_count']} CAS + {_report['no_cas_count']} no-CAS ✓")
    stage_lock.release()
    return ok

def _stage2_resume_dir(out, input_csv):
    """Prepare a resume root from the partition already on disk, or return None.

    The retry plan said "retry_failed_only", but the runner was always handed the full CSV, so a
    second pass re-queried molecules that had already been classified -- and lost them when the
    service was flaky again (live mol100 run, 2026-12-07). The runner's own ``--resume_dir``
    already knows how to trust cas.json/no_cas.txt and re-queue failed.txt; this builds the
    worker_* layout it expects from the merged partition, so only unclassified SMILES are
    queried and everything already known is merged back.
    """
    plan_path = out / "cas_retry_plan.json"
    if not plan_path.is_file():
        return None
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if plan.get("action") != "retry_failed_only" or not plan.get("smiles"):
        return None
    import csv as _csv
    with input_csv.open(encoding="utf-8", newline="") as handle:
        known_inputs = {row[0].strip() for row in _csv.reader(handle)
                        if row and row[0].strip() and row[0].strip().lower() != "smiles"}
    if not set(plan["smiles"]) <= known_inputs:
        log("Stage 2 (CAS): retry plan does not match the current input; ignoring it")
        return None
    root = out / "_resume"
    worker = root / "worker_000"
    worker.mkdir(parents=True, exist_ok=True)
    cas_path = out / "cas.json"
    if cas_path.is_file():
        (worker / "cas.json").write_text(cas_path.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        (worker / "cas.json").write_text("{}", encoding="utf-8")
    no_cas_path = out / "no_cas.txt"
    (worker / "no_cas.txt").write_text(
        no_cas_path.read_text(encoding="utf-8") if no_cas_path.is_file() else "", encoding="utf-8")
    # failed.txt is deliberately NOT copied: its entries are exactly what must be re-queried.
    return root


def _buyables_is_usable(buyables_path):
    """True only when an existing ASKCOS buyables result may be REUSED for the current batch.

    Existence alone was the test (7th review), and then a file-LOCAL content test (8th review),
    which could not see the batch at all: a cache produced for a different batch with the same
    number of molecules, or one whose counters contradicted its own lists, was reused and the
    stage then blocked forever on a file the strict validator rejects. The decision now lives in
    stage2b_common.buyables_reuse_problems, which binds to the current cas.json's molecules and
    shares the validator's own content/counter implementation.
    """
    return not buyables_reuse_problems(buyables_path, WORK_DIR / "02_cas/cas.json")


def _stage_suppliers_parallel_all(s_dir):
    """Web-side batch mode: all three sources in parallel, single round. Triggered by CHEMCOMPASS_SUPPLIERS_PARALLEL_ALL=1.

    Unlike the Observer multi-round strategy, the web side has few molecules (<= a few dozen), so it just starts them in parallel:
      - ASKCOS buyables (sub-second, full coverage)
      - LookChem scan (short delay, queries every CAS)
      - ChemicalBook slow (short delay, queries every CAS)
    Blocks and waits until both slow scans exit, then strictly validates with validate_stage2b_outputs.
    """
    if not (WORK_DIR / "02_cas/cas.json").is_file():
        log("Stage 2b (parallel): Stage 2 CAS data missing"); return False

    # 1) ASKCOS buyables — sub-second, run it first (lookchem/chemicalbook validation also needs it)
    askcos = s_dir / "buyables_check.json"
    if not _buyables_is_usable(askcos):
        if askcos.is_file():
            log("Stage 2b (parallel): existing buyables_check.json is unusable (errors or inconsistent); re-querying ASKCOS")
        ok, _ = run_cmd([sys.executable, str(MODULES["supplier_finder"] / "stage2b_suppliers.py")], timeout=600)
        if not ok:
            log("Stage 2b (parallel): ASKCOS buyables failed"); return False
        log("Stage 2b (parallel): ASKCOS buyables done")

    # 2) Collect "all validated CAS" as the slow-scan targets (not limited to ASKCOS molecules without suppliers)
    cas_data = json.loads((WORK_DIR / "02_cas/cas.json").read_text(encoding="utf-8"))
    # cas.json contract: dict of SMILES -> CAS, or a list of {SMILES, CAS}; support both
    cas_values = []
    if isinstance(cas_data, dict):
        for smi, cas in cas_data.items():
            # The value may be str or list[str] (Stage 2 output is a list)
            candidates = cas if isinstance(cas, list) else [cas]
            for c in candidates:
                if c and str(c).strip() and str(c).upper() != "NONE":
                    cas_values.append(str(c).strip())
    elif isinstance(cas_data, list):
        for entry in cas_data:
            cas = entry.get("CAS") or entry.get("cas")
            candidates = cas if isinstance(cas, list) else [cas]
            for c in candidates:
                if c and str(c).strip() and str(c).upper() != "NONE":
                    cas_values.append(str(c).strip())
    cas_values = sorted(set(cas_values))
    if not cas_values:
        log("Stage 2b (parallel): no CAS values to scan; ASKCOS-only mode")
        # Write empty lookchem/chemicalbook results so the validator passes
        for source, fname in (("lookchem", "lookchem_scan_results.json"),
                              ("chemicalbook", "chemicalbook_slow_results.json")):
            out = s_dir / fname
            if not out.is_file():
                out.write_text(json.dumps({
                    "total_cas": 0, "processed_cas": 0,
                    "status_counts": {"success": 0},
                    "cas_with_suppliers": 0, "smi_with_suppliers": 0,
                    "suppliers_by_smi": {}, "results": {}
                }, indent=2), encoding="utf-8")
        return validate_stage2b_outputs(s_dir, tolerate_parse_error=True)[0]

    delay_min = os.environ.get("CHEMCOMPASS_SUPPLIERS_DELAY_MIN", "0.3")
    delay_max = os.environ.get("CHEMCOMPASS_SUPPLIERS_DELAY_MAX", "1.2")
    max_items = os.environ.get("CHEMCOMPASS_SUPPLIERS_MAX_ITEMS", "")  # optional, for debugging

    # Pre-build input_cas_manifest.json so the two slow scan processes do not call build_cas_manifest concurrently and race
    try:
        sys.path.insert(0, str(MODULES["supplier_finder"]))
        from stage2b_common import build_cas_manifest, scope_sha256 as _scope_sha256
        _manifest = build_cas_manifest(WORK_DIR / "02_cas/cas.json", s_dir)
        log(f"Stage 2b (parallel): pre-built input_cas_manifest.json")
        # Declare the scan MODE and the intended scope BEFORE launching anything. This path
        # deliberately scans EVERY validated CAS, whereas the Observer path scans only the
        # ASKCOS no-supplier subset. The validator must be told which contract applies: it
        # assumed the subset unconditionally, so a normal mixed batch (one buyable + one not)
        # was reported as stale_scope and could never complete. The plan is the single source
        # of truth for the scope in both modes. (6th external review, 2026-09-27.)
        try:
            _nosup = len(json.loads((s_dir / "buyables_check.json").read_text(encoding="utf-8")).get("no_supplier_smiles", []))
        except Exception:
            _nosup = 0
        _plan = {"scope_mode": "all", "manifest_sha256": _manifest["manifest_sha256"],
                 "askcos_total_smiles": len(_manifest["unique_cas"]), "askcos_no_supplier_smiles": _nosup,
                 "fallback_cas": list(cas_values), "fallback_cas_count": len(cas_values),
                 "fallback_scope_sha256": _scope_sha256(cas_values),
                 "policy": "Web/parallel mode: LookChem and ChemicalBook query EVERY validated CAS."}
        (s_dir / "fallback_scan_plan.json").write_text(json.dumps(_plan, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        log(f"Stage 2b (parallel): wrote fallback_scan_plan.json (scope_mode=all, {len(cas_values)} CAS)")
    except Exception as e:
        log(f"Stage 2b (parallel): failed to prebuild manifest: {e}"); return False

    log(f"Stage 2b (parallel): launching LookChem + ChemicalBook for {len(cas_values)} CAS "
        f"(delay {delay_min}-{delay_max}s)")

    procs = []
    for script, source in (("stage2b_lookchem_scan.py", "lookchem"),
                            ("stage2b_chemicalbook_slow.py", "chemicalbook")):
        cmd = [sys.executable, str(MODULES["supplier_finder"] / script),
               "--source", source,
               "--delay-min", delay_min, "--delay-max", delay_max]
        if max_items:
            cmd += ["--max-items", max_items]
        for cas in cas_values:
            cmd += ["--cas", cas]
        log_handle = open(s_dir / f"{source}_parallel.log", "a", encoding="utf-8")
        p = subprocess.Popen(cmd, cwd=CODE_ROOT, env=child_env(), start_new_session=True,
                             stdout=log_handle, stderr=subprocess.STDOUT)
        procs.append((source, p, log_handle))
        log(f"  spawned {source} pid={p.pid}")

    # 3) Block waiting for both processes. Timeout: at most 5s per molecule x total + 5min base (lenient web cap)
    timeout_s = _scan_timeout_seconds(len(cas_values), delay_min, delay_max)
    deadline = time.time() + timeout_s
    log(f"Stage 2b (parallel): waiting up to {timeout_s}s for both scanners")
    failed = []
    for source, p, log_handle in procs:
        remaining = max(1, deadline - time.time())
        rc, failure = _wait_for_scanner(source, p, log_handle, remaining)
        if failure: failed.append(failure)

    # Whatever the rc, results.json should already be written; check it and retry unresolved
    max_retry_rounds = int(os.environ.get("CHEMCOMPASS_SUPPLIERS_PARSE_RETRY", "2"))
    retry_failures = []
    for round_idx in range(max_retry_rounds + 1):
        if retry_failures:
            log(f"Stage 2b (parallel): retry scan was terminated ({retry_failures}); "
                f"the stage stays incomplete and is safe to re-run")
            break
        # Collect unresolved CAS per source
        unresolved_by_source = {}
        for source, final_name in (("lookchem", "lookchem_scan_results.json"),
                                    ("chemicalbook", "chemicalbook_slow_results.json")):
            fp = s_dir / final_name
            if not fp.is_file():
                unresolved_by_source[source] = cas_values  # none of them ran
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                unresolved_by_source[source] = cas_values; continue
            unresolved_set = set()
            prog_name = "lookchem_scan_progress.json" if source == "lookchem" else "chemicalbook_slow_progress.json"
            prog_fp = s_dir / prog_name
            progress_results = {}
            if prog_fp.is_file():
                try:
                    progress_results = json.loads(prog_fp.read_text(encoding="utf-8")).get("results", {})
                except Exception: pass
            # Per-item CAS status in progress.json; delete unresolved CAS from progress so the script rescans them
            for cas, item in progress_results.items():
                if item.get("status") in ("blocked", "transient_error", "parse_error"):
                    unresolved_set.add(cas)
            # Also, anything wanted but absent from progress counts as unresolved
            scanned = set(progress_results.keys())
            for cas in cas_values:
                if cas not in scanned:
                    unresolved_set.add(cas)
            unresolved_by_source[source] = sorted(unresolved_set)

        total_unresolved = sum(len(v) for v in unresolved_by_source.values())
        if total_unresolved == 0:
            if round_idx > 0:
                log(f"Stage 2b (parallel): retry round {round_idx} cleared all unresolved")
            break
        if round_idx >= max_retry_rounds:
            log(f"Stage 2b (parallel): {total_unresolved} unresolved CAS remain after {max_retry_rounds} retries")
            break
        log(f"Stage 2b (parallel): retry round {round_idx+1}/{max_retry_rounds}: "
            f"{total_unresolved} unresolved (lookchem={len(unresolved_by_source.get('lookchem',[]))}, "
            f"chemicalbook={len(unresolved_by_source.get('chemicalbook',[]))})")
        # Clear the unresolved progress entries, then restart the scan
        for source, unresolved in unresolved_by_source.items():
            if not unresolved: continue
            prog_name = "lookchem_scan_progress.json" if source == "lookchem" else "chemicalbook_slow_progress.json"
            prog_fp = s_dir / prog_name
            if prog_fp.is_file():
                try:
                    pdata = json.loads(prog_fp.read_text(encoding="utf-8"))
                    removed = 0
                    for cas in unresolved:
                        if pdata.get("results", {}).pop(cas, None) is not None: removed += 1
                    prog_fp.write_text(json.dumps(pdata, indent=2, sort_keys=True), encoding="utf-8")
                    log(f"  {source}: cleared {removed} unresolved entries from progress for retry")
                except Exception as e:
                    log(f"  {source}: failed to clear progress: {e}")
            # Restart the scan, running only the unresolved ones
            script = "stage2b_lookchem_scan.py" if source == "lookchem" else "stage2b_chemicalbook_slow.py"
            cmd = [sys.executable, str(MODULES["supplier_finder"] / script),
                   "--source", source,
                   "--delay-min", delay_min, "--delay-max", delay_max]
            # Pass the FULL scope, not just the unresolved subset. The scanner skips the CAS
            # already in its checkpoint, so this is a no-op for resolved ones -- but a
            # subset-only invocation makes it report the SUBSET as the scan's total_cas and
            # scope, silently shrinking the stage's accounting below what it actually covered.
            for cas in cas_values:
                cmd += ["--cas", cas]
            log_handle = open(s_dir / f"{source}_parallel_retry{round_idx+1}.log", "a", encoding="utf-8")
            p = subprocess.Popen(cmd, cwd=CODE_ROOT, env=child_env(), start_new_session=True,
                                 stdout=log_handle, stderr=subprocess.STDOUT)
            log(f"  spawned {source} retry pid={p.pid} for {len(cas_values)} CAS ({len(unresolved)} unresolved)")
            retry_timeout = _scan_timeout_seconds(len(unresolved), delay_min, delay_max)
            rc, failure = _wait_for_scanner(source, p, log_handle, retry_timeout,
                                            retry_round=round_idx + 1)
            if failure:
                # A killed scanner is a RETRYABLE failure, not an exception thrown through the
                # whole pipeline: record it, stop starting new rounds (else a single stuck
                # scanner is respawned forever) and let the stage validator report the failure.
                retry_failures.append(f"{source}_{failure} round={round_idx+1}")
                log(f"  {source} retry round {round_idx+1} failed: {failure}; "
                    f"no further retry rounds will be started")
                break
            # Update results.json (merge in the newly run progress)
            final_name = "lookchem_scan_results.json" if source == "lookchem" else "chemicalbook_slow_results.json"
            results_fp = s_dir / final_name
            prog_fp = s_dir / prog_name
            if results_fp.is_file() and prog_fp.is_file():
                try:
                    final_data = json.loads(results_fp.read_text(encoding="utf-8"))
                    prog_data = json.loads(prog_fp.read_text(encoding="utf-8"))
                    results = prog_data.get("results", {})
                    # Recount (aligned with the last section of the slow script)
                    from collections import defaultdict as _dd
                    by_smi = _dd(list)
                    # Re-read the manifest to compute by_smi
                    manifest = json.loads((s_dir / "input_cas_manifest.json").read_text(encoding="utf-8"))
                    for cas_key, item in results.items():
                        has = item.get("supplier_count", 0) > 0 or bool(item.get("suppliers"))
                        if item.get("status") == "success" and has:
                            for smi in manifest.get("cas_to_smiles", {}).get(cas_key, []):
                                by_smi[smi].append({"cas": cas_key, **item})
                    # Only count the wanted set
                    subset = {c: results[c] for c in cas_values if c in results}
                    counts = {}
                    for item in subset.values():
                        s_tag = item.get("status", "parse_error")
                        counts[s_tag] = counts.get(s_tag, 0) + 1
                    new_payload = {
                        "source": source,
                        "manifest_sha256": manifest.get("manifest_sha256", ""),
                        # The merged rewrite used to DROP this field, so any retry erased the
                        # scope binding and the payload became <source>_missing_scope.
                        "fallback_scope_sha256": _scope_sha256(cas_values),
                        "total_cas": len(cas_values),
                        "processed_cas": len(subset),
                        "status_counts": counts,
                        "suppliers_by_smi": dict(by_smi),
                        "smi_with_suppliers": len(by_smi),
                        "completed_at": __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(),
                    }
                    results_fp.write_text(json.dumps(new_payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
                    log(f"  {source}: rewrote {final_name} with merged progress (counts={counts})")
                except Exception as e:
                    log(f"  {source}: failed to rewrite results: {e}")

    # 4) Validate the artifacts of all three sources (web mode tolerates parse_error)
    ok, report = validate_stage2b_outputs(s_dir, tolerate_parse_error=True)
    if ok:
        log("Stage 2b (parallel): all three sources validated ✓")
        _write_supplier_union_summary(s_dir)
    else:
        log(f"Stage 2b (parallel): validation failed: {report.get('errors')}")
    # Show parse_error warnings (if any)
    warnings = report.get('warnings', [])
    if warnings:
        log(f"Stage 2b (parallel): warnings: {warnings}")
    return ok


def _write_supplier_union_summary(s_dir):
    """Persist the three-source supplier union statistics after Stage 2b really completes.

    EVENT-DRIVEN: called from the completion branches only, never from a validator or a
    status display -- those must leave the workspace byte-identical.
    """
    try:
        stats = write_union_summary(s_dir)
        log("Stage 2b (suppliers): " + format_union_line(stats))
        if stats.get("errors"):
            log(f"Stage 2b (suppliers): union report warnings: {stats['errors']}")
        return stats
    except Exception as e:                       # never let reporting fail the stage
        log(f"Stage 2b (suppliers): union summary failed: {e}")
        return None


def _live_fallback_scans(script_name, source):
    """PIDs of an already-running fallback scan for this source.

    Reacting to "scan is running, re-run to pick it up" by calling the stage again launched a
    second copy; the child's own StageLock refused it and every retry logged "already locked by
    live PID" (live mol100 retest, 2026-12-07). Waiting is the correct action. Read from /proc so
    no subprocess is spawned just to look.
    """
    found = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return found
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if not any(script_name in part for part in argv):
            continue
        if "--source" in argv:
            index = argv.index("--source")
            if index + 1 < len(argv) and argv[index + 1] == source:
                found.append(entry.name)
    return found


def stage_suppliers():
    """Stage 2b: ASKCOS first, then only query its no-supplier fallback set.

    Two modes:
    - default (Observer multi-round): ASKCOS → prepare → flag to start slow scans → return False and wait
    - web-side batch (CHEMCOMPASS_SUPPLIERS_PARALLEL_ALL=1): all three sources in parallel, single round
    """
    s_dir = WORK_DIR / "02_cas/suppliers"; s_dir.mkdir(parents=True, exist_ok=True)
    completed, _ = validate_stage2b_outputs(s_dir)
    if completed:
        log("Stage 2b (suppliers): all source outputs strictly validated ✓")
        _write_supplier_union_summary(s_dir)
        return True
    # A Stage 2 that matched no CAS number leaves Stage 2b with nothing to query. Short-circuit
    # here: the fallback-scan machinery below would otherwise wait forever for scan results
    # that can never exist for an empty batch.
    _cas = WORK_DIR / "02_cas/cas.json"
    if _cas.is_file():
        try: _entries = json.loads(_cas.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError): _entries = None
        if isinstance(_entries, dict) and not _entries:
            log("Stage 2b (suppliers): 0 CAS molecules — no supplier lookup needed ✓")
            # ...but "nothing to look up" still has to leave the legal artifacts behind.
            # Stage 3 opens by requiring strict Stage 2b completion, so returning without
            # them made an all-CAS / nothing-resolved input set permanently unstartable.
            write_zero_cas_batch(s_dir, _cas)
            _write_supplier_union_summary(s_dir)
            return True
    if os.environ.get("CHEMCOMPASS_SUPPLIERS_PARALLEL_ALL") == "1":
        return _stage_suppliers_parallel_all(s_dir)
    if not (WORK_DIR / "02_cas/cas.json").is_file():
        log("Stage 2b (suppliers): Stage 2 CAS data missing"); return False
    askcos = s_dir / "buyables_check.json"
    if not _buyables_is_usable(askcos):
        if askcos.is_file():
            log("Stage 2b: existing buyables_check.json is unusable (errors or inconsistent); re-querying ASKCOS")
        ok, _ = run_cmd([sys.executable, str(MODULES["supplier_finder"] / "stage2b_suppliers.py")], timeout=600)
        if not ok: return False
    ok, _ = run_cmd([sys.executable, str(MODULES["supplier_finder"] / "stage2b_prepare.py")], timeout=60)
    if not ok: return False
    try:
        plan = json.loads((s_dir / "fallback_scan_plan.json").read_text(encoding="utf-8"))
        cas_values = plan["fallback_cas"]
        expected = int(plan.get("fallback_cas_count", len(cas_values)))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # sub-step 1b (stage2b_prepare.py) is what writes the plan; without it there is no
        # scope, so nothing may be launched and nothing may be finalized.
        log(f"Stage 2b: no usable fallback plan ({type(exc).__name__}: {exc})")
        STOP_REASONS["suppliers"] = (
            "the fallback plan is missing or unreadable — run sub-step 1b "
            "(python3 code/supplier_finder/stage2b_prepare.py), then this stage again")
        return False
    if expected == 0:
        # An EMPTY fallback scope still has to be finalized. ASKCOS already covers every
        # molecule, so both scanners have nothing to do but write their (empty) payloads --
        # they open no connection at all, so this is not "launching the slow scans" and needs
        # no operator opt-in. Without it an all-buyable batch could never satisfy the strict
        # validator: the stage stopped on a plan nobody was allowed to act on, and the console
        # called that "FAILED". (E2E finding 3, 2026-09-29.)
        log("Stage 2b: fallback scope is empty (ASKCOS covers every molecule); "
            "finalizing both sources without contacting any site")
        for source, script, _res in (("lookchem", "stage2b_lookchem_scan.py", None),
                                     ("chemicalbook", "stage2b_chemicalbook_slow.py", None)):
            ok, _ = run_cmd([sys.executable, str(MODULES["supplier_finder"] / script),
                             "--source", source], timeout=300)
            if not ok:
                STOP_REASONS["suppliers"] = (
                    f"finalizing the empty fallback scope failed for {source}; "
                    f"run python3 {MODULES['supplier_finder'] / script} --source {source}")
                return False
        valid, report = validate_stage2b_outputs(s_dir)
        if not valid:
            STOP_REASONS["suppliers"] = (
                "empty fallback scope finalized but the strict validator refused it (%s) — "
                "inspect 02_cas/suppliers/validation.json" % (report.get("errors"),))
            return False
        log("Stage 2b: fallback scope empty; both sources finalized and validated ✓")
        _write_supplier_union_summary(s_dir)
        return True
    if os.environ.get("CHEMCOMPASS_START_SUPPLIER_FALLBACK") != "1":
        log(f"Stage 2b: ASKCOS complete; fallback plan prepared ({expected} CAS to scan). "
            f"Not launched — this is the operator's opt-in: set "
            f"CHEMCOMPASS_START_SUPPLIER_FALLBACK=1 to run the slow scans.")
        STOP_REASONS["suppliers"] = (
            f"fallback scans await the operator opt-in (CHEMCOMPASS_START_SUPPLIER_FALLBACK=1); "
            f"{expected} CAS to scan — see the supplier_finder launch hint")
        return False
    # ANTI-BAN POLICY (stage2b-suppliers skill): the slow scans must run ONE AT A TIME.
    # "Random 15-40s query interval + pause 10min every 50 CAS. Concurrency strictly forbidden!"
    # Launching both in one round also made them share 02_cas/suppliers/run_state.json.
    # So: one source per round, and the Observer's next round picks up the next source.
    def _fallback_finished(results_name, source):
        # Comparing `processed_cas` with the plan's count was satisfied by a result from an older
        # batch or an older SCOPE of the same size, so the scan was skipped and the batch never
        # satisfied the strict validator. Ask the shared check, which binds manifest + scope.
        # (8th external review, 2026-09-27.)
        return not fallback_reuse_problems(s_dir, source)
    pending = [(source, script, res) for source, script, res in (
        ("lookchem", "stage2b_lookchem_scan.py", "lookchem_scan_results.json"),
        ("chemicalbook", "stage2b_chemicalbook_slow.py", "chemicalbook_slow_results.json"),
    ) if not _fallback_finished(res, source)]
    if not pending:
        # Nothing is retryable any more. If the strict validator still refuses the batch, the only
        # thing left is CAS an OPERATOR must decide about (a site that refused us, or entries whose
        # attempt budget is spent). Say that explicitly -- "awaiting strict validation" hid a
        # permanent stall: the scans looked finished, the validator kept failing, and a manual
        # relaunch found an empty todo. (9th external review, 2026-09-27.)
        blocked={src: fallback_source_state(s_dir, src)['blocked'] for src in ('lookchem','chemicalbook')}
        blocked={src: items for src, items in blocked.items() if items}
        if blocked:
            log("Stage 2b: BLOCKED — the fallback scans cannot progress automatically:")
            for src, items in blocked.items():
                log(f"  {src}: {len(items)} CAS (site refused, or attempt budget spent): {', '.join(items[:5])}")
            log("  recovery (anti-ban: these are never retried automatically):")
            log(f"    python3 {MODULES['supplier_finder']}/stage2b_lookchem_scan.py --source lookchem --cas <CAS> --force-retry")
            log(f"    python3 {MODULES['supplier_finder']}/stage2b_chemicalbook_slow.py --source chemicalbook --cas <CAS> --force-retry")
            for src in blocked:
                log(f"    rm {s_dir / SCAN_FILES[src][0]}   # re-look-up every CAS for {src}")
            STOP_REASONS["suppliers"] = (
                "the fallback scans are BLOCKED and cannot progress automatically "
                "(a site refused us, or an attempt budget is spent) — an operator has to decide; "
                "the recovery commands are printed above")
            return False
        log("Stage 2b: all fallback scans report complete, but the stage is still incomplete")
        STOP_REASONS["suppliers"] = (
            "ASKCOS done, both fallback sources report complete, yet the strict validator still "
            "refuses the batch — inspect 02_cas/suppliers/validation.json")
        return False
    source, script, _res = pending[0]
    live = _live_fallback_scans(script, source)
    if live:
        log(f"Stage 2b: the {source} fallback scan is already running (pid {', '.join(live)}); "
            f"not launching a second copy")
        STOP_REASONS["suppliers"] = (
            f"the {source} fallback scan is already running (pid {', '.join(live)}) — re-run this "
            f"stage after it finishes; no new process was started")
        return False
    log(f"Stage 2b: launching serial fallback scan for {source} ({len(cas_values)} CAS); "
        f"{len(pending)-1} source(s) queued for later rounds")
    cmd=[sys.executable, str(MODULES["supplier_finder"] / script), "--source", source]
    for cas in cas_values: cmd += ["--cas", cas]
    log_handle=open(s_dir / f"{source}_fallback.log", "a", encoding="utf-8")
    subprocess.Popen(cmd, cwd=CODE_ROOT, env=child_env(), start_new_session=True, stdout=log_handle, stderr=subprocess.STDOUT)
    STOP_REASONS["suppliers"] = (
        f"the {source} fallback scan is running in the background (log: "
        f"02_cas/suppliers/{source}_fallback.log) — re-run this stage to pick it up")
    return False


def stage_askcos():
    """Stage 3: strict ASKCOS MCTS run with manifest, lock and semantic validation."""
    root=WORK_DIR / "03_askcos_raw"; no_cas=WORK_DIR / "02_cas/no_cas.txt"
    # A fresh workspace has no 03_askcos_raw at all, and Stage 3 writes retry_plan.json into it
    # BEFORE launching ASKCOS. Without this mkdir the very first run dies with
    # FileNotFoundError on retry_plan.json -- the happy path never created it.
    root.mkdir(parents=True, exist_ok=True)
    # Web mode tolerates parse_error; Observer mode validates strictly
    tolerate_parse = os.environ.get("CHEMCOMPASS_SUPPLIERS_PARALLEL_ALL") == "1"
    if not validate_stage2b_outputs(WORK_DIR / "02_cas/suppliers", tolerate_parse_error=tolerate_parse)[0]:
        log("Stage 3: strict Stage 2b completion is required before ASKCOS"); return False
    # Same rule as Stages 4-7: an empty no_cas.txt only counts as "nothing to do" when
    # Stage 2 vouches for it. Reading the file directly here let a hand-made empty file make
    # Stage 3 report success (5th external review, 2026-09-25).
    state = no_cas_state(WORK_DIR)
    if state == NO_CAS_MISSING:
        log("Stage 3: strict Stage 2 completion is required "
            "(no_cas.txt is absent, or Stage 2 has not passed its own validator)"); return False
    if state == NO_CAS_EMPTY:
        log("Stage 3: no no-CAS molecules to process (all molecules have CAS); skipping ASKCOS")
        # Create an empty output directory structure so validation passes
        (root / "askcos_results").mkdir(parents=True, exist_ok=True)
        return True
    
    valid,report=validate_stage3_output(no_cas,root)
    if valid: log(f"Stage 3: validated {report['valid_count']} ASKCOS results ✓"); return True
    # Point of use: a finished Stage 3 is reusable on a machine with no ASKCOS python at all.
    if not _need_external("askcos"):
        return False
    plan=build_stage3_retry_plan(no_cas,root,report)
    if not plan['count']:
        log("Stage 3: validator reported incomplete output without a retryable subset"); return False
    (root/'retry_plan.json').write_text(json.dumps(plan,indent=2),encoding='utf-8')
    logs=WORK_DIR/'logs'; logs.mkdir(parents=True,exist_ok=True); log_path=logs/'stage3-askcos.log'
    cmd=[CONDA_PYTHON,str(MODULES["synthesis_planner"] / "askcos_parallel.py"),'--txt_file',str(no_cas),'--output_dir',str(root),'--workers',os.environ.get('CHEMCOMPASS_ASKCOS_WORKERS','3'),'--timeout',os.environ.get('CHEMCOMPASS_ASKCOS_TIMEOUT','50000')]
    log(f"Stage 3: launching exact retry subset ({plan['count']} molecules); log={log_path}")
    try:
        with log_path.open('a',encoding='utf-8') as handle:
            handle.write(f"\n=== Stage 3 launch {datetime.now().isoformat()} ===\n{' '.join(cmd)}\n"); handle.flush()
            proc=subprocess.run(cmd,cwd=CODE_ROOT,env=child_env(),stdout=handle,stderr=subprocess.STDOUT,timeout=int(os.environ.get('CHEMCOMPASS_ASKCOS_DISPATCH_TIMEOUT','7200')))
        if proc.returncode: log(f"Stage 3: runner failed with exit={proc.returncode}; see {log_path}"); return False
    except subprocess.TimeoutExpired:
        log(f"Stage 3: dispatcher timeout; see {log_path}"); return False
    return validate_stage3_output(no_cas,root)[0]

def stage_routes():
    """Stage 4: atomic, manifest-bound ASKCOS route extraction only."""
    raw=WORK_DIR / "03_askcos_raw" / "askcos_results"; out=WORK_DIR / "04_routes"
    no_cas=WORK_DIR / "02_cas/no_cas.txt"
    
    # A MISSING no_cas.txt and an EMPTY one are different facts. Missing means Stage 2 never
    # wrote its verdict -- the precondition is unmet and the stage must refuse. Empty means
    # Stage 2 ran and every molecule already had a CAS -- vacuously complete. Conflating them
    # let `run --from routes` "succeed" on a workspace where nothing had been run at all.
    state = no_cas_state(WORK_DIR)
    if state == NO_CAS_MISSING:
        log("Stage 4: strict Stage 2 completion is required "
            "(no_cas.txt is absent, or Stage 2 has not passed its own validator)"); return False
    if state == NO_CAS_EMPTY:
        log("Stage 4: no ASKCOS results to process (all molecules have CAS); skipping route extraction")
        out.mkdir(parents=True, exist_ok=True)
        return True
    
    if not validate_stage3_output(WORK_DIR / "02_cas/no_cas.txt", WORK_DIR / "03_askcos_raw")[0]:
        log("Stage 4: strict Stage 3 completion is required"); return False
    valid, report=validate_stage4_output(raw,out)
    if valid: log(f"Stage 4: validated {report['valid_count']}/{report['input_count']}, reusing"); return True
    logs=WORK_DIR/'logs'; logs.mkdir(parents=True,exist_ok=True); log_path=logs/'stage4-routes.log'
    try:
        with log_path.open('a',encoding='utf-8') as handle:
            handle.write(f"\n=== Stage 4 extraction {datetime.now().isoformat()} ===\n"); handle.flush()
            def progress(state):
                handle.write(json.dumps(state,sort_keys=True)+"\n"); handle.flush()
            execution=run_stage4(raw,out,lock_root=WORK_DIR/'.locks',progress=progress)
        if not execution['success']:
            plan=build_stage4_retry_plan(raw,out,execution['validation'])
            log(f"Stage 4: {plan['count']} unresolved targets; retry plan written; see {log_path}"); return False
        log(f"Stage 4: validated routes for {execution['validation']['valid_count']}/{execution['validation']['input_count']} targets; see {log_path}"); return True
    except Exception as exc:
        log(f"Stage 4 ERROR: {exc}; see {log_path}"); return False


def stage_conditions():
    """Stage 5: manifest-bound ASKCOS Context Recommender inference."""
    routes=WORK_DIR / "04_routes"; out=WORK_DIR / "05_routes_with_conditions"
    no_cas=WORK_DIR / "02_cas/no_cas.txt"
    
    state = no_cas_state(WORK_DIR)
    if state == NO_CAS_MISSING:
        log("Stage 5: strict Stage 2 completion is required "
            "(no_cas.txt is absent, or Stage 2 has not passed its own validator)"); return False
    if state == NO_CAS_EMPTY:
        log("Stage 5: no routes to process (all molecules have CAS); skipping condition prediction")
        out.mkdir(parents=True, exist_ok=True)
        (out / "flat").mkdir(parents=True, exist_ok=True)
        return True
    
    if not validate_stage4_output(WORK_DIR / "03_askcos_raw/askcos_results", routes)[0]:
        log("Stage 5: strict Stage 4 completion is required"); return False
    valid, report=validate_stage5_output(routes,out)
    if valid: log(f"Stage 5: validated {report['valid_count']}/{report['input_count']}, reusing"); return True
    if not _need_external("conditions"):
        return False
    logs=WORK_DIR/'logs'; logs.mkdir(parents=True,exist_ok=True); log_path=logs/'stage5-conditions.log'
    try:
        execution_ok, report=run_stage5(routes,out,lock_root=WORK_DIR/'.locks',batch_size=int(os.environ.get('CHEMCOMPASS_CONDITION_BATCH_SIZE','100')),log_path=log_path)
        if not execution_ok:
            plan=build_stage5_retry_plan(routes,out,report)
            log(f"Stage 5: {plan['count']} retryable targets; see {log_path}"); return False
        log(f"Stage 5: validated {report['valid_count']}/{report['input_count']}; see {log_path}"); return True
    except Exception as exc:
        log(f"Stage 5 ERROR: {exc}; see {log_path}"); return False


def stage_format():
    source=WORK_DIR / '05_routes_with_conditions' / 'flat'; out=WORK_DIR / '06_for_chemrstrategist'
    no_cas=WORK_DIR / "02_cas/no_cas.txt"
    
    state = no_cas_state(WORK_DIR)
    if state == NO_CAS_MISSING:
        log("Stage 6: strict Stage 2 completion is required "
            "(no_cas.txt is absent, or Stage 2 has not passed its own validator)"); return False
    if state == NO_CAS_EMPTY:
        log("Stage 6: no conditioned routes to process (all molecules have CAS); skipping format")
        out.mkdir(parents=True, exist_ok=True)
        return True
    
    if not validate_stage5_output(WORK_DIR / '04_routes', WORK_DIR / '05_routes_with_conditions')[0]:
        log('Stage 6: strict Stage 5 completion is required'); return False
    valid, report=validate_stage6_output(source,out)
    if valid:
        log('Stage 6: validated %d/%d, reusing'%(report['valid_count'],report['input_count'])); return True
    try:
        ok,report=run_stage6(source,out,lock_root=WORK_DIR/'.locks')
        if not ok:
            plan=build_stage6_retry_plan(source,out,report); log('Stage 6: %d retryable payloads'%plan['count']); return False
        log('Stage 6: validated %d/%d'%(report['valid_count'],report['input_count'])); return True
    except Exception as exc:
        log('Stage 6 ERROR: %s'%exc); return False

def stage_paroutes():
    source=WORK_DIR / '05_routes_with_conditions' / 'flat'; out=WORK_DIR / '07_paroutes_all_steps'
    csv=WORK_DIR / '01_smiles/all_smiles.csv'; tpl=PAROUTES_TEMPLATES
    no_cas=WORK_DIR / "02_cas/no_cas.txt"
    
    state = no_cas_state(WORK_DIR)
    if state == NO_CAS_MISSING:
        log("Stage 7: strict Stage 2 completion is required "
            "(no_cas.txt is absent, or Stage 2 has not passed its own validator)"); return False
    if state == NO_CAS_EMPTY:
        log("Stage 7: no conditioned routes to process (all molecules have CAS); skipping PaRoutes matching")
        out.mkdir(parents=True, exist_ok=True)
        return True
    
    if not validate_stage5_output(WORK_DIR / '04_routes', WORK_DIR / '05_routes_with_conditions')[0]:
        log('Stage 7: strict Stage 5 completion is required'); return False
    if not validate_stage6_output(WORK_DIR / '05_routes_with_conditions/flat', WORK_DIR / '06_for_chemrstrategist')[0]:
        log('Stage 7: strict Stage 6 completion is required'); return False
    valid,report=validate_stage7_output(source,csv,tpl,out,strict_enrichment=True)
    if valid:
        log('Stage 7: classified %d routes (%d accepted, %d rejected), reusing'%(report['input_count'],report['accepted_count'],report['rejected_count'])); return True
    if not _need_external("paroutes"):
        return False
    try:
        ok,report=run_stage7(source,csv,tpl,out,lock_root=WORK_DIR/'.locks',strict_enrichment=True)
        log('Stage 7: classified %d routes (%d accepted, %d rejected)'%(report['input_count'],report['accepted_count'],report['rejected_count']))
        if not ok:
            # Say WHY it failed: an empty batch rejected because a host directory still holds a
            # stale route file must name that file, or the operator sees only "Stage 7 failed".
            # (10th external review, 2026-09-27.)
            log('Stage 7 REFUSED: %s'%((report.get('invalid') or [])+(report.get('missing') or [])+(report.get('errors') or [])))
            for _stale in (report.get('unexpected_files') or [])[:10]:
                log('  stale output that is NOT part of this batch: %s'%_stale)
        return ok
    except Exception as exc:
        log('Stage 7 ERROR: %s'%exc); return False

def stage_selector():
    source=WORK_DIR / '07_paroutes_all_steps'; out=WORK_DIR / '08_route_selector_pro'
    # If every molecule already had a CAS number, Stage 3 had nothing to retrosynthesise and
    # Stages 4-7 legitimately produced empty outputs. Demanding a full strict Stage 7 state
    # here failed the ENTIRE run for a valid input set. Nothing to evaluate => nothing to do.
    # Same rule as Stages 3-7 (5th external review, 2026-09-25): Stage 8 used to read the
    # file directly, so `run --from selector --to selector` returned 0 on a workspace where
    # no stage had ever run, while `validate` correctly returned 1.
    state = no_cas_state(WORK_DIR)
    if state == NO_CAS_MISSING:
        log("Stage 8: strict Stage 2 completion is required "
            "(no_cas.txt is absent, or Stage 2 has not passed its own validator)"); return False
    if state == NO_CAS_EMPTY:
        log("Stage 8: no no-CAS molecules — no routes to evaluate ✓")
        return True
    if not validate_stage7_output(WORK_DIR/'05_routes_with_conditions/flat',WORK_DIR/'01_smiles/all_smiles.csv',PAROUTES_TEMPLATES,source,strict_enrichment=True)[0]:
        log('Stage 8: strict Stage 7 completion is required'); return False
    valid,report=validate_stage8_output(source,out)
    if valid:
        log('Stage 8: validated %d routes / %d model responses, reusing'%(report['input_count'],report['response_count'])); return True
    # A batch with ZERO candidates needs no model at all -- the runner writes the empty derived
    # tables and finalizes as done. Demanding credentials first turned a legal empty outcome into
    # a permanent "blocked; missing CHEMCOMPASS_STAGE8_*". (9th external review, 2026-09-27.)
    if not zero_candidate_batch(source, out) and not _need_external("selector"):
        return False
    # State the cost BEFORE it is incurred: the same numbers the web confirmation card shows.
    _plan=_stage8_plan(); _cap=(os.environ.get("CHEMCOMPASS_STAGE8_MAX_CALLS") or "").strip()
    if _plan:
        log("Stage 8: %d candidate route(s) × 3 runs = %d model evaluation(s)%s"
            % (_plan["routes"], _plan["calls"], (" (call cap %s)" % _cap) if _cap else ""))
    logs=WORK_DIR/'logs'; logs.mkdir(parents=True,exist_ok=True); log_path=logs/'stage8-full-eval.log'
    with open(log_path,'a') as handle:
        handle.write('\n=== Stage 8 full-eval ===\n')
        handle.flush()
        proc=subprocess.run([sys.executable,str(MODULES["route_selector"] / "run_stage8_full_eval.py")],stdout=handle,stderr=subprocess.STDOUT,env=child_env(),timeout=86400)
    if proc.returncode:
        _reason=_budget_stop_reason()
        if _reason:
            STOP_REASONS["selector"]=_reason
            log("Stage 8: %s; log=%s" % (_reason, log_path))
        return False
    return True

# ══════════════════════════════════════════════════════════
#  STATUS & VALIDATION
# ══════════════════════════════════════════════════════════

def _no_cas_batch():
    """True when Stage 2 resolved every molecule, so Stages 3-8 have nothing to do.

    Those stages short-circuit to success on an empty ``no_cas.txt``, but they legitimately
    write no route/condition/format artifacts. The checks below then judged them INCOMPLETE,
    so `run` could report "Pipeline complete" while `status`/`validate` on the same workspace
    exited 1 -- a direct contradiction, and a violation of the rule that the validator is the
    only completion authority. A stage with no work to do is vacuously complete.
    """
    return no_cas_state(WORK_DIR) == NO_CAS_EMPTY


# Kept as a module-level alias for backwards compatibility: the canonical definition now
# lives in shared/pipeline_contract.py so the Observer cannot drift from the CLI.
_EMPTY_BATCH_STAGES = EMPTY_BATCH_STAGES


STAGE_CHECKS = {
    "smiles":    lambda: validate_stage1_output()[0],
    "cas":       lambda: validate_stage2_output(WORK_DIR / "01_smiles/all_smiles.csv", WORK_DIR / "02_cas")[0],
    "suppliers": lambda: validate_stage2b_outputs(WORK_DIR / "02_cas/suppliers")[0],
    "askcos":    lambda: validate_stage3_output(WORK_DIR / "02_cas/no_cas.txt", WORK_DIR / "03_askcos_raw")[0],
    "routes":    lambda: validate_stage4_output(WORK_DIR / "03_askcos_raw/askcos_results", WORK_DIR / "04_routes")[0],
    "conditions":lambda: validate_stage5_output(WORK_DIR / "04_routes", WORK_DIR / "05_routes_with_conditions")[0],
    "format":    lambda: validate_stage6_output(WORK_DIR / "05_routes_with_conditions/flat", WORK_DIR / "06_for_chemrstrategist")[0],
    "paroutes":  lambda: validate_stage7_output(WORK_DIR / "05_routes_with_conditions/flat", WORK_DIR / "01_smiles/all_smiles.csv", PAROUTES_TEMPLATES, WORK_DIR / "07_paroutes_all_steps", strict_enrichment=True)[0],
    "selector":  lambda: validate_stage8_output(WORK_DIR / "07_paroutes_all_steps", WORK_DIR / "08_route_selector_pro")[0],
}


# Where each stage's own validator report lands, so a refused stage can say WHY.
STAGE_REPORT_DIRS = {
    "cas": "02_cas", "suppliers": "02_cas/suppliers", "askcos": "03_askcos_raw",
    "routes": "04_routes", "conditions": "05_routes_with_conditions",
    "format": "06_for_chemrstrategist", "paroutes": "07_paroutes_all_steps",
    "selector": "08_route_selector_pro",
}


def _stage_refusal_reason(stage):
    """Quote the stage's own validation.json so `validate` never prints a bare refusal.

    `validate --stage paroutes` used to report a refusal with NO reason while the reason (a stale
    route file, a missing host directory) sat unread in validation.json. That opacity is the same
    shape as the defect it hid: a stage refused the batch and nothing on the console said why.
    Read-only: never writes, never raises. (10th external review, 2026-09-27.)
    """
    _dir = STAGE_REPORT_DIRS.get(stage)
    if _dir is None:
        return None
    try:
        report = json.loads((WORK_DIR / _dir / "validation.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict):
        return None
    bits = []
    for _key in ("errors", "invalid", "missing"):
        _vals = report.get(_key)
        if isinstance(_vals, list) and _vals:
            bits.append("%s: %s" % (_key, ",".join(str(v)[:80] for v in _vals[:3])))
    _stale = report.get("unexpected_files")
    if isinstance(_stale, list) and _stale:
        bits.append("stale: " + ",".join(str(v)[:80] for v in _stale[:3]))
    return " | ".join(bits) or None


def _safe_stage_check(stage):
    """Run a stage validator without ever propagating an exception.

    Validators are strict by design, but a *status display* must degrade to
    "not complete" when inputs are absent (fresh clone / partial workspace)
    instead of dumping a traceback. Returns (ok, error_message_or_None).
    """
    try:
        if stage in _EMPTY_BATCH_STAGES and _no_cas_batch():
            return True, None
        ok = bool(STAGE_CHECKS[stage]())
        return ok, (None if ok else _stage_refusal_reason(stage))
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _stage_state(stage):
    """``(ok, detail)`` for one stage, with the configuration cause attached.

    A thin wrapper over ``external_tools.status_detail()``: the rule -- configuration first, data
    second, and NO detail at all for a stage that is complete -- has exactly one implementation,
    so this module and the four module CLIs cannot publish different reasons for the same stage
    (G5, and docs/WEB_INTEGRATION.md's "both print the same document").
    """
    done, err = _safe_stage_check(stage)
    return done, status_detail(stage, done, err)


def stage_status_entry(stage):
    """The ONE construction of a ``stages[]`` entry for a status document.

    ``module_cli.job_status_document()`` calls this for its module's stages, so the module CLI
    and the orchestrator publish the same entry for the same stage. That is what
    ``docs/WEB_INTEGRATION.md`` already promises ("Both print the same document") and what the
    module CLI violated by dropping the configuration sentence (G5).
    """
    ok, err = _safe_stage_check(stage)
    return {"stage": stage, "state": state_from_check(ok, err),
            "detail": status_detail(stage, ok, err)}


def cmd_status(as_json=False):
    """Show pipeline completion status."""
    if as_json:
        # Machine-readable status for a backend (docs/WEB_INTEGRATION.md). The four module
        # CLIs have had `--json` since round 20; the orchestrator -- which is the only place
        # the full nine-stage picture exists -- printed text only (E2E finding 2).
        # The STATE is derived from the validator's own answer, so a stage that has simply
        # never run stays `pending`; the configuration cause belongs in `detail` /
        # `config_problems`. Folding "not configured" into the state would tell a backend that
        # an untouched job is broken -- exactly what `state_from_check` forbids.
        entries = [stage_status_entry(stage) for stage in STAGES]
        doc = build_job_status(work_dir=WORK_DIR, module="pipeline", stages=entries)
        doc["config_problems"] = {var: why for var, why in tool_problems()}
        print(dumps(doc))
        return 0
    print(f"\n{'='*55}")
    print(f"  ChemCompass Pipeline Status")
    print(f"  WORK_DIR: {WORK_DIR}")
    print(f"{'='*55}")
    for stage in STAGES:
        done, detail = _stage_state(stage)
        icon = "✅" if done else "⬜"
        line = f"  {icon}  {stage:12s}"
        if detail:
            line += f"  ({detail[:60]})"
        print(line)
    print(f"{'='*55}")
    print(f"  ⬜ = not complete      ✅ = validator passed")
    print(f"  external tools:")
    for line in tools_report_lines():
        print(line)
    bad = tool_problems()
    if bad and _stage_state("askcos")[0] is False:
        print(f"  ⚠️  A stage that needs an external tool cannot run until it is configured;")
        print(f"     see docs/CONFIGURATION.md for the full list.")
    if not Path(WORK_DIR).is_dir():
        print(f"  ⚠️  WORK_DIR does not exist yet — nothing has been run.")
        print(f"     Set CHEMCOMPASS_ROOT to your workspace, or start with:")
        print(f"       ./code/chemcompass.sh run --from smiles")
    print(f"{'='*55}\n")
    return 0


def cmd_validate(stage=None):
    """Validate data integrity for a stage."""
    targets = [stage] if stage else STAGES
    all_ok = True
    for s in targets:
        if s not in STAGE_CHECKS:
            continue
        ok, err = _stage_state(s)
        all_ok = all_ok and ok
        line = f"  {'✅' if ok else '❌'} {s}"
        if err:
            line += f"   ({err})"
        print(line)
    return 0 if all_ok else 1


# A stage may return False for a reason an operator can act on rather than because something
# is broken. The stage function records that reason here and `cmd_run` prints it instead of
# "FAILED". Cleared per call so a long-lived process never reports a stale note.
STOP_REASONS = {}


def cmd_run(from_stage="smiles", to_stage="selector"):
    """Run pipeline from one stage to another."""
    stage_funcs = {
        "smiles": stage_smiles,
        "cas": stage_cas,
        "suppliers": stage_suppliers,
        "askcos": stage_askcos,
        "routes": stage_routes,
        "conditions": stage_conditions,
        "format": stage_format,
        "paroutes": stage_paroutes,
        "selector": stage_selector,
    }
    
    start = STAGES.index(from_stage)
    end = STAGES.index(to_stage) + 1

    # A reversed range slices to an EMPTY stage list, so the loop below never ran, `failed`
    # stayed empty and the command announced "Pipeline complete" while doing nothing at all.
    # `--from selector --to smiles` exited 0. (6th external review, 2026-09-27.)
    if start >= end:
        log(f"Invalid stage range: --from {from_stage} is not before --to {to_stage}; nothing to run")
        return 1

    STOP_REASONS.clear()
    log(f"Pipeline: {from_stage} → {to_stage} ({end - start} stages)")
    log("=" * 50)
    
    TMP.mkdir(parents=True, exist_ok=True)
    
    failed = []
    stop_notes = {}
    for stage in STAGES[start:end]:
        log(f"\n--- Stage: {stage} ---")
        # No configuration preflight here: each stage checks its own external locations at the
        # point of use, AFTER its reuse/no-work gates (see `_need_external`). Checking ahead of
        # the executor refused stages that need no external tool at all -- a finished workspace
        # and a zero-candidate Stage 8 batch (29th external review, 2026-09-29, P1). The cause
        # still reaches this loop through STOP_REASONS, printed by the block below.
        try:
            ok = stage_funcs[stage]()
            if not ok:
                failed.append(stage)
                # A non-zero is not always a defect: Stage 2b refuses by design until the
                # operator opts into the hours-long fallback scans, and prints why. Repeating
                # a bare "FAILED" for that hid a documented, expected stop.
                reason = STOP_REASONS.pop(stage, None)
                stop_notes[stage] = reason
                log(f"Stage {stage} did not complete: {reason}" if reason
                    else f"Stage {stage} FAILED, stopping pipeline.")
                break
        except Exception as e:
            log(f"Stage {stage} ERROR: {e}")
            failed.append(stage)
            break
    
    log(f"\n{'='*50}")
    if failed:
        detail = "; ".join("%s: %s" % (s, stop_notes[s]) for s in failed if stop_notes.get(s))
        log(f"Pipeline stopped at: {', '.join(failed)}" + (f" ({detail})" if detail else ""))
        return 1
    log(f"Pipeline complete: {from_stage} → {to_stage} ✓")
    return 0


# ══════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(description="ChemCompass Pipeline Orchestrator")
    sub = parser.add_subparsers(dest="command", help="Command")

    run_p = sub.add_parser("run", help="Run pipeline stages")
    run_p.add_argument("--from", dest="from_stage", default="smiles",
                       choices=STAGES, help="Start stage (default: smiles)")
    run_p.add_argument("--to", dest="to_stage", default="selector",
                       choices=STAGES, help="End stage (default: selector)")

    status_p = sub.add_parser("status", help="Show pipeline status")
    status_p.add_argument("--json", action="store_true",
                          help="machine-readable pipeline status (chemcompass.job_status/1)")

    val_p = sub.add_parser("validate", help="Validate data integrity")
    val_p.add_argument("--stage", choices=STAGES, help="Specific stage to validate")

    args = parser.parse_args()

    if args.command == "run":
        # cmd_run() returns 0/1 but the return value used to be discarded, so the process
        # always exited 0 -- CI, cron and shell callers could not tell a failed pipeline
        # from a successful one. Propagate it. (`validate` below already did.)
        sys.exit(cmd_run(args.from_stage, args.to_stage))
    elif args.command == "status":
        sys.exit(cmd_status(as_json=args.json))
    elif args.command == "validate":
        sys.exit(cmd_validate(args.stage))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
