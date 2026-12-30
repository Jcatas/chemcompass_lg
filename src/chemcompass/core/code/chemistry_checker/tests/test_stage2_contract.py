import csv
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


def load_module():
    path = Path(__file__).resolve().parents[1] / "stage2_cas.py"
    spec = importlib.util.spec_from_file_location("stage2_cas_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stage1_csv(root, smiles):
    path = root / "01_smiles/all_smiles.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh); writer.writerow(["SMILES", "sources"])
        writer.writerows((smi, "source_a") for smi in smiles)
    return path


def write_outputs(root, cas, no_cas, failed):
    out = root / "02_cas"; out.mkdir(parents=True, exist_ok=True)
    (out / "cas.json").write_text(json.dumps(cas))
    (out / "no_cas.txt").write_text("".join(f"{x}\n" for x in no_cas))
    (out / "failed.txt").write_text("".join(f"{x}\n" for x in failed))


class Stage2ContractTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "workspace"
        self.mod = load_module()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_complete_partition_with_valid_cas_passes(self):
        source = stage1_csv(self.root, ["CCO", "CC=O", "CCC"])
        write_outputs(self.root, {"CCO": ["64-17-5"]}, ["CC=O", "CCC"], [])
        ok, report = self.mod.validate_stage2_output(source, self.root / "02_cas")
        self.assertTrue(ok, report)
        self.assertEqual(report["input_count"], 3)
        self.assertEqual(report["failed_count"], 0)

    def test_overlapping_cas_and_no_cas_fails(self):
        source = stage1_csv(self.root, ["CCO", "CC=O"])
        write_outputs(self.root, {"CCO": ["64-17-5"]}, ["CCO", "CC=O"], [])
        ok, report = self.mod.validate_stage2_output(source, self.root / "02_cas")
        self.assertFalse(ok)
        self.assertIn("overlap_cas_no_cas", report["errors"])

    def test_failed_records_make_stage_incomplete_and_create_retry_plan(self):
        source = stage1_csv(self.root, ["CCO", "CC=O"])
        write_outputs(self.root, {"CCO": ["64-17-5"]}, [], ["CC=O"])
        ok, report = self.mod.validate_stage2_output(source, self.root / "02_cas")
        self.assertFalse(ok)
        # 1 of 2 inputs failed = 50% >= the 1% strict threshold, so this is an
        # error naming the threshold that was in force. (The strict/web two-tier
        # threshold is what makes the exact suffix env-dependent — hence the
        # prefix match rather than pinning "failed_records_exceed_1pct".)
        self.assertTrue(
            any(e.startswith("failed_records_exceed_") for e in report["errors"]),
            report["errors"],
        )
        plan = self.mod.build_retry_plan(self.root / "02_cas", report)
        self.assertEqual(plan["smiles"], ["CC=O"])
        self.assertEqual(plan["action"], "retry_failed_only")

    def test_failures_under_threshold_are_incomplete_not_complete(self):
        # 1 failure in 200 inputs = 0.5% < 1% strict threshold. The old contract said that was
        # COMPLETE with a warning, which is exactly what let a molecule disappear: chemcompass
        # .stage_cas() returns immediately on `valid`, so its "merge failed records into
        # no_cas.txt" branch never ran and the molecule was in neither cas.json nor no_cas.txt
        # -- invisible to every later stage. failed.txt is a TRANSIENT artifact; a non-empty
        # one is never a finished stage. (6th external review, 2026-09-27.)
        ok_smiles = ["C" * (i + 2) for i in range(199)]
        source = stage1_csv(self.root, ok_smiles + ["CCO"])
        write_outputs(self.root, {s: ["64-17-5"] for s in ok_smiles}, [], ["CCO"])
        ok, report = self.mod.validate_stage2_output(source, self.root / "02_cas")
        self.assertFalse(ok, "unresolved failures are not a complete Stage 2 state")
        self.assertEqual(report["input_count"], 200)
        self.assertEqual(report["failed_count"], 1)
        self.assertIn("unresolved_failed_records", report["errors"])
        # the threshold error must NOT fire below the threshold...
        self.assertFalse([e for e in report["errors"] if e.startswith("failed_records_exceed")])
        # ...and the warning, plus the threshold actually in force, must still be reported.
        self.assertTrue(
            any("failed_records_under_" in w for w in report.get("warnings", [])),
            report.get("warnings"),
        )
        self.assertAlmostEqual(report["fail_threshold"], 0.01)

    def test_an_unresolved_molecule_is_merged_rather_than_dropped(self):
        """The merge branch in stage_cas() must actually run and account for the molecule."""
        import chemcompass
        from unittest import mock
        ok_smiles = ["C" * (i + 2) for i in range(199)]
        source = stage1_csv(self.root, ok_smiles + ["CCO"])
        write_outputs(self.root, {s: ["64-17-5"] for s in ok_smiles}, [], ["CCO"])
        with mock.patch.object(chemcompass, "WORK_DIR", self.root):
            self.assertTrue(chemcompass.stage_cas(), "under-threshold failures must be merged, not refused")
        self.assertEqual("", (self.root / "02_cas/failed.txt").read_text(encoding="utf-8").strip())
        self.assertIn("CCO", (self.root / "02_cas/no_cas.txt").read_text(encoding="utf-8"))
        ok, report = self.mod.validate_stage2_output(source, self.root / "02_cas")
        self.assertTrue(ok, report["errors"])
        self.assertFalse(report["failed_count"])

    def test_bad_cas_value_and_missing_input_are_rejected(self):
        source = stage1_csv(self.root, ["CCO", "CC=O"])
        write_outputs(self.root, {"CCO": ["not-a-cas"]}, [], [])
        ok, report = self.mod.validate_stage2_output(source, self.root / "02_cas")
        self.assertFalse(ok)
        self.assertIn("invalid_cas_value", report["errors"])
        self.assertIn("unaccounted_input", report["errors"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
