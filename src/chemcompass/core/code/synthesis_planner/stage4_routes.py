#!/usr/bin/env python3
"""Contract-validated Stage 4 ASKCOS route extraction."""
from __future__ import annotations
import hashlib, json, time
from pathlib import Path
from stage_monitor import StageLock, atomic_json, write_run_state

MANIFEST_NAME='input_manifest.json'
ROUTE_SUFFIX='_standardized_route'  # one definition: the writer and the validator must agree
def _sha(data): return hashlib.sha256(data.encode('utf-8')).hexdigest()
def _read(path):
 with Path(path).open(encoding='utf-8') as f: return json.load(f)
def molecule_dir_name(target):
 safe=''.join(c if c.isalnum() else '_' for c in target).strip('_')[:56] or 'target'
 return safe+'_'+_sha(target)[:10]
def _raw_files(raw_dir): return sorted(p for p in Path(raw_dir).glob('*.json') if p.name!='askcos_batch_summary.json')
def _payload(raw):
 result=raw.get('result',raw); uds=result.get('uds',{}) if isinstance(result,dict) else {}
 target=raw.get('target_smiles') or uds.get('target_smiles') or uds.get('target') or raw.get('graph',{}).get('target_smiles')
 # Preserve malformed falsey values; only an absent field represents a legitimate no-route result.
 if 'pathways' in uds: pathways=uds['pathways']
 elif 'pathways' in raw: pathways=raw['pathways']
 else: pathways=[]
 if 'uuid2smiles' in uds: u2s=uds['uuid2smiles']
 elif 'uuid2smiles' in raw: u2s=raw['uuid2smiles']
 else: u2s={}
 return target,pathways,u2s
def raw_records(raw_dir):
 records=[]
 for p in _raw_files(raw_dir):
  try:
   raw=_read(p); target,pathways,u2s=_payload(raw)
   if not isinstance(target,str) or not target or not isinstance(pathways,list) or not isinstance(u2s,dict): raise ValueError('invalid Stage 3 schema')
   records.append({'file':p.name,'sha256':hashlib.sha256(p.read_bytes()).hexdigest(),'target_smiles':target,'pathway_count':len(pathways)})
  except Exception as exc: records.append({'file':p.name,'error':str(exc)})
 return records
def build_stage4_manifest(raw_dir,out_dir,write=True):
 # write=False is the READ-ONLY mode required by validators. A validator must never
 # create this file: validate_stage4_output() is reached by `status`, so on a fresh
 # workspace a mere status display used to persist a manifest fingerprinting an EMPTY
 # source. Once Stage 3 produced results the source legitimately changed and Stage 4
 # refused forever with "source manifest changed; use a new output directory".
 out=Path(out_dir)
 if write: out.mkdir(parents=True,exist_ok=True)
 records=raw_records(raw_dir)
 if any('error' in r for r in records): raise ValueError('invalid Stage 3 source: '+str(records))
 if len({r['target_smiles'] for r in records})!=len(records): raise ValueError('duplicate Stage 3 targets')
 canonical=json.dumps(records,sort_keys=True,separators=(',',':'))
 payload={'stage':'stage4','created_at':time.time(),'source_dir':str(Path(raw_dir).resolve()),'records':records,'count':len(records),'manifest_sha256':_sha(canonical)}
 path=out/MANIFEST_NAME
 if path.exists():
  old=_read(path)
  if old.get('manifest_sha256')!=payload['manifest_sha256']: raise ValueError('Stage 4 source manifest changed; use a new output directory')
  return old
 if not write: return payload
 atomic_json(path,payload); return payload
def _routes(pathways,u2s):
 routes=[]
 for index,edges in enumerate(pathways,1):
  if not isinstance(edges,list): raise ValueError('pathway is not a list')
  steps=[]
  for edge in edges:
   smi=u2s.get(edge.get('target','')) if isinstance(edge,dict) else None
   if isinstance(smi,str) and '>>' in smi:
    left,right=smi.split('>>',1)
    if not left or not right: raise ValueError('malformed reaction SMILES')
    steps.append({'step_id':'step_%d'%(len(steps)+1),'reaction_smiles':smi,'reactants':[x for x in left.split('.') if x],'products':[x for x in right.split('.') if x]})
  if not steps: raise ValueError('pathway has no reaction steps')
  routes.append({'route_id':'route_%02d'%index,'n_steps':len(steps),'steps':steps})
 return routes
