#!/usr/bin/env python3
import json, tempfile, unittest
from pathlib import Path
from stage5_conditions import build_stage5_manifest, pending_records, run_stage5, validate_stage5_output

def write(p,x):
 p.parent.mkdir(parents=True,exist_ok=True); p.write_text(json.dumps(x))
def route(target='TARGET',steps=1):
 return {'route_id':'route_01','target_smiles':target,'n_steps':steps,'steps':[{'step_id':'step_%d'%(i+1),'reaction_smiles':'A%d>>%s'%(i,target),'reactants':['A%d'%i],'products':[target]} for i in range(steps)]}
def conditioned(x):
 for s in x['steps']:
  s['condition_information']={'conditions_extracted':True,'condition_status':'predicted_by_askcos_context_recommender','reaction_smiles':s['reaction_smiles'],'recommendations':[{'temperature_c':25.0,'score':0.2}]}
 return x
class Stage5ContractTests(unittest.TestCase):
 def setUp(self):
  self.t=tempfile.TemporaryDirectory(); self.root=Path(self.t.name); self.routes=self.root/'04_routes'; self.flat=self.root/'05_routes_with_conditions/flat'
  self.src=self.routes/'mol_hash'/'route_01_standardized_route.json'; write(self.src,route())
 def tearDown(self): self.t.cleanup()
 def name(self): return 'mol_hash__route_01_standardized_route.json'
 def test_requires_manifest_bound_conditioned_copy_and_backup(self):
  manifest=build_stage5_manifest(self.routes,self.root/'05_routes_with_conditions')
  p=self.flat/self.name(); d=conditioned(route()); d['source_file']='mol_hash/route_01_standardized_route.json'; d['stage5_manifest_sha256']=manifest['manifest_sha256']; write(p,d); write(p.with_name(p.name+'.bak'),route())
  self.assertTrue(validate_stage5_output(self.routes,self.root/'05_routes_with_conditions')[0])
 def test_output_directory_or_bak_alone_is_not_completion(self):
  build_stage5_manifest(self.routes,self.root/'05_routes_with_conditions')
  self.flat.mkdir(parents=True); (self.flat/(self.name()+'.bak')).write_text('{}')
  ok,r=validate_stage5_output(self.routes,self.root/'05_routes_with_conditions'); self.assertFalse(ok); self.assertIn('TARGET',r['failed'])
 def test_rejects_partial_step_conditioning(self):
  src=self.routes/'mol_hash'/'route_01_standardized_route.json'; write(src,route(steps=2)); build_stage5_manifest(self.routes,self.root/'05_routes_with_conditions')
  p=self.flat/self.name(); data=route(steps=2); data['steps'][0]=conditioned({'steps':[data['steps'][0]]})['steps'][0]; write(p,data); write(p.with_name(p.name+'.bak'),route(steps=2))
  self.assertFalse(validate_stage5_output(self.routes,self.root/'05_routes_with_conditions')[0])
 def test_rejects_source_or_manifest_mismatch(self):
  manifest=build_stage5_manifest(self.routes,self.root/'05_routes_with_conditions'); p=self.flat/self.name(); d=conditioned(route()); d['source_file']='wrong'; d['stage5_manifest_sha256']=manifest['manifest_sha256']; write(p,d); write(p.with_name(p.name+'.bak'),route())
  self.assertFalse(validate_stage5_output(self.routes,self.root/'05_routes_with_conditions')[0])
 def test_pending_records_retries_invalid_existing_conditioned_output(self):
  manifest=build_stage5_manifest(self.routes,self.root/'05_routes_with_conditions')
  p=self.flat/self.name(); d=conditioned(route()); d['source_file']='wrong'; d['stage5_manifest_sha256']=manifest['manifest_sha256']; write(p,d); write(p.with_name(p.name+'.bak'),route())
  self.assertEqual([x['target_smiles'] for x in pending_records(self.routes,self.root/'05_routes_with_conditions',manifest)],['TARGET'])


 def test_zero_routes_run_completes_with_explicit_done_state(self):
  from stage5_conditions import run_stage5
  empty=self.root/'empty_run'; empty.mkdir(); out=self.root/'05_empty_run'
  ok,report=run_stage5(empty,out,lock_root=self.root/'.locks'); self.assertTrue(ok); self.assertEqual(report['input_count'],0)

 def test_validator_does_not_create_empty_manifest(self):
  empty=self.root/'empty_validate'; empty.mkdir(); out=self.root/'05_empty_validate'
  ok,report=validate_stage5_output(empty,out); self.assertFalse(ok); self.assertFalse((out/'input_manifest.json').exists())
  # A validator is read-only: it must not even create the output DIRECTORY.
  # Regression: a bare `chemcompass.py status` on a fresh workspace used to
  # create 05_routes_with_conditions/ out of nothing via build_stage5_manifest's
  # unguarded mkdir.
  self.assertFalse(out.exists())

 def test_empty_stage4_routes_require_explicit_done_state(self):
  empty=self.root/'empty'; empty.mkdir(); out=self.root/'05_empty'; build_stage5_manifest(empty,out)
  self.assertFalse(validate_stage5_output(empty,out)[0])
  manifest=json.loads((out/'input_manifest.json').read_text()); write(out/'run_state.json',{'status':'done','manifest_sha256':manifest['manifest_sha256']})
  self.assertTrue(validate_stage5_output(empty,out)[0])

 def test_zero_recommendations_are_recorded_but_complete(self):
  manifest=build_stage5_manifest(self.routes,self.root/'05_routes_with_conditions'); p=self.flat/self.name(); d=conditioned(route()); d['source_file']='mol_hash/route_01_standardized_route.json'; d['stage5_manifest_sha256']=manifest['manifest_sha256']; d['steps'][0]['condition_information']['recommendations']=[]; write(p,d); write(p.with_name(p.name+'.bak'),route())
  ok,report=validate_stage5_output(self.routes,self.root/'05_routes_with_conditions'); self.assertTrue(ok); self.assertEqual(report['zero_recommendation_routes'],1)

 def test_recommender_does_not_inherit_the_web_app_import_path(self):
  import os
  import sys
  from unittest.mock import patch

  import stage5_conditions

  # Preserve the same byte format as Stage 4's atomic JSON writer.
  self.src.write_text(json.dumps(route(), ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
  web = self.root / "web_backend"
  (web / "app").mkdir(parents=True)
  (web / "app/__init__.py").write_text("", encoding="utf-8")

  recommender = self.root / "context_recommender"
  (recommender / "app/v2").mkdir(parents=True)
  (recommender / "app/v2/__init__.py").write_text('SOURCE = "askcos"\n', encoding="utf-8")
  script = recommender / "batch_add_conditions.py"
  script.write_text(
      """import argparse
import json
import os
from pathlib import Path

from app.v2 import SOURCE

assert SOURCE == "askcos"
assert os.environ["TEST_RECOMMENDER_SETTING"] == "preserved"
parser = argparse.ArgumentParser()
parser.add_argument("--input-dir", type=Path, required=True)
parser.add_argument("-n")
args = parser.parse_args()
for path in args.input_dir.glob("*.json"):
    raw = path.read_bytes()
    path.with_name(path.name + ".bak").write_bytes(raw)
    route = json.loads(raw)
    for step in route["steps"]:
        step["condition_information"] = {
            "conditions_extracted": True,
            "condition_status": "predicted_by_askcos_context_recommender",
            "reaction_smiles": step["reaction_smiles"],
            "recommendations": [],
        }
    path.write_text(json.dumps(route))
""",
      encoding="utf-8",
  )
  log = self.root / "context.log"
  with (
      patch.dict(os.environ, {"PYTHONPATH": str(web), "TEST_RECOMMENDER_SETTING": "preserved"}),
      patch.object(stage5_conditions, "CONDA_PYTHON", sys.executable),
      patch.object(stage5_conditions, "CONTEXT_SCRIPT", script),
  ):
   ok, report = run_stage5(self.routes, self.flat.parent, log_path=log)
   self.assertEqual(os.environ["PYTHONPATH"], str(web))
  self.assertTrue(ok, log.read_text())
  self.assertEqual(report["valid_count"], 1)

 def test_manifest_rejects_changed_stage4_source(self):
  build_stage5_manifest(self.routes,self.root/'05_routes_with_conditions'); write(self.src,route(target='CHANGED'))
  with self.assertRaises(ValueError): build_stage5_manifest(self.routes,self.root/'05_routes_with_conditions')
if __name__=='__main__': unittest.main(verbosity=2)


class EmptyBatchShortCircuit(unittest.TestCase):
 """10th external review (2026-09-27).

 Stage 5 is where the empty-manifest pattern came from, but it too returned True without asking
 its own validator. Stage 7 showed why that is dangerous: a short circuit that certifies itself
 made `run` succeed while `validate` refused the same state (a stale route file in a host
 directory was invisible to the runner and counted as a candidate downstream).
 """

 def setUp(self):
  self.t=tempfile.TemporaryDirectory(); self.root=Path(self.t.name)
  self.routes=self.root/'04_routes'; self.routes.mkdir()
  self.out=self.root/'05_routes_with_conditions'

 def tearDown(self): self.t.cleanup()

 def test_zero_routes_is_a_finalized_complete_state(self):
  ok,report=run_stage5(self.routes,self.out,self.root/'.locks')
  self.assertTrue(ok,report); self.assertTrue(validate_stage5_output(self.routes,self.out)[0])
  self.assertEqual(json.loads((self.out/'run_state.json').read_text())['status'],'done')

 def test_the_empty_batch_verdict_comes_from_the_validator(self):
  import unittest.mock as mock
  import stage5_conditions
  with mock.patch.object(stage5_conditions,'validate_stage5_output',
                         return_value=(False,{'errors':['synthetic_refusal']})):
   ok,report=run_stage5(self.routes,self.out,self.root/'.locks')
  self.assertFalse(ok,'the runner must obey its validator, not its own short circuit')
  self.assertEqual(json.loads((self.out/'run_state.json').read_text())['status'],'failed')
  self.assertEqual(json.loads((self.out/'validation.json').read_text())['errors'],['synthetic_refusal'])
