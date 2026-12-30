#!/usr/bin/env python3
"""The documented Stage 2b recovery command must actually recover (10th external review).

Two defects, one shape -- the scanner's "what do I query" and "what does the result file
describe" were the same variable:

  * ``--cas X`` was filtered through the AUTOMATIC retry policy, so for exactly the entries the
    printed recovery hint named (``blocked``, or a retryable one whose budget is spent) the todo
    came out EMPTY: the operator ran the suggested command and nothing happened.
  * the payload was aggregated over the QUERIED subset, so even a retry that did run republished
    ``total_cas=1`` with a one-CAS scope -- the strict validator then reported ``*_stale_scope``
    and ``*_incomplete`` and the stage could never complete (the long-standing 2026-07-31 pitfall,
    which the notes only ever described a manual checkpoint workaround for).

The fix separates them: the plan's ``fallback_cas`` (or the batch) is the SCOPE, ``--cas`` only
narrows the QUERY set, and ``--force-retry`` is the explicit operator override for a blocked or
budget-exhausted entry. Nothing is forced automatically (anti-ban), and the retry keeps the whole
scope's accounting so the stage validates afterwards.
"""
import json, os, shutil, subprocess, sys, tempfile, unittest
import shlex
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE = _HERE.parent.parent
for _p in (str(_HERE.parent), str(_CODE / "shared")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from stage2b_common import (write_buyables_sidecars, build_cas_manifest, scope_sha256, write_checkpoint, SCAN_FILES,
                            scan_scope, scan_query_set, scan_todo, CONSECUTIVE_ERROR_STATUSES,
                            MAX_SCAN_ATTEMPTS, validate_stage2b_outputs, plan_state,
                            scan_launch_plan, MAX_EXPLICIT_SCAN_SCOPE)

CAS = {"CCO": "64-17-5", "CCN": "75-04-7", "CO": "67-56-1"}
SCOPE = sorted(CAS.values())


def build_workspace(root, statuses=None, attempts=None, cas=None, scope=None, plan=True):
    """A self-contained Stage 2b workspace: cas.json + plan + ASKCOS payload + checkpoint.

    ``scope`` (the plan's ``fallback_cas``; defaults to every CAS) may be a strict subset -- that is
    what the real plan looks like when ASKCOS already found suppliers for some molecules.
    """
    cas = list(CAS.values()) if cas is None else list(cas)
    scope = list(cas) if scope is None else list(scope)
    suppliers = Path(root) / "02_cas/suppliers"
    suppliers.mkdir(parents=True, exist_ok=True)
    (Path(root) / "02_cas/cas.json").write_text(
        json.dumps({smi: [c] for smi, c in CAS.items() if c in cas}, sort_keys=True))
    manifest = build_cas_manifest(Path(root) / "02_cas/cas.json", suppliers)
    # ``plan=False`` reproduces a BRAND-NEW workspace: ASKCOS buyables done, but nobody has run
    # stage2b_prepare.py yet (the Observer's LAUNCH prompt used to omit it entirely -- 12th review).
    if plan:
        (suppliers / "fallback_scan_plan.json").write_text(json.dumps({
            "scope_mode": "fallback", "manifest_sha256": manifest["manifest_sha256"],
            "askcos_total_smiles": len(cas), "askcos_no_supplier_smiles": len(scope),
            "fallback_cas": scope, "fallback_cas_count": len(scope),
            "fallback_scope_sha256": scope_sha256(scope)}), encoding="utf-8")
    # The payload uses the REAL shape: {SMILES: [supplier dict, ...]}. A dict-of-dicts fixture hid
    # the fact that the sidecar rebuilder only understands a list of supplier dicts (16th review).
    payload = {
        "total": len(cas), "buyable": len(cas) - len(scope), "no_supplier": len(scope), "errors": 0,
        "elapsed_seconds": 0.0,
        "buyable_results": {smi: [{"source": "MC", "ppg": 1.0}]
                            for smi, c in CAS.items() if c in cas and c not in scope},
        "no_supplier_smiles": [smi for smi, c in CAS.items() if c in scope], "errors_detail": []}
    (suppliers / "buyables_check.json").write_text(json.dumps(payload))
    # Sidecars are DERIVED files: build them with the production helper, never by hand -- otherwise a
    # fixture can "agree" with a derivation the real writer would not produce.
    write_buyables_sidecars(suppliers, payload)
    if statuses:
        results = {}
        for _cas, status in statuses.items():
            if status == "success":
                results[_cas] = {"status": "success", "http_status": 200, "supplier_count": 3}
            elif status == "not_found":
                results[_cas] = {"status": "not_found", "http_status": 200, "supplier_count": 0}
            elif status == "blocked":
                results[_cas] = {"status": "blocked", "http_status": 403}
            else:
                results[_cas] = {"status": status, "http_status": 0}
            if attempts and _cas in attempts:
                results[_cas]["attempts"] = attempts[_cas]
        write_checkpoint(suppliers / SCAN_FILES["lookchem"][0], manifest, results)
    return manifest


class StubEnv(object):
    """A workspace plus a stubbed ``requests`` for the REAL scanners (no network, no delays)."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.fakelibs = self.root / "fakelibs"
        self.fakelibs.mkdir()
        (self.fakelibs / "requests.py").write_text(
            "import os, time\n"
            "time.sleep = lambda *a, **k: None\n"   # keep the suite fast
            "class RequestException(Exception): pass\n"
            "class _Resp:\n"
            "    def __init__(self, status_code, text):\n"
            "        self.status_code, self.text = status_code, text\n"
            "class Session:\n"
            "    def __init__(self): self.headers = {}\n"
            "    def get(self, url, timeout=None):\n"
            "        log = os.environ.get('FAKE_REQUEST_LOG')\n"
            "        if log:\n"
            "            with open(log, 'a') as fh: fh.write(url + '\\n')\n"
            "        if os.environ.get('FAKE_MODE') == 'fail_all':\n"
            "            raise RequestException('simulated outage')\n"
            "        if 'lookchem' in url: return _Resp(200, '<html>Suppliers (0)</html>')\n"
            "        return _Resp(200, '<html>ContentPlaceHolder1_ProvinceName</html>')\n")
        self.request_log = self.root / "requests.log"

    def close(self):
        self.tmp.cleanup()

    def run_scanner(self, source, extra=(), mode="ok"):
        script = {"lookchem": "stage2b_lookchem_scan.py",
                  "chemicalbook": "stage2b_chemicalbook_slow.py"}[source]
        env = dict(os.environ)
        env["CHEMCOMPASS_ROOT"] = str(self.ws)
        env["TMPDIR"] = str(self.ws)
        env["FAKE_MODE"] = mode
        env["FAKE_REQUEST_LOG"] = str(self.request_log)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(self.fakelibs), str(_HERE.parent), str(_CODE / "shared")])
        proc = subprocess.run(
            [sys.executable, str(_HERE.parent / script), "--source", source,
             "--delay-min", "0", "--delay-max", "0", *extra],
            capture_output=True, text=True, env=env, timeout=180, cwd=str(_CODE))
        return proc.returncode, proc.stdout + proc.stderr

    def _env(self, mode="ok"):
        env = dict(os.environ)
        env["CHEMCOMPASS_ROOT"] = str(self.ws)
        env["TMPDIR"] = str(self.ws)
        env["FAKE_MODE"] = mode
        env["FAKE_REQUEST_LOG"] = str(self.request_log)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(self.fakelibs), str(_HERE.parent), str(_CODE / "shared")])
        return env

    def run_argv(self, argv):
        """Run an argv (with the stubbed environment) -- used to execute a PRINTED command verbatim."""
        proc = subprocess.run(argv, capture_output=True, text=True, env=self._env(),
                              timeout=180, cwd=str(_CODE))
        return proc.returncode, proc.stdout + proc.stderr

    def run_hint(self):
        """Run the REAL stage2b_launch_hint.py -- phase 2 of the Observer's Stage 2b launch."""
        proc = subprocess.run([sys.executable, str(_HERE.parent / "stage2b_launch_hint.py")],
                              capture_output=True, text=True, env=self._env(),
                              timeout=180, cwd=str(_CODE))
        return proc.returncode, proc.stdout + proc.stderr

    def snapshot(self):
        out = {}
        for p in sorted((self.ws / "02_cas/suppliers").glob("*")):
            out[p.name] = p.read_bytes()
        return out

    def run_prepare(self):
        """Run the REAL stage2b_prepare.py -- sub-step 1b of the Observer's Stage 2b launch."""
        proc = subprocess.run([sys.executable, str(_HERE.parent / "stage2b_prepare.py")],
                              capture_output=True, text=True, env=self._env(),
                              timeout=180, cwd=str(_CODE))
        return proc.returncode, proc.stdout + proc.stderr

    def requests_made(self):
        if not self.request_log.exists():
            return 0
        return len([ln for ln in self.request_log.read_text().splitlines() if ln.strip()])

    def payload(self, source="lookchem"):
        name = SCAN_FILES[source][1]
        return json.loads((self.ws / "02_cas/suppliers" / name).read_text())


class ScanCase(unittest.TestCase):

    def setUp(self):
        self.env = StubEnv()
        self.ws = self.env.ws
        for name in ("run_scanner", "run_prepare", "run_hint", "run_argv", "snapshot",
                     "requests_made", "payload"):
            setattr(self, name, getattr(self.env, name))

    def tearDown(self):
        self.env.close()


class ScopeVersusQuerySet(ScanCase):

    def test_a_forced_retry_of_one_blocked_cas_republishes_the_whole_scope(self):
        build_workspace(self.ws, statuses={"64-17-5": "success", "75-04-7": "blocked",
                                           "67-56-1": "not_found"})
        # The recovery command the scanners print, now able to do what it says.
        rc, out = self.run_scanner("lookchem", ["--cas", "75-04-7", "--force-retry"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.requests_made(), 1, "exactly the named CAS is re-queried")
        data = self.payload()
        self.assertEqual(data["total_cas"], 3)
        self.assertEqual(data["processed_cas"], 3)
        self.assertEqual(data["status_counts"], {"not_found": 2, "success": 1})
        self.assertEqual(data["fallback_scope_sha256"], scope_sha256(SCOPE),
                         "the published scope is the plan scope, not the queried subset")

    def test_the_recovery_completes_the_stage(self):
        build_workspace(self.ws, statuses={"64-17-5": "success", "75-04-7": "blocked",
                                           "67-56-1": "not_found"})
        self.run_scanner("chemicalbook")
        rc, out = self.run_scanner("lookchem")      # writes the payload, refuses to finish
        self.assertNotEqual(rc, 0, out)
        ok, report = validate_stage2b_outputs(self.ws / "02_cas/suppliers")
        self.assertFalse(ok, "the blocked CAS still blocks the stage")
        self.assertIn("lookchem_unresolved", report["errors"])
        self.run_scanner("lookchem", ["--cas", "75-04-7", "--force-retry"])
        ok, report = validate_stage2b_outputs(self.ws / "02_cas/suppliers")
        self.assertTrue(ok, report["errors"])
        self.assertEqual(report["lookchem_unresolved"], 0)

    def test_without_force_retry_a_blocked_entry_is_still_skipped(self):
        # Anti-ban is unchanged: the automatic policy never re-queries a 'blocked' entry, so a
        # plain --cas (no --force-retry) must not either.
        build_workspace(self.ws, statuses={"64-17-5": "success", "75-04-7": "blocked",
                                           "67-56-1": "not_found"})
        rc, out = self.run_scanner("lookchem", ["--cas", "75-04-7"])
        self.assertEqual(self.requests_made(), 0, "a blocked entry must not be re-queried")
        self.assertIn("blocked", self.payload()["status_counts"])

    def test_a_retryable_entry_needs_no_force(self):
        build_workspace(self.ws, statuses={"64-17-5": "success", "75-04-7": "transient_error",
                                           "67-56-1": "not_found"},
                        attempts={"75-04-7": 1})
        rc, out = self.run_scanner("lookchem", ["--cas", "75-04-7"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.requests_made(), 1)
        data = self.payload()
        self.assertEqual((data["total_cas"], data["processed_cas"]), (3, 3))

    def test_an_exhausted_budget_still_needs_force(self):
        build_workspace(self.ws, statuses={"64-17-5": "success", "75-04-7": "transient_error",
                                           "67-56-1": "not_found"},
                        attempts={"75-04-7": MAX_SCAN_ATTEMPTS})
        self.run_scanner("lookchem", ["--cas", "75-04-7"])
        self.assertEqual(self.requests_made(), 0)
        self.run_scanner("lookchem", ["--cas", "75-04-7", "--force-retry"])
        self.assertEqual(self.requests_made(), 1)

    def test_the_payload_reports_the_scope_even_when_part_of_it_is_unscanned(self):
        # The scope is the plan's CAS set, NOT "what this launch happened to have results for":
        # a partially scanned batch must still describe the whole scope, or the validator's
        # denominator and the artifact's disagree and the reader cannot tell what was covered.
        build_workspace(self.ws, statuses={"64-17-5": "success", "75-04-7": "blocked"})
        rc, out = self.run_scanner("lookchem", ["--cas", "75-04-7", "--force-retry"],
                                   mode="fail_all")
        self.assertNotEqual(rc, 0, out)
        data = self.payload()
        self.assertEqual(data["total_cas"], 3, "the scope is the plan's 3 CAS")
        self.assertEqual(data["processed_cas"], 2, "only 2 of them have a result yet")
        self.assertEqual(data["fallback_scope_sha256"], scope_sha256(SCOPE))

    def test_a_successful_forced_retry_completes_and_consumes_the_checkpoint(self):
        build_workspace(self.ws, statuses={"64-17-5": "success", "75-04-7": "blocked",
                                           "67-56-1": "not_found"})
        rc, out = self.run_scanner("lookchem", ["--cas", "75-04-7", "--force-retry"])
        self.assertEqual(rc, 0, out)
        self.assertFalse((self.ws / "02_cas/suppliers" / SCAN_FILES["lookchem"][0]).exists(),
                         "the whole scope is accounted for, so the checkpoint is consumed")
        self.assertEqual(self.payload()["status_counts"], {"not_found": 2, "success": 1})

    def test_a_forced_retry_that_fails_again_is_recorded_and_stays_incomplete(self):
        build_workspace(self.ws, statuses={"64-17-5": "success", "75-04-7": "blocked",
                                           "67-56-1": "not_found"})
        rc, out = self.run_scanner("lookchem", ["--cas", "75-04-7", "--force-retry"],
                                   mode="fail_all")
        self.assertNotEqual(rc, 0)
        results = json.loads((self.ws / "02_cas/suppliers" /
                              SCAN_FILES["lookchem"][0]).read_text())["results"]
        self.assertEqual(results["75-04-7"]["status"], "transient_error")
        self.assertEqual(results["75-04-7"]["attempts"], 1,
                         "the manual launch is recorded in the attempt ledger")

    def test_force_retry_requires_an_explicit_cas(self):
        build_workspace(self.ws, statuses={"64-17-5": "success"})
        rc, out = self.run_scanner("lookchem", ["--force-retry"])
        self.assertNotEqual(rc, 0)
        self.assertIn("--force-retry requires --cas", out)
        self.assertEqual(self.requests_made(), 0)

    def test_an_unknown_cas_is_refused_before_any_request(self):
        build_workspace(self.ws, statuses={"64-17-5": "success"})
        rc, out = self.run_scanner("lookchem", ["--cas", "12-34-5", "--force-retry"])
        self.assertNotEqual(rc, 0)
        self.assertIn("unknown CAS", out)
        self.assertEqual(self.requests_made(), 0)

    def test_the_whole_scope_is_still_scanned_normally(self):
        build_workspace(self.ws)
        rc, out = self.run_scanner("lookchem")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.requests_made(), 3)
        data = self.payload()
        self.assertEqual((data["total_cas"], data["processed_cas"]), (3, 3))
        self.assertEqual(data["fallback_scope_sha256"], scope_sha256(SCOPE))


class ABareLaunchHonoursThePlan(ScanCase):
    """11th external review (2026-09-27): `scan_query_set`'s default was the WHOLE CAS batch.

    A bare launch (no `--cas`) is what the Observer's LAUNCH prompt used to make, so Stage 2b
    re-queried every ASKCOS-buyable molecule at both sites -- the 2026-07-31 anti-ban regression --
    and an all-buyable batch, where nothing needs looking up, became a full external scan. The log
    line even contradicted itself (`6 pending ... out of 2 selected`).
    """

    def test_the_fixture_can_express_a_strict_subset_scope(self):
        build_workspace(self.ws, cas=["64-17-5", "75-04-7", "67-56-1"], scope=["64-17-5"])
        plan = json.loads((self.ws / "02_cas/suppliers" / "fallback_scan_plan.json").read_text())
        self.assertEqual(plan["fallback_cas"], ["64-17-5"])
        self.assertEqual(plan["fallback_cas_count"], 1)

    def test_a_bare_launch_queries_only_the_plan_scope(self):
        build_workspace(self.ws, cas=["64-17-5", "75-04-7", "67-56-1"], scope=["64-17-5", "75-04-7"])
        rc, out = self.run_scanner("lookchem")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.requests_made(), 2, "only the plan's no-supplier subset is queried")
        data = self.payload()
        self.assertEqual((data["total_cas"], data["processed_cas"]), (2, 2))
        self.assertIn("out of 2 selected", out)
        self.assertNotIn("out of 3 selected", out)

    def test_an_all_buyable_batch_needs_no_external_lookup(self):
        build_workspace(self.ws, cas=["64-17-5", "75-04-7", "67-56-1"], scope=[])
        rc, out = self.run_scanner("lookchem")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.requests_made(), 0,
                         "nothing is missing a supplier, so nothing is looked up")
        self.assertIn("out of 0 selected", out)

    def test_an_out_of_scope_hit_is_not_lost_from_the_buyable_evidence(self):
        # suppliers_by_smi is what the three-source union report counts, so it is built from every
        # result we hold: a hit recorded for a CAS outside the plan scope must not vanish from the
        # published "can I just buy it?" evidence.
        build_workspace(self.ws, cas=["64-17-5", "75-04-7", "67-56-1"], scope=["64-17-5", "75-04-7"],
                        statuses={"67-56-1": "success"})
        rc, out = self.run_scanner("lookchem")
        self.assertEqual(rc, 0, out)
        data = self.payload()
        self.assertEqual((data["total_cas"], data["processed_cas"]), (2, 2))
        self.assertEqual(data["smi_with_suppliers"], 1, data["suppliers_by_smi"])
        self.assertIn("CO", data["suppliers_by_smi"])

    def test_an_out_of_scope_query_is_warned_about(self):
        build_workspace(self.ws, cas=["64-17-5", "75-04-7", "67-56-1"], scope=["64-17-5", "75-04-7"])
        rc, out = self.run_scanner("lookchem", ["--cas", "67-56-1", "--force-retry"])
        self.assertIn("OUTSIDE the fallback plan scope", out)
        self.assertEqual(self.requests_made(), 1, "the operator asked for exactly this CAS")


