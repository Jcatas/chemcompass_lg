"""Reliable locks, run-state and structured progress helpers for ChemCompass."""
from __future__ import annotations
import atexit, json, os, signal, sys, threading, time, uuid
from datetime import datetime, timezone
from pathlib import Path

try:
 import fcntl   # POSIX: a real cross-process guard, released by the kernel if the holder dies
except ImportError:      # Windows: fall back to an O_EXCL guard file with the usual liveness rules
 fcntl=None

def now(): return datetime.now(timezone.utc).isoformat()
def atomic_json(path, payload):
 # The temp name MUST be unique per writer process. Two concurrent writers sharing a
 # fixed "<path>.tmp" race: the slower one finds the temp already renamed away by the
 # faster one and dies with FileNotFoundError on tmp.replace(). That is exactly what
 # happened when Stage 2b launched its two fallback scans (LookChem + ChemicalBook)
 # against the same directory -- see supplier_finder/stage2b_*_scan.py, both of which
 # write run_state.json into 02_cas/suppliers/.
 path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
 tmp=path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
 try:
  with tmp.open('w',encoding='utf-8') as f: json.dump(payload,f,ensure_ascii=False,indent=2,sort_keys=True); f.flush(); os.fsync(f.fileno())
  # os.replace, NOT Path.replace: on Python 3.10 pathlib binds os.replace through its
  # _accessor at class-definition time, so a test (or a fault injector) that patches
  # `os.replace` cannot intercept Path.replace -- the mock silently does nothing and the
  # "atomic write failed" path was never exercised on 3.10. Call it explicitly (16th-review
  # follow-up, gate item 7).
  os.replace(tmp, path)
 except BaseException:
  try: tmp.unlink()
  except OSError: pass
  raise
LOCK_GRACE_SECONDS=10.0   # an unreadable lock younger than this may still be mid-write
LOCK_MISSING='missing'; LOCK_LIVE='live'; LOCK_DEAD='dead'
LOCK_MIDWRITE='mid-write'; LOCK_ABANDONED='abandoned'; LOCK_UNKNOWN='unknown'
def pid_state(pid):
 """'alive' | 'dead' | 'unknown'. Never 'dead' unless the OS proved the process is gone.

 PermissionError means the process EXISTS and merely is not ours to signal (another uid on a
 shared host): that is alive, not dead. Anything we cannot interpret is 'unknown', and every
 caller must treat unknown as NOT removable (fail closed). The old one-liner collapsed every
 OSError into False, so a lock owned by another account looked dead -- 23rd review, P1-1.
 """
 try: pid=int(pid)
 except (TypeError,ValueError): return 'unknown'
 if pid<=0: return 'unknown'
 try: os.kill(pid,0); return 'alive'
 except ProcessLookupError: return 'dead'
 except PermissionError: return 'alive'
 except OSError: return 'unknown'
 except Exception: return 'unknown'
