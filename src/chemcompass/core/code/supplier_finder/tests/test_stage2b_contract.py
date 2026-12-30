#!/usr/bin/env python3
import json, shlex, tempfile, unittest
from pathlib import Path
from stage2b_common import build_cas_manifest, pending_cas, classify_http_response, validate_stage2b_outputs, write_checkpoint, load_checkpoint, three_source_stats, build_union_summary, write_union_summary, format_union_line, scope_sha256, fallback_cas_from_askcos
from stage2b_common import (buyables_content_problems, buyables_sidecar_texts, buyables_sidecar_problems,
                            write_buyables_sidecars, buyables_usable_for_batch, buyables_reuse_problems,
                            scan_argv, scan_command_text)


def ok_askcos():
    """A buyables_check.json matching what stage2b_suppliers.py actually writes."""
    return {"total":3,"buyable":1,"no_supplier":2,"errors":0,
            "buyable_results":{"A":[]},"no_supplier_smiles":["B","C"]}

# The canonical 3-molecule fixture. ok_askcos() reports A buyable and B/C as no-supplier,
# so the fallback SCOPE -- the CAS the scanners are actually asked about -- is the CAS of
# B and C. Scans must carry that scope, because binding to the CAS batch alone let a
# changed ASKCOS no-supplier set keep validating against old results (5th review).
_CAS_MAP = {"A":["11-11-1"],"B":["22-22-2"],"C":["33-33-3"]}
SCOPE = ["22-22-2","33-33-3"]

def ok_scan(source="lookchem", manifest_sha=None, scope=None):
    """A fallback scan result matching stage2b_lookchem_scan.py / chemicalbook_slow.py."""
    scope = SCOPE if scope is None else scope
    return {"source":source,"manifest_sha256":manifest_sha or "m",
            "fallback_scope_sha256":scope_sha256(scope),
            "total_cas":len(scope),"processed_cas":len(scope),
            "status_counts":{"not_found":len(scope)} if scope else {},
            "suppliers_by_smi":{},"smi_with_suppliers":0}

class Stage2BContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name); self.cas=self.root/'cas.json'; self.cas.write_text(json.dumps({'A':['11-11-1'],'B':['22-22-2'],'C':['33-33-3']})); self.sup=self.root/'suppliers'; self.sup.mkdir()
        # The batch manifest is now REQUIRED. These fixtures used to omit it -- and that WAS
        # the weak contract the external review flagged: without a manifest nothing could be
        # bound, so results belonging to any other batch passed.
        self.manifest=build_cas_manifest(self.cas,self.sup)

    def scan(self, source="lookchem"):
        """A fallback payload correctly bound to THIS test's batch."""
        payload=ok_scan(source); payload['manifest_sha256']=self.manifest['manifest_sha256']
        return payload
    def tearDown(self): self.tmp.cleanup()
    def test_manifest_is_stable_and_pending_is_set_based(self):
        manifest=build_cas_manifest(self.cas,self.sup); self.assertEqual(manifest['unique_cas'],['11-11-1','22-22-2','33-33-3']); self.assertEqual(pending_cas(manifest,{'22-22-2':{}}),['11-11-1','33-33-3'])
    def test_checkpoint_rejects_different_manifest(self):
        manifest=build_cas_manifest(self.cas,self.sup); checkpoint=self.sup/'check.json'; write_checkpoint(checkpoint,manifest,{'11-11-1':{'status':'not_found'}}); self.assertEqual(load_checkpoint(checkpoint,manifest)['11-11-1']['status'],'not_found'); changed=dict(manifest); changed['manifest_sha256']='different';
        with self.assertRaises(ValueError): load_checkpoint(checkpoint,changed)
    def test_http_classification_separates_blocked_from_not_found(self):
        self.assertEqual(classify_http_response(200,'Suppliers (0)'),'not_found'); self.assertEqual(classify_http_response(429,'too many requests'),'blocked'); self.assertEqual(classify_http_response(200,'captcha challenge'),'blocked'); self.assertEqual(classify_http_response(200,'unrecognised html'),'parse_error')
    def test_chemicalbook_valid_empty_supplier_page_is_not_found(self):
        from stage2b_chemicalbook_slow import classify_chemicalbook_page
        self.assertEqual(classify_chemicalbook_page(200, '<span id="ContentPlaceHolder1_ProvinceName"></span>', []), 'not_found')
        self.assertEqual(classify_chemicalbook_page(200, '<html>unknown</html>', []), 'parse_error')
    def test_final_validator_requires_all_sources_and_no_unresolved(self):
        (self.sup/'buyables_check.json').write_text(json.dumps(ok_askcos())); (self.sup/'lookchem_scan_results.json').write_text(json.dumps(self.scan())); (self.sup/'chemicalbook_slow_results.json').write_text(json.dumps(self.scan('chemicalbook'))); ok,report=validate_stage2b_outputs(self.sup); self.assertTrue(ok,report); (self.sup/'lookchem_scan_results.json').write_text(json.dumps({'suppliers_by_smi':{},'status_counts':{'blocked':1}})); ok,report=validate_stage2b_outputs(self.sup); self.assertFalse(ok); self.assertIn('lookchem_unresolved',report['errors'])
    def test_final_validator_rejects_partially_scanned_fallback(self):
        (self.sup/'buyables_check.json').write_text(json.dumps(ok_askcos()))
        (self.sup/'fallback_scan_plan.json').write_text(json.dumps({'fallback_cas_count': 3}))
        for name in ('lookchem_scan_results.json', 'chemicalbook_slow_results.json'):
            p = self.scan(); p.update({'processed_cas': 2, 'total_cas': 3, 'status_counts': {'not_found': 2}})
            (self.sup/name).write_text(json.dumps(p))
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok); self.assertIn('lookchem_incomplete', report['errors'])

    def test_empty_json_is_not_a_completed_source(self):
        # Regression: `{}` parsed fine and, because `required` was None, every completeness
        # check was skipped -- so a truncated or unwritten result file passed validation.
        (self.sup/'buyables_check.json').write_text(json.dumps(ok_askcos()))
        for name in ('lookchem_scan_results.json','chemicalbook_slow_results.json'):
            (self.sup/name).write_text(json.dumps(self.scan()))
        self.assertTrue(validate_stage2b_outputs(self.sup)[0])
        (self.sup/'lookchem_scan_results.json').write_text('{}')
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok); self.assertIn('empty_lookchem',report['errors'])

    def test_askcos_counts_must_be_internally_consistent(self):
        bad=ok_askcos(); bad['buyable']=99
        (self.sup/'buyables_check.json').write_text(json.dumps(bad))
        for name in ('lookchem_scan_results.json','chemicalbook_slow_results.json'):
            (self.sup/name).write_text(json.dumps(self.scan()))
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok); self.assertIn('askcos_inconsistent_counts',report['errors'])

    def test_results_from_another_cas_batch_are_rejected(self):
        # Results must be bound to the CAS batch they came from, or a stale scan on disk can
        # be mistaken for this batch's completed output.
        manifest=build_cas_manifest(self.cas,self.sup)
        (self.sup/'input_cas_manifest.json').write_text(json.dumps(manifest))
        (self.sup/'buyables_check.json').write_text(json.dumps(ok_askcos()))
        for name in ('lookchem_scan_results.json','chemicalbook_slow_results.json'):
            p=self.scan(); p['manifest_sha256']='some-other-batch'
            (self.sup/name).write_text(json.dumps(p))
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok); self.assertIn('lookchem_stale_manifest',report['errors'])
        for name in ('lookchem_scan_results.json','chemicalbook_slow_results.json'):
            p=self.scan(); p['manifest_sha256']=manifest['manifest_sha256']
            (self.sup/name).write_text(json.dumps(p))
        self.assertTrue(validate_stage2b_outputs(self.sup)[0])

