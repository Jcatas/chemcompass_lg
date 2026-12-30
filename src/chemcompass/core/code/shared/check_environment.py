#!/usr/bin/env python3
"""Environment readiness check for a ChemCompass backend (web service or batch job).

`pip check` only proves that the installed distributions agree with each other. It cannot tell you
that `import rdkit` works, that playwright's browser binary is present, or that a Chromium process
can actually start -- which is what a backend needs before it accepts work. This script does the
real thing: it imports every declared dependency and launches a browser once.

Usage:
    python3 code/shared/check_environment.py              # human readable
    python3 code/shared/check_environment.py --json        # machine readable
    python3 code/shared/check_environment.py --no-browser  # imports only

Exit codes: 0 = ready, 1 = a dependency is missing or the browser did not start, 2 = usage error.
"""
import argparse
import json
import os
import sys
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
REPO = CODE_ROOT.parent

# distribution name (as declared in requirements*.txt) -> import name
IMPORT_NAMES = {
    "certifi": "certifi",
    "charset-normalizer": "charset_normalizer",
    "contourpy": "contourpy",
    "cycler": "cycler",
    "et-xmlfile": "et_xmlfile",
    "et_xmlfile": "et_xmlfile",
    "fonttools": "fontTools",
    "greenlet": "greenlet",
    "idna": "idna",
    "kiwisolver": "kiwisolver",
    "lxml": "lxml",
    "matplotlib": "matplotlib",
    "numpy": "numpy",
    "openpyxl": "openpyxl",
    "packaging": "packaging",
    "pandas": "pandas",
    "pillow": "PIL",
    "playwright": "playwright",
    "pyee": "pyee",
    "pyparsing": "pyparsing",
    "python-dateutil": "dateutil",
    "python-docx": "docx",
    "pyyaml": "yaml",
    "rdkit": "rdkit",
    "requests": "requests",
    "scipy": "scipy",
    "six": "six",
    "typing-extensions": "typing_extensions",
    "typing_extensions": "typing_extensions",
    "urllib3": "urllib3",
}


def declared_distributions():
    """The distributions a backend must have: the freeze file if present, else the floor file."""
    for name in ("requirements.freeze.txt", "requirements.lock.txt", "requirements.txt"):
        path = REPO / name
        if not path.is_file():
            continue
        dists = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            dist = line.split("==")[0].split(">=")[0].split("<")[0].strip()
            if dist:
                dists.append(dist)
        if dists:
            return name, dists
    return None, []


def check_imports(dists):
    results, missing = {}, []
    for dist in dists:
        module = IMPORT_NAMES.get(dist.lower(), dist.replace("-", "_"))
        try:
            mod = __import__(module)
            results[dist] = getattr(mod, "__version__", "imported")
        except Exception as exc:                     # noqa: BLE001 - report, never crash
            results[dist] = "MISSING: %s: %s" % (type(exc).__name__, exc)
            missing.append("%s (%s)" % (dist, exc))
    return results, missing


