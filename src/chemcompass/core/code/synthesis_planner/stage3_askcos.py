"""Strict Stage 3 ASKCOS contracts, result accounting, and failed-subset retry planning."""
from __future__ import annotations
import json, hashlib, os
from datetime import datetime, timezone
from pathlib import Path
from askcos_api_search import sanitize_smiles_filename
from stage_monitor import atomic_json

def result_filename(smiles: str) -> str: return sanitize_smiles_filename(smiles)+'.json'
def _inputs(path): return {x.strip() for x in Path(path).read_text(encoding='utf-8').splitlines() if x.strip()}
def _load(path):
 try: return json.loads(path.read_text(encoding='utf-8'))
 except (OSError,json.JSONDecodeError): return None
def _valid(data,smiles):
 if not isinstance(data,dict): return False
 # Current writer stores top-level target_smiles/pathways/uuid2smiles.  Accept
 # wrapped UDS only if it preserves the same Stage-4 consumable fields.
 payload=data.get("result", {}).get("uds", data)
 if payload.get('target_smiles', data.get('target_smiles', data.get('graph',{}).get('target_smiles'))) != smiles: return False
 if data.get('status') == 'failed' or data.get('error'): return False
 return isinstance(payload.get('pathways'),list) and isinstance(payload.get('uuid2smiles'),dict)
def _sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def build_input_manifest(input_txt, output_dir):
    input_txt, output_dir=Path(input_txt),Path(output_dir); smiles=sorted(_inputs(input_txt))
    payload={"input_txt":str(input_txt),"input_sha256":_sha(input_txt),"smiles":smiles,"count":len(smiles),"created_at":datetime.now(timezone.utc).isoformat()}
    payload["manifest_sha256"]=hashlib.sha256(json.dumps({"input_sha256":payload["input_sha256"],"smiles":smiles},sort_keys=True).encode()).hexdigest()
    path=output_dir/"input_manifest.json"
    if path.is_file():
        old=json.loads(path.read_text(encoding="utf-8"))
        if old.get("manifest_sha256")!=payload["manifest_sha256"]: raise ValueError("Stage 3 input changed; archive/reset prior run before reuse")
        return old
    atomic_json(path,payload); return payload
def write_atomic_result(path, data): atomic_json(Path(path),data)
def _norm_failed_entry(entry):
  """Return a failed_records entry as a dict, or None if it is unusable.

  Handles the legacy case where a resume wrote bare SMILES strings instead of records.
  """
  if isinstance(entry,dict) and entry.get('smiles'): return entry
  if isinstance(entry,str) and entry: return {'smiles':entry,'worker':None,'error':'legacy string entry'}
  return None

def prune_failed_records(existing, promoted):
 """Drop the failure records of molecules that now have a valid result.

 The validator is READ-ONLY, so the WRITER owns the file's truth: Stage 5/6 delete the whole
 file once nothing fails, and Stage 3 must not keep answering for molecules it no longer
 describes. `promoted` is the set of SMILES whose result THIS run actually wrote.
 """
 done=set(promoted); return [e for e in existing if e.get('smiles') not in done]

def validate_stage3_output(input_txt, output_dir):
 # Guard BEFORE _inputs(): a missing strict no-CAS input can never mean "complete".
 # Reading it would raise; tolerating it as an empty set would make errors empty and
 # wrongly report success. Read-only — creates nothing.
 if not Path(input_txt).is_file():
  return False,{'input_count':0,'valid_count':0,'missing':[],'invalid':[],'failed':[],'errors':['missing_input_txt']}
 inputs=_inputs(input_txt); d=Path(output_dir)/'askcos_results'; report={'input_count':len(inputs),'valid_count':0,'missing':[],'invalid':[],'failed':[],'errors':[]}
 if not d.is_dir():
  # Fresh workspace: the results directory does not exist yet, so EVERY input is
  # missing and all of them are retryable. Returning here with an empty missing /
  # invalid / failed set makes build_retry_plan() yield count=0, and the orchestrator
  # then refuses to launch ('incomplete output without a retryable subset') -- Stage 3
  # could never start on a clean clone. Mark the whole input set as missing instead.
  report['missing']=sorted(inputs); report['errors'].append('missing_results_dir'); return False,report
 failed_record_path=Path(output_dir)/'failed_records.json'
 failed_records={}
 if failed_record_path.is_file():
  # Tolerate non-dict entries: an older resume path wrote bare SMILES strings into
  # failed_records.json, and calling .get() on them raised AttributeError instead of
  # surfacing a validation error.
  try: failed_records={e['smiles']:e for e in (_norm_failed_entry(x) for x in json.loads(failed_record_path.read_text()).get('failed',[])) if e}
  except (OSError,json.JSONDecodeError): report['errors'].append('invalid_failed_records')
 indexed={}
 for path in d.glob('*.json'):
  if path.name=='askcos_batch_summary.json': continue
  data=_load(path)
  if isinstance(data,dict):
   smi=data.get('target_smiles') or data.get('result',{}).get('uds',{}).get('target_smiles')
   if smi: indexed.setdefault(smi,[]).append((path,data))
 for smi in sorted(inputs):
  # ORDER MATTERS (2026-11-12, reported by the Web team): the RESULT on disk decides. A failure record
  # used to be checked first, so one transient hiccup pinned a molecule forever -- the retry
  # wrote a good result and the stale record still outranked it. A record is now only the
  # classification of a molecule with NO result at all, where it is the best evidence there is
  # (and keeps it "failed", not "missing", so the cause is not lost).
  candidates=indexed.get(smi,[])
  if not candidates:
   report['failed' if smi in failed_records else 'missing'].append(smi); continue
  data=candidates[-1][1]
  if isinstance(data,dict) and (data.get('status')=='failed' or data.get('error')): report['failed'].append(smi); continue
  if not _valid(data,smi): report['invalid'].append(smi); continue
  report['valid_count']+=1
 if report['missing']: report['errors'].append('missing_results')
 if report['invalid']: report['errors'].append('invalid_results')
 if report['failed']: report['errors'].append('failed_results')
 return not report['errors'],report
def build_retry_plan(input_txt, output_dir, report=None):
 if report is None: _,report=validate_stage3_output(input_txt,output_dir)
 return {'action':'retry_failed_only','smiles':sorted(set(report.get('failed',[])+report.get('missing',[])+report.get('invalid',[]))),'count':len(set(report.get('failed',[])+report.get('missing',[])+report.get('invalid',[])))}
