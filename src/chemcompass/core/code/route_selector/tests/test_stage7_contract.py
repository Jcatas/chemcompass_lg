#!/usr/bin/env python3
import json,shutil,sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parent))
from stage7_paroutes import build_stage7_manifest, validate_stage7_output, run_stage7
class T(unittest.TestCase):
 def setUp(self):
  self.root=Path(tempfile.mkdtemp());self.s6=self.root/'06';self.s6.mkdir();self.s1=self.root/'all_smiles.csv';self.out=self.root/'07';self.tpl=self.root/'templates.json'
  self.s1.write_text('SMILES,sources\nCCO,qupyik_0.01_0.3|bezcoa_0.01_0.3\n')
  self.tpl.write_text(json.dumps([{'type_id':'P1','reaction_name':'test coupling','template_hash':'h','retro_template':'CCO>>CC'}]))
  self.route=self.s6/'m__route_01_standardized_route.json';self.route.write_text(json.dumps({'target_smiles':'CCO','source_file':'m__route_01_standardized_route.json','source_sha256':'s6sha','stage5_manifest_sha256':'s5manifest','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO']}]}))
 def tearDown(self):shutil.rmtree(str(self.root))
 def test_output_directory_alone_is_not_complete(self):
  self.out.mkdir();self.assertFalse(validate_stage7_output(self.s6,self.s1,self.tpl,self.out)[0])
 def test_all_source_memberships_are_manifested_and_validated(self):
  ok,r=run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks');self.assertTrue(ok);self.assertEqual(r['accepted_count'],1);self.assertEqual(sum(r['per_system'].values()),2)
  self.assertTrue((self.out/'qupyik_0.01_0.3'/self.route.name).exists());self.assertTrue((self.out/'bezcoa_0.01_0.3'/self.route.name).exists())
  self.assertTrue(validate_stage7_output(self.s6,self.s1,self.tpl,self.out)[0])
 def test_changed_stage6_source_rejects_existing_manifest(self):
  self.assertTrue(run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')[0]);d=json.loads(self.route.read_text());d['target_smiles']='CCC';self.route.write_text(json.dumps(d));self.assertFalse(validate_stage7_output(self.s6,self.s1,self.tpl,self.out)[0])
 def test_invalid_accepted_annotation_fails(self):
  self.assertTrue(run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')[0]);p=self.out/'qupyik_0.01_0.3'/self.route.name;d=json.loads(p.read_text());d['steps'][0]['paroutes_class']='';p.write_text(json.dumps(d));self.assertFalse(validate_stage7_output(self.s6,self.s1,self.tpl,self.out)[0])
 def test_validator_is_read_only_for_empty_input(self):
  e=self.root/'empty';e.mkdir();o=self.root/'out';self.assertFalse(validate_stage7_output(e,self.s1,self.tpl,o)[0]);self.assertFalse((o/'input_manifest.json').exists())

 def test_rejected_record_has_step_reason_and_tampered_template_metadata_fails(self):
  self.assertTrue(run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')[0])
  decisions=json.loads((self.out/'decisions.json').read_text())['records']; self.assertEqual(decisions[self.route.name]['status'],'accepted')
  p=self.out/'qupyik_0.01_0.3'/self.route.name; data=json.loads(p.read_text()); data['steps'][0]['paroutes_template_hash']='tampered';p.write_text(json.dumps(data))
  self.assertFalse(validate_stage7_output(self.s6,self.s1,self.tpl,self.out)[0])

 def test_partial_match_is_explicitly_rejected_with_step_reason(self):
  d=json.loads(self.route.read_text()); d['steps'].append({'reaction_smiles':'CC>>CCC','reactants':['CC'],'products':['CCC']});self.route.write_text(json.dumps(d))
  self.assertTrue(run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')[0])
  rec=json.loads((self.out/'decisions.json').read_text())['records'][self.route.name]
  self.assertEqual(rec['status'],'rejected');self.assertEqual(rec['steps'][1]['reason'],'no_matching_paroutes_template')

 def test_stage8_enrichment_fields_are_preserved_with_provenance(self):
  d=json.loads(self.route.read_text());d['binding_energy']=-23.4;d['binding_energy_provenance']={'source':'fixture','status':'measured'};d['steps'][0]['template_info']={'template_num_examples':8,'scscore':2.2};d['steps'][0]['template_info_provenance']={'source':'fixture'};self.route.write_text(json.dumps(d))
  self.assertTrue(run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')[0])
  z=json.loads((self.out/'qupyik_0.01_0.3'/self.route.name).read_text())
  self.assertEqual(z['binding_energy'],-23.4);self.assertEqual(z['binding_energy_provenance']['source'],'fixture')
  self.assertEqual(z['steps'][0]['template_info']['template_num_examples'],8)
  self.assertEqual(z['steps'][0]['template_info_provenance']['source'],'fixture')



class EnrichmentContract(unittest.TestCase):
 def test_enrichment_preserves_measured_and_marks_missing_binding_as_gfn2_failed(self):
  from stage7_enrichment import enrich_route,reaction_key
  route={'target_smiles':'CCO','steps':[{'reaction_smiles':'CC>>CCO'}]}
  lookup={reaction_key('CC>>CCO'):{'template_id':1,'template_num_examples':4,'scscore':2.1,'provenance':{'source':'fixture'}}}
  measured=enrich_route(route,'host',lookup,{'CCO':-12.3})
  self.assertEqual(measured['binding_energy'],-12.3);self.assertEqual(measured['steps'][0]['template_info']['scscore'],2.1)
  missing=enrich_route(route,'host',lookup,{})
  self.assertEqual(missing['binding_energy'],999.0);self.assertEqual(missing['binding_energy_provenance']['status'],'gfn2_failed')
class Stage7DecisionIntegrity(unittest.TestCase):
 """The decisions file must belong to this manifest and the decisions must be RE-DERIVED.

 Regression (7th external review, 2026-09-27): the validator read `decisions.json['records']`
 and trusted the recorded status, so a decisions file with a foreign manifest and the single
 record marked 'rejected' -- with no outputs published at all -- validated as complete.
 """
 def setUp(self):
  self.root=Path(tempfile.mkdtemp());self.s6=self.root/'06';self.s6.mkdir();self.out=self.root/'07'
  self.s1=self.root/'all_smiles.csv';self.tpl=self.root/'templates.json'
  self.s1.write_text('SMILES,sources\nCCO,qupyik_0.01_0.3|bezcoa_0.01_0.3\n')
  self.tpl.write_text(json.dumps([{'type_id':'P1','reaction_name':'test coupling','template_hash':'h','retro_template':'CCO>>CC'}]))
  self.route=self.s6/'m__route_01_standardized_route.json'
  self.route.write_text(json.dumps({'target_smiles':'CCO','source_file':self.route.name,'source_sha256':'s6sha','stage5_manifest_sha256':'s5manifest','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO']}]}))
  self.assertTrue(run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')[0])
 def tearDown(self):shutil.rmtree(str(self.root))
 def _decisions(self):
  return json.loads((self.out/'decisions.json').read_text())
 def _write(self,doc):(self.out/'decisions.json').write_text(json.dumps(doc))
 def test_a_decisions_file_from_another_manifest_is_rejected(self):
  doc=self._decisions(); doc['manifest_sha256']='f'*64; self._write(doc)
  ok,r=validate_stage7_output(self.s6,self.s1,self.tpl,self.out)
  self.assertFalse(ok,'decisions.json must be bound to the current manifest')
  self.assertIn('decisions_not_bound_to_manifest',r['errors'])
 def test_a_fabricated_rejected_record_is_rejected(self):
  # The reviewer's case: the only record marked rejected, and NO outputs published.
  doc=self._decisions()
  for k in doc['records']: doc['records'][k]={'status':'rejected','steps':doc['records'][k]['steps']}
  self._write(doc)
  for sy in ('qupyik_0.01_0.3','bezcoa_0.01_0.3'):
   for f in (self.out/sy).glob('*'): f.unlink()
  ok,r=validate_stage7_output(self.s6,self.s1,self.tpl,self.out)
  self.assertFalse(ok,'a status recorded in decisions.json is not evidence')
  self.assertTrue(any('decision' in x for x in r['invalid']),r['invalid'])
 def test_tampered_step_evidence_is_rejected(self):
  doc=self._decisions(); k=self.route.name
  doc['records'][k]['steps'][0]['classification']='not-what-the-template-says'
  self._write(doc)
  ok,r=validate_stage7_output(self.s6,self.s1,self.tpl,self.out)
  self.assertFalse(ok); self.assertTrue(any('step_evidence' in x for x in r['invalid']),r['invalid'])
 def test_outputs_published_for_a_rejected_record_are_rejected(self):
  # A genuinely rejected route (the template cannot classify it) must not be published, so
  # the same file living under a system directory is an inconsistency. Rebuild the manifest
  # for the changed source first: Stage 7 refuses to reuse an output dir whose source moved.
  self.route.write_text(json.dumps({'target_smiles':'CCO','source_file':self.route.name,'source_sha256':'s6sha','stage5_manifest_sha256':'s5manifest','steps':[{'reaction_smiles':'CC.N>>CC','reactants':['CC'],'products':['CC']}]}))
  for f in ('input_manifest.json','decisions.json'):(self.out/f).unlink(missing_ok=True)
  run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')   # genuinely rejected now
  doc=self._decisions(); self.assertEqual(doc['records'][self.route.name]['status'],'rejected')
  p=self.out/'qupyik_0.01_0.3'/self.route.name                # ...but publish it anyway
  p.parent.mkdir(parents=True,exist_ok=True)
  p.write_text(json.dumps({'target_smiles':'CCO','source_file':self.route.name,'source_sha256':'s6sha','stage5_manifest_sha256':'s5manifest','steps':[{'reaction_smiles':'CC.N>>CC'}]}))
  ok,r=validate_stage7_output(self.s6,self.s1,self.tpl,self.out)
  self.assertFalse(ok,'a rejected route must not be published')
  self.assertTrue(any('rejected_but_published' in x for x in r['invalid']),r['invalid'])
 def test_a_route_file_outside_the_manifest_is_rejected(self):
  # Regression (8th external review, 2026-09-27): the record loop only visits what the manifest
  # EXPECTS, so an extra file dropped into a system directory was invisible to Stage 7 while
  # Stage 8 collected it as a candidate.
  self.assertTrue(run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')[0])
  p=self.out/'qupyik_0.01_0.3'/self.route.name
  (p.parent/'EXTRA_route_99_standardized_route.json').write_text(p.read_text())
  ok,r=validate_stage7_output(self.s6,self.s1,self.tpl,self.out)
  self.assertFalse(ok,'a published route that is not in the manifest must not validate')
  self.assertIn('qupyik_0.01_0.3:unexpected_route_files',r['invalid'])
  self.assertIn('qupyik_0.01_0.3/EXTRA_route_99_standardized_route.json',r['unexpected_files'])
 def test_a_stale_route_in_an_unused_system_is_rejected(self):
  # Regression (9th external review, 2026-09-27): only the systems the BATCH uses were checked,
  # while Stage 8 always reads all three host directories -- so a stale route sitting in an unused
  # one was invisible to Stage 7 and counted as a candidate by Stage 8.
  self.assertTrue(run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')[0])
  stale=self.out/'bezcoa_0.01_0.3'/'OLD_route_99_standardized_route.json'
  stale.parent.mkdir(parents=True,exist_ok=True);stale.write_text((self.out/'qupyik_0.01_0.3'/self.route.name).read_text())
  ok,r=validate_stage7_output(self.s6,self.s1,self.tpl,self.out)
  self.assertFalse(ok,'a route in a system this batch does not use must not validate')
  self.assertIn('bezcoa_0.01_0.3:unexpected_route_files',r['invalid'])
 def test_every_host_directory_must_exist(self):
  # Stage 8 reads the three directories unconditionally and reports a missing host directory, so
  # tolerating an absent one in Stage 7 only moved the failure downstream.
  self.assertTrue(run_stage7(self.s6,self.s1,self.tpl,self.out,self.root/'.locks')[0])
  shutil.rmtree(self.out/'levpuz_0.01_0.3')
  ok,r=validate_stage7_output(self.s6,self.s1,self.tpl,self.out)
  self.assertFalse(ok);self.assertIn('levpuz_0.01_0.3',r['missing'])
 def test_an_empty_batch_is_finalized_with_the_three_directories(self):
  # Regression (9th external review): the same empty-batch interlock as Stage 6, plus Stage 8
  # needs three (empty) host directories for a zero-candidate batch.
  import tempfile as _tf,shutil as _sh
  root=Path(_tf.mkdtemp());src=root/'05';src.mkdir();csv=root/'all_smiles.csv'
  csv.write_text('SMILES,sources\nCCO,qupyik_0.01_0.3\n')
  try:
   out=root/'07'
   self.assertTrue(run_stage7(src,csv,self.tpl,out,root/'.locks')[0])
   self.assertTrue(run_stage7(src,csv,self.tpl,out,root/'.locks')[0])
   ok,r=validate_stage7_output(src,csv,self.tpl,out);self.assertTrue(ok,r)
   for sy in ('qupyik_0.01_0.3','bezcoa_0.01_0.3','levpuz_0.01_0.3'):
    self.assertTrue((out/sy).is_dir(),sy);self.assertEqual([],list((out/sy).glob('*_standardized_route.json')),sy)
   # ...and a missing directory is still an error, even with no routes at all: Stage 8 reads them
   # unconditionally, so the validator must insist on the same precondition the runner creates.
   _sh.rmtree(out/'bezcoa_0.01_0.3')
   ok,r=validate_stage7_output(src,csv,self.tpl,out)
   self.assertFalse(ok,'the three host directories are required even for an empty batch')
   self.assertIn('bezcoa_0.01_0.3',r['missing'])
  finally:_sh.rmtree(str(root))
 def test_an_empty_batch_cannot_be_certified_over_a_stale_route(self):
  # Regression (10th external review, 2026-09-27): the empty-batch short circuit wrote `done`
  # and returned True WITHOUT consulting the validator, so `run_stage7` succeeded while
  # `validate_stage7_output` refused the very same state -- and Stage 8 then counted the stale
  # route as a candidate (1 candidate for a batch with ZERO routes).
  import tempfile as _tf,shutil as _sh
  root=Path(_tf.mkdtemp());src=root/'05';src.mkdir();csv=root/'all_smiles.csv'
  csv.write_text('SMILES,sources\n')
  try:
   out=root/'07'
   self.assertTrue(run_stage7(src,csv,self.tpl,out,root/'.locks')[0])
   stale=out/'bezcoa_0.01_0.3'/'OLD_route_99_standardized_route.json'
   stale.write_text(json.dumps({'target_smiles':'CCC','steps':[]}))
   ok,r=run_stage7(src,csv,self.tpl,out,root/'.locks')
   self.assertFalse(ok,'run must not certify a batch its own validator refuses')
   self.assertIn('bezcoa_0.01_0.3:unexpected_route_files',r['invalid'])
   self.assertEqual(json.loads((out/'run_state.json').read_text())['status'],'failed')
   self.assertTrue(stale.exists(),'another batch may own that file: never auto-deleted')
   # The refusal must stay EXPLAINED once the state has flipped to `failed` -- checking the state
   # before the directories reported False with an empty error list.
   ok,r2=validate_stage7_output(src,csv,self.tpl,out)
   self.assertFalse(ok)
   self.assertIn('bezcoa_0.01_0.3/OLD_route_99_standardized_route.json',r2.get('unexpected_files') or [])
   # ...and there is no permanent interlock: clear it and the empty batch finalizes again.
   stale.unlink()
   self.assertTrue(run_stage7(src,csv,self.tpl,out,root/'.locks')[0])
   self.assertTrue(validate_stage7_output(src,csv,self.tpl,out)[0])
  finally:_sh.rmtree(str(root))
 def test_an_honest_run_still_validates(self):
  self.assertTrue(validate_stage7_output(self.s6,self.s1,self.tpl,self.out)[0])



if __name__=='__main__':unittest.main(verbosity=2)
