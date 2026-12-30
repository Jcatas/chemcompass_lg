#!/usr/bin/env python3
"""Stage 8 must be able to spend a BOUNDED amount of money, and stop as a pause, not a crash.

Web-layer requirement (2026-09-30): a browser user can start a job that calls a paid model three
times per candidate route. Nothing bounded that: the measured unit is ~2,513 tokens for one call,
so a 30-route batch is ~226k tokens with no ceiling and no preview. `CHEMCOMPASS_STAGE8_MAX_CALLS`
(and `--max-calls`) caps one workspace across restarts. Reaching the cap records the remaining evaluations as
retryable, writes `budget_exhausted` into `retry_plan.json`, and the next run resumes from the
cached responses -- each of which costs nothing.

The cap counts ATTEMPTS, not successes: a call that timed out may still have been billed.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO / "code" / "route_selector"), str(REPO / "code" / "shared")]

import stage8_full_eval as s8                                                  # noqa: E402
from run_stage8_full_eval import MAX_CALLS_VAR, resolve_max_calls              # noqa: E402

DIMS = tuple(s8.DIMS)
CONFIG = {"api_url": "https://example.invalid/v1/chat/completions", "api_key": "unused",
          "model": "test-model", "reasoning_effort": "xhigh"}


def route(name):
    return {"target_smiles": "CCO", "binding_energy": -25.6,
            "steps": [{"reaction_smiles": "CCO>>CCO", "reactants": ["CCO"], "products": ["CCO"],
                       "paroutes_class": "cls",
                       "template_info": {"template_num_examples": 10, "scscore": 2.0}}]}


class Stage8Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / "07"
        for host in ("bezcoa_0.01_0.3", "levpuz_0.01_0.3", "qupyik_0.01_0.3"):
            (self.src / host).mkdir(parents=True, exist_ok=True)
        (self.src / "bezcoa_0.01_0.3" / "r1_standardized_route.json").write_text(
            json.dumps(route("r1")), encoding="utf-8")
        self.out = self.root / "08"
        self.locks = self.root / "locks"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, max_calls=None, fail_first=False, calls=None):
        calls = calls if calls is not None else []
        dims = {k: {"score": 0.5} for k in DIMS}

        def request_fn(prompt, run, config):
            calls.append(run)
            if fail_first and len(calls) == 1:
                raise RuntimeError("provider timeout")
            return json.dumps({"dimensions": dims}), {"total_tokens": 100}

        ok, report = s8.run_full_eval(self.src, self.out, CONFIG, request_fn, self.locks,
                                      max_calls)
        return ok, report, calls

    def _read(self, name):
        return json.loads((self.out / name).read_text(encoding="utf-8"))


class TheBudgetCap(Stage8Fixture):
    def test_no_cap_is_the_previous_behaviour(self):
        ok, report, calls = self._run()
        self.assertTrue(ok, report)
        self.assertEqual(3, len(calls), "one route x three runs")
        self.assertFalse(self._read("retry_plan.json")["budget_exhausted"])
        self.assertIsNone(self._read("retry_plan.json")["max_calls"])

    def test_the_cap_stops_the_run_and_leaves_it_resumable(self):
        ok, report, calls = self._run(max_calls=2)
        self.assertFalse(ok, "a capped run is not a completed batch")
        self.assertEqual(2, len(calls), "the third evaluation must not be bought")
        plan = self._read("retry_plan.json")
        self.assertTrue(plan["budget_exhausted"])
        self.assertEqual(2, plan["model_calls"])
        self.assertEqual(1, plan["stopped_by_budget"])
        self.assertEqual(2, self._read("run_state.json")["max_calls"])
        budget = [f for f in self._read("failed_records.json")["failed"]
                  if f.get("reason") == "budget_exhausted"]
        self.assertEqual(1, len(budget))
        self.assertIn("cap of 2 model call(s)", budget[0]["error"])

    def test_the_next_run_resumes_from_the_cached_responses(self):
        self._run(max_calls=2)
        ok, report, calls = self._run()
        self.assertTrue(ok, report)
        self.assertEqual(1, len(calls), "only the evaluation the cap deferred is bought again")
        self.assertFalse(self._read("retry_plan.json")["budget_exhausted"])
        self.assertEqual(1, self._read("progress.json")["model_calls"],
                         "progress counts THIS run")
        self.assertEqual(3, self._read("run_state.json")["total_model_calls"],
                         "run_state carries the per-workspace spend across runs")

    def test_the_cap_is_a_workspace_total_so_a_restart_cannot_spend_it_twice(self):
        """The approved ceiling belongs to the batch, not to one worker invocation.

        A resume used to get a fresh `max_calls` allowance (the counter restarted at zero), so an
        operator who approved 6 real calls could be charged 12 after two restarts (2026-12-08).
        """
        self._run(max_calls=2)
        ok, report, calls = self._run(max_calls=2)
        self.assertFalse(ok, "the outstanding evaluation stays unbought")
        self.assertEqual([], calls, "two calls are already spent against the same cap of two")
        plan = self._read("retry_plan.json")
        self.assertEqual(0, plan["model_calls"])
        self.assertEqual(1, plan["budget_skipped"])
        self.assertEqual(1, plan["remaining"], "cached responses are already complete")
        self.assertTrue(plan["budget_exhausted"])
        # Only a larger approved total spends more.
        ok, report, calls = self._run(max_calls=3)
        self.assertTrue(ok, report)
        self.assertEqual(1, len(calls))
        self.assertEqual(3, self._read("run_state.json")["total_model_calls"])
        self.assertEqual(0, self._read("retry_plan.json")["remaining"])

    def test_a_killed_worker_does_not_release_its_last_call(self):
        self._run(max_calls=1)
        child = subprocess.run(
            [sys.executable, "-c", """
