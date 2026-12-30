#!/usr/bin/env python3
"""A configuration check must come AFTER a stage's own gates, never ahead of them.

29th external review (Linux, 2026-09-29, P1): ``cmd_run`` ran ``stage_problems()`` before it
called the stage executor, which made the check stricter than the work itself. Two legitimate
outcomes became unreachable:

  * a stage that is ALREADY VALID can be validated and reused on a machine that no longer has
    its external tool -- ``stage_selector()`` returned True while
    ``run --from selector --to selector`` returned 1;
  * a ZERO-CANDIDATE Stage 8 batch calls no model at all, yet the preflight demanded all three
    ``CHEMCOMPASS_STAGE8_*`` variables and ``stage_selector()`` was never entered.

``_need_external()`` is now called by each stage after its reuse / no-work gates and immediately
before it shells out. These tests pin the ordering in both directions: a stage that needs nothing
external runs to completion, and a stage that does need the tool names the variable and starts
no work.
"""
import contextlib
import inspect
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO / "code"), str(REPO / "code" / "shared")]

import chemcompass as cc                                                    # noqa: E402
from external_tools import TOOLS                                            # noqa: E402

TOOL_VARS = tuple(tool.var for tool in TOOLS)


class _Done:
    returncode = 0


def _never(*_args, **_kwargs):
    raise AssertionError("no external process may be started on this path")


