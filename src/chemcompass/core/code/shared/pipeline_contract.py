#!/usr/bin/env python3
"""Shared pipeline-completion contract.

The CLI (`code/chemcompass.py`) and the long-running Observer
(`code/shared/pipeline_observer.py`) must agree on when a stage is complete. They used to
keep SEPARATE copies of the rule and drifted apart:

  * the CLI learned that a batch with no no-CAS molecules is *vacuously* complete for
    Stages 3-8, while the Observer kept calling the raw validators -- so on an all-CAS
    workspace the CLI reported "Pipeline complete" and the Observer showed those stages as
    pending and kept trying to launch them;
  * "the file does not exist" and "the file exists but is empty" were conflated, so a
    workspace where Stage 2 had never run looked like one where every molecule had a CAS.

Both facts live here now, so there is exactly one place to change them.
"""
from pathlib import Path

# Stages with nothing to validate once every molecule already has a CAS.
EMPTY_BATCH_STAGES = ("askcos", "routes", "conditions", "format", "paroutes", "selector")

NO_CAS_MISSING = "missing"    # Stage 2 never produced its verdict -> precondition unmet
NO_CAS_EMPTY   = "empty"      # Stage 2 ran, every molecule had a CAS -> vacuously complete
NO_CAS_PENDING = "pending"    # there is real work for the downstream stages


def no_cas_path(work_dir):
    return Path(work_dir) / "02_cas" / "no_cas.txt"


def stage2_is_strictly_complete(work_dir) -> bool:
    """True only when Stage 2's own validator vouches for this workspace.

    An empty ``no_cas.txt`` on its own is not evidence of anything. Creating that single
    file -- and nothing else -- used to make ``validate --stage routes`` and
    ``run --from routes --to routes`` report success, because the vacuous-completion rule
    looked only at "the file exists and is empty". The rule is only sound AFTER Stage 2 has
    strictly passed: that is what proves the empty file is Stage 2's real verdict rather
    than a stray file. (4th external review, 2026-09-25.)

    The import is deferred on purpose: this module is imported before ``bootstrap()`` has
    put the stage modules on sys.path.
    """
    work_dir = Path(work_dir)
    try:
        from stage2_cas import validate_stage2_output
        ok, _ = validate_stage2_output(work_dir / "01_smiles/all_smiles.csv", work_dir / "02_cas")
        return bool(ok)
    except Exception:
        return False


def no_cas_state(work_dir):
    """Classify ``02_cas/no_cas.txt`` as missing / empty / pending.

    ``EMPTY`` means "Stage 2 ran and strictly passed, and every molecule already had a CAS"
    -- i.e. the downstream stages are vacuously complete. An empty file that Stage 2 does not
    vouch for is reported as ``MISSING`` (precondition unmet) so that every caller refuses
    instead of faking completion.

    Never raises: a status display must degrade to "not complete" on a partial workspace
    rather than dumping a traceback.
    """
    path = no_cas_path(work_dir)
    try:
        if not path.is_file():
            return NO_CAS_MISSING
        lines = [l for l in path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    except OSError:
        return NO_CAS_MISSING
    if lines:
        return NO_CAS_PENDING
    return NO_CAS_EMPTY if stage2_is_strictly_complete(work_dir) else NO_CAS_MISSING


def no_cas_smiles(work_dir):
    """The no-CAS SMILES list (empty when the file is missing or empty)."""
    path = no_cas_path(work_dir)
    try:
        return [l.strip() for l in path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    except OSError:
        return []


def is_vacuous_stage(stage, work_dir):
    """True when ``stage`` has no work to do because the Stage 2 batch had no no-CAS rows."""
    return stage in EMPTY_BATCH_STAGES and no_cas_state(work_dir) == NO_CAS_EMPTY
