"""Location of the bundled core, which runs in a separate compute interpreter."""
from pathlib import Path

ROOT = Path(__file__).resolve().with_name("core")
