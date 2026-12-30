"""The public surface is English.

ChemCompass may be shown to non-Chinese users, so every message a user or operator can see --
CLI help, error codes, docs, README, tool descriptions -- must be English. A chemist may still
*phrase* a request in Chinese: that vocabulary lives in exactly one data module,
``agent/aliases.py``, and this test keeps it there.
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import check_english  # noqa: E402  (the one scanner; a second copy is a second answer)

#: data-only allowlist: request vocabulary, never messages
ALLOWED = {"src/chemcompass/agent/aliases.py"}
SUFFIXES = {".py", ".md", ".toml", ".txt", ".cfg", ".yaml", ".yml"}


def test_no_chinese_in_code_docs_or_config():
    """Scope comes from git: tracked + untracked-not-ignored. `runs/` is not the deliverable."""
    hits = check_english.scan(ROOT, ALLOWED, SUFFIXES, skip_backups=True)
    offenders = ["%s:%d: %s" % hit for hit in hits]
    assert offenders == [], "non-English text found:\n" + "\n".join(offenders)


def test_aliases_module_is_data_only():
    """The one non-English file may not print, log or raise."""
    source = (ROOT / "src/chemcompass/agent/aliases.py").read_text(encoding="utf-8")
    code_lines = [line for line in source.splitlines()
                  if line.strip() and not line.strip().startswith("#")]
    body = "\n".join(code_lines)
    for forbidden in ("print(", "log(", "raise ", "input("):
        assert forbidden not in body, "aliases.py must stay data-only (found %r)" % forbidden