def extract_stage4(raw_dir,out_dir,manifest=None,progress=None):
 out=Path(out_dir); out.mkdir(parents=True,exist_ok=True); manifest=manifest or build_stage4_manifest(raw_dir,out)
 expected={r['file']:r for r in manifest['records']}; report={'total':len(expected),'success_count':0,'no_route_count':0,'failed':[],'processed':0}
 for p in _raw_files(raw_dir):
  report['processed']+=1
  # Reset per iteration. Function locals survive across loop iterations, so a failure BEFORE
  # `target` was assigned used to report the PREVIOUS file's target: with a good first file and a
  # corrupt second one, extraction_report.json blamed the first molecule (23rd review P3-7).
  target=None
  try:
   raw=_read(p); target,pathways,u2s=_payload(raw)
   rec=expected.get(p.name)
   if not rec or rec['target_smiles']!=target or rec['sha256']!=hashlib.sha256(p.read_bytes()).hexdigest(): raise ValueError('source does not match manifest')
   d=out/molecule_dir_name(target); d.mkdir(parents=True,exist_ok=True)
   if not pathways:
    atomic_json(d/'no_route.json',{'target_smiles':target,'status':'no_route','source_file':p.name,'manifest_sha256':manifest['manifest_sha256']}); report['no_route_count']+=1
   else:
    routes=_routes(pathways,u2s)
    for route in routes:
     payload=dict(route,target_smiles=target,target_product=target,source_file=p.name,manifest_sha256=manifest['manifest_sha256'])
     atomic_json(d/(route['route_id']+ROUTE_SUFFIX+'.json'),payload)
    report['success_count']+=1
  except Exception as exc:
   # The manifest is the authority on which target this file belongs to: use it whenever the raw
   # payload could not be read, so an error is never attributed to another molecule.
   named=target if isinstance(target,str) else ((expected.get(p.name) or {}).get('target_smiles') or p.name)
   report['failed'].append(named)
   report.setdefault('pathway_errors',[]).append({'source_file':p.name,'target_smiles':(target if isinstance(target,str) else (expected.get(p.name) or {}).get('target_smiles')),'error':str(exc)})
  if progress: progress(report)
 atomic_json(out/'extraction_report.json',report); return report
