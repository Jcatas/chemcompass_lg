#!/usr/bin/env python3
"""Where ASKCOS is — ONE answer, for every stage that talks to it.

``CHEMCOMPASS_ASKCOS_URL`` is the published knob: the synthesis planner's README names it with its
default, and the web layer's contract publishes it as a core pass-through variable, so an operator
who deploys the service in a container can point the core at the host. Until the M7 container
acceptance (2026-10-11) nothing read it: Stage 2b and the MCTS client each held their own
``http://localhost:9100`` constant. That is correct on a single machine and unreachable the moment
the core runs in a container — the first in-container Stage 2b run failed with
``1 molecule(s), 1 error(s)`` and the detail said ``Failed to establish a new connection: [Errno 111]
Connection refused`` against ``host='localhost'``.

Read at CALL time, never at import time: an import-time constant freezes whatever the environment
held when the module was first imported, which is how a value that is "read" can still be ignored.

Unset or empty means ``DEFAULT_ASKCOS_URL``: a single-machine install must keep working with nothing
configured. A value without a scheme is refused BY NAME — a bare ``host:port`` is a typo, and the
HTTP library's "No scheme supplied" names neither the variable nor the file that holds it.
"""
from __future__ import annotations

import os

ASKCOS_URL_VARIABLE = "CHEMCOMPASS_ASKCOS_URL"
DEFAULT_ASKCOS_URL = "http://127.0.0.1:9100"


def askcos_base_url() -> str:
    """The ASKCOS base URL for this process, with no trailing slash."""
    value = (os.environ.get(ASKCOS_URL_VARIABLE) or "").strip()
    if not value:
        return DEFAULT_ASKCOS_URL
    if "://" not in value:
        raise ValueError(
            f"{ASKCOS_URL_VARIABLE} must be a URL with a scheme, e.g. "
            f"http://host.docker.internal:9100 (got {value!r})"
        )
    return value.rstrip("/")


def askcos_url(path: str) -> str:
    """The configured base joined with an API path (``/``-prefixed or not)."""
    return f"{askcos_base_url()}{path if path.startswith('/') else '/' + path}"
