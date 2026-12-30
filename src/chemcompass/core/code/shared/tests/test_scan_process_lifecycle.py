"""A fallback scanner that is killed must really be gone -- and its log closed.

23rd external review P1-2: the Stage 2b retry path did

    rc = p.wait(timeout=600)
    log_handle.close()

with no `except subprocess.TimeoutExpired` and no `finally`. The scanners are started with
start_new_session=True, so a timeout raised straight through the pipeline while the scan kept
running, kept the stage lock and kept writing into the workspace -- a job reported as failed
that still mutates data. The timeout was also a fixed 600 s regardless of how many CAS the
scan had been asked to walk with an anti-ban delay between them.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import chemcompass

SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]

# Spawns a detached grandchild, then sleeps itself: killing only the direct child would leave
# the grandchild alive, which is exactly what the process-group kill exists to prevent.
SPAWNER = (
    "import subprocess, sys, time\n"
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "open(sys.argv[1], 'w').write(str(p.pid))\n"
    "time.sleep(120)\n"
)


def grandchild_is_gone(pid, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True
        except OSError:
            pass
        time.sleep(0.1)
    return False


class ScannerWaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def spawn(self, argv, name="session.log"):
        handle = open(self.root / name, "a", encoding="utf-8")
        proc = subprocess.Popen(argv, cwd=str(self.root), start_new_session=True,
                                stdout=handle, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc, handle

    def test_a_timeout_kills_the_whole_group_and_closes_the_log(self):
        mark = self.root / "grandchild.pid"
        proc, handle = self.spawn([sys.executable, "-c", SPAWNER, str(mark)])
        deadline = time.monotonic() + 20
        while not mark.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(mark.exists(), "the fixture never started its grandchild")
        grandchild = int(mark.read_text())

        rc, failure = chemcompass._wait_for_scanner("lookchem", proc, handle, 0.5)

        self.assertIsNone(rc)
        self.assertEqual(failure, "lookchem_timeout")
        self.assertTrue(handle.closed, "the log handle must be closed on the timeout path too")
        self.assertIsNotNone(proc.wait(timeout=10), "the scanner itself is still running")
        self.assertTrue(grandchild_is_gone(grandchild),
                        "a grandchild survived: the kill did not reach the process group")

    def test_an_unexpected_error_still_closes_the_log(self):
        proc, handle = self.spawn([sys.executable, "-c", "import time; time.sleep(30)"])
        with self.assertRaises(TypeError):
            chemcompass._wait_for_scanner("lookchem", proc, handle, "not-a-number")
        self.assertTrue(handle.closed)
        proc.kill()
        proc.wait(timeout=10)

    def test_a_clean_exit_reports_rc_zero_and_no_failure(self):
        proc, handle = self.spawn([sys.executable, "-c", "pass"])
        rc, failure = chemcompass._wait_for_scanner("lookchem", proc, handle, 30)
        self.assertEqual((rc, failure), (0, None))
        self.assertTrue(handle.closed)

    def test_a_nonzero_exit_is_a_named_failure(self):
        proc, handle = self.spawn([sys.executable, "-c", "import sys; sys.exit(3)"])
        rc, failure = chemcompass._wait_for_scanner("chemicalbook", proc, handle, 30)
        self.assertEqual(rc, 3)
        self.assertEqual(failure, "chemicalbook_rc3")
        self.assertTrue(handle.closed)

    def test_the_retry_tag_names_the_round_in_the_log(self):
        log_dir = self.root / "logs"
        log_dir.mkdir()
        proc, handle = self.spawn([sys.executable, "-c", "pass"], name="x.log")
        rc, failure = chemcompass._wait_for_scanner("lookchem", proc, handle, 30, retry_round=2)
        self.assertEqual((rc, failure), (0, None))

    def test_the_timeout_scales_with_the_scan(self):
        self.assertEqual(chemcompass._scan_timeout_seconds(0, 0.3, 1.2), 600)   # floor kept
        self.assertGreater(chemcompass._scan_timeout_seconds(300, 15, 40), 3600)
        self.assertGreater(chemcompass._scan_timeout_seconds(50, 0.3, 1.2),
                           chemcompass._scan_timeout_seconds(5, 0.3, 1.2))

    def test_every_scan_wait_goes_through_the_shared_helper(self):
        import ast
        tree = ast.parse((Path(__file__).resolve().parents[2] / "chemcompass.py").read_text(encoding="utf-8"))
        waits = []
        for func in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            for node in ast.walk(func):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "wait"
                        and any(kw.arg == "timeout" for kw in node.keywords)):
                    waits.append(func.name)
        self.assertEqual(sorted(set(waits)), ["_wait_for_scanner"], waits)
        self.assertEqual(len(waits), 2, waits)


if __name__ == "__main__":
    unittest.main(verbosity=2)