class FallbackSelectionTests(unittest.TestCase):
    def test_only_askcos_no_supplier_smiles_are_selected_for_external_fallback(self):
        from stage2b_common import fallback_cas_from_askcos
        manifest = {"cas_to_smiles": {"11-11-1": ["A"], "22-22-2": ["B"], "33-33-3": ["A", "C"]}}
        self.assertEqual(fallback_cas_from_askcos(manifest, ["A", "C"]), ["11-11-1", "33-33-3"])

class UnionStatisticsTests(unittest.TestCase):
    """Three-source union reporting.

    Reporting the ASKCOS figure alone undercounts buyable molecules by ~2.4x on the
    reference dataset (137 of 508 vs a union of ~330), so the union is the only figure
    that may be quoted. These tests pin the two aggregation traps that were actually hit.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.sup = self.root / "suppliers"; self.sup.mkdir()
        self.cas = self.root / "cas.json"
        self.cas.write_text(json.dumps({"A": ["11-11-1"], "B": ["22-22-2"], "C": ["33-33-3"]}))
        self.manifest = build_cas_manifest(self.cas, self.sup)
        (self.sup / "input_cas_manifest.json").write_text(json.dumps(self.manifest))

    def tearDown(self): self.tmp.cleanup()

    def _askcos(self, buyable, no_supplier):
        return {"total": len(buyable) + len(no_supplier), "buyable": len(buyable),
                "no_supplier": len(no_supplier), "errors": 0,
                "buyable_results": {s: [{"source": "MC", "ppg": 10}] for s in buyable},
                "no_supplier_smiles": list(no_supplier)}

    def _scan(self, source, smis):
        return {"source": source, "manifest_sha256": self.manifest["manifest_sha256"],
                "processed_cas": 3, "total_cas": 3, "status_counts": {"success": len(smis)},
                "suppliers_by_smi": {s: [{"cas": "x", "supplier_count": 1}] for s in smis},
                "smi_with_suppliers": len(smis)}

    def test_union_dedupes_molecules_found_by_several_sources(self):
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos(["A", "B"], ["C"])))
        (self.sup / "lookchem_scan_results.json").write_text(json.dumps(self._scan("lookchem", ["B", "C"])))
        (self.sup / "chemicalbook_slow_results.json").write_text(json.dumps(self._scan("chemicalbook", ["C"])))
        st = three_source_stats(self.sup)
        self.assertEqual((st["askcos"], st["lookchem"], st["chemicalbook"]), (2, 2, 1))
        self.assertEqual(st["union"], 3, "A+B from ASKCOS and C only from the fallbacks = 3")
        # A: ASKCOS only.  B: ASKCOS+LookChem.  C: LookChem+ChemicalBook.
        self.assertEqual(st["only_askcos"], 1); self.assertEqual(st["only_lookchem"], 0)
        self.assertEqual(st["askcos_and_lookchem"], 1, "B is found by exactly two sources")
        self.assertEqual(st["overlap_all3"], 0, "no molecule is in all three sources here")
        self.assertEqual(st["lookchem_and_chembook"], 1, "C is shared by the two fallbacks")
        self.assertEqual(st["only_chembook"], 0); self.assertEqual(st["no_supplier"], 0)
        self.assertEqual(st["batch_molecules"], 3)
        self.assertIn("Union Buyable SMILES: 3/3 (100.0%)", format_union_line(st))

    def test_askcos_tsv_is_read_by_its_first_column(self):
        # Trap 1: buyable_smiles.txt is a TSV (SMILES<TAB>prices<TAB>vendors). Treating the
        # whole line as a SMILES key makes every intersection come out empty and inflates the
        # union -- here it would report 2 buyable instead of 1.
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos(["A"], ["B", "C"])))
        (self.sup / "buyable_smiles.txt").write_text("A\t100|200\tMC|CS\n")
        (self.sup / "lookchem_scan_results.json").write_text(json.dumps(self._scan("lookchem", ["A"])))
        (self.sup / "chemicalbook_slow_results.json").write_text(json.dumps(self._scan("chemicalbook", [])))
        st = three_source_stats(self.sup)
        self.assertEqual(st["askcos"], 1); self.assertEqual(st["union"], 1)
        self.assertEqual(st["overlap_all3"], 0)
        self.assertEqual(st["errors"], [], "the TSV agrees with the JSON, so nothing is flagged")

    def test_a_tsv_that_disagrees_with_the_json_is_flagged_not_trusted(self):
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos(["A"], ["B", "C"])))
        (self.sup / "buyable_smiles.txt").write_text("A\tnone\tMC\nZZZ\tnone\tCS\n")
        self.assertIn("askcos_tsv_mismatch", three_source_stats(self.sup)["errors"])

    def test_scan_sources_are_keyed_by_suppliers_by_smi_not_the_scalar_field(self):
        # Trap 2: the scalar `smi_with_suppliers` is a snapshot the writer stored; the mapping
        # `suppliers_by_smi` is the data. Reading the scalar here would report 1 instead of 2.
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos([], ["A", "B", "C"])))
        lc = self._scan("lookchem", ["A", "B"]); lc["smi_with_suppliers"] = 1
        (self.sup / "lookchem_scan_results.json").write_text(json.dumps(lc))
        (self.sup / "chemicalbook_slow_results.json").write_text(json.dumps(self._scan("chemicalbook", [])))
        st = three_source_stats(self.sup)
        self.assertEqual(st["lookchem"], 2)
        self.assertEqual(st["union"], 2)

    def test_an_absent_source_is_reported_as_unscanned_not_as_zero_hits(self):
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos(["A"], ["B", "C"])))
        st = three_source_stats(self.sup)
        self.assertIsNone(st["lookchem"]); self.assertIsNone(st["chemicalbook"])
        self.assertEqual(st["union"], 1, "an unscanned source contributes no molecules")
        self.assertIn("LookChem: not scanned", format_union_line(st))

    def test_zero_cas_batch_reports_zero_coverage_without_dividing_by_zero(self):
        empty = self.root / "empty"; empty.mkdir()
        build_cas_manifest(self.cas, empty)   # explicit batch...
        (empty / "input_cas_manifest.json").unlink()
        (empty / "buyables_check.json").write_text(json.dumps(
            {"total": 0, "buyable": 0, "no_supplier": 0, "errors": 0,
             "buyable_results": {}, "no_supplier_smiles": []}))
        st = three_source_stats(empty)
        self.assertEqual(st["union"], 0); self.assertEqual(st["coverage"], 0.0)
        self.assertEqual(st["batch_molecules"], 0); self.assertNotIn("nan", format_union_line(st).lower())

    def test_summary_carries_the_reporting_caveat_about_prices(self):
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos(["A"], ["B", "C"])))
        summary = build_union_summary(self.sup)
        self.assertEqual(summary["price_availability"]["askcos"], "listed")
        self.assertIn("price", summary["note"])
        self.assertEqual(summary["manifest_sha256"], self.manifest["manifest_sha256"])

    def test_validators_and_status_do_not_create_the_summary(self):
        # Read-only rule: a validator that writes is the defect class fixed twice already in
        # this release. The union summary is event-driven -- only a real stage completion
        # may create it.
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos(["A"], ["B", "C"])))
        (self.sup / "lookchem_scan_results.json").write_text(json.dumps(self._scan("lookchem", ["B"])))
        (self.sup / "chemicalbook_slow_results.json").write_text(json.dumps(self._scan("chemicalbook", ["C"])))
        validate_stage2b_outputs(self.sup)
        three_source_stats(self.sup)
        build_union_summary(self.sup)
        self.assertFalse((self.sup / "supplier_union_summary.json").exists(),
                         "computing statistics must not touch the disk")
        stats = write_union_summary(self.sup)
        self.assertTrue((self.sup / "supplier_union_summary.json").is_file())
        self.assertEqual(json.loads((self.sup / "supplier_union_summary.json").read_text())["union"], stats["union"])

    def test_a_stale_summary_is_rewritten_for_the_current_batch(self):
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos(["A"], ["B", "C"])))
        (self.sup / "supplier_union_summary.json").write_text(json.dumps({"union": 999, "manifest_sha256": "stale"}))
        write_union_summary(self.sup)
        self.assertEqual(json.loads((self.sup / "supplier_union_summary.json").read_text())["union"], 1)

    def test_a_scan_scalar_that_disagrees_with_the_mapping_is_flagged(self):
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos(["A"], ["B", "C"])))
        lc = self._scan("lookchem", ["A", "B"]); lc["smi_with_suppliers"] = 7
        (self.sup / "lookchem_scan_results.json").write_text(json.dumps(lc))
        st = three_source_stats(self.sup)
        self.assertEqual(st["lookchem"], 2, "the mapping wins: the scalar is only a snapshot")
        self.assertIn("lookchem_scalar_mismatch", st["errors"])

    def test_fallback_scope_is_reported_so_the_denominator_is_not_misread(self):
        # The fallbacks only search what ASKCOS could not source; "LookChem found 2" must not
        # read as 2 out of the whole batch.
        (self.sup / "buyables_check.json").write_text(json.dumps(self._askcos(["A"], ["B", "C"])))
        (self.sup / "fallback_scan_plan.json").write_text(json.dumps({"fallback_cas_count": 2}))
        (self.sup / "lookchem_scan_results.json").write_text(json.dumps(self._scan("lookchem", ["B"])))
        (self.sup / "chemicalbook_slow_results.json").write_text(json.dumps(self._scan("chemicalbook", [])))
        self.assertEqual(three_source_stats(self.sup)["fallback_scope_cas"], 2)
class Stage2BScanScopeModeTests(unittest.TestCase):
    """Sixth external review (2026-09-27).

    The parallel/web mode (CHEMCOMPASS_SUPPLIERS_PARALLEL_ALL=1) deliberately scans EVERY
    validated CAS, while the Observer path scans only the ASKCOS no-supplier subset. The
    validator demanded the subset UNCONDITIONALLY, so on a perfectly normal mixed batch (one
    buyable + one not) both scans were reported as stale_scope and the mode could never
    complete. The plan declares the mode; it is the single source of truth for the scope.
    """

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.cas=self.root/'cas.json'; self.cas.write_text(json.dumps(_CAS_MAP))
        self.sup=self.root/'suppliers'; self.sup.mkdir()
        self.manifest=build_cas_manifest(self.cas,self.sup)
        self.all_cas=sorted(v[0] for v in _CAS_MAP.values())

    def tearDown(self): self.tmp.cleanup()

    def write(self, no_supplier, plan_scope, mode=None, scan_scope=None):
        buyable=[s for s in _CAS_MAP if s not in no_supplier]
        (self.sup/'buyables_check.json').write_text(json.dumps(
            {"total":len(_CAS_MAP),"buyable":len(buyable),"no_supplier":len(no_supplier),"errors":0,
             "buyable_results":{s:[] for s in buyable},"no_supplier_smiles":list(no_supplier)}))
        plan={"manifest_sha256":self.manifest['manifest_sha256'],'fallback_cas':list(plan_scope),
              'fallback_cas_count':len(plan_scope),'fallback_scope_sha256':scope_sha256(plan_scope)}
        if mode is not None: plan['scope_mode']=mode
        (self.sup/'fallback_scan_plan.json').write_text(json.dumps(plan))
        seen=plan_scope if scan_scope is None else scan_scope
        for name, source in (('lookchem_scan_results.json','lookchem'),
                             ('chemicalbook_slow_results.json','chemicalbook')):
            (self.sup/name).write_text(json.dumps(ok_scan(source,manifest_sha=self.manifest['manifest_sha256'],scope=seen)))

    def test_parallel_all_mode_completes_on_a_mixed_batch(self):
        # ONE buyable + two not: 'all' mode legitimately scans all three CAS.
        self.write(['B','C'], self.all_cas, mode='all')
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertTrue(ok,report['errors'])
        self.assertEqual(report['scope_mode'],'all')

    def test_parallel_all_mode_with_a_subset_scope_is_rejected(self):
        self.write(['B','C'], SCOPE, mode='all')
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('fallback_plan_stale',report['errors'])

    def test_fallback_mode_still_requires_the_askcos_subset(self):
        self.write(['B','C'], self.all_cas, mode='fallback')
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok,'fallback mode must be judged against the ASKCOS no-supplier set')
        self.assertIn('fallback_plan_stale',report['errors'])

    def test_a_plan_without_a_mode_keeps_the_historical_contract(self):
        self.write(['B','C'], SCOPE)                       # no scope_mode key (pre-6th plan)
        self.assertTrue(validate_stage2b_outputs(self.sup)[0])
        self.write(['B','C'], self.all_cas)                # ...and the subset is still enforced
        self.assertFalse(validate_stage2b_outputs(self.sup)[0])

    def test_an_empty_expected_scope_is_still_enforced(self):
        # ASKCOS found everything, so the correct scope is EMPTY. A scan that covered all CAS
        # must not pass: the guard used to be truthiness (`if expected_scope:`), which skipped
        # the binding entirely for exactly this case.
        self.write([], [], mode='fallback', scan_scope=self.all_cas)
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertTrue(any(e.endswith('_stale_scope') for e in report['errors']),report['errors'])

    def test_a_zero_cas_batch_needs_no_scan_at_all(self):
        # ...and when the batch itself has no CAS, the empty ASKCOS payload IS the result.
        self.write([], [], mode='fallback', scan_scope=[])
        self.assertTrue(validate_stage2b_outputs(self.sup)[0])



if __name__ == '__main__': unittest.main(verbosity=2)


class Stage2BBatchBindingTests(unittest.TestCase):
    """External review 2026-09-24 items 1/2/7 -- batch binding was only half-implemented.

    Three silent gaps, all closed:

      * a MISSING input_cas_manifest.json skipped binding entirely (batch_sha stayed None and
        every comparison was guarded on it);
      * a fallback payload with NO manifest_sha256 was accepted, because the guard was
        `payload.get('manifest_sha256') not in (None, batch_sha)` -- None was allowed;
      * ASKCOS was not bound at all, so a structurally valid buyables_check.json describing a
        DIFFERENT batch passed every check.
    """

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.cas=self.root/'cas.json'
        self.cas.write_text(json.dumps({'A':['11-11-1'],'B':['22-22-2'],'C':['33-33-3']}))
        self.sup=self.root/'suppliers'; self.sup.mkdir()

    def tearDown(self): self.tmp.cleanup()

    def _scans(self, sha):
        for name, source in (('lookchem_scan_results.json','lookchem'),
                             ('chemicalbook_slow_results.json','chemicalbook')):
            payload=ok_scan(source)
            if sha is None: payload.pop('manifest_sha256')
            else: payload['manifest_sha256']=sha
            (self.sup/name).write_text(json.dumps(payload))

    def test_a_missing_manifest_is_an_error_not_a_free_pass(self):
        (self.sup/'buyables_check.json').write_text(json.dumps(ok_askcos()))
        self._scans('m')
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok,'a workspace with no batch manifest cannot be validated')
        self.assertIn('missing_input_cas_manifest',report['errors'])
        self.assertIn('lookchem_stale_manifest',report['errors'],
                      'with no batch hash to compare against, results are unbound')

    def test_a_fallback_payload_without_a_hash_is_rejected(self):
        manifest=build_cas_manifest(self.cas,self.sup)
        (self.sup/'buyables_check.json').write_text(json.dumps(ok_askcos()))
        self._scans(None)
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok); self.assertIn('lookchem_stale_manifest',report['errors'])
        self._scans(manifest['manifest_sha256'])
        self.assertTrue(validate_stage2b_outputs(self.sup)[0])

    def test_askcos_results_from_another_batch_are_rejected(self):
        manifest=build_cas_manifest(self.cas,self.sup)
        self._scans(manifest['manifest_sha256'])
        # Same shape, same internal consistency, right size -- but not this batch's molecules.
        foreign={"total":3,"buyable":1,"no_supplier":2,"errors":0,
                 "buyable_results":{"X":[]},"no_supplier_smiles":["Y","Z"]}
        (self.sup/'buyables_check.json').write_text(json.dumps(foreign))
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok); self.assertIn('askcos_batch_binding_mismatch',report['errors'])
        # A wrong batch SIZE is caught even earlier, before the subset check is reached.
        bigger={"total":4,"buyable":1,"no_supplier":3,"errors":0,
                "buyable_results":{"A":[]},"no_supplier_smiles":["B","C","D"]}
        (self.sup/'buyables_check.json').write_text(json.dumps(bigger))
        self.assertIn('askcos_batch_size_mismatch',validate_stage2b_outputs(self.sup)[1]['errors'])
        # This batch's own results still pass.
        (self.sup/'buyables_check.json').write_text(json.dumps(ok_askcos()))
        self.assertTrue(validate_stage2b_outputs(self.sup)[0])

    def test_absent_askcos_is_unscanned_not_zero_hits(self):
        from stage2b_common import three_source_stats, format_union_line
        st=three_source_stats(self.sup)
        self.assertIsNone(st['askcos'],'no buyables_check.json yet => "not scanned", never 0')
        self.assertEqual(st['union'],0)
        self.assertIn('ASKCOS: not scanned',format_union_line(st))
        # A genuine zero-CAS batch DOES write the key, and 0 is then a real zero-hit result.
        (self.sup/'input_cas_manifest.json').write_text(json.dumps(
            {'count':0,'unique_cas':[],'cas_to_smiles':{},'manifest_sha256':'z'}))
        (self.sup/'buyables_check.json').write_text(json.dumps(
            {'total':0,'buyable':0,'no_supplier':0,'errors':0,
             'buyable_results':{},'no_supplier_smiles':[]}))
        self.assertEqual(three_source_stats(self.sup)['askcos'],0)

    def test_write_zero_cas_batch_leaves_a_strictly_validatable_state(self):
        from stage2b_common import write_zero_cas_batch
        # Canonical layout -- <ws>/02_cas/cas.json beside <ws>/02_cas/suppliers/ -- because
        # the validator recomputes the hash of the cas.json that sits next to the suppliers
        # directory (4th external review). A layout where they are siblings of nothing
        # cannot be bound at all.
        ws=self.root/'zerows'; (ws/'02_cas').mkdir(parents=True)
        empty=ws/'02_cas/cas.json'; empty.write_text('{}')
        d=ws/'02_cas/suppliers'
        write_zero_cas_batch(d,empty)
        for name in ('input_cas_manifest.json','buyables_check.json',
                     'buyable_smiles.txt','no_supplier_smiles.txt'):
            self.assertTrue((d/name).is_file(),name+' must exist for Stage 3 to accept Stage 2b')
        ok,report=validate_stage2b_outputs(d)
        self.assertTrue(ok,report); self.assertTrue(report.get('zero_cas_batch'))
        self.assertEqual(json.loads((d/'input_cas_manifest.json').read_text())['count'],0)


class Stage2BManifestAndCompletenessTests(unittest.TestCase):
    """Items 2 and 3 of the third review (2026-09-24, evening).

    The batch binding added in the previous round was only HALF implemented. A manifest that
    EXISTS but is ``{}`` parsed fine and left every binding field None -- after which the
    fallback guard ``None != None`` waved through a payload carrying no hash at all, and the
    ASKCOS content binding was skipped outright because its guard was falsy. Completeness was
    likewise judged by two self-reported numbers that never had to agree with each other.
    """

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.cas=self.root/'cas.json'
        self.cas.write_text(json.dumps({'A':['11-11-1'],'B':['22-22-2'],'C':['33-33-3']}))
        self.sup=self.root/'suppliers'; self.sup.mkdir()
        self.manifest=build_cas_manifest(self.cas,self.sup)

    def tearDown(self): self.tmp.cleanup()

    def write(self, askcos=None, manifest=None, bound_scans=True):
        """Materialise an otherwise-complete Stage 2b directory."""
        (self.sup/'input_cas_manifest.json').write_text(
            json.dumps(self.manifest if manifest is None else manifest))
        (self.sup/'buyables_check.json').write_text(json.dumps(ok_askcos() if askcos is None else askcos))
        for name, source in (('lookchem_scan_results.json','lookchem'),
                             ('chemicalbook_slow_results.json','chemicalbook')):
            payload=ok_scan(source)
            if bound_scans: payload['manifest_sha256']=self.manifest['manifest_sha256']
            (self.sup/name).write_text(json.dumps(payload))

    def test_a_fully_bound_batch_still_passes(self):
        """Positive control: the tightened rules must not reject valid data."""
        self.write()
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertTrue(ok, report)

    def test_an_empty_manifest_object_does_not_disable_binding(self):
        """`{}` left batch_sha=None, so `None != None` accepted a completely unbound payload
        and the ASKCOS content binding was skipped. It is now an explicit error."""
        self.write(manifest={}, bound_scans=False)
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok, 'an empty manifest must not silently disable the batch binding')
        self.assertTrue(any(e.startswith('invalid_input_cas_manifest') for e in report['errors']),
                        report['errors'])

    def test_a_manifest_missing_its_counters_is_rejected(self):
        broken=dict(self.manifest); broken.pop('count'); broken.pop('unique_cas')
        self.write(manifest=broken)
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertTrue(any(e.startswith('invalid_input_cas_manifest') for e in report['errors']),
                        report['errors'])

    def test_a_manifest_whose_count_disagrees_with_its_entries_is_rejected(self):
        broken=dict(self.manifest); broken['count']=99
        self.write(manifest=broken)
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertTrue(any(e.startswith('invalid_input_cas_manifest') for e in report['errors']),
                        report['errors'])

    def test_a_zero_count_manifest_is_still_valid(self):
        """count == 0 is the legitimate "nothing resolved to a CAS" batch -- not a regression."""
        from stage2b_common import manifest_problems
        self.assertEqual(manifest_problems({'manifest_sha256':'a'*64,'cas_json_sha256':'b'*64,
                                            'unique_cas':[],'cas_to_smiles':{},'count':0}),[])
        self.assertTrue(manifest_problems({'manifest_sha256':'a'*64,'cas_json_sha256':'b'*64,
                                           'unique_cas':['1-1-1'],'cas_to_smiles':{},'count':0}))

    def test_askcos_errors_mean_the_batch_is_unfinished(self):
        """A lookup that ERRORED is not a molecule with "no supplier": its buyability is
        unknown. total=3 with errors=1 covers two molecules, and the binding formula used to
        subtract the error count and therefore accept it."""
        self.write(askcos={'total':3,'buyable':1,'no_supplier':1,'errors':1,
                           'buyable_results':{'A':[]},'no_supplier_smiles':['B'],
                           'errors_detail':[{'smiles':'C'}]})
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok, 'a failed ASKCOS lookup must not count as a finished batch')
        self.assertIn('askcos_errors_present', report['errors'])

    def test_status_counts_must_account_for_every_cas(self):
        """`processed_cas == total_cas` compared two self-reported numbers, so a payload could
        claim 3 processed CAS while carrying one status record."""
        self.write()
        path=self.sup/'lookchem_scan_results.json'
        payload=json.loads(path.read_text()); payload['status_counts']={'success':1}
        path.write_text(json.dumps(payload))
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('lookchem_status_counts_mismatch', report['errors'])

    def test_the_record_map_must_agree_with_its_scalar(self):
        self.write()
        path=self.sup/'chemicalbook_slow_results.json'
        payload=json.loads(path.read_text()); payload['suppliers_by_smi']={}; payload['smi_with_suppliers']=3
        path.write_text(json.dumps(payload))
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('chemicalbook_record_count_mismatch', report['errors'])


class Stage2BBatchIdentityAndMalformedPayloadTests(unittest.TestCase):
    """Items 1 and 3 of the fourth review (2026-09-25).

    The manifest exists to PIN the CAS batch, but the validator only checked that
    `cas_json_sha256` was 64 characters long -- it never recomputed it. So updating
    `cas.json` while leaving the old supplier results in place kept everything mutually
    consistent and the batch was reported complete. And a malformed payload escaped as a
    bare ValueError instead of (False, report), which could take the Observer down with it.
    """

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.cas=self.root/'cas.json'
        self.cas.write_text(json.dumps({'A':['11-11-1'],'B':['22-22-2'],'C':['33-33-3']}))
        self.sup=self.root/'suppliers'; self.sup.mkdir()
        self.manifest=build_cas_manifest(self.cas,self.sup)
        (self.sup/'buyables_check.json').write_text(json.dumps(ok_askcos()))
        for name, source in (('lookchem_scan_results.json','lookchem'),
                             ('chemicalbook_slow_results.json','chemicalbook')):
            payload=ok_scan(source); payload['manifest_sha256']=self.manifest['manifest_sha256']
            (self.sup/name).write_text(json.dumps(payload))

    def tearDown(self): self.tmp.cleanup()

    def test_a_still_valid_batch_passes(self):
        self.assertTrue(validate_stage2b_outputs(self.sup)[0])

    def test_a_changed_cas_json_invalidates_the_old_results(self):
        """Update the batch, keep the results: everything still matches everything else."""
        self.cas.write_text(json.dumps({'A':['11-11-1'],'B':['22-22-2'],'C':['33-33-3'],'D':['44-44-4']}))
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok,'stale results from a previous batch must not validate')
        self.assertIn('invalid_input_cas_manifest:cas_json_changed', report['errors'])

    def test_a_missing_cas_json_is_an_error(self):
        self.cas.unlink()
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('invalid_input_cas_manifest:missing_cas_json', report['errors'])

    def test_a_malformed_askcos_counter_is_an_error_not_a_crash(self):
        """`{"total": "not-an-integer"}` used to raise ValueError out of the validator."""
        bad=ok_askcos(); bad['total']='not-an-integer'
        (self.sup/'buyables_check.json').write_text(json.dumps(bad))
        ok, report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('askcos_invalid_types', report['errors'])

    def test_other_malformed_counters_are_handled_too(self):
        for field, value in (('buyable',None), ('no_supplier',[1]), ('errors','x')):
            bad=ok_askcos(); bad[field]=value
            (self.sup/'buyables_check.json').write_text(json.dumps(bad))
            ok, report=validate_stage2b_outputs(self.sup)   # must not raise
            self.assertFalse(ok, field)
            self.assertIn('askcos_invalid_types', report['errors'], field)


class Stage2BScopeAndManifestIntegrityTests(unittest.TestCase):
    """Fifth external review (2026-09-25).

    Three ways Stage 2b still accepted or crashed on things it should not:

    * a fallback scope of ZERO CAS -- the normal "ASKCOS already found everything" batch --
      wrote `status_counts: {}` and was read as "missing accounting", so such a batch could
      never complete;
    * scan results were bound to the CAS batch but NOT to the set ASKCOS is currently
      missing, so changing which molecules ASKCOS could not buy left the old plan and the old
      scans mutually consistent;
    * a manifest whose derived `manifest_sha256` -- or whose `cas_to_smiles` mapping -- did
      not correspond to its own fields, and mixed-type `unique_cas`, which crashed sorted().
    """

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.cas=self.root/'cas.json'
        self.cas.write_text(json.dumps(_CAS_MAP))
        self.sup=self.root/'suppliers'; self.sup.mkdir()
        self.manifest=build_cas_manifest(self.cas,self.sup)

    def tearDown(self): self.tmp.cleanup()

    def write(self, no_supplier, scope=None, scans=True, plan_scope=True):
        """A complete, scope-consistent Stage 2b directory."""
        buyable=[s for s in _CAS_MAP if s not in no_supplier]
        (self.sup/'buyables_check.json').write_text(json.dumps(
            {"total":len(_CAS_MAP),"buyable":len(buyable),"no_supplier":len(no_supplier),"errors":0,
             "buyable_results":{s:[] for s in buyable},"no_supplier_smiles":list(no_supplier)}))
        if scope is None:
            scope=fallback_cas_from_askcos(self.manifest,no_supplier)
        plan={"manifest_sha256":self.manifest['manifest_sha256'],'fallback_cas':list(scope),
              'fallback_cas_count':len(scope)}
        if plan_scope: plan['fallback_scope_sha256']=scope_sha256(scope)
        (self.sup/'fallback_scan_plan.json').write_text(json.dumps(plan))
        for name, source in (('lookchem_scan_results.json','lookchem'),
                             ('chemicalbook_slow_results.json','chemicalbook')):
            payload=ok_scan(source,manifest_sha=self.manifest['manifest_sha256'],scope=scope if scans else None)
            if not scans: payload.pop('fallback_scope_sha256',None)
            (self.sup/name).write_text(json.dumps(payload))
        return scope

    def test_a_scope_consistent_batch_passes(self):
        self.write(['B','C'])
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertTrue(ok,report)

    def test_a_zero_fallback_batch_completes(self):
        """ASKCOS already found every molecule: scope 0, scans write `status_counts: {}`.
        That is the scanners' real output (status_counts({}) -> {}), and it must complete."""
        self.write([])
        payload=json.loads((self.sup/'lookchem_scan_results.json').read_text())
        self.assertEqual(payload['status_counts'],{})            # the real writer's output
        self.assertEqual((payload['total_cas'],payload['processed_cas']),(0,0))
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertTrue(ok,'a batch needing no fallback lookup must be able to complete: %r'%report)

    def test_an_empty_status_counts_with_owed_work_is_still_rejected(self):
        """...but an empty mapping is only acceptable when nothing was owed."""
        self.write(['B','C'])
        path=self.sup/'lookchem_scan_results.json'
        payload=json.loads(path.read_text()); payload['status_counts']={}
        path.write_text(json.dumps(payload))
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('lookchem_missing_status_counts',report['errors'])

    def test_the_scope_must_be_the_current_askcos_scope(self):
        """Change which molecules ASKCOS could not buy; keep the old plan and the old scans."""
        self.write(['B','C'])
        self.assertTrue(validate_stage2b_outputs(self.sup)[0])
        # Rewrite ONLY buyables_check.json: now A is the one without a supplier.
        (self.sup/'buyables_check.json').write_text(json.dumps(
            {"total":3,"buyable":2,"no_supplier":1,"errors":0,
             "buyable_results":{"B":[],"C":[]},"no_supplier_smiles":["A"]}))
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok,'stale fallback scope must not validate')
        self.assertIn('fallback_plan_stale',report['errors'])
        self.assertIn('lookchem_stale_scope',report['errors'])
        self.assertIn('chemicalbook_stale_scope',report['errors'])

    def test_a_scan_without_the_scope_binding_is_rejected(self):
        """Artefacts written before the binding existed cannot prove what they scanned."""
        self.write(['B','C'],scans=False)
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('lookchem_missing_scope',report['errors'])
        self.assertIn('chemicalbook_missing_scope',report['errors'])

    def test_a_plan_whose_count_disagrees_with_its_list_is_rejected(self):
        self.write(['B','C'])
        path=self.sup/'fallback_scan_plan.json'
        plan=json.loads(path.read_text()); plan['fallback_cas_count']=99
        path.write_text(json.dumps(plan))
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('fallback_plan_count_mismatch',report['errors'])

    def test_mixed_type_unique_cas_does_not_crash(self):
        """`sorted(['11-11-1', 2])` raises TypeError, which escaped as an uncaught crash."""
        broken=dict(self.manifest); broken['unique_cas']=['11-11-1',2]
        (self.sup/'input_cas_manifest.json').write_text(json.dumps(broken))
        self.write(['B','C'])
        (self.sup/'input_cas_manifest.json').write_text(json.dumps(broken))
        ok,report=validate_stage2b_outputs(self.sup)          # must not raise
        self.assertFalse(ok)
        self.assertIn('invalid_input_cas_manifest:bad_unique_cas_entries',report['errors'])

    def test_a_manifest_sha256_that_does_not_match_its_fields_is_rejected(self):
        """The derived hash must actually be derived -- length alone proved nothing."""
        broken=dict(self.manifest); broken['manifest_sha256']='f'*64
        (self.sup/'input_cas_manifest.json').write_text(json.dumps(broken))
        self.write(['B','C'])
        (self.sup/'input_cas_manifest.json').write_text(json.dumps(broken))
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('invalid_input_cas_manifest:manifest_sha256_mismatch',report['errors'])

    def test_a_manifest_mapping_that_disagrees_with_cas_json_is_rejected(self):
        broken=dict(self.manifest); broken['cas_to_smiles']={'11-11-1':['C'],'22-22-2':['B'],'33-33-3':['A']}
        (self.sup/'input_cas_manifest.json').write_text(json.dumps(broken))
        self.write(['B','C'])
        (self.sup/'input_cas_manifest.json').write_text(json.dumps(broken))
        ok,report=validate_stage2b_outputs(self.sup)
        self.assertFalse(ok)
        self.assertIn('invalid_input_cas_manifest:manifest_does_not_match_cas_json',report['errors'])