def pid_alive(pid): return pid_state(pid)=='alive'
def inspect_lock(path):
 """THE single judgement of a lock file -> {'state','pid','age','reason','path',...}.

 'live'      owner pid is alive                        -> never touch
 'dead'      owner pid is provably gone                -> removable
 'mid-write' content corrupt and younger than the grace -> keep, retry (NOT removable)
 'abandoned' content corrupt for longer than the grace  -> removable
 'unknown'   we could not prove anything (pid we may not signal, file we may not read, stat or
             payload shape we cannot interpret)         -> keep (fail closed)
 'missing'   no lock file

 23rd-review P1-1: pipeline_observer._startup_cleanup() used to delete ANY unparsable lock on
 sight, so it could remove the lock a worker had created microseconds earlier with O_EXCL and
 not finished writing; a second worker then entered the same critical section. Observer,
 auto_remediate and StageLock.acquire must all ask THIS function instead of each judging alone.
 """
 p=Path(path); info={'state':LOCK_MISSING,'pid':None,'age':None,'reason':'no lock file','path':str(p)}
 try: st=p.stat()
 except FileNotFoundError: return info
 except OSError as exc: info.update(state=LOCK_UNKNOWN,reason='stat failed: '+str(exc)); return info
 info['age']=max(0.0,time.time()-st.st_mtime)
 try: owner=json.loads(p.read_text(encoding='utf-8'))
 except FileNotFoundError: info.update(state=LOCK_MISSING,reason='lock file vanished'); return info
 except (json.JSONDecodeError,UnicodeDecodeError) as exc:
  # ONLY content corruption proves the writer died mid-write (a truncated or encoding-broken
  # payload). Age then decides whether it is still being written or abandoned. 24th review P2-1:
  # this branch used to fold in every OSError, so a lock we were merely NOT ALLOWED to read
  # (PermissionError, a sharing violation, a transient I/O fault) aged past the grace period and
  # became 'abandoned' -- removable -- although its owner may be perfectly alive. That directly
  # contradicted the 'unknown -> fail closed' contract below.
  if info['age']<LOCK_GRACE_SECONDS:
   info.update(state=LOCK_MIDWRITE,reason='unreadable (%s) and only %.1fs old'%(exc.__class__.__name__,info['age']))
  else:
   info.update(state=LOCK_ABANDONED,reason='unreadable (%s) for %.1fs'%(exc.__class__.__name__,info['age']))
  return info
 except OSError as exc:
  # We could not read the file. That is not evidence that its owner is gone -- fail closed.
  info.update(state=LOCK_UNKNOWN,reason='lock file could not be read (%s: %s) -- no proof the owner is gone'%(exc.__class__.__name__,exc))
  return info
 if not isinstance(owner,dict) or 'pid' not in owner:
  info.update(state=LOCK_UNKNOWN,reason='lock payload has no pid -- cannot prove the owner is gone'); return info
 pid=owner.get('pid'); info['pid']=pid
 for k in ('stage','lock_id','manifest_sha256','acquired_at'): info[k]=owner.get(k)
 state=pid_state(pid)
 if state=='alive': info.update(state=LOCK_LIVE,reason='owner pid %s is alive'%pid)
 elif state=='dead': info.update(state=LOCK_DEAD,reason='owner pid %s is gone'%pid)
 else: info.update(state=LOCK_UNKNOWN,reason='owner pid %s cannot be checked'%pid)
 return info
def lock_is_removable(info): return info.get('state') in (LOCK_DEAD,LOCK_ABANDONED)
def remove_lock_file(path):
 """UNCONDITIONAL unlink. PRIVATE to this module -- use reclaim_lock() from anywhere else.

 The unlink cannot be made conditional on what you read a moment ago, so calling this directly
 after inspect_lock() leaves a time-of-check/time-of-use window (24th review, P1-1). Kept only as
 the low-level primitive that reclaim_lock() and the guard's own fallback call.
 """
 try: Path(path).unlink(); return True,'removed '+str(path)
 except FileNotFoundError: return True,str(path)+' already gone'
 except OSError as exc: return False,'could not remove %s: %s'%(path,exc)
