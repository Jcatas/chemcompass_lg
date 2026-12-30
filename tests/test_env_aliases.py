"""One set of environment variables must configure both processes.

The Web layer passes `CHEMCOMPASS_LG_RUNTIME` / `CHEMCOMPASS_LG_PROJECT_ROOT` /
`CHEMCOMPASS_LG_COMPUTE_PYTHON` into `build_services()`. An operator starting a worker by hand sets
the native names instead. Setting only the Web's names used to leave the worker polling a different
runtime with an interpreter that has no RDKit -- reported as `compute_failed` with a nested
`ModuleNotFoundError`, which says nothing about the actual mistake.

These tests pin the precedence: native name first, Web name as fallback, defaults last.
"""
from __future__ import annotations

import sys

import pytest

from chemcompass.compute.release import ReleaseConfig
from chemcompass.env import ENV_ALIASES, env_fallback
from chemcompass.services import build_services

ALIASED = {
    "CHEMCOMPASS_AGENT_RUNTIME": "CHEMCOMPASS_LG_RUNTIME",
    "CHEMCOMPASS_PROJECT": "CHEMCOMPASS_LG_PROJECT_ROOT",
    "CHEMCOMPASS_COMPUTE_PYTHON": "CHEMCOMPASS_LG_COMPUTE_PYTHON",
}


@pytest.fixture()
def clean_env(monkeypatch):
    for name in ENV_ALIASES:
        monkeypatch.delenv(name, raising=False)
    for alias in ALIASED.values():
        monkeypatch.delenv(alias, raising=False)
    return monkeypatch


@pytest.mark.parametrize("native,alias", sorted(ALIASED.items()))
def test_the_web_name_is_accepted_when_the_native_one_is_unset(clean_env, native, alias):
    clean_env.setenv(alias, "/tmp/from-the-web")
    assert env_fallback(native) == "/tmp/from-the-web"


@pytest.mark.parametrize("native,alias", sorted(ALIASED.items()))
def test_the_native_name_wins(clean_env, native, alias):
    clean_env.setenv(alias, "/tmp/from-the-web")
    clean_env.setenv(native, "/tmp/from-the-agent")
    assert env_fallback(native) == "/tmp/from-the-agent"


def test_nothing_set_is_none_so_callers_keep_their_default(clean_env):
    assert env_fallback("CHEMCOMPASS_AGENT_RUNTIME") is None


def test_build_services_uses_the_web_runtime_name(clean_env, tmp_path):
    """The measured failure: the worker polled the default runtime while the Web used another."""
    clean_env.setenv("CHEMCOMPASS_LG_RUNTIME", str(tmp_path / "shared-runtime"))
    services = build_services()
    assert services.store.path == str(tmp_path / "shared-runtime" / "jobs.sqlite")


def test_release_config_uses_the_web_project_and_interpreter(clean_env, tmp_path):
    project = tmp_path / "core"
    (project / "code").mkdir(parents=True)
    clean_env.setenv("CHEMCOMPASS_LG_PROJECT_ROOT", str(project))
    clean_env.setenv("CHEMCOMPASS_LG_COMPUTE_PYTHON", "/opt/conda/bin/python")
    config = ReleaseConfig.from_env(tmp_path / "workspace")
    assert config.project_root == project.resolve()
    assert config.compute_python == "/opt/conda/bin/python"


def test_the_interpreter_defaults_to_this_process(clean_env, tmp_path):
    config = ReleaseConfig.from_env(tmp_path / "workspace", project_root=tmp_path)
    assert config.compute_python == sys.executable
