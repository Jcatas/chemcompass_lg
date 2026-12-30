#!/usr/bin/env python3
"""
Hermes CLI wrapper for ASKCOS retrosynthesis via direct REST API.

The standalone entry point for ASKCOS via its REST API (see `synthesis_planner/README.md`).
All the heavy lifting is in askcos_api_search.py.

Usage:
    python3 code/synthesis_planner/askcos_api_cli.py \\
        --txt_file <no_cas.txt> --output_dir <dir> \\
        --mode mcts --expansion-time 30
"""

from askcos_api_search import askcos_api_batch_search, main as _search_main

if __name__ == "__main__":
    _search_main()
