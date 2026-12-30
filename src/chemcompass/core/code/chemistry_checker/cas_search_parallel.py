#!/usr/bin/env python3
"""
Parallel CAS search: split input → N concurrent workers → merge results.

Wraps the existing single-threaded cas_search_cli.py with concurrent subprocesses.
No changes to the original tool — just faster for large datasets.

Usage:
    # SDF input, 5 workers
    python3 code/chemistry_checker/cas_search_parallel.py \\
        --sdf_file input.sdf --output_dir /tmp/out --workers 5

    # CSV input, 10 workers
    python3 code/chemistry_checker/cas_search_parallel.py \\
        --csv_file molecules.csv --output_dir /tmp/out --workers 10

Speed reference:
    5 workers → ~5x (1230 mols: 65min → ~13min)
    10 workers → ~8-10x (1230 mols: 65min → ~7min)
"""

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from stage2_cas import validate_stage2_output, write_run_manifest
from pathlib import Path
from typing import Optional


# ── helpers ────────────────────────────────────────────────

CAS_PATTERN = re.compile(r"^\d{2,7}-\d{2}-\d$")
SCRIPT = Path(__file__).resolve().parent / "cas_search_cli.py"


def extract_smiles(sdf_file: str = "", csv_file: str = "") -> list[str]:
    """Extract unique SMILES from SDF or CSV without hitting PubChem."""
    mols = []
    if csv_file:
        import csv
        with open(csv_file, encoding="utf-8-sig") as f:
            # Use fixed comma delimiter to prevent csv.Sniffer from misclassifying digits in SMILES as separators
            dialect = csv.excel
            reader = csv.DictReader(f, dialect=dialect)
            if not reader.fieldnames:
                raise ValueError(f"No header in CSV: {csv_file}")
            fn_lower = {k.strip().lower(): k.strip() for k in reader.fieldnames}
            col = None
            for cand in ("smiles", "smi", "canonical_smiles", "isomeric_smiles"):
                if cand in fn_lower:
                    col = fn_lower[cand]
                    break
            if col is None:
                col = reader.fieldnames[0]
            for row in reader:
                s = (row.get(col, "") or "").strip()
                if s:
                    mols.append(s)
    else:
        from rdkit import Chem
        suppl = Chem.SDMolSupplier(sdf_file)
        for mol in suppl:
            if mol is None:
                continue
            try:
                s = Chem.MolToSmiles(mol, isomericSmiles=False)
                if s:
                    mols.append(s)
            except Exception:
                continue
    return list(dict.fromkeys(mols))


def split_list(items: list, n: int) -> list[list]:
    """Split list into n roughly-equal chunks."""
    k, m = divmod(len(items), n)
    chunks = []
    start = 0
    for i in range(n):
        size = k + (1 if i < m else 0)
        chunks.append(items[start:start + size])
        start += size
    return chunks


def write_temp_csv(smiles_list: list[str], tmpdir: str, idx: int) -> str:
    """Write a chunk of SMILES to a temp CSV file with SMILES header."""
    path = os.path.join(tmpdir, f"chunk_{idx:03d}.csv")
    with open(path, "w") as f:
        f.write("SMILES\n")
        for s in smiles_list:
            f.write(s + "\n")
    return path


