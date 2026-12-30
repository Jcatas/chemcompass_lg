"""
auto_remediate.py — Observer tiered self-healing module
Two-set error classification + backup-first auto-fixes
"""
import os, re, json, shutil, subprocess, time
from datetime import datetime
from pathlib import Path

from _paths import PROJECT_ROOT as BASE_DIR, WORK_DIR
LOCKS = WORK_DIR / ".locks"
LOGS = WORK_DIR / "logs"
BACKUP_ROOT = WORK_DIR / "remediation_backups"

# ============================================================
# Set A: error patterns suitable for the agent to auto-fix
# ============================================================
AUTO_FIXABLE = {
    "stale_lock": {
        "desc": "process is dead but a lock file remains",
        "detect": "lock_file_with_dead_pid",
        "fix": "remove_stale_lock",
        "risk": "low",
    },
    "process_died": {
        "desc": "stage process exited, no lock or a clearable lock, recoverable from checkpoint",
        "detect": "process_not_running_with_checkpoint",
        "fix": "relaunch_stage",
        "risk": "low",
    },
    "transient_network": {
        "desc": "transient network error in the log (timeout/connection reset/502/503)",
        "detect": "log_pattern_transient",
        "fix": "wait_and_relaunch",
        "risk": "low",
    },
    "captcha_or_rate_limit": {
        "desc": "rate limiting / CAPTCHA in the log; needs a larger delay before relaunch",
        "detect": "log_pattern_rate_limit",
        "fix": "relaunch_with_longer_delay",
        "risk": "medium",
    },
    "circuit_breaker_transient": {
        "desc": "circuit breaker triggered by a transient_error (not parse_error)",
        "detect": "circuit_breaker_transient",
        "fix": "relaunch_from_checkpoint",
        "risk": "low",
    },
}

# ============================================================
# Set B: not suitable for agent auto-fix; the maintainer must be notified
# ============================================================
HUMAN_REQUIRED = {
    "data_integrity": {
        "desc": "CAS manifest changed / input file checksum mismatch / data boundary violated",
        "examples": ["CAS input changed", "manifest mismatch", "checksum mismatch"],
    },
    "threshold_policy": {
        "desc": "fail rate above threshold, Stage 2 1% line and other business-policy issues",
        "examples": ["failed_records_exceed_1pct", "validation threshold"],
    },
    "parse_logic_bug": {
        "desc": "parser systematically misclassifies (e.g. a whole batch of parse_error); code change needed",
        "examples": ["consecutive parse_error circuit breaker", "classifier bug"],
    },
    "structural_failure": {
        "desc": "output file structure corrupted, JSON parsing failed, key artifact missing",
        "examples": ["json decode error", "missing artifact", "schema mismatch"],
    },
    "repeated_auto_fix_failure": {
        "desc": "the same error failed auto-fix 2 or more times",
        "examples": ["auto-fix loop detected"],
    },
    "unknown_pattern": {
        "desc": "error that cannot be classified",
        "examples": [],
    },
}

# Log patterns for transient network errors
TRANSIENT_PATTERNS = [
    r"Connection reset by peer",
    r"Connection timed out",
    r"HTTPSConnectionPool.*Read timed out",
    r"502 Bad Gateway",
    r"503 Service Unavailable",
    r"504 Gateway Timeout",
    r"Transient network",
    r"REMOTE TRANSIENT",
]

RATE_LIMIT_PATTERNS = [
    r"rate.?limit",
    r"too many requests",
    r"429",
    r"captcha",
    r"blocked by",
    r"access denied",
]

TRANSIENT_CB_PATTERN = r"circuit breaker.*transient"
PARSE_ERROR_CB_PATTERN = r"circuit breaker.*parse_error"

# Fix-failure tracking: {error_key: count}
_fix_attempts = {}
MAX_AUTO_FIX_ATTEMPTS = 2


