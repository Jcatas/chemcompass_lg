#!/usr/bin/env python3
"""Stage 1 SMILES extraction and validation; SDF paths come from a manifest."""
from __future__ import annotations
import argparse, csv, json
from collections import defaultdict
from pathlib import Path
from typing import Iterable
from rdkit import Chem

DEFAULT_OUTPUT_NAME = "all_smiles.csv"
REQUIRED_HEADERS = ("SMILES", "sources")

def load_stage1_sources(manifest_path: Path | str, input_root: Path | str | None = None) -> list[tuple[str, Path]]:
    manifest_path = Path(manifest_path)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = data.get("sources")
    if not isinstance(entries, list) or not entries:
        raise ValueError("manifest must contain a non-empty 'sources' list")
    root = Path(input_root) if input_root is not None else Path(data.get("input_root", manifest_path.parent))
    result, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("every source must be an object with label and path")
        label, raw_path = entry.get("label"), entry.get("path")
        if not isinstance(label, str) or not label.strip() or not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("every source needs non-empty label and path")
        if label in seen:
            raise ValueError(f"duplicate source label: {label}")
        seen.add(label)
        path = Path(raw_path)
        result.append((label, path if path.is_absolute() else root / path))
    return result

def deuterium_to_protium(mol):
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() == 1 and atom.GetIsotope() == 2:
            atom.SetIsotope(0)
    return mol

def extract_smiles(sources: Iterable[tuple[str, Path]], output_file: Path) -> dict:
    smi_sources = defaultdict(set)
    total = failed = 0
    labels = []
    for label, sdf_path in sources:
        labels.append(label)
        if not sdf_path.is_file():
            raise FileNotFoundError(f"SDF not found for {label}: {sdf_path}")
        for mol in Chem.SDMolSupplier(str(sdf_path), sanitize=False, removeHs=False):
            if mol is None:
                failed += 1; continue
            total += 1
            try:
                Chem.SanitizeMol(mol)
                smi = Chem.MolToSmiles(Chem.RemoveHs(deuterium_to_protium(mol)), canonical=True)
            except Exception:
                failed += 1; continue
            smi_sources[smi].add(label)
    if failed:
        raise ValueError(f"Stage 1 rejected {failed} unreadable or unsanitizable SDF records")
    explicit_h = sum("[H]" in smi for smi in smi_sources)
    if explicit_h:
        raise ValueError(f"Stage 1 generated {explicit_h} SMILES containing standalone [H]")
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with output_file.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle); writer.writerow(REQUIRED_HEADERS)
        for smi in sorted(smi_sources):
            writer.writerow((smi, "|".join(sorted(smi_sources[smi]))))
    return {"molecules_read": total, "failed": failed, "rows": len(smi_sources),
            "multi_source": sum(len(x) > 1 for x in smi_sources.values()), "standalone_h": explicit_h,
            "sources": sorted(labels), "output": str(output_file)}

def validate_stage1_output(output_file: Path | str, expected_sources: set[str] | None = None) -> tuple[bool, dict]:
    output_file = Path(output_file)
    summary = {"file": str(output_file), "rows": 0, "multi_source": 0, "errors": []}
    if not output_file.is_file():
        summary["errors"].append("missing_output"); return False, summary
    try:
        with output_file.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            if tuple(reader.fieldnames or ()) != REQUIRED_HEADERS:
                summary["errors"].append("invalid_header"); return False, summary
            rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error):
        summary["errors"].append("unreadable_csv"); return False, summary
    if not rows:
        summary["errors"].append("empty_output"); return False, summary
    seen = set()
    for row in rows:
        smiles, sources = row["SMILES"].strip(), row["sources"].strip()
        if not smiles: summary["errors"].append("empty_smiles"); continue
        if smiles in seen: summary["errors"].append("duplicate_smiles")
        seen.add(smiles)
        if "[H]" in smiles: summary["errors"].append("explicit_hydrogen")
        if Chem.MolFromSmiles(smiles) is None: summary["errors"].append("invalid_smiles")
        labels = [x for x in sources.split("|") if x]
        if not labels: summary["errors"].append("empty_sources")
        elif len(labels) != len(set(labels)): summary["errors"].append("duplicate_source_label")
        elif expected_sources is not None and not set(labels).issubset(expected_sources): summary["errors"].append("unknown_source_label")
        if len(labels) > 1: summary["multi_source"] += 1
    summary["rows"] = len(rows); summary["errors"] = sorted(set(summary["errors"]))
    return not summary["errors"], summary

def main():
    parser = argparse.ArgumentParser(description="Extract validated Stage 1 SMILES from manifest-defined SDFs")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--input-root", type=Path)
    args = parser.parse_args()
    try:
        sources = load_stage1_sources(args.manifest, args.input_root)
        summary = extract_smiles(sources, args.output)
        valid, report = validate_stage1_output(args.output, {label for label, _ in sources})
        if not valid: raise ValueError(f"post-write validation failed: {report['errors']}")
    except Exception as exc:
        print(f"ERROR: {exc}"); return 1
    print(json.dumps({**summary, "validation": report}, sort_keys=True)); return 0
if __name__ == "__main__": raise SystemExit(main())
