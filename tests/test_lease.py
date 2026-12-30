"""The lease that replaces process matching for the legacy Web worker."""
from __future__ import annotations

import json
import os
import time

from chemcompass.application.controller import LEASE_ENV, legacy_worker_lease
from chemcompass.application.lease import worker_lease


def test_lease_is_visible_while_held_and_gone_after(tmp_path, monkeypatch):
    path = tmp_path / "legacy_worker.lease"
    monkeypatch.setenv(LEASE_ENV, str(path))

    with worker_lease(path, ttl_s=3):
        assert legacy_worker_lease(path), "a held lease must block LG launches"
        data = json.loads(path.read_text())
        assert data["pid"] == os.getpid()

    assert legacy_worker_lease(path) == [], "releasing the lease must unblock LG"
    assert not path.exists()


def test_a_leaked_lease_expires(tmp_path):
    path = tmp_path / "legacy_worker.lease"
    path.write_text(json.dumps({"pid": os.getpid(), "heartbeat": time.time() - 10_000}))

    assert legacy_worker_lease(path) == []


def test_a_lease_from_a_dead_worker_is_ignored(tmp_path):
    path = tmp_path / "legacy_worker.lease"
    path.write_text(json.dumps({"pid": 999_999_999, "heartbeat": time.time()}))

    assert legacy_worker_lease(path) == []
