#!/usr/bin/env python3
"""Resumable, contract-validated ASKCOS parallel runner."""
from __future__ import annotations
import argparse,json,os,subprocess,sys,time
from concurrent.futures import ThreadPoolExecutor,as_completed
from pathlib import Path
from stage3_askcos import build_input_manifest, build_retry_plan, prune_failed_records, validate_stage3_output, write_atomic_result, result_filename
from stage_monitor import StageLock, atomic_json
SCRIPT=Path(__file__).resolve().parent/'askcos_api_cli.py'
# ASKCOS env interpreter — the variable / placeholder table lives in `external_tools`.
from external_tools import resolve as resolve_tool
CONDA_PYTHON=resolve_tool('CHEMCOMPASS_ASKCOS_PYTHON')
def split(items,n):
 k,m=divmod(len(items),n); return [items[sum(k+(j<m) for j in range(i)):sum(k+(j<m) for j in range(i+1))] for i in range(n)]
def _norm_failed(entry):
  """Normalise one failed_records entry to a dict, tolerating legacy plain-string entries.

  Older revisions wrote {smiles, worker, error} dicts, but a resume path once wrote bare
  SMILES strings; readers assume a dict and crash on the strings.
  """
  if isinstance(entry,dict) and entry.get('smiles'): return entry
  if isinstance(entry,str) and entry: return {'smiles':entry,'worker':None,'error':'legacy string entry'}
  return None

