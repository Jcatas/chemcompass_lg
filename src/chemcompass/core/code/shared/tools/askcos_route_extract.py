import os
import re
import json
from collections import defaultdict, deque
from typing import Any, Dict, List, Tuple, Optional, Set


try:
    from agents import function_tool
except Exception:
    def function_tool(func):
        return func


# ============================================================
# Policy
# ============================================================

EXTRACTION_POLICY = {
    "mode": "reaction_structure_only_score_free",
    "description": (
        "This extractor only keeps reaction-structure information needed for "
        "independent expert review. ASKCOS-provided scores, plausibility values, "
        "ranking values, model confidences, costs, and other evaluative metadata "
        "are intentionally excluded."
    ),
    "excluded_content": [
        "ASKCOS plausibility scores",
        "ASKCOS reaction scores",
        "template scores",
        "rank or ordering confidence",
        "model confidence",
        "precursor cost or price estimates",
        "atom economy or other route quality metrics",
        "raw ASKCOS evaluation metadata"
    ]
}


# ============================================================
# Basic helpers
# ============================================================

def _safe_filename(name: str) -> str:
    if not name:
        return "route"
    name = str(name)
    name = re.sub(r"[^\w\-.]+", "_", name)
    name = name.strip("_")
    return name[:180] or "route"


def _normalize_smiles(s: Any) -> str:
    if s is None:
        return ""
    return str(s).strip()


def _split_reaction_smiles(reaction_smiles: str) -> Tuple[List[str], List[str], List[str]]:
    """
    Split reaction SMILES into reactants, agents, products.

    Format:
        reactants > agents > products

    Often:
        reactants >> products
    is equivalent to:
        reactants > > products
    """

    reaction_smiles = _normalize_smiles(reaction_smiles)

    if not reaction_smiles:
        return [], [], []

    parts = reaction_smiles.split(">")

    if len(parts) == 3:
        reactants_part, agents_part, products_part = parts
    elif len(parts) == 2:
        reactants_part, products_part = parts
        agents_part = ""
    else:
        return [], [], []

    reactants = [
        _normalize_smiles(x)
        for x in reactants_part.split(".")
        if _normalize_smiles(x)
    ]

    agents = [
        _normalize_smiles(x)
        for x in agents_part.split(".")
        if _normalize_smiles(x)
    ]

    products = [
        _normalize_smiles(x)
        for x in products_part.split(".")
        if _normalize_smiles(x)
    ]

    return reactants, agents, products


def _load_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return json.load(f)


def _write_json(path: str, obj: Any):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


# ============================================================
# ASKCOS graph extraction helpers
# ============================================================

def _as_list_from_possible_dict(obj: Any) -> List[Any]:
    """
    ASKCOS graph nodes/edges may be represented either as a list or as a dict.
    This helper normalizes both to list.
    """

    if obj is None:
        return []

    if isinstance(obj, list):
        return obj

    if isinstance(obj, dict):
        out = []
        for k, v in obj.items():
            if isinstance(v, dict):
                vv = dict(v)
                if "id" not in vv and "node_id" not in vv:
                    vv["id"] = k
                out.append(vv)
            else:
                out.append(v)
        return out

    return []