class StageConfigurationGating(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "ws"
        self.ws.mkdir(parents=True)
        # A machine where nothing external is configured: the whole point of the round.
        self._saved = {var: os.environ.pop(var, None) for var in TOOL_VARS}
        self._patches = [mock.patch.object(cc, "WORK_DIR", self.ws),
                         mock.patch.object(cc, "TMP", self.ws / "tmp")]
        for patch in self._patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self._patches):
            patch.stop()
        for var, value in self._saved.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value
        self.tmp.cleanup()

    @contextlib.contextmanager
    def _output(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            yield buf

    def test_a_zero_candidate_batch_is_never_asked_for_credentials(self):
        started = []
        with mock.patch.object(cc, "no_cas_state", return_value="nonempty"), \
             mock.patch.object(cc, "validate_stage7_output", return_value=(True, {"input_count": 4})), \
             mock.patch.object(cc, "validate_stage8_output", return_value=(False, {})), \
             mock.patch.object(cc, "zero_candidate_batch", return_value=True), \
             mock.patch.object(cc.subprocess, "run",
                               side_effect=lambda cmd, **kw: started.append(cmd) or _Done()), \
             self._output() as buf:
            self.assertTrue(cc.stage_selector(),
                            "a batch with no candidates must not need CHEMCOMPASS_STAGE8_*")
        self.assertEqual(1, len(started), "the runner must be reached")
        self.assertNotIn("selector", cc.STOP_REASONS)
        self.assertNotIn("not configured", buf.getvalue())

    def test_a_finished_stage_is_reused_on_a_machine_without_its_tool(self):
        """Each stage's reuse branch returns before the point-of-use check."""
        cases = [
            ("askcos", cc.stage_askcos, [
                mock.patch.object(cc, "no_cas_state", return_value="nonempty"),
                mock.patch.object(cc, "validate_stage2b_outputs", return_value=(True, {})),
                mock.patch.object(cc, "validate_stage3_output", return_value=(True, {"valid_count": 3})),
            ]),
            ("conditions", cc.stage_conditions, [
                mock.patch.object(cc, "no_cas_state", return_value="nonempty"),
                mock.patch.object(cc, "validate_stage4_output", return_value=(True, {})),
                mock.patch.object(cc, "validate_stage5_output",
                                  return_value=(True, {"valid_count": 3, "input_count": 3})),
            ]),
            ("paroutes", cc.stage_paroutes, [
                mock.patch.object(cc, "no_cas_state", return_value="nonempty"),
                mock.patch.object(cc, "validate_stage5_output", return_value=(True, {})),
                mock.patch.object(cc, "validate_stage6_output", return_value=(True, {})),
                mock.patch.object(cc, "validate_stage7_output",
                                  return_value=(True, {"input_count": 33, "accepted_count": 4,
                                                       "rejected_count": 29})),
            ]),
            ("selector", cc.stage_selector, [
                mock.patch.object(cc, "no_cas_state", return_value="nonempty"),
                mock.patch.object(cc, "validate_stage7_output", return_value=(True, {})),
                mock.patch.object(cc, "validate_stage8_output",
                                  return_value=(True, {"input_count": 4, "response_count": 12})),
            ]),
        ]
        for name, func, patches in cases:
            with self.subTest(stage=name):
                cc.STOP_REASONS.clear()
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    stack.enter_context(mock.patch.object(cc.subprocess, "run", side_effect=_never))
                    with self._output():
                        self.assertTrue(func(), "%s is complete; it must be reusable" % name)
                self.assertNotIn(name, cc.STOP_REASONS)

    def test_a_stage_that_needs_the_tool_names_it_and_starts_no_work(self):
        with mock.patch.object(cc, "no_cas_state", return_value="nonempty"), \
             mock.patch.object(cc, "validate_stage2b_outputs", return_value=(True, {})), \
             mock.patch.object(cc, "validate_stage3_output", return_value=(False, {"valid_count": 0})), \
             mock.patch.object(cc, "build_stage3_retry_plan", return_value={"count": 2}), \
             mock.patch.object(cc.subprocess, "run", side_effect=_never), \
             self._output() as buf:
            self.assertFalse(cc.stage_askcos())
        reason = cc.STOP_REASONS.get("askcos", "")
        self.assertIn("CHEMCOMPASS_ASKCOS_PYTHON", reason)
        self.assertIn("CHEMCOMPASS_ASKCOS_PYTHON", buf.getvalue())
        self.assertIn("cannot run", buf.getvalue())

    def test_cmd_run_surfaces_the_cause_through_stop_reasons(self):
        with mock.patch.object(cc, "no_cas_state", return_value="nonempty"), \
             mock.patch.object(cc, "validate_stage2b_outputs", return_value=(True, {})), \
             mock.patch.object(cc, "validate_stage3_output", return_value=(False, {"valid_count": 0})), \
             mock.patch.object(cc, "build_stage3_retry_plan", return_value={"count": 2}), \
             mock.patch.object(cc.subprocess, "run", side_effect=_never), \
             self._output() as buf:
            rc = cc.cmd_run(from_stage="askcos", to_stage="askcos")
        out = buf.getvalue()
        self.assertEqual(1, rc)
        self.assertIn("did not complete", out)
        # The reason is the table's own sentence: it names the variable and says what to set.
        self.assertIn("CHEMCOMPASS_ASKCOS_PYTHON is not configured", out)
        self.assertIn("Pipeline stopped at: askcos", out)

    def test_cmd_run_does_not_demand_a_tool_for_a_finished_workspace(self):
        with mock.patch.object(cc, "no_cas_state", return_value="nonempty"), \
             mock.patch.object(cc, "validate_stage7_output", return_value=(True, {"input_count": 4})), \
             mock.patch.object(cc, "validate_stage8_output",
                               return_value=(True, {"input_count": 4, "response_count": 12})), \
             mock.patch.object(cc.subprocess, "run", side_effect=_never), \
             self._output() as buf:
            rc = cc.cmd_run(from_stage="selector", to_stage="selector")
        out = buf.getvalue()
        self.assertEqual(0, rc, out)
        self.assertIn("Pipeline complete", out)
        self.assertNotIn("not configured", out)

    def test_the_check_has_not_moved_back_ahead_of_the_executors(self):
        """The defect was an ORDERING defect: a static guard keeps it from returning."""
        body = inspect.getsource(cc.cmd_run)
        self.assertNotIn("stage_problems", body,
                         "cmd_run must not preflight; the stages check at the point of use")
        helper = inspect.getsource(cc._need_external)
        self.assertIn("stage_problems", helper)
        for name in ("stage_askcos", "stage_conditions", "stage_paroutes", "stage_selector"):
            with self.subTest(stage=name):
                self.assertIn("_need_external", inspect.getsource(getattr(cc, name)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