RECLAIM_GUARD_NAME='.reclaim.guard'
RECLAIM_TIMEOUT_SECONDS=15.0
_reclaim_local=threading.local()
class ReclaimGuard:
 """Exclusive cross-process guard around 'judge a lock -- maybe delete it -- create our own'.

 The 24th review's P1-1: inspect_lock() and the unlink are two steps and the unlink is
 unconditional, so two processes that both judge the SAME stale lock removable can interleave as
 A.deletes -> A.creates -> B.deletes(A's FRESH lock) -> B.creates, and BOTH walk away believing
 they hold the stage. Re-reading the file immediately before the unlink narrows the window but
 cannot close it; a mutex does. Every reclaimer -- StageLock.acquire, the observer's startup
 cleanup, auto_remediate -- takes this guard.

 POSIX: flock(LOCK_EX) on <locks_dir>/.reclaim.guard. The kernel drops it when the holder dies, so
 the guard itself can never become the stale lock it exists to arbitrate. Windows (no fcntl): an
 O_EXCL guard file whose JSON payload names its owner, so the SAME liveness rules as every other
 lock apply to it -- stale (dead owner) guards are reclaimed, live ones are waited for.

 Re-entrant per thread AND per guard path: reclaim_lock() nests inside a caller's guard and must
 not try to take the same flock twice (a second file description would deadlock against our own
 lock), while a genuinely different locks directory must still be taken.

 The 25th review's P1: re-entrancy used to be recorded BEFORE the guard was taken, so a single
 failed _take() (timeout, EMFILE, an fs error) left the thread believing it already held the guard
 and it silently skipped every later _take() -- mutual exclusion off for the rest of that
 thread's life, and a web worker thread lives long. The take now happens FIRST and the bookkeeping
 only records a guard that is really held.
 """
 def __init__(self,path,timeout=RECLAIM_TIMEOUT_SECONDS):
  # Canonicalize: two spellings of one locks directory must map to ONE re-entrancy key.
  self.guard=Path(os.path.realpath(str(Path(path).parent)))/RECLAIM_GUARD_NAME
  self.timeout=timeout; self._fd=None; self._token=None
 def _held(self):
  held=getattr(_reclaim_local,'held',None)
  if held is None:
   held={}; _reclaim_local.held=held
  return held
 def _take(self):
  """Take the guard and RETURN the fd. Sets self._token on the no-fcntl fallback.

  Raises when the guard cannot be taken before the timeout; the caller records nothing until this
  returns, so a failure can never leave the thread thinking it holds the guard.
  """
  self.guard.parent.mkdir(parents=True,exist_ok=True)
  deadline=time.monotonic()+self.timeout
  while True:
   if fcntl is not None:
    fd=os.open(str(self.guard),os.O_RDWR|os.O_CREAT,0o600)
    try:
     fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
     os.close(fd)
     if time.monotonic()>=deadline: raise RuntimeError('reclaim guard %s is held by another process'%self.guard)
     time.sleep(0.05); continue
    os.ftruncate(fd,0)
    os.write(fd,('%d\n'%os.getpid()).encode())
    return fd
   token=str(uuid.uuid4())
   try:
    fd=os.open(str(self.guard),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
   except FileExistsError:
    # O_EXCL is the arbiter here. A guard whose owner is provably gone is reclaimed; a LIVE one is
    # left alone and we keep waiting -- without the owner in the payload there would be nothing to
    # tell them apart, and a live holder's guard older than the grace period would be deleted.
    if lock_is_removable(inspect_lock(self.guard)): remove_lock_file(self.guard)
    if time.monotonic()>=deadline: raise RuntimeError('reclaim guard %s is held by another process'%self.guard)
    time.sleep(0.05); continue
   except OSError as exc:
    raise RuntimeError('could not create reclaim guard %s: %s'%(self.guard,exc))
   try:
    os.write(fd,json.dumps({'stage':'reclaim-guard','pid':os.getpid(),'lock_id':token,
                            'acquired_at':now()}).encode())
   except OSError as exc:
    try: os.close(fd)
    except OSError: pass
    remove_lock_file(self.guard)
    raise RuntimeError('could not write reclaim guard %s: %s'%(self.guard,exc))
   self._token=token
   return fd
 def _drop(self,fd):
  if self._token is not None:
   # Fallback only: the guard's EXISTENCE is the lock, so its owner removes it -- after checking
   # that the file is still ours (another process may have reclaimed it if we were believed dead).
   #
   # ORDER MATTERS: Windows (and anything that does not open files with FILE_SHARE_DELETE) REFUSES
   # to delete an OPEN file, so unlinking while the descriptor was still open left the guard behind
   # -- carrying our own still-live pid, which made every later acquisition in that process block
   # until the reclaim timeout (26th review, P1). Verify ownership while the descriptor is open,
   # CLOSE, then unlink; and never discard the unlink result.
   token,self._token=self._token,None
   owned=False
   try:
    owned=str(inspect_lock(self.guard).get('lock_id') or '')==token
   except OSError: pass
   try: os.close(fd)
   except OSError: pass
   fd=None
   if owned:
    ok,msg=remove_lock_file(self.guard)
    if not ok:
     # Emptied instead of left intact: an empty guard reads as mid-write, so the grace period can
     # age it into "abandoned" and the next reclaimer can take it over -- a guard that still named a
     # live owner could never be reclaimed. A permanent wedge becomes a 10-second delay.
     try:
      with open(str(self.guard),'r+b') as handle: handle.truncate(0)
     except OSError: pass
     print('WARNING: %s could not be removed (%s); emptied it so a later run can reclaim it after '
           'the grace period'%(self.guard,msg),file=sys.stderr)
  if fd is not None:
   try:
    if fcntl is not None: fcntl.flock(fd,fcntl.LOCK_UN)
   except OSError: pass
   try: os.close(fd)
   except OSError: pass
 def __enter__(self):
  held=self._held(); key=str(self.guard); depth=held.get(key,0)
  if depth:
   held[key]=depth+1; return self
  fd=self._take()          # may raise -- nothing is recorded before this succeeds
  self._fd=fd; held[key]=1
  return self
 def __exit__(self,exc_type,exc,tb):
  held=self._held(); key=str(self.guard); depth=held.get(key,0)
  if depth>1:
   held[key]=depth-1; return False
  held.pop(key,None)
  if self._fd is not None:
   fd,self._fd=self._fd,None
   self._drop(fd)
  return False


def reclaim_lock(path,expect=None,timeout=RECLAIM_TIMEOUT_SECONDS):
 """Delete a lock ONLY if it is still removable when re-judged inside the reclaim guard.

 Returns (ok, message, info). Re-judging inside the guard is what makes the deletion safe: any
 process that took the lock over in the meantime is seen as 'live' and refused. ``expect`` may
 carry the info the caller judged -- when both sides expose a lock_id they must match, so a lock
 that was REPLACED (same path, different owner) is refused rather than deleted.
 """
 path=Path(path)
 with ReclaimGuard(path,timeout):
  info=inspect_lock(path)
  if info['state']==LOCK_MISSING: return True,str(path)+' already gone',info
  if not lock_is_removable(info):
   return False,'%s is now %s (%s)'%(path,info['state'],info['reason']),info
  if expect:
   was,now=expect.get('lock_id'),info.get('lock_id')
   if was and now and was!=now:
    return False,'%s was replaced by another lock while we judged it'%path,info
  ok,msg=remove_lock_file(path)
  return ok,msg,info
class StageLock:
 def __init__(self,path,stage,manifest_sha256=None):
  self.path=Path(path); self.stage=stage; self.manifest_sha256=manifest_sha256; self.acquired=False
  self._lock_id=None
  self._prev_handlers={}; self._atexit_registered=False
 def _install_cleanup_hooks(self):
  """Install atexit + SIGTERM/SIGINT handlers so the lock file is removed on graceful termination.

  SIGNAL HANDLERS ARE MAIN-THREAD-ONLY. `signal.signal()` raises
  `ValueError: signal only works in main thread of the main interpreter` from any other thread --
  exactly what a web task runner does when it executes a stage in a thread-pool worker. Before this
  guard the ValueError escaped `acquire()` AFTER the lock file had been created, so the lock stayed
  behind and every later task for that stage was refused ("<stage> already locked by live PID
  <pid>"): the stage was wedged for good. atexit is process-global and callable from any thread, so
  the lock is still removed on a normal interpreter exit even without the signal handlers.
  """
  if self._atexit_registered: return
  atexit.register(self._safe_release)
  self._atexit_registered=True
  if threading.current_thread() is not threading.main_thread():
   return   # never touch signal handlers off the main thread
  for sig in (signal.SIGTERM, signal.SIGINT):
   prev=signal.getsignal(sig)
   self._prev_handlers[sig]=prev
   def _handler(signum, frame, _sig=sig, _prev=prev):
    self._safe_release()
    # Restore and re-raise so default signal semantics (process exit, KeyboardInterrupt) still apply.
    signal.signal(_sig, signal.SIG_DFL)
    os.kill(os.getpid(), _sig)
   signal.signal(sig, _handler)
 def _uninstall_cleanup_hooks(self):
  if self._atexit_registered:
   # atexit handlers are idempotent-safe (_safe_release is a no-op when not acquired), no deregister needed.
   self._atexit_registered=False
  for sig, prev in self._prev_handlers.items():
   try: signal.signal(sig, prev)
   except Exception: pass
  self._prev_handlers={}
 def _safe_release(self):
  try: self.release()
  except Exception: pass
 # A lock file that exists but cannot be parsed may be one another process created
 # microseconds ago and has not finished writing (os.open(O_EXCL) then json.dump+fsync). It is
 # NOT evidence of a dead owner, so it must never be deleted while that young.
 GRACE_SECONDS=LOCK_GRACE_SECONDS   # an unparseable lock younger than this is assumed to be mid-write
 ACQUIRE_DEADLINE=15.0 # give up (and refuse) rather than spin forever
 RETRY_SLEEP=0.2
 def _remove_stale(self):
  """Delete a lock file we have PROVEN dead, under the reclaim guard. False == we could not."""
  ok,_,_=reclaim_lock(self.path); return ok
 def acquire(self):
  self.path.parent.mkdir(parents=True,exist_ok=True)
  deadline=time.monotonic()+self.ACQUIRE_DEADLINE
  while True:
   blocked=None; fd=None
   # ONE critical section for judge -> reclaim -> create (24th review, P1-1). Without it two
   # processes that both judge the SAME stale lock removable interleave as
   # A.deletes -> A.creates -> B.deletes(A's fresh lock) -> B.creates, and both believe they hold
   # the stage. The guard is taken by every reclaimer (here, the observer's startup cleanup and
   # auto_remediate) and dropped by the kernel if the holder dies.
   with ReclaimGuard(self.path):
    info=inspect_lock(self.path)
    if info['state']==LOCK_LIVE:
     raise RuntimeError(f"{self.stage} already locked by live PID {info['pid']}")
    if lock_is_removable(info):
     # Provably dead, or abandoned past the grace period -- re-judged under the guard.
     ok,msg,fresh=reclaim_lock(self.path,expect=info)
     if not ok:
      if fresh.get('state')==LOCK_LIVE:
       raise RuntimeError(f"{self.stage} was taken over by live PID {fresh.get('pid')} while reclaiming it")
      raise RuntimeError(f"{self.stage}: stale lock file {self.path} could not be reclaimed: {msg}")
    elif info['state'] in (LOCK_MIDWRITE,LOCK_UNKNOWN):
     # KEEP IT AND RETRY. TREAT A YOUNG UNREADABLE LOCK AS MID-WRITE, NOT AS DEAD: a second
     # process must never delete the lock a first process created with O_EXCL microseconds ago
     # but has not finished writing (that is how two workers entered one critical section).
     # 'unknown' (a pid we may not signal, a file we may not read) also refuses rather than guesses.
     blocked=f"lock file {self.path} is {info['state']} ({info['reason']})"
    try:
     # O_EXCL is the actual cross-process guard -- taken INSIDE the guard, so nobody can delete a
     # stale lock between our judgement above and this line and then race us for the same path.
     fd=os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError:
     blocked=blocked or f"lock contention on {self.path}"
   if fd is not None: break
   if time.monotonic()>=deadline:
    if blocked and blocked.startswith('lock contention'):
     raise RuntimeError(f"{self.stage}: {blocked} (another process keeps recreating it)")
    raise RuntimeError(f"{self.stage}: {blocked} and did not clear within {self.ACQUIRE_DEADLINE:.0f}s")
   time.sleep(self.RETRY_SLEEP)
  payload={'stage':self.stage,'pid':os.getpid(),'manifest_sha256':self.manifest_sha256,'acquired_at':now(),'lock_id':str(uuid.uuid4())}
  with os.fdopen(fd,'w',encoding='utf-8') as f: json.dump(payload,f); f.flush(); os.fsync(f.fileno())
  self._lock_id=payload['lock_id']
  self.acquired=True
  try:
   self._install_cleanup_hooks()
  except BaseException:
   # A cleanup hook that cannot be registered must never cost us the lock file: release what we
   # just created and let the caller see why. (Web gate item 1, 2026-09-28.)
   self._safe_release()
   raise
  return payload
 def release(self):
  if self.acquired:
   # OWNERSHIP CHECK. The lock file carries a unique lock_id. Without checking it, this
   # process could delete a lock that is no longer its own: if a stale-lock cleanup removes
   # our file and another process re-creates it at the same path, our late release() (from
   # atexit or a SIGTERM handler) would silently unlock that live process's critical
   # section. Only remove the file when the recorded lock_id is still ours.
   try:
    owner=json.loads(self.path.read_text(encoding='utf-8'))
    if owner.get('lock_id') != self._lock_id:
     self.acquired=False; self._uninstall_cleanup_hooks(); return
   except FileNotFoundError:
    # Already gone -- nothing of ours left to remove.
    self.acquired=False; self._uninstall_cleanup_hooks(); return
   except (OSError,ValueError):
    # Read or JSON parse failed, so ownership CANNOT be proven. This is precisely the window
    # in which another process has just created its own lock and has not finished writing it
    # (or wrote a truncated file). Unlinking here would delete a LIVE lock, re-opening the
    # very race the ownership check exists to close. Be conservative: leave the file alone.
    self.acquired=False; self._uninstall_cleanup_hooks(); return
   try: self.path.unlink()
   except FileNotFoundError: pass
   self.acquired=False
   self._uninstall_cleanup_hooks()
def write_run_state(path,payload): atomic_json(path,{**payload,'updated_at':now()})
def read_run_state(path,manifest_sha256=None):
 p=Path(path)
 if not p.is_file(): return None
 data=json.loads(p.read_text(encoding='utf-8'))
 if manifest_sha256 and data.get('manifest_sha256')!=manifest_sha256: raise ValueError('run state manifest mismatch')
 return data
def summarize_fallback_progress(suppliers_dir,source):
 d=Path(suppliers_dir); plan=json.loads((d/'fallback_scan_plan.json').read_text()); target=int(plan['fallback_cas_count'])
 name='lookchem_scan_results.json' if source=='lookchem' else 'chemicalbook_slow_results.json'; progress='lookchem_scan_progress.json' if source=='lookchem' else 'chemicalbook_slow_progress.json'
 payload={}
 for p in (d/name,d/progress):
  if p.is_file(): payload=json.loads(p.read_text()); break
 results=payload.get('results',{}); counts=payload.get('status_counts') or {x.get('status','parse_error'):0 for x in []}
 if not counts:
  for x in results.values(): counts[x.get('status','parse_error')]=counts.get(x.get('status','parse_error'),0)+1
 processed=payload.get('processed_cas',payload.get('processed_count',len(results)))
 unresolved=sum(counts.get(k,0) for k in ('blocked','transient_error','parse_error'))
 return {'target':target,'processed':processed,'counts':counts,'unresolved':unresolved,'updated_at':payload.get('updated_at')}
