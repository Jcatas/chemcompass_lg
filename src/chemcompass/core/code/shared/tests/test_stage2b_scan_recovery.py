#!/usr/bin/env python3
"""A transient fallback failure must be RECOVERABLE, and a blocked lookup must be an explicit
operator decision.

Regression (9th external review, 2026-09-27): ``pending_cas`` treated every CAS present in the
checkpoint as done, ``transient_error`` included. So a scan that hit a few transient failures
wrote its result file, exited "incomplete", and could never make progress again:

  * the strict validator kept refusing the batch (``<source>_unresolved``);
  * the Observer saw a "finished" scan (the reuse check ignored ``*_unresolved``) and never
    relaunched it;
  * a manual relaunch found an EMPTY todo, so it rewrote the same incomplete payload;
  * the only way out was hand-editing the checkpoint.

The fix keeps ``transient_error``/``parse_error`` in the queue for up to ``MAX_SCAN_ATTEMPTS``
launches (with the in-launch retry budget untouched) and then hands them -- like ``blocked`` --
to the operator. ``blocked`` is never retried automatically: the anti-ban policy forbids
hammering a site that refused us.
"""
import json
import tempfile
import unittest
from pathlib import Path

from stage2b_common import (MAX_SCAN_ATTEMPTS, SCAN_FILES, apply_attempts, blocked_cas,
                           build_cas_manifest, cas_manifest_payload, fallback_reuse_problems,
                           fallback_source_state, pending_cas, plan_state, scope_sha256)

CAS = ["64-17-5", "75-04-7"]


class PendingCasContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ws = Path(self.tmp.name) / "ws"
        (ws / "02_cas").mkdir(parents=True)
        (ws / "02_cas/cas.json").write_text(json.dumps({f"CCO{i}": [c] for i, c in enumerate(CAS)}),
                                            encoding="utf-8")
        self.sup = ws / "02_cas/suppliers"
        self.sup.mkdir()
        self.manifest = build_cas_manifest(ws / "02_cas/cas.json", self.sup)

    def tearDown(self):
        self.tmp.cleanup()

    def _results(self, status, attempts=None):
        item = {"status": status}
        if attempts is not None:
            item["attempts"] = attempts
        return {c: dict(item) for c in CAS}

    def test_a_transient_failure_is_still_pending(self):
        self.assertEqual(pending_cas(self.manifest, self._results("transient_error", 1)), CAS)

    def test_a_parse_error_is_still_pending(self):
        self.assertEqual(pending_cas(self.manifest, self._results("parse_error", 1)), CAS)

    def test_an_exhausted_entry_stops_being_pending(self):
        self.assertEqual(pending_cas(self.manifest, self._results("transient_error", MAX_SCAN_ATTEMPTS)), [])

    def test_a_blocked_entry_is_never_retried(self):
        """Anti-ban: a site that refused us must not be hammered automatically."""
        self.assertEqual(pending_cas(self.manifest, self._results("blocked")), [])

    def test_finished_lookups_are_not_pending(self):
        for status in ("success", "not_found"):
            with self.subTest(status):
                self.assertEqual(pending_cas(self.manifest, self._results(status)), [])

    def test_a_never_scanned_cas_is_pending(self):
        self.assertEqual(sorted(pending_cas(self.manifest, {})), sorted(CAS))

    def test_retry_can_be_disabled(self):
        self.assertEqual(pending_cas(self.manifest, self._results("transient_error", 1), retry=False), [])

    def test_blocked_cas_names_the_reason_and_the_budget(self):
        blocked = blocked_cas(self._results("blocked"))
        self.assertEqual(len(blocked), len(CAS))
        self.assertTrue(all("blocked" in x for x in blocked))
        exhausted = blocked_cas(self._results("transient_error", MAX_SCAN_ATTEMPTS))
        self.assertTrue(all("3 attempts" in x for x in exhausted))


class LaunchAttemptsContract(unittest.TestCase):
    """The launch counter is what stops an automatic retry loop (anti-ban)."""

    def test_a_retryable_item_counts_one_attempt_per_launch(self):
        results = {}
        item = apply_attempts(results, "64-17-5", {"status": "transient_error"})
        self.assertEqual(item["attempts"], 1)
        results["64-17-5"] = item
        item = apply_attempts(results, "64-17-5", {"status": "transient_error"})
        self.assertEqual(item["attempts"], 2)
        results["64-17-5"] = item
        self.assertEqual(apply_attempts(results, "64-17-5", {"status": "transient_error"})["attempts"],
                         MAX_SCAN_ATTEMPTS)

    def test_a_finished_lookup_carries_no_attempts(self):
        for status in ("success", "not_found", "blocked"):
            with self.subTest(status):
                self.assertNotIn("attempts", apply_attempts({}, "64-17-5", {"status": status}))


