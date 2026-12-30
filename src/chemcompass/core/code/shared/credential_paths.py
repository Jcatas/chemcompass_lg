"""Where browser session state lives -- OUTSIDE the repository.

``auth_sci.json`` / ``auth_askcos.json`` are Playwright ``storage_state`` files: reusable cookies
and local storage for SciFinder / ASKCOS. Until the 23rd external review (P1-3) both tools
defaulted to a *relative* path, so a login dropped the file into the working directory -- the
checkout, when the CLIs run the tools -- and the next ``git add -A`` (which the release script
does by design) would have committed live session cookies.

Rules enforced here:

* default location: ``$CHEMCOMPASS_CREDENTIAL_DIR``, else ``~/.chemcompass/credentials``
* the target is RESOLVED to an absolute path and refused when it lands inside a git work tree --
  the 24th review (P1-2) showed that a relative override (``CHEMCOMPASS_CREDENTIAL_DIR=.``) put
  the file back in the checkout, and that the pre-write scan cannot see a file that does not
  exist yet, so "we scan before writing" was never a guard. A git-tracked ``$HOME`` (a dotfiles
  repo) does NOT blanket-exempt everything below it: the exception is limited to the DEFAULT
  directory AND only when git itself confirms that path is ignored in that work tree -- otherwise
  a user override would be waved through into a dotfiles repo (25th review, P2).
* the directory is ``0700`` and every session file is ``0600`` -- and a ``chmod`` that FAILS is
  reported (a warning, or an error under ``CHEMCOMPASS_STRICT_CREDENTIALS=1``) instead of being
  swallowed, because the mode, not the chmod call, is the guarantee (24th review, P2-3)
* a session file found INSIDE a git work tree is reported by NAME -- never its contents
* the default scan root is the real repository root (found by walking up to ``.git``), not the
  ``<repo>/code`` directory this module happens to live in (24th review, P1-2)
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

CREDENTIAL_DIR_ENV = "CHEMCOMPASS_CREDENTIAL_DIR"
STRICT_ENV = "CHEMCOMPASS_STRICT_CREDENTIALS"
DEFAULT_SUBDIR = ".chemcompass/credentials"
SESSION_FILE_NAMES = ("auth_sci.json", "auth_askcos.json")
STRICT_TRUTHY = ("1", "true", "yes", "on")


class CredentialLocationError(RuntimeError):
    """The configured credential location is inside a git work tree."""


class CredentialSecurityError(RuntimeError):
    """A credential file/directory could not be made private (strict mode only)."""


def _mode_of(path):
    try:
        return stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return None


def _report(problem, strict, what="credential path"):
    """Make a failed protection VISIBLE: raise in strict mode, warn loudly otherwise."""
    message = "%s: %s" % (what, problem)
    if strict:
        raise CredentialSecurityError(message)
    print("WARNING: " + message, file=sys.stderr)
    return message


def _looks_like_repo(directory) -> bool:
    return (Path(directory) / ".git").exists()


def repo_root_of(path):
    """The enclosing git work tree of ``path``, or None. Works for paths that do not exist yet."""
    resolved = Path(path).resolve()
    for candidate in [resolved, *resolved.parents]:
        if _looks_like_repo(candidate):
            return candidate
    return None


def repo_root_of_this_module():
    """The repository this module is installed in -- found via .git, never assumed to be ``../``.

    ``Path(__file__).parent.parent`` is ``<repo>/code``, so the old default scan root silently
    missed a leftover ``auth_sci.json`` in the repository ROOT -- the most dangerous place of all.
    """
    return repo_root_of(Path(__file__).resolve())


def _within(path, base) -> bool:
    path, base = Path(path), Path(base)
    return path == base or base in path.parents


def git_ignores(path, repo_root) -> bool:
    """True only when git itself confirms ``path`` is ignored in ``repo_root``.

    Fail-closed: no git, a git error, or a plain "not ignored" all return False, so the caller
    refuses rather than assuming a repository will not pick the path up.
    """
    if repo_root is None:
        return False
    try:
        proc = subprocess.run(["git", "-C", str(repo_root), "check-ignore", "-q", str(path)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _refuse_inside_repo(target, what):
    """Raise when ``target`` resolves into a git work tree.

    The ONE exception is the default credential directory inside a git-tracked ``$HOME``: the
    default has to live there, and a dotfiles repo only sees it if git does not ignore it. An
    override gets no such licence -- "any target is fine because $HOME is a repo" is exactly how a
    session file ends up in a dotfiles repo (25th review, P2).
    """
    resolved = Path(os.path.abspath(str(target)))
    root = repo_root_of(resolved)
    if root is None:
        return None
    try:
        home = Path.home().resolve()
    except OSError:                                   # pragma: no cover - unreadable home
        home = None
    if home is not None and root == home and _within(resolved, home / DEFAULT_SUBDIR) \
            and git_ignores(resolved, root):
        return None                                   # the default, in a dotfiles repo that ignores it
    raise CredentialLocationError(
        "%s %s is inside the git work tree %s -- session cookies must never live in a repository "
        "(they would be committed by `git add -A`). Point %s somewhere outside the checkout, "
        "e.g. %s%s" % (what, resolved, root, CREDENTIAL_DIR_ENV, Path.home() / DEFAULT_SUBDIR,
                       " (a dotfiles repository only exempts the default directory, and only when "
                       "it is git-ignored: add it to .gitignore or move the directory)" if
                       home is not None and root == home else ""))


def credential_dir() -> Path:
    """Absolute path of the session-state directory (never inside the repository)."""
    override = os.environ.get(CREDENTIAL_DIR_ENV, "").strip()
    directory = Path(override).expanduser() if override else (Path.home() / DEFAULT_SUBDIR)
    if not directory.is_absolute():
        directory = Path.cwd() / directory       # a RELATIVE override is resolved, then judged
    directory = Path(os.path.abspath(str(directory)))
    _refuse_inside_repo(directory, "credential directory")
    return directory


def credential_file(name: str) -> Path:
    """Absolute path of one credential file. ``name`` is a name, never a path."""
    return credential_dir() / Path(str(name)).name


def assert_outside_repo(path, what="credential file") -> Path:
    """Refuse a credential target inside a git work tree -- call before writing into it."""
    resolved = Path(path)
    if not resolved.is_absolute():
        resolved = Path(os.path.abspath(str(resolved)))
    _refuse_inside_repo(resolved, what)
    return resolved


def prepare_credential_dir(directory=None, strict=None) -> Path:
    """Create the credential directory 0700, and PROVE it afterwards.

    A chmod that fails (or a umask that leaves group/other bits set) is reported: silently
    continuing would leave reusable cookies world-readable while the log says "secured".
    """
    strict = strict_mode() if strict is None else strict
    directory = assert_outside_repo(Path(directory) if directory else credential_dir(),
                                    "credential directory")
    directory.mkdir(parents=True, exist_ok=True)
    problem = None
    try:
        os.chmod(directory, 0o700)
    except OSError as exc:
        problem = "could not chmod 0700 (%s)" % exc
    mode = _mode_of(directory)
    if mode is None:
        problem = problem or "directory could not be inspected after creation"
    elif mode & 0o077:
        problem = problem or ("mode is %s, not 0700 -- other local users can read the session "
                              "state" % oct(mode))
    if problem:
        _report(problem, strict, what="credential directory %s" % directory)
    return directory


def prepare_private_file(path, strict=None) -> Path:
    """Create a session file 0600 BEFORE it is filled, so no 0644 window ever exists.

    Playwright's ``storage_state(path=...)`` truncates an existing file and keeps its mode, so
    pre-creating it privately is what makes the 0600 guarantee hold during the write too.
    """
    strict = strict_mode() if strict is None else strict
    target = assert_outside_repo(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    except FileExistsError:
        # An inherited session file may be 0644 (older releases wrote one into the checkout). It
        # must be tightened BEFORE the writer fills it: Playwright truncates an existing file and
        # KEEPS its mode, and the post-write check cannot help if that write fails halfway through
        # (25th review, P2).
        if not secure_credential_file(target, strict=False):
            _report("existing session file %s could not be made 0600 before the login writes "
                    "session cookies into it" % target, strict, what="credential file")
    except OSError as exc:
        _report("could not create %s with 0600 (%s)" % (target, exc), strict,
                what="credential file")
    return target


def secure_credential_file(path, strict=None) -> bool:
    """chmod 0600 and VERIFY it. Returns False when the file is not provably private."""
    strict = strict_mode() if strict is None else strict
    target = Path(path)
    problem = None
    try:
        os.chmod(target, 0o600)
    except OSError as exc:
        problem = "could not chmod 0600 (%s)" % exc
    mode = _mode_of(target)
    if mode is None:
        problem = problem or "file does not exist"
    elif mode & 0o077:
        problem = problem or "mode is %s, not 0600 -- the session cookie is readable by others" % oct(mode)
    if problem:
        _report(problem, strict, what="credential file %s" % target)
        return False
    return True


def session_files_inside_repo(root=None):
    """Session/credential files that sit inside a git work tree, sorted.

    A file left behind by an older checkout, or by a hand-run ``login()``, must not reach a
    commit, a release package or a download -- so the release and the tools both ask this.
    The default root is the real repository root (see ``repo_root_of_this_module``).
    """
    if root:
        base = Path(root).resolve()
    else:
        base = repo_root_of_this_module() or Path(__file__).resolve().parents[1]
    names = set(SESSION_FILE_NAMES)
    found = []
    for candidate in base.rglob("*.json"):
        if candidate.name not in names and "storage_state" not in candidate.name:
            continue
        try:
            if repo_root_of(candidate):
                found.append(candidate)
        except OSError:
            continue
    return sorted(found)


def strict_mode() -> bool:
    return os.environ.get(STRICT_ENV, "").strip().lower() in STRICT_TRUTHY


def check_credentials_not_in_repo(root=None, strict=None, log=print):
    """Warn -- or refuse -- when a session file lives inside the repository.

    ``CHEMCOMPASS_STRICT_CREDENTIALS=1`` (production) raises; otherwise the caller gets a
    warning naming the files and the credential directory. Contents are never printed.
    """
    found = session_files_inside_repo(root)
    strict = strict_mode() if strict is None else strict
    if found:
        message = ("session files inside the repository: %s -- move them to %s (or set %s); "
                   "they must never be committed, packaged or served"
                   % (", ".join(str(p) for p in found[:5]), credential_dir(), CREDENTIAL_DIR_ENV))
        if strict:
            raise RuntimeError(message)
        log("WARNING: " + message)
    return found
