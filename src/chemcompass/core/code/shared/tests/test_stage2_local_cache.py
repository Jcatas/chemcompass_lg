"""Stage 2 must USE the shipped SMILES -> CAS cache (21st review item 1, 2026-09-28).

`code/shared/tools/cas_search.py` looked for `local_cas_db.json` in its own directory and then in
`../pipeline_tools/` -- a directory that does not exist in this layout. The real file is
`code/shared/local_cas_db.json` (the PARENT of `tools/`), so the shipped 508-entry cache was silently
ignored: every molecule went to PubChem, and a molecule whose CAS was already known locally ended up
in `no_cas.txt`/`failed.txt` whenever the network refused.

Measured before the fix, with the network blocked, for a molecule that IS in the cache:

    calls pubchem=1 cactus=1, cas.json missing, failed.txt written
after:

    calls pubchem=0 cactus=0, cas.json = {"Cn1cc(-c2cnccn2)ccc1=O": ["89996-13-4"]}

These tests are the falsification: they fail if the path regresses, if the cache shrinks below what
the release has always shipped, or if a cached molecule ever reaches the network.
"""
import csv
import importlib.util
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
MODULE_PATH = REPO / "code/shared/tools/cas_search.py"
SHIPPED_CACHE = REPO / "code/shared/local_cas_db.json"

sys_path_inserted = False


def load_module():
    """Import cas_search.py by path (it imports `agents`, which lives in code/shared)."""
    import sys
    for extra in (REPO / "code/shared", REPO / "code/shared/tools"):
        if str(extra) not in sys.path:
            sys.path.insert(0, str(extra))
    spec = importlib.util.spec_from_file_location("cas_search_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LocalCacheIsUsed(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cache = json.loads(SHIPPED_CACHE.read_text(encoding="utf-8"))
        self.smiles, self.cas = next((k, v[0]) for k, v in self.cache.items())
        self.calls = {"pubchem": 0, "cactus": 0}
        self.mod.create_pubchem_session = lambda max_retries=3: object()

        def blocked_pubchem(session=None, smiles=None, timeout=None):
            self.calls["pubchem"] += 1
            raise AssertionError("the network must not be touched for a cached molecule: %s" % smiles)

        def blocked_cactus(*args, **kwargs):
            self.calls["cactus"] += 1
            raise AssertionError("the Cactus fallback must not run for a cached molecule")

        self.mod.pubchem_get_cids_by_smiles = blocked_pubchem
        self.mod.cactus_lookup = blocked_cactus

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_shipped_cache_is_where_the_code_looks_for_it(self):
        candidates = self.mod.local_cas_db_candidates()
        self.assertIn(str(SHIPPED_CACHE), candidates,
                      "the shipped cache must be a candidate location, in this order: %s" % candidates)
        db, path = self.mod.load_local_cas_db(logging.getLogger("cache-test"))
        self.assertEqual(path, str(SHIPPED_CACHE))
        self.assertGreaterEqual(len(db), 500, "the release ships ~508 entries; %d is a regression" % len(db))

    def test_a_cached_molecule_is_answered_without_the_network(self):
        csv_path = self.root / "in.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["SMILES"])
            writer.writerow([self.smiles])
        out = self.root / "02_cas"
        self.mod.sdf_cas_search(csv_file=str(csv_path), output_dir=str(out),
                                max_retries=1, retry_delay=0, request_delay=0, timeout=1)
        self.assertEqual(self.calls, {"pubchem": 0, "cactus": 0},
                         "a molecule that is in the local cache reached the network")
        found = json.loads((out / "cas.json").read_text(encoding="utf-8"))
        self.assertEqual(found.get(self.smiles), [self.cas])
        log = (out / "cas_search.log").read_text(encoding="utf-8")
        self.assertIn("[CACHE]", log, "the run must show the cache hit in its log")

    def test_a_missing_cache_is_announced_not_ignored(self):
        self.mod.local_cas_db_candidates = lambda: []
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("cache-absent-test")
        logger.addHandler(Capture())
        db, path = self.mod.load_local_cas_db(logger)
        self.assertEqual((db, path), ({}, None))
        self.assertTrue(any("not found" in m for m in records),
                        "an absent cache must be logged, not silently tolerated: %s" % records)

    def test_the_environment_override_wins(self):
        override = self.root / "custom_cache.json"
        override.write_text(json.dumps({self.smiles: ["111-11-1"]}), encoding="utf-8")
        previous = os.environ.get(self.mod.LOCAL_CAS_DB_ENV)
        os.environ[self.mod.LOCAL_CAS_DB_ENV] = str(override)
        try:
            self.assertEqual(self.mod.local_cas_db_candidates()[0], str(override))
            db, path = self.mod.load_local_cas_db(logging.getLogger("cache-override-test"))
            self.assertEqual(path, str(override))
            self.assertEqual(db, {self.smiles: ["111-11-1"]})
        finally:
            if previous is None:
                os.environ.pop(self.mod.LOCAL_CAS_DB_ENV, None)
            else:
                os.environ[self.mod.LOCAL_CAS_DB_ENV] = previous


if __name__ == "__main__":
    unittest.main(verbosity=2)
