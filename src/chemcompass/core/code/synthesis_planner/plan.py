#!/usr/bin/env python3
"""Synthesis Planner — module 3 of 4.

Runs ASKCOS retrosynthesis and turns the search trees into condition-bearing routes.

    Stage 3 (askcos)      strict no-CAS SMILES → ASKCOS MCTS pathways
    Stage 4 (routes)      pathways + uuid2smiles → standardized routes
    Stage 5 (conditions)  per-step reaction conditions (Context Recommender)

Data contract
-------------
Input   ``$CHEMCOMPASS_ROOT/02_cas/no_cas.txt``  (STRICT — module 1 owns it)
Output  ``03_askcos_raw/``             run_state.json, manifest-bound raw results
        ``04_routes/``                 <target-hash>/route_XX_standardized_route.json
                                       or no_route.json (explicit marker)
        ``05_routes_with_conditions/`` flat/<dir>__<route>.json + .bak provenance

Needs an ASKCOS service reachable at ``CHEMCOMPASS_ASKCOS_URL`` (default
``http://127.0.0.1:9100``) and an ASKCOS-environment Python. Both are
configuration, not code.

Usage
-----
    python3 code/synthesis_planner/plan.py run
    python3 code/synthesis_planner/plan.py run --from routes --to conditions
    python3 code/synthesis_planner/plan.py validate
    python3 code/synthesis_planner/plan.py status
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))

from module_cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main("synthesis_planner", __doc__))
