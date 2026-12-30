"""User-owned model settings: no developer fallback, version binding and isolated execution."""
import io
import json
import os
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from chemcompass.cli import main
from chemcompass.compute.release import ReleaseCompute, ReleaseConfig
from chemcompass.domain.models import ValidationReport
from chemcompass.integrations.model import build_chat_model, model_available
from chemcompass.integrations.provider import ProviderStore, ProviderConfigurationError, bind_job_profile
from chemcompass.model_api_cli import test_connection as connection_test
from chemcompass.services import build_services
from chemcompass.webapi import build_web_api
from chemcompass.worker import process_one

USER_KEY = 'dummy-user-token-for-test'
DEVELOPER_KEY = 'dummy-developer-token-for-test'


def save(root, name='default', key=USER_KEY, model='user-model', url='https://user.example/plan/v3'):
    return ProviderStore(root).save(name, base_url=url, model=model, api_key=key)


def submit(services, stages=('selector',)):
    return services.jobs.submit(project_id='project', run_id='run', request='Test model binding',
                                stages=stages, work_dir=services.workspace_for('project', 'run'))[0]


def test_environment_and_home_credentials_are_not_an_implicit_model(tmp_path, monkeypatch):
    for name in ('CHEMCOMPASS_LLM_API_KEY', 'DEEPSEEK_API_KEY', 'OPENAI_API_KEY'):
        monkeypatch.setenv(name, DEVELOPER_KEY)
    monkeypatch.setenv('CHEMCOMPASS_LLM_MODEL', 'developer-model')
    home = tmp_path / 'home'
    (home / '.chemcompass').mkdir(parents=True)
    (home / '.chemcompass/credentials.json').write_text(json.dumps({'api_key': DEVELOPER_KEY}))
    monkeypatch.setenv('HOME', str(home))
    assert not model_available(runtime=tmp_path / 'runtime')
    assert build_chat_model(runtime=tmp_path / 'runtime') is None


def test_empty_explicit_key_never_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', DEVELOPER_KEY)
    with pytest.raises(ProviderConfigurationError):
        build_chat_model(base_url='https://user.example', model='m', api_key='')


def test_profile_permissions_metadata_and_immutable_versions(tmp_path):
    old = save(tmp_path)
    new = save(tmp_path, key='replacement-user-key', model='new-model')
    store = ProviderStore(tmp_path)
    assert store.current_ref() == new.ref
    assert store.load(old.ref).api_key == USER_KEY
    assert store.load(new.ref).model == 'new-model'
    assert USER_KEY not in repr(old) and USER_KEY not in json.dumps(old.public())
    assert (store.root.stat().st_mode & 0o777) == 0o700
    assert (store.root / 'default' / (old.version + '.json')).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('name', ['../outside', '/outside', 'a.b', '', 'a' * 65])
def test_invalid_profile_names_do_not_write(tmp_path, name):
    with pytest.raises(ProviderConfigurationError):
        save(tmp_path, name=name)
    assert not (tmp_path / 'model_profiles').exists()


@pytest.mark.parametrize('url', ['file:///tmp/a', 'https://u:password@example.com',
                                 'https://example.com?api_key=x', 'https://example.com/#x',
                                 'https://example.com/v1/chat/completions', 'https://[invalid'])
def test_invalid_urls_are_rejected_without_leaking_key(tmp_path, url):
    with pytest.raises(ProviderConfigurationError) as error:
        save(tmp_path, url=url)
    assert USER_KEY not in str(error.value)


def test_reading_a_world_readable_profile_is_refused(tmp_path):
    config = save(tmp_path)
    path = ProviderStore(tmp_path).root / 'default' / (config.version + '.json')
    path.chmod(0o644)
    with pytest.raises(ProviderConfigurationError):
        ProviderStore(tmp_path).load(config.ref)


def test_sdk_gets_only_explicit_user_settings(tmp_path, monkeypatch):
    config = save(tmp_path)
    monkeypatch.setenv('OPENAI_API_KEY', DEVELOPER_KEY)
    captured = {}
    monkeypatch.setitem(sys.modules, 'langchain_openai', SimpleNamespace(ChatOpenAI=lambda **kw: captured.update(kw) or captured))
    result = build_chat_model(config)
    assert result['api_key'] == USER_KEY
    assert result['base_url'] == config.base_url and result['model'] == config.model
    assert result['max_retries'] == 0


