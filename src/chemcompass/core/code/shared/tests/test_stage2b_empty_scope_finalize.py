#!/usr/bin/env python3
"""An empty fallback scope is a legal, finalizable state -- and a refusal is not always a defect.

First controlled end-to-end run (2026-09-29), finding 3. On a batch where ASKCOS already covers
every molecule, ``fallback_cas_count`` is 0 and both scanners have nothing to do. The stage
still returned False before any of that was reached (the operator opt-in gate sits ahead of the
plan is even read), so:

  * ``run --from suppliers`` printed ``Stage suppliers FAILED`` and exited 1;
  * the strict validator kept refusing the batch (no scan payloads existed);
  * the only way through was to run the two scanners by hand -- for a scan that contacts no
    site at all, because there is nothing to look up.

Two fixes are pinned here: an EMPTY scope is finalized automatically (no opt-in needed, since
nothing is launched), and a stage that stops for an operator-actionable reason says so instead
of "FAILED".
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import chemcompass as orch

FLAG = "CHEMCOMPASS_START_SUPPLIER_FALLBACK"
LOOKCHEM = "stage2b_lookchem_scan.py"
CHEMICALBOOK = "stage2b_chemicalbook_slow.py"


class StageSuppliersFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ws = Path(self.tmp.name) / "ws"
        self.sup = ws / "02_cas/suppliers"
        self.sup.mkdir(parents=True)
        (ws / "02_cas/cas.json").write_text(json.dumps({"CCO": ["64-17-5"]}), encoding="utf-8")
        self.ws = ws
        self._saved_flag = os.environ.pop(FLAG, None)
        self._patches = [
            mock.patch.object(orch, "WORK_DIR", ws),
            mock.patch.object(orch, "TMP", ws / "tmp"),
            mock.patch.object(orch, "_buyables_is_usable", return_value=True),
            mock.patch.object(orch, "_write_supplier_union_summary", return_value=None),
        ]
        for patch in self._patches:
            patch.start()
        orch.STOP_REASONS.clear()
        self.calls = []

    def tearDown(self):
        orch.STOP_REASONS.clear()
        for patch in reversed(self._patches):
            patch.stop()
        if self._saved_flag is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = self._saved_flag
        self.tmp.cleanup()

    def plan(self, cas):
        (self.sup / "fallback_scan_plan.json").write_text(
            json.dumps({"fallback_cas": list(cas), "fallback_cas_count": len(cas),
                        "scope_mode": "fallback"}), encoding="utf-8")

    def fake_run_cmd(self, fail_on=None):
        def _run(cmd, cwd=None, timeout=600):
            self.calls.append(list(cmd))
            if fail_on and fail_on in " ".join(cmd):
                return False, "boom"
            return True, ""
        return _run

    def validator(self, final=True, report=None):
        """The stage checks first and finalizes later -- same function, two verdicts."""
        state = {"n": 0}

        def _check(*_a, **_kw):
            state["n"] += 1
            if state["n"] == 1:
                return False, {"errors": ["not_yet"]}
            return final, (report if report is not None else {})
        return _check

    def scanners(self):
        return [c for c in self.calls if LOOKCHEM in " ".join(c) or CHEMICALBOOK in " ".join(c)]


class EmptyScopeIsFinalized(StageSuppliersFixture):
    def test_an_empty_scope_is_finalized_without_the_operator_opt_in(self):
        self.plan([])
        with mock.patch.object(orch, "run_cmd", self.fake_run_cmd()), \
             mock.patch.object(orch, "validate_stage2b_outputs", self.validator(True)):
            self.assertTrue(orch.stage_suppliers())
        launched = self.scanners()
        self.assertEqual(2, len(launched), launched)
        self.assertIn("--source lookchem", " ".join(launched[0]))
        self.assertIn("--source chemicalbook", " ".join(launched[1]))
        self.assertNotIn("stage2b_suppliers.py", " ".join(" ".join(c) for c in self.calls))
        self.assertNotIn("suppliers", orch.STOP_REASONS)

    def test_a_failed_finalize_reports_a_paste_ready_command(self):
        self.plan([])
        with mock.patch.object(orch, "run_cmd", self.fake_run_cmd(fail_on=CHEMICALBOOK)), \
             mock.patch.object(orch, "validate_stage2b_outputs", self.validator(True)):
            self.assertFalse(orch.stage_suppliers())
        note = orch.STOP_REASONS["suppliers"]
        self.assertIn(CHEMICALBOOK, note)
        self.assertIn("--source chemicalbook", note)

    def test_a_refused_empty_scope_says_where_to_look(self):
        self.plan([])
        with mock.patch.object(orch, "run_cmd", self.fake_run_cmd()), \
             mock.patch.object(orch, "validate_stage2b_outputs",
                               self.validator(False, {"errors": ["lookchem_missing_scope"]})):
            self.assertFalse(orch.stage_suppliers())
        self.assertIn("validation.json", orch.STOP_REASONS["suppliers"])


class NonEmptyScopeStillNeedsTheOptIn(StageSuppliersFixture):
    def test_a_non_empty_scope_does_not_touch_a_site_without_the_opt_in(self):
        self.plan(["64-17-5", "75-04-7"])
        with mock.patch.object(orch, "run_cmd", self.fake_run_cmd()):
            self.assertFalse(orch.stage_suppliers())
        self.assertEqual([], self.scanners())                  # anti-ban: nothing was launched
        self.assertIn(FLAG, orch.STOP_REASONS["suppliers"])
        self.assertIn("2 CAS", orch.STOP_REASONS["suppliers"])

    def test_one_source_is_launched_per_round(self):
        self.plan(["64-17-5", "75-04-7"])
        os.environ[FLAG] = "1"
        spawned = []

        class _Proc:
            pid = 4242

            def wait(self, timeout=None):
                return 0

        with mock.patch.object(orch, "run_cmd", self.fake_run_cmd()), \
             mock.patch.object(orch.subprocess, "Popen",
                               side_effect=lambda cmd, **kw: spawned.append(list(cmd)) or _Proc()), \
             mock.patch.object(orch, "_live_fallback_scans", return_value=[]), \
             mock.patch.object(orch, "fallback_reuse_problems", return_value=["lookchem_pending"]):
            self.assertFalse(orch.stage_suppliers())
        self.assertEqual(1, len(spawned))
        self.assertIn(LOOKCHEM, " ".join(spawned[0]))
        self.assertIn("background", orch.STOP_REASONS["suppliers"])


class ARefusalIsNotAlwaysAFailure(StageSuppliersFixture):
    def _run(self, ok, note=None):
        def stage():
            if note:
                orch.STOP_REASONS["suppliers"] = note
            return ok
        buf = io.StringIO()
        with mock.patch.object(orch, "stage_suppliers", stage), \
             contextlib.redirect_stdout(buf):
            rc = orch.cmd_run("suppliers", "suppliers")
        return rc, buf.getvalue()

    def test_an_operator_actionable_stop_is_not_reported_as_FAILED(self):
        rc, out = self._run(False, "fallback scans await the operator opt-in "
                                   "(CHEMCOMPASS_START_SUPPLIER_FALLBACK=1); 2 CAS to scan")
        self.assertEqual(1, rc)                                # the pipeline did not complete
        self.assertIn("did not complete", out)
        self.assertIn(FLAG, out)
        self.assertNotIn("FAILED", out)
        self.assertIn("Pipeline stopped at: suppliers", out)

    def test_a_stale_note_is_never_reused(self):
        orch.STOP_REASONS["suppliers"] = "a note from an earlier round"
        rc, out = self._run(True)
        self.assertEqual(0, rc)
        self.assertNotIn("a note from an earlier round", out)
        self.assertNotIn("suppliers", orch.STOP_REASONS)

    def test_a_stage_with_no_note_still_reports_FAILED(self):
        rc, out = self._run(False)
        self.assertEqual(1, rc)
        self.assertIn("FAILED", out)


class AMissingExternalToolStopsBeforeAnyWork(StageSuppliersFixture):
    def test_the_variable_is_named_and_no_process_starts(self):
        """The check moved out of `cmd_run` into the executor (29th review P1, 2026-09-29).

        The guarantee it must keep is narrower than "the executor is never entered": the
        *executor* is where a reuse/no-work decision is made, so it has to be entered. What must
        never happen is an external process starting before the variable is named.
        """
        started = []
        with mock.patch.object(orch, "no_cas_state", return_value="nonempty"), \
             mock.patch.object(orch, "validate_stage2b_outputs", return_value=(True, {})), \
             mock.patch.object(orch, "validate_stage3_output", return_value=(False, {"valid_count": 0})), \
             mock.patch.object(orch, "build_stage3_retry_plan", return_value={"count": 2}), \
             mock.patch.object(orch.subprocess, "run",
                               side_effect=lambda *a, **k: started.append(a)), \
             contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = orch.cmd_run("askcos", "askcos")
        self.assertEqual(1, rc)
        self.assertEqual([], started, "ASKCOS must not be launched without its interpreter")
        self.assertIn("CHEMCOMPASS_ASKCOS_PYTHON", buf.getvalue())
        self.assertIn("cannot run", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
