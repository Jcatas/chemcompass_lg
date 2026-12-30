#!/usr/bin/env python3
import json, tempfile, unittest
from pathlib import Path
from stage3_askcos import result_filename
from stage4_routes import (
    build_stage4_manifest, extract_stage4, run_stage4, validate_stage4_output, molecule_dir_name,
)

class Stage4ContractTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
  self.raw=self.root/'03_askcos_raw'/'askcos_results'; self.raw.mkdir(parents=True)
  self.out=self.root/'04_routes'
 def tearDown(self): self.tmp.cleanup()
 def raw_result(self,target,pathways,uuid2smiles):
  p=self.raw/result_filename(target)
  p.write_text(json.dumps({'target_smiles':target,'status':'success','pathways':pathways,'uuid2smiles':uuid2smiles}))
 def test_empty_stage3_source_cannot_complete_stage4(self):
  self.out.mkdir(parents=True)
  ok,report=validate_stage4_output(self.raw,self.out)
  self.assertFalse(ok)
  self.assertIn('empty_stage3_source',report['errors'])

 def test_validator_must_not_persist_the_source_manifest(self):
  # Regression (found by the 100-molecule end-to-end smoke test, 2026-09-23):
  # validate_stage4_output() used to call build_stage4_manifest() in its WRITING mode. Because
  # `chemcompass.py status` reaches validators, merely displaying status on a fresh workspace
  # persisted a manifest fingerprinting the still-empty Stage 3 source. Once Stage 3 produced
  # results the source legitimately changed, and Stage 4 then refused forever with
  # "Stage 4 source manifest changed; use a new output directory".
  # Validators must be read-only; Stages 5-8 already pass persist=False -- Stage 4 was the omission.
  self.raw_result('TARGET', [[{'target':'rxn'}]], {'rxn':'A.B>>TARGET'})
  self.assertFalse(self.out.exists())
  validate_stage4_output(self.raw, self.out)
  self.assertFalse((self.out/'input_manifest.json').exists(),
                   'validator persisted input_manifest.json (must be read-only)')

 def test_wrapped_uds_target_smiles_is_accepted(self):
  p=self.raw/result_filename('TARGET')
  p.write_text(json.dumps({'result':{'uds':{'target_smiles':'TARGET','pathways':[],'uuid2smiles':{}}}}))
  extract_stage4(self.raw,self.out)
  self.assertTrue(validate_stage4_output(self.raw,self.out)[0])
 def test_target_mismatched_terminal_product_is_rejected(self):
  self.raw_result('TARGET', [[{'target':'rxn'}]], {'rxn':'A>>WRONG'})
  extract_stage4(self.raw,self.out)
  self.assertFalse(validate_stage4_output(self.raw,self.out)[0])
 def test_nonlist_pathways_is_not_no_route(self):
  p=self.raw/result_filename('BAD'); p.write_text(json.dumps({'target_smiles':'BAD','status':'success','pathways':None,'uuid2smiles':{}}))
  with self.assertRaises(ValueError): build_stage4_manifest(self.raw,self.out)

 def test_extracts_route_and_validates_semantic_target(self):
  self.raw_result('TARGET', [[{'target':'rxn'}]], {'rxn':'A.B>>TARGET'})
  manifest=build_stage4_manifest(self.raw,self.out)
  report=extract_stage4(self.raw,self.out,manifest=manifest)
  self.assertEqual(report['success_count'],1)
  route=next((self.out/molecule_dir_name('TARGET')).glob('*.json'))
  data=json.loads(route.read_text()); self.assertEqual(data['target_smiles'],'TARGET')
  self.assertEqual(data['steps'][0]['reaction_smiles'],'A.B>>TARGET')
  self.assertTrue(validate_stage4_output(self.raw,self.out)[0])
 def test_no_pathways_is_explicit_valid_no_route(self):
  self.raw_result('NONE', [], {})
  extract_stage4(self.raw,self.out)
  self.assertTrue((self.out/molecule_dir_name('NONE')/'no_route.json').is_file())
  self.assertTrue(validate_stage4_output(self.raw,self.out)[0])
 def test_nonempty_pathway_without_reaction_is_not_completion(self):
  self.raw_result('BAD', [[{'target':'not_a_reaction'}]], {'not_a_reaction':'CCO'})
  report=extract_stage4(self.raw,self.out)
  self.assertEqual(report['failed'],['BAD'])
  ok,detail=validate_stage4_output(self.raw,self.out)
  self.assertFalse(ok); self.assertIn('BAD',detail['failed'])
 def test_run_writes_manifest_bound_state_and_releases_lock(self):
  self.raw_result('NONE', [], {})
  result=run_stage4(self.raw,self.out,lock_root=self.root/'.locks')
  self.assertTrue(result['success'])
  state=json.loads((self.out/'run_state.json').read_text())
  self.assertEqual(state['manifest_sha256'], json.loads((self.out/'input_manifest.json').read_text())['manifest_sha256'])
  self.assertEqual(state['status'],'done')
  self.assertFalse((self.root/'.locks/stage4-routes.lock').exists())

 def test_manifest_rejects_changed_stage3_input(self):
  self.raw_result('A', [], {})
  build_stage4_manifest(self.raw,self.out)
  self.raw_result('B', [], {})
  with self.assertRaises(ValueError): build_stage4_manifest(self.raw,self.out)
