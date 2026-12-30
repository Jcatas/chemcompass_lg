import csv,hashlib,json,os,time
from pathlib import Path
from rdkit import Chem
from stage_monitor import StageLock,atomic_json,write_run_state
SYSTEMS=('qupyik_0.01_0.3','bezcoa_0.01_0.3','levpuz_0.01_0.3')
ROUTE_SUFFIX='_standardized_route.json'
def R(p):
 with open(str(p)) as f:return json.load(f)
def H(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def S(x): return hashlib.sha256(x.encode()).hexdigest()
# The manifest digest binds CONTENT, never the workspace's LOCATION. Hashing `source_dir` (as the
# first implementation did) made a finished workspace un-reusable the moment it was copied,
# restored from a backup or mounted at another path: the bytes were identical, yet Stage 7 (and
# Stage 8) refused with "source/template manifest changed". A web layer that archives and restores
# job directories, or mounts them at a different path, cannot live with that (2026-09-30).
# `source_dir` stays in the manifest as provenance; `legacy_digest` keeps the workspaces that were
# produced with the old basis readable, so nothing already on disk has to be re-run.
CONTENT_KEYS=('stage','source_csv_sha256','templates_sha256','records','count')
def content_digest(payload): return S(json.dumps({k:payload.get(k) for k in CONTENT_KEYS},sort_keys=True,separators=(',',':')))
def legacy_digest(payload): return S(json.dumps({k:payload.get(k) for k in CONTENT_KEYS+('source_dir',)},sort_keys=True,separators=(',',':')))
def manifest_digests(payload): return (content_digest(payload),legacy_digest(payload))
def C(x):
 m=Chem.MolFromSmiles(x); return Chem.MolToSmiles(m) if m else None
def templates(p):
 a=[]
 for x in R(p):
  z=x.get('retro_template','').split('>>')
  if len(z)!=2: continue
  q=Chem.MolFromSmarts(z[0]); rs=[Chem.MolFromSmarts(v) for v in z[1].split('.')]; rs=[v for v in rs if v]
  if q:a.append((x.get('type_id'),x.get('reaction_name'),x.get('template_hash'),q,rs))
 if not a:raise ValueError('no usable PaRoutes templates')
 return a
def template_index(T): return {(x[0],x[2]):x[1] for x in T}
def mapping(p):
 d={}
 with open(str(p)) as f:
  for x in csv.DictReader(f):
   k=C(x.get('SMILES',''));v=tuple(sorted(y for y in x.get('sources','').split('|') if y in SYSTEMS))
   if k:d[k]=v
 return d
def classify(s,T):
 ps=s.get('products',[]);rs=s.get('reactants',[])
 if not ps:return None
 p=Chem.MolFromSmiles(ps[0]); rms=[Chem.MolFromSmiles(x) for x in rs]
 if not p:return None
 for t in T:
  if p.HasSubstructMatch(t[3]) and all(any(m and m.HasSubstructMatch(q) for m in rms) for q in t[4]):return t
 return None
def build_stage7_manifest(src,csvp,tpl,out,persist=True):
 src=Path(src);mp=mapping(csvp);rs=[]
 for f in sorted(src.glob('*'+ROUTE_SUFFIX)):
  d=R(f);ss=d.get('steps');sys=mp.get(C(d.get('target_smiles','')),())
  if not isinstance(ss,list) or not ss:raise ValueError('invalid Stage 6 route: '+f.name)
  if not sys:raise ValueError('target source mapping missing/unsupported: '+f.name)
  rs.append({'source_file':f.name,'source_sha256':H(f),'stage5_manifest_sha256':d.get('stage5_manifest_sha256'),'target_smiles':d['target_smiles'],'systems':list(sys),'steps':[{'reaction_smiles':x.get('reaction_smiles'),'reactants':x.get('reactants',[]),'products':x.get('products',[])} for x in ss]})
 m={'stage':'stage7','source_dir':str(src.resolve()),'source_csv_sha256':H(csvp),'templates_sha256':H(tpl),'records':rs,'count':len(rs)};m['manifest_sha256']=content_digest(m);p=Path(out)/'input_manifest.json'
 if p.exists():
  old=R(p)
  if content_digest(old)!=content_digest(m):raise ValueError('Stage 7 source/template manifest changed; archive/reset output before reuse')
  if old.get('manifest_sha256') not in manifest_digests(old):raise ValueError('Stage 7 input_manifest.json hash does not match its own fields (corrupt or hand-edited)')
  return old
 if persist:atomic_json(p,m)
 return m
def _status(v): return v.get('status') if isinstance(v,dict) else v
def good(p,r,m,T=None,strict_enrichment=False):
 try:d=R(p);ss=d.get('steps',[])
 except:return False
 return d.get('source_file')==r['source_file'] and d.get('source_sha256')==r['source_sha256'] and d.get('stage5_manifest_sha256')==r['stage5_manifest_sha256'] and d.get('stage7_manifest_sha256') in manifest_digests(m) and len(ss)==len(r['steps']) and (not strict_enrichment or (isinstance(d.get('binding_energy'),(int,float)) and isinstance(d.get('binding_energy_provenance'),dict))) and all(ss[i].get('reaction_smiles')==x['reaction_smiles'] and ss[i].get('reactants')==x['reactants'] and ss[i].get('products')==x['products'] and isinstance(ss[i].get('paroutes_class'),str) and ss[i]['paroutes_class'] and ss[i].get('paroutes_template_id') and ss[i].get('paroutes_template_hash') and (T is None or (ss[i].get('paroutes_template_id'),ss[i].get('paroutes_template_hash')) in template_index(T) and template_index(T)[(ss[i].get('paroutes_template_id'),ss[i].get('paroutes_template_hash'))]==ss[i].get('paroutes_class')) for i,x in enumerate(r['steps'])) and (not strict_enrichment or all(isinstance(step.get('template_info'),dict) and isinstance(step.get('template_info_provenance'),dict) and isinstance(step['template_info'].get('template_num_examples'),(int,float)) and isinstance(step['template_info'].get('scscore'),(int,float)) for step in ss))
def validate_stage7_output(src,csvp,tpl,out,strict_enrichment=False):
 out=Path(out);r={'input_count':0,'accepted_count':0,'rejected_count':0,'valid_count':0,'missing':[],'invalid':[],'failed':[],'errors':[],'per_system':{x:0 for x in SYSTEMS}}
 try:m=build_stage7_manifest(src,csvp,tpl,out,False)
 except Exception as e:r['errors']=['manifest_error: '+str(e)];return False,r
 if not m['records']:
  # Zero routes is a LEGAL outcome (every molecule already buyable, or Stage 4 extracted
  # nothing). The runner finalizes it as `done` with the empty artifacts; a 'running' state could
  # never satisfy this, so the first run wrote `failed` and every retry repeated that.
  # (9th external review, 2026-09-27.) The three host directories are still required, EMPTY,
  # because Stage 8 reads them unconditionally.
  try:q=R(out/'run_state.json')
  except:q={}
  # Host directories FIRST, state gate second. A stale route file left in a host directory is the
  # actionable failure and it must be NAMED -- checking the state first meant an operator running
  # `validate` after a refused run got `False` with an EMPTY error list, which is exactly how the
  # runner's short circuit hid this. (10th external review, 2026-09-27.)
  for y in SYSTEMS:
   d=out/y
   if not d.is_dir():r['missing'].append(y);continue
   extra=sorted(f.name for f in d.glob('*'+ROUTE_SUFFIX))
   if extra:r['invalid'].append(y+':unexpected_route_files');r.setdefault('unexpected_files',[]).extend(y+'/'+f for f in extra[:10])
  if r['missing'] or r['invalid']:return False,r
  if q.get('status')!='done':r['errors'].append('empty_batch_not_finalized');return False,r
  if q.get('manifest_sha256') not in manifest_digests(m):r['errors'].append('empty_batch_manifest_mismatch');return False,r
  return True,r
 try:doc=R(out/'decisions.json')
 except:doc={}
 # The decisions file must belong to THIS manifest, and the decisions must be RE-DERIVED from
 # the current templates. Trusting the recorded status let a decisions.json that simply says
 # 'rejected' -- with no outputs published at all -- validate as complete, and a decisions file
 # belonging to a different source/template manifest was never noticed.
 # (7th external review, 2026-09-27.)
 if not isinstance(doc,dict) or doc.get('manifest_sha256') not in manifest_digests(m):
  r['errors'].append('decisions_not_bound_to_manifest');return False,r
 ds=doc.get('records')
 if not isinstance(ds,dict):r['errors'].append('invalid_decisions_file');return False,r
 try:T=templates(tpl)
 except Exception as e:r['errors'].append('template_error: '+str(e));return False,r
 for x in m['records']:
  r['input_count']+=1;d=ds.get(x['source_file']);status=_status(d)
  try:
   src_route=R(Path(src)/x['source_file']);ms=[classify(s,T) for s in src_route['steps']]
  except Exception:
   r['invalid'].append(x['source_file']+':unreadable_source');continue
  expected_status='accepted' if all(ms) else 'rejected'
  expected_steps=[{'index':i+1,'classification':(t[1] if t else None),'template_id':(t[0] if t else None),'template_hash':(t[2] if t else None)} for i,t in enumerate(ms)]
  recorded=[s for s in (d.get('steps') or []) if isinstance(s,dict)] if isinstance(d,dict) else []
  recorded_steps=[{k:s.get(k) for k in ('index','classification','template_id','template_hash')} for s in recorded]
  if status not in ('accepted','rejected'):r['missing'].append(x['source_file']);continue
  if status!=expected_status:r['invalid'].append(x['source_file']+':decision');continue
  if recorded_steps!=expected_steps:r['invalid'].append(x['source_file']+':step_evidence');continue
  if status=='rejected':
   if [y for y in x['systems'] if (out/y/x['source_file']).exists()]:r['invalid'].append(x['source_file']+':rejected_but_published')
   r['rejected_count']+=1;continue
  r['accepted_count']+=1
  for y in x['systems']:
   p=out/y/x['source_file']
   if not p.exists():r['missing'].append(y+'/'+x['source_file'])
   elif not good(p,x,m,T,strict_enrichment):r['invalid'].append(y+'/'+x['source_file'])
   else:r['valid_count']+=1;r['per_system'][y]+=1
 # Every published route must belong to a manifest record. The loop above only visits what the
 # manifest EXPECTS, so a file that is not in the manifest at all -- or whose record was
 # rejected -- was invisible here while Stage 8 happily collected it as a candidate. Compare
 # each system directory with the set the manifest implies. (8th external review, 2026-09-27.)
 # EVERY system Stage 8 reads, not only the ones this batch happens to use. Stage 8 always reads
 # the three host directories, so a stale route in an unused one was invisible here and was
 # then counted as a candidate there (a batch using only qupyik reported 1 route while Stage 8
 # collected 2). A system with no accepted record must exist and be EMPTY.
 # (9th external review, 2026-09-27.)
 for y in SYSTEMS:
  d=out/y
  # The directory must EXIST: Stage 8 reads all three unconditionally and reports a missing host
  # directory, so tolerating an absent one here just moved the failure downstream.
  if not d.is_dir():
   r['missing'].append(y); continue
  actual={f.name for f in d.glob('*'+ROUTE_SUFFIX)}
  expected=set()
  for x in m['records']:
   if y in (x.get('systems') or []) and _status(ds.get(x['source_file']))=='accepted': expected.add(x['source_file'])
  extra=sorted(actual-expected)
  if extra:
   r['invalid'].append(y+':unexpected_route_files')
   r.setdefault('unexpected_files',[]).extend(y+'/'+f for f in extra[:10])
  for f in sorted(expected-actual):
   tag=y+'/'+f
   if tag not in r['missing']: r['missing'].append(tag)
 return not(r['errors'] or r['missing'] or r['invalid']) and r['input_count']==r['accepted_count']+r['rejected_count'],r
def run_stage7(src,csvp,tpl,out,lock_root=None,strict_enrichment=False):
 src,out=Path(src),Path(out);out.mkdir(parents=True,exist_ok=True);m=build_stage7_manifest(src,csvp,tpl,out);lock=StageLock((Path(lock_root) if lock_root else out.parent/'.locks')/'stage7-paroutes.lock','stage7-paroutes',m['manifest_sha256']);lock.acquire();rid='stage7-%d'%int(time.time()*1000)
 try:
  write_run_state(out/'run_state.json',{'run_id':rid,'pid':os.getpid(),'manifest_sha256':m['manifest_sha256'],'status':'running','started_at':time.time()})
  # Stage 8 reads the three host directories unconditionally: create them even when this batch
  # uses none of them (or has no routes at all), or Stage 8 fails on a missing host directory.
  # (9th external review, 2026-09-27.)
  for _sy in SYSTEMS:(out/_sy).mkdir(parents=True,exist_ok=True)
  if not m['records']:
   # Zero routes is a LEGAL outcome. An empty manifest can never satisfy a validator that
   # requires `done`, so writing 'running' then validating wrote 'failed' on the first run and
   # on every retry afterwards (the empty-batch interlock). Finalize here instead.
   _report={'input_count':0,'accepted_count':0,'rejected_count':0,'valid_count':0,'missing':[],'invalid':[],'failed':[],'errors':[],'per_system':{x:0 for x in SYSTEMS}}
   atomic_json(out/'decisions.json',{'manifest_sha256':m['manifest_sha256'],'records':{}})
   atomic_json(out/'progress.json',{'assigned':0,'processed':0,'accepted':0,'rejected':0,'failed':0,'updated_at':time.time()})
   atomic_json(out/'validation.json',_report)
   write_run_state(out/'run_state.json',{'run_id':rid,'pid':os.getpid(),'manifest_sha256':m['manifest_sha256'],'status':'done','validation':_report,'finished_at':time.time()})
   # ...but a finalized EMPTY batch is still a state someone must have vouched for. Returning True
   # here without consulting the validator certified a state the validator REFUSES: a stale route
   # file left in a host directory made `run_stage7` succeed while `validate_stage7_output` failed,
   # and Stage 8 then counted that stale route as a candidate (1 candidate for a batch with ZERO
   # routes). `run` and `validate` must never disagree. (10th external review, 2026-09-27.)
   ok,r=validate_stage7_output(src,csvp,tpl,out,strict_enrichment)
   atomic_json(out/'validation.json',r)
   write_run_state(out/'run_state.json',{'run_id':rid,'pid':os.getpid(),'manifest_sha256':m['manifest_sha256'],'status':'done' if ok else 'failed','validation':r,'finished_at':time.time()})
   return ok,r
  T=templates(tpl);ds={};n=a=0
  for x in m['records']:
   d=R(src/x['source_file']);ms=[classify(s,T) for s in d['steps']];n+=1
   evidence=[{'index':i+1,'reaction_smiles':s.get('reaction_smiles'),'classification':t[1] if t else None,'template_id':t[0] if t else None,'template_hash':t[2] if t else None,'reason':'matched' if t else 'no_matching_paroutes_template'} for i,(s,t) in enumerate(zip(d['steps'],ms))]
   if not all(ms):ds[x['source_file']]={'status':'rejected','steps':evidence};continue
   ds[x['source_file']]={'status':'accepted','steps':evidence};a+=1
   for sy in x['systems']:
    z=json.loads(json.dumps(d))
    if strict_enrichment:
     from stage7_enrichment import build_template_lookup,build_binding_map,enrich_route
     if 'lookup' not in locals(): lookup=build_template_lookup(); maps={}
     if sy not in maps: maps[sy]=build_binding_map(sy)
     z=enrich_route(z,sy,lookup,maps[sy])
    z.update({'source_file':x['source_file'],'source_sha256':x['source_sha256'],'stage5_manifest_sha256':x['stage5_manifest_sha256'],'stage7_manifest_sha256':m['manifest_sha256']})
    for s,t in zip(z['steps'],ms):s.update({'paroutes_class':t[1],'paroutes_template_id':t[0],'paroutes_template_hash':t[2]})
    atomic_json(out/sy/x['source_file'],z)
  atomic_json(out/'decisions.json',{'manifest_sha256':m['manifest_sha256'],'records':ds});atomic_json(out/'progress.json',{'assigned':len(m['records']),'processed':n,'accepted':a,'rejected':n-a,'failed':0,'updated_at':time.time()});ok,r=validate_stage7_output(src,csvp,tpl,out,strict_enrichment);atomic_json(out/'validation.json',r);write_run_state(out/'run_state.json',{'run_id':rid,'pid':os.getpid(),'manifest_sha256':m['manifest_sha256'],'status':'done' if ok else 'failed','validation':r,'finished_at':time.time()});return ok,r
 finally:lock.release()
