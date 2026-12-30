#!/usr/bin/env python3
"""Strict, manifest-bound Stage 5 condition-output contract."""
from __future__ import annotations
import hashlib, json, os, shutil, subprocess, time
from pathlib import Path
from stage_monitor import StageLock, atomic_json, write_run_state

# External ASKCOS Context Recommender — the variable / placeholder table lives in
# `external_tools` (one rule, one implementation).
from external_tools import resolve as resolve_tool
CONDA_PYTHON=resolve_tool('CHEMCOMPASS_ASKCOS_PYTHON')
CONDA_CTX=Path(resolve_tool('CHEMCOMPASS_ASKCOS_RECOMMENDER'))
CONTEXT_SCRIPT=CONDA_CTX/'batch_add_conditions.py'
def _hash_bytes(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def _sha(s): return hashlib.sha256(s.encode('utf-8')).hexdigest()
def _read(p):
 with Path(p).open(encoding='utf-8') as f: return json.load(f)
def expected_name(route): return route.parent.name+'__'+route.name
def _routes(routes_dir): return sorted(Path(routes_dir).glob('**/*_standardized_route.json'))
def build_stage5_manifest(routes_dir,out_dir,persist=True):
 routes=_routes(routes_dir); out=Path(out_dir)
 # persist=False is the READ-ONLY mode used by validators: a validator must not
 # create output state. Without this guard a bare `chemcompass.py status` on a fresh
 # workspace created 05_routes_with_conditions/ out of nothing.
 if persist: out.mkdir(parents=True,exist_ok=True)
 records=[]
 for p in routes:
  data=_read(p)
  if not isinstance(data.get('target_smiles'),str) or not data['target_smiles'] or not isinstance(data.get('steps'),list) or not data['steps']:
   raise ValueError('invalid Stage 4 route: '+str(p))
  records.append({'source_file':str(p.relative_to(routes_dir)),'source_sha256':_hash_bytes(p),'flat_name':expected_name(p),'target_smiles':data['target_smiles'],'step_count':len(data['steps'])})
 canonical=json.dumps(records,sort_keys=True,separators=(',',':'))
 payload={'stage':'stage5','source_dir':str(Path(routes_dir).resolve()),'created_at':time.time(),'records':records,'count':len(records),'manifest_sha256':_sha(canonical)}
 path=out/'input_manifest.json'
 if path.exists():
  old=_read(path)
  if old.get('manifest_sha256')!=payload['manifest_sha256']: raise ValueError('Stage 5 source manifest changed; archive/reset output before reuse')
  return old
 if persist: atomic_json(path,payload)
 return payload
def _valid_step(step):
 ci=step.get('condition_information')
 return isinstance(ci,dict) and ci.get('conditions_extracted') is True and ci.get('condition_status')=='predicted_by_askcos_context_recommender' and isinstance(ci.get('recommendations'),list) and ci.get('reaction_smiles')==step.get('reaction_smiles')
def validate_stage5_output(routes_dir,out_dir):
 out=Path(out_dir); report={'input_count':0,'valid_count':0,'zero_recommendation_routes':0,'missing':[],'failed':[],'invalid':[],'errors':[]}
 try: manifest=build_stage5_manifest(routes_dir,out,persist=False)
 except Exception as exc: report['errors'].append('manifest_error: '+str(exc)); return False,report
 flat=out/'flat'
 if not manifest['records']:
  state=_read(out/'run_state.json') if (out/'run_state.json').is_file() else {}
  if state.get('status')=='done' and state.get('manifest_sha256')==manifest['manifest_sha256']: return True,report
  report['errors'].append('no_routes_not_finalized'); return False,report
 for rec in manifest['records']:
  report['input_count']+=1; p=flat/rec['flat_name']; bak=p.with_name(p.name+'.bak')
  try:
   if not p.is_file() or not bak.is_file(): raise ValueError('conditioned output or backup missing')
   backup=_read(bak); data=_read(p)
   if _hash_bytes(bak)!=rec['source_sha256']: raise ValueError('backup does not match immutable Stage 4 source')
   if data.get('source_file')!=rec['source_file'] or data.get('stage5_manifest_sha256')!=manifest['manifest_sha256']: raise ValueError('output provenance mismatch')
   if data.get('target_smiles')!=rec['target_smiles'] or len(data.get('steps',[]))!=rec['step_count']: raise ValueError('route structure mismatch')
   if any(not _valid_step(s) for s in data['steps']): raise ValueError('missing/invalid step condition result')
   if any(not s['condition_information']['recommendations'] for s in data['steps']): report['zero_recommendation_routes']+=1
   report['valid_count']+=1
  except Exception as exc:
   report['failed'].append(rec['target_smiles']); report['invalid'].append({'target_smiles':rec['target_smiles'],'error':str(exc)})
 if report['missing']: report['errors'].append('missing_outputs')
 if report['invalid']: report['errors'].append('invalid_outputs')
 return not report['errors'],report
def pending_records(routes_dir,out_dir,manifest=None):
 """Return exactly those records failing the current manifest-bound contract."""
 manifest=manifest or build_stage5_manifest(routes_dir,out_dir); out=Path(out_dir); flat=out/'flat'; pending=[]
 for rec in manifest['records']:
  p=flat/rec['flat_name']; bak=p.with_name(p.name+'.bak')
  try:
   if not p.is_file() or not bak.is_file(): raise ValueError('missing output')
   data=_read(p)
   if _hash_bytes(bak)!=rec['source_sha256'] or data.get('source_file')!=rec['source_file'] or data.get('stage5_manifest_sha256')!=manifest['manifest_sha256']: raise ValueError('provenance mismatch')
   if data.get('target_smiles')!=rec['target_smiles'] or len(data.get('steps',[]))!=rec['step_count'] or any(not _valid_step(x) for x in data['steps']): raise ValueError('condition output invalid')
  except Exception: pending.append(rec)
 return pending

def build_retry_plan(routes_dir,out_dir,report=None):
 if report is None: _,report=validate_stage5_output(routes_dir,out_dir)
 return {'action':'retry_failed_only','targets':sorted(set(report['failed']+report['missing'])),'count':len(set(report['failed']+report['missing']))}
def _promote(processed,source,backup,dest,rec,manifest):
 data=_read(processed)
 if _hash_bytes(backup)!=rec['source_sha256']: raise ValueError('worker backup mismatch')
 data['source_file']=rec['source_file']; data['stage5_manifest_sha256']=manifest['manifest_sha256']
 atomic_json(dest,data); atomic_json(dest.with_name(dest.name+'.bak'),_read(backup))
def run_stage5(routes_dir,out_dir,lock_root=None,batch_size=100,progress=None,log_path=None):
 routes=Path(routes_dir); out=Path(out_dir); flat=out/'flat'; flat.mkdir(parents=True,exist_ok=True); manifest=build_stage5_manifest(routes,out)
 lock=StageLock((Path(lock_root) if lock_root else out.parent/'.locks')/'stage5-conditions.lock','stage5-conditions',manifest['manifest_sha256']); lock.acquire(); run_id='stage5-%d'%int(time.time()*1000)
 try:
  write_run_state(out/'run_state.json',{'run_id':run_id,'pid':os.getpid(),'manifest_sha256':manifest['manifest_sha256'],'status':'running','started_at':time.time()})
  pending=pending_records(routes,out,manifest)
  if not manifest['records']:
   report={'input_count':0,'valid_count':0,'zero_recommendation_routes':0,'missing':[],'failed':[],'invalid':[],'errors':[]}
   write_run_state(out/'run_state.json',{'run_id':run_id,'pid':os.getpid(),'manifest_sha256':manifest['manifest_sha256'],'status':'done','validation':report,'finished_at':time.time()})
   # Verdict from the validator, not from "there was nothing to do" (10th external review:
   # a short circuit that returns True without validating is how Stage 7 got certified while
   # its own validator refused the same state).
   valid,report=validate_stage5_output(routes,out); atomic_json(out/'validation.json',report)
   write_run_state(out/'run_state.json',{'run_id':run_id,'pid':os.getpid(),'manifest_sha256':manifest['manifest_sha256'],'status':'done' if valid else 'failed','validation':report,'finished_at':time.time()})
   return valid,report
  work=out/'_active_run'/run_id; work.mkdir(parents=True)
  failures=[]; processed=0
  # The recommender uses its own Python environment and an app namespace package.
  # An inherited Web PYTHONPATH can shadow that namespace with the Web's app package.
  recommender_env = os.environ.copy()
  recommender_env.pop("PYTHONPATH", None)
  for start in range(0,len(pending),batch_size):
   batch=pending[start:start+batch_size]; bdir=work/('batch_%04d'%(start//batch_size+1)); bdir.mkdir()
   for rec in batch:
    # Preserve original Stage 4 bytes: Context Recommender's .bak becomes an exact provenance witness.
    src=routes/rec['source_file']; shutil.copy2(str(src),str(bdir/rec['flat_name']))
   cmd=[CONDA_PYTHON,str(CONTEXT_SCRIPT),'--input-dir',str(bdir),'-n','1']
   result = subprocess.run(
       cmd, cwd=str(CONTEXT_SCRIPT.parent), env=recommender_env,
       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=3600,
   )
   if log_path:
    with Path(log_path).open('a',encoding='utf-8') as handle:
     handle.write('\n=== Stage 5 batch %s exit=%s ===\n%s' % (bdir.name,result.returncode,result.stdout or ''))
   for rec in batch:
    worker=bdir/rec['flat_name']; backup=worker.with_name(worker.name+'.bak'); dest=flat/rec['flat_name']
    try:
     if result.returncode: raise RuntimeError('context process exit %s'%result.returncode)
     _promote(worker,routes/rec['source_file'],backup,dest,rec,manifest); processed+=1
    except Exception as exc: failures.append({'target_smiles':rec['target_smiles'],'error':str(exc)})
   state={'assigned':len(manifest['records']),'processed':processed,'failed':len(failures),'updated_at':time.time()}; atomic_json(out/'progress.json',state)
   if progress: progress(state)
  valid,report=validate_stage5_output(routes,out); atomic_json(out/'validation.json',report)
  if failures or not valid:
   atomic_json(out/'failed_records.json',{'failed':failures}); atomic_json(out/'retry_plan.json',build_retry_plan(routes,out,report))
  else:
   for stale in (out/'failed_records.json',out/'retry_plan.json'):
    try: stale.unlink()
    except FileNotFoundError: pass
  write_run_state(out/'run_state.json',{'run_id':run_id,'pid':os.getpid(),'manifest_sha256':manifest['manifest_sha256'],'status':'done' if valid else 'failed','validation':report,'finished_at':time.time()})
  return valid,report
 finally: lock.release()

