#!/usr/bin/env python3
import json,shutil,sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parent))
from stage6_format import validate_stage6_output,pending_records,run_stage6
class T(unittest.TestCase):
 def setUp(self):
  self.root=Path(tempfile.mkdtemp());self.src=self.root/'05/flat';self.src.mkdir(parents=True);self.out=self.root/'06';self.n='m__route_01_standardized_route.json';self.route=self.src/self.n
  self.route.write_text(json.dumps({'route_id':'r','target_smiles':'CCO','source_file':'safe/r.json','stage5_manifest_sha256':'h','steps':[{'step_id':'s','reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'condition_information':{'conditions_extracted':True,'condition_status':'predicted_by_askcos_context_recommender','reaction_smiles':'CC>>CCO','recommendations':[]}}]}))
 def tearDown(self):shutil.rmtree(str(self.root))
 def test_dir_alone_fails(self):self.out.mkdir();(self.out/'m__route_01_step1_chemrstrategist.json').write_text('{}');self.assertFalse(validate_stage6_output(self.src,self.out)[0])
 def test_zero_recs_is_valid(self):
  self.assertTrue(run_stage6(self.src,self.out,self.root/'.locks')[0]);ok,r=validate_stage6_output(self.src,self.out);self.assertTrue(ok);self.assertEqual(r['zero_recommendation_payloads'],1)
 def test_change_blocks_reuse(self):
  self.assertTrue(run_stage6(self.src,self.out,self.root/'.locks')[0]);d=json.loads(self.route.read_text());d['target_smiles']='CCC';self.route.write_text(json.dumps(d));self.assertFalse(validate_stage6_output(self.src,self.out)[0])
 def test_bad_existing_retried(self):
  self.assertTrue(run_stage6(self.src,self.out,self.root/'.locks')[0]);p=self.out/'m__route_01_step1_chemrstrategist.json';d=json.loads(p.read_text());d['source_file']='bad';p.write_text(json.dumps(d));self.assertEqual(len(pending_records(self.src,self.out)),1)
 def test_validate_no_side_effect(self):
  e=self.root/'empty';e.mkdir();o=self.root/'o';self.assertFalse(validate_stage6_output(e,o)[0]);self.assertFalse((o/'input_manifest.json').exists())
class EmptyBatch(unittest.TestCase):
 def test_the_empty_batch_verdict_comes_from_the_validator(self):
  # 10th external review: a short circuit that returns True without calling the validator is how
  # Stage 7 got certified while its own validator refused the same state. The verdict here must
  # come from validate_stage6_output(), so a check added there can never be bypassed.
  import unittest.mock as mock
  import stage6_format
  root=Path(tempfile.mkdtemp());src=root/'05';src.mkdir();out=root/'06'
  try:
   with mock.patch.object(stage6_format,'validate_stage6_output',
                          return_value=(False,{'errors':['synthetic_refusal']})):
    ok,r=run_stage6(src,out,root/'.locks')
   self.assertFalse(ok,'the runner must obey its validator, not its own short circuit')
   self.assertEqual(json.loads((out/'run_state.json').read_text())['status'],'failed')
   self.assertEqual(json.loads((out/'validation.json').read_text())['errors'],['synthetic_refusal'])
  finally:shutil.rmtree(str(root))
 def test_zero_routes_is_a_finalized_complete_state(self):
  # Regression (9th external review, 2026-09-27): the runner wrote 'running', validated, then
  # wrote 'failed' -- and an empty manifest can never satisfy a validator that requires 'done',
  # so EVERY retry failed too (the empty-batch interlock). Zero routes is a legal outcome
  # (every molecule already buyable, or Stage 4 extracted nothing).
  root=Path(tempfile.mkdtemp());src=root/'05/flat';src.mkdir(parents=True);out=root/'06'
  try:
   self.assertTrue(run_stage6(src,out,root/'.locks')[0]);self.assertTrue(run_stage6(src,out,root/'.locks')[0])
   ok,r=validate_stage6_output(src,out);self.assertTrue(ok,r)
   self.assertTrue((out/'validation.json').is_file());self.assertEqual(json.loads((out/'run_state.json').read_text())['status'],'done')
  finally:shutil.rmtree(str(root))

if __name__=='__main__':unittest.main(verbosity=2)
