"""pytest path bootstrap.

Every ChemCompass module imports its peers by bare module name, so all module
directories must be importable before test collection. Keeping that here means
``pytest`` works from a fresh clone with no PYTHONPATH setup.
"""
import sys
from pathlib import Path

_CODE_ROOT = Path(__file__).resolve().parent
if str(_CODE_ROOT / "shared") not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT / "shared"))

from _paths import bootstrap  # noqa: E402

bootstrap()

# Each module keeps its contract tests in <module>/tests/.
for _tests_dir in sorted(_CODE_ROOT.glob("*/tests")):
    _entry = str(_tests_dir)
    if _entry not in sys.path:
        sys.path.insert(0, _entry)
