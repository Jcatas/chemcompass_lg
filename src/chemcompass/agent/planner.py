"""Request -> structured execution plan.

Two implementations, same output schema:

* ``LLMPlanner``  -- LangChain structured output, used when an endpoint is configured.
* ``RulePlanner`` -- deterministic keyword mapping, always available.

The plan is a *proposal*: it can only choose a contiguous stage range from the fixed
stage list. It cannot invent stages, relax a validator, or skip a prerequisite.
"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

from ..domain.stages import STAGE_ORDER, stages_between
from .aliases import STAGE_MENTIONS, STRUCTURE_WORDS, SYNTHESIS_WORDS

class ExecutionPlan(BaseModel):
    intent: str = Field(description="One sentence: what the user actually asked for")
    from_stage: str
    to_stage: str
    stages: list[str]
    systems: list[str] = Field(default_factory=list, description="host systems named in the request")
    notes: list[str] = Field(default_factory=list)
    source: Literal["rule", "llm"] = "rule"


class RulePlanner:
    name = "rule"

    def plan(self, request: str, *, from_stage: str = STAGE_ORDER[0],
             to_stage: str = STAGE_ORDER[-1], systems: list[str] | None = None) -> ExecutionPlan:
        text = (request or "").lower()
        notes: list[str] = []
        # The caller's range is a HARD bound. Mentions may narrow it, never widen it: expanding
        # "smiles" into a nine-stage run turned a structure check into network searches and a
        # paid evaluation (review F06, 2026-12-03).
        lo, hi = STAGE_ORDER.index(from_stage), STAGE_ORDER.index(to_stage)
        hit_lo, hit_hi = lo, hi
        mentioned_outside = []
        for stage in STAGE_ORDER:
            if not any(word in text for word in STAGE_MENTIONS.get(stage, ())):
                continue
            index = STAGE_ORDER.index(stage)
            if index < lo or index > hi:
                mentioned_outside.append(stage)
                continue
            hit_lo, hit_hi = min(hit_lo, index), max(hit_hi, index)
        hit_from, hit_to = STAGE_ORDER[hit_lo], STAGE_ORDER[hit_hi]
        if mentioned_outside:
            notes.append("request mentions %s outside the allowed range %s..%s; ignored"
                         % (", ".join(mentioned_outside), from_stage, to_stage))
        # "buy only" style requests: a supplier mention with no synthesis language
        buy_only = ("supplier" in hit_from or hit_from == "suppliers") and not any(
            word in text for word in SYNTHESIS_WORDS)
        if buy_only and any(word in text for word in ("cas",) + STRUCTURE_WORDS):
            hit_from, hit_to = "cas", "suppliers"
        elif buy_only:
            hit_from, hit_to = "suppliers", "suppliers"
        # Every heuristic above (including the "buy only" shortcut) is a hint, not a licence to
        # leave the caller's range. Clamp once, here, so no branch can widen it (review R2-03).
        if STAGE_ORDER.index(hit_from) < lo:
            hit_from = from_stage
        if STAGE_ORDER.index(hit_to) > hi:
            hit_to = to_stage
        if STAGE_ORDER.index(hit_from) > STAGE_ORDER.index(hit_to):
            hit_from, hit_to = from_stage, to_stage
        if notes:
            notes.append("plan clamped to the allowed range %s..%s" % (from_stage, to_stage))
        stages = list(stages_between(hit_from, hit_to))
        allowed = set(stages_between(from_stage, to_stage))
        if not set(stages) <= allowed:                 # defence in depth
            raise ValueError("planner produced %s outside %s..%s" % (stages, from_stage, to_stage))
        intent = request.strip()[:200] or "run %s..%s" % (hit_from, hit_to)
        return ExecutionPlan(intent=intent, from_stage=hit_from, to_stage=hit_to, stages=stages,
                             systems=systems or [], source="rule",
                             notes=["deterministic planner (no model configured)"] + notes)


class LLMPlanner:
    name = "llm"

    def __init__(self, model, fallback: RulePlanner | None = None):
        self.model = model
        self.fallback = fallback or RulePlanner()

    def plan(self, request: str, *, from_stage: str = STAGE_ORDER[0],
             to_stage: str = STAGE_ORDER[-1], systems: list[str] | None = None) -> ExecutionPlan:
        prompt = (
            "You translate a chemist's request into a ChemCompass execution plan.\n"
            "Allowed stages, in order: %s.\n"
            "Rules: choose a CONTIGUOUS range; never invent stages; never promise that a stage\n"
            "succeeded; the deterministic validator decides completion. Ranges may only be\n"
            "narrowed inside [%s .. %s].\n"
            "Request: %s" % (", ".join(STAGE_ORDER), from_stage, to_stage, request)
        )
        try:
            structured = self.model.with_structured_output(ExecutionPlan)
            plan = structured.invoke(prompt)
            plan.stages = list(stages_between(plan.from_stage, plan.to_stage))
            plan.source = "llm"
            if not set(plan.stages) <= set(stages_between(from_stage, to_stage)):
                raise ValueError("plan outside allowed range")
            return plan
        except Exception as exc:                      # noqa: BLE001 - degrade, never fail the job
            plan = self.fallback.plan(request, from_stage=from_stage, to_stage=to_stage, systems=systems)
            plan.notes.append("llm planner unavailable: %s" % type(exc).__name__)
            return plan


def build_planner(model=None):
    if model is None:
        return RulePlanner()
    return LLMPlanner(model)