class ReuseHonoursRecoverability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ws = Path(self.tmp.name) / "ws"
        (ws / "02_cas").mkdir(parents=True)
        (ws / "02_cas/cas.json").write_text(json.dumps({f"CCO{i}": [c] for i, c in enumerate(CAS)}),
                                            encoding="utf-8")
        self.sup = ws / "02_cas/suppliers"
        self.sup.mkdir()
        self.manifest = build_cas_manifest(ws / "02_cas/cas.json", self.sup)
        (self.sup / "fallback_scan_plan.json").write_text(json.dumps({
            "fallback_cas": CAS, "fallback_cas_count": len(CAS), "scope_mode": "all",
            "fallback_scope_sha256": __import__("stage2b_common").scope_sha256(CAS)}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _scan(self, status, attempts=None):
        from stage2b_common import scope_sha256
        results = {}
        for cas in CAS:
            item = {"status": status}
            if attempts is not None:
                item["attempts"] = attempts
            results[cas] = item
        prog, final = SCAN_FILES["lookchem"]
        (self.sup / prog).write_text(json.dumps({"manifest_sha256": self.manifest["manifest_sha256"],
                                                 "processed_count": len(CAS), "results": results}),
                                     encoding="utf-8")
        (self.sup / final).write_text(json.dumps({
            "source": "lookchem", "manifest_sha256": self.manifest["manifest_sha256"],
            "fallback_scope_sha256": scope_sha256(CAS), "total_cas": len(CAS),
            "processed_cas": len(CAS), "status_counts": {status: len(CAS)},
            "suppliers_by_smi": {}, "smi_with_suppliers": 0}), encoding="utf-8")

    def test_a_retryable_scan_must_be_relaunched(self):
        self._scan("transient_error", 1)
        self.assertIn("lookchem_retryable_unresolved", fallback_reuse_problems(self.sup, "lookchem"),
                      "a transient failure is not a finished scan")

    def test_an_exhausted_scan_is_not_relaunched_but_is_reported(self):
        """No retry loop: after the budget the CAS become an operator decision."""
        self._scan("transient_error", MAX_SCAN_ATTEMPTS)
        probs = fallback_reuse_problems(self.sup, "lookchem")
        self.assertNotIn("lookchem_retryable_unresolved", probs)
        state = fallback_source_state(self.sup, "lookchem")
        self.assertEqual(state["retryable"], [])
        self.assertEqual(len(state["blocked"]), len(CAS))
        self.assertEqual(state["finished"], 0)

    def test_a_blocked_scan_is_not_relaunched(self):
        self._scan("blocked")
        probs = fallback_reuse_problems(self.sup, "lookchem")
        self.assertNotIn("lookchem_retryable_unresolved", probs)
        self.assertEqual(len(fallback_source_state(self.sup, "lookchem")["blocked"]), len(CAS))

    def test_a_finished_scan_is_reusable(self):
        self._scan("success")
        self.assertEqual(fallback_reuse_problems(self.sup, "lookchem"), [])
        state = fallback_source_state(self.sup, "lookchem")
        self.assertEqual(state["retryable"], [])
        self.assertEqual(state["blocked"], [])


class TheReadPathCreatesNothing(unittest.TestCase):
    """14th external review (2026-09-28): `plan_state()` called the manifest WRITER.

    ``build_cas_manifest()`` does two things -- compute the batch manifest and MATERIALISE
    ``input_cas_manifest.json`` -- and the read path used it. So `stage2b_launch_hint.py`
    (documented read-only) and the Observer's prompt render, which both go through `plan_state()`,
    could create a stage artifact merely by being asked a question. That is the same defect class as
    Stage 4's persisted manifest and Stage 5's created directory: a read-only command must leave the
    workspace byte-identical. Computing (``cas_manifest_payload``) and writing
    (``build_cas_manifest``) are now separate.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "ws"
        self.sup = self.ws / "02_cas/suppliers"
        self.sup.mkdir(parents=True)
        (self.ws / "02_cas/cas.json").write_text(json.dumps({"CCO": ["64-17-5"], "CCN": ["75-04-7"]}))
        payload = cas_manifest_payload(self.ws / "02_cas/cas.json", self.sup)
        (self.sup / "fallback_scan_plan.json").write_text(json.dumps(
            {"scope_mode": "fallback", "fallback_cas": ["64-17-5"], "fallback_cas_count": 1,
             "manifest_sha256": payload["manifest_sha256"],
             "fallback_scope_sha256": scope_sha256(["64-17-5"])}))

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self):
        return {p.name: p.read_bytes() for p in sorted(self.sup.iterdir())}

    def test_plan_state_does_not_create_the_manifest(self):
        before = self.snapshot()
        plan, problems = plan_state(self.sup, self.ws / "02_cas/cas.json")
        self.assertEqual(problems, [])
        self.assertIsNotNone(plan)
        self.assertEqual(self.snapshot(), before, "plan_state() must not write anything")

    def test_the_pure_payload_equals_what_the_writer_writes(self):
        pure = cas_manifest_payload(self.ws / "02_cas/cas.json", self.sup)
        written = build_cas_manifest(self.ws / "02_cas/cas.json", self.sup)
        self.assertEqual(pure["manifest_sha256"], written["manifest_sha256"])
        self.assertEqual(pure["unique_cas"], written["unique_cas"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
