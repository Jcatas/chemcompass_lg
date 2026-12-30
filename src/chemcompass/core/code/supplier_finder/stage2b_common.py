"""Shared Stage 2b supplier-scan contracts: immutable CAS manifests and safe checkpoints."""
from __future__ import annotations
import hashlib, json, os, shlex, uuid
from datetime import datetime, timezone
from pathlib import Path

UNRESOLVED = {"blocked", "transient_error", "parse_error"}
# A fallback lookup that failed TRANSIENTLY (or whose page we could not parse) is not a finished
# lookup: it must be re-queried. `blocked` is not retried automatically -- the anti-ban policy
# forbids hammering a site that refused us. (9th external review, 2026-09-27.)
RETRYABLE_STATUSES = frozenset({"transient_error", "parse_error"})
# How many scan LAUNCHES one CAS may consume before it stops being retried automatically and
# becomes an explicit operator decision. The scanner already retries 3 times with backoff within
# a launch, so this bounds the total without hammering the site.
MAX_SCAN_ATTEMPTS = 3

def _sha256_bytes(data: bytes) -> str: return hashlib.sha256(data).hexdigest()
def _atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique temp name: a shared `<name>.tmp` races when two writers target one directory.
    temp=path.with_name(path.name+'.'+str(os.getpid())+'.'+uuid.uuid4().hex[:8]+'.tmp')
    fd=None
    try:
        with temp.open('w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True); fh.flush(); os.fsync(fh.fileno())
        # Explicit os.replace, never Path.replace: on Python 3.10 pathlib captures os.replace in
        # its _accessor, so patching os.replace does not intercept Path.replace and the failure
        # path of this atomic write cannot be tested there (gate item 7).
        os.replace(temp, path)
    except BaseException:
        try: temp.unlink()
        except OSError: pass
        raise

def cas_manifest_payload(cas_json: Path | str, suppliers_dir: Path | str) -> dict:
    """The batch manifest as PURE DATA -- no disk write, ever.

    Split out of ``build_cas_manifest()`` in the 14th external review (2026-09-28): the writer is
    fine for a stage that OWNS the artifact, but a read path must not create state, and
    ``plan_state()`` -- reached by ``stage2b_launch_hint.py`` ("read-only") and by the Observer's
    prompt render -- was calling the WRITER, so merely rendering a prompt could materialise
    ``input_cas_manifest.json``. Read paths use this; only the stage that produces the manifest
    uses ``build_cas_manifest()``.
    """
    cas_json, suppliers_dir=Path(cas_json),Path(suppliers_dir)
    data=json.loads(cas_json.read_text(encoding='utf-8'))
    cas_to_smiles={}
    for smi, values in data.items():
        for cas in values: cas_to_smiles.setdefault(cas,[]).append(smi)
    unique=sorted(cas_to_smiles)
    payload={"cas_json":str(cas_json),"cas_json_sha256":_sha256_bytes(cas_json.read_bytes()),"unique_cas":unique,"cas_to_smiles":cas_to_smiles,"count":len(unique),"created_at":datetime.now(timezone.utc).isoformat()}
    payload['manifest_sha256']=_sha256_bytes(json.dumps({k:payload[k] for k in ('cas_json_sha256','unique_cas')},sort_keys=True).encode())
    return payload


def build_cas_manifest(cas_json: Path | str, suppliers_dir: Path | str) -> dict:
    """Write (or return the existing) ``input_cas_manifest.json`` for the current batch."""
    cas_json, suppliers_dir=Path(cas_json),Path(suppliers_dir)
    payload=cas_manifest_payload(cas_json, suppliers_dir)
    path=suppliers_dir/'input_cas_manifest.json'
    if path.is_file():
        existing=json.loads(path.read_text(encoding='utf-8'))
        if existing.get('manifest_sha256')==payload['manifest_sha256']: return existing
        raise ValueError('CAS input changed; archive/reset Stage 2b checkpoint before creating a new manifest')
    _atomic_json(path,payload); return payload

def write_zero_cas_batch(suppliers_dir: Path | str, cas_json: Path | str) -> dict:
    """Materialise the COMPLETE, legal Stage 2b state for a batch with zero CAS numbers.

    A Stage 2 that matched no CAS is a legitimate outcome, not a failure. But "nothing to
    look up" must still leave behind the same *artifacts* a real batch leaves, because the
    next stage validates this directory strictly before it will start. Returning early
    without writing them made Stage 2b look incomplete to Stage 3 -- so an all-CAS input
    set (or a batch where nothing resolved) could never finish the pipeline, even though
    every stage had "succeeded".

    Writes: input_cas_manifest.json (count 0), buyables_check.json (all counters 0,
    empty records), buyable_smiles.txt, no_supplier_smiles.txt.
    """
    suppliers_dir = Path(suppliers_dir)
    suppliers_dir.mkdir(parents=True, exist_ok=True)
    manifest = build_cas_manifest(cas_json, suppliers_dir)
    (suppliers_dir / "buyables_check.json").write_text(json.dumps({
        "total": 0, "buyable": 0, "no_supplier": 0, "errors": 0, "elapsed_seconds": 0.0,
        "buyable_results": {}, "no_supplier_smiles": [], "errors_detail": [],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (suppliers_dir / "buyable_smiles.txt").write_text("", encoding="utf-8")
    (suppliers_dir / "no_supplier_smiles.txt").write_text("", encoding="utf-8")
    return manifest


# Canonical artifact names per fallback source (one place, so the scanner, the Observer's status
# line and the reuse/blocked checks cannot disagree).
SCAN_FILES = {"lookchem": ("lookchem_scan_progress.json", "lookchem_scan_results.json"),
              "chemicalbook": ("chemicalbook_slow_progress.json", "chemicalbook_slow_results.json")}


def fallback_source_state(suppliers_dir, source) -> dict:
    """What a fallback source can still do for this batch.

    Returns ``{"retryable": [...], "blocked": [...], "finished": int, "payload": dict|None}``:
      * ``retryable`` -- CAS worth re-querying (transient/parse failures still under the attempt
        cap); a non-empty list means the scan must be launched again.
      * ``blocked``    -- CAS the site refused, or retryable entries whose attempt budget is
        spent: NO automatic retry (anti-ban), the operator has to decide.
    Reads the pair of artifacts the scanner writes (progress checkpoint + final payload) so the
    answer is the same everywhere. (9th external review, 2026-09-27.)
    """
    progress, final = SCAN_FILES[source]
    d=Path(suppliers_dir)
    try: payload=json.loads((d/final).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError): payload=None
    results={}
    try: results=(json.loads((d/progress).read_text(encoding='utf-8')) or {}).get('results',{}) or {}
    except (OSError, json.JSONDecodeError): results={}
    retryable=[cas for cas in pending_cas({'unique_cas':sorted(results)}, results)]
    return {'retryable': retryable, 'blocked': blocked_cas(results),
            'finished': sum(1 for r in results.values() if isinstance(r,dict)
                            and r.get('status') not in RETRYABLE_STATUSES and r.get('status')!='blocked'),
            'payload': payload}


def resume_attempts(results: dict, cas: str) -> int:
    """Completed attempts already spent on ``cas`` (0 when it has never been tried)."""
    item=results.get(cas)
    return int(item.get('attempts',0) or 0) if isinstance(item,dict) else 0


def pending_cas(manifest: dict, results: dict, retry: bool = True) -> list[str]:
    """CAS numbers still to do.

    ``retry=True`` (the default) re-queues RETRYABLE_STATUSES entries that have not exhausted
    ``MAX_SCAN_ATTEMPTS``, so a transient failure can actually be recovered. It used to be
    ``cas not in results``: a scan that hit a handful of transient errors wrote its result file,
    exited "incomplete" and could never progress again -- `pending_cas` returned [], the strict
    validator kept refusing, the Observer saw a "finished" scan, and hand-editing the checkpoint
    was the only way out. (9th external review, 2026-09-27.)

    ``blocked`` entries are never retried here: a site that refused us stays refused, and the
    anti-ban policy forbids hammering it. They surface through ``blocked_cas`` instead.
    """
    if not retry: return [cas for cas in manifest['unique_cas'] if cas not in results]
    todo=[]
    for cas in manifest['unique_cas']:
        item=results.get(cas)
        if item is None or not isinstance(item,dict):
            todo.append(cas); continue          # never scanned, or an unreadable entry
        status=item.get('status')
        if status in RETRYABLE_STATUSES:
            if resume_attempts(results,cas) < MAX_SCAN_ATTEMPTS: todo.append(cas)
        # `blocked` (anti-ban) and every finished status are left out
    return todo


def apply_attempts(results: dict, cas: str, item: dict) -> dict:
    """Record ONE launch attempt on a retryable item (mutates and returns ``item``).

    Counts launches, not the scanner's three in-launch retries: once ``MAX_SCAN_ATTEMPTS`` is
    reached the entry stops being retried automatically and becomes an operator decision, so a
    persistently broken lookup cannot loop forever against the site (anti-ban). Called by both
    scanners, so the bookkeeping has one implementation and a regression test.
    (9th external review, 2026-09-27.)
    """
    if isinstance(item,dict) and item.get('status') in RETRYABLE_STATUSES:
        item['attempts']=resume_attempts(results,cas)+1
    return item


def blocked_cas(results: dict) -> list[str]:
    """CAS that will NOT be retried automatically, with the reason.

    Two kinds, both requiring an operator decision:
      * ``blocked``  -- the site refused us (401/403/429/503/captcha). Anti-ban: never re-hammered.
      * retryable (transient/parse) that already exhausted ``MAX_SCAN_ATTEMPTS`` launches.
    Returns ``["CAS (reason)", ...]`` sorted, so a status line or an error message can quote it.
    """
    out=[]
    for cas in sorted(results):
        item=results[cas]
        if not isinstance(item,dict): continue
        status=item.get('status')
        if status=='blocked': out.append('%s (blocked%s)'%(cas,', http %s'%item['http_status'] if item.get('http_status') else ''))
        elif status in RETRYABLE_STATUSES and resume_attempts(results,cas)>=MAX_SCAN_ATTEMPTS:
            out.append('%s (%s, %d attempts)'%(cas,status,resume_attempts(results,cas)))
    return out
# Statuses that count towards the scanner's consecutive-error circuit breaker. A whole-network
# outage shows up as a RUN of `transient_error`, and leaving it out meant the breaker never
# tripped: every CAS paid its three in-launch backoff retries, the counter was reset to 0 after
# each one, and a large scan could grind for hours against a dead site. (10th external review,
# 2026-09-27.)
CONSECUTIVE_ERROR_STATUSES = frozenset({"blocked", "parse_error", "transient_error"})


def scan_scope(manifest: dict, plan) -> list:
    """The CAS set a scan RESULT FILE describes -- i.e. what the validator will recompute.

    A scan's *scope* is not its *query set*. An operator retrying a single blocked CAS
    (`--cas X --force-retry`) must not shrink the published scope to ``{X}``, or the validator
    reports ``*_stale_scope`` and ``*_incomplete`` and the stage can never complete -- which is
    exactly what the documented recovery command used to do (and what the old checkpoint-editing
    workaround papered over). The plan's ``fallback_cas`` is authoritative when a plan exists;
    otherwise the whole CAS batch is the scope. (10th external review, 2026-09-27.)
    """
    plan_cas = plan.get("fallback_cas") if isinstance(plan, dict) else None
    if isinstance(plan_cas, list): return [str(c) for c in plan_cas]
    return [str(c) for c in manifest["unique_cas"]]


def scan_query_set(manifest: dict, requested=None, scope=None) -> list:
    """CAS this LAUNCH may query: an explicit ``--cas`` list, else the SCAN SCOPE.

    The default MUST be the scope -- the plan's ``fallback_cas`` -- and never the whole batch.
    Defaulting to the batch silently re-opened the 2026-07-31 anti-ban regression: a bare launch
    (no ``--cas``) queried ASKCOS-buyable molecules at LookChem/ChemicalBook again, printed a
    self-contradictory line (``N pending fallback CAS out of M selected`` with N > M), and turned
    an all-buyable batch -- where nothing needs looking up at all -- into a full external scan of
    every CAS. The orchestrator passes the scope explicitly, so only a HAND launch depended on the
    default, and a hand launch is exactly what the Observer's LAUNCH prompt makes.
    (11th external review, 2026-09-27.)
    """
    requested = [str(c) for c in (requested or [])]
    if requested: return requested
    return [str(c) for c in (scope if scope is not None else manifest["unique_cas"])]


def scan_todo(manifest: dict, results: dict, queried, force: bool = False) -> list:
    """The CAS a launch must actually query.

    ``force=True`` (an operator's explicit ``--cas X --force-retry``) bypasses the AUTOMATIC retry
    policy, so a ``blocked`` CAS -- or one whose attempt budget is spent -- can be retried by hand.
    Without it the recovery command printed by the scanners returned an EMPTY todo for exactly the
    entries it named, so the only working fix was deleting the checkpoint and re-querying every
    CAS: the opposite of the anti-ban design. Nothing is forced automatically, and the attempt
    ledger still records the manual launch. (10th external review, 2026-09-27.)
    """
    allowed = set(str(c) for c in queried)
    rows = [c for c in manifest["unique_cas"] if c in allowed]
    if force: return rows
    due = set(pending_cas(manifest, results))
    return [c for c in rows if c in due]


def write_checkpoint(path: Path | str, manifest: dict, results: dict) -> None: _atomic_json(Path(path), {"manifest_sha256":manifest['manifest_sha256'],"updated_at":datetime.now(timezone.utc).isoformat(),"processed_count":len(results),"results":results})
def load_checkpoint(path: Path | str, manifest: dict) -> dict:
    path=Path(path)
    if not path.is_file(): return {}
    data=json.loads(path.read_text(encoding='utf-8'))
    if data.get('manifest_sha256') != manifest['manifest_sha256']: raise ValueError('checkpoint manifest does not match current CAS manifest')
    return data.get('results',{})
def classify_http_response(http_status: int, text: str) -> str:
    low=(text or '').lower()
    if http_status in {401,403,429,503} or 'captcha' in low or 'access denied' in low: return 'blocked'
    if http_status >= 500 or http_status == 0: return 'transient_error'
    if http_status != 200: return 'transient_error'
    if 'suppliers (0)' in low: return 'not_found'
    if 'suppliers (' in low: return 'success'
    if "couldn't find any results" in low or 'no results found' in low: return 'not_found'
    return 'parse_error'
def status_counts(results: dict) -> dict:
    counts={}
    for item in results.values(): counts[item.get('status','parse_error')]=counts.get(item.get('status','parse_error'),0)+1
    return counts
def _as_int(value, default=None):
    """int() that never raises -- a malformed payload must yield an error, not a traceback.

    ``{"total": "not-an-integer"}`` used to escape validate_stage2b_outputs as a bare
    ValueError (4th external review, 2026-09-25), which also took the Observer down with it.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def buyables_content_problems(ask, expected_smiles=None) -> list[str]:
    """Content, counter and batch-binding problems of an ASKCOS buyables payload.

    ONE implementation: ``validate_stage2b_outputs()`` (completion) and
    ``buyables_reuse_problems()`` (may an existing file be reused?) both call it, so a payload
    that can be reused is exactly a payload the strict validator would accept.

    ``expected_smiles`` is the molecule set of the CURRENT batch. ``None`` means "no batch to
    bind to" and skips the content binding -- callers that DO have a batch must not pass None
    (see buyables_reuse_problems, which refuses to reuse when it cannot bind).
    (Extracted from the validator, 8th external review, 2026-09-27.)
    """
    required_fields=('total','buyable','no_supplier','buyable_results','no_supplier_smiles')
    missing=[k for k in required_fields if k not in ask]
    if missing: return ['askcos_missing_fields:'+','.join(missing)]
    br,ns=ask['buyable_results'],ask['no_supplier_smiles']
    # Never int() an untrusted value unguarded (see _as_int).
    total=_as_int(ask.get('total')); buyable=_as_int(ask.get('buyable'))
    no_supplier=_as_int(ask.get('no_supplier'))
    # `errors` is optional, but when PRESENT it must be a real integer: defaulting a
    # malformed value to 0 would silently accept it.
    errors=_as_int(ask['errors']) if 'errors' in ask else 0
    if total is None or buyable is None or no_supplier is None or errors is None: return ['askcos_invalid_types']
    # ONE data format (16th external review, 2026-09-28): `buyable_results` is a MAPPING
    # {SMILES: [supplier dict, ...]}. Accepting a list made the validator pass a payload the sidecar
    # rebuilder could not render -- `write_buyables_sidecars()` raised TypeError and the step died
    # with a traceback while `buyables_usable_for_batch()` called that same payload usable. Every
    # real payload (all 10 archived workspaces) is a mapping, so the list form is REFUSED rather
    # than normalised: a second accepted shape is a second contract to keep.
    if not isinstance(br,dict) or not isinstance(ns,list): return ['askcos_invalid_records']
    # A malformed element must be REPORTED, not crash the validator: `set()` of a list element
    # raises `TypeError: unhashable type: 'list'`.
    if any(not isinstance(x,str) for x in ns): return ['askcos_invalid_no_supplier_records']
    if any(not isinstance(v,list) or any(not isinstance(x,dict) for x in v) for v in br.values()):
        return ['askcos_invalid_supplier_records']
    # Counters must agree with the lists they claim to describe: `total == len(covered)` alone
    # let `buyable=999` over a 12-entry list pass, because the union still had `total` members.
    if buyable!=len(br) or no_supplier!=len(ns): return ['askcos_inconsistent_counts']
    if total!=buyable+no_supplier+errors: return ['askcos_total_mismatch']
    if errors>0:
        # A lookup that ERRORED is not a molecule with "no supplier" -- its buyability is
        # unknown, so the batch is not finished. The content binding below counts
        # `total - errors` as covered, so `total=3, buyable=1, no_supplier=1, errors=1`
        # (covering only two of three molecules) used to pass.
        return ['askcos_errors_present']
    if expected_smiles:
        expected_smiles = set(expected_smiles)   # a caller passing a list used to raise TypeError
        # buyables_check.json carries no manifest hash, so bind it by CONTENT: the molecules it
        # reports on must be exactly the molecules of this batch. Without this, stale ASKCOS
        # output from an earlier batch passed every other check.
        _covered = set(br)
        _covered |= set(ns)
        if total!=len(expected_smiles): return ['askcos_batch_size_mismatch']
        if not _covered <= expected_smiles or total-errors!=len(_covered): return ['askcos_batch_binding_mismatch']
    return []


def cas_json_smiles(cas_json_path) -> set:
    """The SMILES set of a Stage 2 ``cas.json`` (the batch's molecule identity).

    ``cas.json`` is the one per-batch artifact that exists BEFORE the Stage 2b manifest (which
    stage2b_prepare.py writes later), so it is what a pre-run reuse check can bind against.
    Supports both documented shapes: ``{SMILES: CAS|[CAS]}`` and ``[{SMILES:.., CAS:..}, ..]``.
    """
    try:
        raw=json.loads(Path(cas_json_path).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return set()
    out=set()
    if isinstance(raw,dict):
        out.update(str(k) for k in raw)
    elif isinstance(raw,list):
        for e in raw:
            if isinstance(e,dict):
                v=e.get('SMILES') or e.get('smiles')
                if isinstance(v,str) and v: out.add(v)
    return out


def buyables_reuse_problems(buyables_path, cas_json_path) -> list[str]:
    """Why an existing ``buyables_check.json`` must NOT be reused for the current batch.

    Reuse used to be a FILE-LOCAL check in chemcompass.py (``errors == 0`` and
    ``total == len(covered)``) which could not see the batch at all: a cache produced for a
    different batch with the same number of molecules, or one whose counters contradicted its
    own lists, was reused and the stage then blocked forever on a file the strict validator
    rejects. It now binds to the current batch's molecules and shares the validator's own
    content/counter implementation. Returns [] exactly when reuse is safe.
    (8th external review, 2026-09-27.)
    """
    try:
        ask=json.loads(Path(buyables_path).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return ['buyables_unreadable']
    if not isinstance(ask,dict) or not ask: return ['empty_askcos']
    expected=cas_json_smiles(cas_json_path)
    if not expected:
        # No molecule set to bind to (a missing/empty cas.json, or a legitimately empty batch).
        # A cache that CANNOT be bound must not be trusted -- re-querying ASKCOS is sub-second.
        if _as_int(ask.get('total'), -1)!=0: return ['cannot_bind_to_batch']
    return buyables_content_problems(ask, expected or None)


# Tags from validate_stage2b_outputs() that mean "this artifact does not describe the CURRENT
# batch / scope", i.e. reuse would be wrong no matter which source they concern.
_REUSE_BINDING_TAGS=frozenset((
    'missing_input_cas_manifest','invalid_input_cas_manifest',
    'invalid_fallback_plan','fallback_plan_count_mismatch','fallback_plan_stale',
    'fallback_plan_scope_mismatch',
))
# ...and the per-source tags that make a fallback RESULT unusable for this batch/scope. A tag
# about an unacceptable result (`<source>_unresolved`, parse errors) is deliberately absent:
# re-launching a scan does not fix a site that blocked us, and the anti-ban policy forbids
# hammering it -- those are the strict validator's completion business.
_REUSE_BLOCKING_SUFFIXES=('missing_status_counts','status_counts_mismatch','record_count_mismatch',
                          'stale_manifest','missing_scope','stale_scope','unknown_denominator',
                          'incomplete','missing_or_invalid','empty')


def fallback_reuse_problems(suppliers_dir, source) -> list[str]:
    """Why an existing ``<source>`` fallback scan result must be RE-RUN.

    ``_fallback_finished()`` compared ``processed_cas`` with the plan's count and nothing else,
    so a result from an older batch or an older SCOPE of the same size was treated as complete
    and the scan was skipped -- the batch then never satisfied the strict validator. This asks
    the strict validator itself (the one implementation) and keeps only the tags that say "not
    this batch / not this scope / not internally consistent".
    (8th external review, 2026-09-27.)
    """
    try:
        _ok, report=validate_stage2b_outputs(Path(suppliers_dir), tolerate_parse_error=True)
    except Exception as exc:                      # a malformed state must not crash the caller
        return ['reuse_check_error: %s' % exc]
    errors=report.get('errors',[])
    probs=[e for e in errors if e in _REUSE_BINDING_TAGS]
    # A retryable failure is NOT a finished scan. Without this, a handful of transient errors made
    # the Observer believe the scan was complete while the strict validator kept refusing, and a
    # manual relaunch found an empty todo -- the batch could only be rescued by hand-editing the
    # checkpoint. `blocked` is deliberately excluded (anti-ban): it is surfaced for an operator
    # decision by fallback_source_state()/stage_suppliers() instead of triggering a retry loop.
    if fallback_source_state(suppliers_dir,source)['retryable']:
        probs.append(source+'_retryable_unresolved')
    # Tags are prefixed (`lookchem_stale_scope`) OR suffixed (`missing_or_invalid_lookchem`).
    probs+=[e for e in errors if (e.startswith(source+'_') or e.endswith('_'+source))
            and any(t in e for t in _REUSE_BLOCKING_SUFFIXES)]
    return probs


def manifest_problems(m, cas_json_path=None) -> list[str]:
    """Structural + internal-consistency checks on ``input_cas_manifest.json``.

    Returns a list of problem tags (empty list == valid). Mirrors exactly what
    ``build_cas_manifest()`` writes, so the validator can never accept a manifest the
    writer would not produce. ``count == 0`` is the legitimate "nothing resolved to a
    CAS" batch and requires empty ``unique_cas`` / ``cas_to_smiles``.
    """
    if not isinstance(m,dict): return ['not_a_dict']
    p=[]
    for key in ('manifest_sha256','cas_json_sha256'):
        if not isinstance(m.get(key),str) or len(m[key])!=64: p.append('bad_'+key)
    c2s,uniq,count=m.get('cas_to_smiles'),m.get('unique_cas'),m.get('count')
    if not isinstance(c2s,dict): p.append('bad_cas_to_smiles')
    if not isinstance(uniq,list): p.append('bad_unique_cas')
    if not isinstance(count,int) or isinstance(count,bool): p.append('bad_count')
    if p: return p
    # Element TYPES, not just container types: `sorted(['11-11-1', 2])` raises
    # `TypeError: '<' not supported between instances of 'int' and 'str'`, so a malformed
    # manifest crashed the validator instead of returning (False, report).
    # (5th external review, 2026-09-25.)
    if not all(isinstance(x,str) for x in uniq): p.append('bad_unique_cas_entries')
    if not all(isinstance(k,str) for k in c2s): p.append('bad_cas_keys')
    if any(not isinstance(v,list) or any(not isinstance(x,str) for x in v) for v in c2s.values()):
        p.append('bad_cas_values')
    if p: return p
    # The derived hash must actually be derived. Length alone let a manifest whose
    # manifest_sha256 matched nothing pass every other check.
    if _sha256_bytes(json.dumps({'cas_json_sha256':m['cas_json_sha256'],'unique_cas':uniq},
                                sort_keys=True).encode())!=m['manifest_sha256']:
        p.append('manifest_sha256_mismatch')
    # The manifest exists to PIN the CAS batch. Checking only the LENGTH of cas_json_sha256
    # made it decorative: update cas.json, leave the old supplier results in place, and
    # manifest/scans/askcos all still matched each other while the batch had changed
    # (4th external review, 2026-09-25). Recompute it against the file on disk.
    # `cas_json_path` is the canonical <workspace>/02_cas/cas.json that sits next to the
    # suppliers directory; that layout is what stage2_cas.py and stage2b_suppliers.py write.
    if cas_json_path is not None:
        try:
            actual=_sha256_bytes(Path(cas_json_path).read_bytes())
        except OSError:
            p.append('missing_cas_json')
        else:
            if actual!=m.get('cas_json_sha256'):
                p.append('cas_json_changed')
            else:
                # ...and the manifest's CONTENT must be what that file implies. The hash
                # above only pins the raw bytes; tampering with cas_to_smiles alone leaves
                # it valid, and cas_to_smiles is what the ASKCOS content binding uses.
                try:
                    raw=json.loads(Path(cas_json_path).read_text(encoding='utf-8'))
                except (OSError,json.JSONDecodeError):
                    p.append('invalid_cas_json')
                else:
                    want={}
                    for _smi,_vals in (raw.items() if isinstance(raw,dict) else []):
                        for _c in (_vals if isinstance(_vals,list) else []):
                            want.setdefault(_c,[]).append(_smi)
                    _canon=lambda x: {str(k):sorted(str(v) for v in x.get(k,[])) for k in x}
                    if _canon(want)!=_canon(c2s): p.append('manifest_does_not_match_cas_json')
            if p: return p
    if count==0: return [] if (not c2s and not uniq) else ['zero_count_with_entries']
    if not c2s: p.append('empty_cas_to_smiles')
    if not uniq: p.append('empty_unique_cas')
    if any(not isinstance(v,list) or not v for v in c2s.values()): p.append('empty_cas_entry')
    if count!=len(uniq) or count!=len(c2s): p.append('count_mismatch')
    if sorted(uniq)!=sorted(c2s): p.append('unique_cas_mismatch')
    return p


def validate_stage2b_outputs(suppliers_dir: Path | str, tolerate_parse_error: bool = False) -> tuple[bool,dict]:
    """Validate Stage 2b supplier outputs.

    Args:
        suppliers_dir: Directory containing supplier result files
        tolerate_parse_error: If True, allow parse_error status (for web batch mode)
                            If False, strict validation (for Observer mode)

    Strictness (2026-09-24). Parsing as JSON is NOT evidence that a source finished:

      * An empty ``{}`` used to satisfy the LookChem and ChemicalBook checks, because the
        completeness comparison was skipped whenever ``required`` was None. A truncated or
        never-written result file therefore counted as a completed source.
      * ``buyables_check.json`` was never field-checked. Its records are now required and its
        counters must be internally consistent, so a stale or half-written ASKCOS payload
        cannot pass.
      * Every fallback source must carry the ``manifest_sha256`` of the input CAS batch, so
        results produced for a different batch cannot be mistaken for this batch's output.
    """
    d=Path(suppliers_dir); report={"errors":[]}
    files={"askcos":"buyables_check.json","lookchem":"lookchem_scan_results.json","chemicalbook":"chemicalbook_slow_results.json"}
    data={}
    for source,name in files.items():
        try:
            payload=json.loads((d/name).read_text(encoding='utf-8'))
            if not isinstance(payload,dict) or not payload:
                report['errors'].append('empty_'+source)      # `{}` is not a finished source
                continue
            data[source]=payload
        except (OSError,json.JSONDecodeError): report['errors'].append('missing_or_invalid_'+source)

    # ── Bind every source to the CAS batch it was produced from ──
    # A MISSING manifest used to mean "skip binding entirely" (batch_sha stayed None and the
    # per-source comparison was guarded on it), so a structurally valid result set belonging
    # to a completely different batch passed. Without the manifest nothing can be bound, so
    # its absence is itself an error now.
    batch_sha=None; batch_count=None; batch_smiles=set()
    m=None
    try:
        m=json.loads((d/'input_cas_manifest.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        report['errors'].append('missing_input_cas_manifest')
    except (OSError,json.JSONDecodeError):
        report['errors'].append('invalid_input_cas_manifest')
    if m is not None:
        # An EXISTING manifest is not automatically a VALID one. `{}` parses fine and left
        # batch_sha/batch_count/batch_smiles all empty, after which the fallback guard
        # `None != None` waved through a payload carrying no hash at all, and the ASKCOS
        # content binding was skipped outright (`elif batch_smiles:` was falsy) -- so a
        # completely unbound result set passed. Validate the fields, then re-derive.
        problems=manifest_problems(m, d.parent/'cas.json')
        if problems: report['errors'].append('invalid_input_cas_manifest:'+','.join(problems))
        else:
            batch_sha=m['manifest_sha256']; batch_count=int(m['count'])
            for _values in (m['cas_to_smiles'] or {}).values(): batch_smiles.update(_values or [])

    # ── ASKCOS buyables: require the documented fields and consistent counters ──
    # ONE implementation, shared with the Stage 2b REUSE check: the payload a run may reuse is
    # exactly the payload this validator accepts (see buyables_content_problems).
    ask=data.get('askcos')
    if ask is not None:
        report['errors'].extend(buyables_content_problems(ask, batch_smiles or None))

    # ── The fallback scope must be the scope the stage ACTUALLY asked about ──
    # The plan is loaded FIRST: it declares the scan MODE, and the mode decides what the
    # expected scope even is. `fallback_cas_count` is only a self-reported number -- the
    # expected SET is recomputed from live state (the ASKCOS no-supplier list, or every CAS
    # in the batch for the parallel/web mode) and used as the yardstick.
    plan_path=d / "fallback_scan_plan.json"
    expected=None; plan=None
    if plan_path.is_file():
        try:
            plan=json.loads(plan_path.read_text(encoding="utf-8"))
            expected=int(plan["fallback_cas_count"])
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            report["errors"].append("invalid_fallback_plan"); plan=None
    # "fallback": LookChem/ChemicalBook query only the ASKCOS no-supplier subset (the Observer
    # path, planned by stage2b_prepare.py). "all": the parallel/web path scans EVERY CAS in the
    # batch. Both are legitimate, but the validator demanded the fallback subset unconditionally,
    # so a perfectly normal mixed batch in parallel mode was reported as stale_scope and could
    # never complete. An absent/unknown mode keeps the historical fallback semantics.
    # (6th external review, 2026-09-27.)
    scope_mode=plan.get('scope_mode') if isinstance(plan,dict) else None
    if scope_mode not in ('fallback','all'): scope_mode='fallback'
    report['scope_mode']=scope_mode
    expected_scope=None
    if m is not None:
        try:
            if scope_mode=='all': expected_scope=sorted(str(c) for c in m['unique_cas'])
            elif isinstance(ask,dict) and isinstance(ask.get('no_supplier_smiles'),list):
                expected_scope=sorted(str(c) for c in fallback_cas_from_askcos(m,ask['no_supplier_smiles']))
        except Exception: expected_scope=None

    # A batch with zero CAS molecules has nothing to look up: the empty ASKCOS payload IS its
    # complete result, and no LookChem/ChemicalBook scan will ever exist for it. Requiring the
    # fallback artifacts here made a perfectly valid all-buyable / no-CAS run unsatisfiable.
    if batch_count == 0:
        if ask is None or _as_int(ask.get('total'), -1)!=0:
            report['errors'].append('askcos_missing_empty_batch'); return False,report
        # No fallback scan exists -- or ever will -- for a batch with no CAS numbers, so the
        # missing-source errors collected by the loop above do not apply here.
        report['errors']=[e for e in report['errors']
                          if not e.startswith(('missing_or_invalid_lookchem','missing_or_invalid_chemicalbook',
                                               'empty_lookchem','empty_chemicalbook'))]
        report['zero_cas_batch']=True
        return not report['errors'],report

    if isinstance(plan,dict):
        plan_cas=plan.get("fallback_cas")
        if not isinstance(plan_cas,list): report['errors'].append('invalid_fallback_plan')
        elif expected!=len(plan_cas): report['errors'].append('fallback_plan_count_mismatch')
        elif expected_scope is not None and sorted(str(x) for x in plan_cas)!=expected_scope:
            report['errors'].append('fallback_plan_stale')       # plan describes another scope
        elif 'fallback_scope_sha256' in plan and plan['fallback_scope_sha256']!=scope_sha256(plan_cas):
            report['errors'].append('fallback_plan_scope_mismatch')

    for source in ('lookchem','chemicalbook'):
        payload=data.get(source)
        if payload is None: continue
        counts=payload.get('status_counts')
        if not isinstance(counts,dict):
            report['errors'].append(source+'_missing_status_counts'); continue
        if not counts:
            # An EMPTY status_counts is the legitimate output of a fallback scan that had
            # nothing to do: the scanners write `status_counts({}) -> {}` when the fallback
            # CAS scope is empty (ASKCOS already found every molecule). Treating "empty
            # mapping" as "missing accounting" made that perfectly normal batch
            # unsatisfiable -- Stage 2b could never complete.
            # (5th external review, 2026-09-25.) It is only wrong when work was owed.
            if _as_int(payload.get('processed_cas'),-1)!=0 or _as_int(payload.get('total_cas'),-1)!=0:
                report['errors'].append(source+'_missing_status_counts')
                continue
        # `processed_cas == total_cas` alone only compared two self-reported numbers, so a
        # payload could claim 3 processed CAS while carrying a single status record. The
        # per-status breakdown must account for every CAS, and the record map must agree
        # with its own scalar count.
        try:
            if sum(int(v) for v in counts.values())!=int(payload.get('processed_cas')):
                report['errors'].append(source+'_status_counts_mismatch')
        except (TypeError,ValueError): report['errors'].append(source+'_missing_status_counts')
        _records,_scalar=payload.get('suppliers_by_smi'),payload.get('smi_with_suppliers')
        if isinstance(_records,dict) and isinstance(_scalar,int) and len(_records)!=_scalar:
            report['errors'].append(source+'_record_count_mismatch')
        report[source+'_unresolved']=sum(counts.get(x,0) for x in UNRESOLVED)
        report[source+'_parse_errors']=counts.get('parse_error',0)
        # `None in (None, batch_sha)` used to wave through a payload with NO hash at all, and
        # the whole check was skipped when the manifest was absent. Both are required now.
        if payload.get('manifest_sha256') != batch_sha:
            report['errors'].append(source+'_stale_manifest')     # results from another batch
        # ...and it must be the CURRENT scope, not just the current batch. Missing field =
        # an artefact written before the scope binding existed; those can no longer be
        # trusted for a non-empty scope (re-run the scan).
        # NOTE: `is not None`, not truthiness. An EMPTY expected scope is still a binding:
        # the scans must report the empty scope's hash, and `if expected_scope:` skipped the
        # check entirely for an all-buyable batch -- the one case where nothing is scanned.
        if expected_scope is not None:
            _scope=payload.get('fallback_scope_sha256')
            if _scope is None: report['errors'].append(source+'_missing_scope')
            elif _scope!=scope_sha256(expected_scope): report['errors'].append(source+'_stale_scope')
        if tolerate_parse_error:
            real_unresolved=counts.get('blocked',0)+counts.get('transient_error',0)
            if real_unresolved: report['errors'].append(source+'_unresolved')
            if counts.get('parse_error',0)>0:
                report.setdefault('warnings',[]).append(f"{source}_has_{counts.get('parse_error',0)}_parse_errors")
        else:
            if report[source+'_unresolved']: report['errors'].append(source+'_unresolved')
        # The denominator must come from live state, never from the payload's own report: with no
        # plan the old form fell back to `payload['total_cas']`, so a payload could declare a
        # one-CAS scope, hash the FULL expected scope, and be certified complete -- the same
        # "a self-reported number is not a binding" shape as the plan binding above.
        # `expected_scope` is recomputed from the live ASKCOS no-supplier list (or every CAS in
        # `scope_mode='all'`) by the same code that validates `fallback_scope_sha256`, so it is the
        # authoritative count whenever it exists. (12th external review, 2026-09-28.)
        if expected is not None: required=expected
        elif expected_scope is not None: required=len(expected_scope)
        else: required=payload.get('total_cas')
        if required is None:
            report['errors'].append(source+'_unknown_denominator'); continue
        if payload.get('processed_cas', required)!=required: report['errors'].append(source+'_incomplete')
    return not report['errors'],report


# ═══════════════════════════════════════════════════════════════════════════
#  The ASKCOS buyables triple: ONE authoritative file, two DERIVED sidecars
# ═══════════════════════════════════════════════════════════════════════════
# Three files cannot be committed atomically together, so the contract is explicit
# (15th external review, 2026-09-28):
#
#   * ``buyables_check.json`` is AUTHORITATIVE -- every reuse, validation and plan decision reads it;
#   * ``buyable_smiles.txt`` / ``no_supplier_smiles.txt`` are DERIVED views of it. They exist for
#     the three-source report (which cross-checks them and reports ``askcos_tsv_mismatch``) and for
#     a human reader, and they are ALWAYS rebuildable from the JSON -- never a second source of
#     truth.
#
# Writing them in a fixed order is not enough: the previous version wrote both sidecars in place and
# the JSON last, so a crash in between left an OLD JSON beside NEW sidecars, and the next run only
# looked at the JSON, declared the cache valid and skipped -- the inconsistency was never repaired.
# So: (a) every file is written through a temp file + fsync + replace, and (b) a run that decides
# the JSON is reusable ALSO checks the sidecars and regenerates them from the JSON if they disagree,
# without re-querying ASKCOS.

SIDECAR_FILES = ("buyable_smiles.txt", "no_supplier_smiles.txt")


def _atomic_text(path: Path | str, text: str):
    """Atomically write TEXT (temp file + fsync + replace), like ``_atomic_json`` does for JSON."""
    path = Path(path)
    temp = path.with_name(path.name + '.' + str(os.getpid()) + '.' + uuid.uuid4().hex[:8] + '.tmp')
    try:
        with temp.open('w', encoding='utf-8') as fh:
            fh.write(text); fh.flush(); os.fsync(fh.fileno())
        os.replace(temp, path)   # explicit: see _atomic_json (gate item 7, Python 3.10)
    except BaseException:
        try: temp.unlink()
        except OSError: pass
        raise


def buyables_sidecar_texts(payload: dict) -> dict:
    """The DERIVED text of both sidecars, from ONE payload (so they can never disagree)."""
    rows = []
    for smi in sorted(payload.get("buyable_results", {})):
        suppliers = payload["buyable_results"][smi]
        sources = [s.get("source", "?") for s in suppliers if isinstance(s, dict)]
        ppgs = [f"{s.get('ppg', '?')}" for s in suppliers if isinstance(s, dict)]
        rows.append('%s\t%s\t%s' % (smi, '|'.join(ppgs), '|'.join(sources)))
    return {"buyable_smiles.txt": ('\n'.join(rows) + '\n') if rows else '',
            "no_supplier_smiles.txt": '\n'.join(str(s) for s in payload.get("no_supplier_smiles", [])) + '\n'
            if payload.get("no_supplier_smiles") else ''}


def buyables_sidecar_problems(suppliers_dir, payload) -> list[str]:
    """Which DERIVED sidecar is missing or disagrees with the authoritative JSON."""
    suppliers_dir = Path(suppliers_dir)
    problems = []
    try:
        expected = buyables_sidecar_texts(payload)
    except (AttributeError, TypeError):
        return ['sidecar_source_invalid']
    for name, text in expected.items():
        path = suppliers_dir / name
        if not path.is_file():
            problems.append(name + ':missing')
            continue
        try:
            actual = path.read_text(encoding='utf-8')
        except OSError:
            problems.append(name + ':unreadable'); continue
        if actual != text:
            problems.append(name + ':stale')
    return problems


def write_buyables_sidecars(suppliers_dir, payload):
    """Regenerate both DERIVED sidecars from the JSON (atomic, temp+fsync+replace)."""
    for name, text in buyables_sidecar_texts(payload).items():
        _atomic_text(Path(suppliers_dir) / name, text)


def buyables_usable_for_batch(suppliers_dir, cas_json_path) -> tuple:
    """``(usable, problems)`` -- may the ASKCOS payload be acted on for THIS batch?

    One implementation of "usable" (``buyables_reuse_problems``, which is the validator's own
    content/counter acceptance bound to the batch's molecules), used by the reuse short circuit,
    ``stage2b_prepare.py`` and the launch planner. The 15th external review found the chain leaking:
    with every ASKCOS request failed, the payload was published, ``stage2b_prepare.py`` still wrote
    a plan over the whole CAS batch, and the launch hint happily told the operator to start the
    multi-hour fallback scans -- for a batch that could never validate.
    """
    # Read ONCE: two consecutive calls could straddle a write and return the self-contradictory
    # `(True, ["changed_between_reads"])` -- a caller reading `usable=True` would then launch a
    # scan for a batch the same function just called unusable. (16th external review, 2026-09-28.)
    problems = buyables_reuse_problems(Path(suppliers_dir) / 'buyables_check.json', cas_json_path)
    return (not problems, problems)


# ═══════════════════════════════════════════════════════════════════════════
#  The Stage 2b launch plan (plan -> the ONE scan command this round may run)
# ═══════════════════════════════════════════════════════════════════════════
# Two 12th-review fixes met a timing problem in the 13th review (2026-09-28): the Observer's
# LAUNCH prompt rendered the scan command from the plan as it was BEFORE the agent ran
# stage2b_prepare.py, so the command could freeze an OLD scope -- querying CAS no longer in
# `fallback_cas` and missing the ones that are. Preparing the plan and DERIVING the command from it
# must therefore be two strictly ordered phases:
#
#   phase 1  stage2b_suppliers.py -> stage2b_prepare.py     (produce/refresh the plan)
#   phase 2  stage2b_launch_hint.py                         (derive the command, at run time)
#
# Everything below is READ-ONLY, and FAIL-CLOSED: any failure to verify the plan's binding is a
# problem, never a pass. The 12th-review version wrapped its checks in `except: pass`, so an
# unreadable `cas.json` (or a malformed counter, which raised straight through) turned "cannot
# verify this batch" into "verified" and the prompt rendered a launch command from an unverified
# plan.

MAX_EXPLICIT_SCAN_SCOPE = 40          # above this many CAS the --cas list is not spelled out
SCAN_COMMANDS = (("lookchem", "stage2b_lookchem_scan.py"),
                 ("chemicalbook", "stage2b_chemicalbook_slow.py"))
MODULE_DIR = Path(__file__).resolve().parent   # where the scan scripts actually live


def scan_argv(source, cas=None, force_retry=False, module_dir=None):
    """The ONE spelling of a scan invocation: an ARGV LIST, never a hand-built string.

    A printed command is a contract with the operator, and a string built with ``%`` breaks as soon
    as a path contains a space or a Windows separator (``shlex.split`` eats the backslashes). The
    launch command and every recovery command come from here, so they cannot drift apart.
    (16th external review, 2026-09-28.)
    """
    script = dict(SCAN_COMMANDS).get(source)
    if script is None:
        raise ValueError("unknown fallback source: %r" % (source,))
    argv = ["python3", str(Path(module_dir or MODULE_DIR) / script), "--source", str(source)]
    for c in (cas or ()):
        argv += ["--cas", str(c)]
    if force_retry:
        argv.append("--force-retry")
    return argv


def scan_command_text(source, cas=None, force_retry=False, module_dir=None):
    """``scan_argv()`` rendered for a human/terminal: quoted, so it is always pasteable."""
    return shlex.join(scan_argv(source, cas=cas, force_retry=force_retry, module_dir=module_dir))


def scan_recovery_hint(source, script_path):
    """The scanner's own "how to retry one CAS" line, quoted.

    ONE implementation for both scanners: each used to build it inline from ``Path(__file__).name``,
    which is not a runnable path at all (16th external review). ``<CAS>`` is a literal placeholder --
    the operator substitutes a CAS they choose.
    """
    return shlex.join(["python3", str(Path(script_path).resolve()), "--source", str(source),
                       "--cas", "<CAS>", "--force-retry"])


def plan_state(suppliers_dir, cas_json_path):
    """``(plan, problems)`` for the fallback plan -- READ-ONLY and FAIL-CLOSED.

    A plan a scan may act on must be readable AND bound to the CURRENT batch:
    ``manifest_sha256`` equal to the manifest recomputed from ``cas.json``, and
    ``fallback_scope_sha256`` hashing its own ``fallback_cas``. Every failure path returns a
    problem, including "the batch manifest could not be computed at all" -- the 12th-review form
    treated that as bound.
    """
    suppliers_dir = Path(suppliers_dir)
    plan_path = suppliers_dir / "fallback_scan_plan.json"
    if not plan_path.is_file():
        return None, ["there is no fallback plan (`%s` does not exist)" % plan_path.name]
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, ["the fallback plan is unreadable"]
    if not isinstance(plan, dict):
        return None, ["the fallback plan is invalid (not a JSON object)"]
    scope = plan.get("fallback_cas")
    if not isinstance(scope, list):
        return None, ["the fallback plan is invalid (needs a `fallback_cas` list)"]
    try:
        count = int(plan.get("fallback_cas_count"))
    except (TypeError, ValueError):
        return None, ["the fallback plan is invalid (`fallback_cas_count` is not an integer)"]
    if count != len(scope):
        return None, ["the fallback plan is invalid (`fallback_cas_count`=%d but `fallback_cas` "
                      "has %d entries)" % (count, len(scope))]
    problems = []
    try:
        # cas_manifest_payload(): the PURE form. plan_state() is on a read path (the launch hint and
        # the Observer's prompt render), and a read path must not create artifacts.
        manifest = cas_manifest_payload(cas_json_path, suppliers_dir)
        batch_sha = manifest["manifest_sha256"]
    except Exception as exc:                      # noqa: BLE001 -- fail CLOSED, always
        return plan, ["this batch cannot be verified (`cas.json` -> %s); re-run sub-step 1b"
                      % type(exc).__name__]
    if plan.get("manifest_sha256") is None:
        # Distinguish "written before the field existed" from "written for another batch": the
        # advice is the same (re-run sub-step 1b, which re-derives a bound plan), but a diagnosis
        # that names the wrong cause is useless to the operator.
        problems.append("the fallback plan predates the batch binding (no `manifest_sha256`); "
                        "re-running sub-step 1b refreshes it")
    elif plan.get("manifest_sha256") != batch_sha:
        problems.append("the fallback plan describes ANOTHER batch (`manifest_sha256` differs)")
    recorded = plan.get("fallback_scope_sha256")
    if recorded is not None and recorded != scope_sha256(scope):
        problems.append("the fallback plan's `fallback_scope_sha256` does not match its own "
                        "`fallback_cas`")
    return plan, problems


def scan_launch_plan(suppliers_dir, module_dir, cas_json_path, max_explicit=MAX_EXPLICIT_SCAN_SCOPE):
    """The ONE scan command this round may launch, derived from the CURRENT plan.

    Returns a dict (never raises) with ``ok``/``problems``/``scope``/``count``/``source``/
    ``command``/``others``/``complete_all``. ``ok`` is False whenever the plan is not proven bound
    to this batch -- the caller must refuse to launch rather than guess.
    """
    plan, problems = plan_state(suppliers_dir, cas_json_path)
    out = {"ok": False, "problems": list(problems), "scope": [], "count": 0, "source": None,
           "command": None, "others": [], "complete_all": False}
    if problems:
        return out
    # The ASKCOS step must be usable for THIS batch before ANY slow scan is launched. Without this
    # gate, a caller that ignored sub-step 1a's non-zero exit code could still start hours of
    # LookChem/ChemicalBook scanning for a batch that can never validate. (15th external review.)
    usable, askcos_problems = buyables_usable_for_batch(suppliers_dir, cas_json_path)
    if not usable:
        out["problems"] = ["the ASKCOS buyables step is not usable for this batch (%s) -- run "
                           "sub-step 1a and fix it before any slow scan starts"
                           % ", ".join(askcos_problems or ["unusable"])]
        out["askcos_problems"] = list(askcos_problems)
        return out
    scope = [str(c) for c in plan.get("fallback_cas") or []]
    out["scope"] = scope
    out["count"] = len(scope)
    explicit = len(scope) <= max_explicit
    out["explicit_scope"] = explicit
    try:
        pending = [s for s, _script in SCAN_COMMANDS if fallback_reuse_problems(suppliers_dir, s)]
    except Exception as exc:                      # noqa: BLE001 -- fail CLOSED
        out["problems"] = ["the scan state cannot be read (%s); re-run sub-step 1b"
                           % type(exc).__name__]
        return out
    entries = [{"source": source, "complete": source not in pending,
                # `--cas` is spelled out only while the scope is short enough to read; above that
                # the scanner's own default (the plan scope) carries it. Either way the argv comes
                # from scan_argv(), so spaces and Windows separators survive.
                "command": scan_command_text(source, scope if explicit else None, module_dir=module_dir)}
               for source, script in SCAN_COMMANDS]
    incomplete = [e for e in entries if not e["complete"]]
    if incomplete:
        # ONE source per round: the first one that still owes work. The others are reported (so the
        # reader can see why) but must not be launched now -- they share run_state.json and the
        # anti-ban policy forbids concurrency.
        out["source"], out["command"] = incomplete[0]["source"], incomplete[0]["command"]
        out["others"] = [e for e in entries if e is not incomplete[0]]
        out["ok"] = True
        return out
    out["others"] = list(entries)
    # No source owes a scan -- but that is only "done" if the stage's OWN strict validator agrees.
    # `fallback_reuse_problems()` deliberately ignores `<source>_unresolved` (a blocked site is not
    # fixed by relaunching, and the anti-ban policy forbids it), so a payload that is
    # complete-but-BLOCKED used to be reported as "every fallback source is already complete" while
    # the strict validator kept refusing -- a silent stall: the Observer would re-launch, be told
    # there was nothing to launch, and loop for ever. (14th external review, 2026-09-28.)
    strict_ok, report = validate_stage2b_outputs(Path(suppliers_dir))
    if strict_ok:
        out["complete_all"] = True
        out["ok"] = True
        return out
    blocked, unresolved = {}, {}
    for source, _script in SCAN_COMMANDS:
        state = fallback_source_state(suppliers_dir, source)
        if state["blocked"]: blocked[source] = state["blocked"]
        if state["retryable"]: unresolved[source] = state["retryable"]
    out["blocked"], out["unresolved"] = blocked, unresolved
    errors = [e for e in report.get("errors", []) if not e.startswith("missing_or_invalid")]
    out["problems"] = ["Stage 2b is NOT complete, and no scan can be launched automatically"
                       + (" (%s)" % ", ".join(errors) if errors else "") + "."]
    for source, cas in sorted(blocked.items()):
        # `blocked_cas()` returns "CAS (reason)" strings. The RECOVERY COMMAND must name the bare
        # CAS: a documented command that cannot be pasted is not a recovery path.
        bare = [c.split()[0] for c in cas]
        # The FULL command, built from SCAN_COMMANDS + module_dir: what the reader sees must be
        # runnable as-is. The previous version printed only the arguments
        # (`--source lookchem --cas X --force-retry`), which is not a command. (15th external review.)
        # FULL and QUOTED (scan_command_text -> shlex.join): the previous version built this with
        # `%` and neither quoted nor escaped the path, so a project directory containing a space
        # (or any Windows path) produced a line that shlex.split() mangles. (16th external review.)
        out["problems"].append("%s: %d CAS need an OPERATOR decision (blocked or out of attempts): "
                               "%s -- retry one with:\n      %s"
                               % (source, len(cas), "; ".join(cas[:3]),
                                  scan_command_text(source, [bare[0]], force_retry=True,
                                                    module_dir=module_dir)))
    for source, cas in sorted(unresolved.items()):
        out["problems"].append("%s: %d CAS are retryable but none is pending a launch; re-run "
                               "sub-step 1b and 1c (plan scope %d)"
                               % (source, len(cas), out["count"]))
    if not errors:
        _base, _rep = validate_stage2b_outputs(Path(suppliers_dir), tolerate_parse_error=True)
        for line in _rep.get("errors", []):
            out["problems"].append(str(line))
    return out


def scope_sha256(cas) -> str:
    """Canonical hash of a fallback QUERY SCOPE -- the exact CAS numbers asked about.

    Bind scan results to the set ASKCOS is CURRENTLY missing, not merely to the CAS batch.
    Without it, changing which molecules ASKCOS could not buy left the old plan and the old
    scans mutually consistent and the batch reported complete (5th external review,
    2026-09-25). Both the plan writer and the scanners use this one helper, so the writer
    and the validator cannot disagree about the canonical form.
    """
    return _sha256_bytes(json.dumps(sorted(str(c) for c in cas)).encode())


def fallback_cas_from_askcos(manifest: dict, no_supplier_smiles: list[str]) -> list[str]:
    wanted=set(no_supplier_smiles)
    return sorted(cas for cas, smiles in manifest["cas_to_smiles"].items() if wanted.intersection(smiles))


# ═══════════════════════════════════════════════════════════════════════════
#  Three-source union statistics (ASKCOS + LookChem + ChemicalBook)
# ═══════════════════════════════════════════════════════════════════════════
# Reporting "how many molecules can I just buy?" from one source undercounts
# badly: on the reference dataset ASKCOS alone finds 137 of 508 and the union
# finds ~330 (2.4x). The union is the only correct denominator-free figure, and
# it is a *derived* artifact -- see write_union_summary() for when it is allowed
# to touch the disk.

def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _askcos_buyable_set(d: Path, errors: list):
    """ASKCOS buyable SMILES, or ``None`` when ASKCOS was never run.

    ``buyable_smiles.txt`` is a TSV -- ``SMILES<TAB>prices<TAB>vendors``. Taking the whole
    line as a key makes every three-source intersection come out 0, so it is used only as
    a cross-check against the JSON; a disagreement is recorded rather than silently
    believed. (Both are ground truth for the same query; they should never differ.)

    An absent or unreadable payload must NOT be reported as "0 buyable": running the report
    before Stage 2b would then state that ASKCOS found nothing, which reads identically to
    a genuine zero-hit result. Absent => ``None`` ("not scanned"), exactly like the fallback
    sources. A zero-CAS batch legitimately writes ``buyable_results: {}``, so it is the
    presence of that KEY -- not a non-empty value -- that marks the source as scanned.
    """
    payload = _read_json(d / "buyables_check.json")
    if not isinstance(payload, dict) or "buyable_results" not in payload:
        return None
    br = payload.get("buyable_results")
    if isinstance(br, dict):
        buyable = set(br)
    elif isinstance(br, list):
        buyable = {r.get("smiles") for r in br if isinstance(r, dict) and r.get("smiles")}
    else:
        buyable = set()
    tsv = d / "buyable_smiles.txt"
    if tsv.is_file():
        try:
            first_col = {l.split("\t")[0].strip() for l in tsv.read_text(encoding="utf-8").splitlines() if l.strip()}
        except OSError:
            first_col = None
        if first_col is not None and first_col != buyable:
            errors.append("askcos_tsv_mismatch")
    return buyable


def _scan_source_set(d: Path, filename: str, source: str, errors: list):
    """LookChem / ChemicalBook buyable SMILES, or None when that source is absent.

    Both writers key results by SMILES under ``suppliers_by_smi``. Read that KEY SET --
    the sibling scalar ``smi_with_suppliers`` is a snapshot the writer happened to store
    and can disagree with the mapping it wrote in the same payload.
    """
    payload = _read_json(d / filename)
    if payload is None:
        return None
    by_smi = payload.get("suppliers_by_smi")
    if not isinstance(by_smi, dict):
        errors.append(source + "_missing_suppliers_by_smi")
        return set()
    scalar = payload.get("smi_with_suppliers")
    if isinstance(scalar, int) and scalar != len(by_smi):
        errors.append(source + "_scalar_mismatch")   # the mapping is the data; flag the drift
    return set(by_smi)


def _fallback_scope_cas(d: Path):
    """How many CAS the LookChem/ChemicalBook scans were actually pointed at."""
    for name in ("fallback_scan_plan.json", "input_cas_manifest.json"):
        payload = _read_json(d / name) or {}
        if name == "fallback_scan_plan.json" and "fallback_cas_count" in payload:
            return payload["fallback_cas_count"]
    payload = _read_json(d / "lookchem_scan_results.json") or {}
    return payload.get("total_cas")


def _batch_smiles(d: Path):
    """The distinct SMILES the batch was built from -- the honest coverage denominator."""
    manifest = _read_json(d / "input_cas_manifest.json") or {}
    cas_to_smiles = manifest.get("cas_to_smiles") or {}
    smis = set()
    for values in cas_to_smiles.values():
        smis.update(values or [])
    return smis, manifest


def three_source_stats(suppliers_dir: Path | str) -> dict:
    """Union/overlap statistics across the three supplier sources.

    Returns per-source hit counts, the deduplicated union, the seven overlap buckets and
    the coverage fraction. Safe on a zero-CAS batch (no division by zero) and on a
    partially-run batch -- ALL THREE sources report ``None`` when they were never run,
    rather than 0 hits, so "not scanned" can never be misread as "scanned, nothing found".
    """
    d = Path(suppliers_dir)
    errors: list = []
    # Call the reader ONCE: it appends to `errors`, so calling it twice duplicated diagnostics.
    sets = {"askcos": _askcos_buyable_set(d, errors)}
    stats = {"askcos": None if sets["askcos"] is None else len(sets["askcos"])}
    for source, filename in (("lookchem", "lookchem_scan_results.json"),
                             ("chemicalbook", "chemicalbook_slow_results.json")):
        found = _scan_source_set(d, filename, source, errors)
        stats[source] = None if found is None else len(found)
        sets[source] = found or set()

    a, l, c = sets["askcos"] or set(), sets["lookchem"], sets["chemicalbook"]
    union = a | l | c
    batch, manifest = _batch_smiles(d)
    if not batch:
        payload = _read_json(d / "buyables_check.json") or {}
        try:
            batch_size = _as_int(payload.get("total"), 0)   # never int() untrusted data unguarded
        except (TypeError, ValueError):
            batch_size = 0
    else:
        batch_size = len(batch)

    stats.update({
        "union": len(union),
        "batch_molecules": batch_size,
        "coverage": round(len(union) / batch_size, 4) if batch_size else 0.0,
        "overlap_all3": len(a & l & c),
        "only_askcos": len(a - l - c),
        "only_lookchem": len(l - a - c),
        "only_chembook": len(c - a - l),
        "askcos_and_lookchem": len((a & l) - c),
        "askcos_and_chembook": len((a & c) - l),
        "lookchem_and_chembook": len((l & c) - a),
        "no_supplier": len(batch - union) if batch else None,
        # The fallback scans only ever search the molecules ASKCOS could not source, so state
        # that scope explicitly -- otherwise "LookChem found 174" reads as 174 of the whole batch.
        "fallback_scope_cas": _fallback_scope_cas(d),
        "manifest_sha256": manifest.get("manifest_sha256"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "errors": sorted(set(errors)),
    })
    return stats


def format_union_line(stats: dict) -> str:
    """The one-line summary used in logs, matching the Observer's progress vocabulary."""
    total = stats.get("batch_molecules") or 0
    pct = 100.0 * stats.get("union", 0) / total if total else 0.0
    askcos = stats.get('askcos')
    parts = [f"Union Buyable SMILES: {stats.get('union', 0)}/{total} ({pct:.1f}%)",
             f"ASKCOS: {'not scanned' if askcos is None else askcos}"]
    for key, label in (("lookchem", "LookChem"), ("chemicalbook", "ChemBook")):
        value = stats.get(key)
        parts.append(f"{label}: {'not scanned' if value is None else value}")
    return " | ".join(parts)


def build_union_summary(suppliers_dir: Path | str) -> dict:
    """Full report payload: statistics + the reporting caveats that must travel with them."""
    stats = three_source_stats(suppliers_dir)
    stats["price_availability"] = {
        "askcos": "listed",
        "lookchem": "supplier count only",
        "chemicalbook": "company names only",
    }
    stats["note"] = ("Prices are available for the ASKCOS subset only; LookChem reports supplier "
                     "counts and ChemicalBook reports company names, neither of which carries a price.")
    return stats


def write_union_summary(suppliers_dir: Path | str, stats: dict = None) -> dict:
    """Persist ``supplier_union_summary.json``.

    EVENT-DRIVEN ONLY. Call this when a stage actually finishes -- never from
    ``validate_stage2b_outputs``, ``status`` or ``validate``. A validator that writes is the
    defect class fixed twice already in this release (Stage 4's manifest, Stage 5's mkdir);
    a read-only command must leave the workspace byte-identical.
    """
    d = Path(suppliers_dir)
    stats = stats or build_union_summary(d)
    _atomic_json(d / "supplier_union_summary.json", stats)
    return stats