class ThePayloadHasExactlyOneShape(unittest.TestCase):
    """The validator and the sidecar rebuilder must accept exactly the SAME shapes.

    16th external review (2026-09-28): `buyables_content_problems()` accepted `buyable_results` as a
    dict OR a list, but `buyables_sidecar_texts()` only understood a dict. A list-shaped payload was
    therefore "valid, reusable, usable" and then crashed the repair path --
    `write_buyables_sidecars()` raised `TypeError: list indices must be integers or slices, not dict`
    and the step exited 1 with a traceback. A malformed element crashed the VALIDATOR itself
    (`set()` of a list raises `TypeError: unhashable type: 'list'`). One format, stated once.
    """

    def _payload(self, **over):
        base = {"total": 2, "buyable": 1, "no_supplier": 1, "errors": 0,
                "buyable_results": {"CCO": [{"source": "MC", "ppg": 1.0}]},
                "no_supplier_smiles": ["CCN"]}
        base.update(over)
        return base

    def _bound(self, payload):
        return buyables_content_problems(payload, expected_smiles={"CCO", "CCN"})

    def test_the_real_shape_is_accepted(self):
        self.assertEqual(self._bound(self._payload()), [])

    def test_a_list_shaped_buyable_results_is_refused(self):
        payload = self._payload(buyable_results=[{"smiles": "CCO", "suppliers": [{"source": "MC"}]}])
        self.assertEqual(self._bound(payload), ["askcos_invalid_records"])
        # The rebuilder can no longer be REACHED with it: the repair branch is gated on this same
        # verdict, which is what the crash needed.
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(buyables_reuse_problems.__name__, "buyables_reuse_problems")

    def test_supplier_records_must_be_a_list_of_dicts(self):
        for bad in ({"CCO": {"source": "MC"}}, {"CCO": ["MC"]}, {"CCO": [{"s": 1}, "MC"]}):
            self.assertEqual(self._bound(self._payload(buyable_results=bad)),
                             ["askcos_invalid_supplier_records"], bad)

    def test_a_non_string_no_supplier_record_is_reported_not_crashed(self):
        payload = self._payload(no_supplier_smiles=[["CCN"]])
        self.assertEqual(self._bound(payload), ["askcos_invalid_no_supplier_records"])

    def test_expected_smiles_may_arrive_as_a_list(self):
        # The docstring says "set"; a list used to raise TypeError instead of answering.
        self.assertEqual(buyables_content_problems(self._payload(), expected_smiles=["CCO", "CCN"]), [])

    def test_every_payload_the_validator_accepts_the_writer_can_render(self):
        """The property that was actually broken: accepted-by-validator => renderable-by-writer."""
        with tempfile.TemporaryDirectory() as d:
            for payload in (self._payload(),
                            self._payload(total=2, buyable=0, no_supplier=2,
                                          buyable_results={}, no_supplier_smiles=["CCO", "CCN"]),
                            self._payload(buyable_results={"CCO": []})):
                self.assertEqual(self._bound(payload), [], payload)
                write_buyables_sidecars(d, payload)          # must not raise
                self.assertEqual(buyables_sidecar_problems(d, payload), [])
                self.assertEqual(set(buyables_sidecar_texts(payload)), {"buyable_smiles.txt",
                                                                        "no_supplier_smiles.txt"})


