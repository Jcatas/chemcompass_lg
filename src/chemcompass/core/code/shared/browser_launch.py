#!/usr/bin/env python3
"""One place decides how Chromium is launched (23rd review, 2026-09-28).

Two defects made this necessary:

* `check_environment.py` fell back to `--no-sandbox` on its own and still reported READY, while
  `code/shared/tools/{buyable_search,askcos_search}.py` launch plainly -- so an environment could
  pass the check and then fail every supplier job. A readiness check that uses different arguments
  than the workload is not a readiness check.
* Running a browser without its sandbox is a security downgrade. It may be necessary in a container,
  but it must be a decision the operator makes and that the status report records -- not something a
  helper does quietly.

The policy:

* the default is a **plain** launch, in every caller;
* `--no-sandbox` is used only when ``CHEMCOMPASS_BROWSER_NO_SANDBOX`` is set to a truthy value;
* :func:`launch_mode` names the mode in force, so a status document can show the degradation;
* nobody retries a failed launch with different arguments. A failed plain launch means the
  environment is not ready.
"""
import os

NO_SANDBOX_ENV = "CHEMCOMPASS_BROWSER_NO_SANDBOX"
_TRUTHY = {"1", "true", "yes", "on"}


def no_sandbox_requested() -> bool:
    """True only when the operator explicitly asked for a sandboxless browser."""
    return (os.environ.get(NO_SANDBOX_ENV) or "").strip().lower() in _TRUTHY


def launch_args() -> list:
    """The arguments every caller passes to `chromium.launch()`."""
    return ["--no-sandbox"] if no_sandbox_requested() else []


def launch_mode() -> str:
    """`plain` or `no-sandbox` -- the string a health report should publish."""
    return "no-sandbox" if no_sandbox_requested() else "plain"


def is_degraded() -> bool:
    """True when the current mode trades a security feature for compatibility."""
    return no_sandbox_requested()


def launch_kwargs(**extra) -> dict:
    """Keyword arguments for `chromium.launch()`, with anything the caller passes preserved."""
    kwargs = {"args": launch_args()}
    kwargs.update(extra)
    return kwargs


def launch_chromium_sync(playwright, **extra):
    """Launch through a sync_api Playwright object."""
    return playwright.chromium.launch(**launch_kwargs(**extra))


async def launch_chromium_async(playwright, **extra):
    """Launch through an async_api Playwright object."""
    return await playwright.chromium.launch(**launch_kwargs(**extra))