def test_jobs_pin_version_and_workers_do_not_use_current_default(tmp_path, monkeypatch):
    old = save(tmp_path)
    services = build_services(tmp_path)
    job = submit(services)
    new = save(tmp_path, key='second-user-key', model='second-model')
    restarted = build_services(tmp_path)
    monkeypatch.setenv('CHEMCOMPASS_STAGE8_API_KEY', DEVELOPER_KEY)
    monkeypatch.setenv('OPENAI_API_KEY', DEVELOPER_KEY)
    env = restarted.jobs.compute_for_job(job, 'selector')._env()
    assert env['CHEMCOMPASS_STAGE8_API_KEY'] == USER_KEY
    assert env['CHEMCOMPASS_STAGE8_MODEL'] == old.model
    assert env['OPENAI_API_KEY'] == ''
    assert restarted.model_api_ref == new.ref
    assert os.environ['CHEMCOMPASS_STAGE8_API_KEY'] == DEVELOPER_KEY
    assert job.spec['params']['model_api_ref'] == old.ref
    for path in tmp_path.glob('jobs.sqlite*'):
        assert USER_KEY.encode() not in path.read_bytes()


def test_different_profiles_cannot_mix_subprocess_environments(tmp_path):
    a = save(tmp_path, name='a', key='a-user-key')
    b = save(tmp_path, name='b', key='b-user-key')
    first, second = build_services(tmp_path, model_profile='a'), build_services(tmp_path, model_profile='b')
    job_a, job_b = submit(first), submit(second)
    assert job_a.job_id != job_b.job_id
    assert first.jobs.compute_for_job(job_a, 'selector')._env()['CHEMCOMPASS_STAGE8_API_KEY'] == a.api_key
    assert first.jobs.compute_for_job(job_b, 'selector')._env()['CHEMCOMPASS_STAGE8_API_KEY'] == b.api_key


def test_missing_profile_blocks_scoring_without_spawn_or_failure_charge(tmp_path, monkeypatch):
    monkeypatch.setenv('CHEMCOMPASS_STAGE8_API_KEY', DEVELOPER_KEY)
    services = build_services(tmp_path)
    job = submit(services)
    services.jobs.approve(job.job_id, 'selector')
    monkeypatch.setattr(ReleaseCompute, 'run_stage', lambda *a, **kw: pytest.fail('must not spawn'))
    result = services.jobs.run_stage(job, 'selector')
    assert result.state == 'blocked' and result.error_code == 'credentials_missing'
    assert services.store.executions_for_job(job.job_id) == []


def test_missing_pinned_version_does_not_fall_back_to_another_profile(tmp_path, monkeypatch):
    config = save(tmp_path)
    services = build_services(tmp_path)
    job = submit(services)
    services.jobs.approve(job.job_id, 'selector')
    (ProviderStore(tmp_path).root / 'default' / (config.version + '.json')).unlink()
    save(tmp_path, key='another-key')
    monkeypatch.setattr(ReleaseCompute, 'run_stage', lambda *a, **kw: pytest.fail('must not spawn'))
    result = services.jobs.run_stage(job, 'selector')
    assert result.error_code == 'credentials_missing'


def test_worker_resolves_bound_profile_and_returns_validated_outcome(tmp_path, monkeypatch):
    config = save(tmp_path)
    services = build_services(tmp_path)
    job = submit(services)
    services.jobs.approve(job.job_id, 'selector')
    captured = []
    from chemcompass.compute.release import RunResult
    monkeypatch.setattr(ReleaseCompute, 'status_document', lambda self, module: {'stages': [{'stage':'paroutes','state':'succeeded','artifacts':[]}]})
    monkeypatch.setattr(ReleaseCompute, 'gate', lambda self, stage: ValidationReport(stage=stage, ok=True))
    def run(self, stage, **kwargs):
        captured.append(self._env()['CHEMCOMPASS_STAGE8_API_KEY'])
        return RunResult(stage=stage, rc=0, duration_s=0, timed_out=False, log_path='', stdout_tail='ok')
    monkeypatch.setattr(ReleaseCompute, 'run_stage', run)
    services.jobs.enqueue_stage(job, 'selector')
    assert process_one(services, 'user-profile-worker')['state'] == 'succeeded'
    assert captured == [config.api_key]


