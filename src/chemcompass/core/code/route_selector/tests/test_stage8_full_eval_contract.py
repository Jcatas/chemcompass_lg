#!/usr/bin/env python3
import csv,json,shutil,sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parent))
from stage8_full_eval import build_manifest, validate_stage8_output

class Stage8FullEvalContract(unittest.TestCase):
 def setUp(self):
  self.root=Path(tempfile.mkdtemp()); self.src=self.root/'07'; self.out=self.root/'08'; self.src.mkdir()
  for host in ('bezcoa','levpuz','qupyik'):
   d=self.src/(host+'_0.01_0.3');d.mkdir();
   for i in range(2):
    (d/('route%d_standardized_route.json'%i)).write_text(json.dumps({'target_smiles':'CCO','binding_energy':-20.0-i,'source_file':'route%d_standardized_route.json'%i,'source_sha256':'s%d'%i,'stage7_manifest_sha256':'m7','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':10,'scscore':2.0},'condition_information':{'recommendations':[{'temperature_c':25,'solvents':[],'catalysts':[]}]}}]}))
 def tearDown(self): shutil.rmtree(str(self.root))
 def test_manifest_is_route_hash_bound_and_has_all_hosts(self):
  m=build_manifest(self.src,self.out)
  self.assertEqual(m['count'],6); self.assertEqual(set(x['host'] for x in m['records']),{'bezcoa','levpuz','qupyik'})
  self.assertEqual(m['records'][0]['micro_steps'][0]['template_examples'],10)
 def test_missing_binding_or_template_info_is_rejected(self):
  d=json.loads(next((self.src/'bezcoa_0.01_0.3').glob('*.json')).read_text());d.pop('binding_energy')
  (self.src/'bezcoa_0.01_0.3'/'route0_standardized_route.json').write_text(json.dumps(d))
  with self.assertRaises(ValueError): build_manifest(self.src,self.out)
 def test_output_dir_alone_is_not_completion(self):
  self.out.mkdir();self.assertFalse(validate_stage8_output(self.src,self.out)[0])
 def test_manifest_change_rejects_reuse(self):
  build_manifest(self.src,self.out); p=next((self.src/'bezcoa_0.01_0.3').glob('*.json'));d=json.loads(p.read_text());d['binding_energy']=-99;p.write_text(json.dumps(d))
  self.assertFalse(validate_stage8_output(self.src,self.out)[0])


