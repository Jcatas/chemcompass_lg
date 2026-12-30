#!/usr/bin/env python3
"""
ASKCOS retrosynthesis via direct REST API (no Playwright / GUI required).

Replaces the Playwright-based askcos_batch_search_impl with direct
requests.post calls to the ASKCOSv2 backend (port 9100).

Works on headless servers — no browser, no display, no GUI.
"""

from __future__ import annotations

import json
from stage_monitor import atomic_json
import time
import hashlib
import re
import sys
import os
from pathlib import Path
from typing import Optional

import requests

from askcos_endpoint import askcos_base_url


# =========================
# Config
# =========================

# The base URL comes from CHEMCOMPASS_ASKCOS_URL via shared/askcos_endpoint.py, resolved at
# CALL time: a constant here is right on a single machine and unreachable from a container,
# which is where the M7 acceptance found this (Stage 2b and this client each held a copy).

# MCTS tree search params (same as Playwright "Build Tree" defaults)
DEFAULT_EXPAND_ONE_OPTIONS = {
    "template_max_count": 100,
    "template_max_cum_prob": 0.995,
    "banned_chemicals": [],
    "banned_reactions": [],
    "retro_backend_options": [
        {
            "retro_backend": "template_relevance",
            "retro_model_name": "reaxys",
            "max_num_templates": 100,
            "max_cum_prob": 0.995,
            "attribute_filter": [],
        }
    ],
    "use_fast_filter": True,
    "filter_threshold": 0.75,
    "cluster_precursors": False,
    "cluster_setting": {},
    "extract_template": False,
    "return_reacting_atoms": False,
    "selectivity_check": False,
}

DEFAULT_BUILD_TREE_OPTIONS = {
    "expansion_time": 30,
    "max_branching": 25,
    "max_depth": 5,
    "max_iterations": 500,
    "exploration_weight": 1,
    "return_first": True,
}

DEFAULT_ENUMERATE_PATHS_OPTIONS = {
    "path_format": "json",
    "json_format": "nodelink",
    "sorting_metric": "plausibility",
    "validate_paths": True,
    "score_trees": False,
    "cluster_trees": False,
    "paths_only": False,
    "max_paths": 200,
}


# =========================
# Helpers
# =========================

def sanitize_smiles_filename(smiles: str, max_len: int = 80) -> str:
    smiles = str(smiles).strip()
    digest = hashlib.sha1(smiles.encode("utf-8")).hexdigest()[:10]
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", smiles)
    safe = safe.strip("._")
    if not safe:
        safe = "smiles"
    if len(safe) > max_len:
        safe = safe[:max_len]
    return f"{safe}_{digest}"