def test_web_facade_does_not_borrow_the_operator_default(tmp_path):
    save(tmp_path)
    api = build_web_api(tmp_path)
    ref = api.submit_run(project_id='p', run_id='r', request='Web read-only integration', stages=('smiles',))
    assert 'model_api_ref' not in api.services.store.get_job(ref.lg_job_id).spec['params']


def test_rebinding_idle_job_revokes_approval_and_persists_only_ref(tmp_path):
    services = build_services(tmp_path)
    job = submit(services)
    config = save(tmp_path)
    services.jobs.approve(job.job_id, 'selector')
    result = bind_job_profile(services.store, job.job_id, config.ref)
    assert result['approval_revoked'] and not services.store.is_approved(job.job_id, 'selector')
    assert services.store.get_job(job.job_id).spec['params']['model_api_ref'] == config.ref
    assert bind_job_profile(services.store, job.job_id, config.ref)['already_bound']
    assert USER_KEY not in json.dumps(services.store.events(job.job_id))


def test_rebinding_busy_job_is_refused(tmp_path):
    services = build_services(tmp_path)
    job = submit(services)
    config = save(tmp_path)
    services.jobs.enqueue_stage(job, 'selector')
    with pytest.raises(ProviderConfigurationError):
        bind_job_profile(services.store, job.job_id, config.ref)
    assert 'model_api_ref' not in services.store.get_job(job.job_id).spec['params']


def test_rebinding_a_running_owned_attempt_is_refused(tmp_path):
    services = build_services(tmp_path)
    job = submit(services)
    config = save(tmp_path)
    with services.store._connect() as conn:
        conn.execute("INSERT INTO execution_attempts(attempt_id,exec_key,job_id,stage,owner,state,started_at) "
                     "VALUES ('attempt','external-key',?,'selector','owner','running','now')", (job.job_id,))
    with pytest.raises(ProviderConfigurationError):
        bind_job_profile(services.store, job.job_id, config.ref)


def test_bind_rejects_inline_credentials(tmp_path):
    services = build_services(tmp_path)
    job = submit(services)
    config = save(tmp_path)
    with pytest.raises(ProviderConfigurationError):
        bind_job_profile(services.store, job.job_id, {**config.ref,'api_key':USER_KEY})


def test_completed_scoring_cannot_be_rebound(tmp_path):
    services = build_services(tmp_path)
    job = submit(services)
    config = save(tmp_path)
    services.store.record_request(job.job_id,'selector', {'stage':'selector','state':'succeeded',
                                  'validation':{'stage':'selector','ok':True}})
    with pytest.raises(ProviderConfigurationError):
        bind_job_profile(services.store, job.job_id, config.ref)


def test_profile_changes_bind_execution_identity_but_key_rotation_does_not(tmp_path):
    code = tmp_path / 'code'
    (code / 'route_selector').mkdir(parents=True)
    (code / 'route_selector/select_routes.py').write_text('pass\n')
    cfg = ReleaseConfig(code, tmp_path, sys.executable, tmp_path / 'work')
    a = ReleaseCompute(cfg, env={'CHEMCOMPASS_STAGE8_API_URL':'https://a.example','CHEMCOMPASS_STAGE8_MODEL':'m','CHEMCOMPASS_STAGE8_API_KEY':'a'})
    b = ReleaseCompute(cfg, env={**a.env,'CHEMCOMPASS_STAGE8_API_KEY':'b'})
    c = ReleaseCompute(cfg, env={**a.env,'CHEMCOMPASS_STAGE8_MODEL':'new'})
    assert a.code_version('selector') == b.code_version('selector')
    assert a.code_version('selector') != c.code_version('selector')


def test_cli_configuration_and_metadata_never_call_model_or_echo_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr('urllib.request.OpenerDirector.open', lambda *a, **kw: pytest.fail('not an explicit test'))
    monkeypatch.setattr(sys, 'stdin', io.StringIO(USER_KEY+'\n'))
    assert main(['--runtime',str(tmp_path),'model-api','configure','--base-url','https://user.example/v1','--model','m','--key-stdin']) == 0
    assert main(['--runtime',str(tmp_path),'model-api','show']) == 0
    assert main(['--runtime',str(tmp_path),'model-api','list']) == 0
    assert USER_KEY not in capsys.readouterr().out
    assert not (tmp_path / 'jobs.sqlite').exists()


