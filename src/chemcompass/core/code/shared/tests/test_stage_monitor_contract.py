#!/usr/bin/env python3
import json, os, signal, subprocess, sys, tempfile, threading, time, unittest
from unittest import mock
from pathlib import Path
from stage_monitor import StageLock, read_run_state, write_run_state, summarize_fallback_progress

class MonitorContractTests(unittest.TestCase):
 def setUp(self): self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
 def tearDown(self): self.tmp.cleanup()
 def test_lock_refuses_live_owner_and_recovers_dead_owner(self):
  lock=StageLock(self.root/'stage2b.lock','stage2b','abc'); lock.acquire();
  with self.assertRaises(RuntimeError): StageLock(self.root/'stage2b.lock','stage2b','abc').acquire()
  lock.release(); (self.root/'stage2b.lock').write_text(json.dumps({'pid':99999999,'stage':'stage2b'})); recovered=StageLock(self.root/'stage2b.lock','stage2b','abc'); recovered.acquire(); self.assertTrue((self.root/'stage2b.lock').exists()); recovered.release()
 def test_dead_lock_recovery_uses_python37_compatible_unlink(self):
  p=self.root/'dead.lock'; p.write_text(json.dumps({'pid':99999999,'stage':'stage3'}))
  lock=StageLock(p,'stage3'); lock.acquire(); self.assertTrue(p.exists()); lock.release(); self.assertFalse(p.exists())
 def test_run_state_roundtrip_is_atomic_and_manifest_bound(self):
  p=self.root/'run_state.json'; write_run_state(p,{'run_id':'r1','manifest_sha256':'abc','lookchem':{'pid':1}}); self.assertEqual(read_run_state(p,'abc')['run_id'],'r1')
  with self.assertRaises(ValueError): read_run_state(p,'different')
 def test_fallback_summary_uses_fallback_denominator_and_unresolved(self):
  out=self.root/'sup'; out.mkdir(); (out/'fallback_scan_plan.json').write_text(json.dumps({'fallback_cas_count':4}))
  (out/'lookchem_scan_results.json').write_text(json.dumps({'processed_cas':2,'status_counts':{'success':1,'not_found':1,'blocked':0}}))
  summary=summarize_fallback_progress(out,'lookchem'); self.assertEqual(summary['target'],4); self.assertEqual(summary['processed'],2); self.assertEqual(summary['unresolved'],0)
 def _run_holder_and_signal(self, signum):
  lock_path=self.root/'sig.lock'
  holder=self.root/'holder.py'
  holder.write_text(
    "import sys, time\n"
    "sys.path.insert(0, %r)\n"
    "from stage_monitor import StageLock\n"
    "import os\n"
    "lk = StageLock(%r,'test-stage','m'); lk.acquire()\n"
    "print('LOCKED pid=' + str(os.getpid()), flush=True)\n"
    "while True: time.sleep(0.5)\n" % (str(Path(__file__).resolve().parents[1]), str(lock_path))
  )
  proc=subprocess.Popen([sys.executable, str(holder)], stdout=subprocess.PIPE, text=True)
  try:
   line=proc.stdout.readline().strip()
   assert line.startswith('LOCKED'), f'holder did not acquire lock: {line}'
   assert lock_path.is_file(), 'lock file missing after acquire'
   proc.send_signal(signum)
   proc.wait(timeout=10)
  finally:
   if proc.poll() is None: proc.kill(); proc.wait()
  return proc.returncode, lock_path.exists()
 def test_lock_released_on_sigterm(self):
  rc,to_exists=self._run_holder_and_signal(signal.SIGTERM)
  self.assertFalse(to_exists, f'lock file survived SIGTERM (rc={rc})')
 def test_lock_released_on_sigint(self):
  rc,to_exists=self._run_holder_and_signal(signal.SIGINT)
  self.assertFalse(to_exists, f'lock file survived SIGINT (rc={rc})')
 def test_release_is_idempotent_and_restores_handlers(self):
  p=self.root/'idempotent.lock'
  prev_term=signal.getsignal(signal.SIGTERM); prev_int=signal.getsignal(signal.SIGINT)
  lock=StageLock(p,'stageX'); lock.acquire(); lock.release(); lock.release()
  self.assertIs(signal.getsignal(signal.SIGTERM), prev_term)
  self.assertIs(signal.getsignal(signal.SIGINT), prev_int)
 def test_release_does_not_delete_a_lock_another_process_owns(self):
  """A late release() must not unlock someone else's critical section.

  Sequence: we acquire (lock file carries our lock_id) -> a stale-lock cleanup removes our
  file -> another process re-creates the same path with its own lock_id -> our atexit /
  SIGTERM handler calls release(). Without an ownership check we would unlink the live
  process's lock and let a third process enter the stage concurrently.
  """
  p=self.root/'owned.lock'
  mine=StageLock(p,'stageX','m'); mine.acquire()
  p.write_text(json.dumps({'stage':'stageX','pid':os.getpid(),'lock_id':'someone-elses-id'}))
  mine.release()
  self.assertTrue(p.exists(), 'release() deleted a lock owned by another process')
  self.assertEqual(json.loads(p.read_text())['lock_id'],'someone-elses-id')

 def test_release_still_removes_its_own_lock(self):
  p=self.root/'mine.lock'
  lock=StageLock(p,'stageX','m'); lock.acquire()
  self.assertTrue(p.exists()); lock.release()
  self.assertFalse(p.exists(), 'release() must still remove our own lock')

 def test_release_is_conservative_when_the_lock_cannot_be_read(self):
  """Item 6 of the 2026-09-24 external review.

  release() fell through to unlink() whenever reading/parsing the lock file raised, so a lock
  another process had JUST created -- file present, contents not yet written -- could be
  deleted by our late release(). Ownership cannot be proven, so do not delete.
  """
  for label, content in (('partial', '{"stage": "x", "pid": 1'), ('empty', '')):
   p=self.root/f'{label}.lock'; p.write_text(content)
   lock=StageLock(p,'stageX','m'); lock._lock_id='mine'; lock.acquired=True
   lock.release()
   self.assertTrue(p.exists(), f'release() deleted an unreadable lock ({label})')

 def test_release_leaves_an_unreadable_lock_intact_even_after_a_real_acquire(self):
  """Same defect, reached through the public API: the file on disk is replaced by a
  half-written one after we acquired, exactly what a concurrent re-acquire looks like."""
  p=self.root/'race.lock'
  mine=StageLock(p,'stageX','m'); mine.acquire()
  p.write_text('{"stage": "stageX", "pid": ')   # truncated by the other writer
  mine.release()
  self.assertTrue(p.exists(), 'a partially written lock must not be deleted')

 def test_a_half_written_lock_is_not_stolen(self):
  """A lock file another process has created but not finished writing must NOT be deleted.

  The old acquire() parsed the file, failed, set live=False and unlinked immediately -- so a
  second process could delete the first process's brand-new lock and both would enter the
  critical section. On Windows the unlink could even raise PermissionError out of acquire().
  (6th external review, 2026-09-27.)"""
  import os as _os
  p=self.root/'midwrite.lock'
  p.write_text('{"stage": "stageX", "pid": %d, "manifest_sha256":' % _os.getpid())  # truncated
  StageLock.GRACE_SECONDS=100.0; StageLock.ACQUIRE_DEADLINE=0.6; StageLock.RETRY_SLEEP=0.05
  try:
   with self.assertRaises(RuntimeError):
    StageLock(p,'stageX').acquire()
   self.assertTrue(p.is_file(),'a half-written lock must not be deleted')
   self.assertIn('"pid"',p.read_text(encoding='utf-8'))
  finally:
   StageLock.GRACE_SECONDS=10.0; StageLock.ACQUIRE_DEADLINE=15.0; StageLock.RETRY_SLEEP=0.2

 def test_an_abandoned_truncated_lock_is_recovered_after_the_grace_period(self):
  """...but a genuinely abandoned truncated lock must not deadlock the stage forever."""
  p=self.root/'abandoned.lock'; p.write_text('{not json')
  old=time.time()-3600; os.utime(p,(old,old))
  lock=StageLock(p,'stageX'); lock.acquire()
  self.assertTrue(p.is_file(),'the new lock must exist'); lock.release(); self.assertFalse(p.exists())

 def test_a_lock_that_cannot_be_removed_refuses_instead_of_proceeding(self):
  """If we cannot delete a stale lock we must REFUSE -- never assume we hold it."""
  from unittest import mock
  p=self.root/'undeletable.lock'; p.write_text(json.dumps({'stage':'stageX','pid':99999999}))
  with mock.patch.object(Path,'unlink',side_effect=PermissionError('denied')):
   with self.assertRaises(RuntimeError):
    StageLock(p,'stageX').acquire()


