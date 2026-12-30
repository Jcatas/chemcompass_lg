"""A Stage 4 failure must be attributed to ITS molecule.

23rd external review P3-7: the error handler used

    target if 'target' in locals() else p.name

and function locals survive across loop iterations. A good first file followed by a corrupt
second one therefore reported the FIRST file's target for the second file's failure -- the
diagnostics (and the retry plan built from them) pointed at the wrong molecule.
"""
import json
import tempfile
import unittest
from pathlib import Path

from stage4_routes import extract_stage4, build_stage4_manifest


def pathway(target, reactant="CCO"):
    """One pathway holding one edge.

    The payload shape is `pathways = [ [edge, ...], ... ]`: a list of pathways, each a list of
    edges whose reaction SMILES is looked up through the uuid map.
    """
    return [[{"target": "edge-1", "smiles": reactant + ">>" + target}]]


def write_raw(path, target, pathways, uuid2smiles):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"target_smiles": target, "status": "success",
                                "pathways": pathways, "uuid2smiles": uuid2smiles}),
                    encoding="utf-8")


class Stage4ErrorAttributionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.raw = self.root / "raw"
        self.out = self.root / "out"
        self.raw.mkdir()

    def test_a_corrupt_file_is_not_blamed_on_the_previous_molecule(self):
        write_raw(self.raw / "a.json", "TARGET-A", pathway("TARGET-A"), {"edge-1": "CCO>>TARGET-A"})
        manifest = build_stage4_manifest(self.raw, self.out, write=False)
        # The manifest is built from the files that parse; the corrupt one is added afterwards,
        # which is exactly the situation the bug needed.
        (self.raw / "b.json").write_text("{not json", encoding="utf-8")

        report = extract_stage4(self.raw, self.out, manifest=manifest)

        self.assertEqual(report["success_count"], 1)
        self.assertEqual(len(report["pathway_errors"]), 1)
        error = report["pathway_errors"][0]
        self.assertEqual(error["source_file"], "b.json")
        self.assertIsNone(error["target_smiles"],
                          "the failure was attributed to another molecule's target")
        self.assertNotIn("TARGET-A", report["failed"])
        self.assertEqual(report["failed"], ["b.json"])

    def test_the_successful_molecule_still_produces_its_routes(self):
        write_raw(self.raw / "a.json", "TARGET-A", pathway("TARGET-A"), {"edge-1": "CCO>>TARGET-A"})
        manifest = build_stage4_manifest(self.raw, self.out, write=False)
        report = extract_stage4(self.raw, self.out, manifest=manifest)
        self.assertEqual(report["failed"], [])
        self.assertEqual(report["success_count"], 1)

    def test_two_consecutive_failures_do_not_inherit_each_other(self):
        write_raw(self.raw / "a.json", "TARGET-A", pathway("TARGET-A"), {"edge-1": "CCO>>TARGET-A"})
        manifest = build_stage4_manifest(self.raw, self.out, write=False)
        (self.raw / "b.json").write_text("{not json", encoding="utf-8")
        (self.raw / "c.json").write_text("{also not json", encoding="utf-8")
        report = extract_stage4(self.raw, self.out, manifest=manifest)
        self.assertEqual([e["source_file"] for e in report["pathway_errors"]], ["b.json", "c.json"])
        self.assertEqual([e["target_smiles"] for e in report["pathway_errors"]], [None, None])


if __name__ == "__main__":
    unittest.main(verbosity=2)
