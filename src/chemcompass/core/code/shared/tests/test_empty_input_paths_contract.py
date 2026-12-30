#!/usr/bin/env python3
"""Two legitimate EMPTY input sets must still complete the pipeline.

Both cases are ordinary chemistry outcomes, not error conditions:

  1. Stage 2 matches zero CAS numbers. Stage 2b then has nothing to look up, but
     stage2b_suppliers.py divided by len(smiles_list) in its summary line and died with
     ZeroDivisionError.
  2. Every molecule already has a CAS number, so no_cas.txt is empty. Stages 3-7 then
     produce empty outputs by design, but Stage 8 demanded a full strict Stage 7 state and
     failed the whole run.

Regression source: external review 2026-09-24.
"""
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path


class ZeroCasBatchContract(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.ws=Path(self.tmp.name)
  (self.ws/'02_cas').mkdir(parents=True); (self.ws/'02_cas/cas.json').write_text('{}')
 def tearDown(self): self.tmp.cleanup()

 def test_stage2b_suppliers_survives_an_empty_cas_json(self):
  """It must exit 0 and emit empty artifacts instead of dividing by zero."""
  script=Path(__file__).resolve().parents[2]/'supplier_finder'/'stage2b_suppliers.py'
  env=dict(os.environ); env['CHEMCOMPASS_ROOT']=str(self.ws); env['TMPDIR']=str(self.ws)
  proc=subprocess.run([sys.executable,str(script)],capture_output=True,text=True,env=env,timeout=180)
  self.assertEqual(proc.returncode,0,'zero-CAS run must not crash:\n'+proc.stderr[-1500:])
  self.assertNotIn('ZeroDivisionError',proc.stderr+proc.stdout)
  d=self.ws/'02_cas/suppliers'
  payload=json.loads((d/'buyables_check.json').read_text())
  self.assertEqual((payload['total'],payload['buyable'],payload['no_supplier']),(0,0,0))
  self.assertEqual(payload['buyable_results'],{}); self.assertEqual(payload['no_supplier_smiles'],[])
  # Item 1 of the 2026-09-24 review: writing the empty ASKCOS payload is NOT enough. The
  # batch manifest has to exist too, or Stage 3's opening strict Stage 2b check fails.
  self.assertTrue((d/'input_cas_manifest.json').is_file(),
                  'the zero-CAS batch must still write its input manifest')
  self.assertEqual(json.loads((d/'input_cas_manifest.json').read_text())['count'],0)
  from stage2b_common import validate_stage2b_outputs
  ok,report=validate_stage2b_outputs(d)
  self.assertTrue(ok,report)
  self.assertTrue(report.get('zero_cas_batch'))

 def test_validator_accepts_a_zero_cas_batch(self):
  """The empty ASKCOS payload IS the complete result for a batch with no CAS numbers."""
  from stage2b_common import build_cas_manifest, scope_sha256, validate_stage2b_outputs
  d=self.ws/'02_cas/suppliers'; d.mkdir(parents=True,exist_ok=True)
  # Build the manifest with the REAL writer: the validator re-derives its internal consistency
  # AND recomputes the hash of the sibling cas.json, so a hand-written stub cannot satisfy it
  # (4th external review, 2026-09-25).
  build_cas_manifest(self.ws/'02_cas/cas.json', d)
  (d/'buyables_check.json').write_text(json.dumps({'total':0,'buyable':0,'no_supplier':0,'errors':0,
   'buyable_results':{},'no_supplier_smiles':[]}))
  ok,report=validate_stage2b_outputs(d)
  self.assertTrue(ok,report)
  # ...and a NON-empty batch must not be satisfied by the same empty payload.
  (d/'input_cas_manifest.json').write_text(json.dumps({'count':5,'unique_cas':['1-1-1'],
   'cas_to_smiles':{'1-1-1':['A']},'cas_json_sha256':_sibling_cas_sha(self.ws),'manifest_sha256':'a'*64}))
  self.assertFalse(validate_stage2b_outputs(d)[0])


class AllCasBatchContract(unittest.TestCase):
 def test_stage8_is_a_noop_when_no_cas_txt_is_empty(self):
  """No no-CAS molecules => no retrosynthesis => nothing for Stage 8 to evaluate."""
  import chemcompass
  tmp=tempfile.TemporaryDirectory(); ws=Path(tmp.name)
  try:
   write_strict_stage2(ws)
   import unittest.mock as mock
   with mock.patch.object(chemcompass,'WORK_DIR',ws):
    self.assertTrue(chemcompass.stage_selector(),
      'an all-CAS input set is valid; Stage 8 must complete vacuously, not fail the run')
   # A non-empty no_cas.txt must still go through the real Stage 7 gate.
   (ws/'02_cas/no_cas.txt').write_text('CCO\n')
   with mock.patch.object(chemcompass,'WORK_DIR',ws):
    self.assertFalse(chemcompass.stage_selector())
  finally: tmp.cleanup()

 def test_stage2b_is_a_noop_when_stage2_found_no_cas(self):
  import chemcompass
  import unittest.mock as mock
  from stage2b_common import validate_stage2b_outputs
  tmp=tempfile.TemporaryDirectory(); ws=Path(tmp.name)
  try:
   (ws/'02_cas').mkdir(parents=True); (ws/'02_cas/cas.json').write_text('{}')
   with mock.patch.object(chemcompass,'WORK_DIR',ws):
    self.assertTrue(chemcompass.stage_suppliers())
   # Item 1: returning True is not enough. Stage 3 OPENS by requiring strict Stage 2b
   # completion (chemcompass.stage_askcos -> validate_stage2b_outputs), so the empty state
   # must be materialised or the pipeline stops here forever. The previous version of this
   # test asserted only the return value and therefore missed exactly that.
   sup=ws/'02_cas/suppliers'
   self.assertTrue((sup/'input_cas_manifest.json').is_file())
   ok,report=validate_stage2b_outputs(sup)
   self.assertTrue(ok,report); self.assertTrue(report.get('zero_cas_batch'))
  finally: tmp.cleanup()

 def test_run_and_validate_agree_when_every_molecule_has_a_cas(self):
  """Item 3: `run` said "Pipeline complete" while `status`/`validate` on the SAME workspace
  reported Stages 3-8 incomplete -- those stages legitimately write no artifacts when there
  is nothing to do, so the checks judged them unfinished. The validator is the only
  completion authority; the two must agree."""
  from stage2b_common import build_cas_manifest, scope_sha256, validate_stage2b_outputs
  tmp=tempfile.TemporaryDirectory(); ws=Path(tmp.name)
  try:
   (ws/'01_smiles').mkdir(parents=True); (ws/'02_cas').mkdir(parents=True)
   (ws/'01_smiles/all_smiles.csv').write_text('SMILES,sources\r\nCCO,qupyik_0.01_0.3\r\n',newline='')
   cas=ws/'02_cas/cas.json'; cas.write_text(json.dumps({'CCO':['64-17-5']}))
   (ws/'02_cas/no_cas.txt').write_text('')     # every molecule already has a CAS
   (ws/'02_cas/failed.txt').write_text('')
   sup=ws/'02_cas/suppliers'; sup.mkdir()
   manifest=build_cas_manifest(cas,sup)
   (sup/'buyables_check.json').write_text(json.dumps({'total':1,'buyable':1,'no_supplier':0,'errors':0,
     'buyable_results':{'CCO':[{'source':'MC'}]},'no_supplier_smiles':[]}))
   # The expected scope is EMPTY (ASKCOS bought everything), so the plan must say so and the
   # scans must carry the empty scope's hash. Writing the payloads without a scope is exactly
   # the "old artifact cannot prove what it scanned" case the validator now rejects.
   (sup/'fallback_scan_plan.json').write_text(json.dumps({'manifest_sha256':manifest['manifest_sha256'],
     'fallback_cas':[],'fallback_cas_count':0,'fallback_scope_sha256':scope_sha256([]),'scope_mode':'fallback'}))
   for name, source in (('lookchem_scan_results.json','lookchem'),
                        ('chemicalbook_slow_results.json','chemicalbook')):
    (sup/name).write_text(json.dumps({'source':source,'manifest_sha256':manifest['manifest_sha256'],
      'fallback_scope_sha256':scope_sha256([]),
      'processed_cas':0,'total_cas':0,'status_counts':{},'suppliers_by_smi':{}}))
   self.assertTrue(validate_stage2b_outputs(sup)[0])
   env=dict(os.environ); env['CHEMCOMPASS_ROOT']=str(ws); env['TMPDIR']=str(ws)
   root=Path(__file__).resolve().parents[2]
   run=subprocess.run([sys.executable,str(root/'chemcompass.py'),'run','--from','suppliers','--to','selector'],
                      capture_output=True,text=True,env=env,timeout=300)
   self.assertEqual(run.returncode,0,'run must complete:\n'+run.stdout[-1200:]+run.stderr[-600:])
   val=subprocess.run([sys.executable,str(root/'chemcompass.py'),'validate'],
                      capture_output=True,text=True,env=env,timeout=300)
   self.assertEqual(val.returncode,0,'validate must agree with run:\n'+val.stdout+val.stderr[-400:])
   self.assertIn('✅ askcos',val.stdout); self.assertIn('✅ selector',val.stdout)
   # ...and it must stay HONEST: vacuously complete, with no fabricated stage artifacts.
   for d in ('04_routes','05_routes_with_conditions','06_for_chemrstrategist','07_paroutes_all_steps'):
    files=[str(p) for p in (ws/d).rglob('*') if p.is_file()] if (ws/d).exists() else []
    self.assertEqual(files,[],d+' must stay empty -- completion here is vacuous, not faked')
  finally: tmp.cleanup()

 def test_empty_batch_stages_report_complete_consistently(self):
  """The checks `status`/`validate` run must agree with what `run` did."""
  import chemcompass
  import unittest.mock as mock
  tmp=tempfile.TemporaryDirectory(); ws=Path(tmp.name)
  try:
   write_strict_stage2(ws)
   with mock.patch.object(chemcompass,'WORK_DIR',ws):
    for stage in ('askcos','routes','conditions','format','paroutes','selector'):
     ok,err=chemcompass._safe_stage_check(stage)
     self.assertTrue(ok,'%s must be vacuously complete, got %r'%(stage,err))
   (ws/'02_cas/no_cas.txt').write_text('CCO\n')
   with mock.patch.object(chemcompass,'WORK_DIR',ws):
    self.assertFalse(chemcompass._safe_stage_check('selector')[0],
                     'a non-empty batch must still face the real gate')
  finally: tmp.cleanup()


def load_observer():
 import importlib.util
 path=Path(__file__).resolve().parents[1]/'pipeline_observer.py'
 spec=importlib.util.spec_from_file_location('pipeline_observer_review3',path)
 module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
 return module


def _sibling_cas_sha(ws):
 """sha256 of the cas.json that sits beside the suppliers dir (what the validator recomputes)."""
 import hashlib
 return hashlib.sha256((Path(ws)/'02_cas/cas.json').read_bytes()).hexdigest()


def write_strict_stage2(ws, cas_map=None, no_cas=()):
 """Write the Stage 2 artifacts that its own validator vouches for.

 An empty no_cas.txt is only meaningful when Stage 2 actually ran: the 4th external review
 (2026-09-25) showed that creating that ONE file -- with no other pipeline artifact -- was
 enough to make `validate --stage routes` and `run --from routes --to routes` report success.
 Fixtures must therefore build a real Stage 2 state, not just the empty file.
 """
 cas_map = {"CCO":["64-17-5"]} if cas_map is None else cas_map
 no_cas = list(no_cas)
 smiles = sorted(cas_map) + no_cas
 ws = Path(ws)
 (ws/'01_smiles').mkdir(parents=True, exist_ok=True); (ws/'02_cas').mkdir(parents=True, exist_ok=True)
 (ws/'01_smiles/all_smiles.csv').write_text(
   'SMILES,sources\r\n' + ''.join('%s,qupyik_0.01_0.3\r\n' % s for s in smiles), newline='')
 (ws/'02_cas/cas.json').write_text(json.dumps(cas_map))
 (ws/'02_cas/no_cas.txt').write_text(''.join(s+'\n' for s in no_cas))
 (ws/'02_cas/failed.txt').write_text('')
 return ws

class ARefusedStageSaysWhy(unittest.TestCase):
 """10th external review (2026-09-27).

 `validate --stage paroutes` reported a refusal with NO reason, while the reason (a stale route
 file, a missing host directory) sat unread in the stage's own validation.json. That opacity is
 the same shape as the defect it hid: a stage refused the batch and nothing said why.
 """

 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.ws=Path(self.tmp.name)
  write_strict_stage2(self.ws, cas_map={}, no_cas=["CC(C)(C)c1ccc2cc(C#N)nnc2c1"])
  out=self.ws/'07_paroutes_all_steps'; (out/'bezcoa_0.01_0.3').mkdir(parents=True)
  (out/'bezcoa_0.01_0.3'/'OLD_route_99_standardized_route.json').write_text('{}')
  (out/'validation.json').write_text(json.dumps({'errors':[],'invalid':['bezcoa_0.01_0.3:unexpected_route_files'],
                                                 'missing':[],'unexpected_files':['bezcoa_0.01_0.3/OLD_route_99_standardized_route.json']}))

 def tearDown(self): self.tmp.cleanup()

 def test_the_refusal_quotes_the_stage_report(self):
  import chemcompass, unittest.mock as mock
  with mock.patch.object(chemcompass,'WORK_DIR',self.ws):
   ok,err=chemcompass._safe_stage_check('paroutes')
  self.assertFalse(ok)
  self.assertTrue(err,'a refusal must not be silent')
  self.assertIn('unexpected_route_files',err)
  self.assertIn('OLD_route_99_standardized_route.json',err)

 def test_a_stage_without_a_report_still_refuses_quietly(self):
  import chemcompass, unittest.mock as mock
  with mock.patch.object(chemcompass,'WORK_DIR',self.ws):
   # 'suppliers' has no artifact directory at all in this fixture, so the validator refuses
   # without leaving a report: the refusal must still be non-fatal and silent.
   ok,err=chemcompass._safe_stage_check('suppliers')
  self.assertFalse(ok)
  self.assertIsNone(err)


class TheRefusalReachesTheConsole(unittest.TestCase):
 """10th external review (2026-09-27): `run` must NAME the stale file, not just say 'Stage 7
 failed'. The operator can only act on a failure they can see the cause of."""

 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.ws=Path(self.tmp.name)
  write_strict_stage2(self.ws, cas_map={}, no_cas=["CC(C)(C)c1ccc2cc(C#N)nnc2c1"])

 def tearDown(self): self.tmp.cleanup()

 def test_the_stale_file_is_named(self):
  """Stage 7 needs its two external locations to *reach* the refusal, so configure them.

  The stale-file complaint is produced by the run attempt; on a machine with the locations
  unset the stage stops one step earlier and names the variable instead (29th review P1).
  This test is about the run attempt, so it supplies a real template file and binding root.
  """
  import chemcompass, io, contextlib, os, unittest.mock as mock
  templates=self.tmp.name+'/templates.json'; Path(templates).write_text('{}',encoding='utf-8')
  bind=self.tmp.name+'/bind'; Path(bind).mkdir()
  report={'input_count':0,'accepted_count':0,'rejected_count':0,'valid_count':0,'missing':[],
          'invalid':['bezcoa_0.01_0.3:unexpected_route_files'],'failed':[],'errors':[],
          'unexpected_files':['bezcoa_0.01_0.3/OLD_route_99_standardized_route.json']}
  with mock.patch.dict(os.environ,{'CHEMCOMPASS_PAROUTES_TEMPLATES':templates,
                                     'CHEMCOMPASS_BIND_ROOT':bind}), \
       mock.patch.object(chemcompass,'WORK_DIR',self.ws), \
       mock.patch.object(chemcompass,'validate_stage5_output',return_value=(True,{})), \
       mock.patch.object(chemcompass,'validate_stage6_output',return_value=(True,{})), \
       mock.patch.object(chemcompass,'validate_stage7_output',return_value=(False,report)), \
       mock.patch.object(chemcompass,'run_stage7',return_value=(False,report)):
   buf=io.StringIO()
   with contextlib.redirect_stdout(buf):
    ok=chemcompass.stage_paroutes()
  self.assertFalse(ok)
  out=buf.getvalue()
  self.assertIn('unexpected_route_files',out)
  self.assertIn('OLD_route_99_standardized_route.json',out)


class ObserverFollowsTheEmptyBatchRule(unittest.TestCase):
 """Item 1 of the third review (2026-09-24 evening).

 The CLI learned that an all-CAS batch makes Stages 3-8 vacuously complete, but the
 long-running Observer kept calling the raw validators. On the SAME workspace `status` then
 said "Pipeline complete" while the Observer showed those stages as pending and
 auto-advance kept trying to launch them. The rule now lives in
 ``shared/pipeline_contract.py`` so the two can no longer drift.
 """

 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.ws=Path(self.tmp.name)
  write_strict_stage2(self.ws)

 def tearDown(self): self.tmp.cleanup()

 def _observer(self):
  observer=load_observer(); observer.WORK_DIR=self.ws; return observer

 def test_observer_reports_stages_3_to_8_as_done(self):
  observer=self._observer()
  results=dict((stage['node_id'],status) for stage,status in observer.check_all_stages())
  for node in ('stage3-askcos','stage4-routes','stage5-conditions',
               'stage6-format','stage7-paroutes','stage8-selector'):
   self.assertEqual(results[node],'done',
                    '%s must be vacuously complete on an all-CAS batch, got %r'%(node,results[node]))

 def test_auto_advance_does_not_ask_for_an_empty_downstream_stage(self):
  """Stages 1-2 still have real work in this minimal workspace, so the first pending stage
  may legitimately be Stage 1 -- what must NOT happen is one of the six empty stages being
  handed back to the launcher (that was the repeated-launch symptom)."""
  observer=self._observer()
  nxt=observer.find_next_pending(observer.check_all_stages())
  node=nxt['node_id'] if nxt else None
  self.assertNotIn(node,('stage3-askcos','stage4-routes','stage5-conditions',
                         'stage6-format','stage7-paroutes','stage8-selector'),
                   'an empty stage must never be scheduled for launch')

 def test_progress_lines_say_why_there_is_no_work(self):
  observer=self._observer()
  for name in ('_stage3_progress','_stage4_progress','_stage5_progress',
               '_stage6_progress','_stage7_progress','_stage8_progress'):
   self.assertIn('empty batch',getattr(observer,name)(),
                 '%s must explain the empty batch instead of printing a misleading 0/0'%name)

 def test_an_absent_file_does_not_trigger_the_vacuous_rule(self):
  """A MISSING no_cas.txt means Stage 2 never ran -- not that there is no work."""
  (self.ws/'02_cas/no_cas.txt').unlink()
  observer=self._observer()
  for name in ('_stage3_ok','_stage4_ok','_stage5_ok','_stage6_ok','_stage7_ok','_stage8_ok'):
   self.assertFalse(getattr(observer,name)(),
                    '%s must NOT report complete when the Stage 2 verdict is absent'%name)


class MissingNoCasFileIsNotAnEmptyBatch(unittest.TestCase):
 """Item 4 of the third review. Stages 4-7 defaulted a MISSING ``no_cas.txt`` to an empty
 list and returned success, so ``run --from routes --to paroutes`` "succeeded" on a
 workspace where Stage 2 had never run -- creating a few empty directories instead of
 reporting the unmet precondition. Missing and empty are different facts.
 """

 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.ws=Path(self.tmp.name)
  write_strict_stage2(self.ws)
 def tearDown(self): self.tmp.cleanup()

 STAGES=(('routes','stage_routes'),('conditions','stage_conditions'),
         ('format','stage_format'),('paroutes','stage_paroutes'))

 def test_each_stage_refuses_when_the_file_is_absent(self):
  import chemcompass, unittest.mock as mock
  (self.ws/'02_cas/no_cas.txt').unlink()
  for label,attr in self.STAGES:
   with mock.patch.object(chemcompass,'WORK_DIR',self.ws):
    self.assertFalse(getattr(chemcompass,attr)(),
                     'Stage %s must refuse a workspace where Stage 2 never ran'%label)

 def test_each_stage_still_completes_on_a_genuinely_empty_batch(self):
  """The vacuous completion from the SECOND review must survive this fix."""
  import chemcompass, unittest.mock as mock
  for label,attr in self.STAGES:
   with mock.patch.object(chemcompass,'WORK_DIR',self.ws):
    self.assertTrue(getattr(chemcompass,attr)(),
                    'Stage %s must still complete vacuously on an all-CAS batch'%label)


class AnEmptyNoCasFileAloneCannotFakeCompletion(unittest.TestCase):
 """Item 2 of the fourth review (2026-09-25). The vacuous-completion rule only looked at
 "the file exists and is empty", so creating 02_cas/no_cas.txt by hand -- and nothing else --
 made `validate --stage routes` and `run --from routes --to routes` exit 0 on a workspace
 where no pipeline stage had ever run. An empty file is only Stage 2's verdict if Stage 2
 itself passed its own validator."""

 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.ws=Path(self.tmp.name)
  (self.ws/'02_cas').mkdir(parents=True); (self.ws/'02_cas/no_cas.txt').write_text('')
 def tearDown(self): self.tmp.cleanup()

 def _run(self, *args):
  import os, subprocess, sys
  root=Path(__file__).resolve().parents[2]
  env=dict(os.environ); env['CHEMCOMPASS_ROOT']=str(self.ws); env['TMPDIR']=str(self.ws)
  proc=subprocess.run([sys.executable,str(root/'chemcompass.py'),*args],
                      capture_output=True,text=True,env=env,timeout=120)
  return proc.returncode, proc.stdout+proc.stderr

 def test_the_vacuous_rule_does_not_fire_without_stage_2(self):
  import chemcompass, unittest.mock as mock
  with mock.patch.object(chemcompass,'WORK_DIR',self.ws):
   for label,attr in MissingNoCasFileIsNotAnEmptyBatch.STAGES:
    self.assertFalse(getattr(chemcompass,attr)(),
                     'Stage %s must not complete on an unvouched-for empty file'%label)

 def test_validate_and_run_refuse_it(self):
  rc,_=self._run('validate','--stage','routes')
  self.assertNotEqual(rc,0,'validate --stage routes must not exit 0 on a fabricated empty batch')
  rc,_=self._run('run','--from','routes','--to','routes')
  self.assertNotEqual(rc,0,'run --from routes must not report success on a fabricated empty batch')

 def test_run_from_selector_refuses_it(self):
  """5th review: `run --from selector --to selector` returned 0 on this workspace while
  `validate` returned 1, because Stage 8 still read the file directly instead of asking
  whether Stage 2 vouched for it."""
  rc,_=self._run('run','--from','selector','--to','selector')
  self.assertNotEqual(rc,0,'Stage 8 must not report success on a fabricated empty batch')
  rc,_=self._run('run','--from','suppliers','--to','askcos')
  self.assertNotEqual(rc,0,'Stage 3 must not report success on a fabricated empty batch')

 def test_stage_3_and_stage_8_see_no_vouched_batch(self):
  from pipeline_contract import NO_CAS_MISSING, no_cas_state
  import chemcompass, unittest.mock as mock
  with mock.patch.object(chemcompass,'WORK_DIR',self.ws):
   self.assertEqual(no_cas_state(self.ws),NO_CAS_MISSING,
                    'an unvouched-for empty file must not read as a complete empty batch')
   self.assertFalse(chemcompass.stage_selector())
   self.assertFalse(chemcompass.stage_askcos())

 def test_stage_8_still_completes_on_a_real_empty_batch(self):
  """...and the genuinely empty (all-CAS) batch must keep completing."""
  import chemcompass, unittest.mock as mock
  write_strict_stage2(self.ws)
  with mock.patch.object(chemcompass,'WORK_DIR',self.ws):
   self.assertTrue(chemcompass.stage_selector(),
                   'an all-CAS batch must still complete vacuously')

 def test_a_real_stage_2_state_re_enables_the_vacuous_rule(self):
  import chemcompass, unittest.mock as mock
  write_strict_stage2(self.ws)                      # Stage 2 strictly passes now
  with mock.patch.object(chemcompass,'WORK_DIR',self.ws):
   for label,attr in MissingNoCasFileIsNotAnEmptyBatch.STAGES:
    self.assertTrue(getattr(chemcompass,attr)())


class NonUtf8ConsoleMustNotChangeTheExitCode(unittest.TestCase):
 """Item 4 of the fourth review (2026-09-25). `validate` prints ✅/⬜/→; on a console whose
 encoding cannot represent them (a Chinese Windows console is cp936, and an inherited
 PYTHONIOENCODING=ascii does the same) the print raised UnicodeEncodeError, so a SUCCESSFUL
 validation died with a traceback and exit code 1. bootstrap() now reconfigures the text
 streams with errors="replace"."""

 def test_a_non_utf8_stdout_encoding_still_exits_zero(self):
  import os, subprocess, sys, tempfile
  tmp=tempfile.TemporaryDirectory(); ws=Path(tmp.name)
  try:
   root=Path(__file__).resolve().parents[2]
   for encoding in ('ascii','gbk','cp936','latin-1'):
    env=dict(os.environ); env['CHEMCOMPASS_ROOT']=str(ws); env['TMPDIR']=str(ws)
    env['PYTHONIOENCODING']=encoding
    proc=subprocess.run([sys.executable,str(root/'chemcompass.py'),'status'],
                        capture_output=True,text=True,env=env,timeout=120)
    self.assertEqual(proc.returncode,0,
      'status must not crash on a %s console, got rc=%d\n%s'%(encoding,proc.returncode,proc.stderr[-500:]))
    self.assertNotIn('UnicodeEncodeError',proc.stderr)
  finally: tmp.cleanup()


if __name__=='__main__': unittest.main(verbosity=2)
