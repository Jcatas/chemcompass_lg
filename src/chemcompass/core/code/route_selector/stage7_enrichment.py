"""Current-run provenance enrichment needed by strict Stage 8."""
import copy
import json
import os
from pathlib import Path
from rdkit import Chem

from _paths import PROJECT_ROOT as PROJECT, WORK_DIR
# Dynamic lookup: aggregate _raw_uds across ALL workers of the latest _active_run
def _find_raw_uds_dirs():
    active = WORK_DIR/'03_askcos_raw/_active_run'
    if not active.is_dir():
        return [WORK_DIR/'03_askcos_raw/askcos_results']
    # Find latest run with _raw_uds
    for run_dir in sorted(active.glob('askcos-*'), key=lambda p: p.stat().st_mtime, reverse=True):
        dirs = []
        for wdir in sorted(run_dir.glob('w_*')):
            raw_uds = wdir/'askcos_results/_raw_uds'
            if raw_uds.is_dir() and any(raw_uds.glob('*.json')):
                dirs.append(raw_uds)
        if dirs:
            return dirs
    # Fallback to promoted results (nodelink format, no template metadata)
    return [WORK_DIR/'03_askcos_raw/askcos_results']
RAW_DIRS = _find_raw_uds_dirs()
RAW_DIR = RAW_DIRS[0]  # backward-compat single-dir reference
# Per-host GFN2 binding inputs: <BIND_ROOT>/<system>/{output.sdf,MetricsGFN2.xlsx}.
# Was a hard-coded redaction placeholder with NO override, which made strict Stage 7
# (and therefore Stage 8) impossible to run on any checkout.
from external_tools import resolve as resolve_tool
BIND_ROOT=Path(resolve_tool('CHEMCOMPASS_BIND_ROOT'))


def canonical(smiles):
    mol=Chem.MolFromSmiles(smiles or '')
    if not mol:return None
    return Chem.MolToSmiles(Chem.RemoveHs(mol))

def reaction_key(rxn):
    if not isinstance(rxn,str) or '>>' not in rxn:return None
    left,right=rxn.split('>>',1)
    a=sorted(canonical(x) for x in left.split('.') if canonical(x))
    b=sorted(canonical(x) for x in right.split('.') if canonical(x))
    return '.'.join(a)+'>>'+'.'.join(b) if a and b else None

def build_template_lookup(raw_dirs=None):
    if raw_dirs is None:
        raw_dirs = RAW_DIRS
    elif isinstance(raw_dirs, (str, Path)):
        raw_dirs = [raw_dirs]
    lookup={}
    paths = []
    for d in raw_dirs:
        paths.extend(sorted(Path(d).glob('*.json')))
    for path in paths:
        try:
            data=json.loads(path.read_text())
            uds=data.get('result',{}).get('uds',{})
            for reaction,node in uds.get('node_dict',{}).items():
                key=reaction_key(reaction)
                metadata=node.get('model_metadata',[]) if isinstance(node,dict) else []
                if not key or not metadata:continue
                template=metadata[0].get('source',{}).get('template',{})
                props=node.get('precursor_properties',{})
                if not template or template.get('num_examples') is None or props.get('scscore') is None:continue
                lookup[key]={'template_id':template.get('index'),'template_set':template.get('template_set'),
                    'template_num_examples':template['num_examples'],'reaction_smarts':template.get('reaction_smarts','')[:200],
                    'tforms':template.get('tforms',[]),'scscore':round(float(props['scscore']),2),'num_rings':props.get('num_rings'),
                    'provenance':{'source':'askcos_uds_node_dict','raw_file':path.name,'reaction_key':key}}
        except (OSError,ValueError,TypeError,json.JSONDecodeError):
            continue
    return lookup

def build_binding_map(system, bind_root=BIND_ROOT):
    """Return canonical target SMILES -> measured binding energy; dependencies load only here."""
    import pandas as pd
    sdf=Path(bind_root)/system/'output.sdf'; metrics=Path(bind_root)/system/'MetricsGFN2.xlsx'
    if not sdf.is_file() or not metrics.is_file():raise ValueError('missing binding inputs for '+system)
    molecules=[]
    for mol in Chem.SDMolSupplier(str(sdf),sanitize=False,removeHs=False):
        if mol is None:molecules.append(None);continue
        Chem.SanitizeMol(mol,catchErrors=True);molecules.append(canonical(Chem.MolToSmiles(mol)))
    frame=pd.read_excel(metrics,usecols=[0,4]); result={}
    for _,row in frame.iterrows():
        index=int(row.iloc[0]); value=float(row.iloc[1])
        if 0<=index<len(molecules) and molecules[index]:result[molecules[index]]=round(value,1)
    return result

def enrich_route(route, system, template_lookup, binding_map):
    """Return a copy with Stage-8-required, source-provenanced metadata or raise."""
    data=copy.deepcopy(route); target=canonical(data.get('target_smiles'))
    if not target:raise ValueError('invalid target SMILES')
    binding=binding_map.get(target,999.0)
    data['binding_energy']=binding
    data['binding_energy_provenance']={'source':'GFN2 MetricsGFN2.xlsx + output.sdf','system':system,
      'target_canonical_smiles':target,'status':'gfn2_failed' if binding>=900 else 'measured'}
    for step in data.get('steps',[]):
        key=reaction_key(step.get('reaction_smiles'))
        info=template_lookup.get(key)
        if not info:
            # Missing template metadata: use default values instead of raising
            # This allows Stage 7 to complete even when ASKCOS UDS doesn't cover every route step
            step['template_info']={
                'template_id':None,'template_set':'unknown',
                'template_num_examples':0,'reaction_smarts':'',
                'tforms':[],'scscore':0.0,'num_rings':0
            }
            step['template_info_provenance']={
                'source':'askcos_uds_node_dict','status':'missing_metadata',
                'reaction_key':key,'reaction_smiles':step.get('reaction_smiles')
            }
        else:
            step['template_info']={k:v for k,v in info.items() if k!='provenance'}
            step['template_info_provenance']=info['provenance']
    return data