def validate_stage4_output(raw_dir,out_dir):
 out=Path(out_dir); report={'input_count':0,'valid_count':0,'no_route_count':0,'missing':[],'invalid':[],'failed':[],'errors':[]}
 try: manifest=build_stage4_manifest(raw_dir,out,write=False)
 except Exception as exc: report['errors'].append('manifest_error: '+str(exc)); return False,report
 if not manifest['records']:
  report['errors'].append('empty_stage3_source'); return False,report
 for rec in manifest['records']:
  report['input_count']+=1; target=rec['target_smiles']; d=out/molecule_dir_name(target); no=d/'no_route.json'; routes=sorted(d.glob('*'+ROUTE_SUFFIX+'.json')) if d.is_dir() else []
  try:
   raw=_read(Path(raw_dir)/rec['file']); _,pathways,u2s=_payload(raw)
   if not pathways:
    if not no.is_file() or routes: raise ValueError('missing or conflicting no-route marker')
    marker=_read(no)
    if marker.get('target_smiles')!=target or marker.get('status')!='no_route': raise ValueError('invalid no-route marker')
    report['valid_count']+=1; report['no_route_count']+=1; continue
   if not routes: raise ValueError('missing standardized route')
   # The expected route SET is RECOMPUTED from the bound raw file with the same _routes() the
   # writer used, and compared id by id. Requiring only 'at least one route exists' let a
   # molecule silently lose routes: two pathways produced two files, one was deleted, and
   # validation still passed -- the survivor is itself a valid route, so nothing objected.
   # Extra or misnamed files are caught by the same comparison. (6th external review.)
   expected_routes={r['route_id']:r for r in _routes(pathways,u2s)}
   actual_ids={p.stem[:-len(ROUTE_SUFFIX)] for p in routes}
   if actual_ids!=set(expected_routes):
    raise ValueError('route set mismatch: expected %d %s, found %d %s'%(len(expected_routes),sorted(expected_routes)[:6],len(actual_ids),sorted(actual_ids)[:6]))
   for p in routes:
    data=_read(p)
    if data.get('target_smiles')!=target or not isinstance(data.get('steps'),list) or not data['steps'] or data.get('n_steps')!=len(data['steps']): raise ValueError('invalid route payload')
    for step in data['steps']:
     if not isinstance(step.get('reaction_smiles'),str) or '>>' not in step['reaction_smiles'] or not isinstance(step.get('reactants'),list) or not isinstance(step.get('products'),list): raise ValueError('invalid route step')
    # CONTENT, not just the id. Comparing ids alone let a route whose reaction SMILES no
    # longer matched the source pass -- rewrite the written file's A.B>>TARGET as X>>TARGET
    # and it still validated. The payload is re-derived with the same _routes() the writer
    # used, so it must match field by field. (7th external review, 2026-09-27.)
    # This compares the WHOLE route, so it belongs once per route, not once per step: inside
    # the per-step loop it re-compared the entire route k times (O(k^2)). (8th external review.)
    rid=p.stem[:-len(ROUTE_SUFFIX)]; expected_route=expected_routes[rid]
    if data.get('n_steps')!=expected_route['n_steps']: raise ValueError('route content mismatch (n_steps): '+rid)
    _fields=('step_id','reaction_smiles','reactants','products')
    if [tuple(s.get(_k) for _k in _fields) for s in data['steps']]!=[tuple(s.get(_k) for _k in _fields) for s in expected_route['steps']]: raise ValueError('route content mismatch (steps): '+rid)
    # Provenance: the route must be bound to THIS source file and this manifest version.
    if data.get('source_file')!=rec['file'] or data.get('manifest_sha256')!=manifest['manifest_sha256']: raise ValueError('route is not bound to this source manifest')
    # Stage 3 routes are emitted in retrosynthetic order, so the first step forms the target.
    # This check used to sit AFTER the loop, so only the LAST file read was ever checked: an
    # invalid earlier route passed as long as the last one was fine. It must run per route.
    if target not in data['steps'][0]['products']: raise ValueError('route terminal product does not match target')
   report['valid_count']+=1
  except Exception as exc: report['failed'].append(target); report['invalid'].append({'target_smiles':target,'error':str(exc)})
 if report['missing']: report['errors'].append('missing_routes')
 if report['invalid']: report['errors'].append('invalid_routes')
 return not report['errors'],report
def build_retry_plan(raw_dir,out_dir,report=None):
 if report is None: _,report=validate_stage4_output(raw_dir,out_dir)
 return {'action':'retry_failed_only','targets':sorted(set(report['missing']+report['failed'])),'count':len(set(report['missing']+report['failed']))}


def run_stage4(raw_dir,out_dir,lock_root=None,progress=None):
    """Execute one manifest-bound Stage 4 run and always release its lock."""
    raw=Path(raw_dir); out=Path(out_dir); manifest=build_stage4_manifest(raw,out)
    locks=Path(lock_root) if lock_root else out.parent / '.locks'
    lock=StageLock(locks/'stage4-routes.lock','stage4-routes',manifest['manifest_sha256'])
    lock.acquire()
    run_id='stage4-%d'%int(time.time()*1000)
    try:
        write_run_state(out/'run_state.json',{'run_id':run_id,'pid':__import__('os').getpid(),'manifest_sha256':manifest['manifest_sha256'],'source_dir':str(raw.resolve()),'started_at':time.time(),'status':'running'})
        result=extract_stage4(raw,out,manifest=manifest,progress=progress)
        valid,report=validate_stage4_output(raw,out)
        state={'run_id':run_id,'pid':__import__('os').getpid(),'manifest_sha256':manifest['manifest_sha256'],'source_dir':str(raw.resolve()),'status':'done' if valid else 'failed','result':result,'validation':report,'finished_at':time.time()}
        write_run_state(out/'run_state.json',state)
        atomic_json(out/'validation.json',report)
        if not valid: atomic_json(out/'retry_plan.json',build_retry_plan(raw,out,report))
        return {'success':valid,'result':result,'validation':report}
    except Exception as exc:
        write_run_state(out/'run_state.json',{'run_id':run_id,'pid':__import__('os').getpid(),'manifest_sha256':manifest['manifest_sha256'],'source_dir':str(raw.resolve()),'status':'failed','error':str(exc),'finished_at':time.time()})
        raise
    finally: lock.release()
