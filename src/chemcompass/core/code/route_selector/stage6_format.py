#!/usr/bin/env python3
"""Strict, manifest-bound Stage 6 A1 payload formatting."""
import hashlib,json,os,time
from pathlib import Path
from stage_monitor import StageLock,atomic_json,write_run_state

def _read(p):
 with open(str(p)) as f:return json.load(f)
def _hash(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def _sha(s):return hashlib.sha256(s.encode('utf-8')).hexdigest()
def _routes(src):return sorted(Path(src).glob('*_standardized_route.json'))
def _name(route,i):return route.stem.replace('_standardized_route','')+'_step%d_chemrstrategist.json'%i

def build_stage6_manifest(source_dir,out_dir,persist=True):
 src,out=Path(source_dir),Path(out_dir); records=[]
 for route in _routes(src):
  d=_read(route); steps=d.get('steps')
  if not isinstance(steps,list) or not steps:raise ValueError('invalid Stage 5 route: '+route.name)
  r={'source_file':route.name,'source_sha256':_hash(route),'target_smiles':d.get('target_smiles'),'stage5_manifest_sha256':d.get('stage5_manifest_sha256'),'steps':[]}
  if not isinstance(r['target_smiles'],str) or not r['target_smiles']:raise ValueError('missing target: '+route.name)
  for i,s in enumerate(steps,1):
   if not isinstance(s,dict) or not isinstance(s.get('reaction_smiles'),str) or not s['reaction_smiles']:raise ValueError('invalid step: '+route.name)
   r['steps'].append({'index':i,'payload_name':_name(route,i),'step_id':s.get('step_id','step_%d'%i),'reaction_smiles':s['reaction_smiles'],'reactants':s.get('reactants',[]),'products':s.get('products',[])})
  records.append(r)
 payload={'stage':'stage6','source_dir':str(src.resolve()),'created_at':time.time(),'records':records,'count':len(records),'manifest_sha256':_sha(json.dumps(records,sort_keys=True,separators=(',',':')))}; path=out/'input_manifest.json'
 if path.exists():
  old=_read(path)
  if old.get('manifest_sha256')!=payload['manifest_sha256']:raise ValueError('Stage 6 source manifest changed; archive/reset output before reuse')
  return old
 if persist:atomic_json(path,payload)
 return payload

def _items(xs):return [{'smiles':x.get('smiles',''),'name':x.get('name',''),'role':x.get('role',''),'equivalents':x.get('equivalents')} for x in (xs or []) if isinstance(x,dict)]
def _conditions(ci):
 rs=ci.get('recommendations',[]) if isinstance(ci,dict) else []; top=rs[0] if rs else {}
 return {'temperature':top.get('temperature_c'),'temperature_k':top.get('temperature_k'),'reaction_time':None,'agents':[],'reagents':_items(top.get('reagents',[])),'catalysts':_items(top.get('catalysts',[])),'bases':_items(top.get('bases',[])),'solvents':_items(top.get('solvents',[])),'chemistry_type':top.get('chemistry_type','unknown'),'condition_source':'askcos_context_recommender_v2','all_recommendations':[{'temperature_c':x.get('temperature_c'),'catalysts':_items(x.get('catalysts',[])),'bases':_items(x.get('bases',[])),'solvents':_items(x.get('solvents',[])),'ligands':_items(x.get('ligands',[])),'additives':_items(x.get('additives',[])),'reactant_equivalents':x.get('reactant_equivalents',{}),'chemistry_type':x.get('chemistry_type')} for x in rs if isinstance(x,dict)]}
def _make(route,r,s,m):
 d=_read(route); step=d['steps'][s['index']-1]; ci=step.get('condition_information',{}); top=(ci.get('recommendations') or [{}])[0]
 return {'task_id':s['payload_name'].replace('_chemrstrategist.json',''),'agent':'agent1_route_strategist','evaluation_goal':'single_step_feasibility','target_product':'.'.join(s['products']) if s['products'] else r['target_smiles'],'source_file':r['source_file'],'source_sha256':r['source_sha256'],'stage5_manifest_sha256':r['stage5_manifest_sha256'],'stage6_manifest_sha256':m['manifest_sha256'],'candidate_route':{'route_id':d.get('route_id','?'),'steps':[{'step_id':s['step_id'],'reaction_smiles':s['reaction_smiles'],'reactants':s['reactants'],'products':s['products'],'proposed_reaction_class':top.get('chemistry_type','unknown'),'proposed_disconnection':'Infer from the experimental record.'}]},'condition_information':_conditions(ci),'constraints':{'available_stock':s['reactants'],'avoid':[],'prefer':[]}}
def _valid(p,r,s,m):
 try:d=_read(p); one=d.get('candidate_route',{}).get('steps',[]); ci=d.get('condition_information',{})
 except Exception:return False,False
 good=d.get('source_file')==r['source_file'] and d.get('source_sha256')==r['source_sha256'] and d.get('stage5_manifest_sha256')==r['stage5_manifest_sha256'] and d.get('stage6_manifest_sha256')==m['manifest_sha256'] and len(one)==1 and one[0].get('reaction_smiles')==s['reaction_smiles'] and one[0].get('reactants')==s['reactants'] and one[0].get('products')==s['products'] and ci.get('condition_source')=='askcos_context_recommender_v2' and isinstance(ci.get('all_recommendations'),list)
 return good,good and not ci['all_recommendations']
def validate_stage6_output(source_dir,out_dir):
 out=Path(out_dir); report={'input_count':0,'valid_count':0,'zero_recommendation_payloads':0,'missing':[],'invalid':[],'failed':[],'errors':[]}
 try:m=build_stage6_manifest(source_dir,out,False)
 except Exception as e:report['errors'].append('manifest_error: '+str(e));return False,report
 if not m['records']:
  try:state=_read(out/'run_state.json')
  except Exception:state={}
  return state.get('status')=='done' and state.get('manifest_sha256')==m['manifest_sha256'],report
 for r in m['records']:
  for s in r['steps']:
   report['input_count']+=1;p=out/s['payload_name']
   if not p.exists():report['missing'].append(s['payload_name']);continue
   good,zero=_valid(p,r,s,m)
   if not good:report['invalid'].append(s['payload_name']);continue
   report['valid_count']+=1;report['zero_recommendation_payloads']+=int(zero)
 return report['valid_count']==report['input_count'],report
def pending_records(source_dir,out_dir,manifest=None):
 m=manifest or build_stage6_manifest(source_dir,out_dir);out=Path(out_dir); ans=[]
 for r in m['records']:
  for s in r['steps']:
   good,_=_valid(out/s['payload_name'],r,s,m) if (out/s['payload_name']).exists() else (False,False)
   if not good:ans.append(dict(s,source_file=r['source_file']))
 return ans
def build_retry_plan(source_dir,out_dir,report=None):
 m=build_stage6_manifest(source_dir,out_dir,False);return {'stage':'stage6','count':len(pending_records(source_dir,out_dir,m)),'payloads':[x['payload_name'] for x in pending_records(source_dir,out_dir,m)]}
def run_stage6(source_dir,out_dir,lock_root=None):
 src,out=Path(source_dir),Path(out_dir);out.mkdir(parents=True,exist_ok=True);m=build_stage6_manifest(src,out);lock=StageLock((Path(lock_root) if lock_root else out.parent/'.locks')/'stage6-format.lock','stage6-format',m['manifest_sha256']);lock.acquire();rid='stage6-%d'%int(time.time()*1000)
 try:
  write_run_state(out/'run_state.json',{'run_id':rid,'pid':os.getpid(),'manifest_sha256':m['manifest_sha256'],'status':'running','started_at':time.time()});
  if not m['records']:
   # Zero routes is a LEGAL outcome, and an empty manifest can never satisfy a validator that
   # requires `done`: writing 'running', validating, then writing 'failed' made the stage fail on
   # its first run and on every retry afterwards (the empty-batch interlock). Finalize here,
   # exactly as Stage 5 does. (9th external review, 2026-09-27.)
   _report={'input_count':0,'valid_count':0,'zero_recommendation_payloads':0,'missing':[],'invalid':[],'failed':[],'errors':[]}
   write_run_state(out/'run_state.json',{'run_id':rid,'pid':os.getpid(),'manifest_sha256':m['manifest_sha256'],'status':'done','validation':_report,'finished_at':time.time()})
   # The verdict comes from the validator, never from "there was nothing to do": a future check
   # added to validate_stage6_output() must not be bypassable by the empty-batch short circuit.
   # (10th external review, 2026-09-27.)
   ok,report=validate_stage6_output(src,out); atomic_json(out/'validation.json',report)
   write_run_state(out/'run_state.json',{'run_id':rid,'pid':os.getpid(),'manifest_sha256':m['manifest_sha256'],'status':'done' if ok else 'failed','validation':report,'finished_at':time.time()})
   return ok,report
  pending=pending_records(src,out,m); processed=0;fails=[]
  for x in pending:
   r=next(z for z in m['records'] if z['source_file']==x['source_file'])
   try:atomic_json(out/x['payload_name'],_make(src/r['source_file'],r,x,m));processed+=1
   except Exception as e:fails.append({'payload_name':x['payload_name'],'error':str(e)})
  atomic_json(out/'progress.json',{'assigned':sum(len(z['steps']) for z in m['records']),'processed':processed,'failed':len(fails),'updated_at':time.time()});ok,report=validate_stage6_output(src,out);atomic_json(out/'validation.json',report)
  if fails or not ok:atomic_json(out/'failed_records.json',{'failed':fails});atomic_json(out/'retry_plan.json',build_retry_plan(src,out,report))
  else:
   for p in (out/'failed_records.json',out/'retry_plan.json'):
    try:p.unlink()
    except FileNotFoundError:pass
  write_run_state(out/'run_state.json',{'run_id':rid,'pid':os.getpid(),'manifest_sha256':m['manifest_sha256'],'status':'done' if ok else 'failed','validation':report,'finished_at':time.time()});return ok,report
 finally:lock.release()