def check_browser():
    """Launch Chromium exactly the way the workload does, and never silently change the arguments.

    The mode comes from `code/shared/browser_launch.py` -- the same module `buyable_search.py` and
    `askcos_search.py` use. A failed launch is NOT retried with different flags: an environment that
    needs `--no-sandbox` must say so through `CHEMCOMPASS_BROWSER_NO_SANDBOX`, and the report then
    shows the mode and the degradation instead of hiding it.
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                          # noqa: BLE001
        return {"ok": False, "error": "playwright is not importable: %s" % exc}

    from browser_launch import NO_SANDBOX_ENV, is_degraded, launch_chromium_sync, launch_mode

    report = {"ok": False, "version": None, "launch": launch_mode(), "degraded": is_degraded(),
              "error": None}
    try:
        with sync_playwright() as pw:
            browser = launch_chromium_sync(pw)
            try:
                page = browser.new_page()
                page.set_content("<h1 id='probe'>ChemCompass</h1>")
                text = page.inner_text("#probe")
                ok = text.strip() == "ChemCompass"
                report.update({"ok": ok, "version": browser.version,
                               "error": None if ok else "the page rendered %r" % text})
            finally:
                browser.close()
    except Exception as exc:                          # noqa: BLE001
        report["error"] = "%s: %s" % (type(exc).__name__, exc)
        report["hint"] = ("run: python -m playwright install chromium. "
                          "In a container that cannot use the sandbox, set %s=1 -- the report will "
                          "then show launch=%s and degraded=true." % (NO_SANDBOX_ENV, "no-sandbox"))
    return report


def check_credentials():
    """Session state belongs OUTSIDE the repository -- report it when it does not.

    The tools default to ``~/.chemcompass/credentials`` (or $CHEMCOMPASS_CREDENTIAL_DIR), so a
    session file found in the checkout is a leftover from an older version or a hand-run login.
    It is a warning by default and a hard failure under ``CHEMCOMPASS_STRICT_CREDENTIALS=1`` --
    which is what a production deployment should set. Only names are reported, never contents
    (23rd external review P1-3).
    """
    try:
        from credential_paths import credential_dir, session_files_inside_repo, strict_mode
    except ImportError as exc:                        # noqa: BLE001
        return {"ok": False, "error": "credential_paths is not importable: %s" % exc}
    inside = session_files_inside_repo()
    strict = strict_mode()
    report = {"ok": not (inside and strict), "dir": str(credential_dir()), "strict": strict,
              "inside_repo": [str(p) for p in inside], "warning": None}
    if inside:
        report["warning"] = ("%d session file(s) inside the repository: %s -- move them to %s"
                             % (len(inside), ", ".join(str(p) for p in inside[:3]),
                                credential_dir()))
    return report


def check_external_tools():
    """The external locations the pipeline must be pointed at (E2E findings 1/6).

    A missing one used to be discovered by a grandchild process as
    ``[Errno 2] No such file or directory: '<ASKCOS_RECOMMENDER>'`` -- a path, not the variable
    an operator has to set -- and ``status`` showed the affected stage as merely incomplete,
    exactly like a data problem. This reports them before anything is run.
    """
    try:
        from external_tools import summary
    except ImportError as exc:                        # noqa: BLE001
        return {"ok": False, "error": "external_tools is not importable: %s" % exc, "tools": {}}
    tools = summary()
    bad = {var: spec for var, spec in tools.items() if spec["state"] != "ok"}
    return {"ok": not bad, "tools": tools, "problems": {v: s["problem"] for v, s in bad.items()}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--no-browser", action="store_true", help="skip the browser launch")
    args = parser.parse_args(argv)

    source, dists = declared_distributions()
    if not dists:
        print("no requirements file found next to this script", file=sys.stderr)
        return 2
    imports, missing = check_imports(dists)
    browser = {"ok": None, "skipped": True} if args.no_browser else check_browser()
    credentials = check_credentials()
    external = check_external_tools()
    # `ok` keeps its round-21 meaning (this interpreter/browser can serve the web backend) so
    # an existing caller's exit code does not change; the pipeline's own readiness is a
    # SEPARATE line, because a unit-test machine is legitimately not pointed at ASKCOS.
    ok = not missing and (args.no_browser or browser.get("ok")) and credentials.get("ok")
    report = {
        "ok": bool(ok),
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "declared_in": source,
        "distributions": len(dists),
        "imports": imports,
        "missing": missing,
        "browser": browser,
        "credentials": credentials,
        "external_tools": external,
        "chemcompass_root": os.environ.get("CHEMCOMPASS_ROOT"),
    }
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print("python       : %s (%s)" % (report["python"], report["executable"]))
        print("requirements : %s (%d distributions)" % (source, len(dists)))
        for dist, state in sorted(imports.items()):
            print("  %-20s %s" % (dist, state))
        if browser.get("skipped"):
            print("browser      : skipped")
        else:
            print("browser      : %s%s" % ("ok" if browser.get("ok") else "FAILED",
                                           " (%s)" % browser.get("version") if browser.get("version") else ""))
            if browser.get("error"):
                print("  error: %s" % browser["error"])
        print("credentials  : %s%s" % ("ok" if credentials.get("ok") else "FAILED",
                                        " (dir=%s%s)" % (credentials.get("dir"),
                                                         ", strict" if credentials.get("strict") else "")
                                        if credentials.get("dir") else ""))
        if credentials.get("warning"):
            print("  warning: %s" % credentials["warning"])
        if credentials.get("error"):
            print("  error: %s" % credentials["error"])
        print("external     : %s" % ("ok" if external.get("ok") else
                                        "NOT CONFIGURED (%d location(s))" % len(external.get("problems") or {})))
        for var, why in sorted((external.get("problems") or {}).items()):
            print("  %s: %s" % (var, why))
        print("RESULT       : %s" % ("READY" if ok else "NOT READY"))
        print("PIPELINE     : %s" % ("READY" if external.get("ok") else
                                     "NOT CONFIGURED — the stages listed above cannot run; "
                                     "see docs/CONFIGURATION.md"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
