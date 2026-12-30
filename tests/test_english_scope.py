"""What the English gate scans: the deliverable, not the disk.

The gate failed on a Linux work machine because it walked `runs/` -- 624 MB of git-ignored live
workspaces holding Chinese acceptance notes. Content nobody ships cannot fail a shipping gate, but a
blind `runs/` exclusion would be just as wrong: a new source file must never escape the scan.

So the scope rule is git's own answer (tracked + untracked-not-ignored) with a runtime-directory
filter for trees that have no git at all. These tests pin both halves.
"""
from __future__ import annotations

import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import check_english  # noqa: E402

SUFFIXES = {".py", ".md"}
CJK_LINE = "# \u4e2d\u6587\u9a8c\u6536\u8bb0\u5f55\n"


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


@pytest.fixture()
def repo(tmp_path):
    if not shutil_which_git():
        pytest.skip("git is not installed")
    git("init", "-q", cwd=tmp_path)
    git("config", "user.email", "test@example.com", cwd=tmp_path)
    git("config", "user.name", "test", cwd=tmp_path)
    (tmp_path / ".gitignore").write_text("runs/\n")
    return tmp_path


def shutil_which_git() -> bool:
    from shutil import which

    return which("git") is not None


def hits(tree, **kwargs):
    return check_english.scan(tree, set(), SUFFIXES, skip_backups=True, **kwargs)


def test_an_ignored_run_workspace_does_not_fail_the_gate(repo):
    """The measured failure: `runs/**` carries Chinese acceptance notes and is git-ignored."""
    (repo / "runs" / "mol100").mkdir(parents=True)
    (repo / "runs" / "mol100" / "report.md").write_text(CJK_LINE, encoding="utf-8")
    (repo / "src.py").write_text("x = 1\n", encoding="utf-8")
    assert hits(repo) == []


def test_a_new_uncommitted_file_is_still_scanned(repo):
    """`git add` is not required: an untracked source file is part of the tree a reviewer builds."""
    (repo / "new_module.py").write_text(CJK_LINE, encoding="utf-8")
    found = hits(repo)
    assert [h[0] for h in found] == ["new_module.py"]
    assert found[0][1] == 1


def test_a_tracked_file_is_scanned(repo):
    (repo / "doc.md").write_text(CJK_LINE, encoding="utf-8")
    git("add", "doc.md", cwd=repo)
    assert "doc.md" in [h[0] for h in hits(repo)]


def test_include_ignored_is_the_full_audit_walk(repo):
    (repo / "runs").mkdir()
    (repo / "runs" / "note.md").write_text(CJK_LINE, encoding="utf-8")
    found = hits(repo, include_ignored=True)
    assert [h[0] for h in found] == ["runs/note.md"]


def test_a_tree_without_git_still_skips_run_workspaces(tmp_path):
    """A release zip has no `.git`. The runtime-directory filter is the fallback, and it is not
    a blanket skip: a normal source file in the same tree is still read."""
    (tmp_path / "runs" / "w").mkdir(parents=True)
    (tmp_path / "runs" / "w" / "note.md").write_text(CJK_LINE, encoding="utf-8")
    (tmp_path / "module.py").write_text(CJK_LINE, encoding="utf-8")
    assert [h[0] for h in hits(tmp_path)] == ["module.py"]


def test_this_repository_passes_its_own_gate():
    assert check_english.scan(ROOT, {"src/chemcompass/agent/aliases.py"}, SUFFIXES,
                              skip_backups=True) == []
