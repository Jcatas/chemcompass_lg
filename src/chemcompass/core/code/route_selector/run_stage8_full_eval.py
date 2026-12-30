#!/usr/bin/env python3
"""Launch the manifest-bound Stage 8 full evaluation from explicit env config."""
import json
import os
import sys
from pathlib import Path
import requests
sys.path.insert(0, str(Path(__file__).parent))
from stage8_full_eval import run_full_eval, zero_candidate_batch

from _paths import WORK_DIR

MAX_CALLS_VAR = 'CHEMCOMPASS_STAGE8_MAX_CALLS'
MODEL_TEMPERATURE = 0.7


def resolve_max_calls(argv=None):
    """The spending cap for one run: `--max-calls` beats the environment; None means "no cap".

    A cap is a PAUSE, not a failure: `run_full_eval` records the remaining evaluations as
    retryable and the next run resumes from the cached responses, so an unattended web job can be
    bounded instead of becoming a runaway bill. Parsed BEFORE the first call, so a typo costs
    nothing. (2026-09-30, web-layer requirements.)"""
    import argparse
    parser = argparse.ArgumentParser(description='Stage 8 full evaluation (manifest-bound)')
    parser.add_argument('--max-calls', type=int, default=None,
                        help='stop after N model calls; the run resumes on re-run (env: %s)'
                             % MAX_CALLS_VAR)
    args = parser.parse_args(argv)
    raw = args.max_calls if args.max_calls is not None else os.environ.get(MAX_CALLS_VAR)
    if raw is None or str(raw).strip() == '':
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise SystemExit('%s/--max-calls must be an integer, got %r' % (MAX_CALLS_VAR, raw))
    if value < 1:
        raise SystemExit('%s/--max-calls must be >= 1, got %d' % (MAX_CALLS_VAR, value))
    return value

def request_model(prompt, run, config):
    if not config.get('api_key'):
        raise RuntimeError('a zero-candidate batch must not call the model')
    payload = {
        'model': config['model'],
        'messages': [{'role': 'user', 'content': prompt}],
        'temperature': MODEL_TEMPERATURE,
        'reasoning_effort': config['reasoning_effort'],
    }
    response = requests.post(
        config['api_url'],
        headers={'Authorization': 'Bearer ' + config['api_key'], 'Content-Type': 'application/json'},
        json=payload, timeout=240,
    )
    response.raise_for_status()
    data = response.json()
    return data.get('choices', [{}])[0].get('message', {}).get('content', ''), data.get('usage', {})

def main():
    source, out = WORK_DIR/'07_paroutes_all_steps', WORK_DIR/'08_route_selector_pro'
    names = ('CHEMCOMPASS_STAGE8_API_URL', 'CHEMCOMPASS_STAGE8_API_KEY', 'CHEMCOMPASS_STAGE8_MODEL')
    # A batch with ZERO candidates needs no model at all: run_full_eval writes the empty derived
    # tables and finalizes as done. Demanding credentials first turned a LEGAL empty outcome
    # (every molecule buyable, or Stage 4 extracted nothing) into a permanent failure.
    # (9th external review, 2026-09-27.)
    zero_candidates = zero_candidate_batch(source, out)
    missing = [name for name in names if not os.environ.get(name)]
    if missing and not zero_candidates:
        raise SystemExit('missing Stage 8 environment: ' + ', '.join(missing))
    config = {
        'api_url': (os.environ.get('CHEMCOMPASS_STAGE8_API_URL') or '').rstrip('/') + '/chat/completions',
        'api_key': os.environ.get('CHEMCOMPASS_STAGE8_API_KEY') or '',
        'model': os.environ.get('CHEMCOMPASS_STAGE8_MODEL') or 'unused: zero-candidate batch',
        'reasoning_effort': 'xhigh',
        'temperature': MODEL_TEMPERATURE,
    }
    max_calls = resolve_max_calls()
    ok, report = run_full_eval(source, out, config, request_model, WORK_DIR/'.locks', max_calls)
    print(json.dumps({'ok': ok, 'max_calls': max_calls, 'report': report}, indent=2))
    raise SystemExit(0 if ok else 1)

if __name__ == '__main__':
    main()