class Stage8ResponseContract(unittest.TestCase):
 def setUp(self):
  self.root=Path(tempfile.mkdtemp());self.src=self.root/'07';self.out=self.root/'08';
  for host in ('bezcoa','levpuz','qupyik'):
   d=self.src/(host+'_0.01_0.3');d.mkdir(parents=True)
   (d/'route_standardized_route.json').write_text(json.dumps({'target_smiles':'CCO','binding_energy':-20,'stage7_manifest_sha256':'m7','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':10,'scscore':2.0},'condition_information':{'recommendations':[]}}]}))
 def tearDown(self):shutil.rmtree(str(self.root))
 def test_fingerprinted_three_run_responses_and_analysis_are_required(self):
  from stage8_full_eval import write_response, analyze_stage8
  m=build_manifest(self.src,self.out); config={'model':'test','base_url':'https://example.invalid','reasoning_effort':'xhigh'}
  for rec in m['records']:
   for run in (1,2,3):
    write_response(self.out,rec,run,config,{'dimensions':{k:{'score':0.8,'evidence':'x'} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')},'critical_risk':False,'confidence':0.9,'rationale':'ok'}, {'total_tokens':1})
  analyze_stage8(self.out,m,config)
  (self.out/'run_state.json').write_text(json.dumps({'status':'done','manifest_sha256':m['manifest_sha256'],'config_sha256':__import__('stage8_full_eval').config_hash(config)}))
  self.assertTrue(validate_stage8_output(self.src,self.out)[0])
  p=next((self.out/'responses').glob('*.json'));d=json.loads(p.read_text());d['manifest_sha256']='bad';p.write_text(json.dumps(d))
  self.assertFalse(validate_stage8_output(self.src,self.out)[0])



class Stage8ZeroCandidateBatch(unittest.TestCase):
 """A batch with no candidates must finalize WITHOUT the model (9th external review).

 Legal empty outcomes (every molecule buyable, or no route extracted) reached Stage 8, which
 demanded CHEMCOMPASS_STAGE8_* credentials and failed permanently -- while the evaluation itself
 has nothing to evaluate.
 """

 def _ws(self):
  root=Path(tempfile.mkdtemp()); ws=root/'ws'
  for h in ('bezcoa_0.01_0.3','levpuz_0.01_0.3','qupyik_0.01_0.3'): (ws/'07_paroutes_all_steps'/h).mkdir(parents=True)
  (ws/'tmp').mkdir()
  return root,ws

 def test_zero_candidate_batch_predicate(self):
  from stage8_full_eval import zero_candidate_batch
  root,ws=self._ws()
  try:
   src,out=ws/'07_paroutes_all_steps',ws/'08_route_selector_pro'
   self.assertTrue(zero_candidate_batch(src,out))
   (src/'qupyik_0.01_0.3'/'r_standardized_route.json').write_text(json.dumps({'target_smiles':'CCO','binding_energy':-20.0,'stage7_manifest_sha256':'m','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':2,'scscore':2},'condition_information':{'recommendations':[]}}]}))
   self.assertFalse(zero_candidate_batch(src,out))
  finally: shutil.rmtree(str(root))
 def test_the_cli_finalizes_without_credentials(self):
  import os,subprocess,sys
  root,ws=self._ws()
  try:
   env={k:v for k,v in os.environ.items()
        if k not in ('CHEMCOMPASS_STAGE8_API_URL','CHEMCOMPASS_STAGE8_API_KEY','CHEMCOMPASS_STAGE8_MODEL')}
   env['CHEMCOMPASS_ROOT']=str(ws); env['TMPDIR']=str(ws/'tmp')
   # The CLI resolves WORK_DIR through _paths, which lives in code/shared (chemcompass.py exports
   # the same PYTHONPATH to its children).
   code_root=Path(__file__).resolve().parents[2]
   env['PYTHONPATH']=str(code_root/'shared')
   script=Path(__file__).resolve().parents[1]/'run_stage8_full_eval.py'
   proc=subprocess.run([sys.executable,str(script)],capture_output=True,text=True,env=env,timeout=120)
   self.assertEqual(proc.returncode,0,proc.stdout+proc.stderr)
   out=ws/'08_route_selector_pro'
   self.assertEqual(json.loads((out/'run_state.json').read_text())['status'],'done')
   for n in ('02_master_matrix_3runs_mean.csv','03_top20_per_host_3runs_mean.csv'):
    self.assertTrue((out/n).is_file(),n)
   self.assertTrue(validate_stage8_output(ws/'07_paroutes_all_steps',out)[0])
  finally: shutil.rmtree(str(root))

class Stage8IntegrationContract(unittest.TestCase):
 def test_dispatcher_uses_strict_stage8_validator_not_top20_file_existence(self):
  import chemcompass
  self.assertIn('validate_stage8_output',chemcompass.STAGE_CHECKS['selector'].__code__.co_names)



