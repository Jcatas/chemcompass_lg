"""Actual mol100 Stage 1 through the adapter and an external one-shot worker."""
import csv
import json
import os
import pathlib
import subprocess
import sys

import pytest

from chemcompass.webapi import build_web_api

from release_support import CONFIG, RELEASE, SAMPLE, mol100_available


@pytest.mark.integration
@pytest.mark.skipif(not mol100_available(), reason='mol100 sample or compute RDKit unavailable')
def test_webapi_stage1_external_worker(tmp_path, monkeypatch):
    monkeypatch.setenv('CHEMCOMPASS_STAGE1_MANIFEST', str(SAMPLE / 'source_manifest.json'))
    monkeypatch.setenv('CHEMCOMPASS_STAGE1_INPUT_ROOT', str(SAMPLE / 'input'))
    api = build_web_api(tmp_path / 'runtime', project_root=RELEASE,
                        compute_python=CONFIG.compute_python)
    ref = api.submit_run(project_id='mol100', run_id='web-m0', request='Extract structures',
                         stages=('smiles',))
    item = api.enqueue_stage(project_id='mol100', lg_job_id=ref.lg_job_id,
                             stage='smiles', request_id='confirm-1')
    assert api.stage_status(project_id='mol100', lg_job_id=ref.lg_job_id,
                            stage='smiles', queue_item_id=item.queue_item_id).web_state == 'queued'
    env = dict(os.environ)
    env['PYTHONPATH'] = str(pathlib.Path(__file__).resolve().parents[1] / 'src')
    env['CHEMCOMPASS_COMPUTE_PYTHON'] = CONFIG.compute_python
    env['CHEMCOMPASS_PROJECT'] = str(RELEASE)
    subprocess.run([sys.executable, '-m', 'chemcompass.cli', '--runtime', str(tmp_path / 'runtime'),
                    'worker', '--once', '--worker-id', 'web-m0-integration'],
                   env=env, check=True, capture_output=True, text=True, timeout=60)
    status = api.stage_status(project_id='mol100', lg_job_id=ref.lg_job_id,
                              stage='smiles', queue_item_id=item.queue_item_id)
    assert status.web_state == 'succeeded'
    assert status.validation.ok and status.validation.validator == 'validator+observer'
    events = api.events_since(project_id='mol100', lg_job_id=ref.lg_job_id)
    finished = next(event for event in events if event['kind'] == 'stage_attempt_finished')
    assert len(json.loads(finished['payload'])['core_version']) == 12
    work = api.services.workspace_for('mol100', 'web-m0')
    with (work / '01_smiles/all_smiles.csv').open() as handle:
        assert len(list(csv.DictReader(handle))) == 100
    assert api.enqueue_stage(project_id='mol100', lg_job_id=ref.lg_job_id,
                              stage='smiles', request_id='confirm-1').queue_item_id == item.queue_item_id