def main():
 p=argparse.ArgumentParser(); p.add_argument('--txt_file',required=True);p.add_argument('--output_dir',required=True);p.add_argument('--workers',type=int,default=16);p.add_argument('--expansion_time',type=int,default=30);p.add_argument('--timeout',type=int,default=50000);a=p.parse_args()
 out=Path(a.output_dir); out.mkdir(parents=True,exist_ok=True); manifest=build_input_manifest(a.txt_file,out); lock=StageLock(out.parent/'.locks'/'stage3-askcos.lock','stage3-askcos',manifest['manifest_sha256']); lock.acquire()
 try:
  valid,report=validate_stage3_output(a.txt_file,out)
  if valid: print(json.dumps({'success':True,'reused':True,'validation':report}));return
  # On a fresh directory, missing outputs are the initial full input set.  On an
  # interrupted/partial run, reduce strictly to validator-identified failures.
  retry=build_retry_plan(a.txt_file,out,report)
  inputs=manifest['smiles'] if not (out/'askcos_results').is_dir() else retry['smiles']
  if not inputs: raise RuntimeError('Stage 3 has no retryable input subset')
  # Resume support: reuse existing run if manifest matches and run is incomplete
  existing_run = None
  rs_path = out/'run_state.json'
  if rs_path.is_file():
   try:
    rs = json.loads(rs_path.read_text())
    if rs.get('manifest_sha256') == manifest['manifest_sha256']:
     candidate = out/'_active_run'/rs.get('run_id','')
     if candidate.is_dir():
      # Check if any worker has incomplete progress
      for wdir in candidate.glob('w_*'):
       pj = wdir/'progress.json'
       if pj.is_file():
        try:
         p = json.loads(pj.read_text())
         if p.get('processed',0) < p.get('assigned',0):
          existing_run = candidate
          break
        except (OSError,json.JSONDecodeError): pass
   except (OSError,json.JSONDecodeError): pass
  if existing_run:
   run_id = existing_run.name
   run = existing_run
   workers = max(1,min(a.workers,len(inputs)))
   print(f"[askcos_parallel] resuming existing run {run_id}", file=sys.stderr, flush=True)
  else:
   run_id=f'askcos-{int(time.time() * 1000)}'; workers=max(1,min(a.workers,len(inputs))); run=out/'_active_run'/run_id; run.mkdir(parents=True,exist_ok=False)
  atomic_json(out/'run_state.json',{'run_id':run_id,'manifest_sha256':manifest['manifest_sha256'],'pid':__import__('os').getpid(),'workers':workers,'worker_root':str(run),'started_at':time.time()})
  def one(i,chunk):
   wd=run/f'w_{i:03d}';wd.mkdir(exist_ok=True); inp=wd/'input.txt';inp.write_text(''.join(x+'\n' for x in chunk),encoding='utf-8')
   atomic_json(wd/'progress.json',{'worker_id':i,'assigned':len(chunk),'processed':0,'success':0,'failed':0,'status':'running','updated_at':time.time()})
   try:
    q=subprocess.run([CONDA_PYTHON,str(SCRIPT),'--txt_file',str(inp),'--output_dir',str(wd),'--expansion_time',str(a.expansion_time),'--timeout',str(a.timeout)],cwd=str(SCRIPT.parent),capture_output=True,text=True,timeout=a.timeout)
    summary=json.loads(q.stdout) if q.stdout.strip() else {}; return i,wd,q.returncode,summary,q.stderr[-500:]
   except Exception as e:return i,wd,1,{},repr(e)
  final=out/'askcos_results'; final.mkdir(exist_ok=True)
  # Load existing failed_records to avoid duplicates on resume
  # {smiles: record}. This MUST stay a dict of records, not a set of smiles strings:
  # the merged list is written straight back to failed_records.json, and downstream
  # validate_stage3_output() calls .get('smiles') on every entry. A set here produced a
  # list mixing str and dict, so the next validation crashed with
  # AttributeError: 'str' object has no attribute 'get'. Legacy string entries already on
  # disk are normalised into records rather than propagated.
  existing_failed={}
  fr_path=out/'failed_records.json'
  if fr_path.is_file():
   try:
    existing_failed={e['smiles']:e for e in (_norm_failed(x) for x in json.loads(fr_path.read_text()).get('failed',[])) if e}
   except (OSError,json.JSONDecodeError): pass
  failures=[]
  promoted=set()
  completed=[]
  with ThreadPoolExecutor(max_workers=workers) as pool:
   fs={pool.submit(one,i,c):i for i,c in enumerate(split(inputs,workers))}
   for f in as_completed(fs):
    i,wd,rc,summary,stderr = f.result()
    completed.append((i,wd,rc,summary,stderr))
    # Promote this worker's results immediately (crash-safe incremental promote)
    records=summary.get('results',[])
    for rec in records:
     smi=rec.get('smiles')
     if rec.get('status')!='success':
      if smi not in existing_failed: failures.append({'smiles':smi,'worker':i,'error':rec.get('error') or stderr})
      continue
     src=Path(rec.get('output_json_path',''))
     try:
      write_atomic_result(final/result_filename(smi),json.loads(src.read_text(encoding='utf-8')))
      promoted.add(smi)   # this molecule's result is now on disk: its old record must go
     except Exception as e:
      if smi not in existing_failed: failures.append({'smiles':smi,'worker':i,'error':repr(e)})
    if rc and not records:
     for x in (wd/'input.txt').read_text().splitlines():
      if x and x not in existing_failed: failures.append({'smiles':x,'worker':i,'error':stderr or 'worker failed'})
    # Update progress after each worker completes
    done_count = sum(1 for _,_,_,_,_ in completed)
    print(f"[askcos_parallel] worker {i} done ({done_count}/{workers}), promoted={len(list(final.glob('*.json')))} failed={len(failures)}", file=sys.stderr, flush=True)
  # Merge with existing failed_records
  all_failures = prune_failed_records(list(existing_failed.values()),promoted) + failures
  if all_failures: atomic_json(out/'failed_records.json',{'failed':all_failures,'updated_at':time.time()})
  else:
   # Nothing failed: a record left behind would describe a run that no longer exists
   # (Stage 5/6's rule, same file name, same reason).
   try: (out/'failed_records.json').unlink()
   except FileNotFoundError: pass
  valid,report=validate_stage3_output(a.txt_file,out); atomic_json(out/'validation.json',report)
  print(json.dumps({'success':valid,'validation':report,'failed_count':len(all_failures)},ensure_ascii=False));
  if not valid: raise SystemExit(3)
 finally: lock.release()
if __name__=='__main__':main()