def test_interactive_key_uses_masked_input(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr('builtins.input', lambda prompt: 'https://user.example' if 'URL' in prompt else 'm')
    monkeypatch.setattr('getpass.getpass', lambda prompt: USER_KEY)
    assert main(['--runtime',str(tmp_path),'model-api','configure']) == 0
    assert USER_KEY not in capsys.readouterr().out


def test_noninteractive_configuration_does_not_echo_a_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'stdin', io.StringIO(USER_KEY+'\n'))
    monkeypatch.setattr('getpass.getpass', lambda *a: pytest.fail('unsafe echo fallback'))
    assert main(['--runtime',str(tmp_path),'model-api','configure','--base-url','https://user.example','--model','m']) == 2
    assert USER_KEY not in capsys.readouterr().err


def test_readonly_cli_does_not_construct_a_chat_model(tmp_path, monkeypatch, capsys):
    save(tmp_path)
    services = build_services(tmp_path)
    job = submit(services, stages=('smiles',))
    monkeypatch.setattr('chemcompass.cli.build_chat_model', lambda *a, **kw: pytest.fail('read-only command'))
    assert main(['--runtime',str(tmp_path),'status','--job-id',job.job_id]) == 0
    capsys.readouterr()


def test_explicit_missing_profile_is_a_configuration_error(tmp_path, capsys):
    assert main(['--runtime',str(tmp_path),'--model-profile','missing','plan','--request','Check structures']) == 2
    assert 'model_api_configuration_error' in capsys.readouterr().err


def test_stage8_env_import_is_explicit_and_metadata_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('CHEMCOMPASS_STAGE8_API_URL','https://user.example/v1')
    monkeypatch.setenv('CHEMCOMPASS_STAGE8_MODEL','m')
    monkeypatch.setenv('CHEMCOMPASS_STAGE8_API_KEY',USER_KEY)
    assert main(['--runtime',str(tmp_path),'model-api','show']) == 0
    assert ProviderStore(tmp_path).current_ref() is None
    assert main(['--runtime',str(tmp_path),'model-api','import-stage8-env']) == 0
    assert ProviderStore(tmp_path).load(ProviderStore(tmp_path).current_ref()).api_key == USER_KEY
    assert USER_KEY not in capsys.readouterr().out


def test_model_config_respects_deployment_runtime_environment(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('CHEMCOMPASS_AGENT_RUNTIME', str(tmp_path))
    monkeypatch.setattr(sys, 'stdin', io.StringIO(USER_KEY+'\n'))
    assert main(['model-api','configure','--base-url','https://user.example','--model','m','--key-stdin']) == 0
    assert ProviderStore(tmp_path).current_ref() is not None
    assert build_services().model_api_ref == ProviderStore(tmp_path).current_ref()
    assert USER_KEY not in capsys.readouterr().out


def test_connection_test_makes_one_request_with_user_key_only(tmp_path, monkeypatch):
    config = save(tmp_path)
    calls = []
    class Response(io.BytesIO):
        pass
    class Opener:
        def open(self, request, **kwargs):
            calls.append(request)
            return Response(json.dumps({'choices':[{'message':{'content':'ok'}}],'usage':{'total_tokens':3}}).encode())
    monkeypatch.setattr('urllib.request.build_opener', lambda *a: Opener())
    result = connection_test(config)
    assert result['ok'] and len(calls) == 1
    assert calls[0].get_header('Authorization') == 'Bearer '+USER_KEY
    assert calls[0].full_url == config.base_url+'/chat/completions'
    assert USER_KEY not in json.dumps(result)


def test_401_test_does_not_retry_or_return_provider_body(tmp_path, monkeypatch):
    config = save(tmp_path)
    calls = []
    class Opener:
        def open(self, request, **kwargs):
            calls.append(request)
            raise urllib.error.HTTPError(request.full_url,401,USER_KEY,{},None)
    monkeypatch.setattr('urllib.request.build_opener', lambda *a: Opener())
    result = connection_test(config)
    assert result['error_code'] == 'credentials_rejected' and len(calls) == 1
    assert USER_KEY not in json.dumps(result)
