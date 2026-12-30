"""Is the external service a stage needs actually up?

A stage that fails with zero results cannot say why by itself: `askcos_parallel` records each
molecule's exception in its own payload, and the stage's log shows only "runner failed with
exit=3". Treating that as a data/validation failure is wrong -- the correct action is "start the
service and run it again", not "the artifacts are bad".

So after a zero-result failure of a stage that owns an external service, the layer PROBES it. Only
a definite "not reachable" turns the verdict into a pause; a reachable service leaves the failure
exactly as classified.
"""

from __future__ import annotations

import os
import socket
from urllib.parse import urlsplit

DEFAULT_ASKCOS_URL = "http://localhost:9100"


def askcos_base_url() -> str:
    return (os.environ.get("CHEMCOMPASS_ASKCOS_URL") or DEFAULT_ASKCOS_URL).rstrip("/")


def reachable(url: str, *, timeout: float = 1.5) -> bool:
    """A TCP connect is enough: the question is whether anything listens, not whether it is ready."""
    parts = urlsplit(url)
    host = parts.hostname or "localhost"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False