def _ts():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def backup_before_fix(paths, tag=""):
    """Back up the given path (file or directory) before fixing. Returns the backup directory path."""
    stamp = _ts()
    backup_dir = BACKUP_ROOT / f"{stamp}_{tag}" if tag else BACKUP_ROOT / stamp
    backup_dir.mkdir(parents=True, exist_ok=True)
    backed = []
    for p in paths:
        p = Path(p)
        if not p.exists():
            continue
        dest = backup_dir / p.name
        if p.is_dir():
            shutil.copytree(p, dest, dirs_exist_ok=True)
        else:
            shutil.copy2(p, dest)
        backed.append(str(dest))
    return str(backup_dir), backed


def scan_log_for_patterns(log_path, patterns, tail_lines=100):
    """Scan the tail of the log and return the list of matched patterns."""
    if not Path(log_path).exists():
        return []
    try:
        lines = Path(log_path).read_text(errors="replace").splitlines()[-tail_lines:]
    except Exception:
        return []
    text = "\n".join(lines)
    hits = []
    for pat in patterns:
        if re.search(pat, text, re.IGNORECASE):
            hits.append(pat)
    return hits


def _stage_family(value):
    """'stage2b-suppliers' / 'stage2b_lookchem' / 'stage2b-chemicalbook' -> 'stage2b'."""
    n = str(value or "").strip().lower().replace("_", "-")
    m = re.match(r"^(stage\d+[a-z]?)(?=$|[-_.])", n)
    return m.group(1) if m else n


def lock_belongs_to_stage(lock_name, lock_payload_stage, stage_nid):
    """True only for the same stage family: a fix for stage X must never delete stage Y's lock."""
    want = _stage_family(stage_nid)
    return bool(want) and want in {_stage_family(lock_name), _stage_family(lock_payload_stage)}


def check_stale_locks(stage=None):
    """Locks the shared policy PROVED removable; optionally restricted to one stage.

    Returns [(lock_name, lock_path, dead_pid)] (pid None for an abandoned unreadable lock).

    The judgement is delegated to stage_monitor.inspect_lock() -- ONE implementation shared with
    the observer's startup cleanup and StageLock.acquire. Two things changed in the 23rd review:

      * an unreadable lock is no longer 'corrupted, therefore clearable'. While it is younger
        than the grace period it may be one a worker created microseconds ago and has not
        finished writing; deleting it lets a second worker into the same critical section.
      * the `ps -p` probe is gone. A missing, denied or failing `ps` used to mark an UNKNOWN
        lock as dead -- fail open. Now only a provably dead owner qualifies (fail closed).
    """
    from stage_monitor import inspect_lock, lock_is_removable
    stale = []
    if not LOCKS.exists():
        return stale
    for lock_file in sorted(LOCKS.glob("*.lock")):
        info = inspect_lock(lock_file)
        if not lock_is_removable(info):
            continue
        if stage and not lock_belongs_to_stage(lock_file.stem, info.get("stage"), stage):
            continue
        stale.append((lock_file.stem, str(lock_file), info.get("pid")))
    return stale


def fix_stale_lock(lock_path, tag=""):
    """Fix: back up the lock file, then delete it through the GUARDED reclaimer.

    reclaim_lock() re-judges the file inside the reclaim guard, so a lock that another process
    took over between check_stale_locks() and this call is refused instead of deleted.
    """
    from stage_monitor import reclaim_lock
    backup_dir, _ = backup_before_fix([lock_path], tag=f"stale_lock_{tag}")
    ok, msg, info = reclaim_lock(lock_path)
    return ok, (f"removed stale lock, backup at {backup_dir}" if ok else f"{msg} (state={info.get('state')})")


