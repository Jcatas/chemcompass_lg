"""External tool locations -- one table, one implementation.

Every external location the pipeline shells out to (or reads from) is
environment-overridable, and the public release deliberately ships a
*placeholder* default so that no host path is baked into the code.  On an
unconfigured machine that used to surface as::

    [Errno 2] No such file or directory: '<ASKCOS_RECOMMENDER>'

-- an error that names a path but not the variable an operator has to set, and
that is indistinguishable from a genuine data problem (``status`` shows the
stage as incomplete, ``validate`` refuses it, ``check_environment.py`` says
READY).  A first controlled end-to-end run hit all four of them in a row
(E2E findings 1 and 6, 2026-09-29).

This module is the single place that knows, for each location, the environment
variable, the shipped placeholder, what consumes it, and how to tell "not
configured" from "configured but wrong".  Read-only: it never creates a
directory, never writes a file, and never prints a secret's value.

Usage::

    from external_tools import problems, stage_problems, report_lines

    for var, why in problems():
        log("  %s: %s" % (var, why))
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

DIRECTORY = "directory"
FILE = "file"
EXECUTABLE = "executable"


class Tool:
    """One external location: the variable, its default, and what needs it."""

    __slots__ = ("var", "kind", "default", "consumer", "hint", "secret")

    def __init__(self, var, kind, default, consumer, hint, secret=False):
        self.var = var
        self.kind = kind
        self.default = default
        self.consumer = consumer
        self.hint = hint
        self.secret = secret

    def raw(self):
        """The effective value: the environment override, else the shipped default."""
        value = (os.environ.get(self.var) or "").strip()
        return value or self.default

    def configured(self):
        """True when the variable is set AND is not still the shipped placeholder."""
        if not (os.environ.get(self.var) or "").strip():
            return False
        return not self.is_placeholder(self.raw())

    def is_placeholder(self, value):
        """``<LIKE_THIS>`` is the shipped placeholder style; ``default`` counts too."""
        text = str(value or "").strip()
        if not text:
            return True
        if text == self.default:
            return True
        return "<" in text and ">" in text

    def __repr__(self):                                    # pragma: no cover - debug aid
        return "Tool(%s)" % self.var


# The order here is the order the console reports them: the stages run in this order,
# so a reader scanning top-down meets each requirement just before it is needed.
TOOLS = (
    Tool("CHEMCOMPASS_ASKCOS_PYTHON", EXECUTABLE, "askcos-env-python",
         "Stage 3 (ASKCOS MCTS), Stage 5 (conditions)",
         "the python binary of your ASKCOS environment"),
    Tool("CHEMCOMPASS_ASKCOS_RECOMMENDER", DIRECTORY, "<ASKCOS_RECOMMENDER>",
         "Stage 5 (conditions)",
         "the directory holding batch_add_conditions.py (the ASKCOS context recommender)"),
    Tool("CHEMCOMPASS_PAROUTES_TEMPLATES", FILE,
         "<DEBATE_AGENT_PACKAGE>/data/processed/paroutes/"
         "paroutes_template_types_proportional_fraction_top30.json",
         "Stage 7 (PaRoutes filter)",
         "the PaRoutes Top-30 template library JSON"),
    Tool("CHEMCOMPASS_BIND_ROOT", DIRECTORY, "<HOST_SDF_DIR>",
         "Stage 7 (per-host GFN2 enrichment)",
         "the directory holding <system>/{output.sdf,MetricsGFN2.xlsx} per host"),
    Tool("CHEMCOMPASS_STAGE8_API_URL", "url", "<STAGE8_API_URL>",
         "Stage 8 (route scoring)", "your model endpoint URL", secret=True),
    Tool("CHEMCOMPASS_STAGE8_API_KEY", "secret", "<STAGE8_API_KEY>",
         "Stage 8 (route scoring)", "your model API key", secret=True),
    Tool("CHEMCOMPASS_STAGE8_MODEL", "name", "<STAGE8_MODEL>",
         "Stage 8 (route scoring)", "the model id to score with", secret=True),
)

BY_VAR = {tool.var: tool for tool in TOOLS}


def tool(var):
    """Look one up by name (KeyError is a programming error, not a runtime one)."""
    return BY_VAR[str(var)]


def resolve(var):
    """The configured value, expanded (``~`` is not expanded by ``pathlib``)."""
    return str(Path(tool(var).raw()).expanduser())


def problem(var):
    """``None`` when the location is usable, else a sentence naming the variable.

    Never includes a secret's value -- only whether it is set.
    """
    spec = tool(var)
    raw = spec.raw()
    if spec.is_placeholder(raw):
        return ("%s is not configured (shipped placeholder %r): set it to %s"
                % (spec.var, spec.default if "<" in spec.default else raw, spec.hint))
    if spec.secret or spec.kind in ("url", "name"):
        return None                      # a secret's content is never inspected or echoed
    if spec.kind == EXECUTABLE:
        if shutil.which(raw) is None:
            return ("%s=%r is not an executable on PATH: set it to %s"
                    % (spec.var, raw, spec.hint))
        return None
    path = Path(raw).expanduser()
    if spec.kind == DIRECTORY and not path.is_dir():
        return "%s points at %r, which is not a directory: set it to %s" % (
            spec.var, str(path), spec.hint)
    if spec.kind == FILE and not path.is_file():
        return "%s points at %r, which is not a file: set it to %s" % (
            spec.var, str(path), spec.hint)
    return None


def problems(vars=None):
    """``[(var, problem), ...]`` for the requested variables (default: all)."""
    out = []
    for spec in TOOLS:
        if vars is not None and spec.var not in vars:
            continue
        why = problem(spec.var)
        if why:
            out.append((spec.var, why))
    return out


# Which stage needs which location. Checked BEFORE the stage shells out, so the message
# names the variable instead of the path a subprocess happened to hit. A stage absent
# here has no external requirement (Stage 1, 2, 2b-scans, 4, 6).
STAGE_TOOLS = {
    "askcos": ("CHEMCOMPASS_ASKCOS_PYTHON",),
    "conditions": ("CHEMCOMPASS_ASKCOS_PYTHON", "CHEMCOMPASS_ASKCOS_RECOMMENDER"),
    "paroutes": ("CHEMCOMPASS_PAROUTES_TEMPLATES", "CHEMCOMPASS_BIND_ROOT"),
    "selector": ("CHEMCOMPASS_STAGE8_API_URL", "CHEMCOMPASS_STAGE8_API_KEY",
                 "CHEMCOMPASS_STAGE8_MODEL"),
}


def stage_problems(stage):
    """``[(var, problem), ...]`` for one stage name (empty for a stage with no needs)."""
    vars = STAGE_TOOLS.get(str(stage))
    return problems(vars) if vars else []


def stage_detail(stage):
    """One line for a stage that cannot run: ``not configured: VAR -- why``; else ``None``.

    Deliberately short enough for the console's per-stage line, and it leads with the cause,
    because "not complete" and "there is nothing the data could say" are different things.
    """
    found = stage_problems(stage)
    if not found:
        return None
    return "not configured: %s" % "; ".join(why for _var, why in found)


def status_detail(stage, complete, err=None):
    """The reason a status document carries for one stage -- ``None`` when it has none.

    A **complete** stage carries no detail at all: this machine not being pointed at an external
    tool is irrelevant to the verdict on finished data, and a reason printed next to a passing
    stage reads as a problem.

    An **incomplete** stage reports its configuration cause first and the validator's own refusal
    second, because "not complete" and "this machine cannot run the stage at all" are different
    problems and only one of them is about the data (E2E finding 6). The configuration sentence
    leads and is never truncated, so a consumer looking for a variable name finds it.

    ONE implementation, because three surfaces publish a status document -- the orchestrator's
    ``status --json``, the four module CLIs and the Observer's ``--json``. They must not disagree:
    the module CLI dropped exactly this sentence, so a web backend saw a bare `failed` where the
    core had named the three variables it needed (G5).
    """
    if complete:
        return None
    config = stage_detail(stage)
    if config:
        return config if not err else "%s (%s)" % (config, err)
    return None if err is None else str(err)


def summary():
    """Machine-readable state of every location: ``{var: {kind, state, consumer,...}}``."""
    out = {}
    for spec in TOOLS:
        why = problem(spec.var)
        out[spec.var] = {
            "kind": spec.kind,
            "state": "problem" if why else "ok",
            "configured": spec.configured(),
            "consumer": spec.consumer,
            "problem": why,
        }
    return out


def report_lines():
    """Console block: one line per location, problems spelled out."""
    lines = []
    for spec in TOOLS:
        why = problem(spec.var)
        mark = "FAILED" if why else "ok"
        lines.append("  %-34s %-7s %s" % (spec.var, mark, why or spec.consumer))
    return lines
