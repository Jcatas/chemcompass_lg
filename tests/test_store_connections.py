"""Every store call closes its connection.

`with sqlite3.connect(path) as conn:` commits and rolls back -- it does NOT close. Written that way,
each call leaked a descriptor (plus the WAL and shm handles) for the process's lifetime: a worker
polling once a second held 108 open descriptors after two minutes, and a long-lived reader would
eventually fail with "unable to open database file". The context manager was the bug.

The test counts descriptors, because that is what the operating system runs out of -- a test of
`conn.close()` being called would pass while a second connection stayed open elsewhere.
"""
from __future__ import annotations

import os
import pathlib

import pytest

from chemcompass.infrastructure.db import JobStore


def open_descriptors() -> int:
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.skipif(not pathlib.Path("/proc/self/fd").is_dir(), reason="needs /proc")
def test_reading_the_same_job_forty_times_does_not_grow_the_descriptor_table(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    before = open_descriptors()
    for _ in range(40):
        assert store.get_job("job-missing") is None
    assert open_descriptors() - before <= 2, "a read leaked a connection"


@pytest.mark.skipif(not pathlib.Path("/proc/self/fd").is_dir(), reason="needs /proc")
def test_a_polling_worker_does_not_grow_the_descriptor_table(tmp_path):
    """The shape a worker actually runs: claim, miss, sleep, claim."""
    store = JobStore(tmp_path / "jobs.sqlite")
    store.create_job(job_id="job-1", project_id="p", run_id="r", work_dir=str(tmp_path),
                     request="r", spec={"stages": ["smiles"]}, spec_hash="h")
    before = open_descriptors()
    for _ in range(30):
        assert store.claim("worker-1") is None, "nothing was enqueued, so every claim must miss"
    assert open_descriptors() - before <= 2, "the polling loop leaked connections"


@pytest.mark.skipif(not pathlib.Path("/proc/self/fd").is_dir(), reason="needs /proc")
def test_a_write_path_closes_too(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite")
    before = open_descriptors()
    for index in range(20):
        store.create_job(job_id=f"job-{index}", project_id="p", run_id=f"r{index}",
                         work_dir=str(tmp_path), request="r", spec={}, spec_hash=f"h{index}")
    assert open_descriptors() - before <= 2, "a write leaked a connection"
