"""CLI configuration window for user-supplied model APIs; keys never enter argv."""
from __future__ import annotations

import getpass
import json
import os
import sys
import urllib.error
import urllib.request

from .integrations.provider import ProviderConfigurationError, ProviderStore, bind_job_profile


def add_parser(subparsers):
    parser = subparsers.add_parser('model-api', help='configure your own model API (no developer-key fallback)')
    commands = parser.add_subparsers(dest='model_api_action', required=True)
    configure = commands.add_parser('configure', help='enter URL, model and a masked API key')
    configure.add_argument('--profile', default='default')
    configure.add_argument('--base-url', default=None)
    configure.add_argument('--model', default=None)
    configure.add_argument('--key-stdin', action='store_true', help='read the key from stdin instead of a masked prompt')
    import_env = commands.add_parser('import-stage8-env', help='explicitly save the three exported Stage 8 variables')
    import_env.add_argument('--profile', default='default')
    for action in ('show', 'test', 'bind'):
        command = commands.add_parser(action)
        command.add_argument('--profile', default='default')
        if action == 'bind':
            command.add_argument('--job-id', required=True)
    commands.add_parser('list', help='list public metadata, never saved keys')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def test_connection(config):
    """One explicit minimal request; no automatic SDK retry or redirect of the key."""
    payload = {'model': config.model, 'messages': [{'role': 'user', 'content': 'Reply with ok.'}],
               'max_tokens': 16}
    request = urllib.request.Request(config.base_url + '/chat/completions',
                                     data=json.dumps(payload).encode(), method='POST',
                                     headers={'Authorization': 'Bearer ' + config.api_key,
                                              'Content-Type': 'application/json'})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=15) as response:
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError
            data = json.loads(raw)
        choices = data.get('choices') or []
        if not choices or not (choices[0].get('message') or {}).get('content'):
            raise ValueError
        usage = {name: value for name, value in (data.get('usage') or {}).items()
                 if name in ('prompt_tokens', 'completion_tokens', 'total_tokens') and isinstance(value, int)}
        return {**config.public(), 'ok': True, 'requests': 1, 'usage': usage}
    except urllib.error.HTTPError as exc:
        return {**config.public(), 'ok': False, 'requests': 1, 'http_status': exc.code,
                'error_code': 'credentials_rejected' if exc.code in (401, 403) else 'provider_http_error'}
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return {**config.public(), 'ok': False, 'requests': 1, 'error_code': 'provider_connection_or_response_error'}


def handle(args, runtime) -> int:
    store = ProviderStore(runtime)
    try:
        if args.model_api_action == 'configure':
            if not args.key_stdin and not sys.stdin.isatty():
                raise ProviderConfigurationError('Masked input requires a terminal; use --key-stdin for automation')
            base_url = args.base_url or input('API base URL: ').strip()
            model = args.model or input('Model ID: ').strip()
            key = sys.stdin.readline().rstrip('\r\n') if args.key_stdin else getpass.getpass('API key (hidden): ')
            result = store.save(args.profile, base_url=base_url, model=model, api_key=key).public()
        elif args.model_api_action == 'import-stage8-env':
            result = store.save(args.profile, base_url=os.environ.get('CHEMCOMPASS_STAGE8_API_URL'),
                                 model=os.environ.get('CHEMCOMPASS_STAGE8_MODEL'),
                                 api_key=os.environ.get('CHEMCOMPASS_STAGE8_API_KEY')).public()
        elif args.model_api_action == 'list':
            result = {'profiles': store.profiles()}
        else:
            ref = store.current_ref(args.profile)
            if ref is None:
                if args.model_api_action == 'show':
                    print(json.dumps({'profile': args.profile, 'configured': False}))
                    return 0
                raise ProviderConfigurationError('Configure the selected model API profile first')
            config = store.load(ref)
            if args.model_api_action == 'show':
                result = config.public()
            elif args.model_api_action == 'test':
                result = test_connection(config)
            else:
                from .services import build_services
                services = build_services(runtime, model_profile=None)
                result = bind_job_profile(services.store, args.job_id, config.ref)
        print(json.dumps(result, indent=2))
        return 0 if result.get('ok', True) else 2
    except ProviderConfigurationError as exc:
        print(json.dumps({'error_code': 'model_api_configuration_error', 'detail': str(exc)}), file=sys.stderr)
        return 2
