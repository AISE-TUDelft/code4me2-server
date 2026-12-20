"""Bounded subprocesses; only terminate process groups created by this run."""
from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path


def _signal_group(process: subprocess.Popen, signum: int) -> None:
    """Signal the private session's group; a group with nothing left to signal is done.

    macOS answers ``EPERM`` (not ``ESRCH``) when the group's only members are exited, unreaped
    processes, e.g. a Gradle launcher whose IDE an IDE-layer step killed (issue 21's real run).
    That is only accepted once the launcher itself has exited; a live one still raises.
    """
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass
    except PermissionError:
        if process.poll() is None:
            raise


def stop(process: subprocess.Popen, timeout: int = 15) -> None:
    _signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    # A Gradle launcher may exit before its IDE child. Kill any remaining
    # members of the private session even when the launcher already exited.
    _signal_group(process, signal.SIGKILL)
    process.wait(timeout=timeout)


def run(command: list[str], *, cwd: Path, log_path: Path,
        env: dict | None = None, timeout: int = 1200) -> int:
    with log_path.open("w", encoding="utf-8") as log:
        log.write("# " + " ".join(command) + "\n")
        log.flush()
        child = subprocess.Popen(command, cwd=cwd, env=env, stdout=log,
                                 stderr=subprocess.STDOUT, start_new_session=True)
        try:
            return child.wait(timeout=timeout)
        finally:
            stop(child)
