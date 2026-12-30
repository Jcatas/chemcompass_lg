"""Installation settings must follow the deployment, not a developer machine."""
import sys
from pathlib import Path

import pytest

from chemcompass.compute.release import ReleaseConfig
from chemcompass.services import build_services


@pytest.fixture(autouse=True)
def clean_compute_environment(monkeypatch):
    for name in (
        "CHEMCOMPASS_PROJECT", "CHEMCOMPASS_CODE_ROOT", "CHEMCOMPASS_COMPUTE_PYTHON",
        "CHEMCOMPASS_LG_PROJECT_ROOT", "CHEMCOMPASS_LG_COMPUTE_PYTHON",
    ):
        monkeypatch.delenv(name, raising=False)


def test_source_checkout_defaults_are_relative_to_package(tmp_path):
    from chemcompass.core import ROOT

    config = ReleaseConfig.from_env(tmp_path / "ws")
    assert config.project_root == ROOT
    assert config.code_root == ROOT / "code"
    assert (config.code_root / "chemcompass.py").is_file()
    assert (config.code_root / "shared/local_cas_db.json").is_file()
    assert config.compute_python == sys.executable


def test_environment_paths_expand_home_and_resolve_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CHEMCOMPASS_PROJECT", "~/portable-core")
    monkeypatch.setenv("CHEMCOMPASS_CODE_ROOT", "custom-code")
    monkeypatch.setenv("CHEMCOMPASS_COMPUTE_PYTHON", "~/.compute/bin/python")
    config = ReleaseConfig.from_env("work")
    assert config.project_root == (Path.home() / "portable-core").resolve()
    assert config.code_root == tmp_path / "custom-code"
    assert config.compute_python == str(Path.home() / ".compute/bin/python")
    assert config.workspace == tmp_path / "work"


def test_explicit_project_also_controls_code_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("CHEMCOMPASS_PROJECT", str(tmp_path / "other-core"))
    monkeypatch.setenv("CHEMCOMPASS_COMPUTE_PYTHON", "other-python")
    services = build_services(tmp_path / "runtime", project_root=tmp_path / "chosen-core",
                              compute_python="chosen-python", model_profile=None)
    config = services.compute_for(tmp_path / "work").config
    assert config.project_root == tmp_path / "chosen-core"
    assert config.code_root == tmp_path / "chosen-core/code"
    assert config.compute_python == "chosen-python"


def test_explicit_code_root_remains_an_independent_override(tmp_path, monkeypatch):
    monkeypatch.setenv("CHEMCOMPASS_CODE_ROOT", str(tmp_path / "shared-code"))
    config = ReleaseConfig.from_env(tmp_path / "ws", project_root=tmp_path / "data-core")
    assert config.code_root == tmp_path / "shared-code"
    assert config.project_root == tmp_path / "data-core"


def test_empty_environment_uses_defaults(tmp_path, monkeypatch):
    for name in ("CHEMCOMPASS_PROJECT", "CHEMCOMPASS_CODE_ROOT", "CHEMCOMPASS_COMPUTE_PYTHON"):
        monkeypatch.setenv(name, "")
    config = ReleaseConfig.from_env(tmp_path / "ws")
    assert config.project_root.name == "core"
    assert config.code_root == config.project_root / "code"
    assert config.compute_python == sys.executable


def test_services_can_be_configured_before_core_is_installed(tmp_path):
    missing = tmp_path / "not-installed"
    services = build_services(tmp_path / "runtime", project_root=missing, model_profile=None)
    assert services.store is not None
    assert services.compute_for(tmp_path / "ws").config.project_root == missing
    assert not missing.exists()
