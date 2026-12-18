from __future__ import annotations

import codecs
import inspect
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic, perf_counter
from typing import IO, TYPE_CHECKING, Any, Callable, Iterable, Sequence
from uuid import uuid4

from code4me2_agent.acp_utils import capability_value
from code4me2_agent.async_bridge import run_awaitable_blocking
from code4me2_agent.runner_output import summarize_test_output
from code4me2_agent.telemetry import AgentTelemetryRecorder
from code4me2_agent.tool_errors import CommandNotFoundError, ToolError

if TYPE_CHECKING:
    from code4me2_agent.config import AgentConfig


_POLL_SECONDS = 0.25
_KILL_GRACE_SECONDS = 5.0
_PIPE_CHUNK_BYTES = 65536
# Streaming of running output into the tool card: at most one update per
# interval, carrying the last lines of output.
_STREAM_INTERVAL_SECONDS = 1.0
_STREAM_TAIL_LINES = 20
_STREAM_TAIL_BYTES = 4096
# Passing test runs keep only their last lines: the summary says what matters.
_PASSING_TEST_OUTPUT_LINES = 20

# Build wrappers that live in the project rather than on PATH: a bare
# ``gradlew`` runs the workspace's own copy when none is on PATH.
WORKSPACE_WRAPPERS = frozenset({"gradlew", "gradlew.bat", "mvnw", "mvnw.cmd"})
# Characters cmd.exe interprets in a batch file's arguments ("BatBadBut"):
# command separators, redirection, its escape character, variable expansion
# (``%``, and ``!`` under delayed expansion), quotes, block parentheses and line
# breaks.
_BATCH_UNSAFE_RE = re.compile(r'[&|<>^%"!()\r\n]')
# The same for the batch file's own path, except parentheses: list2cmdline
# quotes a path with spaces (``C:\Program Files (x86)\...``), and inside quotes
# cmd.exe reads them literally.
_BATCH_UNSAFE_PATH_RE = re.compile(r'[&|<>^%"!\r\n]')

# Windows: the file types CreateProcess starts (batch files through cmd.exe), in
# the default PATHEXT order. Anything else (.ps1, .py, .vbs) needs its interpreter.
_WINDOWS_PROGRAM_SUFFIXES = (".com", ".exe", ".bat", ".cmd")
_WINDOWS_BATCH_SUFFIXES = (".bat", ".cmd")

# Blocked-command matching (the study's ``commands_denylist``). Mirrors
# ``blocked_command_in`` in the backend's ``agents/tools.py``, which validates
# profiles with the same rule; keep the two in step. A suffix is ignored when names are
# compared: ``git.exe`` is ``git``, and so is a PowerShell script shim (``npm.ps1`` is
# ``npm``, which PowerShell runs before ``npm.cmd``).
_LAUNCHER_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")
# Shells, launchers and package managers: every word of their arguments is
# checked too, so ``bash -c "git push"``, ``env git push`` or ``npm x git`` cannot
# start a blocked ``git``. A package manager's subcommands and aliases that run
# a program are many (``uv run``, ``npm exec``/``x``/``explore``, ``mise x``), so
# all its arguments count: a package named like a blocked program is refused too.
_COMMAND_RUNNERS = frozenset(
    {
        "bash", "sh", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "busybox",
        "cmd", "powershell", "pwsh", "wsl",
        "env", "xargs", "sudo", "doas", "nohup", "nice", "ionice", "setsid",
        "stdbuf", "timeout", "gtimeout", "time", "watch", "command", "exec",
        "script", "arch", "caffeinate", "chroot", "su", "nix-shell", "npx", "uvx", "bunx",
        "uv", "poetry", "pipenv", "pdm", "hatch", "rye", "pixi", "conda", "mamba",
        "micromamba", "pipx", "npm", "pnpm", "yarn", "bun", "bundle", "corepack",
        "mise", "asdf", "direnv", "pyenv", "rbenv", "nodenv", "nvm", "volta",
    }
)
# Quotes only group a word (``g''it`` is ``git``); the rest separate words,
# including ``@`` before a version (``npx npm@10``, ``corepack pnpm@9``).
_QUOTES = re.compile(r"[\'\"]")
_WORD_SEPARATORS = re.compile(r"[\s;&|()<>`{}$=,@]+")


def windows_program_names(name: str, pathext: str | None = None) -> list[str]:
    """The file names Windows tries for ``name``.

    A name that ends in a program extension (``npm.cmd``, ``git.exe``) is used as
    written; any other name gets each program extension of ``PATHEXT`` in turn
    (``npm`` -> ``npm.COM``, ``npm.EXE``, ``npm.BAT``, ``npm.CMD``), as cmd.exe and
    PowerShell do. Trailing dots and spaces are dropped, as Windows drops them.
    """
    name = name.rstrip(" .")
    if not name:
        return []
    if os.path.splitext(name)[1].lower() in _WINDOWS_PROGRAM_SUFFIXES:
        return [name]
    suffixes: list[str] = []
    for suffix in (pathext or ";".join(_WINDOWS_PROGRAM_SUFFIXES)).split(";"):
        suffix = suffix.strip()
        if suffix.lower() in _WINDOWS_PROGRAM_SUFFIXES and suffix.lower() not in (
            known.lower() for known in suffixes
        ):
            suffixes.append(suffix)
    return [name + suffix for suffix in suffixes or _WINDOWS_PROGRAM_SUFFIXES]


def find_windows_program(
    name: str, *, search_path: str | None = None, pathext: str | None = None
) -> str | None:
    """The program a bare ``name`` starts on Windows: the first match on PATH, or None.

    Never the current directory: ``shutil.which``, CreateProcess and cmd.exe all
    look there first, so a ``git.exe`` planted in a repository would shadow the
    real one. Relative PATH entries are skipped for the same reason. A program in
    the project runs when it is written with a path (``.\\gradlew``).

    Only a bare name is looked up: a name with a drive or a directory
    (``C:git``, ``bin\\git``) gives None, because joining it to a PATH entry
    would keep it relative to the current directory (``C:git.exe``).
    """
    if ":" in name or "/" in name or "\\" in name:
        return None
    names = windows_program_names(name, os.environ.get("PATHEXT") if pathext is None else pathext)
    if search_path is None:
        search_path = os.environ.get("PATH", "")
    for directory in search_path.split(os.pathsep):
        directory = directory.strip().strip('"')
        if not directory or not os.path.isabs(directory):
            continue
        for candidate in names:
            full = os.path.join(directory, candidate)
            if os.path.isfile(full):
                return full
    return None


def _windows_file_program(candidate: Path) -> Path | None:
    """A program written with a path, as Windows starts it: ``.\\gradlew`` is ``gradlew.bat``.

    The PATHEXT names come first, so a Gradle project's POSIX ``gradlew`` script
    beside ``gradlew.bat`` is not picked; a file without a program extension is
    returned as written (CreateProcess then decides).
    """
    for name in windows_program_names(candidate.name, os.environ.get("PATHEXT")):
        program = candidate.with_name(name)
        if program.is_file():
            return program
    return candidate if candidate.is_file() else None


