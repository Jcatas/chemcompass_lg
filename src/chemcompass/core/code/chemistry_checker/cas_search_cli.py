#!/usr/bin/env python3
"""
Hermes CLI wrapper for sdf_cas_search tool.

Parses an SDF file (or CSV file) to extract SMILES → PubChem CIDs → CAS numbers.
Outputs results as JSON to stdout.

Usage (from Hermes terminal):
    # SDF input
    python3 <OPENAI_CODE>/hermes_tools/cas_search_cli.py \\
        --sdf_file /path/to/input.sdf \\
        --output_dir /path/to/output

    # CSV input (auto-detects SMILES column: "SMILES"/"smiles"/"SMI"/"canonical_smiles",
    #   falls back to first column)
    python3 <OPENAI_CODE>/hermes_tools/cas_search_cli.py \\
        --csv_file /path/to/molecules.csv \\
        --output_dir /path/to/output

    # JSON input
    python3 <OPENAI_CODE>/hermes_tools/cas_search_cli.py \\
        --json '{"csv_file":"/path/to/molecules.csv","output_dir":"/path/to/output"}'

Dependencies: rdkit, requests, certifi, urllib3
"""

import sys
import os
import json
import argparse

# The vendored implementations live in code/shared/tools/ (moved out of legacy/ 2026-09-28:
# a directory named "legacy" must not hold code the pipeline actually runs), and
# code/shared/agents.py shims the removed `agents.function_tool` decorator.
_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_here, "..", "shared"))

# Now safe to import the implementation (agents.py shim provides function_tool)
from tools.cas_search import sdf_cas_search


def main():
    parser = argparse.ArgumentParser(
        description="SDF/CSV → CAS search via PubChem"
    )
    parser.add_argument(
        "--json", type=str, default=None,
        help="JSON string with parameters"
    )
    # Input sources (mutually exclusive in the function)
    parser.add_argument("--sdf_file", type=str, default=None,
                        help="Path to SDF file (use --sdf_file OR --csv_file)")
    parser.add_argument("--csv_file", type=str, default=None,
                        help="Path to CSV file with SMILES column (use --sdf_file OR --csv_file)")
    parser.add_argument("--output_dir", type=str, default=None)
    parser.add_argument("--max_retries", type=int, default=3)
    parser.add_argument("--retry_delay", type=float, default=5)
    parser.add_argument("--request_delay", type=float, default=0.5)
    parser.add_argument("--timeout", type=int, default=30)

    args = parser.parse_args()

    # Merge JSON and CLI args (CLI args take precedence)
    params = {}
    if args.json:
        params.update(json.loads(args.json))

    for key in ["sdf_file", "csv_file", "output_dir", "max_retries",
                "retry_delay", "request_delay", "timeout"]:
        cli_val = getattr(args, key)
        if cli_val is not None:
            params[key] = cli_val

    # Validate: exactly one of sdf_file / csv_file
    sdf = params.get("sdf_file", "")
    csv = params.get("csv_file", "")
    if sdf and csv:
        print(json.dumps(
            {"error": "Provide only one of --sdf_file or --csv_file, not both"},
            ensure_ascii=False))
        sys.exit(1)
    if not sdf and not csv:
        print(json.dumps(
            {"error": "Either --sdf_file or --csv_file is required"},
            ensure_ascii=False))
        sys.exit(1)

    if "output_dir" not in params or not params["output_dir"]:
        print(json.dumps({"error": "Missing required parameter: output_dir"}, ensure_ascii=False))
        sys.exit(1)

    try:
        result = sdf_cas_search(
            sdf_file=params.get("sdf_file", ""),
            csv_file=params.get("csv_file", ""),
            output_dir=params["output_dir"],
            max_retries=params.get("max_retries", 3),
            retry_delay=params.get("retry_delay", 5),
            request_delay=params.get("request_delay", 0.5),
            timeout=params.get("timeout", 30),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