class BackgroundThreadLockTests(unittest.TestCase):
 """A web task runner executes stages in worker threads. `signal.signal()` only works on the main
 thread, so `acquire()` used to raise ValueError AFTER creating the lock file -- and the lock stayed
 behind, wedging the stage forever ("<stage> already locked by live PID <pid>"). Web gate item 1."""

 def setUp(self): self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
 def tearDown(self): self.tmp.cleanup()

 def test_acquire_and_release_from_a_worker_thread(self):
  lock_path=self.root/'stage3.lock'; seen={}
  def work():
   lock=StageLock(lock_path,'stage3','abc')
   try:
    lock.acquire()                                  # must NOT raise "signal only works in main thread"
    seen['acquired']=lock.acquired
    seen['exists_while_held']=lock_path.exists()
   except BaseException as e: seen['error']='%s: %s' % (type(e).__name__,e)
   finally: lock.release()
  th=threading.Thread(target=work); th.start(); th.join()
  self.assertNotIn('error',seen,seen.get('error'))
  self.assertTrue(seen['acquired']); self.assertTrue(seen['exists_while_held'])
  self.assertFalse(lock_path.exists(),'the lock file must be gone after the worker released it')

 def test_a_stage_is_not_wedged_by_a_thread_that_acquired_and_released(self):
  lock_path=self.root/'stage3.lock'
  def work():
   lock=StageLock(lock_path,'stage3','abc'); lock.acquire(); lock.release()
  th=threading.Thread(target=work); th.start(); th.join()
  again=StageLock(lock_path,'stage2b','abc'); again.acquire(); self.assertTrue(again.acquired); again.release()

 def test_a_worker_thread_leaves_no_lock_when_the_thread_is_still_running(self):
  # The lock created in a thread is still a real lock: another process must be refused meanwhile.
  lock_path=self.root/'stage3.lock'; ready=threading.Event(); done=threading.Event()
  def work():
   lock=StageLock(lock_path,'stage3','abc'); lock.acquire(); ready.set(); done.wait(5); lock.release()
  th=threading.Thread(target=work); th.start(); ready.wait(5)
  with self.assertRaises(RuntimeError): StageLock(lock_path,'stage3','abc').acquire()
  done.set(); th.join(); self.assertFalse(lock_path.exists())

 def test_a_failing_hook_install_releases_the_lock_instead_of_leaking_it(self):
  lock_path=self.root/'stage3.lock'
  def boom(self): raise ValueError('signal only works in main thread of the main interpreter')
  with mock.patch.object(StageLock,'_install_cleanup_hooks',boom):
   with self.assertRaises(ValueError): StageLock(lock_path,'stage3','abc').acquire()
  self.assertFalse(lock_path.exists(),'a hook failure must not leave the lock file behind')
  lock=StageLock(lock_path,'stage3','abc'); lock.acquire(); self.assertTrue(lock.acquired); lock.release()

 def test_signal_handlers_are_only_touched_on_the_main_thread(self):
  lock_path=self.root/'stage3.lock'
  before={s:signal.getsignal(s) for s in (signal.SIGTERM,signal.SIGINT)}
  def work():
   lock=StageLock(lock_path,'stage3','abc'); lock.acquire(); lock.release()
  th=threading.Thread(target=work); th.start(); th.join()
  after={s:signal.getsignal(s) for s in (signal.SIGTERM,signal.SIGINT)}
  self.assertEqual(before,after,'a worker thread must not install signal handlers')


if __name__=='__main__': unittest.main(verbosity=2)
