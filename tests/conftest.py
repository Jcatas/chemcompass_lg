from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from chemcompass.application.jobs import JobService                     # noqa: E402
from chemcompass.compute.release import RunResult                        # noqa: E402
from chemcompass.domain.models import ValidationReport                   # noqa: E402
from chemcompass.domain.stages import STAGE_ORDER                       # noqa: E402
from chemcompass.infrastructure.db import JobStore                       # noqa: E402


class FakeCompute:
    """Stands in for the release CLI. Records every invocation.

    ``state`` is shared across instances (one per call, like the real adapter) so the
    prerequisite probe sees what earlier stages produced.
    """

    def __init__(self, workspace, state, behaviour, log):
        self.workspace = pathlib.Path(workspace)
        self.config = SimpleNamespace(project_root=self.workspace, workspace=self.workspace)
        self.state = state
        self.behaviour = behaviour
        self.log = log

    def code_version(self, stage):
        return "fake-code-v1"

    def run_stage(self, stage, timeout_s=None, on_spawn=None):
        self.log.append(stage)
        if on_spawn is not None:
            on_spawn(0)
        rule = self.behaviour.get(stage, {})
        rc = rule.get("rc", 0)
        ok = rule.get("ok", rc == 0)
        self.state[stage] = "succeeded" if ok and rc == 0 else "failed"
        return RunResult(stage=stage, rc=rc, duration_s=0.01,
                         timed_out=rule.get("timed_out", False),
                         log_path=str(self.workspace / ("%s.log" % stage)),
                         stdout_tail=rule.get("tail", "ok"))

    def validate_stage(self, stage):
        rule = self.behaviour.get(stage, {})
        return ValidationReport(stage=stage, ok=rule.get("ok", rule.get("rc", 0) == 0),
                                detail=rule.get("detail"))

    def observer_gate(self, stage):
        rule = self.behaviour.get(stage, {})
        ok = rule.get("observer_ok", rule.get("ok", rule.get("rc", 0) == 0))
        return ValidationReport(stage=stage, ok=ok, detail=rule.get("observer_detail"),
                                validator="pipeline_observer.stage1-smiles")

    def gate(self, stage):
        validator = self.validate_stage(stage)
        observer = self.observer_gate(stage)
        if validator.ok and observer.ok:
            return ValidationReport(stage=stage, ok=True, validator="validator+observer")
        if validator.ok != observer.ok:
            return ValidationReport(stage=stage, ok=False, validator="validator+observer",
                                    detail="gate_disagreement: validator=%s observer=%s"
                                           % (validator.ok, observer.ok))
        return ValidationReport(stage=stage, ok=False, validator="validator+observer",
                                detail=validator.detail or observer.detail)

    def artifacts(self, stage):
        return []

    def status_document(self, module):
        return {"contract": "chemcompass.job_status/1", "module": module,
                "stages": [{"stage": s, "state": self.state.get(s, "pending"),
                            "artifacts": self.behaviour.get(s, {}).get("artifacts", [])}
                           for s in STAGE_ORDER]}


@pytest.fixture
def fake_env(tmp_path):
    state: dict[str, str] = {}
    behaviour: dict[str, dict] = {}
    log: list[str] = []
    store = JobStore(tmp_path / "jobs.sqlite")

    def compute_for(workspace):
        pathlib.Path(workspace).mkdir(parents=True, exist_ok=True)
        return FakeCompute(workspace, state, behaviour, log)

    service = JobService(store, compute_for, max_attempts=2)
    services = SimpleNamespace(store=store, jobs=service, compute_for=compute_for,
                               workspace_for=lambda project, run: tmp_path / "ws" / project / run)
    return SimpleNamespace(store=store, service=service, services=services, state=state,
                           behaviour=behaviour, log=log, tmp=tmp_path)