def run_worker(txt_file: str, output_dir: str, worker_id: int, **kwargs) -> dict:
    """Run one cas_search_cli.py subprocess."""
    cmd = [
        sys.executable, str(SCRIPT),
        "--csv_file", txt_file,
        "--output_dir", output_dir,
    ]
    for key in ("max_retries", "retry_delay", "request_delay", "timeout"):
        if key in kwargs:
            cmd += [f"--{key}", str(kwargs[key])]

    t0 = time.time()
    assigned = max(0, sum(1 for _ in open(txt_file, encoding="utf-8")) - 1)
    progress_path = Path(output_dir) / "progress.json"
    progress_path.write_text(json.dumps({"worker_id": worker_id, "assigned": assigned, "processed": 0, "status": "running", "updated_at": time.time()}), encoding="utf-8")
    # 2026-08-12 (take 3): 1800s → 3600s. With the new global 2 req/s token
    # bucket shared across 20 workers, each worker effectively gets ~0.1 req/s
    # → each molecule needs ~20s (one CID fetch + one synonyms fetch). A
    # 130-molecule chunk needs ~43 min — 30 min was too tight and the master
    # killed all 20 workers mid-flight (Run found at 19:35, all 20 workers
    # reported "timed out after 1800 seconds" in stage2_cas.log). 60 min
    # leaves ~25% headroom above the predicted 43-min p50.
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    elapsed = time.time() - t0

    result = {"worker_id": worker_id, "elapsed": elapsed, "ok": False}
    try:
        data = json.loads(proc.stdout)
        result.update(data)
        result["ok"] = proc.returncode == 0
    except json.JSONDecodeError:
        result["error"] = proc.stderr[:500] or proc.stdout[:500]
    progress_path.write_text(json.dumps({"worker_id": worker_id, "assigned": assigned, "processed": assigned if proc.returncode == 0 else 0, "status": "done" if proc.returncode == 0 else "failed", "cas": result.get("cas_found_num", 0), "no_cas": result.get("no_cas_num", 0), "failed": result.get("failed_num", 0), "updated_at": time.time()}), encoding="utf-8")
    return result