def classify_error(stage_nid, log_path, checkpoint_exists=False):
    """
    Classify the current state of a stage into an error category.
    Returns (category, error_key, detail, auto_fixable)
    category: 'auto_fixable' | 'human_required' | 'none'
    """
    # 1. Check for leftover locks -- restricted to THIS stage's family by the same predicate the
    #    fix below uses. The old local filter compared the lock name against a bare PREFIX of the
    #    stage id (everything before the first '-'), so `stage2-cas` matched a stale
    #    `stage2b-suppliers` lock: classify_error() promised an
    #    auto-fixable stale lock and fix_stale_lock() then found nothing to touch (24th review,
    #    P2-2). One rule, one implementation: ask check_stale_locks(stage_nid).
    stage_locks = check_stale_locks(stage_nid)
    if stage_locks:
        return "auto_fixable", "stale_lock", f"stale locks: {[s[0] for s in stage_locks]}", True

    # 2. Scan log patterns
    if log_path and Path(log_path).exists():
        # parse_error circuit breaker -> Set B (code change needed)
        hits_parse_cb = scan_log_for_patterns(log_path, [PARSE_ERROR_CB_PATTERN])
        if hits_parse_cb:
            return "human_required", "parse_logic_bug", f"parse_error circuit breaker in {log_path}", False

        # transient circuit breaker -> Set A
        hits_transient_cb = scan_log_for_patterns(log_path, [TRANSIENT_CB_PATTERN])
        if hits_transient_cb:
            return "auto_fixable", "circuit_breaker_transient", f"transient circuit breaker in {log_path}", True

        # rate limit / CAPTCHA -> Set A (medium risk)
        hits_rl = scan_log_for_patterns(log_path, RATE_LIMIT_PATTERNS)
        if hits_rl:
            return "auto_fixable", "captcha_or_rate_limit", f"rate limit patterns: {hits_rl}", True

        # transient network -> Set A
        hits_net = scan_log_for_patterns(log_path, TRANSIENT_PATTERNS)
        if hits_net:
            return "auto_fixable", "transient_network", f"transient network: {hits_net}", True

        # manifest/data integrity -> Set B
        hits_data = scan_log_for_patterns(log_path, [r"CAS input changed", r"manifest.*mismatch", r"checksum"])
        if hits_data:
            return "human_required", "data_integrity", f"data integrity issue: {hits_data}", False

    # 3. Process is dead but a checkpoint exists -> can be relaunched
    if checkpoint_exists:
        return "auto_fixable", "process_died", "process not running, checkpoint exists", True

    return "none", None, "no classifiable error", False


def attempt_auto_fix(stage_nid, error_key, detail, fix_context=None):
    """
    Attempt an automatic fix. Returns (success, message).
    More than MAX_AUTO_FIX_ATTEMPTS failures -> escalate to human_required.
    """
    attempts = _fix_attempts.get(error_key, 0)
    if attempts >= MAX_AUTO_FIX_ATTEMPTS:
        return False, f"auto-fix attempted {attempts} times already, escalating to human"

    _fix_attempts[error_key] = attempts + 1

    if error_key == "stale_lock":
        # ONLY the locks of THIS stage, and only those the shared policy proved removable.
        stale = check_stale_locks(stage_nid)
        if not stale:
            return False, (f"no lock of {stage_nid} is proven removable; nothing deleted. An "
                           f"unreadable lock younger than the grace period, or an owner pid we "
                           f"cannot signal, is left alone on purpose (fail closed)")
        fixed, failed = [], []
        for name, path, pid in stale:
            ok, msg = fix_stale_lock(path, tag=name)
            (fixed if ok else failed).append(f"{name}: {msg}")
        return (not failed), f"removed {len(fixed)}/{len(stale)}: " + "; ".join(fixed + failed)

    # Other fixes need the Observer to cooperate (relaunching the stage); only return advice here
    return True, f"auto-fix action '{AUTO_FIXABLE[error_key]['fix']}' recommended; Observer should relaunch stage"


def reset_fix_attempts(error_key=None):
    """Reset the counters after a stage succeeds."""
    global _fix_attempts
    if error_key:
        _fix_attempts.pop(error_key, None)
    else:
        _fix_attempts = {}


def remediation_report():
    """Produce a report of the current remediation state."""
    lines = ["=== Auto-Remediation Status ==="]
    lines.append(f"Fix attempts: {_fix_attempts}")
    stale = check_stale_locks()
    lines.append(f"Stale locks: {len(stale)}")
    for name, path, pid in stale:
        lines.append(f"  - {name} (dead pid {pid})")
    return "\n".join(lines)
