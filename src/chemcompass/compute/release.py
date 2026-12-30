"""Adapter over the untouched ChemCompass compute core.

Contract: this module *never* imports the release's Python modules into this process.
It executes the module CLI (``check.py`` / ``find.py`` / ``plan.py`` /
``select_routes.py``) in the compute interpreter, with an isolated workspace, and it
asks the release's own validator whether the stage is complete. The agent layer may
not decide that a stage succeeded -- only ``validate_stage()`` can.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..core import ROOT as BUNDLED_CORE
from ..env import env_fallback
from ..domain.models import ArtifactRef, ValidationReport
from ..domain.stages import StageSpec, stage_spec

PROBE = Path(__file__).with_name("probe_validate.py")
OBSERVER_PROBE = Path(__file__).with_name("probe_observer_gate.py")


@dataclass(frozen=True)
class ReleaseConfig:
    code_root: Path          # <release>/code
    project_root: Path       # <release>
    compute_python: str      # interpreter that has RDKit & friends
    workspace: Path

    @classmethod
    def from_env(cls, workspace: str | Path, *, project_root: str | Path | None = None,
                 compute_python: str | None = None) -> "ReleaseConfig":
        """Resolve explicit overrides, environment, then portable local defaults.

        Source checkouts and wheels both include the default core. Use an explicit
        project directory or CHEMCOMPASS_PROJECT for an alternative core. The active
        interpreter is used unless a separate compute environment is selected.
        The Web aliases CHEMCOMPASS_LG_PROJECT_ROOT and CHEMCOMPASS_LG_COMPUTE_PYTHON
        are also accepted.
        """
        project = Path(project_root or env_fallback("CHEMCOMPASS_PROJECT") or BUNDLED_CORE).expanduser()
        code_root = Path(os.environ.get("CHEMCOMPASS_CODE_ROOT") or project / "code").expanduser()
        python = compute_python or env_fallback("CHEMCOMPASS_COMPUTE_PYTHON") or sys.executable
        # Keep command names (e.g. python3) searchable through PATH.
        python = os.path.expanduser(python)
        return cls(code_root=code_root.resolve(), project_root=project.resolve(), compute_python=python,
                   workspace=Path(workspace).expanduser().resolve())


@dataclass
class RunResult:
    stage: str
    rc: int
    duration_s: float
    timed_out: bool
    log_path: str
    stdout_tail: str = ""
    stderr_tail: str = ""
    command: list[str] = field(default_factory=list)
    core_version: str | None = None


class ReleaseCompute:
    def __init__(self, config: ReleaseConfig, env: dict | None = None, log_dir: Path | None = None):
        self.config = config
        self.env = dict(env or {})
        self.log_dir = Path(log_dir or config.workspace / "logs")
        self.log_dir.mkdir(parents=True, exist_ok=True)

    # -- helpers ---------------------------------------------------------
    def _env(self) -> dict:
        merged = dict(os.environ)
        merged.update({
            "CHEMCOMPASS_ROOT": str(self.config.workspace),
            "CHEMCOMPASS_PROJECT": str(self.config.project_root),
            "TMPDIR": str(self.config.workspace / "tmp"),
            "CONDA_NO_PLUGINS": "true",
            "PYTHONUNBUFFERED": "1",
        })
        merged.update(self.env)
        Path(merged["TMPDIR"]).mkdir(parents=True, exist_ok=True)
        return merged

    @property
    def _cwd(self) -> Path:
        return self.config.project_root

    def code_version(self, stage: str, *, include_provider: bool = True) -> str:
        entry = self.config.code_root / stage_spec(stage).entry
        if not entry.exists():
            return "missing"
        digest = hashlib.sha256(entry.read_bytes())
        if self.config.code_root == BUNDLED_CORE / "code" or not include_provider:
            # The small module CLI is a dispatcher. Changes in its stage implementations or
            # shared helpers must also invalidate execution reuse.
            runtime_files = [
                self.config.code_root / "chemcompass.py",
                self.config.code_root / "shared/local_cas_db.json",
                *self.config.code_root.glob("*/*.py"),
                *(self.config.code_root / "shared/tools").glob("*.py"),
            ]
            for path in sorted(path for path in runtime_files if path.is_file()):
                digest.update(path.relative_to(self.config.code_root).as_posix().encode())
                digest.update(b"\0")
                digest.update(path.read_bytes())
                digest.update(b"\0")
        if stage == 'selector' and include_provider:
            # Provider changes invalidate LG execution reuse; key rotation does not.
            digest.update(json.dumps({name: self.env.get(name, '') for name in
                                      ('CHEMCOMPASS_STAGE8_API_URL', 'CHEMCOMPASS_STAGE8_MODEL')},
                                     sort_keys=True).encode())
        return digest.hexdigest()[:12]

    # -- execution -------------------------------------------------------
    def run_stage(self, stage: str, timeout_s: int | None = None, on_spawn=None) -> RunResult:
        spec = stage_spec(stage)
        entry = self.config.code_root / spec.entry
        if not entry.exists():
            raise FileNotFoundError("compute entry missing: %s" % entry)
        core_version = self.code_version(stage, include_provider=False)
        command = [self.config.compute_python, str(entry), "run", "--from", stage, "--to", stage]
        log_path = self.log_dir / ("%s.%s.log" % (stage, time.strftime("%Y%m%d_%H%M%S")))
        limit = int(timeout_s or spec.timeout_s)
        started = time.time()
        timed_out = False
        with open(log_path, "w", encoding="utf-8", errors="replace") as log:
            log.write("$ %s\n# cwd=%s work=%s\n" % (" ".join(command), self._cwd, self.config.workspace))
            log.flush()
            proc = subprocess.Popen(command, cwd=str(self._cwd), env=self._env(),
                                    stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True, text=True)
            if on_spawn is not None:
                on_spawn(proc.pid)          # == pgid, because start_new_session=True
            try:
                rc = proc.wait(timeout=limit)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    time.sleep(2)
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                rc = proc.wait(timeout=30)
        tail = self._tail(log_path)
        return RunResult(stage=stage, rc=rc, duration_s=round(time.time() - started, 2),
                         timed_out=timed_out, log_path=str(log_path),
                         stdout_tail=tail, stderr_tail="", command=command, core_version=core_version)

    @staticmethod
    def _tail(path: Path, n_chars: int = 4000) -> str:
        try:
            data = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return data[-n_chars:]

    # -- read paths (never write) ---------------------------------------
    def status_document(self, module: str | None = None) -> dict:
        """The release's own ``chemcompass.job_status/1`` document (read-only)."""
        entry = self.config.code_root / _module_entry(module)
        proc = subprocess.run([self.config.compute_python, str(entry), "status", "--json"],
                              cwd=str(self._cwd), env=self._env(), capture_output=True, text=True, timeout=300)
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            return {"contract": "chemcompass.job_status/1", "state": "failed",
                    "error_code": "status_unparsable", "stdout": proc.stdout[-2000:],
                    "stderr": proc.stderr[-2000:]}

    def validate_stage(self, stage: str) -> ValidationReport:
        """Ask the release's validator. The only authority on completion."""
        spec = stage_spec(stage)
        proc = subprocess.run([self.config.compute_python, str(PROBE), str(self.config.code_root), stage],
                              cwd=str(self._cwd), env=self._env(), capture_output=True, text=True, timeout=900)
        payload = _last_json(proc.stdout)
        if payload is None:
            return ValidationReport(stage=stage, ok=False,
                                    detail="validator probe failed (rc=%s): %s" % (proc.returncode, proc.stderr[-400:]),
                                    validator="probe:error")
        return ValidationReport(stage=stage, ok=bool(payload.get("ok")),
                                detail=payload.get("detail"), validator=payload.get("validator", "chemcompass.stage_check"))

    def observer_gate(self, stage: str) -> ValidationReport:
        """The Observer's own completion check for this stage (read-only)."""
        proc = subprocess.run([self.config.compute_python, str(OBSERVER_PROBE),
                               str(self.config.code_root), stage],
                              cwd=str(self._cwd), env=self._env(), capture_output=True, text=True,
                              timeout=900)
        payload = _last_json(proc.stdout)
        if payload is None:
            return ValidationReport(stage=stage, ok=False,
                                    detail="observer probe failed (rc=%s): %s"
                                           % (proc.returncode, proc.stderr[-400:]),
                                    validator="observer:error")
        return ValidationReport(stage=stage, ok=bool(payload.get("ok")),
                                detail=payload.get("detail"),
                                validator="pipeline_observer.%s" % payload.get("node_id"))

    def gate(self, stage: str) -> ValidationReport:
        """Advance only when BOTH authorities agree.

        Passing condition per stage is exactly the Observer's `check` (which delegates to
        the same release validators) PLUS the orchestrator's `_safe_stage_check`. They are
        two entry points into one implementation, so disagreement means something is
        genuinely inconsistent (half-written artifact, two schedulers, stale cache) and
        the stage must not advance. That is a data-integrity signal, never a retry.
        """
        validator = self.validate_stage(stage)
        observer = self.observer_gate(stage)
        if validator.ok and observer.ok:
            return ValidationReport(stage=stage, ok=True, detail=None,
                                    validator="validator+observer")
        if validator.ok != observer.ok:
            return ValidationReport(
                stage=stage, ok=False, validator="validator+observer",
                detail="gate_disagreement: validator=%s observer=%s | %s"
                       % (validator.ok, observer.ok, observer.detail or validator.detail or ""))
        return ValidationReport(stage=stage, ok=False, validator="validator+observer",
                                detail=validator.detail or observer.detail)

    def artifacts(self, stage: str) -> list[ArtifactRef]:
        """Artifact index for a stage: declared paths that exist in the workspace."""
        from ..domain.stages import ARTIFACT_PATHS
        refs: list[ArtifactRef] = []
        for rel in ARTIFACT_PATHS.get(stage, ()):
            path = self.config.workspace / rel
            if path.exists():
                refs.append(_artifact_ref(stage, path))
        if refs:
            return refs
        # fall back to whatever the release status document declares
        doc = self.status_document(stage_spec(stage).module)
        for entry in doc.get("stages", []):
            if entry.get("stage") != stage:
                continue
            for raw in entry.get("artifacts", []) or []:
                refs.append(_artifact_ref(stage, Path(raw)))
        return refs


def _module_entry(module: str | None) -> str:
    from ..domain.stages import STAGES
    from ..domain.stages import stage_spec as _spec
    if module is None:
        module = STAGES[0].module
    for spec in STAGES:
        if spec.module == module:
            return spec.entry
    return _spec(STAGES[0].name).entry


def _artifact_ref(stage: str, path: Path) -> ArtifactRef:
    exists = path.exists()
    kind = "unknown"
    n_files = total = None
    if exists and path.is_dir():
        kind = "dir"
        files = [p for p in path.rglob("*") if p.is_file()]
        n_files = len(files)
        total = sum(p.stat().st_size for p in files)
    elif exists:
        kind = "file"
        n_files = 1
        total = path.stat().st_size
    artifact_id = hashlib.sha256(("%s:%s" % (stage, path)).encode()).hexdigest()[:16]
    return ArtifactRef(artifact_id=artifact_id, stage=stage, path=str(path), exists=exists,
                       kind=kind, n_files=n_files, bytes=total)


def _last_json(text: str) -> dict | None:
    for line in reversed([l.strip() for l in text.splitlines() if l.strip()]):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    return None
