#!/usr/bin/env python3
"""Chemistry Checker — module 1 of 4.

Turns raw docking output into a validated molecule table with CAS identifiers.

    Stage 1 (smiles)  SDF → unique implicit-H SMILES + multi-source provenance
    Stage 2 (cas)     SMILES → CAS numbers via PubChem (local cache → Cactus fallback)

Data contract
-------------
Input   ``CHEMCOMPASS_STAGE1_MANIFEST`` or a ``source_manifest.json`` declaring
        the source SDFs (see the pre-restructure docs; nothing is hard-coded).
Output  ``$CHEMCOMPASS_ROOT/01_smiles/all_smiles.csv`` — header exactly
        ``SMILES,sources``; unique, RDKit-parseable, no standalone ``[H]`` atom.
        ``$CHEMCOMPASS_ROOT/02_cas/cas.json``     — molecules with a CAS number
        ``$CHEMCOMPASS_ROOT/02_cas/no_cas.txt``   — no CAS found (feeds module 3)
        ``$CHEMCOMPASS_ROOT/02_cas/failed.txt``   — query failures

Usage
-----
    python3 code/chemistry_checker/check.py run
    python3 code/chemistry_checker/check.py run --from cas
    python3 code/chemistry_checker/check.py validate
    python3 code/chemistry_checker/check.py status
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))

from module_cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main("chemistry_checker", __doc__))
