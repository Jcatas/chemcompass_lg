"""Versioned runtime-local user model profiles, without environment-key discovery."""
from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


class ProviderConfigurationError(ValueError):
    """Explicit configuration is missing or unusable; messages never contain a key."""


def _name(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', value):
        raise ProviderConfigurationError('Use a profile name of 1-64 letters, digits, underscores or dashes')
    return value


def _version(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{32}', value):
        raise ProviderConfigurationError('Invalid model profile version')
    return value


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    version: str
    base_url: str
    model: str
    api_key: str = field(repr=False)

    @property
    def ref(self) -> dict[str, str]:
        return {'name': self.name, 'version': self.version}

    def public(self) -> dict:
        return {**self.ref, 'base_url': self.base_url, 'model': self.model, 'key_configured': bool(self.api_key)}

    def stage8_env(self) -> dict[str, str]:
        return {'CHEMCOMPASS_STAGE8_API_URL': self.base_url,
                'CHEMCOMPASS_STAGE8_API_KEY': self.api_key,
                'CHEMCOMPASS_STAGE8_MODEL': self.model}


def validate_settings(base_url: str, model: str, api_key: str) -> tuple[str, str, str]:
    if not all(isinstance(value, str) and value.strip() for value in (base_url, model, api_key)):
        raise ProviderConfigurationError('API base URL, model and key are all required')
    base_url, model, api_key = base_url.strip().rstrip('/'), model.strip(), api_key.strip()
    try:
        url = urlsplit(base_url)
        url.port
    except ValueError:
        raise ProviderConfigurationError('Invalid API base URL') from None
    if (url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password
            or url.query or url.fragment or any(c in base_url for c in '\r\n')):
        raise ProviderConfigurationError('Use an HTTP(S) base URL without credentials, query or fragment')
    if base_url.endswith('/chat/completions'):
        raise ProviderConfigurationError('Enter the API base URL, without /chat/completions')
    if len(model) > 200 or len(api_key) > 8192 or any(c in model + api_key for c in '\r\n'):
        raise ProviderConfigurationError('Model or API key has an invalid length or contains a newline')
    return base_url, model, api_key


class ProviderStore:
    """0600 version files under a 0700 runtime directory, outside task/database payloads."""

    def __init__(self, runtime: str | Path):
        self.root = Path(runtime).expanduser().resolve() / 'model_profiles'

    def _directory(self, name: str) -> Path:
        path = self.root / _name(name)
        if self.root.is_symlink() or path.is_symlink() or not path.resolve().is_relative_to(self.root):
            raise ProviderConfigurationError('Model profile directory must not be a symlink')
        return path

    @staticmethod
    def _read(path: Path) -> dict:
        if path.is_symlink():
            raise ProviderConfigurationError('Model profile files must not be symlinks')
        try:
            if path.stat().st_mode & 0o077:
                raise ProviderConfigurationError('Model profile files require owner-only permissions')
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (OSError, ValueError):
            raise ProviderConfigurationError('Model profile is missing or invalid') from None

    @staticmethod
    def _write(path: Path, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(prefix='.profile-', dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(data, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def current_ref(self, name: str = 'default') -> dict[str, str] | None:
        path = self._directory(name) / 'current.json'
        if not path.exists():
            return None
        data = self._read(path)
        return {'name': name, 'version': _version(data.get('version'))}

    def load(self, ref: dict) -> ProviderConfig:
        if not isinstance(ref, dict):
            raise ProviderConfigurationError('A model API profile must be explicitly selected')
        name, version = _name(ref.get('name')), _version(ref.get('version'))
        data = self._read(self._directory(name) / (version + '.json'))
        if data.get('name') != name or data.get('version') != version:
            raise ProviderConfigurationError('Model profile identity does not match its reference')
        values = validate_settings(data.get('base_url'), data.get('model'), data.get('api_key'))
        return ProviderConfig(name, version, *values)

    def save(self, name: str, *, base_url: str, model: str, api_key: str) -> ProviderConfig:
        values = validate_settings(base_url, model, api_key)
        directory = self._directory(name)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        config = ProviderConfig(name, uuid.uuid4().hex, *values)
        self._write(directory / (config.version + '.json'), {**config.public(), 'api_key': config.api_key})
        self._write(directory / 'current.json', config.ref)
        return config

    def profiles(self) -> list[dict]:
        if not self.root.exists():
            return []
        result = []
        for directory in sorted(self.root.iterdir()):
            if directory.is_dir() and not directory.name.startswith('.'):
                ref = self.current_ref(directory.name)
                if ref:
                    result.append(self.load(ref).public())
        return result


def bind_job_profile(store, job_id: str, ref: dict) -> dict:
    """Bind an idle, unfinished scoring run; revoke its old stage approval."""
    from ..infrastructure.db import now, spec_hash
    if not isinstance(ref, dict) or set(ref) != {'name', 'version'}:
        raise ProviderConfigurationError('Use an opaque profile reference, not inline credentials')
    ref = {'name': _name(ref['name']), 'version': _version(ref['version'])}
    ProviderStore(Path(store.path).parent).load(ref)
    conn = store._connect()
    conn.isolation_level = None
    try:
        conn.execute('BEGIN IMMEDIATE')
        job = conn.execute('SELECT * FROM jobs WHERE job_id=?', (job_id,)).fetchone()
        if job is None:
            raise ProviderConfigurationError('No such job')
        spec = json.loads(job['spec_json'])
        params = dict(spec.get('params') or {})
        if params.get('model_api_ref') == ref:
            conn.execute('COMMIT')
            return {'job_id': job_id, 'model_api_ref': ref, 'already_bound': True}
        if job['state'] == 'cancelled':
            raise ProviderConfigurationError('A cancelled run cannot be rebound')
        busy = conn.execute("SELECT 1 FROM queue WHERE job_id=? AND state IN ('pending','claimed')", (job_id,)).fetchone()
        running = conn.execute("SELECT 1 FROM executions WHERE job_id=? AND state='running'", (job_id,)).fetchone()
        attempts = conn.execute("SELECT 1 FROM execution_attempts WHERE job_id=? AND state='running'", (job_id,)).fetchone()
        if busy or running or attempts:
            raise ProviderConfigurationError('Wait for active work to stop before binding another model profile')
        done = conn.execute("SELECT 1 FROM stage_requests WHERE job_id=? AND stage='selector' AND state='succeeded'", (job_id,)).fetchone()
        if done:
            raise ProviderConfigurationError('Completed scoring is immutable; use a new run for another profile')
        params['model_api_ref'] = dict(ref)
        spec['params'] = params
        identity = spec_hash(job['project_id'], job['run_id'], tuple(spec['stages']), params)
        conn.execute('UPDATE jobs SET spec_json=?,spec_hash=?,updated_at=? WHERE job_id=?',
                     (json.dumps(spec), identity, now(), job_id))
        conn.execute("DELETE FROM approvals WHERE job_id=? AND stage='selector'", (job_id,))
        conn.execute('INSERT INTO events(job_id,ts,kind,payload) VALUES (?,?,?,?)',
                     (job_id, now(), 'model_api_bound', json.dumps({'model_api_ref': ref, 'approval_revoked': True})))
        conn.execute('COMMIT')
        return {'job_id': job_id, 'model_api_ref': ref, 'already_bound': False, 'approval_revoked': True}
    except Exception:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise
    finally:
        conn.close()
