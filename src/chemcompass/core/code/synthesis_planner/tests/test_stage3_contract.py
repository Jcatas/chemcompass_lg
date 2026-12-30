#!/usr/bin/env python3
import json, tempfile, unittest
from pathlib import Path
from stage3_askcos import validate_stage3_output, result_filename, build_retry_plan, build_input_manifest, write_atomic_result
class Stage3ContractTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name); self.input=self.root/'no_cas.txt'; self.input.write_text('A\nB\n'); self.out=self.root/'out'; (self.out/'askcos_results').mkdir(parents=True)
 def tearDown(self): self.tmp.cleanup()
 def write(self,smi,status='success',paths=True):
  d={'target_smiles':smi,'status':status,'pathways':[[{'target':'x'}]] if paths else [],'uuid2smiles':{'x':smi}}
  (self.out/'askcos_results'/result_filename(smi)).write_text(json.dumps(d))
 def test_all_inputs_need_distinct_valid_result(self):
  self.write('A'); self.write('B'); ok,r=validate_stage3_output(self.input,self.out); self.assertTrue(ok,r)
 def test_missing_or_malformed_result_blocks_completion(self):
  self.write('A'); ok,r=validate_stage3_output(self.input,self.out); self.assertFalse(ok); self.assertIn('missing_results',r['errors'])
  (self.out/'askcos_results'/result_filename('B')).write_text(json.dumps({'target_smiles':'B','status':'success','pathways':[]})); ok,r=validate_stage3_output(self.input,self.out); self.assertFalse(ok); self.assertIn('invalid_results',r['errors'])
 def test_failed_results_get_subset_retry_plan(self):
  self.write('A'); self.write('B',status='failed'); ok,r=validate_stage3_output(self.input,self.out); self.assertFalse(ok); self.assertIn('failed_results',r['errors']); self.assertEqual(build_retry_plan(self.input,self.out,r)['smiles'],['B'])
 def test_zero_pathways_with_empty_uuid_map_is_a_valid_completed_no_route(self):
  self.write('A',paths=False); self.write('B',paths=False); ok,r=validate_stage3_output(self.input,self.out); self.assertTrue(ok,r)

 def test_retry_plan_excludes_already_valid_outputs(self):
  self.write('A'); ok,r=validate_stage3_output(self.input,self.out); self.assertFalse(ok)
  self.assertEqual(build_retry_plan(self.input,self.out,r)['smiles'],['B'])

 def test_manifest_is_input_hash_bound_and_atomic_result_is_visible_complete(self):
  manifest=build_input_manifest(self.input,self.out); self.assertEqual(manifest['count'],2)
  out=self.out/'askcos_results'/result_filename('A'); write_atomic_result(out,{'target_smiles':'A','status':'success','pathways':[],'uuid2smiles':{}}); self.assertTrue(out.is_file()); self.assertFalse(any(out.parent.glob('*.tmp')))
  self.input.write_text('A\nC\n')
  with self.assertRaises(ValueError): build_input_manifest(self.input,self.out)

 def test_missing_input_txt_can_never_report_complete(self):
  # A missing strict no-CAS input must be an explicit error, never an empty input set
  # (an empty set would leave `errors` empty and wrongly validate as complete).
  self.input.unlink()
  ok,r=validate_stage3_output(self.input,self.out); self.assertFalse(ok)
  self.assertEqual(r['errors'],['missing_input_txt'])

 def test_fresh_workspace_without_results_dir_yields_full_retry_plan(self):
  # Regression (found by the 100-molecule end-to-end smoke test, 2026-09-23): an absent
  # 03_askcos_raw/askcos_results used to return False carrying empty missing/invalid/failed
  # lists. build_retry_plan() therefore produced count=0 and the orchestrator bailed out with
  # "incomplete output without a retryable subset", so Stage 3 could never start at all on a
  # clean clone. Every input must instead be reported as retryable.
  import shutil as _sh; _sh.rmtree(self.out/'askcos_results')
  ok,r=validate_stage3_output(self.input,self.out); self.assertFalse(ok)
  self.assertIn('missing_results_dir',r['errors']); self.assertEqual(r['missing'],['A','B'])
  self.assertEqual(build_retry_plan(self.input,self.out,r)['count'],2)

 def test_legacy_string_entries_in_failed_records_do_not_crash_validation(self):
  # Regression: askcos_parallel.py rebuilt `existing_failed` as a SET of SMILES strings and
  # merged it with dict records, so a resumed run wrote failed_records.json containing a mix
  # of str and dict. The next validation called .get('smiles') on the strings and died with
  # AttributeError: 'str' object has no attribute 'get' -- a crash, not a validation error.
  self.write('A')
  (self.out/'failed_records.json').write_text(json.dumps({'failed':['B',{'smiles':'C','worker':0,'error':'boom'}]}))
  try:
   ok,r=validate_stage3_output(self.input,self.out)
  except AttributeError as exc:
   self.fail('validation crashed on legacy string entries: %r' % exc)
  self.assertFalse(ok)
  self.assertEqual(build_retry_plan(self.input,self.out,r)['smiles'],['B'])

 def test_failed_record_normaliser_keeps_entries_homogeneous(self):
  # The writer must never emit bare strings again.
  from askcos_parallel import _norm_failed
  self.assertEqual(_norm_failed('B'),{'smiles':'B','worker':None,'error':'legacy string entry'})
  self.assertEqual(_norm_failed({'smiles':'C','worker':1}),{'smiles':'C','worker':1})
  self.assertIsNone(_norm_failed('')); self.assertIsNone(_norm_failed(None)); self.assertIsNone(_norm_failed({'nope':1}))

 def test_a_successful_retry_overrides_a_stale_failure_record(self):
  # Reported by the Web team (2026-11-12): "failure record outranks the new result" -- after a retry
  # succeeded the molecule could never clear, so ONE transient service hiccup pinned the
  # step forever. A valid result on disk is the authority; the record is a note about a
  # failure that a later run has already answered.
  self.write('A'); self.write('B')
  (self.out/'failed_records.json').write_text(json.dumps({'failed':[{'smiles':'B','worker':0,'error':'transient 502'}]}))
  ok,r=validate_stage3_output(self.input,self.out)
  self.assertTrue(ok,r)
  self.assertEqual(r['valid_count'],2)
  self.assertEqual(r['failed'],[])
  self.assertEqual(build_retry_plan(self.input,self.out,r)['count'],0)

 def test_a_record_without_a_result_stays_a_retryable_failure(self):
  # The other side of the same rule: with no result on disk, the record is the only evidence
  # there is, so it must still be a retryable FAILURE (not "missing", which would lose the cause).
  self.write('A')
  (self.out/'failed_records.json').write_text(json.dumps({'failed':[{'smiles':'B','worker':0,'error':'boom'}]}))
  ok,r=validate_stage3_output(self.input,self.out)
  self.assertFalse(ok)
  self.assertIn('B',r['failed']); self.assertNotIn('B',r['missing'])
  self.assertEqual(build_retry_plan(self.input,self.out,r)['smiles'],['B'])

 def test_an_invalid_result_is_still_invalid_even_with_a_record(self):
  self.write('A'); self.write('B',paths=False)
  (self.out/'askcos_results'/result_filename('B')).write_text(json.dumps({'target_smiles':'B','status':'failed','error':'x','pathways':[],'uuid2smiles':{}}))
  (self.out/'failed_records.json').write_text(json.dumps({'failed':[{'smiles':'B','worker':0,'error':'x'}]}))
  ok,r=validate_stage3_output(self.input,self.out)
  self.assertFalse(ok); self.assertIn('B',r['failed'])

 def test_the_record_of_a_molecule_that_now_succeeds_is_pruned(self):
  # The writer's half: Stage 5/6 delete the whole file when nothing fails; Stage 3 never
  # pruned, so the file kept answering for molecules it no longer described.
  from stage3_askcos import prune_failed_records
  existing=[{'smiles':'B','worker':0,'error':'transient'},{'smiles':'C','worker':1,'error':'boom'}]
  self.assertEqual([f['smiles'] for f in prune_failed_records(existing,{'B'})],['C'])
  self.assertEqual(prune_failed_records(existing,set()),existing)
  self.assertEqual(prune_failed_records(existing,{'B','C'}),[])

 def test_the_writer_prunes_and_deletes_and_empty_file(self):
  # The writer's half is a SCRIPT, so bind it at the source: a validator that tolerates a
  # stale record is not enough -- the record must stop existing (Stage 5/6's rule).
  src=(Path(__file__).parent.parent/'askcos_parallel.py').read_text(encoding='utf-8')
  self.assertIn('prune_failed_records(list(existing_failed.values()),promoted)',src)
  self.assertIn('promoted.add(smi)',src)
  self.assertIn("(out/'failed_records.json').unlink()",src)

if __name__=='__main__': unittest.main(verbosity=2)
