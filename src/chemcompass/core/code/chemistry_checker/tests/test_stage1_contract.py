import csv
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def load_orchestrator():
        # chemcompass.py is the orchestrator at the code root; this file lives in
    # <module>/tests/, so resolve against the code tree, not the test directory.
    path = Path(__file__).resolve().parents[2] / "chemcompass.py"
    spec = importlib.util.spec_from_file_location("chemcompass_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_csv(path, rows, header=("SMILES", "sources")):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)


class Stage1ContractTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.mod = load_orchestrator()
        self.workdir_patch = patch.object(self.mod, "WORK_DIR", self.root / "workspace")
        self.workdir_patch.start()

    def tearDown(self):
        self.workdir_patch.stop()
        self.tempdir.cleanup()

    def test_valid_csv_requires_exact_contract(self):
        write_csv(
            self.mod.WORK_DIR / "01_smiles/all_smiles.csv",
            [["CCO", "system_a"], ["CC=O", "system_a|system_b"]],
        )
        valid, summary = self.mod.validate_stage1_output(expected_sources={"system_a", "system_b"})
        self.assertTrue(valid, summary)
        self.assertEqual(summary["rows"], 2)
        self.assertEqual(summary["multi_source"], 1)

    def test_invalid_csv_is_not_accepted_merely_because_it_exists(self):
        write_csv(
            self.mod.WORK_DIR / "01_smiles/all_smiles.csv",
            [["CCO", "system_a"], ["CCO", "system_a"], ["", "system_b"]],
        )
        valid, summary = self.mod.validate_stage1_output(expected_sources={"system_a", "system_b"})
        self.assertFalse(valid)
        self.assertIn("duplicate_smiles", summary["errors"])
        self.assertIn("empty_smiles", summary["errors"])

    def test_source_manifest_resolves_relative_paths_against_runtime_root(self):
        manifest = self.root / "sources.json"
        manifest.write_text(
            '{"sources": [{"label": "system_a", "path": "a/output.sdf"}, '
            '{"label": "system_b", "path": "b/output.sdf"}]}'
        )
        pairs = self.mod.load_stage1_sources(manifest, self.root / "arbitrary_input_root")
        self.assertEqual(
            pairs,
            [("system_a", self.root / "arbitrary_input_root/a/output.sdf"),
             ("system_b", self.root / "arbitrary_input_root/b/output.sdf")],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
