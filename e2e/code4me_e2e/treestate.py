"""The exact identity of the two repositories a run tested (Git is only read).

For each repository of the workspace (``code4me2-server`` and ``code4me2``) a state is
``{"path", "commit", "branch", "dirty", "fingerprint"}``:

* ``commit``: HEAD; ``branch``: the checked-out branch (``HEAD`` when detached);
* ``dirty``: tracked changes, staged changes or an untracked, non-ignored file;
* ``fingerprint``: SHA-256 over the commit, ``git diff HEAD --binary`` (working tree
  against HEAD), ``git diff --cached HEAD --binary`` (the index against HEAD) and the
  names and contents of the untracked, non-ignored files. It changes whenever tracked
  content, the index or such a file changes; two clean checkouts of one commit share it.

A repository that cannot be read (missing checkout, no Git, a failing command) gets an
``error``, ``dirty: true`` and no fingerprint: it never counts as clean and never matches
evidence.

Read-only by construction: only ``rev-parse``, ``diff``, ``ls-files`` and ``status`` run,
always with ``--no-optional-locks`` (``git status`` would otherwise refresh the index),
and with the variables that redirect Git to another repository removed from the
environment.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import paths

#: The two repositories of the workspace, in report order.
REPOSITORIES: Tuple[str, ...] = ("code4me2-server", "code4me2")

#: The only Git subcommands this module runs (all read-only).
READ_ONLY_SUBCOMMANDS = frozenset({"rev-parse", "diff", "ls-files", "status"})

#: Variables that would point ``git -C <repo>`` at another repository or index.
_REDIRECTING_VARIABLES = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX",
)

_DIFF_OPTIONS = ("--binary", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames")

GIT_TIMEOUT_SECONDS = 120


class GitError(RuntimeError):
    """A Git command could not run or failed."""


#: ``(repository path, arguments) -> stdout bytes``; raises :class:`GitError`.
GitRunner = Callable[[Path, Sequence[str]], bytes]


def git_environment(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The environment for every Git call: no redirection, no prompt, no optional locks."""
    env = dict(os.environ if environ is None else environ)
    for name in _REDIRECTING_VARIABLES:
        env.pop(name, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def git_command(repo: Path, args: Sequence[str]) -> List[str]:
    """The full command line; refuses anything but the read-only subcommands."""
    if not args or args[0] not in READ_ONLY_SUBCOMMANDS:
        raise GitError(f"refusing a Git command that is not read-only: {list(args)[:1]}")
    return ["git", "-C", str(repo), "--no-optional-locks", "-c", "core.quotePath=true", *args]


def run_git(repo: Path, args: Sequence[str]) -> bytes:
    command = git_command(repo, args)
    try:
        completed = subprocess.run(command, capture_output=True, timeout=GIT_TIMEOUT_SECONDS,
                                   env=git_environment(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitError(f"git {args[0]} could not run: {error}") from error
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GitError(f"git {args[0]} exited {completed.returncode}: {detail[-1] if detail else 'no output'}")
    return completed.stdout


def split_nul(output: bytes) -> List[str]:
    return [os.fsdecode(item) for item in output.split(b"\0") if item]


def file_digest(path: Path) -> str:
    """Content hash of one untracked file (a symbolic link hashes its target text)."""
    try:
        if path.is_symlink():
            return hashlib.sha256(b"symlink\0" + os.fsencode(os.readlink(path))).hexdigest()
        digest = hashlib.sha256(b"file\0")
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError as error:
        return hashlib.sha256(f"unreadable\0{type(error).__name__}".encode()).hexdigest()


def fingerprint(commit: str, diff_head: bytes, diff_cached: bytes,
                untracked: Sequence[Tuple[str, str]]) -> str:
    """SHA-256 over the commit, both diffs and ``(name, content hash)`` of untracked files."""
    digest = hashlib.sha256()
    for label, value in (("commit", commit.encode()),
                         ("diff-head", hashlib.sha256(diff_head).hexdigest().encode()),
                         ("diff-cached", hashlib.sha256(diff_cached).hexdigest().encode())):
        digest.update(label.encode() + b"\0" + value + b"\0")
    for name, content in sorted(untracked):
        digest.update(b"untracked\0" + os.fsencode(name) + b"\0" + content.encode() + b"\0")
    return digest.hexdigest()


def _unreadable(path: Optional[Path], error: str) -> Dict[str, object]:
    return {"path": str(path) if path is not None else None, "commit": None, "branch": None,
            "dirty": True, "fingerprint": None, "error": error}


def read_repository(path: Optional[Path], git: GitRunner = run_git) -> Dict[str, object]:
    """One repository's state; never raises."""
    if path is None or not Path(path).is_dir():
        return _unreadable(path, "repository not found (is the workspace laid out as "
                                 "<workspace>/code4me2 + <workspace>/code4me2-server?)")
    try:
        top = Path(os.fsdecode(git(Path(path), ["rev-parse", "--show-toplevel"]).strip()))
        commit = git(top, ["rev-parse", "--verify", "HEAD"]).decode().strip()
        branch = git(top, ["rev-parse", "--abbrev-ref", "HEAD"]).decode().strip()
        diff_head = git(top, ["diff", "HEAD", *_DIFF_OPTIONS])
        diff_cached = git(top, ["diff", "--cached", "HEAD", *_DIFF_OPTIONS])
        untracked_names = split_nul(git(top, ["ls-files", "--others", "--exclude-standard", "-z"]))
        status = git(top, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    except GitError as error:
        return _unreadable(Path(path), str(error))
    untracked = [(name, file_digest(top / name)) for name in untracked_names]
    dirty = bool(diff_head or diff_cached or untracked or status.strip(b"\0"))
    return {"path": str(top), "commit": commit, "branch": branch, "dirty": dirty,
            "fingerprint": fingerprint(commit, diff_head, diff_cached, untracked)}


def repository_paths() -> Dict[str, Optional[Path]]:
    """Where the two repositories are: the workspace root's children, else the harness's own."""
    root = paths.WORKSPACE_ROOT
    if root is not None:
        return {"code4me2-server": root / "code4me2-server", "code4me2": root / "code4me2"}
    return {"code4me2-server": paths.E2E_DIR.parent, "code4me2": None}


def read(git: GitRunner = run_git,
         locations: Optional[Mapping[str, Optional[Path]]] = None) -> Dict[str, Dict[str, object]]:
    """The state of both repositories, keyed by repository name."""
    locations = repository_paths() if locations is None else locations
    return {name: read_repository(locations.get(name), git) for name in REPOSITORIES}


def _identity(state: Optional[Mapping[str, object]]) -> Tuple[object, ...]:
    state = state or {}
    return (state.get("commit"), state.get("fingerprint"), state.get("dirty"), state.get("error"))


def identical(before: Mapping[str, Mapping[str, object]], after: Mapping[str, Mapping[str, object]]) -> bool:
    """True when nothing a run could have tested changed between two reads."""
    return all(_identity(before.get(name)) == _identity(after.get(name)) for name in REPOSITORIES)


def readable(state: Optional[Mapping[str, object]]) -> bool:
    return bool(state) and not state.get("error") and bool(state.get("commit")) \
        and bool(state.get("fingerprint"))


def unclean_repositories(tree: Mapping[str, Mapping[str, object]]) -> Dict[str, str]:
    """``repository -> why`` for every repository that is dirty or cannot be read."""
    found: Dict[str, str] = {}
    for name in REPOSITORIES:
        state = tree.get(name) if isinstance(tree, Mapping) else None
        if not isinstance(state, Mapping) or not readable(state):
            found[name] = "unreadable: " + str((state or {}).get("error") or "no state recorded")
        elif state.get("dirty") is not False:
            found[name] = "dirty"
    return found


def all_clean(tree: Mapping[str, Mapping[str, object]]) -> bool:
    return not unclean_repositories(tree)


def same_working_tree(a: Mapping[str, Mapping[str, object]], b: Mapping[str, Mapping[str, object]]) -> bool:
    """Both repositories readable on both sides with equal commits and fingerprints."""
    for name in REPOSITORIES:
        left, right = a.get(name), b.get(name)
        if not (isinstance(left, Mapping) and isinstance(right, Mapping) and readable(left) and readable(right)):
            return False
        if left.get("commit") != right.get("commit") or left.get("fingerprint") != right.get("fingerprint"):
            return False
    return True


def same_commits(a: Mapping[str, Mapping[str, object]], b: Mapping[str, Mapping[str, object]]) -> bool:
    """Both repositories readable on both sides with equal commits (content may differ)."""
    for name in REPOSITORIES:
        left, right = a.get(name), b.get(name)
        if not (isinstance(left, Mapping) and isinstance(right, Mapping) and readable(left) and readable(right)):
            return False
        if left.get("commit") != right.get("commit"):
            return False
    return True


def commits(tree: Mapping[str, Mapping[str, object]]) -> Dict[str, Optional[str]]:
    return {name: (tree.get(name) or {}).get("commit") for name in REPOSITORIES}
