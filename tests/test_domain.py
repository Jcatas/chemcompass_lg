from __future__ import annotations

import pytest

from chemcompass.domain.stages import (ARTIFACT_PATHS, STAGE_ORDER, stage_spec,
                                       stages_between, upstream)


def test_stage_order_is_the_release_dag():
    assert STAGE_ORDER == ("smiles", "cas", "suppliers", "askcos", "routes",
                           "conditions", "format", "paroutes", "selector")


def test_every_stage_has_a_module_entry_and_artifact_index():
    for stage in STAGE_ORDER:
        spec = stage_spec(stage)
        assert spec.entry.endswith(".py")
        assert spec.name in ARTIFACT_PATHS


def test_declared_dependencies_point_backwards_only():
    for index, stage in enumerate(STAGE_ORDER):
        for dep in stage_spec(stage).depends_on:
            assert STAGE_ORDER.index(dep) < index


def test_askcos_waits_for_suppliers_not_for_cas_directly():
    assert stage_spec("askcos").depends_on == ("suppliers",)
    assert upstream("askcos") == ("smiles", "cas", "suppliers")


def test_only_paid_stage_requires_approval():
    assert [s.name for s in map(stage_spec, STAGE_ORDER) if s.requires_approval] == ["selector"]


def test_stages_between_is_contiguous_and_validated():
    assert stages_between("routes", "format") == ("routes", "conditions", "format")
    with pytest.raises(ValueError):
        stages_between("suppliers", "cas")
    with pytest.raises(KeyError):
        stages_between("nope", "cas")
