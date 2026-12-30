"""Environment names that the two process families have to agree on.

The Web layer and this layer are separate processes pointing at the SAME runtime, project and
compute interpreter, but they historically named those three things differently: the Web passes
`CHEMCOMPASS_LG_RUNTIME` / `CHEMCOMPASS_LG_PROJECT_ROOT` / `CHEMCOMPASS_LG_COMPUTE_PYTHON` into
`build_services()`, while an operator starting a worker by hand sets `CHEMCOMPASS_AGENT_RUNTIME` /
`CHEMCOMPASS_PROJECT` / `CHEMCOMPASS_COMPUTE_PYTHON`.

Setting only the Web's names left the worker polling a DIFFERENT runtime with an interpreter that
has no RDKit, and the only symptom was `compute_failed` with a nested `ModuleNotFoundError` raised
by the core. The native name still wins; the Web's name is accepted as a fallback, so one set of
variables configures both processes.
"""
from __future__ import annotations

import os

ENV_ALIASES: dict[str, tuple[str, ...]] = {
    "CHEMCOMPASS_AGENT_RUNTIME": ("CHEMCOMPASS_LG_RUNTIME",),
    "CHEMCOMPASS_PROJECT": ("CHEMCOMPASS_LG_PROJECT_ROOT",),
    "CHEMCOMPASS_COMPUTE_PYTHON": ("CHEMCOMPASS_LG_COMPUTE_PYTHON",),
}


def env_fallback(name: str) -> str | None:
    """The first value set for `name` or any of its documented aliases (native name first)."""
    for candidate in (name, *ENV_ALIASES.get(name, ())):
        value = os.environ.get(candidate)
        if value:
            return value
    return None