def read_smiles_from_txt_file(txt_file: str, max_smiles: int = 0) -> list[str]:
    txt_file = str(txt_file)
    smiles_list = []
    with open(txt_file, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line:
                smiles_list.append(line)
    smiles_list = list(dict.fromkeys(smiles_list))
    if max_smiles and max_smiles > 0:
        smiles_list = smiles_list[:max_smiles]
    return smiles_list


# =========================
# API call
# =========================

def call_mcts_tree_search(
    smiles: str,
    expansion_time: int = 30,
    timeout: int = 600,
) -> dict:
    """
    Call ASKCOS MCTS tree search API and return the full response.
    """
    expand_one_options = dict(DEFAULT_EXPAND_ONE_OPTIONS)
    build_tree_options = dict(DEFAULT_BUILD_TREE_OPTIONS)
    build_tree_options["expansion_time"] = expansion_time
    enumerate_paths_options = dict(DEFAULT_ENUMERATE_PATHS_OPTIONS)

    payload = {
        "smiles": smiles,
        "expand_one_options": expand_one_options,
        "build_tree_options": build_tree_options,
        "enumerate_paths_options": enumerate_paths_options,
    }

    url = f"{askcos_base_url()}/api/tree-search/mcts/call-sync-without-token"

    resp = requests.post(url, json=payload, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def call_retro_star_tree_search(
    smiles: str,
    expansion_time: int = 30,
    timeout: int = 600,
) -> dict:
    """
    Call ASKCOS RetroStar tree search API (alternative to MCTS).
    """
    expand_one_options = dict(DEFAULT_EXPAND_ONE_OPTIONS)
    build_tree_options = dict(DEFAULT_BUILD_TREE_OPTIONS)
    build_tree_options["expansion_time"] = expansion_time
    enumerate_paths_options = dict(DEFAULT_ENUMERATE_PATHS_OPTIONS)

    payload = {
        "smiles": smiles,
        "expand_one_options": expand_one_options,
        "build_tree_options": build_tree_options,
        "enumerate_paths_options": enumerate_paths_options,
    }

    url = f"{askcos_base_url()}/api/tree-search/retro-star/call-sync-without-token"

    resp = requests.post(url, json=payload, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


# =========================
# Format conversion: API uds → Playwright-compatible nodes/edges JSON
# =========================

def _transform_uds_to_playwright_format(api_response: dict, target_smiles: str) -> dict:
    """
    Convert ASKCOS API uds response into the same format as the
    Playwright-downloaded JSON (nodes + edges list with id/type/smiles).

    The API returns:
      {
        "result": {
          "uds": {
            "node_dict": {smiles_or_uuid: {smiles, type, ...}},
            "uuid2smiles": {uuid: smiles, ...},
            "graph": [{"source": ..., "target": ...}, ...],
            "pathways": [[edges...], ...],
            "pathways_properties": [...]
          },
          "stats": {...}
        }
      }

    We convert to Playwright format:
      {
        "directed": true,
        "multigraph": false,
        "graph": { ... metadata ... },
        "nodes": [{id, smiles, type}, ...],
        "edges": [{from, to, id}, ...]
      }
    """
    uds = api_response.get("result", {}).get("uds", {})
    stats = api_response.get("result", {}).get("stats", {})

    node_dict = uds.get("node_dict", {})
    uuid2smiles = uds.get("uuid2smiles", {})
    graph_edges = uds.get("graph", [])
    pathways = uds.get("pathways", [])
    pathways_props = uds.get("pathways_properties", [])

    # Build nodes list
    nodes = []
    seen_ids = set()

    for key, node_data in node_dict.items():
        node_id = node_data.get("id", key)
        if node_id in seen_ids:
            continue
        seen_ids.add(node_id)

        smiles_val = node_data.get("smiles", "")

        # Detect reaction vs chemical nodes
        if ">>" in smiles_val:
            node_type = "reaction"
        else:
            node_type = node_data.get("type", "chemical")

        node = {
            "id": node_id,
            "smiles": smiles_val,
            "type": node_type,
        }
        nodes.append(node)

    # Also add UUID-keyed nodes from uuid2smiles
    for uuid_key, smiles_val in uuid2smiles.items():
        if uuid_key in seen_ids:
            continue
        seen_ids.add(uuid_key)
        if ">>" in smiles_val:
            node_type = "reaction"
        else:
            node_type = "chemical"
        node = {
            "id": uuid_key,
            "smiles": smiles_val,
            "type": node_type,
        }
        nodes.append(node)

    # Build edges list
    edges = []
    edge_idx = 0
    for ge in graph_edges:
        src = ge.get("source", "")
        tgt = ge.get("target", "")
        if not src or not tgt:
            continue
        edge = {
            "from": src,
            "to": tgt,
            "id": ge.get("id", f"edge_{edge_idx}"),
        }
        edges.append(edge)
        edge_idx += 1

    # Build graph metadata
    graph_meta = {
        "depth": stats.get("max_depth", 0),
        "num_reactions": stats.get("total_reactions", 0),
        "total_paths": stats.get("total_paths", len(pathways)),
        "first_path_time": stats.get("first_path_time", 0),
        "build_time": stats.get("build_time", 0),
        "target_smiles": target_smiles,
    }

    # Add pathway scores if available (filter None)
    if pathways_props:
        scores = [
            p.get("score", 0)
            for p in pathways_props
            if p and p.get("score") is not None
        ]
        if scores:
            graph_meta["avg_score"] = sum(scores) / len(scores)
            graph_meta["min_score"] = min(scores)
            graph_meta["max_score"] = max(scores)

    return {
        "directed": True,
        "multigraph": False,
        "graph": graph_meta,
        "nodes": nodes,
        "edges": edges,
        "target_smiles": target_smiles,
        "status": "success",
        "pathways": pathways,
        "uuid2smiles": uuid2smiles,
    }


# =========================
# Batch search implementation
# =========================

def askcos_api_batch_search(
    txt_file: str,
    output_dir: str = "example/cas_search_result",
    expansion_time: int = 30,
    max_smiles: int = 0,
    timeout: int = 600,
    use_retro_star: bool = False,
) -> dict:
    """
    Batch ASKCOS retrosynthesis via direct API (no Playwright).

    Parameters
    ----------
    txt_file : str
        Path to text file with one SMILES per line.
    output_dir : str
        Where to save results.
    expansion_time : int
        MCTS/RetroStar expansion time in seconds.
    max_smiles : int
        Max SMILES to process (0 = all).
    timeout : int
        HTTP request timeout per SMILES.
    use_retro_star : bool
        If True, use RetroStar instead of MCTS.

    Returns
    -------
    dict with summary.
    """
    txt_file_path = Path(txt_file).resolve()
    output_dir_path = Path(output_dir).resolve()

    if not txt_file_path.exists():
        return {
            "success": False,
            "error": f"TXT file does not exist: {txt_file_path}",
            "txt_file": str(txt_file_path),
            "output_dir": str(output_dir_path),
            "total_smiles": 0,
            "success_count": 0,
            "failed_count": 0,
            "results": [],
        }

    smiles_list = read_smiles_from_txt_file(
        txt_file=str(txt_file_path), max_smiles=max_smiles
    )

    if not smiles_list:
        return {
            "success": True,
            "message": "No SMILES found in TXT file.",
            "txt_file": str(txt_file_path),
            "output_dir": str(output_dir_path),
            "total_smiles": 0,
            "processed_count": 0,
            "success_count": 0,
            "failed_count": 0,
            "results": [],
        }

    # Set up output dirs
    output_dir_path.mkdir(parents=True, exist_ok=True)
    if output_dir_path.name == "askcos_results":
        askcos_result_dir = output_dir_path
    else:
        askcos_result_dir = output_dir_path / "askcos_results"
    askcos_result_dir.mkdir(parents=True, exist_ok=True)

    summary_path = askcos_result_dir / "askcos_batch_summary.json"
    search_fn = call_retro_star_tree_search if use_retro_star else call_mcts_tree_search
    method_name = "retro_star" if use_retro_star else "mcts"

    results = []
    success_count = 0
    failed_count = 0
    total = len(smiles_list)

    import sys
    print(f"[askcos_api] Starting batch: {total} SMILES, method={method_name}, "
          f"expansion_time={expansion_time}s", file=sys.stderr)
    t_start = time.time()

    for index, smiles in enumerate(smiles_list, start=1):
        smiles = str(smiles).strip()
        safe_name = sanitize_smiles_filename(smiles)
        output_json_path = askcos_result_dir / f"{index:04d}_{safe_name}.json"

        item = {
            "index": index,
            "smiles": smiles,
            "status": "failed",
            "output_json_path": str(output_json_path),
            "error": None,
        }

        try:
            api_response = search_fn(
                smiles=smiles,
                expansion_time=expansion_time,
                timeout=timeout,
            )

            # Check if API returned error
            if api_response.get("status_code") != 200:
                raise RuntimeError(
                    f"API status={api_response.get('status_code')}: "
                    f"{api_response.get('message', 'unknown error')}"
                )

            # Transform to Playwright-compatible format
            transformed = _transform_uds_to_playwright_format(api_response, smiles)

            # Save transformed (for pipeline)
            atomic_json(output_json_path, transformed)

            # Also save raw UDS response (for template_info extraction)
            raw_path = output_json_path.parent / "_raw_uds" / output_json_path.name
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(raw_path, api_response)

            item["status"] = "success"
            success_count += 1

            # Log stats
            stats = api_response.get("result", {}).get("stats", {})
            paths = stats.get("total_paths", 0)
            elapsed = time.time() - t_start
            rate = success_count / elapsed * 60 if elapsed > 0 else 0
            print(f"  [{index}/{total}] {safe_name[:40]:40s} "
                  f"paths={paths} t={stats.get('first_path_time', 0):.1f}s "
                  f"({rate:.1f}/min)", file=sys.stderr)

        except Exception as e:
            item["status"] = "failed"
            item["error"] = repr(e)
            failed_count += 1
            print(f"  [{index}/{total}] {safe_name[:40]:40s} FAILED: {e}", file=sys.stderr)

        finally:
            results.append(item)

            # Save partial summary
            partial_summary = {
                "success": True,
                "method": method_name,
                "txt_file": str(txt_file_path),
                "output_dir": str(askcos_result_dir),
                "total_smiles": total,
                "processed_count": len(results),
                "success_count": success_count,
                "failed_count": failed_count,
                "results": results,
                "summary_path": str(summary_path),
            }
            atomic_json(summary_path, partial_summary)
            atomic_json(output_dir_path / "progress.json", {"assigned": total, "processed": len(results), "success": success_count, "failed": failed_count, "current_smiles": smiles, "status": "running", "updated_at": time.time()})

    t_total = time.time() - t_start
    summary = {
        "success": True,
        "method": method_name,
        "txt_file": str(txt_file_path),
        "output_dir": str(askcos_result_dir),
        "total_smiles": total,
        "processed_count": len(results),
        "success_count": success_count,
        "failed_count": failed_count,
        "elapsed_sec": round(t_total, 1),
        "results": results,
        "summary_path": str(summary_path),
    }

    atomic_json(summary_path, summary)
    atomic_json(output_dir_path / "progress.json", {"assigned": total, "processed": len(results), "success": success_count, "failed": failed_count, "status": "done", "updated_at": time.time()})

    print(f"[askcos_api] Done: {success_count}/{total} succeeded, "
          f"{failed_count} failed in {t_total:.0f}s", file=sys.stderr)
    return summary


# =========================
# CLI entry point
# =========================

def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="ASKCOS retrosynthetic batch search via direct API (no Playwright)"
    )
    parser.add_argument(
        "--txt_file", type=str, required=True,
        help="Path to TXT file with one SMILES per line"
    )
    parser.add_argument(
        "--output_dir", type=str, default="example/cas_search_result",
        help="Output directory"
    )
    parser.add_argument(
        "--expansion_time", type=int, default=30,
        help="MCTS/RetroStar expansion time in seconds (default: 60)"
    )
    parser.add_argument(
        "--max_smiles", type=int, default=0,
        help="Max SMILES to process (0 = all)"
    )
    parser.add_argument(
        "--timeout", type=int, default=600,
        help="HTTP request timeout per SMILES (default: 600s)"
    )
    parser.add_argument(
        "--retro_star", action="store_true",
        help="Use RetroStar instead of MCTS"
    )

    args = parser.parse_args()

    result = askcos_api_batch_search(
        txt_file=args.txt_file,
        output_dir=args.output_dir,
        expansion_time=args.expansion_time,
        max_smiles=args.max_smiles,
        timeout=args.timeout,
        use_retro_star=args.retro_star,
    )

    print(json.dumps(result, ensure_ascii=False, indent=2))

    if result.get("success") is False:
        sys.exit(1)


if __name__ == "__main__":
    main()