class Stage4RouteSetIntegrity(unittest.TestCase):
 """The route SET must equal a recomputation from the bound Stage 3 file, and every route must
 be checked -- not just the last one read.

 Regression (6th external review, 2026-09-27): validation only required "at least one
 standardized route exists", so a molecule that produced two routes and lost one still passed
 (the survivor is a valid route, so nothing else objected), and the terminal-product check sat
 AFTER the per-route loop, so only the LAST file read was ever examined.
 """
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
  self.raw=self.root/'03_askcos_raw'/'askcos_results'; self.raw.mkdir(parents=True)
  self.out=self.root/'04_routes'
 def tearDown(self): self.tmp.cleanup()
 def raw_result(self,target,pathways,uuid2smiles):
  p=self.raw/result_filename(target)
  p.write_text(json.dumps({'target_smiles':target,'status':'success','pathways':pathways,'uuid2smiles':uuid2smiles}))
 def _two_routes(self,mappings=None):
  mappings=mappings or {'r1':'A.B>>TARGET','r2':'C.D>>TARGET'}
  self.raw_result('TARGET',[[{'target':'r1'}],[{'target':'r2'}]],mappings)
  extract_stage4(self.raw,self.out)
  return sorted((self.out/molecule_dir_name('TARGET')).glob('*_standardized_route.json'))
 def test_both_routes_validate(self):
  files=self._two_routes()
  self.assertEqual(2,len(files))
  self.assertTrue(validate_stage4_output(self.raw,self.out)[0])
 def test_a_lost_route_file_is_rejected(self):
  files=self._two_routes()
  files[-1].unlink()
  ok,report=validate_stage4_output(self.raw,self.out)
  self.assertFalse(ok,'a molecule that lost a route is not complete')
  self.assertIn('TARGET',report['failed'])
 def test_a_misnamed_route_file_is_rejected(self):
  files=self._two_routes()
  files[1].rename(files[1].with_name('route_99_standardized_route.json'))
  self.assertFalse(validate_stage4_output(self.raw,self.out)[0])
 def test_the_terminal_product_check_applies_to_every_route(self):
  # route_01 does not form the target; route_02 does. Only route_02 used to be checked (the
  # check sat after the loop), so this passed.
  files=self._two_routes({'r1':'A.B>>WRONG','r2':'C.D>>TARGET'})
  ok,report=validate_stage4_output(self.raw,self.out)
  self.assertFalse(ok,'an invalid route must not be excused by a valid route after it')
 def test_a_route_without_source_provenance_is_rejected(self):
  files=self._two_routes()
  data=json.loads(files[0].read_text()); data['source_file']='some_other_file.json'
  files[0].write_text(json.dumps(data))
  self.assertFalse(validate_stage4_output(self.raw,self.out)[0],
                   'a route must be bound to the source file it claims')
 def test_a_route_from_another_manifest_is_rejected(self):
  files=self._two_routes()
  data=json.loads(files[1].read_text()); data['manifest_sha256']='f'*64
  files[1].write_text(json.dumps(data))
  self.assertFalse(validate_stage4_output(self.raw,self.out)[0],
                   'a route from another manifest version must not count')


class Stage4RouteContentIntegrity(unittest.TestCase):
 """Route ids are not enough: the payload must match what the source re-derives.

 Regression (7th external review, 2026-09-27): rewriting the written route's reaction SMILES
 from A.B>>TARGET to X>>TARGET still validated, because only the id set was compared.
 """
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
  self.raw=self.root/'03_askcos_raw'/'askcos_results'; self.raw.mkdir(parents=True)
  self.out=self.root/'04_routes'
 def tearDown(self):self.tmp.cleanup()
 def _one(self,mapping=None):
  mapping=mapping or {'r1':'A.B>>TARGET'}
  p=self.raw/result_filename('TARGET')
  p.write_text(json.dumps({'target_smiles':'TARGET','status':'success','pathways':[[{'target':'r1'}]],'uuid2smiles':mapping}))
  extract_stage4(self.raw,self.out)
  return self.out/molecule_dir_name('TARGET')/'route_01_standardized_route.json'
 def test_a_rewritten_reaction_smiles_is_rejected(self):
  f=self._one(); d=json.loads(f.read_text())
  d['steps'][0]['reaction_smiles']='X>>TARGET'; d['steps'][0]['reactants']=['X']
  f.write_text(json.dumps(d))
  ok,r=validate_stage4_output(self.raw,self.out)
  self.assertFalse(ok,'the written route must equal what the source re-derives')
  self.assertIn('content mismatch',r['invalid'][0]['error'])
 def test_a_rewritten_step_count_is_rejected(self):
  f=self._one(); d=json.loads(f.read_text()); d['n_steps']=2; f.write_text(json.dumps(d))
  self.assertFalse(validate_stage4_output(self.raw,self.out)[0])
 def test_a_rewritten_product_list_is_rejected(self):
  f=self._one(); d=json.loads(f.read_text()); d['steps'][0]['products']=['SOMETHING_ELSE']; f.write_text(json.dumps(d))
  self.assertFalse(validate_stage4_output(self.raw,self.out)[0])
 def test_an_untouched_route_still_validates(self):
  self._one(); self.assertTrue(validate_stage4_output(self.raw,self.out)[0])



if __name__=='__main__': unittest.main(verbosity=2)
