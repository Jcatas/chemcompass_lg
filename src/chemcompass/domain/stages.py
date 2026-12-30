"""The stage contract, as data.

One ordered list drives planning, dependency checks, timeouts and interpreter
selection. Nothing here re-implements a pipeline rule: ``entry`` is the module CLI
that the release already publishes, and ``depends_on`` mirrors the release DAG
(smiles -> cas -> suppliers -> askcos -> routes -> conditions -> format -> paroutes -> selector).

Note the data boundary this preserves: Stage 3 (``askcos``) reads the strict
``02_cas/no_cas.txt`` written by Stage 2. Stage 2b never rewrites it, so the edge
``suppliers -> askcos`` is ordering only, not a data dependency that changes the input.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StageSpec:
    name: str
    module: str
    entry: str                      # path relative to the release code root
    depends_on: tuple[str, ...]
    timeout_s: int = 1800
    long_running: bool = False
    paid: bool = False              # spends model budget
    external: tuple[str, ...] = ()  # services that must be reachable
    needs_network: bool = False

    @property
    def requires_approval(self) -> bool:
        return self.paid


STAGES: tuple[StageSpec, ...] = (
    StageSpec("smiles", "chemistry_checker", "chemistry_checker/check.py", (),
              timeout_s=900, needs_network=False),
    StageSpec("cas", "chemistry_checker", "chemistry_checker/check.py", ("smiles",),
              timeout_s=7200, long_running=True, needs_network=True, external=("pubchem",)),
    StageSpec("suppliers", "supplier_finder", "supplier_finder/find.py", ("cas",),
              timeout_s=7200, long_running=True, external=("askcos",)),
    StageSpec("askcos", "synthesis_planner", "synthesis_planner/plan.py", ("suppliers",),
              timeout_s=28800, long_running=True, external=("askcos",)),
    StageSpec("routes", "synthesis_planner", "synthesis_planner/plan.py", ("askcos",),
              timeout_s=3600, long_running=True),
    StageSpec("conditions", "synthesis_planner", "synthesis_planner/plan.py", ("routes",),
              timeout_s=7200, long_running=True, external=("askcos_context",)),
    StageSpec("format", "route_selector", "route_selector/select_routes.py", ("conditions",),
              timeout_s=1800),
    StageSpec("paroutes", "route_selector", "route_selector/select_routes.py", ("format",),
              timeout_s=1800),
    StageSpec("selector", "route_selector", "route_selector/select_routes.py", ("paroutes",),
              timeout_s=7200, long_running=True, paid=True, external=("llm",)),
)

STAGE_ORDER: tuple[str, ...] = tuple(s.name for s in STAGES)

#: Workspace-relative output of each stage. An *index for reading*, never a completion
#: test -- existence of a directory proves nothing, the validator decides.
ARTIFACT_PATHS: dict[str, tuple[str, ...]] = {
    "smiles": ("01_smiles",),
    "cas": ("02_cas",),
    "suppliers": ("02_cas/suppliers",),
    "askcos": ("03_askcos_raw",),
    "routes": ("04_routes",),
    "conditions": ("05_routes_with_conditions",),
    "format": ("06_for_chemrstrategist",),
    "paroutes": ("07_paroutes_all_steps",),
    "selector": ("08_route_selector_pro",),
}
MODULE_OF: dict[str, str] = {s.name: s.module for s in STAGES}
_BY_NAME = {s.name: s for s in STAGES}


def stage_spec(name: str) -> StageSpec:
    if name not in _BY_NAME:
        raise KeyError("unknown stage %r; known: %s" % (name, ", ".join(STAGE_ORDER)))
    return _BY_NAME[name]


def stages_between(from_stage: str = STAGE_ORDER[0], to_stage: str = STAGE_ORDER[-1]) -> tuple[str, ...]:
    """Contiguous slice of STAGE_ORDER, inclusive. Validates both ends."""
    start, end = STAGE_ORDER.index(stage_spec(from_stage).name), STAGE_ORDER.index(stage_spec(to_stage).name)
    if start > end:
        raise ValueError("--from %s comes after --to %s" % (from_stage, to_stage))
    return STAGE_ORDER[start:end + 1]


def upstream(stage: str) -> tuple[str, ...]:
    """Transitive prerequisites of a stage, in pipeline order."""
    seen: set[str] = set()
    stack = list(stage_spec(stage).depends_on)
    while stack:
        dep = stack.pop()
        if dep in seen:
            continue
        seen.add(dep)
        stack.extend(stage_spec(dep).depends_on)
    return tuple(s for s in STAGE_ORDER if s in seen)