def merge_results(worker_dirs: list[str], output_dir: str) -> dict:
    """Merge worker outputs only if their classification sets are complete and disjoint."""
    os.makedirs(output_dir, exist_ok=True)
    merged_cas, no_cas, failed = {}, set(), set()
    errors = []
    for directory in worker_dirs:
        files = {name: Path(directory) / name for name in ("cas.json", "no_cas.txt", "failed.txt")}
        absent = [name for name, path in files.items() if not path.is_file()]
        if absent:
            errors.append(f"{directory}: missing {','.join(absent)}")
            continue
        try:
            worker_cas = json.loads(files["cas.json"].read_text(encoding="utf-8"))
            worker_no_cas = {line.strip() for line in files["no_cas.txt"].read_text(encoding="utf-8").splitlines() if line.strip()}
            worker_failed = {line.strip() for line in files["failed.txt"].read_text(encoding="utf-8").splitlines() if line.strip()}
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{directory}: unreadable output: {exc}")
            continue
        worker_found = set(worker_cas)
        if worker_found & worker_no_cas or worker_found & worker_failed or worker_no_cas & worker_failed:
            errors.append(f"{directory}: overlapping classifications")
            continue
        for smiles, values in worker_cas.items():
            if smiles in merged_cas and merged_cas[smiles] != values:
                errors.append(f"{directory}: conflicting CAS values for {smiles}")
            merged_cas[smiles] = values
        no_cas.update(worker_no_cas)
        failed.update(worker_failed)
    if set(merged_cas) & no_cas or set(merged_cas) & failed or no_cas & failed:
        errors.append("cross-worker overlapping classifications")
    if errors:
        raise RuntimeError("; ".join(errors))
    Path(output_dir, "cas.json").write_text(json.dumps(merged_cas, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    for name, values in (("no_cas.txt", no_cas), ("failed.txt", failed)):
        Path(output_dir, name).write_text("".join(value + chr(10) for value in sorted(values)), encoding="utf-8")
    return {"json_path": str(Path(output_dir, "cas.json")), "txt_path": str(Path(output_dir, "no_cas.txt")),
            "failed_path": str(Path(output_dir, "failed.txt")), "mol_num": len(merged_cas) + len(no_cas) + len(failed),
            "cas_found_num": len(merged_cas), "no_cas_num": len(no_cas), "failed_num": len(failed)}


# ── main ───────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Parallel CAS search via PubChem (concurrent subprocess workers)"
    )
    parser.add_argument("--sdf_file", default=None)
    parser.add_argument("--csv_file", default=None)
    parser.add_argument("--output_dir", required=True)
    parser.add_argument("--workers", type=int, default=20,
                        help="Number of parallel workers (default: 20; capped at 20 for external APIs)")
    parser.add_argument("--max_retries", type=int, default=2)
    parser.add_argument("--retry_delay", type=float, default=5)
    parser.add_argument("--request_delay", type=float, default=0.5)
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument(
        "--resume_dir", default=None,
        help=("Optional directory holding prior worker_* subdirs with cas.json. "
              "SMILES already classified in those workers are pre-marked and "
              "excluded from this run's chunks, then their results are merged "
              "at the end. Use after a partial run (e.g. observer restart).")
    )
    parser.add_argument(
        "--resume_include_failed", action="store_true",
        help=("By default, resume only trusts cas.json and no_cas.txt from "
              "prior workers; failed.txt contents are re-queued (most Stage-2 "
              "failures are transient PubChem circuit cooldown errors, not "
              "real PubChem-has-no-record). Pass this flag to also trust "
              "failed.txt as terminal.")
    )

    args = parser.parse_args()

    if not args.sdf_file and not args.csv_file:
        print(json.dumps({"error": "Either --sdf_file or --csv_file required"}))
        sys.exit(1)
    if args.sdf_file and args.csv_file:
        print(json.dumps({"error": "Provide only one of --sdf_file or --csv_file"}))
        sys.exit(1)

    input_file = args.sdf_file or args.csv_file
    if not os.path.exists(input_file):
        print(json.dumps({"error": f"File not found: {input_file}"}))
        sys.exit(1)

    workers = max(1, min(args.workers, 20))

    # Step 1: extract SMILES
    print(f"[parallel] Extracting SMILES from {input_file} ...", file=sys.stderr)
    mols = extract_smiles(
        sdf_file=args.sdf_file or "",
        csv_file=args.csv_file or "",
    )
    total = len(mols)
    print(f"[parallel] {total} unique molecules, {workers} workers", file=sys.stderr)

    if total == 0:
        print(json.dumps({"error": "No molecules extracted"}))
        sys.exit(1)

    # Step 1.5 (2026-08-12): resume support — read prior completed workers,
    # remove their SMILES from the queue, and merge their results at the end.
    resume_cas = {}
    resume_no_cas = set()
    resume_failed = set()
    if args.resume_dir:
        resume_dir = os.path.abspath(args.resume_dir)
        if os.path.isdir(resume_dir):
            prior_workers = sorted(
                d for d in os.listdir(resume_dir)
                if d.startswith("worker_") and os.path.isdir(os.path.join(resume_dir, d))
            )
            for w in prior_workers:
                wdir = os.path.join(resume_dir, w)
                cas_file = os.path.join(wdir, "cas.json")
                if not os.path.exists(cas_file):
                    continue  # incomplete worker — its SMILES get re-queued
                try:
                    with open(cas_file, encoding="utf-8") as f:
                        worker_cas = json.load(f)
                except (OSError, json.JSONDecodeError):
                    continue
                resume_cas.update(worker_cas)
                aux_sources = [("no_cas.txt", resume_no_cas)]
                if args.resume_include_failed:
                    aux_sources.append(("failed.txt", resume_failed))
                for aux_name, aux_set in aux_sources:
                    aux_path = os.path.join(wdir, aux_name)
                    if os.path.exists(aux_path):
                        with open(aux_path, encoding="utf-8") as f:
                            for line in f:
                                line = line.strip()
                                if line:
                                    aux_set.add(line)
            done_set = set(resume_cas) | resume_no_cas | resume_failed
            before = len(mols)
            mols = [m for m in mols if m not in done_set]
            print(f"[parallel] resume: loaded {len(prior_workers)} workers from {resume_dir} — "
                  f"{before - len(mols)} SMILES already classified, "
                  f"{len(mols)} remaining", file=sys.stderr)
        else:
            print(f"[parallel] resume_dir {resume_dir} not found — running fresh",
                  file=sys.stderr)

    # Step 2: split into chunks
    chunks = split_list(mols, workers)
    chunk_sizes = [len(c) for c in chunks]
    print(f"[parallel] Chunks: {chunk_sizes}", file=sys.stderr)

    # Step 3: run workers in parallel
    tmp_root = os.environ.get("TMPDIR")
    if tmp_root:
        os.makedirs(tmp_root, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="cas_parallel_", dir=tmp_root)
    worker_dirs = []
    wid_to_dir = {}

    shared_kwargs = {
        "max_retries": args.max_retries,
        "retry_delay": args.retry_delay,
        "request_delay": args.request_delay,
        "timeout": args.timeout,
    }

    t_start = time.time()

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {}
        for i, chunk in enumerate(chunks):
            if not chunk:
                continue
            txt_file = write_temp_csv(chunk, tmpdir, i)
            out_dir = os.path.join(tmpdir, f"worker_{i:03d}")
            os.makedirs(out_dir, exist_ok=True)
            worker_dirs.append(out_dir)
            wid_to_dir[i] = out_dir

            fut = pool.submit(run_worker, txt_file, out_dir, i, **shared_kwargs)
            futures[fut] = i

        worker_failures = []
        for fut in concurrent.futures.as_completed(futures):
            wid = futures[fut]
            try:
                r = fut.result()
                status = "OK" if r.get("ok") else f"FAIL: {r.get('error', '?')[:80]}"
                cas_found = r.get("cas_found_num", 0)
                elapsed = r.get("elapsed", 0)
                print(f"  [worker {wid:2d}] {status:5s}  cas_found={cas_found}  "
                      f"t={elapsed:.0f}s", file=sys.stderr)
                if not r.get("ok"):
                    worker_failures.append({"worker": wid, "error": r.get("error", "non-zero exit")})
            except Exception as exc:
                worker_failures.append({"worker": wid, "error": str(exc)})
        if worker_failures:
            # 2026-08-12: one bad worker used to kill the whole run (sys.exit(2))
            # even after the other 19 finished cleanly. With --resume_dir, it's
            # better to merge what we have and let the next run pick up the
            # leftover — so we warn but continue with the successful worker_dirs.
            print(f"[parallel] WARN: {len(worker_failures)} workers failed — "
                  f"merging the {len(worker_dirs) - len(worker_failures)} that succeeded. "
                  f"Re-run with --resume_dir to pick up the missing SMILES.",
                  file=sys.stderr)
            # Drop failed worker dirs from the merge set
            failed_wids = {wf["worker"] for wf in worker_failures}
            worker_dirs = [d for wid, d in wid_to_dir.items() if wid not in failed_wids]
            if not worker_dirs:
                print(json.dumps({"error": "all_workers_failed",
                                  "workers": worker_failures}), file=sys.stderr)
                sys.exit(2)

    # Step 4: merge and enforce the Stage 2 partition contract.
    print(f"[parallel] Merging results ...", file=sys.stderr)
    if resume_cas or resume_no_cas or resume_failed:
        # Append resume data to the worker_dirs set so merge_results picks it up
        resume_synth = os.path.join(tmpdir, "_resume_synth")
        os.makedirs(resume_synth, exist_ok=True)
        Path(resume_synth, "cas.json").write_text(
            json.dumps(resume_cas, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")
        Path(resume_synth, "no_cas.txt").write_text(
            "".join(s + chr(10) for s in sorted(resume_no_cas)), encoding="utf-8")
        Path(resume_synth, "failed.txt").write_text(
            "".join(s + chr(10) for s in sorted(resume_failed)), encoding="utf-8")
        worker_dirs = [resume_synth] + worker_dirs
    summary = merge_results(worker_dirs, args.output_dir)
    if args.csv_file:
        valid, validation = validate_stage2_output(args.csv_file, args.output_dir)
        summary["validation"] = validation
        write_run_manifest(args.output_dir, args.csv_file, workers=workers, request_delay=args.request_delay, validation=validation)
        if not valid:
            print(json.dumps({"error": "stage2_validation_failed", "validation": validation}), file=sys.stderr)
            sys.exit(3)

    # Cleanup
    try:
        shutil.rmtree(tmpdir)
    except Exception:
        pass

    t_total = time.time() - t_start
    summary["elapsed_sec"] = round(t_total, 1)
    summary["workers"] = workers
    summary["input_file"] = input_file

    print(f"[parallel] Done: {summary['cas_found_num']}/{total} CAS found "
          f"in {t_total:.0f}s ({total/t_total*60:.0f} mols/min)", file=sys.stderr)

    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
