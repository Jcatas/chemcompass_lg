#!/usr/bin/env python3
"""Fail when a tree contains text a non-Chinese user could see.

    python tools/check_english.py <tree> [--allow path ...] [--suffix .py .md ...]

Exit code 1 lists every offending file:line. Used by tests/test_english_only.py and usable in
CI for any tree (the web repo, the release tree) without importing this package.

**Scope is what a user can see, not what is on disk.** In a git checkout the scan covers tracked
files plus untracked files git does not ignore -- so a new file cannot slip in unscanned, while
`runs/` (624 MB of live run workspaces, deliberately git-ignored, carrying Chinese acceptance
notes) stays out. Before this rule an ignored `runs/` directory failed the gate for content that is
not part of the delivered tree. `--include-ignored` restores a full walk for a one-off audit.

Deliberate allowlist: ``src/chemcompass/agent/aliases.py`` -- request vocabulary, not messages.
The ChemicalBook scraper regexes are data patterns for a Chinese site and are reported, not
translated.
"""
from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

CJK = re.compile(r"[\u4e00-\u9fff]")
DEFAULT_SUFFIXES = (".py", ".md", ".toml", ".txt", ".cfg", ".yaml", ".yml", ".json", ".html", ".js", ".ts", ".tsx")
SKIP_DIRS = {"node_modules", "__pycache__", ".pytest_cache", ".git", ".venv",
             "venv", "dist", "build", ".next", "cache"}
#: Directories the pipeline writes at run time. Kept out even when git would happily track them,
#: because they hold machine-specific copies of live workspaces, not the deliverable.
RUNTIME_DIRS = {"runs", "runtime"}


def git_scope(tree: pathlib.Path) -> list[str] | None:
    """Tracked + untracked-and-not-ignored paths, or None when git cannot answer.

    `None` is not a failure: an exported tree (a release zip, a copied directory) has no git and is
    walked directly. The caller must not read `None` as "nothing to scan".
    """
    try:
        done = subprocess.run(
            ["git", "-C", str(tree), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return [name for name in done.stdout.decode("utf-8", "replace").split("\0") if name]


def _paths(tree: pathlib.Path, include_ignored: bool) -> list[tuple[str, pathlib.Path]]:
    names = None if include_ignored else git_scope(tree)
    if names is None:
        return [(path.relative_to(tree).as_posix(), path)
                for path in sorted(tree.rglob("*")) if path.is_file()]
    return [(name, tree / name) for name in sorted(set(names))]


def scan(tree, allow: set[str], suffixes: set[str], skip_backups: bool,
         include_ignored: bool = False) -> list[tuple[str, int, str]]:
    tree = pathlib.Path(tree)
    hits = []
    for rel, path in _paths(tree, include_ignored):
        if path.suffix not in suffixes or not path.is_file():
            continue
        parts = pathlib.PurePosixPath(rel).parts
        skip = SKIP_DIRS if include_ignored else SKIP_DIRS | RUNTIME_DIRS
        if any(part in skip for part in parts):
            continue
        if rel in allow:
            continue
        if skip_backups and (".bak" in path.name or path.name.endswith(".pyc")):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if CJK.search(line):
                hits.append((rel, lineno, line.strip()[:160]))
    return hits


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree", nargs="?", default=".")
    parser.add_argument("--allow", nargs="*", default=["src/chemcompass/agent/aliases.py"],
                        help="tree-relative paths exempted (data vocabulary)")
    parser.add_argument("--suffix", nargs="*", default=list(DEFAULT_SUFFIXES))
    parser.add_argument("--keep-backups", action="store_true")
    parser.add_argument("--include-ignored", action="store_true",
                        help="walk everything, including git-ignored run workspaces")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    hits = scan(pathlib.Path(args.tree), set(args.allow), set(args.suffix),
                skip_backups=not args.keep_backups, include_ignored=args.include_ignored)
    files = sorted({h[0] for h in hits})
    if not hits:
        if not args.quiet:
            print("OK: no non-English text in %s" % args.tree)
        return 0
    print("%d line(s) in %d file(s) contain non-English text under %s:"
          % (len(hits), len(files), args.tree))
    for rel, lineno, line in hits:
        print("  %s:%d: %s" % (rel, lineno, line))
    return 1


if __name__ == "__main__":
    sys.exit(main())