class Stage8RunnerContract(unittest.TestCase):
 def test_runner_writes_resumable_fingerprinted_three_runs(self):
  from stage8_full_eval import run_full_eval
  root=Path(tempfile.mkdtemp());src=root/'07';out=root/'08';calls=[]
  try:
   for h in ('bezcoa','levpuz','qupyik'):
    d=src/(h+'_0.01_0.3');d.mkdir(parents=True);(d/'r_standardized_route.json').write_text(json.dumps({'target_smiles':'CCO','binding_energy':-20,'stage7_manifest_sha256':'m','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':2,'scscore':2},'condition_information':{'recommendations':[]}}]}))
   def call(prompt,run,cfg):
    calls.append((run,cfg['model']));return json.dumps({'dimensions':{k:{'score':.7,'evidence':'ok'} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')},'critical_risk':False,'confidence':.8,'rationale':'ok'}),{'total_tokens':3}
   ok,r=run_full_eval(src,out,{'model':'test','reasoning_effort':'xhigh'},call,root/'.locks');self.assertTrue(ok);self.assertEqual(len(calls),9);self.assertFalse((root/'.locks'/'stage8-full-eval.lock').exists())
   ok,r=run_full_eval(src,out,{'model':'test','reasoning_effort':'xhigh'},call,root/'.locks');self.assertTrue(ok);self.assertEqual(len(calls),9)
  finally:shutil.rmtree(str(root))



class Stage8ObserverContract(unittest.TestCase):
 def test_observer_stage8_check_is_full_eval_validator(self):
  import pipeline_observer as o
  self.assertIn('_stage8_report',o.STAGES[-1]['check'].__code__.co_names)



class Stage8HardeningContract(unittest.TestCase):
 def _src(self, sentinel=False):
  root=Path(tempfile.mkdtemp());src=root/'07';out=root/'08'
  for h in ('bezcoa','levpuz','qupyik'):
   d=src/(h+'_0.01_0.3');d.mkdir(parents=True)
   (d/'r_standardized_route.json').write_text(json.dumps({'target_smiles':'CCO','binding_energy':999.0 if sentinel else -20.0,'stage7_manifest_sha256':'m','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':2,'scscore':2},'condition_information':{'recommendations':[]}}]}))
  return root,src,out
 def test_gfn2_sentinel_is_valid_and_scores_zero(self):
  root,src,out=self._src(True)
  try:
   from stage8_full_eval import run_full_eval
   def call(*a):return json.dumps({'dimensions':{k:{'score':.7,'evidence':'x'} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')}}),{}
   ok,_=run_full_eval(src,out,{'model':'x'},call,root/'.locks')
   self.assertTrue(ok); rows=list(csv.DictReader(open(out/'02_master_matrix_3runs_mean.csv')))
   self.assertTrue(all(x['binding_status']=='gfn2_failed' and float(x['s_bind_h'])==0 for x in rows))
  finally:shutil.rmtree(root)
 def test_config_and_prompt_fingerprint_and_done_state_required(self):
  root,src,out=self._src()
  try:
   from stage8_full_eval import run_full_eval
   def call(*a):return json.dumps({'dimensions':{k:{'score':.7,'evidence':'x'} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')}}),{}
   self.assertTrue(run_full_eval(src,out,{'model':'x'},call,root/'.locks')[0])
   p=next((out/'responses').glob('*.json'));d=json.loads(p.read_text());d['prompt_sha256']='wrong';p.write_text(json.dumps(d))
   self.assertFalse(validate_stage8_output(src,out)[0])
   d['prompt_sha256']=__import__('stage8_full_eval').prompt_hash();p.write_text(json.dumps(d))
   s=json.loads((out/'run_state.json').read_text());s['status']='running';(out/'run_state.json').write_text(json.dumps(s))
   self.assertFalse(validate_stage8_output(src,out)[0])
  finally:shutil.rmtree(root)
 def test_failures_are_append_only_and_retry_plan_is_written(self):
  root,src,out=self._src()
  try:
   from stage8_full_eval import run_full_eval
   def bad(*a):raise RuntimeError('network down')
   self.assertFalse(run_full_eval(src,out,{'model':'x'},bad,root/'.locks')[0])
   failures=json.loads((out/'failed_records.json').read_text())['failed']; retry=json.loads((out/'retry_plan.json').read_text())['retry']
   self.assertEqual(len(failures),9);self.assertEqual(len(retry),9)
  finally:shutil.rmtree(root)


class Stage8BindingRankDirection(unittest.TestCase):
 def _tree(self, energies):
  """One route file per (host, binding energy)."""
  root=Path(tempfile.mkdtemp());src=root/'07'
  for h,es in energies.items():
   d=src/(h+'_0.01_0.3');d.mkdir(parents=True)
   for i,be in enumerate(es):
    (d/('r%d_standardized_route.json'%i)).write_text(json.dumps({'target_smiles':'CCO','binding_energy':be,'stage7_manifest_sha256':'m','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':2,'scscore':2},'template_info_provenance':{'status':'found'},'condition_information':{'recommendations':[]}}]}))
  return root,src

 def test_strongest_binder_gets_the_highest_s_bind_h(self):
  """s_bind_h is weakest=0 / strongest=1 (docs/DATA_MANIFEST.md).

  binding_energy is negative and MORE NEGATIVE means STRONGER binding, so the host-wise
  ECDF rank must be INVERTED with respect to ascending binding_energy. Regression: the
  rank used to follow ascending order, so the strongest binder received s_bind_h=0 and
  the weakest received 1 -- inverting comp_balanced, the Pareto layers and the Top-20
  selection relative to the published matrix. Verified against
  bak02/deepseek-running-by-gemini/02_master_matrix_301_3runs_mean.csv, where the
  strongest binder (BE=-48.90) carries s_bind_h=1.0 and the weakest (BE=-16.00) 0.0.
  """
  from stage8_full_eval import run_full_eval
  energies={'bezcoa':[-50.0,-30.0,-10.0],'levpuz':[-40.0,-25.0,-12.0],'qupyik':[-60.0,-35.0,-20.0]}
  root,src=self._tree(energies)
  try:
   out=root/'08'
   def call(*a):
    return json.dumps({'dimensions':{k:{'score':.7,'evidence':'x'} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')}}),{}
   self.assertTrue(run_full_eval(src,out,{'model':'x'},call,root/'.locks')[0])
   rows=list(csv.DictReader(open(out/'02_master_matrix_3runs_mean.csv')))
   for h,es in energies.items():
    hr={float(x['binding_energy']):float(x['s_bind_h']) for x in rows if x['host']==h}
    self.assertAlmostEqual(hr[min(es)],1.0,places=6,msg=h+' strongest binder must rank 1')
    self.assertAlmostEqual(hr[max(es)],0.0,places=6,msg=h+' weakest binder must rank 0')
    self.assertTrue(hr[es[0]]>hr[es[1]]>hr[es[2]],msg=h+' rank must increase with binding strength')
  finally:shutil.rmtree(root)


class Stage8MissingEvidenceIsNotRewarded(unittest.TestCase):
 def test_missing_template_metadata_does_not_earn_precedent(self):
  """A step with no UDS template metadata must not collect the synthesizability term.

  stage7_enrichment.py falls back to template_info={'template_num_examples':0,'scscore':0.0}
  for steps the ASKCOS UDS does not cover, and the old precedent formula computed
  1-0/10 == 1, handing such a route the FULL 0.4 synthesizability contribution for having
  no template evidence at all. Routes are now scored on evidenced steps only.
  """
  from stage8_full_eval import build_manifest
  root=Path(tempfile.mkdtemp())
  try:
   src=root/'07';out=root/'08'
   for h,status in (('bezcoa','missing_metadata'),('levpuz','found'),('qupyik','found')):
    d=src/(h+'_0.01_0.3');d.mkdir(parents=True)
    prov={'status':status,'source':'askcos_uds_node_dict'}
    (d/'r_standardized_route.json').write_text(json.dumps({'target_smiles':'CCO','binding_energy':-20.0,'stage7_manifest_sha256':'m','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':0,'scscore':0.0},'template_info_provenance':prov,'condition_information':{'recommendations':[]}}]}))
   m=build_manifest(src,out)
   s={x['host']:x['s_obj'] for x in m['records']}
   self.assertLess(s['bezcoa'],s['levpuz'],msg='no-evidence route must score strictly below an evidenced route')
   self.assertAlmostEqual(s['levpuz'],s['qupyik'],places=9,msg='evidenced routes unchanged')
  finally:shutil.rmtree(root)

class Stage8DerivedTableIntegrity(unittest.TestCase):
 """The two derived CSVs are the pipeline's OUTPUT, so they must equal a recomputation from the
 bound response files.

 Regression (6th external review, 2026-09-27): the master matrix was checked for EXISTENCE and
 the Top-20 only by per-host row counts, so replacing the matrix with garbage and rewriting
 every Top-20 route id / uid / score / Pareto layer still validated.
 """
 def _built(self):
  from stage8_full_eval import run_full_eval, HOST
  root=Path(tempfile.mkdtemp()); src=root/'07'; out=root/'08'
  for h in HOST.values():                    # HOST maps host -> source directory name
   d=src/h; d.mkdir(parents=True)
   for i,be in enumerate((-20.0,-10.0,-5.0),1):
    (d/('route_%02d_standardized_route.json'%i)).write_text(json.dumps({'target_smiles':'CCO','binding_energy':be,'stage7_manifest_sha256':'m','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':10,'scscore':2.0},'condition_information':{'recommendations':[]}}]}))
  def call(prompt,run,cfg):
   return json.dumps({'dimensions':{k:{'score':0.5+0.1*run,'evidence':'ok'} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')},'critical_risk':False,'confidence':0.8,'rationale':'ok'}),{'total_tokens':3}
  ok,report=run_full_eval(src,out,{'model':'test'},call,root/'.locks')
  self.assertTrue(ok,report)
  return root,src,out
 def _rows(self,out,name):
  with open(str(Path(out)/name)) as handle: return list(csv.DictReader(handle))
 def test_an_untouched_output_validates(self):
  root,src,out=self._built()
  try: self.assertTrue(validate_stage8_output(src,out)[0])
  finally: shutil.rmtree(str(root))
 def test_a_garbage_master_matrix_is_rejected(self):
  root,src,out=self._built()
  try:
   (Path(out)/'02_master_matrix_3runs_mean.csv').write_text('garbage!!!\nnot,a,matrix\n')
   ok,report=validate_stage8_output(src,out)
   self.assertFalse(ok,'the master matrix must be recomputable from the responses')
   self.assertTrue(any('master matrix' in x for x in report['invalid']),report['invalid'])
  finally: shutil.rmtree(str(root))
 def test_fabricated_top20_route_ids_and_scores_are_rejected(self):
  root,src,out=self._built()
  try:
   name='03_top20_per_host_3runs_mean.csv'; rows=self._rows(out,name)
   for row in rows:
    row['route_id']='route_99_FAKE'; row['uid']=row['host']+'_route_99_FAKE'
    row['s_action']='999'; row['s_bind_h']='-42'; row['comp_balanced']='-1'; row['pareto_layer']='77'
   with open(str(Path(out)/name),'w',newline='') as handle:
    w=csv.DictWriter(handle,fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
   ok,report=validate_stage8_output(src,out)
   self.assertFalse(ok,'Top-20 content must match the bound responses')
   self.assertTrue(any('top20' in x for x in report['invalid']),report['invalid'])
  finally: shutil.rmtree(str(root))
 def test_a_tampered_pareto_layer_is_rejected(self):
  root,src,out=self._built()
  try:
   name='03_top20_per_host_3runs_mean.csv'; rows=self._rows(out,name)
   rows[0]['pareto_layer']=str(int(rows[0]['pareto_layer'])+5)
   with open(str(Path(out)/name),'w',newline='') as handle:
    w=csv.DictWriter(handle,fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
   self.assertFalse(validate_stage8_output(src,out)[0])
  finally: shutil.rmtree(str(root))
 def test_a_non_finite_score_cell_is_rejected(self):
  # Regression (8th external review, 2026-09-27): the numeric comparison was
  # `abs(float(actual)-float(expected)) > 1e-9`, and `abs(nan-x) > 1e-9` is False -- so a
  # master CSV whose score cell was replaced by `nan` (float or the string 'nan') validated.
  for value in ('nan','inf','-inf'):
   root,src,out=self._built()
   try:
    name='02_master_matrix_3runs_mean.csv'; rows=self._rows(out,name)
    rows[0]['s_obj']=value
    with open(str(Path(out)/name),'w',newline='') as handle:
     w=csv.DictWriter(handle,fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
    ok,report=validate_stage8_output(src,out)
    self.assertFalse(ok,'a %r cell must not count as equal to a real number'%value)
    self.assertTrue(any('master matrix' in x for x in report['invalid']),report['invalid'])
   finally: shutil.rmtree(str(root))
 def test_a_removed_top20_row_is_rejected(self):
  root,src,out=self._built()
  try:
   name='03_top20_per_host_3runs_mean.csv'; rows=self._rows(out,name)
   with open(str(Path(out)/name),'w',newline='') as handle:
    w=csv.DictWriter(handle,fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows[:-1])
   self.assertFalse(validate_stage8_output(src,out)[0])
  finally: shutil.rmtree(str(root))


class Stage8DerivedCheckPlacement(unittest.TestCase):
 """The CSV check must run ONCE per validation, outside the per-record loop.

 Regression (7th external review, 2026-09-27): the block sat inside `for x in m['records']`, so
 it recomputed the tables once per record (314 records -> ~295k response reads) and was skipped
 ENTIRELY when there were no records -- two missing CSVs then validated as complete.
 """
 def _built(self,per_host):
  from stage8_full_eval import run_full_eval, HOST
  root=Path(tempfile.mkdtemp()); src=root/'07'; out=root/'08'
  for h in HOST.values():
   d=src/h; d.mkdir(parents=True)
   for i in range(per_host):
    (d/('route_%02d_standardized_route.json'%i)).write_text(json.dumps({'target_smiles':'CCO','binding_energy':-20.0-i,'stage7_manifest_sha256':'m','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':2,'scscore':2},'condition_information':{'recommendations':[]}}]}))
  def call(*a): return json.dumps({'dimensions':{k:{'score':.7,'evidence':'ok'} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')}}),{}
  ok,r=run_full_eval(src,out,{'model':'test'},call,root/'.locks')
  self.assertTrue(ok,r)
  return root,src,out
 def test_zero_records_still_requires_the_derived_tables(self):
  """With no records the old code never entered its check block, so two missing CSVs passed."""
  from stage8_full_eval import run_full_eval, HOST
  root=Path(tempfile.mkdtemp()); src=root/'07'; out=root/'08'
  try:
   for h in HOST.values(): (src/h).mkdir(parents=True)     # honestly empty source
   ok0,r0=run_full_eval(src,out,{'model':'test'},lambda *a:(json.dumps({'dimensions':{k:{'score':.7} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')}}),{}),root/'.locks')
   self.assertTrue(ok0,r0)
   for n in ('02_master_matrix_3runs_mean.csv','03_top20_per_host_3runs_mean.csv'):
    (out/n).unlink(missing_ok=True)
   ok,r=validate_stage8_output(src,out)
   self.assertFalse(ok,'the derived tables must be checked even with no records')
   self.assertIn('02_master_matrix_3runs_mean.csv',r['missing'])
   self.assertIn('03_top20_per_host_3runs_mean.csv',r['missing'])
  finally: shutil.rmtree(str(root))
 def test_the_derived_tables_are_recomputed_once_per_validation(self):
  from unittest import mock
  import stage8_full_eval as S
  root,src,out=self._built(3)
  try:
   calls={'n':0}; real=S.compute_rows
   def counting(*a,**k):
    calls['n']+=1; return real(*a,**k)
   with mock.patch.object(S,'compute_rows',counting):
    self.assertTrue(validate_stage8_output(src,out)[0])
   self.assertEqual(calls['n'],1,'the tables must be recomputed once, not once per record')
   self.assertEqual(calls['n'],1)   # 9 records would otherwise mean 9 recomputations
  finally: shutil.rmtree(str(root))



if __name__=='__main__': unittest.main(verbosity=2)

class Stage8ResearchPipelineParity(unittest.TestCase):
 """Lock the 5.6-sol scoring semantics (2026-10-19 alignment).

 The release Stage 8 used to (a) hard-code +0.09 instead of 0.18*catalyst_score,
 (b) rank tied binding energies by file order instead of average rank, and
 (c) use max(s_bind_h,1e-6)**0.35 so a weakest binder scored 0.0065 instead of 0.
 These tests pin the research-pipeline formulas so the two cannot drift again.
 """
 def _src(self, routes):
  root=Path(tempfile.mkdtemp()); src=root/'07'
  for host, specs in routes.items():
   d=src/(host+'_0.01_0.3'); d.mkdir(parents=True)
   for i,spec in enumerate(specs):
    (d/('r%d_standardized_route.json'%i)).write_text(json.dumps(spec))
  return root,src

 def _route(self,be=-20.0,catalysts=None,examples=50000,scscore=0.0,temp=25.0):
  return {'target_smiles':'CCO','binding_energy':be,'stage7_manifest_sha256':'m','steps':[{'reaction_smiles':'CC>>CCO','reactants':['CC'],'products':['CCO'],'paroutes_class':'test','template_info':{'template_num_examples':examples,'scscore':scscore},'condition_information':{'recommendations':[{'temperature_c':temp,'solvents':[],'catalysts':catalysts or []}]}}]}

 def test_known_s_obj_fixture_matches_research_formula(self):
  from stage8_full_eval import build_manifest
  root,src=self._src({'bezcoa':[self._route()],'levpuz':[self._route()],'qupyik':[self._route()]})
  try:
   m=build_manifest(src,root/'08')
   # temp 25 -> .88; step 1.0; precedent 1.0; no catalyst -> .5
   # .26*.88 + .26*1 + .30*1 + .18*.5 = .8788 -> .879
   for r in m['records']: self.assertAlmostEqual(r['s_obj'],0.879,places=3)
  finally: shutil.rmtree(str(root))

 def test_standard_catalyst_adds_full_018_term(self):
  from stage8_full_eval import build_manifest
  root,src=self._src({'bezcoa':[self._route(catalysts=[{'name':'Pd(PPh3)4'}]),self._route()],'levpuz':[self._route()],'qupyik':[self._route()]})
  try:
   m=build_manifest(src,root/'08')
   vals={r['route_id']:r['s_obj'] for r in m['records'] if r['host']=='bezcoa'}
   self.assertAlmostEqual(vals['r0_standardized_route']-vals['r1_standardized_route'],0.09,places=3)
  finally: shutil.rmtree(str(root))

 def test_tied_binding_energies_share_average_rank(self):
  from stage8_full_eval import run_full_eval
  specs=[self._route(be=-30.0),self._route(be=-20.0),self._route(be=-20.0),self._route(be=-10.0)]
  root,src=self._src({'bezcoa':specs,'levpuz':[self._route()],'qupyik':[self._route()]})
  try:
   out=root/'08'
   def call(*a):return json.dumps({'dimensions':{k:{'score':.7,'evidence':'x'} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')}}),{}
   self.assertTrue(run_full_eval(src,out,{'model':'x'},call,root/'.locks')[0])
   rows=[x for x in csv.DictReader(open(out/'02_master_matrix_3runs_mean.csv')) if x['host']=='bezcoa']
   by={float(x['binding_energy']):float(x['s_bind_h']) for x in rows}
   self.assertAlmostEqual(by[-30.0],1.0,places=6)
   self.assertAlmostEqual(by[-20.0],0.5,places=6)
   self.assertAlmostEqual(by[-10.0],0.0,places=6)
  finally: shutil.rmtree(str(root))

 def test_weakest_binder_comp_balanced_is_exactly_zero(self):
  from stage8_full_eval import run_full_eval
  specs=[self._route(be=-30.0),self._route(be=-10.0)]
  root,src=self._src({'bezcoa':specs,'levpuz':[self._route()],'qupyik':[self._route()]})
  try:
   out=root/'08'
   def call(*a):return json.dumps({'dimensions':{k:{'score':.7,'evidence':'x'} for k in ('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')}}),{}
   self.assertTrue(run_full_eval(src,out,{'model':'x'},call,root/'.locks')[0])
   rows=[x for x in csv.DictReader(open(out/'02_master_matrix_3runs_mean.csv')) if x['host']=='bezcoa']
   weak=[x for x in rows if float(x['binding_energy'])==-10.0][0]
   self.assertEqual(float(weak['s_bind_h']),0.0); self.assertEqual(float(weak['comp_balanced']),0.0)
  finally: shutil.rmtree(str(root))

 def test_prompt_is_the_56sol_template(self):
  from stage8_full_eval import build_manifest, prompt_for
  root,src=self._src({'bezcoa':[self._route()],'levpuz':[self._route()],'qupyik':[self._route()]})
  try:
   m=build_manifest(src,root/'08'); p=prompt_for(m['records'][0])
   self.assertIn('host-guest supramolecular chemistry',p)
   self.assertIn('Route Micro Steps:',p)
   self.assertEqual(set(m['records'][0]['micro_steps'][0]),{'step','rxn_class','reactants','products','temp_c','solvents','catalysts','template_examples'})
  finally: shutil.rmtree(str(root))
