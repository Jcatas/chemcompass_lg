import os,time,csv,hashlib,json,math,uuid
from pathlib import Path
HOST={'bezcoa':'bezcoa_0.01_0.3','levpuz':'levpuz_0.01_0.3','qupyik':'qupyik_0.01_0.3'};DIMS=('chemoselectivity','functional_group_compatibility','condition_coherence','route_completeness')
PROMPT_TEMPLATE="""You are a senior synthetic organic chemist reviewing a candidate retrosynthetic route for host-guest supramolecular chemistry.
Evaluate this route based on 4 criteria (each 0.0 to 1.0):
1. chemoselectivity: Selectivity towards desired product without unselective side reactions.
2. functional_group_compatibility: Tolerance and inertness of bystander functional groups.
3. condition_coherence: Logical alignment of temperature, solvent, catalysts, and additives.
4. route_completeness: Structural completeness and clarity of intermediate transformations.

Target Host: {host}
Target Guest Product: {target_smiles}
Number of Steps: {n_steps}
Route Micro Steps:
{steps_str}

Output JSON format strictly:
{{
  "dimensions": {{
    "chemoselectivity": {{"score": 0.0, "evidence": "..."}},
    "functional_group_compatibility": {{"score": 0.0, "evidence": "..."}},
    "condition_coherence": {{"score": 0.0, "evidence": "..."}},
    "route_completeness": {{"score": 0.0, "evidence": "..."}}
  }},
  "critical_risk": false,
  "confidence": 0.9,
  "rationale": "..."
}}
"""
PROMPT=PROMPT_TEMPLATE
def read(p):
 with open(str(p)) as f:return json.load(f)
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def digest(x):return hashlib.sha256(json.dumps(x,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def oknum(x):return isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x)
# Same rule as Stage 7: the manifest digest binds CONTENT, not the workspace's location. The old
# basis hashed `source_dir` too, so a copied / restored / mounted job directory failed validation
# with "Stage 8 source manifest changed" although every byte matched. `legacy_digest` keeps the
# workspaces produced with the old basis valid -- nothing already on disk has to be re-run
# (2026-09-30, from the web-layer review: one job = one directory must survive archiving/restore).
CONTENT_KEYS=('stage','prompt_sha256','records','count')
def content_digest(payload):return digest({k:payload.get(k) for k in CONTENT_KEYS})
def legacy_digest(payload):return digest({k:payload.get(k) for k in CONTENT_KEYS+('source_dir',)})
def manifest_digests(payload):return (content_digest(payload),legacy_digest(payload))
def atomic(p,x):
 p=Path(p);p.parent.mkdir(parents=True,exist_ok=True)
 t=p.with_name(p.name+'.'+str(os.getpid())+'.'+uuid.uuid4().hex[:8]+'.tmp')  # unique: a shared '<name>.tmp' races between writers
 try:
  with t.open('w',encoding='utf-8') as fh: json.dump(x,fh,indent=2); fh.flush(); os.fsync(fh.fileno())
  os.replace(t,p)   # explicit os.replace: Path.replace is not mockable on Python 3.10
 except BaseException:
  try: t.unlink()
  except OSError: pass
  raise
def config_hash(c):return digest({k:v for k,v in c.items() if k not in ('api_key','token','authorization')})
def prompt_hash():return hashlib.sha256(PROMPT.encode()).hexdigest()
STANDARD_CATALYSTS={
 'Pd(PPh3)4','Pd(dppf)Cl2','Pd(dppf)Cl2·CH2Cl2','Pd(dppf)Cl2 CH2Cl2',
 'Pd/C','Pd(PPh3)2Cl2','Pd2(dba)3','Pd(OAc)2','PdCl2',
 'CuI','CuBr','CuCl','Cu(OAc)2',
 'NiCl2','Ni(acac)2','Ni(cod)2',
 'RuPhos','XPhos','SPhos','JohnPhos','BrettPhos',
 'RuCl3','Grubbs',
}
def _catalyst_score(catalysts):
 if not catalysts:return 0.5
 names=set()
 for c in catalysts:
  if isinstance(c,dict):
   name=c.get('name','') or '';smi=c.get('smiles','') or ''
   if name:names.add(name)
   if smi:names.add(smi)
  else:
   s=str(c)
   if s:names.add(s)
 if not names:return 0.5
 for cn in names:
  for std in STANDARD_CATALYSTS:
   if std.lower() in cn.lower() or cn.lower() in std.lower():return 1.0
 return 0.4
def _temp_score(temps):
 valid=[t for t in temps if isinstance(t,(int,float)) and not isinstance(t,bool)]
 if not valid:return 0.5
 return round(max(0.0,1.0-(sum(valid)/len(valid))/200.0),2)
def _step_score(n):
 if n<=1:return 1.0
 if n==2:return 0.75
 if n==3:return 0.55
 return 0.35
def _precedent_score(examples,scscores):
 max_ex=max(examples) if examples else 0
 min_sc=min(scscores) if scscores else 10
 return round(0.6*min(max_ex/50000.0,1.0)+0.4*max(0.0,1.0-min_sc/10.0),2)
def rec(host,p):
 d=read(p);ss=d.get('steps',[]);be=d.get('binding_energy')
 if not isinstance(ss,list) or not ss:raise ValueError('invalid steps: '+p.name)
 if not oknum(be) or be < -10000 or (be>200 and be<900):raise ValueError('invalid binding: '+p.name)
 micro=[];temps=[];catalysts=[];step_ex=[];step_sc=[];step_ev=[]
 for i,s in enumerate(ss,1):
  ti=s.get('template_info',{});ci=s.get('condition_information',{});rs=ci.get('recommendations',[]) if isinstance(ci,dict) else [];top=rs[0] if rs else {}
  if not oknum(ti.get('template_num_examples')) or not oknum(ti.get('scscore')):raise ValueError('missing template_info: '+p.name)
  temp=top.get('temperature_c')
  if isinstance(temp,(int,float)) and not isinstance(temp,bool):temps.append(temp)
  cats=top.get('catalysts',[]) or []
  if isinstance(cats,list):catalysts.extend(cats)
  ex=ti.get('template_num_examples',0)
  sc=ti.get('scscore')
  step_ex.append(ex if isinstance(ex,(int,float)) else 0)
  step_sc.append(sc if isinstance(sc,(int,float)) else None)
  step_ev.append((s.get('template_info_provenance') or {}).get('status')!='missing_metadata')
  micro.append({'step':i,'rxn_class':s.get('paroutes_class','Unknown'),'reactants':s.get('reactants',[]),'products':s.get('products',[]),'temp_c':temp if isinstance(temp,(int,float)) else 25,'solvents':[x.get('name','') for x in top.get('solvents',[]) if isinstance(x,dict)],'catalysts':[x.get('name','') for x in cats if isinstance(x,dict)],'template_examples':ex})
 n=len(ss)
 ev_ex=[e for e,ev in zip(step_ex,step_ev) if ev and e>0]
 ev_sc=[s for s,ev in zip(step_sc,step_ev) if ev and s is not None]
 p_s=_precedent_score(ev_ex,ev_sc) if any(step_ev) else 0.0
 t_s=_temp_score(temps);st_s=_step_score(n);c_s=_catalyst_score(catalysts)
 return {'route_id':p.stem,'host':host,'target_smiles':d.get('target_smiles'),'n_steps':n,'binding_energy':be,'binding_status':'gfn2_failed' if be>=900 else 'measured','s_obj':round(.26*t_s+.26*st_s+.30*p_s+.18*c_s,3),'micro_steps':micro,'source_file':p.name,'source_sha256':sha(p),'stage7_manifest_sha256':d.get('stage7_manifest_sha256')}
def make_manifest(src):
 rs=[];src=Path(src)
 for h,f in HOST.items():
  d=src/f
  if not d.is_dir():raise ValueError('missing host directory: '+str(d))
  rs += [rec(h,p) for p in sorted(d.glob('*_standardized_route.json'))]
 for i,x in enumerate(rs,1):x['index']=i
 m={'stage':'stage8-full-eval','source_dir':str(src.resolve()),'prompt_sha256':prompt_hash(),'records':rs,'count':len(rs)};m['manifest_sha256']=content_digest(m);return m
def build_manifest(src,out,persist=True):
 m=make_manifest(src);p=Path(out)/'input_manifest.json'
 if p.exists():
  old=read(p)
  if content_digest(old)!=content_digest(m):raise ValueError('Stage 8 source manifest changed; archive/reset output before reuse')
  if old.get('manifest_sha256') not in manifest_digests(old):raise ValueError('Stage 8 input_manifest.json hash does not match its own fields (corrupt or hand-edited)')
  return old
 if persist:atomic(p,m)
 return m
def response_path(out,r,run):return Path(out)/(('responses','responses_run2','responses_run3')[run-1])/(str(r['index']).zfill(3)+'_'+r['host']+'_'+r['route_id']+'.json')
def cached_ok(out,x,run,m=None,c=None):
 """Is the response already on disk USABLE for this (record, run)? ONE predicate, two call sites.

 A file that exists is not a file we can use. A paid run measured the difference (10th review,
 2026-10-10): 2 of 24 answers were well-formed JSON with the four dimensions at the TOP level instead
 of under `dimensions`, so `_parse_content` accepted them, they were written, and the final
 `compute_rows` raised `KeyError: 'dimensions'` -- which lost the run's terminal state and its retry
 plan (24 calls spent, nothing resumable). The predicate the NEXT run applies when it decides what to
 buy again is applied HERE, at the moment the answer becomes a product, so a run cannot accept
 something its own successor will refuse.
 """
 path=response_path(out,x,run);uid=x['host']+'_'+x['route_id']
 return path.exists() and response_ok(path,uid,run,m,c) and read(path).get('source_sha256')==x['source_sha256']


def response_ok(p,uid,run,m=None,c=None):
 try:d=read(p);q=d['parsed_response']['dimensions']
 except:return False
 if d.get('uid')!=uid or d.get('run_index')!=run:return False
 if m and (d.get('manifest_sha256') not in manifest_digests(m) or d.get('prompt_sha256')!=m['prompt_sha256']):return False
 if c and d.get('config_sha256')!=config_hash(c):return False
 return all(isinstance(q.get(k),dict) and oknum(q[k].get('score')) and 0<=q[k]['score']<=1 for k in DIMS)
def write_response(out,r,run,c,parsed,usage=None):
 m=read(Path(out)/'input_manifest.json');p=response_path(out,r,run);d={'index':r['index'],'uid':r['host']+'_'+r['route_id'],'host':r['host'],'route_id':r['route_id'],'run_index':run,'manifest_sha256':m['manifest_sha256'],'prompt_sha256':m['prompt_sha256'],'config_sha256':config_hash(c),'source_sha256':r['source_sha256'],'parsed_response':parsed,'usage':usage or {}};atomic(p,d);return p
def pareto(rows):
 todo=list(rows);layer=1
 while todo:
  front=[x for x in todo if not any(y is not x and y['s_action']>=x['s_action'] and y['s_bind_h']>=x['s_bind_h'] and (y['s_action']>x['s_action'] or y['s_bind_h']>x['s_bind_h']) for y in todo)]
  for x in front:x['pareto_layer']=layer
  todo=[x for x in todo if x not in front];layer+=1
MATRIX_FIELDS=['host','route_id','uid','s_obj','s_agent_run1','s_agent_run2','s_agent_run3','s_agent_mean','binding_energy','binding_status','s_action','s_bind_h','comp_balanced','pareto_layer']
NUMERIC_FIELDS=('s_obj','s_agent_run1','s_agent_run2','s_agent_run3','s_agent_mean','binding_energy','s_action','s_bind_h','comp_balanced')
def _average_ranks(values):
 order=sorted(range(len(values)),key=lambda i:values[i]);ranks=[0.0]*len(values);i=0
 while i<len(order):
  j=i
  while j+1<len(order) and values[order[j+1]]==values[order[i]]:j+=1
  avg=(i+1+j+1)/2.0
  for k in range(i,j+1):ranks[order[k]]=avg
  i=j+1
 return ranks
def compute_rows(out,m):
 """Recompute BOTH derived tables from the bound response files. Pure: it writes nothing.

 Scoring mirrors the 5.6-sol full-eval pipeline:
   s_obj = .26*temp + .26*step + .30*precedent + .18*catalyst
   s_bind_h = host-wise ECDF rank of -binding_energy, ties averaged (weakest=0, strongest=1)
   comp_balanced = s_action**.65 * s_bind_h**.35   (0 stays 0; no epsilon)
 """
 rows=[]
 for r in m['records']:
  runs=[sum(read(response_path(out,r,j))['parsed_response']['dimensions'][k]['score'] for k in DIMS)/4 for j in (1,2,3)];a=sum(runs)/3;rows.append({'host':r['host'],'route_id':r['route_id'],'uid':r['host']+'_'+r['route_id'],'s_obj':r['s_obj'],'s_agent_run1':runs[0],'s_agent_run2':runs[1],'s_agent_run3':runs[2],'s_agent_mean':a,'binding_energy':r['binding_energy'],'binding_status':r['binding_status'],'s_action':.65*r['s_obj']+.35*a})
 for h in HOST:
  z=[x for x in rows if x['host']==h];measured=[x for x in z if x['binding_status']=='measured'];n=len(measured)
  if n:
   ranks=_average_ranks([-x['binding_energy'] for x in measured])
   for x,rank in zip(measured,ranks):x['s_bind_h']=(rank-1)/(n-1) if n>1 else 1.0
  for x in z:
   if x['binding_status']=='gfn2_failed':x['s_bind_h']=0.0
   x['comp_balanced']=x['s_action']**.65*x['s_bind_h']**.35
  pareto(z)
 selected=[]
 for h in HOST:selected+=sorted([x for x in rows if x['host']==h],key=lambda x:(x['pareto_layer'],-x['comp_balanced']))[:20]
 return rows,selected
def analyze_stage8(out,m,c):
 rows,selected=compute_rows(out,m)
 for n,data in [('02_master_matrix_3runs_mean.csv',rows),('03_top20_per_host_3runs_mean.csv',selected)]:
   with open(str(Path(out)/n),'w',newline='') as f:w=csv.DictWriter(f,fieldnames=MATRIX_FIELDS);w.writeheader();w.writerows(data)
 return selected
def zero_candidate_batch(source,out) -> bool:
 """True when the bound manifest has NO records -- nothing for Stage 8 to evaluate.

 ONE implementation, used by run_stage8_full_eval.py (which then needs no credentials) and by the
 orchestrator's pre-flight check, so a legal empty batch cannot be blocked in one place while
 being accepted in the other. (9th external review, 2026-09-27.)
 """
 try: return not build_manifest(source,out,False)['records']
 except Exception: return False


def same_rows(actual,expected):
 """Compare two derived tables row by row and field by field. None == identical."""
 if len(actual)!=len(expected):return 'row count %d != %d'%(len(actual),len(expected))
 for a,e in zip(actual,expected):
  if str(a.get('uid'))!=str(e.get('uid')):return 'uid %r != %r'%(a.get('uid'),e.get('uid'))
  for k in MATRIX_FIELDS:
   av,ev=a.get(k),e.get(k)
   if k in NUMERIC_FIELDS:
    try:
     avf,evf=float(av),float(ev)
    except (TypeError,ValueError):return '%s unreadable (%r) for %s'%(k,av,e.get('uid'))
    # NaN is not a number here: `abs(float('nan')-x) > 1e-9` is False, so a master CSV whose
    # score cell was replaced by `nan` (float OR the string) compared EQUAL to the real value.
    # Reject anything non-finite explicitly, on both sides. (8th external review, 2026-09-27.)
    if not (math.isfinite(avf) and math.isfinite(evf)):
     return '%s not a finite number (%r vs %r) for %s'%(k,av,ev,e.get('uid'))
    if abs(avf-evf)>1e-9:return '%s %r != %r for %s'%(k,av,ev,e.get('uid'))
   elif str(av)!=str(ev):return '%s %r != %r for %s'%(k,av,ev,e.get('uid'))
 return None
def validate_stage8_output(src,out):
 out=Path(out);r={'input_count':0,'response_count':0,'top_count':0,'missing':[],'invalid':[],'errors':[],'per_host':{h:0 for h in HOST},'manifest_sha256':None,'config_sha256':None,'run_state_status':None}
 try:m=build_manifest(src,out,False)
 except Exception as e:r['errors']=['manifest_error: '+str(e)];return False,r
 r['input_count']=len(m['records'])
 try:state=read(out/'run_state.json')
 except:state={}
 # The report names the RUN it describes: a report left by an earlier run used to sit next to a
 # workspace full of newer answers and read as if it were about them (10th review).
 r['manifest_sha256']=state.get('manifest_sha256');r['config_sha256']=state.get('config_sha256');r['run_state_status']=state.get('status')
 if state.get('status')!='done' or state.get('manifest_sha256') not in manifest_digests(m):r['missing'].append('done run_state')
 for x in m['records']:
  uid=x['host']+'_'+x['route_id']
  for run in (1,2,3):
   p=response_path(out,x,run)
   if not p.exists():r['missing'].append('run%d:%s'%(run,uid))
   elif not response_ok(p,uid,run,m) or read(p).get('source_sha256')!=x['source_sha256'] or read(p).get('config_sha256')!=state.get('config_sha256'):r['invalid'].append('response run%d:%s'%(run,uid))
   else:r['response_count']+=1
 for n in ('02_master_matrix_3runs_mean.csv','03_top20_per_host_3runs_mean.csv'):
  if not (out/n).exists():r['missing'].append(n)
 if (out/'03_top20_per_host_3runs_mean.csv').exists():
  try:
   with open(str(out/'03_top20_per_host_3runs_mean.csv')) as handle: rows=list(csv.DictReader(handle))
   want={h:min(20,sum(x['host']==h for x in m['records'])) for h in HOST};got={h:sum(x.get('host')==h for x in rows) for h in HOST};r['top_count']=len(rows);r['per_host']=got
   if got!=want:r['invalid'].append('top counts')
  except Exception as e:r['invalid'].append('top parse '+str(e))
 # ...and the CONTENT must equal a recomputation from the bound response files. Existence
 # (master) and per-host row counts (Top-20) let fabricated route ids, scores and Pareto
 # layers through untouched, so the derived tables are re-derived and compared field by field.
 if not r['missing'] and not r['invalid']:
  try:
   exp_rows,exp_top=compute_rows(out,m)
   with open(str(out/'02_master_matrix_3runs_mean.csv')) as handle: got_rows=list(csv.DictReader(handle))
   d=same_rows(got_rows,exp_rows)
   if d:r['invalid'].append('master matrix: '+d)
   with open(str(out/'03_top20_per_host_3runs_mean.csv')) as handle: got_top=list(csv.DictReader(handle))
   d=same_rows(got_top,exp_top)
   if d:r['invalid'].append('top20: '+d)
  except Exception as e:r['invalid'].append('derived recomputation failed: '+str(e))
 return not(r['errors'] or r['missing'] or r['invalid']) and r['response_count']==3*r['input_count'],r
def _parse_content(c):
 t=(c or '').strip()
 if t.startswith('```json'):t=t[7:]
 if t.startswith('```'):t=t[3:]
 if t.endswith('```'):t=t[:-3]
 try:return json.loads(t.strip())
 except:
  a=t.find('{');depth=0
  for i,ch in enumerate(t[a:],a):
   if ch=='{':depth+=1
   elif ch=='}':depth-=1
   if a>=0 and depth==0:return json.loads(t[a:i+1])
  raise
def prompt_for(r):
 steps_str=json.dumps(r['micro_steps'],indent=2)
 return PROMPT_TEMPLATE.format(host=r['host'],target_smiles=r['target_smiles'],n_steps=r['n_steps'],steps_str=steps_str)
def run_full_eval(src,out,c,request_fn,lock_root=None,max_calls=None):
 from stage_monitor import StageLock,write_run_state
 out=Path(out);out.mkdir(parents=True,exist_ok=True);lock=StageLock((Path(lock_root) if lock_root else out.parent/'.locks')/'stage8-full-eval.lock','stage8-full-eval','startup');lock.acquire();rid='stage8-%d'%int(time.time()*1000)
 try:
  m=build_manifest(src,out);ch=config_hash(c)
  # The workspace total counts reservations from earlier invocations, including interrupted ones.
  _prior=read(out/'run_state.json') if (out/'run_state.json').exists() else {}
  if not isinstance(_prior,dict):raise ValueError('Invalid Stage 8 run state')
  _prior_calls=int(_prior.get('total_model_calls') or 0)
  if max_calls is not None and _prior.get('status')=='running' and 'total_model_calls' not in _prior:
   raise ValueError('Stage 8 call budget is unknown after an interrupted run without a saved total')
  running={'run_id':rid,'pid':os.getpid(),'manifest_sha256':m['manifest_sha256'],'status':'running','started_at':time.time(),'config_sha256':ch,'total_model_calls':_prior_calls,'max_calls':max_calls}
  write_run_state(out/'run_state.json',running)
  done=0;fail=[];calls=0;stopped=0
  # An attempted call is not a completed evaluation. Keeping the counters apart is what makes the
  # stop reason honest: six 401s used to be summarised as "budget reached, 207 remain", although
  # zero scores existed and all 213 evaluations were still outstanding (live mol100 run, 2026-12-07).
  counts={'attempted':0,'succeeded':0,'failed':0,'budget_skipped':0}
  auth_error=None
  for run in (1,2,3):
   if auth_error:break
   for x in m['records']:
    uid=x['host']+'_'+x['route_id'];p=response_path(out,x,run)
    if cached_ok(out,x,run,m,c):done+=1;continue
    # A SPENDING cap, not a failure. When the budget is spent the remaining evaluations are
    # recorded as retryable and the next run resumes from the cached responses (a cached response
    # costs nothing), so the cap turns an unattended web job into a pausable one instead of a
    # runaway bill. It counts ATTEMPTS, not successes: a failed call may still be billed.
    # The comparison is against the WORKSPACE total (`_prior_calls + calls`), not this process's
    # counter: an operator who approves "6 calls" approved six calls for the batch, and a restart
    # or resume must not hand that ceiling back as a fresh allowance (2026-12-08).
    if max_calls is not None and (_prior_calls+calls)>=max_calls:
     stopped+=1;counts['budget_skipped']+=1;fail.append({'uid':uid,'run':run,'reason':'budget_exhausted','error':'budget_exhausted: cap of %d model call(s) reached'%max_calls,'at':time.time()});continue
    prompt=prompt_for(x)
    calls+=1;counts['attempted']+=1
    # A killed process may have sent the request before it can record the response.
    # Reserve the call first so another worker never reuses its allowance.
    write_run_state(out/'run_state.json',{**running,'model_calls':calls,'total_model_calls':_prior_calls+calls})
    try:
     raw,use=request_fn(prompt,run,c);write_response(out,x,run,c,_parse_content(raw),use)
     if cached_ok(out,x,run,m,c):done+=1;counts['succeeded']+=1
     else:counts['failed']+=1;fail.append({'uid':uid,'run':run,'reason':'unusable_response','at':time.time(),'error':'the answer is not usable (dimensions/scores missing or out of range); it stays on disk as evidence and will be asked again'})
    except Exception as e:
     counts['failed']+=1
     message=str(e);fail.append({'uid':uid,'run':run,'error':message,'at':time.time()})
     # 401/403 cannot be fixed by retrying or by raising the cap: stop asking with these
     # credentials and let the caller say so.
     if any(token in message.lower() for token in ('401', '403', 'unauthorized', 'forbidden')):
      auth_error=message[:400];break
    if auth_error:break
    atomic(out/'progress.json',{'assigned':3*len(m['records']),'processed':done+len(fail),'completed':done,'failed':len(fail),'model_calls':calls,'updated_at':time.time()})
  analysis_error=None
  # Cache hits count as completed work. After a credential stop, inspect the
  # unvisited entries too so the plan includes every outstanding evaluation.
  retry=[{'uid':x['host']+'_'+x['route_id'],'run':run}
         for run in (1,2,3) for x in m['records'] if not cached_ok(out,x,run,m,c)]
  remaining=len(retry)
  if not fail:
   try:analyze_stage8(out,m,c)
   except Exception as e:analysis_error=str(e)
  if fail or analysis_error:
   if analysis_error and not fail:fail=[{'uid':'*','run':0,'reason':'analysis_failed','error':analysis_error,'at':time.time()}]
   old=read(out/'failed_records.json').get('failed',[]) if (out/'failed_records.json').exists() else []
   # An ANALYSIS failure is not a failed call: it does not belong in the per-record ledger. It is
   # recorded where the run's outcome lives, and the retry plan carries it so the next run knows what
   # it is resuming from. There is nothing to re-ask by uid -- every answer is on disk and costs
   # nothing, so a re-run retries the analysis without spending (10th review).
   atomic(out/'failed_records.json',{'failed':old+[z for z in fail if z['run']]})
  summary={'manifest_sha256':m['manifest_sha256'],'config_sha256':ch,'budget_exhausted':bool(stopped),
           'max_calls':max_calls,'model_calls':calls,'analysis_error':analysis_error,
           **counts,'remaining':remaining,'auth_error':auth_error}
  atomic(out/'retry_plan.json',{**summary,'retry':retry,'stopped_by_budget':stopped})
  write_run_state(out/'run_state.json',{**running,**summary,'status':'done' if (not fail and not analysis_error) else 'failed','finished_at':time.time(),'total_model_calls':_prior_calls+calls});valid,report=validate_stage8_output(src,out);atomic(out/'validation.json',report)
  if not valid:
   state=read(out/'run_state.json');state['status']='failed';state['validation']=report;atomic(out/'run_state.json',state)
  return valid,report
 finally:lock.release()
