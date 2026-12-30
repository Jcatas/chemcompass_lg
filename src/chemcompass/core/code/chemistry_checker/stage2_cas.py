#!/usr/bin/env python3
"""Stage 2 CAS result contract, run manifest, and deterministic retry planning."""
from __future__ import annotations
import csv, hashlib, json, re
from datetime import datetime, timezone
from pathlib import Path

CAS_PATTERN = re.compile(r"^\d{2,7}-\d{2}-\d$")
OUTPUT_FILES = ("cas.json", "no_cas.txt", "failed.txt")

def read_stage1_smiles(csv_file: Path | str) -> set[str]:
    with Path(csv_file).open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or "SMILES" not in reader.fieldnames:
            raise ValueError("Stage 1 CSV must include SMILES header")
        smiles = {row["SMILES"].strip() for row in reader if row.get("SMILES", "").strip()}
    if not smiles:
        raise ValueError("Stage 1 CSV contains no SMILES")
    return smiles

def _read_lines(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

def validate_stage2_output(input_csv: Path | str, output_dir: Path | str) -> tuple[bool, dict]:
    input_csv, output_dir = Path(input_csv), Path(output_dir)
    report = {"input_count": 0, "cas_count": 0, "no_cas_count": 0, "failed_count": 0, "errors": []}
    try:
        inputs = read_stage1_smiles(input_csv)
    except (OSError, ValueError, csv.Error) as exc:
        report["errors"].append(f"invalid_stage1_input:{exc}")
        return False, report
    report["input_count"] = len(inputs)
    missing = [name for name in OUTPUT_FILES if not (output_dir / name).is_file()]
    if missing:
        report["errors"].append("missing_outputs:" + ",".join(missing))
        return False, report
    try:
        cas = json.loads((output_dir / "cas.json").read_text(encoding="utf-8"))
        no_cas_list, failed_list = _read_lines(output_dir / "no_cas.txt"), _read_lines(output_dir / "failed.txt")
    except (OSError, json.JSONDecodeError) as exc:
        report["errors"].append(f"unreadable_outputs:{exc}")
        return False, report
    if not isinstance(cas, dict):
        report["errors"].append("invalid_cas_json")
        return False, report
    cas_set, no_cas, failed = set(cas), set(no_cas_list), set(failed_list)
    report.update(cas_count=len(cas_set), no_cas_count=len(no_cas), failed_count=len(failed))
    if len(no_cas_list) != len(no_cas): report["errors"].append("duplicate_no_cas")
    if len(failed_list) != len(failed): report["errors"].append("duplicate_failed")
    if cas_set.intersection(no_cas): report["errors"].append("overlap_cas_no_cas")
    if cas_set.intersection(failed): report["errors"].append("overlap_cas_failed")
    if no_cas.intersection(failed): report["errors"].append("overlap_no_cas_failed")
    if (cas_set | no_cas | failed).difference(inputs): report["errors"].append("output_not_in_input")
    if inputs.difference(cas_set).difference(no_cas).difference(failed): report["errors"].append("unaccounted_input")
    for values in cas.values():
        if not isinstance(values, list) or not values or any(not isinstance(v, str) or not CAS_PATTERN.fullmatch(v) for v in values):
            report["errors"].append("invalid_cas_value"); break
    # failed threshold: block only when >= 1% of inputs (or higher threshold for web mode)
    import os
    fail_rate = len(failed) / len(inputs) if inputs else 0.0
    report["fail_rate"] = fail_rate
    
    # web mode tolerates a higher failure rate (unstable network)
    web_mode = os.environ.get("CHEMCOMPASS_SUPPLIERS_PARALLEL_ALL") == "1"
    threshold = 0.20 if web_mode else 0.01  # web mode tolerates 20%, Observer mode is strict at 1%
    # Expose the threshold the validator actually used, so the orchestrator never has to keep a
    # second copy of the constant (it used to hard-code 0.01 and disagree with web mode).
    report["fail_threshold"] = threshold

    if fail_rate >= threshold:
        report["errors"].append(f"failed_records_exceed_{int(threshold*100)}pct")
    elif failed:
        report.setdefault("warnings", []).append(f"failed_records_under_{int(threshold*100)}pct:{len(failed)}/{len(inputs)}={fail_rate:.4%}")

    # A non-empty failed.txt is NOT a complete Stage 2 state, whatever the rate. `failed.txt` is
    # a TRANSIENT artifact: chemcompass.stage_cas() must either retry those molecules (>= the
    # threshold) or merge them into no_cas.txt (< the threshold) and clear the file. While it is
    # non-empty the failed molecules are in NEITHER cas.json NOR no_cas.txt, so reporting
    # "valid" let the orchestrator return True immediately -- and the merge branch below it was
    # never reached. A molecule then vanished from the pipeline entirely (no route planning, no
    # supplier lookup) with no error anywhere. The old code only warned under the threshold.
    # (6th external review, 2026-09-27.)
    if failed:
        report["errors"].append("unresolved_failed_records")

    report["errors"] = sorted(set(report["errors"]))
    return not report["errors"], report

def build_retry_plan(output_dir: Path | str, report: dict) -> dict:
    failed_path = Path(output_dir) / "failed.txt"
    smiles = sorted(set(_read_lines(failed_path))) if failed_path.is_file() else []
    return {"action": "retry_failed_only" if smiles else "no_retry_needed", "smiles": smiles,
            "failed_count": len(smiles), "created_at": datetime.now(timezone.utc).isoformat()}

def sha256(path: Path | str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def write_run_manifest(output_dir: Path | str, input_csv: Path | str, *, workers: int, request_delay: float, validation: dict) -> Path:
    output_dir, input_csv = Path(output_dir), Path(input_csv)
    payload = {"input_csv": str(input_csv), "input_sha256": sha256(input_csv), "input_count": validation["input_count"],
               "workers": workers, "request_delay": request_delay, "sources": ["local_cache", "pubchem", "cactus"],
               "validation": validation, "completed_at": datetime.now(timezone.utc).isoformat()}
    path = output_dir / "cas_run_manifest.json"; path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path
