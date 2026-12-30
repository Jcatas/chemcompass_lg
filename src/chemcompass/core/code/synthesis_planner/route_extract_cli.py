#!/usr/bin/env python3
"""
Hermes CLI wrapper for askcos_route_extract tool.

Extracts score-free reaction-structure information from an ASKCOS route JSON.
Strips all ASKCOS scoring/plausibility/ranking metadata.
Outputs standardized route JSON for Support/Critic/Judge review.

Usage (from Hermes terminal):
    python3 <OPENAI_CODE>/hermes_tools/route_extract_cli.py \\
        --route_json_file /path/to/route.json \\
        --output_dir /path/to/output \\
        --route_id my_route_001

Or equivalently:
    python3 <OPENAI_CODE>/extract_route.py \\
        /path/to/route.json /path/to/output my_route_001
"""

import sys
import os
import json
import argparse

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_here, "..", "shared"))   # tools/ + agents.py live here now

# agents.py shim provides function_tool
from tools.askcos_route_extract import askcos_route_extract_impl


def main():
    parser = argparse.ArgumentParser(
        description="ASKCOS route extractor — score-free reaction-structure extraction"
    )
    parser.add_argument("--json", type=str, default=None,
                        help="JSON string with parameters")
    parser.add_argument("--route_json_file", type=str, default=None,
                        help="Path to ASKCOS route JSON file")
    parser.add_argument("--output_dir", type=str, default="",
                        help="Output directory for standardized route JSON")
    parser.add_argument("--route_id", type=str, default="",
                        help="Route identifier (default: derived from filename)")

    args = parser.parse_args()

    params = {}
    if args.json:
        params.update(json.loads(args.json))
    for key in ["route_json_file", "output_dir", "route_id"]:
        val = getattr(args, key)
        if val:  # empty strings should still pass through
            params[key] = val

    if "route_json_file" not in params:
        print(json.dumps({"error": "Missing required parameter: route_json_file", "status": "failed"}, ensure_ascii=False))
        sys.exit(1)

    try:
        result = askcos_route_extract_impl(
            route_json_file=params["route_json_file"],
            output_dir=params.get("output_dir", ""),
            route_id=params.get("route_id", ""),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as e:
        print(json.dumps({"error": str(e), "status": "failed"}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
