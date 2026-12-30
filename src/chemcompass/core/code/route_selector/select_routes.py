#!/usr/bin/env python3
"""Route Selector — module 4 of 4.

NOTE: this entry point is ``select_routes.py``, not ``select.py``. Every
module directory sits on ``sys.path``, so a file named ``select.py`` would
shadow the Python stdlib ``select`` module and break unrelated imports
(subprocess, asyncio) with a baffling AttributeError.
``_paths.bootstrap()`` now guards against this class of bug.

Filters candidate routes down to an evidence-backed shortlist.

    Stage 6 (format)    conditioned routes → A1 agent payloads
    Stage 7 (paroutes)  PaRoutes Top-30 template filter + enrichment
    Stage 8 (selector)  3-run model scoring → S_action / S_bind_h → per-host Top-N

Data contract
-------------
Input   ``$CHEMCOMPASS_ROOT/05_routes_with_conditions/flat/``
        PaRoutes template library (``CHEMCOMPASS_PAROUTES_TEMPLATES``)
        Stage 8 also needs ``CHEMCOMPASS_STAGE8_API_URL`` / ``_API_KEY`` / ``_MODEL``
Output  ``06_for_chemrstrategist/``   one A1 payload per conditioned route
        ``07_paroutes_all_steps/``    decisions.json (accepted / rejected per route)
        ``08_route_selector_pro/``    3 fingerprinted responses per route,
                                      master matrix, Top-N per host

Scoring
-------
    S_agent_mean = mean of four chemistry dimensions
    S_action     = 0.65 * S_obj + 0.35 * S_agent_mean
    S_bind_h     = within-host binding rank (GFN2 failure → 0)
    comp_balanced = S_action^0.65 * S_bind_h^0.35
    Pareto layers on (S_action, S_bind_h)

A route rejected by the PaRoutes filter is a valid decision, not a failure.

Usage
-----
    python3 code/route_selector/select_routes.py run
    python3 code/route_selector/select_routes.py run --from paroutes
    python3 code/route_selector/select_routes.py validate
    python3 code/route_selector/select_routes.py status
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))

from module_cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main("route_selector", __doc__))