class CircuitBreaker(unittest.TestCase):

    def test_transient_errors_count_towards_the_breaker(self):
        self.assertIn("transient_error", CONSECUTIVE_ERROR_STATUSES)
        self.assertIn("blocked", CONSECUTIVE_ERROR_STATUSES)

    def test_a_dead_network_trips_the_breaker_instead_of_grinding(self):
        stub = StubEnv()
        try:
            build_workspace(stub.ws, cas=sorted(CAS.values()))
            rc, out = stub.run_scanner("lookchem", ["--max-consecutive-errors", "2"],
                                       mode="fail_all")
            self.assertNotEqual(rc, 0)
            self.assertIn("circuit breaker", out)
            # 2 CAS x (1 request + 3 in-launch backoff retries), then STOP: the third CAS is
            # never requested at all, so a dead site is not hammered for hours.
            self.assertEqual(stub.requests_made(), 8, out)
            checkpoint = json.loads((stub.ws / "02_cas/suppliers" /
                                     SCAN_FILES["lookchem"][0]).read_text())["results"]
            self.assertEqual(len(checkpoint), 2, checkpoint)
        finally:
            stub.close()


class ScopeHelpers(unittest.TestCase):

    def test_scope_prefers_the_plan(self):
        manifest = {"unique_cas": ["1", "2", "3"]}
        self.assertEqual(scan_scope(manifest, {"fallback_cas": ["2"]}), ["2"])

    def test_scope_falls_back_to_the_batch(self):
        self.assertEqual(scan_scope({"unique_cas": ["1", "2"]}, None), ["1", "2"])
        self.assertEqual(scan_scope({"unique_cas": ["1", "2"]}, {"fallback_cas": "nonsense"}),
                         ["1", "2"])

    def test_query_set_defaults_to_the_scope_not_the_batch(self):
        # 11th review: defaulting to the whole batch silently re-opened the anti-ban regression.
        manifest = {"unique_cas": ["1", "2", "3"]}
        self.assertEqual(scan_query_set(manifest, ["3"], ["1", "2"]), ["3"],
                         "an explicit --cas wins")
        self.assertEqual(scan_query_set(manifest, [], ["1", "2"]), ["1", "2"],
                         "a bare launch queries the plan's scope")
        self.assertEqual(scan_query_set(manifest, []), ["1", "2", "3"],
                         "without a scope the batch is still the fallback answer")


    def test_todo_filters_automatic_retries_but_force_does_not(self):
        manifest = {"unique_cas": ["1", "2", "3"]}
        results = {"1": {"status": "not_found"}, "2": {"status": "blocked"}}
        self.assertEqual(scan_todo(manifest, results, ["1", "2", "3"]), ["3"])
        self.assertEqual(scan_todo(manifest, results, ["2"], force=True), ["2"])
        self.assertEqual(scan_todo(manifest, results, ["2"], force=False), [])
        # force never widens beyond what the operator named
        self.assertEqual(scan_todo(manifest, results, ["2"], force=True), ["2"])


