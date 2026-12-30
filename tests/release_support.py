"""Optional real-core integration prerequisites, using the production resolver."""
from functools import lru_cache
from pathlib import Path
import subprocess

from chemcompass.compute.release import ReleaseConfig

CONFIG = ReleaseConfig.from_env(Path("."))
RELEASE = CONFIG.project_root
SAMPLE = RELEASE / "examples/mol100"


@lru_cache(maxsize=1)
def mol100_available():
    if not (SAMPLE / "source_manifest.json").is_file() or not (SAMPLE / "input").is_dir():
        return False
    try:
        result = subprocess.run([CONFIG.compute_python, "-c", "import rdkit"],
                                capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0