import os
import sys
sys.path[:0] = sys.argv[1:3]
from stage8_full_eval import run_full_eval

def interrupted(*args):
    os._exit(73)

run_full_eval(sys.argv[3], sys.argv[4], {"api_url": "https://example.invalid/v1/chat/completions",
              "api_key": "unused", "model": "test-model", "reasoning_effort": "xhigh"},
              interrupted, sys.argv[5], max_calls=2)
""", str(REPO / "code" / "route_selector"), str(REPO / "code" / "shared"),
             str(self.src), str(self.out), str(self.locks)],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(73, child.returncode, child.stderr)
        self.assertEqual(2, self._read("run_state.json")["total_model_calls"])
        ok, _, calls = self._run(max_calls=2)
        self.assertFalse(ok)
        self.assertEqual([], calls)
        self.assertEqual(2, self._read("retry_plan.json")["remaining"])

    def test_a_cached_response_costs_nothing_from_the_budget(self):
        calls = []
        dims = {k: {"score": 0.5} for k in DIMS}

        def request_fn(prompt, run, config):
            calls.append(run)
            return json.dumps({"dimensions": dims}), {}

        self.assertTrue(s8.run_full_eval(self.src, self.out, CONFIG, request_fn, self.locks)[0])
        calls.clear()
        ok, _, calls = self._run(max_calls=1, calls=calls)
        self.assertTrue(ok, "cached responses must not be re-bought under a small cap")
        self.assertEqual([], calls)

    def test_the_cap_counts_attempts_not_only_successes(self):
        ok, report, calls = self._run(max_calls=2, fail_first=True)
        self.assertFalse(ok)
        self.assertEqual(2, len(calls), "a failed attempt still spends budget")
        plan = self._read("retry_plan.json")
        self.assertEqual(2, plan["model_calls"])
        self.assertEqual(1, plan["stopped_by_budget"])
        reasons = {f.get("reason") for f in self._read("failed_records.json")["failed"]}
        self.assertIn("budget_exhausted", reasons)

    def test_malformed_response_reserves_only_one_call(self):
        calls = []

        def malformed(*args):
            calls.append(1)
            return "invalid JSON", {}

        ok, _ = s8.run_full_eval(self.src, self.out, CONFIG, malformed, self.locks, max_calls=1)
        self.assertFalse(ok)
        self.assertEqual([1], calls)
        plan = self._read("retry_plan.json")
        self.assertEqual(1, plan["attempted"])
        self.assertEqual(1, plan["failed"])
        self.assertEqual(3, plan["remaining"])


class TheCapIsResolvedBeforeAnythingIsSpent(unittest.TestCase):
    def test_the_flag_wins_over_the_environment(self):
        with mock.patch.dict(os.environ, {MAX_CALLS_VAR: "9"}):
            self.assertEqual(4, resolve_max_calls(["--max-calls", "4"]))

    def test_the_environment_is_read_when_no_flag_is_given(self):
        with mock.patch.dict(os.environ, {MAX_CALLS_VAR: "3"}):
            self.assertEqual(3, resolve_max_calls([]))

    def test_no_cap_at_all(self):
        env = {k: v for k, v in os.environ.items() if k != MAX_CALLS_VAR}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(resolve_max_calls([]))
            os.environ[MAX_CALLS_VAR] = "   "
            self.assertIsNone(resolve_max_calls([]))

    def test_a_typo_fails_before_the_first_call(self):
        with mock.patch.dict(os.environ, {MAX_CALLS_VAR: "abc"}):
            with self.assertRaises(SystemExit) as caught:
                resolve_max_calls([])
            self.assertIn(MAX_CALLS_VAR, str(caught.exception))
        with mock.patch.dict(os.environ, {MAX_CALLS_VAR: "0"}):
            with self.assertRaises(SystemExit) as caught:
                resolve_max_calls([])
            self.assertIn(">= 1", str(caught.exception))


class TheStageShowsTheCostAndThePause(unittest.TestCase):
    """`chemcompass.py run --from selector` must preview the bill and explain a capped stop."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "ws"
        (self.ws / "07_paroutes_all_steps").mkdir(parents=True)
        (self.ws / "08_route_selector_pro").mkdir(parents=True)
        (self.ws / "logs").mkdir()
        (self.ws / "07_paroutes_all_steps" / "validation.json").write_text(
            json.dumps({"input_count": 33, "accepted_count": 4, "rejected_count": 29}),
            encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _selector(self, env=None):
        import chemcompass
        import contextlib
        import io
        class Done:
            returncode = 1
        buf = io.StringIO()
        with mock.patch.object(chemcompass, "WORK_DIR", self.ws), \
             mock.patch.object(chemcompass, "TMP", self.ws / "tmp"), \
             mock.patch.object(chemcompass, "no_cas_state", return_value="nonempty"), \
             mock.patch.object(chemcompass, "validate_stage7_output", return_value=(True, {})), \
             mock.patch.object(chemcompass, "validate_stage8_output", return_value=(False, {})), \
             mock.patch.object(chemcompass, "zero_candidate_batch", return_value=False), \
             mock.patch.object(chemcompass, "_need_external", return_value=True), \
             mock.patch.object(chemcompass.subprocess, "run", return_value=Done()), \
             mock.patch.dict(os.environ, env or {}, clear=False), \
             contextlib.redirect_stdout(buf):
            chemcompass.STOP_REASONS.clear()
            ok = chemcompass.stage_selector()
        return ok, buf.getvalue()

    def test_the_estimate_is_printed_before_the_launch(self):
        _, out = self._selector({MAX_CALLS_VAR: "12"})
        self.assertIn("4 candidate route(s) × 3 runs = 12 model evaluation(s)", out)
        self.assertIn("call cap 12", out)

    def test_a_capped_stop_is_reported_as_a_pausable_reason(self):
        (self.ws / "08_route_selector_pro" / "retry_plan.json").write_text(
            json.dumps({"budget_exhausted": True, "model_calls": 12, "max_calls": 12,
                        "stopped_by_budget": 2}), encoding="utf-8")
        import chemcompass
        ok, out = self._selector()
        self.assertFalse(ok)
        reason = chemcompass.STOP_REASONS.get("selector", "")
        self.assertIn("call budget reached (12 of 12 model calls)", reason)
        self.assertIn("2 evaluation(s) remain", reason)
        self.assertIn(MAX_CALLS_VAR, reason)
        self.assertIn("call budget reached", out)

    def test_an_ordinary_failure_keeps_no_budget_reason(self):
        import chemcompass
        ok, out = self._selector()
        self.assertFalse(ok)
        self.assertNotIn("selector", chemcompass.STOP_REASONS)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class AnUnusableAnswerMustNotLoseTheRun(Stage8Fixture):
    """A paid run measured this (10th review, 2026-10-10): 2 of 24 answers were well-formed JSON with
    the four dimensions at the TOP level instead of under `dimensions`. `_parse_content` accepted them
    (it only asks "is this JSON"), they were written and counted as done, and the final `compute_rows`
    raised `KeyError: 'dimensions'` -- the exception escaped `run_full_eval`, so the run was left at
    `status: running` with no retry plan, no derived tables and 24 calls already spent. The next run
    could only report `missing: done run_state`.

    Two rules now hold, and both are about a run's OWN record of itself:
    the predicate the next run uses to decide what to buy again (`cached_ok`) is applied when the
    answer first lands, and a failure in the ANALYSIS still writes the run's ending.
    """

    def _run_shaped(self, shapes, max_calls=None):
        """`shapes` maps the 1-based call number to the payload to answer with; "good" is the default."""
        calls = []
        dims = {k: {"score": 0.5} for k in DIMS}

        def request_fn(prompt, run, config):
            calls.append(run)
            payload = shapes.get(len(calls))
            if payload is None:
                return json.dumps({"dimensions": dims}), {"total_tokens": 1}
            return json.dumps(payload), {"total_tokens": 1}

        ok, report = s8.run_full_eval(self.src, self.out, CONFIG, request_fn, self.locks, max_calls)
        return ok, report, calls

    def test_a_shaped_wrong_answer_is_recorded_as_retryable_and_the_run_still_ends(self):
        dims = {k: {"score": 0.5} for k in DIMS}
        ok, report, calls = self._run_shaped({1: dict(dims)})       # no `dimensions` wrapper
        self.assertFalse(ok)
        state = self._read("run_state.json")
        self.assertEqual("failed", state["status"], "the run must not be left at 'running'")
        self.assertTrue(state["finished_at"])
        plan = self._read("retry_plan.json")
        self.assertEqual(1, len(plan["retry"]), "exactly the answer that was not usable")
        self.assertEqual(1, plan["retry"][0]["run"])
        again = self._read("failed_records.json")["failed"][0]
        self.assertEqual("unusable_response", again["reason"])
        self.assertIn("dimensions", again["error"])
        self.assertFalse((self.out / "03_top20_per_host_3runs_mean.csv").exists(),
                         "no derived table may be built from answers that do not all carry scores")

    def test_the_next_run_asks_only_the_unusable_answer_again(self):
        dims = {k: {"score": 0.5} for k in DIMS}
        self._run_shaped({1: dict(dims)})
        ok, report, calls = self._run()
        self.assertTrue(ok, report)
        self.assertEqual(1, len(calls), "only the answer that was not usable is bought again")

    def test_an_analysis_failure_ends_the_run_and_its_retry_costs_nothing(self):
        def boom(out, m, c):
            raise KeyError("dimensions")

        with mock.patch.object(s8, "analyze_stage8", boom):
            ok, report, calls = self._run()
        self.assertFalse(ok)
        state = self._read("run_state.json")
        self.assertEqual("failed", state["status"])
        self.assertIn("dimensions", state["analysis_error"])
        plan = self._read("retry_plan.json")
        self.assertEqual([], plan["retry"], "nothing to re-ask by uid: every answer is cached")
        self.assertIn("dimensions", plan["analysis_error"])
        self.assertNotIn("*", [f.get("uid") for f in self._read("failed_records.json")["failed"]],
                         "an analysis failure is not a failed call")

        ok, report, calls = self._run()
        self.assertTrue(ok, report)
        self.assertEqual([], calls, "a re-run of a fully cached workspace buys nothing")

    def test_the_validation_report_names_the_run_it_describes(self):
        """A report left by an earlier run sat next to a workspace full of newer answers and read as
        if it were about them. It carries the identity of the run it describes now."""
        ok, report, calls = self._run()
        self.assertTrue(ok, report)
        validation = self._read("validation.json")
        self.assertEqual(validation["manifest_sha256"], self._read("run_state.json")["manifest_sha256"])
        self.assertEqual(validation["config_sha256"], self._read("run_state.json")["config_sha256"])
        self.assertEqual("done", validation["run_state_status"])