class AFreshWorkspaceCanFinish(ScanCase):
    """12th external review (2026-09-28): the Observer's Stage 2b launch never ran
    ``stage2b_prepare.py``.

    Sub-step 1 was the ASKCOS buyables lookup, and the prompt then told the agent to "read the
    plan" -- while nothing in the prompt ever wrote it. On a BRAND-NEW workspace that is a dead
    end, and if the agent launched a scan anyway the scanners fell back to the WHOLE CAS batch:
    their payload carried the batch's scope hash while the validator recomputes the expected scope
    from the live ASKCOS no-supplier list, so ``<source>_stale_scope`` refused for ever and Stage
    2b could never complete. ``run_prepare()`` below is the missing sub-step 1b.
    """

    def test_without_a_plan_the_scan_cannot_validate(self):
        build_workspace(self.ws, plan=False, scope=["75-04-7", "67-56-1"])
        rc, out = self.run_scanner("lookchem")
        self.assertEqual(rc, 0, out)
        ok, report = validate_stage2b_outputs(self.ws / "02_cas/suppliers")
        self.assertFalse(ok)
        self.assertIn("lookchem_stale_scope", report["errors"],
                      "the batch-scoped result must be refused, not silently certified")

    def test_the_documented_prepare_step_completes_a_fresh_workspace(self):
        build_workspace(self.ws, plan=False, scope=["75-04-7", "67-56-1"])
        rc, out = self.run_prepare()
        self.assertEqual(rc, 0, out)
        plan = json.loads((self.ws / "02_cas/suppliers/fallback_scan_plan.json").read_text())
        self.assertEqual(plan["fallback_cas"], ["67-56-1", "75-04-7"],
                         "the plan is the ASKCOS no-supplier subset, not the whole batch")
        manifest = build_cas_manifest(self.ws / "02_cas/cas.json", self.ws / "02_cas/suppliers")
        self.assertEqual(plan["manifest_sha256"], manifest["manifest_sha256"],
                         "the plan must be bound to the CURRENT batch")
        for source in ("lookchem", "chemicalbook"):
            rc, out = self.run_scanner(source)
            self.assertEqual(rc, 0, out)
        ok, report = validate_stage2b_outputs(self.ws / "02_cas/suppliers")
        self.assertTrue(ok, report["errors"])

    def test_a_self_reported_denominator_cannot_shrink_the_scope(self):
        """No plan => the completeness yardstick used to be the payload's own `total_cas`.

        A payload could declare a one-CAS scope, hash the FULL expected scope, and be certified
        complete -- so the denominator must come from live state whenever it is known.
        """
        build_workspace(self.ws, scope=["75-04-7", "67-56-1"])
        rc, out = self.run_scanner("lookchem")
        self.assertEqual(rc, 0, out)
        (self.ws / "02_cas/suppliers/fallback_scan_plan.json").unlink()
        payload_path = self.ws / "02_cas/suppliers" / SCAN_FILES["lookchem"][1]
        payload = json.loads(payload_path.read_text())
        payload["total_cas"] = 1
        payload["processed_cas"] = 1
        payload["status_counts"] = {"not_found": 1}
        payload_path.write_text(json.dumps(payload))
        ok, report = validate_stage2b_outputs(self.ws / "02_cas/suppliers")
        self.assertFalse(ok)
        self.assertIn("lookchem_incomplete", report["errors"])


