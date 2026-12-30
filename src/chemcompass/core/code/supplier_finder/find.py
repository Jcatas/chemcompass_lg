#!/usr/bin/env python3
"""Supplier Finder — module 2 of 4.

Answers "can I just buy this building block?" by unioning three sources.

    Stage 2b (suppliers)  ASKCOS local buyables → LookChem → ChemicalBook

Data contract
-------------
Input   ``$CHEMCOMPASS_ROOT/02_cas/cas.json`` (CAS-keyed by construction)
Output  ``$CHEMCOMPASS_ROOT/02_cas/suppliers/``
          ``buyables_check.json``            ASKCOS result (summary + offers)
          ``buyable_smiles.txt``             TSV: SMILES<TAB>prices<TAB>vendors
          ``no_supplier_smiles.txt``         ASKCOS had nothing
          ``lookchem_scan_results.json``     LookChem hits
          ``chemicalbook_slow_results.json`` ChemicalBook hits
          ``supplier_union_summary.json``    three-source union statistics (on completion)

BOUNDARY: this module **never** modifies ``02_cas/no_cas.txt``. That file means
"Stage 2 found no CAS" and is owned by module 1. ASKCOS misses are recorded only
in ``no_supplier_smiles.txt``. Routing no-supplier molecules into ASKCOS would
require a new stage-3 strategy/manifest, never a side effect here.

The two slow scans (LookChem / ChemicalBook) are anti-bot paced, so a full run is
measured in hours. They are resumable via their ``*_progress.json`` files.

Usage
-----
    python3 code/supplier_finder/find.py run
    python3 code/supplier_finder/find.py validate
    python3 code/supplier_finder/find.py status
    python3 code/supplier_finder/find.py report [--write]

``report`` prints the three-source union (ASKCOS + LookChem + ChemicalBook). Quote the
union, never one source: on the reference dataset ASKCOS alone reports 128 of 470
buyable while the union reports 306 (2.4x). Read-only unless ``--write`` is passed.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))

from module_cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main("supplier_finder", __doc__))
