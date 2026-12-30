"""ChemCompass pipeline paths — env-aware workspace resolution.

Two distinct roots are resolved here:

* **CODE_ROOT** — where the pipeline modules live (this release tree).
  Derived from this file's location, no configuration needed.
* **PROJECT_ROOT / WORK_DIR** — where *data* lives. Override with::

      export CHEMCOMPASS_PROJECT=/path/to/ChemCompass
      export CHEMCOMPASS_ROOT=/path/to/workspace   # defaults to $CHEMCOMPASS_PROJECT/workspace

Every stage entry point must read paths from here, not define its own
``WORK_DIR = PROJ / "workspace"``.

Module layout (since the 4-module refactor)::

    code/
      chemistry_checker/    Stage 1-2   SMILES + CAS
      supplier_finder/      Stage 2b    commercial availability
      synthesis_planner/    Stage 3-5   ASKCOS MCTS + routes + conditions
      route_selector/       Stage 6-8   format + PaRoutes + scoring
      shared/               infra       observer, locks, orchestrator CLI
      shared/tools/         vendored    implementations behind 4 live CLIs
      legacy/               retired     pre-contract scripts (reference only)

Usage::

    from _paths import PROJECT_ROOT, WORK_DIR, CODE_ROOT, MODULES, bootstrap
    bootstrap()                  # put every module dir on sys.path
    routes_dir = WORK_DIR / "04_routes"
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# ── Code tree ────────────────────────────────────────────────────────────
# shared/_paths.py → code/
CODE_ROOT = Path(__file__).resolve().parent.parent

MODULES = {
    "chemistry_checker": CODE_ROOT / "chemistry_checker",
    "supplier_finder": CODE_ROOT / "supplier_finder",
    "synthesis_planner": CODE_ROOT / "synthesis_planner",
    "route_selector": CODE_ROOT / "route_selector",
    "shared": CODE_ROOT / "shared",
    "legacy": CODE_ROOT / "legacy",
}


# Python 3.10+ exposes stdlib module names; older interpreters (e.g. the 3.7
# ASKCOS env) do not, and the guard degrades to a no-op there.
_STDLIB_NAMES = frozenset(getattr(sys, "stdlib_module_names", ()))


def check_no_stdlib_shadowing() -> list:
    """Return module files that shadow a stdlib module name.

    Every module directory goes on ``sys.path``, so a file named e.g.
    ``select.py`` silently shadows the stdlib ``select`` and breaks unrelated
    imports (``subprocess``, ``asyncio``) with a bewildering AttributeError.
    This was a real bug during the 4-module refactor — hence the guard.
    """
    offenders = []
    for name, directory in MODULES.items():
        if not directory.is_dir():
            continue
        for entry in directory.glob("*.py"):
            if entry.stem in _STDLIB_NAMES:
                offenders.append(f"{name}/{entry.name}")
    return sorted(offenders)


def configure_stdio(streams=("stdout", "stderr")) -> None:
    """Stop console output from ever raising on an unencodable character.

    ``chemcompass.py validate`` prints ✅ / ⬜ / →. On a console whose encoding cannot
    represent them -- a Chinese Windows console is cp936 (GBK), and an inherited
    ``PYTHONIOENCODING=ascii`` does the same -- those ``print()`` calls raise
    UnicodeEncodeError, so a SUCCESSFUL validation dies with a traceback and exit code 1.
    (Reported with the exact exit-code symptom in the 4th external review, 2026-09-25.)

    Only ``errors`` is changed, never ``encoding``: forcing UTF-8 onto a cp936 console
    garbles every Chinese message. An unrepresentable glyph degrades to ``?`` instead.
    """
    for name in streams:
        stream = getattr(sys, name, None)
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass        # not a TextIOWrapper (redirected/None) -- nothing to configure


def bootstrap() -> list:
    """Put every pipeline module directory on ``sys.path``.

    All ChemCompass modules import each other by bare module name
    (``from stage4_routes import ...``), so every module directory must be
    importable. Idempotent — safe to call repeatedly.

    Raises
    ------
    RuntimeError
        If a module file shadows a stdlib module name (see
        :func:`check_no_stdlib_shadowing`).
    """
    configure_stdio()
    offenders = check_no_stdlib_shadowing()
    if offenders:
        raise RuntimeError(
            "ChemCompass module files shadow stdlib modules: "
            + ", ".join(offenders)
            + " — these directories are on sys.path, so rename them."
        )
    added = []
    for directory in MODULES.values():
        entry = str(directory)
        if directory.is_dir() and entry not in sys.path:
            sys.path.insert(0, entry)
            added.append(entry)
    return added


# ── Data tree ────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(
    os.path.join(os.environ.get("CHEMCOMPASS_PROJECT", "/path/to/ChemCompass"))
)

_ENV_VAR = "CHEMCOMPASS_ROOT"


def _resolve_work_dir() -> Path:
    raw = os.environ.get(_ENV_VAR, "").strip()
    if not raw:
        return PROJECT_ROOT / "workspace"
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (PROJECT_ROOT / p).resolve()
    return p


WORK_DIR = _resolve_work_dir()

__all__ = ["CODE_ROOT", "MODULES", "bootstrap", "check_no_stdlib_shadowing",
           "PROJECT_ROOT", "WORK_DIR"]
