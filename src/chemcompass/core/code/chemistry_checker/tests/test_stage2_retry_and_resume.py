"""Stage 2 reliability: 502 is transient, and a retry plan must narrow the query set.

Both come from the live mol100 run of 2026-12-07: a PubChem 502 was classified as permanent, and
the "retry failed only" plan was ignored so every molecule was queried again.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

_CODE = Path(__file__).resolve().parents[2]
for _p in (str(_CODE / "shared"), str(_CODE / "shared" / "tools"), str(_CODE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import chemcompass  # noqa: E402
from cas_search import RETRY_ERROR_KEYWORDS  # noqa: E402


class RetryClassificationTest(unittest.TestCase):
    def test_gateway_errors_are_retryable(self):
        for message in ("502 Server Error: Bad Gateway for url: https://pubchem...",
                        "504 Gateway Time-out",
                        "503 Service Unavailable",
                        "429 Too Many Requests"):
            lowered = message.lower()
            self.assertTrue(any(keyword in lowered for keyword in RETRY_ERROR_KEYWORDS), message)

    def test_a_genuine_not_found_stays_retryable_once(self):
        # 404 is handled by the caller as "absent after one retry", never as a service failure.
        self.assertIn("404", RETRY_ERROR_KEYWORDS)
        self.assertIn("not found", RETRY_ERROR_KEYWORDS)


class RetryPlanResumeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        (self.tmp / "01_smiles").mkdir()
        self.csv = self.tmp / "01_smiles/all_smiles.csv"
        self.csv.write_text("SMILES,sources\nCCO,a\nCCC,b\nCCN,c\n", encoding="utf-8")
        self.out = self.tmp / "02_cas"
        self.out.mkdir()
        (self.out / "cas.json").write_text(json.dumps({"CCO": ["64-17-5"]}), encoding="utf-8")
        (self.out / "no_cas.txt").write_text("CCC\n", encoding="utf-8")
        (self.out / "failed.txt").write_text("CCN\n", encoding="utf-8")
        self._write_plan({"action": "retry_failed_only", "smiles": ["CCN"], "failed_count": 1})

    def tearDown(self):
        self._tmp.cleanup()

    def _write_plan(self, plan):
        (self.out / "cas_retry_plan.json").write_text(json.dumps(plan), encoding="utf-8")

    def test_retry_plan_builds_a_resume_root(self):
        resume = chemcompass._stage2_resume_dir(self.out, self.csv)
        self.assertEqual(resume, self.out / "_resume")
        worker = resume / "worker_000"
        self.assertEqual(json.loads((worker / "cas.json").read_text()), {"CCO": ["64-17-5"]})
        self.assertEqual((worker / "no_cas.txt").read_text().strip(), "CCC")
        self.assertFalse((worker / "failed.txt").exists(), "failed entries must be re-queried")

    def test_retry_plan_outside_the_input_is_ignored(self):
        self._write_plan({"action": "retry_failed_only", "smiles": ["NOT-IN-THIS-BATCH"]})
        self.assertIsNone(chemcompass._stage2_resume_dir(self.out, self.csv))

    def test_no_retry_plan_means_a_full_run(self):
        (self.out / "cas_retry_plan.json").unlink()
        self.assertIsNone(chemcompass._stage2_resume_dir(self.out, self.csv))


if __name__ == "__main__":
    unittest.main()
