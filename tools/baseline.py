#!/usr/bin/env python3
"""Record and verify the local integration baseline: LG with its bundled core and Web.

    python tools/baseline.py record      # write baseline/integration-baseline.json
    python tools/baseline.py verify      # compare the checkout to the recorded baseline

Why this exists: the Web backend, the agent layer and the compute core were all mid-change at the
same time, so "check out both HEADs" reproduced neither. A baseline names, for each of the three,
the commit AND the uncommitted patch (by content hash), so a difference is a fact rather than a
guess. Nothing here is absolute: repositories are found beside this one or through the documented
environment variables, so the record travels with the checkout.

What it does not claim: that the numbers are still valid. The recorded artifact hashes pin one
run's products; `verify` reports `skipped` when that workspace is not on this machine.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASELINE = ROOT / "baseline" / "integration-baseline.json"

#: name -> (env var, default relative to this checkout)
REPOS = {
    "agent": ("CHEMCOMPASS_LG_SRC", "."),
    "web": ("CHEMCOMPASS_WEB_ROOT", "../chemcompass-web"),
}

#: Products the acceptance quoted. Each attempt workspace is a single stage, so the same relative
#: name appears once per attempt; pinning them keeps "the numbers came from these files" from
#: becoming folklore.
ARTIFACTS = (
    "01_smiles/all_smiles.csv",
    "02_cas/cas.json",
    "02_cas/no_cas.txt",
    "05_routes_with_conditions/run_state.json",
    "06_for_chemrstrategist/run_state.json",
    "07_paroutes_all_steps/decisions.json",
)


def git(*args, cwd):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=False)


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()[:16]


#: This tool's own output. Counting it as "dirty" would make the record describe itself and change
#: every time it is written.
OWN_OUTPUT = ("baseline/",)


def repo_state(path: pathlib.Path) -> dict:
    """HEAD, the dirty file list and a content hash of the whole uncommitted change."""
    head = git("rev-parse", "HEAD", cwd=path).stdout.decode().strip()
    status = [line for line in git("status", "--porcelain", cwd=path).stdout.decode().splitlines()
              if line and not line[3:].strip().startswith(OWN_OUTPUT)]
    patch = git("diff", "HEAD", "--binary", cwd=path).stdout
    untracked = {}
    for line in status:
        if not line.startswith("??"):
            continue
        name = line[3:].strip()
        target = path / name
        if target.is_file():
            untracked[name] = _sha(target.read_bytes())
    return {
        "head": head,
        "head_subject": git("log", "-1", "--format=%s", cwd=path).stdout.decode().strip(),
        "dirty_files": len(status),
        "dirty_names": sorted(line[3:].strip() for line in status),
        "patch_sha256": _sha(patch),
        "untracked_sha256": untracked,
    }


def repos(*, historical_release: bool = False) -> dict[str, pathlib.Path]:
    found = {}
    configured = dict(REPOS)
    if historical_release:
        configured["release"] = ("CHEMCOMPASS_LG_PROJECT_ROOT", "../chemcompass_release")
    for name, (env, default) in configured.items():
        path = pathlib.Path(os.environ.get(env) or (ROOT / default)).resolve()
        if name == "agent" and (path / "chemcompass").is_dir():
            path = path.parent
        if (path / ".git").exists() or (path / "src" / "chemcompass").is_dir():
            found[name] = path
    return found


def python_version(executable: str) -> str:
    try:
        done = subprocess.run([executable, "-c", "import sys; print('.'.join(map(str, sys.version_info[:3])))"],
                              capture_output=True, text=True, check=True)
        return done.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "missing"


def _workspace_artifacts(base: pathlib.Path) -> dict[str, str]:
    """Hash every pinned product found under an attempt workspace, keyed by `<attempt>/<relative>`."""
    artifacts = {}
    for attempt in sorted(p for p in base.iterdir() if p.is_dir()) if base.is_dir() else []:
        for rel in ARTIFACTS:
            target = attempt / rel
            if target.is_file():
                artifacts["%s/%s" % (attempt.name, rel)] = _sha(target.read_bytes())
    return artifacts


def record(workspace: str | None) -> int:
    document = {"contract": "chemcompass.integration.baseline/1", "repos": {}}
    for name, path in repos().items():
        document["repos"][name] = {"dir": path.name, **repo_state(path)}
    document["interpreters"] = {
        "agent": python_version(os.environ.get("CHEMCOMPASS_LG_PYTHON", sys.executable)),
        "compute": python_version(os.environ.get("CHEMCOMPASS_LG_COMPUTE_PYTHON", "python3")),
        "web": python_version(os.environ.get("CHEMCOMPASS_WEB_PY", "python3")),
    }
    if workspace:
        document["workspace"] = {"name": pathlib.Path(workspace).name,
                                 "artifacts": _workspace_artifacts(pathlib.Path(workspace))}
    BASELINE.parent.mkdir(parents=True, exist_ok=True)
    BASELINE.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("recorded %s" % BASELINE.relative_to(ROOT))
    for name, state in document["repos"].items():
        print("  %-8s %s  dirty=%d  patch=%s" % (name, state["head"][:9], state["dirty_files"], state["patch_sha256"]))
    return 0


def _verdict(ok: bool | None, text: str) -> str:
    return ("SKIP " if ok is None else ("PASS " if ok else "FAIL ")) + text


def verify() -> int:
    if not BASELINE.is_file():
        print("no baseline recorded at %s" % BASELINE.relative_to(ROOT))
        return 2
    wanted = json.loads(BASELINE.read_text(encoding="utf-8"))
    found = repos(historical_release="release" in wanted["repos"])
    failures = 0
    for name, expected in wanted["repos"].items():
        path = found.get(name)
        if path is None:
            print(_verdict(None, "%s: not on this machine" % name))
            continue
        state = repo_state(path)
        ancestor = git("merge-base", "--is-ancestor", expected["head"], "HEAD", cwd=path).returncode == 0
        print(_verdict(ancestor, "%s: recorded %s is an ancestor of HEAD %s"
                       % (name, expected["head"][:9], state["head"][:9])))
        failures += 0 if ancestor else 1
        if name == "release":
            # The core is deliberately frozen locally: its uncommitted patch IS part of the
            # delivery, so a changed patch is a changed baseline, not a newer commit.
            same = state["patch_sha256"] == expected["patch_sha256"]
            print(_verdict(same, "release: uncommitted patch %s (recorded %s)"
                           % (state["patch_sha256"], expected["patch_sha256"])))
            failures += 0 if same else 1
            if not same:
                print("       changed files: %s" % ", ".join(state["dirty_names"][:8]))
        pending = state["dirty_names"]
        print(_verdict(None if pending else True, "%s: %d file(s) still uncommitted%s"
                       % (name, len(pending), (" -- " + ", ".join(pending[:6])) if pending else "")))
    workspace = os.environ.get("CHEMCOMPASS_BASELINE_WORKSPACE")
    recorded_workspace = wanted.get("workspace") or {}
    if recorded_workspace.get("artifacts"):
        if not workspace:
            print(_verdict(None, "%d recorded artifact(s); set CHEMCOMPASS_BASELINE_WORKSPACE to check"
                           % len(recorded_workspace["artifacts"])))
        else:
            now = _workspace_artifacts(pathlib.Path(workspace))
            for key, digest in sorted(recorded_workspace["artifacts"].items()):
                if key not in now:
                    print(_verdict(None, "artifact %s: not on this machine" % key))
                    continue
                same = now[key] == digest
                print(_verdict(same, "artifact %s" % key))
                failures += 0 if same else 1
    print("\n%s" % ("BASELINE OK" if failures == 0 else "%d failure(s)" % failures))
    return 0 if failures == 0 else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("record", "verify"))
    parser.add_argument("--workspace", help="run workspace to fingerprint (record only)")
    args = parser.parse_args(argv)
    return record(args.workspace) if args.action == "record" else verify()


if __name__ == "__main__":
    sys.exit(main())