def _windows_program_identities(program: str) -> list[str]:
    """``program`` and, when it differs, the file's final long path.

    A path written with 8.3 short names (``C:\\PROGRA~1\\...\\POWERS~1.EXE``) or
    through a link names the same file as its long path; the blocked list must
    see the long name.
    """
    identities = [program]
    try:
        final = os.path.realpath(program)
    except (OSError, ValueError):
        return identities
    if _program_name(final).lower() != _program_name(program).lower():
        identities.append(final)
    return identities


def command_key(name: str) -> str:
    """The comparable program name: last path component, lower-cased, no ``.exe``.

    Trailing dots and spaces are dropped, as Windows drops them (``git.exe.``
    starts ``git.exe``).
    """
    base = re.split(r"[\\/]", name.strip().rstrip("\\/"))[-1].lower().rstrip(" .")
    for suffix in _LAUNCHER_SUFFIXES:
        if base.endswith(suffix) and len(base) > len(suffix):
            return base[: -len(suffix)].rstrip(" .")
    return base


def blocked_program(argv: Sequence[str], blocked: Iterable[str]) -> str | None:
    """The blocked program ``argv`` would start, else ``None``.

    ``argv[0]`` is compared by name (case-insensitive, any directory and
    launcher suffix ignored). When it is a shell, a launcher or a package
    manager, every plainly written word of its arguments is compared as well
    (``npm@10`` counts as ``npm``). Programs started by scripts, interpreters
    or build tools, and names disguised with escapes, are not visible here.
    """
    keys = {command_key(name) for name in blocked}
    keys.discard("")
    if not argv or not keys:
        return None
    program = command_key(argv[0])
    if program in keys:
        return program
    if program not in _COMMAND_RUNNERS:
        return None
    for argument in argv[1:]:
        for word in _WORD_SEPARATORS.split(_QUOTES.sub("", argument)):
            if word and command_key(word) in keys:
                return command_key(word)
    return None


@dataclass(frozen=True)
class CommandResult:
    argv: list[str]
    cwd: str
    backend_type: str
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    output_truncated: bool
    duration_ms: float = 0.0
    timeout_seconds: float = 0.0
    status: str = "completed"
    # Parsed counts and failing tests when argv ran a recognised test runner.
    test_summary: dict[str, Any] | None = None


@dataclass(frozen=True)
class AcpCommandExecution:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    output_truncated: bool


class AcpCommandBackend:
    def __init__(self, *, client: object, session_id: str, async_runner: object | None = None) -> None:
        self._client = client
        self._session_id = session_id
        self._async_runner = async_runner

    @property
    def terminal_enabled(self) -> bool:
        return True

    def run_command(
        self,
        *,
        command: str,
        args: list[str],
        cwd: str,
        max_output_bytes: int,
        timeout_seconds: float,
    ) -> AcpCommandExecution:
        terminal_id = self._create_terminal(
            command=command,
            args=args,
            cwd=cwd,
            output_byte_limit=max_output_bytes,
        )

        timed_out = False
        wait_response: object | None = None
        try:
            try:
                wait_response = self._wait_for_exit(terminal_id=terminal_id, timeout_seconds=timeout_seconds)
            except TimeoutError:
                timed_out = True
                self._kill_terminal(terminal_id=terminal_id)

            output_response = self._terminal_output(terminal_id=terminal_id)
            stdout, stderr, output_truncated, output_exit_code = self._parse_output_response(output_response)
            exit_code = self._parse_exit_code(wait_response)
            if exit_code is None:
                exit_code = output_exit_code
            return AcpCommandExecution(
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                timed_out=timed_out,
                output_truncated=output_truncated,
            )
        finally:
            self._release_terminal(terminal_id=terminal_id)

    def _create_terminal(
        self,
        *,
        command: str,
        args: list[str],
        cwd: str,
        output_byte_limit: int,
    ) -> str:
        method = _resolve_method(self._client, ["create_terminal", "terminal_create"])
        response = self._run_client_call(
            _invoke_with_name_fallback(
                method,
                snake_kwargs={
                    "session_id": self._session_id,
                    "command": command,
                    "args": args,
                    "cwd": cwd,
                    "output_byte_limit": output_byte_limit,
                },
                camel_kwargs={
                    "sessionId": self._session_id,
                    "command": command,
                    "args": args,
                    "cwd": cwd,
                    "outputByteLimit": output_byte_limit,
                },
            )
        )
        if isinstance(response, dict):
            terminal_id = response.get("terminal_id") or response.get("terminalId")
        else:
            terminal_id = getattr(response, "terminal_id", None) or getattr(response, "terminalId", None)
        if terminal_id is None:
            raise RuntimeError("ACP terminal backend did not return a terminal ID.")
        return str(terminal_id)

    def _wait_for_exit(self, *, terminal_id: str, timeout_seconds: float) -> object:
        method = _resolve_method(
            self._client,
            ["wait_for_terminal_exit", "terminal_wait_for_exit"],
        )
        return self._run_client_call(
            _invoke_with_name_fallback(
                method,
                snake_kwargs={
                    "session_id": self._session_id,
                    "terminal_id": terminal_id,
                },
                camel_kwargs={
                    "sessionId": self._session_id,
                    "terminalId": terminal_id,
                },
            ),
            timeout_seconds=timeout_seconds,
        )

    def _terminal_output(self, *, terminal_id: str) -> object:
        method = _resolve_method(
            self._client,
            ["get_terminal_output", "terminal_output"],
        )
        return self._run_client_call(
            _invoke_with_name_fallback(
                method,
                snake_kwargs={
                    "session_id": self._session_id,
                    "terminal_id": terminal_id,
                },
                camel_kwargs={
                    "sessionId": self._session_id,
                    "terminalId": terminal_id,
                },
            )
        )

    def _kill_terminal(self, *, terminal_id: str) -> None:
        method = _resolve_method(self._client, ["kill_terminal", "terminal_kill"])
        self._run_client_call(
            _invoke_with_name_fallback(
                method,
                snake_kwargs={
                    "session_id": self._session_id,
                    "terminal_id": terminal_id,
                },
                camel_kwargs={
                    "sessionId": self._session_id,
                    "terminalId": terminal_id,
                },
            )
        )

    def _release_terminal(self, *, terminal_id: str) -> None:
        method = _resolve_method(self._client, ["release_terminal", "terminal_release"])
        self._run_client_call(
            _invoke_with_name_fallback(
                method,
                snake_kwargs={
                    "session_id": self._session_id,
                    "terminal_id": terminal_id,
                },
                camel_kwargs={
                    "sessionId": self._session_id,
                    "terminalId": terminal_id,
                },
            )
        )

    def _run_client_call(self, result: object, timeout_seconds: float | None = None) -> object:
        if not inspect.isawaitable(result):
            return result
        if self._async_runner is not None:
            return self._async_runner.run(result, timeout_seconds=timeout_seconds)
        return run_awaitable_blocking(result, timeout_seconds=timeout_seconds)

    def _parse_output_response(self, response: object) -> tuple[str, str, bool, int | None]:
        if isinstance(response, dict):
            output = str(response.get("output", ""))
            stderr = str(response.get("stderr", ""))
            truncated = bool(response.get("truncated", False))
            exit_status = response.get("exit_status") or response.get("exitStatus") or {}
        else:
            output = str(getattr(response, "output", ""))
            stderr = str(getattr(response, "stderr", ""))
            truncated = bool(getattr(response, "truncated", False))
            exit_status = getattr(response, "exit_status", None) or getattr(response, "exitStatus", None) or {}
        exit_code = _extract_exit_code(exit_status)
        return output, stderr, truncated, exit_code

    def _parse_exit_code(self, response: object | None) -> int | None:
        if response is None:
            return None
        return _extract_exit_code(response)