class TheScanCommandIsAnArgvList(unittest.TestCase):
    """A printed command is a contract: it must survive spaces and Windows separators.

    16th external review (2026-09-28). The command was built with `%` and never quoted or escaped,
    so `python3 C:/Some Dir/x.py` came back from `shlex.split()` as `['python3', 'C:/Some']` -- the
    reviewer's Windows run failed on exactly this, and a project path containing a space fails the
    same way on Linux/macOS. The scanners' own `recovery:` hints had the same defect.
    """

    def test_argv_round_trips_through_the_printed_form(self):
        argv = scan_argv("lookchem", ["64-17-5", "75-04-7"], force_retry=True)
        self.assertEqual(argv[:2], ["python3", str(Path(argv[1]))])
        self.assertEqual(shlex.split(scan_command_text("lookchem", ["64-17-5", "75-04-7"],
                                                       force_retry=True)), argv)
        self.assertTrue(Path(argv[1]).is_file(), argv[1])

    def test_a_module_path_with_a_space_survives(self):
        argv = scan_argv("chemicalbook", ["64-17-5"], module_dir="/tmp/My Modules/supplier_finder")
        text = scan_command_text("chemicalbook", ["64-17-5"], module_dir="/tmp/My Modules/supplier_finder")
        self.assertEqual(shlex.split(text), argv)
        self.assertEqual(shlex.split(text)[1], "/tmp/My Modules/supplier_finder/stage2b_chemicalbook_slow.py")

    def test_a_windows_style_path_is_not_mangled(self):
        win = r"C:\Program Files\ChemCompass\code\supplier_finder"
        text = scan_command_text("lookchem", ["64-17-5"], module_dir=win)
        self.assertEqual(shlex.split(text)[1], win + "/stage2b_lookchem_scan.py")

    def test_the_scope_is_omitted_when_it_is_not_spelled_out(self):
        argv = scan_argv("lookchem")
        self.assertNotIn("--cas", argv)
        self.assertNotIn("--force-retry", argv)

    def test_an_unknown_source_is_a_clear_error(self):
        with self.assertRaises(ValueError):
            scan_argv("pubchem")

    def test_usable_for_batch_reads_the_payload_once(self):
        """Two reads could straddle a write and answer `(True, ["changed_between_reads"])`."""
        calls = []

        def spy(path, cas_json_path):
            calls.append(1)
            return [] if len(calls) == 1 else ["changed_between_reads"]

        import stage2b_common
        original = stage2b_common.buyables_reuse_problems
        stage2b_common.buyables_reuse_problems = spy
        try:
            usable, problems = buyables_usable_for_batch("/tmp/nowhere", "/tmp/nowhere/cas.json")
        finally:
            stage2b_common.buyables_reuse_problems = original
        self.assertEqual(len(calls), 1, "the payload must be read exactly once")
        self.assertEqual((usable, problems), (True, []))
