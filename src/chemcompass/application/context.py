"""Explicit run context.

The release resolves its workspace at *import* time (``_paths.py``), which is fine for
one job per process and unsafe for several. Rather than changing that, every job here
gets its own workspace directory and its own subprocess: the ambiguity is contained,
not spread. This is the "keep subprocess isolation first, introduce RunContext later"
step of the plan, with the context already explicit at our layer.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path


def slug(value: str, limit: int = 40) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return (cleaned or "run")[:limit]


@dataclass(frozen=True)
class RunContext:
    project_id: str
    run_id: str
    workspace: Path
    code_root: Path
    project_root: Path
    compute_python: str
    job_id: str = ""
    params: dict = field(default_factory=dict)
    extra_env: dict = field(default_factory=dict)

    @property
    def tmp_dir(self) -> Path:
        return self.workspace / "tmp"

    @property
    def log_dir(self) -> Path:
        return self.workspace / "logs"

    @property
    def run_dir(self) -> Path:
        return self.workspace / "runs" / self.run_id

    def ensure(self) -> "RunContext":
        for path in (self.workspace, self.tmp_dir, self.log_dir, self.run_dir):
            path.mkdir(parents=True, exist_ok=True)
        return self

    def env(self) -> dict:
        env = {
            "CHEMCOMPASS_ROOT": str(self.workspace),
            "CHEMCOMPASS_PROJECT": str(self.project_root),
            "TMPDIR": str(self.tmp_dir),
            "CONDA_NO_PLUGINS": "true",
            "PYTHONUNBUFFERED": "1",
        }
        if self.job_id:
            env["CHEMCOMPASS_JOB_ID"] = self.job_id
        env.update({str(k): str(v) for k, v in self.extra_env.items()})
        base = dict(os.environ)
        base.update(env)
        return base

    def fingerprint(self) -> str:
        """Stable identity of (project, run, params) -- part of every execution key."""
        raw = "|".join([self.project_id, self.run_id, str(sorted(self.params.items()))])
        return hashlib.sha256(raw.encode()).hexdigest()[:16]
