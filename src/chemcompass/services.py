"""Composition root: one place that wires store, compute adapter and job service."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .application.jobs import JobService
from .env import env_fallback
from .compute.release import ReleaseCompute, ReleaseConfig
from .infrastructure.db import JobStore
from .integrations.provider import ProviderStore, ProviderConfigurationError

_SOURCE_ROOT = Path(__file__).resolve().parents[2]
_STATE_HOME = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state").expanduser()
DEFAULT_RUNTIME = (
    _SOURCE_ROOT / "runtime"
    if (_SOURCE_ROOT / "pyproject.toml").is_file()
    else _STATE_HOME / "chemcompass" / "runtime"
)

#: A project/run identifier is a name, not a path. Letters, digits, dot, dash, underscore.
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class InvalidIdentifier(ValueError):
    """A project/run id that could escape the workspace root."""


def safe_identifier(value: str, kind: str = "identifier") -> str:
    if not isinstance(value, str) or not _IDENTIFIER.match(value) or ".." in value:
        raise InvalidIdentifier(
            "%s %r is not allowed: use 1-64 characters of letters, digits, dot, dash or "
            "underscore, with no '..' and no path separators" % (kind, value))
    return value


@dataclass
class Services:
    store: JobStore
    jobs: JobService
    compute_for: Callable[[Path], ReleaseCompute]
    runtime: Path
    model_api_ref: dict | None = None

    @property
    def checkpoints_db(self) -> Path:
        return self.runtime / "checkpoints.sqlite"

    def workspace_for(self, project_id: str, run_id: str) -> Path:
        """Workspace for one (project, run), guaranteed to sit under the workspaces root.

        The identifiers are validated, then the resolved path is checked for containment: a
        symlink or an unexpected component must not be able to point a job outside the root
        (review F04, 2026-12-03).
        """
        root = (self.runtime / "workspaces").resolve()
        candidate = (root / safe_identifier(project_id, "project_id")
                     / safe_identifier(run_id, "run_id")).resolve()
        if not candidate.is_relative_to(root):
            raise InvalidIdentifier("workspace %s escapes %s" % (candidate, root))
        return candidate


#: The ONLY environment a job may inject into a stage, and only for that stage.
#
# Anything else belongs to deployment configuration: a request parameter that can name an
# arbitrary variable would let a caller change where the release looks for its inputs, or which
# interpreter it reaches. The allowlist is per stage, so "approve the supplier scan" cannot also
# set a Stage 8 credential.
STAGE_ENV_ALLOWLIST: dict[str, frozenset[str]] = {
    "suppliers": frozenset({"CHEMCOMPASS_START_SUPPLIER_FALLBACK"}),
    # This round's spending cap. The CREDENTIALS are not here: they come from the job's
    # `model_api_ref`, loaded by the provider store, so a key never travels in request params.
    "selector": frozenset({"CHEMCOMPASS_STAGE8_MAX_CALLS"}),
}


def validate_stage_env(stages, stage_env) -> None:
    """Refuse a stage env the allowlist does not name -- before any job exists."""
    if not stage_env:
        return
    if not isinstance(stage_env, dict):
        raise ValueError("stage_env must map a stage to {NAME: value}")
    for stage, values in stage_env.items():
        if stage not in stages:
            raise ValueError("stage_env names %r, which this job does not run" % stage)
        if not isinstance(values, dict):
            raise ValueError("stage_env[%r] must be {NAME: value}" % stage)
        unknown = sorted(set(values) - set(STAGE_ENV_ALLOWLIST.get(stage, frozenset())))
        if unknown:
            raise ValueError("stage_env may not set %s for stage %r" % (unknown, stage))


def stage_env_values(stage: str, params) -> dict[str, str]:
    """The allowlisted variables this job sets for one stage (already validated at submit)."""
    values = ((params or {}).get("stage_env") or {}).get(stage) or {}
    return {str(name): str(value) for name, value in values.items()}


def build_services(runtime: str | Path | None = None, *, project_root: str | Path | None = None,
                   compute_python: str | None = None, max_attempts: int = 2,
                   budget_units: float | None = None, model_profile: str | None = 'default') -> Services:
    runtime_path = Path(runtime or env_fallback("CHEMCOMPASS_AGENT_RUNTIME") or DEFAULT_RUNTIME).expanduser().resolve()
    runtime_path.mkdir(parents=True, exist_ok=True)
    store = JobStore(runtime_path / "jobs.sqlite")
    providers = ProviderStore(runtime_path)
    try:
        selected_ref = providers.current_ref(model_profile) if model_profile else None
    except ProviderConfigurationError:
        selected_ref = None
    def compute_for(workspace: Path) -> ReleaseCompute:
        config = ReleaseConfig.from_env(workspace, project_root=project_root,
                                        compute_python=compute_python)
        Path(workspace).mkdir(parents=True, exist_ok=True)
        Path(workspace, "tmp").mkdir(parents=True, exist_ok=True)
        empty = {name: '' for name in ('CHEMCOMPASS_STAGE8_API_URL', 'CHEMCOMPASS_STAGE8_API_KEY',
                                       'CHEMCOMPASS_STAGE8_MODEL', 'CHEMCOMPASS_LLM_API_KEY',
                                       'OPENAI_API_KEY', 'DEEPSEEK_API_KEY')}
        return ReleaseCompute(config, env=empty, log_dir=Path(workspace) / "logs")

    def compute_for_job(job, stage):
        compute = compute_for(Path(job.work_dir))
        # Per-job, per-stage env: the operator's opt-in for the slow supplier scan is the only
        # entry the allowlist admits today.
        injected = stage_env_values(stage, job.spec.get('params'))
        if injected:
            compute.env.update(injected)
        if stage == 'selector':
            ref = (job.spec.get('params') or {}).get('model_api_ref')
            if ref is None:
                raise ProviderConfigurationError('No user model API profile is bound; configure and bind a profile before scoring')
            compute.env.update(providers.load(ref).stage8_env())
        return compute

    jobs = JobService(store, compute_for, max_attempts=max_attempts, budget_units=budget_units,
                      compute_for_job=compute_for_job, model_api_ref=selected_ref)
    return Services(store=store, jobs=jobs, compute_for=compute_for, runtime=runtime_path,
                    model_api_ref=selected_ref)