def build_acp_command_backend(
    *,
    client: object,
    session_id: str,
    client_capabilities: object | None,
    async_runner: object | None = None,
) -> AcpCommandBackend | None:
    terminal_capability = capability_value(client_capabilities, "terminal")
    if not bool(terminal_capability):
        return None

    required_method_groups = [
        ["create_terminal", "terminal_create"],
        ["wait_for_terminal_exit", "terminal_wait_for_exit"],
        ["get_terminal_output", "terminal_output"],
        ["release_terminal", "terminal_release"],
        ["kill_terminal", "terminal_kill"],
    ]
    for names in required_method_groups:
        if _resolve_method(client, names) is None:
            return None

    return AcpCommandBackend(client=client, session_id=session_id, async_runner=async_runner)


class WorkspaceCommandTools:
    def __init__(
        self,
        config: AgentConfig,
        *,
        acp_backend: object | None = None,
        telemetry: AgentTelemetryRecorder | None = None,
        blocked_commands: Iterable[str] | None = None,
        timeout_seconds: float | None = None,
        max_timeout_seconds: float | None = None,
        max_output_bytes: int | None = None,
    ) -> None:
        self._config = config
        self._acp_backend = acp_backend
        self._telemetry = telemetry or AgentTelemetryRecorder(config)
        command_config = config.commands
        self._blocked_commands = tuple(
            command_config.blocked_commands if blocked_commands is None else blocked_commands
        )
        selected_timeout_seconds = command_config.timeout_seconds if timeout_seconds is None else timeout_seconds
        selected_max_timeout_seconds = (
            getattr(command_config, "max_timeout_seconds", 600.0)
            if max_timeout_seconds is None
            else max_timeout_seconds
        )
        selected_max_output_bytes = command_config.max_output_bytes if max_output_bytes is None else max_output_bytes
        self._timeout_seconds = max(1.0, float(selected_timeout_seconds))
        self._max_timeout_seconds = max(self._timeout_seconds, float(selected_max_timeout_seconds))
        self._max_output_bytes = max(1, int(selected_max_output_bytes))

    @property
    def blocked_commands(self) -> tuple[str, ...]:
        """The programs this session may not run (read-only; tool descriptions follow it)."""
        return self._blocked_commands

    @property
    def workspace_root(self) -> Path:
        return self._config.workspace_root

    def run_command(
        self,
        argv: object,
        *,
        cwd: str = ".",
        timeout_seconds: float | None = None,
        cancel_event: Event | None = None,
        on_output: Callable[[str], None] | None = None,
        tool_call_id: str | None = None,
        run_id: str | None = None,
        request_id: str | None = None,
    ) -> CommandResult:
        started_at = perf_counter()
        tool_call_id = tool_call_id or uuid4().hex
        run_id = run_id or uuid4().hex
        request_id = request_id or uuid4().hex

        normalized_argv = self._normalize_argv_or_record_denial(
            argv=argv,
            tool_call_id=tool_call_id,
            run_id=run_id,
            request_id=request_id,
            started_at=started_at,
        )
        command_name = _program_name(normalized_argv[0])
        self._check_blocked_or_record_denial(
            argv=normalized_argv,
            cwd=cwd,
            tool_call_id=tool_call_id,
            run_id=run_id,
            request_id=request_id,
            started_at=started_at,
        )
        resolved_cwd = self._resolve_cwd_or_record_denial(
            cwd=cwd,
            argv=normalized_argv,
            tool_call_id=tool_call_id,
            run_id=run_id,
            request_id=request_id,
            started_at=started_at,
        )
        executable = self._executable_path(
            command_name=command_name, argv=normalized_argv, cwd=resolved_cwd
        )
        acp_run_command = self._acp_run_command()
        windows = _windows_host()
        # Windows, local backend: CreateProcess cannot start ``npm`` (npm.cmd) or
        # ``mvn`` (mvn.cmd) by name, and would search the agent's current
        # directory before PATH, so bare names resolve on PATH here. The IDE's
        # terminal (ACP backend) resolves names itself.
        resolve_on_path = windows and acp_run_command is None and executable is None
        if resolve_on_path:
            executable = find_windows_program(command_name)
        program_file = executable
        if windows and program_file is None and acp_run_command is not None:
            # The IDE's terminal gets the bare name as written and resolves it
            # itself; the file PATH gives for that name is checked too. Best
            # effort: the IDE's shell may also search its current directory.
            program_file = find_windows_program(command_name)
        if windows and program_file is not None:
            # The file that will start obeys the same rule (git.exe, NPM.CMD), by
            # the name written and by its long name (POWERS~1.EXE is powershell.exe).
            for program in _windows_program_identities(program_file):
                self._check_blocked_or_record_denial(
                    argv=normalized_argv,
                    program=program,
                    cwd=cwd,
                    tool_call_id=tool_call_id,
                    run_id=run_id,
                    request_id=request_id,
                    started_at=started_at,
                )
        # The batch rule sees the file the blocked-command check saw (for the IDE's
        # terminal, the PATH match of a bare name) and what ``shutil.which`` finds,
        # which on Windows searches the agent's current directory first: the IDE's
        # shell may start either, and a refusal never runs anything.
        candidates = [executable] if executable else [program_file, shutil.which(command_name)]
        for program in dict.fromkeys(filter(None, candidates)) or [command_name]:
            self._check_batch_arguments_or_record_denial(
                program=program,
                command_name=command_name,
                argv=normalized_argv,
                cwd=resolved_cwd,
                tool_call_id=tool_call_id,
                run_id=run_id,
                request_id=request_id,
                started_at=started_at,
            )
        if resolve_on_path and executable is None:
            raise CommandNotFoundError(_command_not_found_message(normalized_argv[0]))
        effective_timeout = self._effective_timeout(timeout_seconds)

        relative_cwd = "." if resolved_cwd == self._config.workspace_root else self._relative_path(resolved_cwd)
        cancelled = False
        if acp_run_command is not None:
            backend_type = "acp"
            acp_result = acp_run_command(
                command=executable or command_name,
                args=normalized_argv[1:],
                cwd=str(resolved_cwd),
                max_output_bytes=self._max_output_bytes,
                timeout_seconds=effective_timeout,
            )
            stdout, stdout_truncated = _truncate_to_max_bytes(
                clean_terminal_output(acp_result.stdout), self._max_output_bytes
            )
            stderr, stderr_truncated = _truncate_to_max_bytes(
                clean_terminal_output(acp_result.stderr), self._max_output_bytes
            )
            exit_code = acp_result.exit_code
            timed_out = acp_result.timed_out
            output_truncated = acp_result.output_truncated or stdout_truncated or stderr_truncated
        else:
            backend_type = "local"
            local = self._run_local(
                argv=[executable, *normalized_argv[1:]] if executable else normalized_argv,
                cwd=resolved_cwd,
                timeout_seconds=effective_timeout,
                cancel_event=cancel_event,
                on_output=on_output,
            )
            stdout, stderr = local.stdout, local.stderr
            exit_code = local.exit_code
            timed_out = local.timed_out
            cancelled = local.cancelled
            output_truncated = local.output_truncated

        if cancelled:
            status = "cancelled"
        elif timed_out:
            status = "timeout"
        else:
            status = "completed"
        test_summary = None
        if status == "completed" and self._test_summaries_enabled():
            summary = summarize_test_output(normalized_argv, stdout, stderr)
            if summary is not None:
                test_summary = summary.as_result()
                if exit_code == 0 and summary.all_passed:
                    stdout = _last_lines(stdout, _PASSING_TEST_OUTPUT_LINES)
        duration_ms = round((perf_counter() - started_at) * 1000, 3)

        self._record_tool_event(
            tool_call_id=tool_call_id,
            run_id=run_id,
            request_id=request_id,
            argv=normalized_argv,
            cwd=relative_cwd,
            status=status,
            backend_type=backend_type,
            started_at=started_at,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            output_truncated=output_truncated,
            extra_payload={
                "command": command_name,
                "stdout_bytes": len(stdout.encode("utf-8")),
                "stderr_bytes": len(stderr.encode("utf-8")),
                "max_output_bytes": self._max_output_bytes,
                "timeout_seconds": effective_timeout,
                **_test_summary_payload(test_summary),
            },
        )

        return CommandResult(
            argv=normalized_argv,
            cwd=relative_cwd,
            backend_type=backend_type,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            output_truncated=output_truncated,
            duration_ms=duration_ms,
            timeout_seconds=effective_timeout,
            status=status,
            test_summary=test_summary,
        )

    def _test_summaries_enabled(self) -> bool:
        harness = getattr(self._config, "harness", None)
        return bool(getattr(harness, "test_output_summary", True))

    def _effective_timeout(self, requested: float | None) -> float:
        if requested is None:
            value = self._timeout_seconds
        else:
            try:
                value = float(requested)
            except (TypeError, ValueError):
                value = self._timeout_seconds
        return min(max(value, 1.0), self._max_timeout_seconds)

    def _run_local(
        self,
        *,
        argv: list[str],
        cwd: Path,
        timeout_seconds: float,
        cancel_event: Event | None,
        on_output: Callable[[str], None] | None = None,
    ) -> "_LocalExecution":
        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": command_environment(),
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        try:
            # On Windows argv[0] is an absolute .exe/.com/.bat/.cmd path by now.
            # subprocess joins argv with list2cmdline (MSVCRT quoting) and
            # CreateProcess runs a .bat/.cmd through ``cmd.exe /c``, which does not
            # follow those rules; _check_batch_arguments_or_record_denial has
            # refused every argument cmd.exe would interpret.
            process = subprocess.Popen(argv, **popen_kwargs)
        except FileNotFoundError:
            raise CommandNotFoundError(_command_not_found_message(argv[0])) from None
        except PermissionError as exc:
            raise ToolError(
                f"Command is not executable: {argv[0]} ({exc.strerror or exc}).",
                code="command_not_executable",
            ) from None
        except OSError as exc:
            if os.name != "nt":
                raise
            raise _windows_start_error(argv[0], exc) from None

        stdout_collector = _PipeCollector(process.stdout, self._max_output_bytes, program=argv[0])
        stderr_collector = _PipeCollector(process.stderr, self._max_output_bytes, program=argv[0])
        stdout_collector.start()
        stderr_collector.start()

        deadline = monotonic() + timeout_seconds
        timed_out = False
        cancelled = False
        exit_code: int | None = None
        next_stream = monotonic() + _STREAM_INTERVAL_SECONDS
        streamed_total = -1
        while True:
            try:
                exit_code = process.wait(timeout=_POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                if on_output is not None and monotonic() >= next_stream:
                    next_stream = monotonic() + _STREAM_INTERVAL_SECONDS
                    total = stdout_collector.total + stderr_collector.total
                    if total != streamed_total:
                        streamed_total = total
                        _deliver_stream(on_output, stdout_collector, stderr_collector)
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                elif monotonic() >= deadline:
                    timed_out = True
                else:
                    continue
                _terminate_process_tree(process)
                try:
                    process.wait(timeout=_KILL_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
                exit_code = None
                break
        stdout_collector.join(timeout=_KILL_GRACE_SECONDS)
        stderr_collector.join(timeout=_KILL_GRACE_SECONDS)
        # Output read to its end ends at a character; a killed program's (or one whose
        # pipe a child still holds open) may stop inside one.
        ended = not (timed_out or cancelled)
        stdout_text, stdout_truncated = stdout_collector.render(
            complete=ended and not stdout_collector.is_alive()
        )
        stderr_text, stderr_truncated = stderr_collector.render(
            complete=ended and not stderr_collector.is_alive()
        )
        return _LocalExecution(
            stdout=clean_terminal_output(stdout_text),
            stderr=clean_terminal_output(stderr_text),
            exit_code=exit_code,
            timed_out=timed_out,
            cancelled=cancelled,
            output_truncated=stdout_truncated or stderr_truncated,
        )

    def _acp_run_command(self) -> Any | None:
        if not bool(getattr(self._acp_backend, "terminal_enabled", False)):
            return None
        operation = getattr(self._acp_backend, "run_command", None)
        if callable(operation):
            return operation
        return None

    def _executable_path(self, *, command_name: str, argv: list[str], cwd: Path) -> str | None:
        """Absolute path of the program when argv[0] names a file, else None (PATH lookup).

        A path (``./gradlew``, ``scripts/test.sh``, ``/usr/bin/git``) is resolved
        against the working directory without following symlinks (a virtualenv's
        ``python`` must keep its own path). A bare project build wrapper
        (``gradlew``) that is not on PATH is looked up in the working directory
        and then the workspace root.

        On Windows a path or wrapper without a program extension resolves through
        PATHEXT (``.\\gradlew`` and ``gradlew`` start ``gradlew.bat``), and PATH is
        searched without the current directory (see ``find_windows_program``).
        """
        program = argv[0]
        windows = os.name == "nt"
        if "/" in program or "\\" in program:
            candidate = Path(program)
            if not candidate.is_absolute():
                candidate = cwd / candidate
            if windows:
                found = _windows_file_program(candidate)
                if found is not None:
                    return os.path.abspath(found)
            elif candidate.is_file():
                return os.path.abspath(candidate)
            # Not a policy decision: the adapter records this as a failed call.
            raise CommandNotFoundError(
                f"{program} was not found; a relative path is resolved against cwd "
                f"({self._relative_path(cwd)})."
            )
        if windows:
            # PATH first, as everywhere; never the agent's current directory.
            if command_name.lower() not in WORKSPACE_WRAPPERS:
                return None
            if find_windows_program(command_name):
                return None
            for directory in (cwd, self._config.workspace_root):
                found = _windows_file_program(directory / command_name)
                if found is not None:
                    return os.path.abspath(found)
        else:
            if command_name not in WORKSPACE_WRAPPERS or shutil.which(command_name):
                return None
            for candidate in (cwd / command_name, self._config.workspace_root / command_name):
                if candidate.is_file():
                    return os.path.abspath(candidate)
        raise CommandNotFoundError(
            f"{program} was not found in the workspace. Build wrappers run from the project, "
            f'e.g. ["./{command_name}", ...] with cwd set to the directory that contains it.'
        )

    def _check_batch_arguments_or_record_denial(
        self,
        *,
        program: str,
        command_name: str,
        argv: list[str],
        cwd: Path,
        tool_call_id: str,
        run_id: str,
        request_id: str,
        started_at: float,
    ) -> None:
        """Refuse cmd.exe metacharacters in the arguments of a batch file.

        Windows runs ``.bat``/``.cmd`` files through cmd.exe, which re-parses
        the command line ("BatBadBut"): ``&``, ``|``, ``%``, quotes and block
        parentheses in an argument would run other commands, unseen by the
        blocked-command check. Nothing is escaped: such an argument is refused.
        Arguments without them reach cmd.exe as list2cmdline wrote them (quoted
        when they contain whitespace), which cmd.exe reads literally. This applies
        to a project wrapper and to a batch file found on PATH alike; on Windows the
        batch file's own path is checked too, since cmd.exe parses it the same way.
        """
        # Windows drops trailing dots and spaces: ``npm.cmd.`` is ``npm.cmd``.
        is_batch = any(
            Path(name.rstrip(" .")).suffix.lower() in _WINDOWS_BATCH_SUFFIXES
            for name in (program, command_name)
        )
        if not is_batch:
            return
        unsafe = any(_BATCH_UNSAFE_RE.search(argument) for argument in argv[1:]) or (
            os.name == "nt"
            and any(_BATCH_UNSAFE_PATH_RE.search(name) for name in (program, argv[0]))
        )
        if not unsafe:
            return
        self._record_denial(
            tool_call_id=tool_call_id,
            run_id=run_id,
            request_id=request_id,
            started_at=started_at,
            argv=argv,
            cwd=self._relative_path(cwd),
            denial_reason="unsafe_batch_arguments",
        )
        raise PermissionError(
            f"{command_name} runs as a batch file: its arguments must not contain "
            '& | < > ^ % " ! ( ) or line breaks (nor its path & | < > ^ % " !).'
        )

    def _normalize_argv_or_record_denial(
        self,
        *,
        argv: object,
        tool_call_id: str,
        run_id: str,
        request_id: str,
        started_at: float,
    ) -> list[str]:
        if isinstance(argv, str):
            self._record_denial(
                tool_call_id=tool_call_id,
                run_id=run_id,
                request_id=request_id,
                started_at=started_at,
                argv=[argv],
                cwd=".",
                denial_reason="argv_must_be_array",
            )
            raise TypeError("Command execution requires argv as a list/tuple, not a shell string.")

        if not isinstance(argv, (list, tuple)):
            self._record_denial(
                tool_call_id=tool_call_id,
                run_id=run_id,
                request_id=request_id,
                started_at=started_at,
                argv=[],
                cwd=".",
                denial_reason="invalid_argv",
            )
            raise TypeError("argv must be a list or tuple of strings.")

        normalized: list[str] = []
        for arg in argv:
            if not isinstance(arg, str):
                self._record_denial(
                    tool_call_id=tool_call_id,
                    run_id=run_id,
                    request_id=request_id,
                    started_at=started_at,
                    argv=[str(item) for item in argv],
                    cwd=".",
                    denial_reason="invalid_argv",
                )
                raise TypeError("argv must contain only strings.")
            normalized.append(arg)

        if not normalized or not normalized[0].strip():
            self._record_denial(
                tool_call_id=tool_call_id,
                run_id=run_id,
                request_id=request_id,
                started_at=started_at,
                argv=normalized,
                cwd=".",
                denial_reason="invalid_argv",
            )
            raise ValueError("argv must contain a non-empty command at index 0.")

        return normalized

    def _check_blocked_or_record_denial(
        self,
        *,
        argv: list[str],
        cwd: str,
        tool_call_id: str,
        run_id: str,
        request_id: str,
        started_at: float,
        program: str | None = None,
    ) -> None:
        """Refuse a blocked program; ``program`` checks the resolved file in place of argv[0]."""
        checked = argv if program is None else [program, *argv[1:]]
        blocked = blocked_program(checked, self._blocked_commands)
        if blocked is None:
            return
        self._record_denial(
            tool_call_id=tool_call_id,
            run_id=run_id,
            request_id=request_id,
            started_at=started_at,
            argv=argv,
            cwd=cwd,
            denial_reason="command_blocked",
        )
        via = (
            "" if command_key(checked[0]) == blocked else f" (through {_program_name(checked[0])})"
        )
        raise PermissionError(
            f"{blocked} is blocked in this study and cannot run{via}. Blocked programs: "
            f"{', '.join(self._blocked_commands)}. Do not try to run it another way; "
            "use a different approach or tell the user."
        )

    def _resolve_cwd_or_record_denial(
        self,
        *,
        cwd: str,
        argv: list[str],
        tool_call_id: str,
        run_id: str,
        request_id: str,
        started_at: float,
    ) -> Path:
        try:
            return self._resolve_workspace_path(cwd)
        except PermissionError:
            self._record_denial(
                tool_call_id=tool_call_id,
                run_id=run_id,
                request_id=request_id,
                started_at=started_at,
                argv=argv,
                cwd=cwd,
                denial_reason="outside_workspace_root",
            )
            raise

    def _resolve_workspace_path(self, path: str) -> Path:
        workspace_root = self._config.workspace_root.resolve()
        requested_path = Path(str(path)).expanduser()
        if not requested_path.is_absolute():
            requested_path = workspace_root / requested_path
        resolved_path = requested_path.resolve()
        if resolved_path != workspace_root and workspace_root not in resolved_path.parents:
            raise PermissionError("Path is outside the configured workspace root.")
        return resolved_path

    def _relative_path(self, path: Path) -> str:
        try:
            return path.relative_to(self._config.workspace_root).as_posix()
        except ValueError:
            return path.as_posix()

    def _record_denial(
        self,
        *,
        tool_call_id: str,
        run_id: str,
        request_id: str,
        started_at: float,
        argv: list[str],
        cwd: str,
        denial_reason: str,
    ) -> None:
        self._record_tool_event(
            tool_call_id=tool_call_id,
            run_id=run_id,
            request_id=request_id,
            argv=argv,
            cwd=cwd,
            status="denied",
            backend_type="local",
            started_at=started_at,
            exit_code=None,
            stdout="",
            stderr="",
            timed_out=False,
            output_truncated=False,
            denial_reason=denial_reason,
        )

    def _record_tool_event(
        self,
        *,
        tool_call_id: str,
        run_id: str,
        request_id: str,
        argv: list[str],
        cwd: str,
        status: str,
        backend_type: str,
        started_at: float,
        exit_code: int | None,
        stdout: str,
        stderr: str,
        timed_out: bool,
        output_truncated: bool,
        denial_reason: str | None = None,
        extra_payload: dict[str, object] | None = None,
    ) -> None:
        event_type = "agent.tool.denied" if status == "denied" else "agent.tool.completed"
        payload: dict[str, object] = {
            "tool_name": "run_command",
            "tool_call_id": tool_call_id,
            "backend_type": backend_type,
            "duration_ms": round((perf_counter() - started_at) * 1000, 3),
            "status": status,
            "argv": argv,
            "cwd": cwd,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "output_truncated": output_truncated,
            "stdout": stdout,
            "stderr": stderr,
        }
        payload.update(extra_payload or {})
        if denial_reason is not None:
            payload["denial_reason"] = denial_reason

        self._telemetry.record(
            event_type=event_type,
            run_id=run_id,
            request_id=request_id,
            parent_event_id=None,
            payload=payload,
            raw_payload=None,
        )


@dataclass(frozen=True)
class _LocalExecution:
    stdout: str
    stderr: str
    exit_code: int | None
    timed_out: bool
    cancelled: bool
    output_truncated: bool


class _PipeCollector(Thread):
    """Drain a pipe keeping the first and last bytes within a fixed memory budget.

    ``program`` is the argv[0] that writes to the pipe (see ``decode_command_output``).
    """

    def __init__(self, pipe: IO[bytes] | None, max_bytes: int, *, program: str | None = None) -> None:
        super().__init__(daemon=True)
        self.program = program
        self._pipe = pipe
        self._max_bytes = max(1, int(max_bytes))
        self._head_limit = max(1, self._max_bytes // 3)
        self._tail_limit = max(1, self._max_bytes - self._head_limit)
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0
        self._lock = Lock()

    @property
    def total(self) -> int:
        return self._total

    def recent(self, max_bytes: int) -> tuple[bytes, bool]:
        """The most recent output so far (for streaming into the tool card).

        The flag says whether the bytes may begin inside a character: they do
        not start at the beginning of the output.
        """
        with self._lock:
            if self._tail:
                return bytes(self._tail[-max_bytes:]), True
            window = bytes(self._head[-max_bytes:])
            return window, len(window) < len(self._head)

    def run(self) -> None:
        if self._pipe is None:
            return
        try:
            while True:
                chunk = self._pipe.read1(_PIPE_CHUNK_BYTES) if hasattr(self._pipe, "read1") else self._pipe.read(_PIPE_CHUNK_BYTES)
                if not chunk:
                    break
                with self._lock:
                    self._total += len(chunk)
                    if len(self._head) < self._head_limit:
                        take = self._head_limit - len(self._head)
                        self._head += chunk[:take]
                        chunk = chunk[take:]
                    if chunk:
                        self._tail += chunk
                        if len(self._tail) > 2 * self._tail_limit:
                            del self._tail[: len(self._tail) - self._tail_limit]
        except (OSError, ValueError):
            pass
        finally:
            try:
                self._pipe.close()
            except OSError:
                pass

    def render(self, *, complete: bool = True) -> tuple[str, bool]:
        """The output as text, and whether it was truncated.

        ``complete``: the program ended and its output was read to the end, so the
        output ends at a character; a killed program's output may end inside one.
        """
        with self._lock:
            return self._render_locked(complete)

    def _render_locked(self, complete: bool) -> tuple[str, bool]:
        tail = bytes(self._tail[-self._tail_limit :]) if self._tail else b""
        if self._total <= self._max_bytes:
            whole = bytes(self._head) + tail
            return decode_command_output(whole, cut_end=not complete, program=self.program), False
        dropped = self._total - len(self._head) - len(tail)
        text = (
            decode_command_output(bytes(self._head), cut_end=True, program=self.program)
            + f"\n[... {dropped} bytes truncated ...]\n"
            + decode_command_output(
                tail, cut_start=True, cut_end=not complete, program=self.program
            )
        )
        return text, True


def _is_utf8(data: bytes, *, cut_start: bool = False, cut_end: bool = False) -> bool:
    """Whether ``data`` is UTF-8.

    ``cut_start``: ``data`` may begin inside a character (the tail of truncated
    output, a streaming window), so up to three leading continuation bytes are
    skipped. Whole output begins at a character, and there bytes 0x80-0xBF are
    console code-page letters (0x82 is ``é`` in code page 850).
    ``cut_end``: ``data`` may end inside a character (the head of truncated output,
    a streaming window, a killed program's output), so an unfinished last character
    is allowed. Output that ended is checked to its end: a last byte 0xC0-0xF4 is an
    ANSI or OEM letter there (``é`` is 0xE9 in code page 1252), not a cut.
    """
    start = 0
    while cut_start and start < min(len(data), 3) and 0x80 <= data[start] <= 0xBF:
        start += 1
    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(data[start:], final=not cut_end)
    except UnicodeDecodeError:
        return False
    return True


def _code_page_codec(code_page: int, fallback: str) -> str:
    """Python's codec for a Windows code page number, else ``fallback``."""
    if code_page:
        try:
            return codecs.lookup(f"cp{code_page}").name
        except LookupError:
            pass
    return fallback


_LOCALE_IDEFAULTANSICODEPAGE = 0x1004
_LOCALE_RETURN_NUMBER = 0x20000000


def _windows_code_page(which: str) -> int:
    """A code page number of this Windows host, 0 when unknown (and off Windows).

    ``console``: the console's output code page (``GetConsoleOutputCP``); ``ansi``: the
    system locale's ANSI code page (``GetACP``); ``user_ansi``: the ANSI code page of the
    user's regional format (``GetLocaleInfoEx(LOCALE_NAME_USER_DEFAULT, ...)``).
    """
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if which == "user_ansi":
            # With LOCALE_RETURN_NUMBER the value is a DWORD; the size counts two WCHARs.
            value = ctypes.c_uint32()
            flags = _LOCALE_IDEFAULTANSICODEPAGE | _LOCALE_RETURN_NUMBER
            written = kernel32.GetLocaleInfoEx(None, flags, ctypes.byref(value), 2)
            return int(value.value) if written else 0
        return int(kernel32.GetConsoleOutputCP() if which == "console" else kernel32.GetACP())
    except Exception:  # noqa: BLE001 - unknown: the caller falls back
        return 0


@lru_cache(maxsize=1)
def _windows_console_codec() -> str:
    """The code page console programs write redirected output in on this Windows host.

    cmd.exe and Windows PowerShell write their own output in the console's output
    code page (commands inherit the agent's console), the OEM code page when
    there is no console.
    """
    return _code_page_codec(_windows_code_page("console"), "oem")


@lru_cache(maxsize=1)
def _windows_ansi_codec() -> str:
    """The code page a JVM writes piped output in: its ``native.encoding``.

    The JDK (8 to 25) takes it from the user's regional format (the user default
    locale's LOCALE_IDEFAULTANSICODEPAGE), not from the system locale (``GetACP``,
    which only ``sun.jnu.encoding`` follows): with an English system locale and a
    Turkish format it writes Cp1254. A format Windows reports no ANSI code page for
    (the query answers 0: a custom format such as en-NL) was seen to leave a JDK 25 on
    the system's ANSI code page; then, or when the format cannot be read, ``GetACP``
    is used.
    """
    code_page = _windows_code_page("user_ansi") or _windows_code_page("ansi")
    return _code_page_codec(code_page, "mbcs")


# Windows: launchers of a JVM. Piped, a JVM writes System.out/err in ``stdout.encoding``,
# which is ``native.encoding`` (an ANSI code page: Cp1252, not the console's 850) unless
# a console is attached or the build sets it (JDK 19+; JDK 8 to 17 use ``file.encoding``,
# whose default is the same code page); so do Gradle, Maven, javac and their tests.
# Compared by ``command_key`` (``gradlew.bat`` is ``gradlew``). Known limit: the batch
# launchers (gradlew.bat, mvn.cmd, ...) are cmd.exe scripts, whose own messages (``ERROR:
# JAVA_HOME is set to an invalid directory: C:\Users\Çağrı\...``) are in the console
# code page; one stream can hold both, and its bytes cannot tell them apart, so such a
# message's non-ASCII letters may read wrong. The JVM's output is far more common.
_ANSI_CODE_PAGE_PROGRAMS = frozenset(
    {
        "java", "javac", "javaw", "jar", "javadoc", "javap", "jshell", "jdeps", "jlink",
        "jpackage", "jarsigner", "keytool", "jcmd",
        "gradle", "gradlew", "mvn", "mvnw", "ant", "sbt", "mill", "jbang",
        "kotlin", "kotlinc", "kotlinc-jvm", "scala", "scalac", "groovy", "groovyc",
        "lein", "clj", "clojure",
    }
)


def decode_command_output(
    data: bytes,
    *,
    windows: bool | None = None,
    cut_start: bool = False,
    cut_end: bool = False,
    program: str | None = None,
) -> str:
    """Text of a command's output: UTF-8, else (Windows) the program's code page.

    Python children write UTF-8 (``PYTHONIOENCODING``), as do most tools; cmd.exe
    and Windows PowerShell write the console code page (``dir`` of a ``Résumé``
    folder writes byte 0x82 for each ``é`` in code page 850), and a JVM program
    (``program``, the argv[0] that ran, is one of ``_ANSI_CODE_PAGE_PROGRAMS``)
    the ANSI code page (Gradle's ``ş`` is byte 0xFE in code page 1254). Off Windows,
    and for output that is UTF-8, this is ``data.decode("utf-8", errors="replace")``.
    ``cut_start`` and ``cut_end`` mark a slice that may begin or end inside a UTF-8
    character (see ``_is_utf8``).
    """
    if (
        (os.name == "nt" if windows is None else windows)
        and data
        and not _is_utf8(data, cut_start=cut_start, cut_end=cut_end)
    ):
        jvm = program is not None and command_key(program) in _ANSI_CODE_PAGE_PROGRAMS
        try:
            return data.decode(
                _windows_ansi_codec() if jvm else _windows_console_codec(), errors="replace"
            )
        except LookupError:
            pass
    return data.decode("utf-8", errors="replace")


def _taskkill_path() -> str:
    """System32's taskkill by full path: CreateProcess would search the agent's
    current directory (the workspace) before System32 for a bare name."""
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    return os.path.join(root, "System32", "taskkill.exe")


def _terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        try:
            # /T ends the whole tree: cmd.exe of a .cmd shim and what it started.
            subprocess.run(
                [_taskkill_path(), "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            process.kill()
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except (PermissionError, OSError):
        try:
            process.kill()
        except Exception:  # noqa: BLE001
            pass


def _windows_host() -> bool:
    """Whether commands run on Windows (a seam for the tests)."""
    return os.name == "nt"


def _program_name(program: str) -> str:
    """The program a command starts: argv[0] without its directory."""
    return re.split(r"[\\/]", program.rstrip("\\/"))[-1] or program


def _command_not_found_message(program: str) -> str:
    message = (
        f"Command not found: {program}. Run a program that is installed on this "
        "machine, or give the path of a script in the project."
    )
    if os.name == "nt":
        message += (
            " On Windows a program is an .exe, .com, .bat or .cmd file; run other scripts "
            'through their interpreter (e.g. ["python", "script.py"]).'
        )
    return message


def _windows_start_error(program: str, error: OSError) -> ToolError:
    """A program Windows refused to start: Application Control, or not a program at all."""
    from code4me2_agent.self_check import (
        APPLICATION_CONTROL_BLOCKED,
        is_application_control_block,
    )

    winerror = getattr(error, "winerror", None)
    if is_application_control_block(error, winerror if isinstance(winerror, int) else None):
        return ToolError(
            f"Windows blocked {program}: Smart App Control or an application control policy "
            f"does not allow this program to run ({error}). Use a different approach or tell "
            "the user; do not try to start it another way.",
            code=APPLICATION_CONTROL_BLOCKED,
        )
    return ToolError(
        f"Command could not start: {program} ({error}). On Windows only .exe, .com, .bat "
        "and .cmd files start directly; run other scripts through their interpreter "
        '(e.g. ["python", "script.py"] or ["powershell", "-File", "script.ps1"]; Windows '
        "may have PowerShell scripts disabled).",
        code="command_not_executable",
    )


def available_commands(commands: list[str]) -> list[str]:
    """Return the commands that can actually launch on this machine.

    Project build wrappers (``gradlew``, ``mvnw``) are kept: they live in the
    workspace, not on PATH, and are resolved per call. On Windows the lookup is
    the one run_command uses (PATH only, never the current directory).
    """
    lookup = find_windows_program if os.name == "nt" else shutil.which
    return [command for command in commands if command in WORKSPACE_WRAPPERS or lookup(command)]


def _deliver_stream(
    on_output: Callable[[str], None],
    stdout_collector: "_PipeCollector",
    stderr_collector: "_PipeCollector",
) -> None:
    parts = []
    for collector in (stdout_collector, stderr_collector):
        recent, cut_start = collector.recent(_STREAM_TAIL_BYTES)
        if recent:
            text = decode_command_output(
                recent, cut_start=cut_start, cut_end=True, program=collector.program
            )
            parts.append(clean_terminal_output(text))
    text = _last_lines("\n".join(part.rstrip("\n") for part in parts), _STREAM_TAIL_LINES)
    if not text.strip():
        return
    try:
        on_output(text)
    except Exception:  # noqa: BLE001 - a card update must never kill the command
        pass


def _last_lines(text: str, count: int) -> str:
    lines = text.rstrip("\n").splitlines()
    if len(lines) <= count:
        return text
    return f"[... {len(lines) - count} earlier lines omitted ...]\n" + "\n".join(lines[-count:])


def _test_summary_payload(test_summary: dict[str, Any] | None) -> dict[str, Any]:
    if not test_summary:
        return {}
    payload: dict[str, Any] = {"test_framework": test_summary.get("framework")}
    for key in ("passed", "failed", "errors", "skipped"):
        if test_summary.get(key) is not None:
            payload[f"tests_{key}"] = test_summary[key]
    return payload


# ANSI CSI/OSC sequences, other escapes and non-printing control characters.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI: colours, cursor moves, erase line
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC: titles, hyperlinks
    r"|\x1b[@-Z\\-_]"  # two-character escapes
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_terminal_output(text: str) -> str:
    """Strip colour codes and collapse carriage-return progress redraws."""
    if not text:
        return text
    if "\x1b" in text:
        text = _ANSI_ESCAPE_RE.sub("", text)
    if "\r" in text:
        text = text.replace("\r\n", "\n")
        lines = []
        for line in text.split("\n"):
            if "\r" in line:
                segments = [segment for segment in line.split("\r") if segment]
                line = segments[-1] if segments else ""
            lines.append(line)
        text = "\n".join(lines)
    return _CONTROL_RE.sub("", text)


_ENV_EXACT = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LANGUAGE",
        "TZ",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "HOMEDRIVE",
        "HOMEPATH",
        "USERNAME",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "JAVA_HOME",
        "JDK_HOME",
        "KOTLIN_HOME",
        "ANDROID_HOME",
        "ANDROID_SDK_ROOT",
        "M2_HOME",
        "MAVEN_HOME",
        "MAVEN_OPTS",
        "GOPATH",
        "GOROOT",
        "NVM_DIR",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
    }
)
_ENV_PREFIXES = (
    "LC_",
    "GIT_",
    "GRADLE_",
    "JAVA_",
    "PYTHON",
    "NODE_",
    "NPM_CONFIG_",
    "SBT_",
    "DOTNET_",
    "CARGO_",
    "RUSTUP_",
)
# Windows only: system variables that launchers (.cmd shims, JVM and Node
# tooling, installers) read. None carries a secret.
_ENV_WINDOWS_EXACT = frozenset(
    {
        "OS",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_ARCHITEW6432",
        "NUMBER_OF_PROCESSORS",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "ALLUSERSPROFILE",
        "PUBLIC",
    }
)
_ENV_BLOCKED_EXACT = frozenset({"PYTHONHOME", "PYTHONEXECUTABLE", "LD_LIBRARY_PATH"})
_ENV_BLOCKED_PREFIXES = ("CODE4ME_", "_MEIPASS", "DYLD_", "PYINSTALLER")


# Non-interactive, colour-free output for captured commands: pagers would wait
# on the closed stdin, colours and progress bars waste tokens.
OUTPUT_HYGIENE_ENVIRONMENT: dict[str, str] = {
    "NO_COLOR": "1",
    "FORCE_COLOR": "0",
    "TERM": "dumb",
    "CI": "1",
    "PAGER": "cat",
    "GIT_PAGER": "cat",
    "PYTHONUNBUFFERED": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


# Windows only: Python writes piped output in the ANSI code page (cp1252) and
# fails on any other character; UTF-8 is what the agent decodes, as on macOS/Linux.
WINDOWS_OUTPUT_ENVIRONMENT: dict[str, str] = {"PYTHONIOENCODING": "utf-8"}


def command_environment(
    source: dict[str, str] | None = None, *, windows: bool | None = None
) -> dict[str, str]:
    """The child environment: the allowlisted variables plus output hygiene."""
    windows = os.name == "nt" if windows is None else windows
    environment = _external_command_environment(source, windows=windows)
    environment.update(OUTPUT_HYGIENE_ENVIRONMENT)
    if windows:
        environment.update(WINDOWS_OUTPUT_ENVIRONMENT)
    return environment


def _external_command_environment(
    source: dict[str, str] | None = None, *, windows: bool | None = None
) -> dict[str, str]:
    """Build the child environment: an allowlist of shell/toolchain variables.

    Credentials the runtime itself needs (``CODE4ME_ACP_TOKEN`` and friends) and
    PyInstaller loader variables never reach participant tools; a PyInstaller
    ``LD_LIBRARY_PATH_ORIG`` is restored as the child's ``LD_LIBRARY_PATH``.
    """
    environment = dict(os.environ if source is None else source)
    exact = (
        _ENV_EXACT | _ENV_WINDOWS_EXACT
        if (os.name == "nt" if windows is None else windows)
        else _ENV_EXACT
    )
    original_library_path = environment.get("LD_LIBRARY_PATH_ORIG")
    child_environment: dict[str, str] = {}
    for key, value in environment.items():
        upper = key.upper()
        if upper in _ENV_BLOCKED_EXACT or upper.startswith(_ENV_BLOCKED_PREFIXES):
            continue
        if upper in exact or upper.startswith(_ENV_PREFIXES):
            child_environment[key] = value
    if original_library_path:
        child_environment["LD_LIBRARY_PATH"] = original_library_path
    return child_environment


def _resolve_method(client: object, names: list[str]) -> Any | None:
    for name in names:
        method = getattr(client, name, None)
        if callable(method):
            return method
    return None


def _invoke_with_name_fallback(method: Any, *, snake_kwargs: dict[str, object], camel_kwargs: dict[str, object]) -> object:
    try:
        return method(**snake_kwargs)
    except TypeError:
        return method(**camel_kwargs)


def _extract_exit_code(response: object) -> int | None:
    if isinstance(response, dict):
        raw_exit_code = response.get("exit_code")
        if raw_exit_code is None:
            raw_exit_code = response.get("exitCode")
    else:
        raw_exit_code = getattr(response, "exit_code", None)
        if raw_exit_code is None:
            raw_exit_code = getattr(response, "exitCode", None)
    if raw_exit_code is None:
        return None
    try:
        return int(raw_exit_code)
    except (TypeError, ValueError):
        return None


def _truncate_to_max_bytes(value: str, max_output_bytes: int) -> tuple[str, bool]:
    raw_bytes = value.encode("utf-8")
    if len(raw_bytes) <= max_output_bytes:
        return value, False

    truncated_bytes = raw_bytes[-max_output_bytes:]
    while truncated_bytes:
        try:
            return truncated_bytes.decode("utf-8"), True
        except UnicodeDecodeError:
            truncated_bytes = truncated_bytes[1:]
    return "", True