class TheLaunchCommandIsDerivedAfterThePlan(ScanCase):
    """13th external review (2026-09-28): prepare and "render the command" are two phases.

    The LAUNCH prompt used to embed a scan command rendered from the plan BEFORE sub-step 1b ran.
    When 1b refreshed the plan (a re-queried ASKCOS payload changes which molecules are unbuyable),
    the embedded command described the OLD scope: it queried CAS no longer in `fallback_cas` and
    missed the ones that were, so the round made no progress. Phase 2 (`stage2b_launch_hint.py`)
    derives the command from the plan on disk instead, and is the single place that refuses when the
    plan cannot be proven bound to this batch.
    """

    def write_askcos(self, no_supplier_smiles):
        """Rewrite the ASKCOS payload the way a re-query would (SMILES-keyed, like the writer)."""
        # NOTE: cas.json is left exactly as the fixture wrote it -- build_cas_manifest() refuses
        # when the CAS input changes under an existing manifest, which is a different contract.
        cas = {"CCO": "64-17-5", "CCN": "75-04-7", "CO": "67-56-1"}
        buyable = [s for s in cas if s not in no_supplier_smiles]
        sup = self.ws / "02_cas/suppliers"
        payload = {"total": len(cas), "buyable": len(buyable),
                   "no_supplier": len(no_supplier_smiles), "errors": 0, "elapsed_seconds": 0.0,
                   "buyable_results": {s: [{"source": "MC", "ppg": 1.0}] for s in buyable},
                   "no_supplier_smiles": list(no_supplier_smiles), "errors_detail": []}
        (sup / "buyables_check.json").write_text(json.dumps(payload))
        write_buyables_sidecars(sup, payload)

    def test_a_refreshed_plan_changes_the_command_and_the_round_progresses(self):
        build_workspace(self.ws, plan=False, scope=[])
        self.write_askcos(["CCN", "CO"])                    # plan A: scope = 2 CAS
        self.assertEqual(self.run_prepare()[0], 0)
        plan_a = json.loads((self.ws / "02_cas/suppliers/fallback_scan_plan.json").read_text())
        self.assertEqual(plan_a["fallback_cas"], ["67-56-1", "75-04-7"])
        # a re-query flips which molecule is unbuyable, then 1b refreshes the plan
        self.write_askcos(["CCO"])                          # plan B: scope = 1 CAS
        self.assertEqual(self.run_prepare()[0], 0)
        plan_b = json.loads((self.ws / "02_cas/suppliers/fallback_scan_plan.json").read_text())
        self.assertEqual(plan_b["fallback_cas"], ["64-17-5"])
        rc, out = self.run_hint()
        self.assertEqual(rc, 0, out)
        commands = [l.strip() for l in out.split("\n") if l.strip().startswith("python3 ")]
        self.assertEqual(len(commands), 1, out)
        self.assertIn("--cas 64-17-5", commands[0])
        self.assertNotIn("75-04-7", commands[0], "the command must describe the CURRENT plan")
        # ...and running what the hint printed actually advances the stage
        rc, out = self.run_scanner("lookchem", extra=["--cas", "64-17-5"])
        self.assertEqual(rc, 0, out)
        ok, report = validate_stage2b_outputs(self.ws / "02_cas/suppliers")
        self.assertNotIn("lookchem_incomplete", report["errors"])
        self.assertNotIn("lookchem_stale_scope", report["errors"])

    def test_the_hint_refuses_without_a_bound_plan(self):
        build_workspace(self.ws, plan=False, scope=["75-04-7", "67-56-1"])
        rc, out = self.run_hint()
        self.assertEqual(rc, 2, out)
        self.assertIn("REFUSED", out)
        self.assertNotIn("--source lookchem", out)

    def test_an_unverifiable_batch_is_refused_not_passed(self):
        # The 12th-review check wrapped its binding test in `except: pass`, so a batch that could not
        # be verified at all came back as verified.
        build_workspace(self.ws, scope=["75-04-7", "67-56-1"])
        (self.ws / "02_cas/cas.json").write_text("{ not json")
        rc, out = self.run_hint()
        self.assertEqual(rc, 2, out)
        self.assertIn("cannot be verified", out)
        _plan, problems = plan_state(self.ws / "02_cas/suppliers", self.ws / "02_cas/cas.json")
        self.assertTrue(problems)

    def test_a_malformed_counter_is_refused_not_crashed(self):
        build_workspace(self.ws, scope=["75-04-7", "67-56-1"])
        plan_path = self.ws / "02_cas/suppliers/fallback_scan_plan.json"
        plan = json.loads(plan_path.read_text())
        plan["fallback_cas_count"] = "abc"
        plan_path.write_text(json.dumps(plan))
        rc, out = self.run_hint()
        self.assertEqual(rc, 2, out)
        self.assertIn("not an integer", out)

    def test_a_complete_source_is_skipped_and_both_complete_launches_nothing(self):
        build_workspace(self.ws, scope=["75-04-7", "67-56-1"])
        plan = json.loads((self.ws / "02_cas/suppliers/fallback_scan_plan.json").read_text())
        sup = self.ws / "02_cas/suppliers"
        scope = plan["fallback_cas"]
        payload = {"manifest_sha256": plan["manifest_sha256"],
                   "fallback_scope_sha256": scope_sha256(scope),
                   "total_cas": len(scope), "processed_cas": len(scope),
                   "status_counts": {"not_found": len(scope)},
                   "suppliers_by_smi": {}, "smi_with_suppliers": 0}
        (sup / SCAN_FILES["lookchem"][1]).write_text(json.dumps(dict(payload, source="lookchem")))
        rc, out = self.run_hint()
        self.assertEqual(rc, 0, out)
        self.assertTrue(any("chemicalbook_slow.py" in l for l in out.split("\n")), out)
        self.assertFalse(any("lookchem_scan.py" in l for l in out.split("\n")), out)
        (sup / SCAN_FILES["chemicalbook"][1]).write_text(json.dumps(dict(payload, source="chemicalbook")))
        rc, out = self.run_hint()
        self.assertEqual(rc, 0, out)
        self.assertIn("NOTHING TO LAUNCH", out)

    def test_the_hint_is_read_only(self):
        build_workspace(self.ws, scope=["75-04-7", "67-56-1"])
        before = self.snapshot()
        self.run_hint()
        self.assertEqual(before, self.snapshot())

    def write_plan(self, scope):
        """Rewrite ONLY the plan (the ASKCOS payload stays batch-consistent, so the new gate passes)."""
        from stage2b_common import cas_manifest_payload, scope_sha256
        sup = self.ws / "02_cas/suppliers"
        manifest = cas_manifest_payload(self.ws / "02_cas/cas.json", sup)
        (sup / "fallback_scan_plan.json").write_text(json.dumps({
            "scope_mode": "fallback", "manifest_sha256": manifest["manifest_sha256"],
            "fallback_cas": list(scope), "fallback_cas_count": len(scope),
            "fallback_scope_sha256": scope_sha256(scope)}))

    def test_a_long_scope_is_carried_by_the_scanner_default_and_the_check(self):
        # A fixed size, NOT `MAX_EXPLICIT_SCAN_SCOPE + n`: a test that tracks the constant cannot
        # detect a change to it (that is how this one first passed a mutation that set it to 10**6).
        scope = ["%d-11-1" % i for i in range(60)]
        build_workspace(self.ws, scope=["75-04-7", "67-56-1"])
        self.write_plan(scope)
        rc, out = self.run_hint()
        self.assertEqual(rc, 0, out)
        command = [l.strip() for l in out.split("\n") if l.strip().startswith("python3 ")][0]
        self.assertNotIn("--cas", command)
        self.assertIn("out of %d selected" % len(scope), out)
        plan = scan_launch_plan(self.ws / "02_cas/suppliers", "MOD",
                                self.ws / "02_cas/cas.json")
        self.assertFalse(plan["explicit_scope"])