def _extract_nodes_edges(data: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Try to find graph nodes and edges from several possible ASKCOS JSON layouts.
    """

    if isinstance(data, dict):
        if "nodes" in data and "edges" in data:
            nodes = _as_list_from_possible_dict(data.get("nodes"))
            edges = _as_list_from_possible_dict(data.get("edges"))
            return nodes, edges

        common_containers = [
            "graph",
            "tree",
            "route",
            "result",
            "results",
            "data",
            "output"
        ]

        for key in common_containers:
            if key in data:
                nodes, edges = _extract_nodes_edges(data[key])
                if nodes and edges:
                    return nodes, edges

        # Recursive fallback
        for _, v in data.items():
            nodes, edges = _extract_nodes_edges(v)
            if nodes and edges:
                return nodes, edges

    elif isinstance(data, list):
        for item in data:
            nodes, edges = _extract_nodes_edges(item)
            if nodes and edges:
                return nodes, edges

    return [], []


def _get_node_id(node: Dict[str, Any]) -> str:
    for key in ["id", "node_id", "uuid", "_id", "key"]:
        if key in node and node[key] is not None:
            return str(node[key])
    return ""


def _get_node_type(node: Dict[str, Any]) -> str:
    for key in ["type", "node_type", "kind", "class"]:
        if key in node and node[key] is not None:
            return str(node[key]).lower()
    return ""


def _get_node_smiles(node: Dict[str, Any]) -> str:
    for key in [
        "smiles",
        "canonical_smiles",
        "mol_smiles",
        "molecule_smiles",
        "chemical_smiles"
    ]:
        if key in node and node[key]:
            return _normalize_smiles(node[key])
    return ""


def _get_reaction_smiles(node: Dict[str, Any]) -> str:
    for key in [
        "reaction_smiles",
        "rxn_smiles",
        "mapped_reaction_smiles",
        "unmapped_reaction_smiles",
        "smiles"
    ]:
        value = node.get(key)
        if isinstance(value, str) and ">" in value:
            return _normalize_smiles(value)
    return ""


def _is_reaction_node(node: Dict[str, Any]) -> bool:
    node_type = _get_node_type(node)

    if "reaction" in node_type or node_type in {"rxn", "template"}:
        return True

    if _get_reaction_smiles(node):
        return True

    return False


def _is_chemical_node(node: Dict[str, Any]) -> bool:
    node_type = _get_node_type(node)

    if any(x in node_type for x in ["chemical", "molecule", "compound", "mol"]):
        return True

    if _is_reaction_node(node):
        return False

    if _get_node_smiles(node):
        return True

    return False


def _edge_source(edge: Dict[str, Any]) -> str:
    for key in ["source", "from", "src", "start", "u"]:
        if key in edge and edge[key] is not None:
            return str(edge[key])
    return ""


def _edge_target(edge: Dict[str, Any]) -> str:
    for key in ["target", "to", "dst", "end", "v"]:
        if key in edge and edge[key] is not None:
            return str(edge[key])
    return ""


def _build_graph_indexes(
    nodes: List[Dict[str, Any]],
    edges: List[Dict[str, Any]]
) -> Dict[str, Any]:

    node_by_id = {}
    chemical_node_ids = []
    reaction_node_ids = []

    for i, node in enumerate(nodes):
        node_id = _get_node_id(node)
        if not node_id:
            node_id = f"node_{i}"
            node["id"] = node_id

        node_by_id[node_id] = node

        if _is_reaction_node(node):
            reaction_node_ids.append(node_id)
        elif _is_chemical_node(node):
            chemical_node_ids.append(node_id)

    children = defaultdict(list)
    parents = defaultdict(list)
    normalized_edges = []

    for edge in edges:
        src = _edge_source(edge)
        tgt = _edge_target(edge)

        if not src or not tgt:
            continue

        children[src].append(tgt)
        parents[tgt].append(src)
        normalized_edges.append({"source": src, "target": tgt})

    return {
        "node_by_id": node_by_id,
        "chemical_node_ids": chemical_node_ids,
        "reaction_node_ids": reaction_node_ids,
        "children": children,
        "parents": parents,
        "edges": normalized_edges
    }


def _find_explicit_target_smiles(data: Any) -> str:
    """
    Try to find explicit target_smiles from raw ASKCOS JSON.
    This does not keep ASKCOS score information.
    """

    if isinstance(data, dict):
        for key in [
            "target_smiles",
            "target",
            "root_smiles",
            "product_smiles",
            "smiles"
        ]:
            value = data.get(key)
            if isinstance(value, str) and value and ">" not in value:
                return _normalize_smiles(value)

        for v in data.values():
            found = _find_explicit_target_smiles(v)
            if found:
                return found

    elif isinstance(data, list):
        for item in data:
            found = _find_explicit_target_smiles(item)
            if found:
                return found

    return ""


def _chemical_has_outgoing_reaction(
    chemical_id: str,
    indexes: Dict[str, Any]
) -> bool:
    children = indexes["children"]
    node_by_id = indexes["node_by_id"]

    for child_id in children.get(chemical_id, []):
        child = node_by_id.get(child_id, {})
        if _is_reaction_node(child):
            return True

    return False


def _chemical_has_incoming_reaction(
    chemical_id: str,
    indexes: Dict[str, Any]
) -> bool:
    parents = indexes["parents"]
    node_by_id = indexes["node_by_id"]

    for parent_id in parents.get(chemical_id, []):
        parent = node_by_id.get(parent_id, {})
        if _is_reaction_node(parent):
            return True

    return False


def _find_target_node(
    raw_data: Any,
    indexes: Dict[str, Any]
) -> Tuple[str, str, List[str]]:
    """
    Identify target molecule node.

    In retrosynthetic ASKCOS graphs, common orientation is:
        target chemical -> reaction node -> precursor chemicals

    Therefore target is often a chemical node with outgoing reaction and no incoming reaction.
    """

    warnings = []
    node_by_id = indexes["node_by_id"]
    chemical_node_ids = indexes["chemical_node_ids"]

    explicit_target_smiles = _find_explicit_target_smiles(raw_data)

    if explicit_target_smiles:
        for node_id in chemical_node_ids:
            smi = _get_node_smiles(node_by_id[node_id])
            if smi == explicit_target_smiles:
                return node_id, smi, warnings

    candidates = []

    for node_id in chemical_node_ids:
        has_out_rxn = _chemical_has_outgoing_reaction(node_id, indexes)
        has_in_rxn = _chemical_has_incoming_reaction(node_id, indexes)

        if has_out_rxn and not has_in_rxn:
            candidates.append(node_id)

    if candidates:
        node_id = candidates[0]
        return node_id, _get_node_smiles(node_by_id[node_id]), warnings

    # Fallback: chemical node with outgoing reaction
    for node_id in chemical_node_ids:
        if _chemical_has_outgoing_reaction(node_id, indexes):
            return node_id, _get_node_smiles(node_by_id[node_id]), warnings

    # Last fallback: first chemical node
    if chemical_node_ids:
        node_id = chemical_node_ids[0]
        warnings.append(
            "Target molecule could not be confidently identified; first chemical node was used."
        )
        return node_id, _get_node_smiles(node_by_id[node_id]), warnings

    warnings.append("No chemical node found; target molecule unavailable.")
    return "", "", warnings


def _chemical_record(node_id: str, indexes: Dict[str, Any]) -> Dict[str, Any]:
    node = indexes["node_by_id"].get(node_id, {})
    return {
        "node_id": node_id,
        "smiles": _get_node_smiles(node)
    }


def _chemical_records(node_ids: List[str], indexes: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        _chemical_record(node_id, indexes)
        for node_id in node_ids
    ]


def _set_without_empty(values: List[str]) -> Set[str]:
    return set(v for v in values if v)


def _compare_smiles_sets(
    graph_smiles: List[str],
    reaction_smiles_side: List[str]
) -> Dict[str, Any]:
    """
    Compare graph-derived molecule SMILES and reaction-SMILES-derived molecule SMILES.

    This is intentionally string-based and does not use ASKCOS scores.
    """

    graph_set = _set_without_empty(graph_smiles)
    rxn_set = _set_without_empty(reaction_smiles_side)

    return {
        "comparison_method": "exact_string_match_no_canonicalization",
        "exact_set_match": graph_set == rxn_set,
        "overlap": sorted(list(graph_set.intersection(rxn_set))),
        "only_in_graph": sorted(list(graph_set - rxn_set)),
        "only_in_reaction_smiles": sorted(list(rxn_set - graph_set)),
        "graph_count": len(graph_set),
        "reaction_smiles_count": len(rxn_set)
    }


def _match_score(graph_smiles: List[str], rxn_smiles: List[str]) -> int:
    return len(_set_without_empty(graph_smiles).intersection(_set_without_empty(rxn_smiles)))


def _guess_reaction_class(
    reactants: List[str],
    products: List[str],
    precursor_smiles_from_graph: List[str]
) -> str:
    """
    Lightweight structural hint only.

    This is not an ASKCOS score and should not be treated as proof.
    It is included to help support/critic/judge discuss the reaction class.
    """

    all_reactants_text = ".".join(reactants + precursor_smiles_from_graph)
    product_text = ".".join(products)

    has_halogen = any(x in all_reactants_text for x in ["Cl", "Br", "I"])
    has_nucleophilic_n = "N" in all_reactants_text
    product_has_n = "N" in product_text

    if has_halogen and has_nucleophilic_n and product_has_n:
        return (
            "possible C-N bond formation involving a halogenated precursor "
            "and an amine-like precursor; possible Buchwald-Hartwig amination "
            "or SNAr-like amination depending on substrate electronics and conditions"
        )

    if has_halogen:
        return (
            "possible halide substitution or cross-coupling type transformation; "
            "specific class requires chemical validation"
        )

    if len(reactants) >= 3 or len(precursor_smiles_from_graph) >= 3:
        return (
            "multi-precursor transformation; may represent convergent or "
            "multi-component chemistry and requires validation"
        )

    if len(reactants) == 2:
        return (
            "two-component transformation; specific reaction class requires "
            "chemical validation"
        )

    return "reaction class not confidently inferred from reaction SMILES"


def _order_reaction_nodes_from_target(
    target_node_id: str,
    indexes: Dict[str, Any]
) -> List[str]:
    """
    Traverse from target molecule along outgoing edges and collect reaction nodes.
    Assumes typical retrosynthetic graph orientation:
        chemical -> reaction -> precursor chemical
    """

    if not target_node_id:
        return []

    node_by_id = indexes["node_by_id"]
    children = indexes["children"]

    ordered_reactions = []
    seen_nodes = set()
    queue = deque([target_node_id])

    while queue:
        node_id = queue.popleft()

        if node_id in seen_nodes:
            continue

        seen_nodes.add(node_id)

        for child_id in children.get(node_id, []):
            child = node_by_id.get(child_id, {})

            if _is_reaction_node(child):
                if child_id not in ordered_reactions:
                    ordered_reactions.append(child_id)

                for grandchild_id in children.get(child_id, []):
                    if grandchild_id not in seen_nodes:
                        queue.append(grandchild_id)

            elif _is_chemical_node(child):
                if child_id not in seen_nodes:
                    queue.append(child_id)

    return ordered_reactions


def _infer_step_graph_roles(
    reaction_node_id: str,
    indexes: Dict[str, Any],
    reactants_from_rxn: List[str],
    products_from_rxn: List[str]
) -> Dict[str, Any]:
    """
    Infer which neighboring chemical nodes are parent/product side and precursor/reactant side.

    Typical retrosynthetic graph:
        parent chemical -> reaction node -> precursor chemicals

    Forward graph alternative:
        reactant chemicals -> reaction node -> product chemical

    We choose the orientation that better matches reaction_smiles.
    """

    node_by_id = indexes["node_by_id"]
    children = indexes["children"]
    parents = indexes["parents"]

    pred_chem_ids = [
        node_id
        for node_id in parents.get(reaction_node_id, [])
        if _is_chemical_node(node_by_id.get(node_id, {}))
    ]

    succ_chem_ids = [
        node_id
        for node_id in children.get(reaction_node_id, [])
        if _is_chemical_node(node_by_id.get(node_id, {}))
    ]

    pred_smiles = [
        _get_node_smiles(node_by_id[node_id])
        for node_id in pred_chem_ids
    ]

    succ_smiles = [
        _get_node_smiles(node_by_id[node_id])
        for node_id in succ_chem_ids
    ]

    # Retro orientation hypothesis:
    # parents are products/parent molecules; successors are precursors/reactants.
    retro_score = (
        _match_score(succ_smiles, reactants_from_rxn)
        + _match_score(pred_smiles, products_from_rxn)
    )

    # Forward orientation hypothesis:
    # parents are reactants/precursors; successors are products.
    forward_score = (
        _match_score(pred_smiles, reactants_from_rxn)
        + _match_score(succ_smiles, products_from_rxn)
    )

    if forward_score > retro_score:
        orientation = "forward_like_graph"
        parent_ids = succ_chem_ids
        precursor_ids = pred_chem_ids
    else:
        orientation = "retrosynthetic_like_graph"
        parent_ids = pred_chem_ids
        precursor_ids = succ_chem_ids

    parent_smiles = [
        _get_node_smiles(node_by_id[node_id])
        for node_id in parent_ids
    ]

    precursor_smiles = [
        _get_node_smiles(node_by_id[node_id])
        for node_id in precursor_ids
    ]

    return {
        "graph_orientation_inferred": orientation,
        "parent_chemical_ids": parent_ids,
        "parent_chemical_smiles": parent_smiles,
        "precursor_chemical_ids": precursor_ids,
        "precursor_chemical_smiles": precursor_smiles,
        "raw_predecessor_chemical_ids": pred_chem_ids,
        "raw_successor_chemical_ids": succ_chem_ids
    }

def _strip_askcos_evaluative_content(obj):
    """
    Recursively remove ASKCOS-provided evaluative/scoring fields.

    This is used to ensure the standardized route JSON only contains
    reaction-structure information and does not expose ASKCOS scoring,
    plausibility, ranking, cost, or other evaluation metadata to downstream agents.
    """

    banned_exact_keys = {
        "graph_metrics",
        "support_relevant_points",

        "score",
        "scores",
        "avg_score",
        "min_score",
        "max_score",
        "first_step_score",
        "template_score",
        "template_scores",
        "model_score",

        "plausibility",
        "avg_plausibility",
        "min_plausibility",
        "max_plausibility",
        "first_step_plausibility",

        "rank",
        "ranking",
        "route_rank",
        "cluster_id",

        "cost",
        "price",
        "precursor_cost",

        "atom_economy",
        "route_score",
        "route_scores",
        "confidence",
        "model_confidence"
    }

    banned_key_substrings = [
        "plausibility",
        "score",
        "rank",
        "cost",
        "price",
        "atom_economy",
        "template",
        "cluster"
    ]

    if isinstance(obj, dict):
        cleaned = {}

        for key, value in obj.items():
            key_str = str(key)
            key_lower = key_str.lower()

            if key_lower in banned_exact_keys:
                continue

            if any(substr in key_lower for substr in banned_key_substrings):
                continue

            cleaned[key] = _strip_askcos_evaluative_content(value)

        return cleaned

    if isinstance(obj, list):
        return [
            _strip_askcos_evaluative_content(x)
            for x in obj
        ]

    return obj

# ============================================================
# Main implementation
# ============================================================

def askcos_route_extract_impl(
    route_json_file: str,
    output_dir: str = "",
    route_id: str = ""
) -> Dict[str, Any]:
    """
    Extract only reaction-structure information from an ASKCOS route JSON.

    Important:
    - This function intentionally excludes ASKCOS scoring information.
    - It does not preserve plausibility, score, rank, cost, template score,
      model confidence, or other evaluative metadata.
    - The output is intended for independent Support/Critic/Judge review.
    """

    result: Dict[str, Any] = {
        "status": "failed",
        "message": "",
        "route_id": route_id or "",
        "source_file": route_json_file,
        "standardized_route_file": "",
        "extraction_policy": EXTRACTION_POLICY,
        "target_smiles": "",
        "target_node_id": "",
        "num_steps": 0,
        "num_reactions": 0,
        "terminal_starting_precursors": [],
        "terminal_starting_precursor_smiles": [],
        "terminal_starting_precursor_count": 0,
        "all_precursors_from_graph": [],
        "all_precursor_smiles_from_graph": [],
        "all_precursor_count_from_graph": 0,
        "intermediate_precursors": [],
        "intermediate_precursor_smiles": [],
        "intermediate_precursor_count": 0,
        "has_multi_precursor_step": False,
        "max_precursor_count_in_single_step": 0,
        "graph_summary": {},
        "steps": [],
        "warnings": []
    }

    try:
        if not route_json_file:
            result["message"] = "route_json_file is empty."
            return result

        if not os.path.exists(route_json_file):
            result["message"] = f"route_json_file does not exist: {route_json_file}"
            return result

        raw_data = _load_json(route_json_file)

        nodes, edges = _extract_nodes_edges(raw_data)

        if not nodes:
            result["message"] = "No graph nodes found in ASKCOS JSON."
            return result

        if not edges:
            result["warnings"].append(
                "No graph edges found in ASKCOS JSON. Extraction may be incomplete."
            )

        indexes = _build_graph_indexes(nodes, edges)
        node_by_id = indexes["node_by_id"]

        if not route_id:
            route_id = os.path.splitext(os.path.basename(route_json_file))[0]

        result["route_id"] = route_id

        if not output_dir:
            output_dir = os.path.join(
                os.path.dirname(os.path.abspath(route_json_file)),
                "route_evaluation_inputs"
            )

        os.makedirs(output_dir, exist_ok=True)

        target_node_id, target_smiles, target_warnings = _find_target_node(
            raw_data,
            indexes
        )

        result["warnings"].extend(target_warnings)
        result["target_node_id"] = target_node_id
        result["target_smiles"] = target_smiles

        reaction_node_ids = _order_reaction_nodes_from_target(
            target_node_id,
            indexes
        )

        if not reaction_node_ids:
            # Fallback: all reaction nodes
            reaction_node_ids = indexes["reaction_node_ids"]
            result["warnings"].append(
                "Could not order reaction nodes from target; using all reaction nodes in detected order."
            )

        result["num_reactions"] = len(indexes["reaction_node_ids"])
        result["num_steps"] = len(reaction_node_ids)

        result["graph_summary"] = {
            "num_nodes": len(nodes),
            "num_edges": len(indexes["edges"]),
            "num_chemical_nodes": len(indexes["chemical_node_ids"]),
            "num_reaction_nodes": len(indexes["reaction_node_ids"]),
            "graph_orientation_note": (
                "Orientation is inferred per step using graph neighbors and reaction_smiles. "
                "No ASKCOS scores are used."
            )
        }

        all_precursor_ids = []
        max_precursor_count = 0
        has_multi_precursor_step = False

        steps = []

        for idx, reaction_node_id in enumerate(reaction_node_ids, start=1):
            reaction_node = node_by_id.get(reaction_node_id, {})
            reaction_smiles = _get_reaction_smiles(reaction_node)

            reactants, agents, products = _split_reaction_smiles(reaction_smiles)

            graph_roles = _infer_step_graph_roles(
                reaction_node_id=reaction_node_id,
                indexes=indexes,
                reactants_from_rxn=reactants,
                products_from_rxn=products
            )

            precursor_ids = graph_roles["precursor_chemical_ids"]
            parent_ids = graph_roles["parent_chemical_ids"]
            precursor_smiles = graph_roles["precursor_chemical_smiles"]
            parent_smiles = graph_roles["parent_chemical_smiles"]

            precursor_count = len(precursor_ids)
            max_precursor_count = max(max_precursor_count, precursor_count)

            if precursor_count >= 3:
                has_multi_precursor_step = True

            all_precursor_ids.extend(precursor_ids)

            precursor_consistency = _compare_smiles_sets(
                graph_smiles=precursor_smiles,
                reaction_smiles_side=reactants
            )

            parent_product_consistency = _compare_smiles_sets(
                graph_smiles=parent_smiles,
                reaction_smiles_side=products
            )

            reaction_class_hint = _guess_reaction_class(
                reactants=reactants,
                products=products,
                precursor_smiles_from_graph=precursor_smiles
            )

            step = {
                "step_index": idx,
                "reaction_node_id": reaction_node_id,
                "reaction_smiles": reaction_smiles,

                "reactants_from_reaction_smiles": reactants,
                "reactant_count_from_reaction_smiles": len(reactants),

                "agents_from_reaction_smiles": agents,
                "agent_count_from_reaction_smiles": len(agents),

                "products_from_reaction_smiles": products,
                "product_count_from_reaction_smiles": len(products),

                "graph_orientation_inferred": graph_roles["graph_orientation_inferred"],

                "retrosynthetic_parent_chemicals_from_graph": _chemical_records(
                    parent_ids,
                    indexes
                ),
                "retrosynthetic_parent_smiles_from_graph": parent_smiles,

                "immediate_precursor_chemicals_from_graph": _chemical_records(
                    precursor_ids,
                    indexes
                ),
                "immediate_precursor_smiles_from_graph": precursor_smiles,
                "precursor_count_from_graph": precursor_count,

                "multi_precursor_reaction": precursor_count >= 3,

                "graph_vs_reaction_smiles_consistency": {
                    "precursors_vs_reactants": precursor_consistency,
                    "parents_vs_products": parent_product_consistency
                },

                "reaction_class_hint": reaction_class_hint,

                "condition_information": {
                    "conditions_extracted": False,
                    "condition_status": "not_extracted_from_askcos_route",
                    "note": (
                        "Reaction conditions are not included by this extractor. "
                        "Do not infer catalyst, solvent, base, temperature, yield, or literature precedent "
                        "unless provided by an independent condition/literature tool."
                    )
                }
            }

            if not reaction_smiles:
                result["warnings"].append(
                    f"Step {idx}: reaction_smiles not found for reaction node {reaction_node_id}."
                )

            if not precursor_consistency["exact_set_match"]:
                result["warnings"].append(
                    f"Step {idx}: graph precursors do not exactly match reaction_smiles reactants by string comparison."
                )

            steps.append(step)

        result["steps"] = steps
        result["has_multi_precursor_step"] = has_multi_precursor_step
        result["max_precursor_count_in_single_step"] = max_precursor_count

        # Deduplicate all graph precursors
        seen_precursor_ids = set()
        unique_precursor_ids = []

        for pid in all_precursor_ids:
            if pid not in seen_precursor_ids:
                seen_precursor_ids.add(pid)
                unique_precursor_ids.append(pid)

        result["all_precursors_from_graph"] = _chemical_records(
            unique_precursor_ids,
            indexes
        )
        result["all_precursor_smiles_from_graph"] = [
            x["smiles"]
            for x in result["all_precursors_from_graph"]
            if x.get("smiles")
        ]
        result["all_precursor_count_from_graph"] = len(
            result["all_precursors_from_graph"]
        )

        # Terminal vs intermediate precursors:
        # terminal = precursor chemical with no outgoing reaction
        terminal_ids = []
        intermediate_ids = []

        for pid in unique_precursor_ids:
            if _chemical_has_outgoing_reaction(pid, indexes):
                intermediate_ids.append(pid)
            else:
                terminal_ids.append(pid)

        result["terminal_starting_precursors"] = _chemical_records(
            terminal_ids,
            indexes
        )
        result["terminal_starting_precursor_smiles"] = [
            x["smiles"]
            for x in result["terminal_starting_precursors"]
            if x.get("smiles")
        ]
        result["terminal_starting_precursor_count"] = len(
            result["terminal_starting_precursors"]
        )

        result["intermediate_precursors"] = _chemical_records(
            intermediate_ids,
            indexes
        )
        result["intermediate_precursor_smiles"] = [
            x["smiles"]
            for x in result["intermediate_precursors"]
            if x.get("smiles")
        ]
        result["intermediate_precursor_count"] = len(
            result["intermediate_precursors"]
        )

        if not result["target_smiles"]:
            result["warnings"].append("Target SMILES could not be extracted.")

        if result["num_steps"] == 0:
            result["warnings"].append("No reaction steps were extracted.")

        if result["terminal_starting_precursor_count"] == 0:
            result["warnings"].append(
                "No terminal starting precursors were identified."
            )

        standardized_route_file = os.path.join(
            output_dir,
            f"{_safe_filename(route_id)}_standardized_route.json"
        )

        result["standardized_route_file"] = standardized_route_file
        result["status"] = "success"
        result["message"] = (
            "ASKCOS route extracted successfully using score-free "
            "reaction-structure-only policy."
        )

        result = _strip_askcos_evaluative_content(result)

        _write_json(standardized_route_file, result)

        return result

    except Exception as e:
        result["status"] = "failed"
        result["message"] = f"Exception during ASKCOS route extraction: {type(e).__name__}: {e}"
        return result


# ============================================================
# Agent tool wrapper
# ============================================================

@function_tool
def askcos_route_extract(
    route_json_file: str,
    output_dir: str = "",
    route_id: str = ""
) -> Dict[str, Any]:
    """
    Agent tool wrapper.

    Extract score-free reaction-structure information from an ASKCOS route JSON.

    This tool intentionally excludes ASKCOS scores, plausibility values, ranks,
    costs, and model confidence metadata to avoid biasing downstream expert agents.
    """

    return askcos_route_extract_impl(
        route_json_file=route_json_file,
        output_dir=output_dir,
        route_id=route_id
    )