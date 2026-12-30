"""Stage 8 must not report a credential rejection as a budget pause.

Live mol100 retest (2026-12-07): six HTTP 401 responses were summarised as "budget reached,
207 remain", although zero scores existed and all 213 evaluations were outstanding.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from stage8_full_eval import run_full_eval  # noqa: E402

DIMS = ("chemoselectivity", "functional_group_compatibility", "condition_coherence",
        "route_completeness")


def _workspace(root: Path):
    src, out = root / "07", root / "08"
    for host in ("bezcoa", "levpuz", "qupyik"):
        d = src / (host + "_0.01_0.3")
        d.mkdir(parents=True)
        (d / "r_standardized_route.json").write_text(json.dumps({
            "target_smiles": "CCO", "binding_energy": -20, "stage7_manifest_sha256": "m",
            "steps": [{"reaction_smiles": "CC>>CCO", "reactants": ["CC"], "products": ["CCO"],
                       "paroutes_class": "test",
                       "template_info": {"template_num_examples": 2, "scscore": 2},
                       "condition_information": {"recommendations": []}}]}))
    return src, out


def _good(prompt, run, config):
    return json.dumps({"dimensions": {k: {"score": 0.7, "evidence": "ok"} for k in DIMS},
                       "critical_risk": False, "confidence": 0.8, "rationale": "ok"}), {"total_tokens": 3}


class Stage8StopReasonTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.src, self.out = _workspace(self.root)

    def tearDown(self):
        shutil.rmtree(str(self.root))

    def test_auth_failure_stops_immediately_and_is_not_a_budget_pause(self):
        calls = []

        def unauthorized(prompt, run, config):
            calls.append(run)
            raise RuntimeError("401 Client Error: Unauthorized for url: https://example.invalid")

        ok, _ = run_full_eval(self.src, self.out, {"model": "x"}, unauthorized,
                              self.root / ".locks", max_calls=6)

        plan = json.loads((self.out / "retry_plan.json").read_text())
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1, "no further request after a 401")
        self.assertTrue(plan["auth_error"])
        self.assertFalse(plan["budget_exhausted"])
        self.assertEqual((plan["attempted"], plan["succeeded"], plan["failed"]), (1, 0, 1))
        self.assertEqual(plan["remaining"], 9, "all nine evaluations are still outstanding")
        self.assertEqual(len(plan["retry"]), 9, "the plan includes calls not reached after the 401")

    def test_a_budget_stop_reports_attempts_separately_from_the_cap(self):
        ok, _ = run_full_eval(self.src, self.out, {"model": "x"}, _good,
                              self.root / ".locks", max_calls=2)

        plan = json.loads((self.out / "retry_plan.json").read_text())
        self.assertFalse(ok)
        self.assertTrue(plan["budget_exhausted"])
        self.assertIsNone(plan["auth_error"])
        self.assertEqual(plan["attempted"], 2)
        self.assertEqual(plan["succeeded"], 2)
        self.assertEqual(plan["budget_skipped"], 7)
        self.assertEqual(plan["remaining"], 7, "the failed/skipped work is included in 'remaining'")


if __name__ == "__main__":
    unittest.main()