class BlockedIsNotComplete(ScanCase):
    """14th external review (2026-09-28): `blocked` was reported as "everything is complete".

    `fallback_reuse_problems()` ignores `<source>_unresolved` on purpose -- relaunching a scan does
    not fix a site that blocked us, and the anti-ban policy forbids hammering it. `scan_launch_plan`
    then treated "nothing to relaunch" as "nothing to do" and printed `NOTHING TO LAUNCH: every
    fallback source is already complete`, while the stage's own strict validator kept refusing with
    `<source>_unresolved`. The Observer relaunched, was told there was nothing to launch, and looped
    for ever -- a silent stall, and the one state that REQUIRES a human decision was the one the
    tooling described as success.
    """

    def plan_with(self, blocked=True):
        build_workspace(self.ws, scope=["75-04-7", "67-56-1"])
        plan = json.loads((self.ws / "02_cas/suppliers/fallback_scan_plan.json").read_text())
        scope = plan["fallback_cas"]
        if blocked:
            sup = self.ws / "02_cas/suppliers"
            for source in ("lookchem", "chemicalbook"):
                (sup / SCAN_FILES[source][1]).write_text(json.dumps({
                    "source": source, "manifest_sha256": plan["manifest_sha256"],
                    "fallback_scope_sha256": scope_sha256(scope),
                    "total_cas": len(scope), "processed_cas": len(scope),
                    "status_counts": {"blocked": len(scope)}, "suppliers_by_smi": {},
                    "smi_with_suppliers": 0}))
                write_checkpoint(sup / SCAN_FILES[source][0],
                                 build_cas_manifest(self.ws / "02_cas/cas.json", sup),
                                 {c: {"status": "blocked", "http_status": 403} for c in scope})
        else:
            sup = self.ws / "02_cas/suppliers"
            for source in ("lookchem", "chemicalbook"):
                (sup / SCAN_FILES[source][1]).write_text(json.dumps({
                    "source": source, "manifest_sha256": plan["manifest_sha256"],
                    "fallback_scope_sha256": scope_sha256(scope),
                    "total_cas": len(scope), "processed_cas": len(scope),
                    "status_counts": {"not_found": len(scope)}, "suppliers_by_smi": {},
                    "smi_with_suppliers": 0}))
        return plan

    def test_a_blocked_scan_is_not_reported_as_complete(self):
        self.plan_with(blocked=True)
        ok, report = validate_stage2b_outputs(self.ws / "02_cas/suppliers")
        self.assertFalse(ok, "the strict validator is the completion authority")
        self.assertIn("lookchem_unresolved", report["errors"])
        result = scan_launch_plan(self.ws / "02_cas/suppliers", "MOD", self.ws / "02_cas/cas.json")
        self.assertFalse(result["complete_all"], "blocked is not complete")
        self.assertFalse(result["ok"], "and nothing may be launched automatically either")
        self.assertTrue(result["blocked"])

    def test_the_printed_recovery_command_is_complete_and_actually_runs(self):
        # 15th review: the hint printed only the ARGUMENTS (`--source lookchem --cas X --force-retry`),
        # which is not a command anybody can paste. It must print the full invocation, and that
        # invocation must WORK -- a documented recovery command that cannot be executed is worse than
        # none, because it looks like a way out.
        self.plan_with(blocked=True)
        rc, out = self.run_hint()
        self.assertEqual(rc, 3, out)
        commands = [l.strip() for l in out.split("\n")
                    if l.strip().startswith("python3 ") and "--force-retry" in l]
        self.assertEqual(len(commands), 2, out)
        command = [c for c in commands if "lookchem" in c][0]
        argv = shlex.split(command)
        self.assertEqual(argv[0], "python3")
        self.assertTrue(os.path.isfile(argv[1]), "the printed script must exist: " + argv[1])
        self.assertEqual(argv[2], "--source")
        self.assertEqual(argv[3], "lookchem")
        self.assertEqual(argv[4], "--cas")
        self.assertRegex(argv[5], r"^\d+-\d+-\d+$", "the operator needs a BARE CAS")
        self.assertIn(argv[5], {"67-56-1", "75-04-7"})
        self.assertEqual(argv[6], "--force-retry")
        self.assertNotIn("(blocked", command, "no display string in a runnable command")
        rc2, out2 = self.run_argv([sys.executable] + argv[1:])
        # The command RUNS and does what it promises: the named blocked CAS is queried. The scanner
        # still exits non-zero while ANOTHER blocked CAS remains -- that is the honest state, not a
        # failure of the command.
        self.assertIn("1/1 %s" % argv[5], out2)
        payload = self.payload("lookchem")
        self.assertEqual(sum(payload["status_counts"].values()), payload["processed_cas"])
        self.assertEqual(payload["status_counts"].get("not_found"), 1)
        # ...and the scanner's OWN advice must be runnable too (same class, 15th review)
        self.assertIn(str(_HERE.parent), out2, "the scanner's recovery hint must name a real path")

    def test_a_launch_is_refused_when_the_askcos_step_is_unusable(self):
        # Even with a perfectly good plan on disk, an unusable ASKCOS payload must stop the slow
        # scans: a caller that ignored sub-step 1a's non-zero exit code could otherwise start hours
        # of LookChem/ChemicalBook work for a batch that can never validate. (15th review.)
        build_workspace(self.ws, scope=["75-04-7", "67-56-1"])
        sup = self.ws / "02_cas/suppliers"
        plan_before = (sup / "fallback_scan_plan.json").read_bytes()
        poisoned = json.loads((sup / "buyables_check.json").read_text())
        poisoned["errors"] = len(poisoned["no_supplier_smiles"])
        poisoned["no_supplier"] = 0
        poisoned["no_supplier_smiles"] = []
        (sup / "buyables_check.json").write_text(json.dumps(poisoned))
        result = scan_launch_plan(sup, "MOD", self.ws / "02_cas/cas.json")
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["askcos_problems"])
        self.assertIsNone(result["command"])
        rc, out = self.run_hint()
        self.assertNotEqual(rc, 0, out)
        self.assertIn("ASKCOS", out)
        self.assertNotIn("--source lookchem", out)
        self.assertEqual((sup / "fallback_scan_plan.json").read_bytes(), plan_before)


    def test_a_genuinely_complete_batch_still_says_nothing_to_launch(self):
        self.plan_with(blocked=False)
        self.assertTrue(validate_stage2b_outputs(self.ws / "02_cas/suppliers")[0])
        rc, out = self.run_hint()
        self.assertEqual(rc, 0, out)
        self.assertIn("NOTHING TO LAUNCH", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class BothScannersShareOneRecoveryHint(unittest.TestCase):
    """16th review: the hint was built inline in EACH scanner, so a fix in one could miss the other.

    A single implementation in ``stage2b_common`` removes the possibility, and this test pins it: both
    files must call the shared helper, and the helper's output must be a real, quoted, parseable path.
    """

    SCANNERS = ("stage2b_lookchem_scan.py", "stage2b_chemicalbook_slow.py")

    def test_both_scanners_call_the_shared_helper(self):
        for name in self.SCANNERS:
            text = (_HERE.parent / name).read_text(encoding="utf-8")
            self.assertIn("scan_recovery_hint(", text, name)
            self.assertNotIn("Path(__file__).name", text, name)

    def test_the_hint_is_a_full_quoted_command(self):
        from stage2b_common import scan_recovery_hint
        for source in ("lookchem", "chemicalbook"):
            text = scan_recovery_hint(source, _HERE.parent / "stage2b_lookchem_scan.py")
            argv = shlex.split(text)
            self.assertEqual(argv[0], "python3")
            self.assertTrue(Path(argv[1]).is_file(), argv[1])
            self.assertEqual(argv[2:4], ["--source", source])
            self.assertEqual(argv[-2:], ["<CAS>", "--force-retry"])
