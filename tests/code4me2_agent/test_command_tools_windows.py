"""Windows command execution: PATHEXT resolution, batch files, planted programs, process trees.

The resolver tests run everywhere (the lookup is plain path logic). The tests
that start real processes are Windows-only and run on the Windows CI runner.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
from pathlib import Path
from threading import Event, Thread

import pytest

import code4me2_agent.command_tools as command_tools_module
from code4me2_agent.command_tools import (
    AcpCommandExecution,
    WorkspaceCommandTools,
    command_environment,
    decode_command_output,
    find_windows_program,
    windows_program_names,
)
from code4me2_agent.config import AgentConfig, CommandConfig
from code4me2_agent.telemetry import AgentTelemetryRecorder
from code4me2_agent.tool_errors import CommandNotFoundError, ToolError

PYTHON = Path(sys.executable)
WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="Windows process creation")
DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD;.VBS;.VBE;.JS;.JSE;.WSF;.WSH;.MSC;.PY;.PYW"
# Lower case for lookups on disk, so the same test holds on case-sensitive Linux.
LOOKUP_PATHEXT = DEFAULT_PATHEXT.lower()


class _IdeTerminal:
    """An IDE that advertises the ACP terminal capability; records what it is sent."""

    terminal_enabled = True

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run_command(self, **kwargs):
        self.calls.append(kwargs)
        return AcpCommandExecution(
            exit_code=0, stdout="ran", stderr="", timed_out=False, output_truncated=False
        )


def _tools(tmp_path: Path, *, blocked=None, acp_backend=None) -> WorkspaceCommandTools:
    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir(exist_ok=True)
    config = AgentConfig(
        workspace_root=workspace,
        trace_path=tmp_path / "trace.jsonl",
        session_id="s",
        commands=CommandConfig(blocked_commands=list(blocked or []), timeout_seconds=30.0),
    )
    events: list[dict] = []

    class Capture:
        def append(self, event):
            events.append(event)

    tools = WorkspaceCommandTools(
        config,
        acp_backend=acp_backend,
        telemetry=AgentTelemetryRecorder(config, sinks=[Capture()]),
    )
    tools.events = events  # type: ignore[attr-defined]
    return tools


def _batch(path: Path, *lines: str) -> Path:
    """A .bat/.cmd file with CRLF line ends (write_text would double them on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("@echo off\r\n" + "".join(f"{line}\r\n" for line in lines)).encode("ascii"))
    return path


# ------------------------------------------------- resolver (every platform)


def test_pathext_names_keep_only_what_createprocess_starts():
    assert windows_program_names("npm", DEFAULT_PATHEXT) == [
        "npm.COM",
        "npm.EXE",
        "npm.BAT",
        "npm.CMD",
    ]
    assert windows_program_names("npm", "") == ["npm.com", "npm.exe", "npm.bat", "npm.cmd"]
    assert windows_program_names("npm", ".CMD;.EXE;.cmd") == ["npm.CMD", "npm.EXE"]
    # Written with a program extension: used as is (trailing dots/spaces dropped).
    assert windows_program_names("npm.cmd", DEFAULT_PATHEXT) == ["npm.cmd"]
    assert windows_program_names("GIT.EXE. ", DEFAULT_PATHEXT) == ["GIT.EXE"]
    # A script is never started by its association.
    assert windows_program_names("deploy.ps1", DEFAULT_PATHEXT)[0] == "deploy.ps1.COM"
    assert windows_program_names(" . ", DEFAULT_PATHEXT) == []


def test_path_lookup_never_uses_the_current_directory(tmp_path, monkeypatch):
    real = tmp_path / "real-bin"
    other = tmp_path / "other-bin"
    repo = tmp_path / "repo"
    for directory in (real, other, repo):
        directory.mkdir()
    (real / "tool.cmd").write_text("real")
    (repo / "tool.exe").write_text("planted")
    (repo / "only-here.exe").write_text("planted")
    monkeypatch.chdir(repo)
    search = os.pathsep.join(["", ".", "repo", str(other), str(real)])

    assert find_windows_program("tool", search_path=search, pathext=LOOKUP_PATHEXT) == str(
        real / "tool.cmd"
    )
    assert find_windows_program("only-here", search_path=search, pathext=LOOKUP_PATHEXT) is None
    assert find_windows_program("tool.cmd", search_path=search, pathext=LOOKUP_PATHEXT) == str(
        real / "tool.cmd"
    )


def test_path_lookup_refuses_a_name_with_a_drive_or_a_directory(tmp_path, monkeypatch):
    import ntpath

    # Why: a drive-relative name replaces a PATH entry on another drive, and is then
    # resolved against the current directory of drive C:.
    assert ntpath.join("D:\\tools", "C:git.EXE") == "C:git.EXE"
    real, repo = tmp_path / "real-bin", tmp_path / "repo"
    (real / "sub").mkdir(parents=True)
    repo.mkdir()
    (real / "git.exe").write_text("real")
    (real / "sub" / "git.exe").write_text("real")
    (repo / "git.exe").write_text("planted")
    if os.name != "nt":  # a file named like that only exists off Windows
        (real / "C:git.exe").write_text("named like a drive-relative path")
    monkeypatch.chdir(repo)
    lookup = dict(search_path=str(real), pathext=LOOKUP_PATHEXT)

    assert find_windows_program("git", **lookup) == str(real / "git.exe")
    for name in ("C:git", "C:git.exe", "c:GIT", "sub/git", "sub\\git", "./git", ".\\git.exe"):
        assert find_windows_program(name, **lookup) is None, name


def test_path_order_wins_and_pathext_order_within_a_directory(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    (first / "mvn.cmd").write_text("")
    (second / "mvn.exe").write_text("")
    (second / "mvn.cmd").write_text("")
    search = os.pathsep.join([f'"{first}"', str(second)])

    assert find_windows_program("mvn", search_path=search, pathext=LOOKUP_PATHEXT) == str(
        first / "mvn.cmd"
    )
    assert find_windows_program("mvn", search_path=str(second), pathext=LOOKUP_PATHEXT) == str(
        second / "mvn.exe"
    )
    assert find_windows_program("mvn", search_path="", pathext=LOOKUP_PATHEXT) is None


def test_the_resolved_file_obeys_the_blocked_list(tmp_path):
    tools = _tools(tmp_path, blocked=["git"])
    common = dict(
        cwd=".", tool_call_id="t", run_id="r", request_id="q", started_at=time.perf_counter()
    )

    with pytest.raises(PermissionError, match=r"^git is blocked in this study and cannot run\. "):
        tools._check_blocked_or_record_denial(
            argv=["vcs", "push"], program=r"C:\Tools\GIT.EXE", **common
        )
    # A resolved shell is still a shell: its script words are checked.
    with pytest.raises(PermissionError, match=r"git is blocked .*\(through cmd\.EXE\)"):
        tools._check_blocked_or_record_denial(
            argv=["x", "/c", "git push"], program=r"C:\W\cmd.EXE", **common
        )
    tools._check_blocked_or_record_denial(
        argv=["npm", "test"], program=r"C:\node\npm.cmd", **common
    )
    denials = [e for e in tools.events if e["event_type"] == "agent.tool.denied"]
    assert [e["payload"]["argv"][0] for e in denials] == ["vcs", "x"]


def test_the_blocked_check_also_sees_the_programs_final_name(tmp_path):
    from code4me2_agent.command_tools import _windows_program_identities

    real = tmp_path / "real" / "longprogramname.cmd"
    real.parent.mkdir()
    real.write_text("")
    alias = tmp_path / "LONGPR~1.CMD"  # as a short name or a link would name it
    try:
        alias.symlink_to(real)
    except OSError:
        pytest.skip("cannot create a symbolic link here")

    identities = _windows_program_identities(str(alias))
    assert identities[0] == str(alias)
    assert [Path(item).name for item in identities[1:]] == ["longprogramname.cmd"]
    assert _windows_program_identities(str(real)) == [str(real)]
    tools = _tools(tmp_path, blocked=["longprogramname"])
    with pytest.raises(PermissionError, match=r"^longprogramname is blocked"):
        tools._check_blocked_or_record_denial(
            argv=[str(alias)],
            program=identities[-1],
            cwd=".",
            tool_call_id="t",
            run_id="r",
            request_id="q",
            started_at=time.perf_counter(),
        )


def test_the_ide_terminal_backend_checks_the_file_a_bare_name_starts(tmp_path, monkeypatch):
    real = tmp_path / "System32" / "powershell.exe"
    real.parent.mkdir()
    real.write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    short = bin_dir / "POWERS~1.EXE"  # as an 8.3 short name or a link names it
    try:
        short.symlink_to(real)
    except OSError:
        pytest.skip("cannot create a symbolic link here")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(command_tools_module, "_windows_host", lambda: True)

    ide = _IdeTerminal()
    blocked = _tools(tmp_path, blocked=["powershell"], acp_backend=ide)
    with pytest.raises(
        PermissionError, match=r"^powershell is blocked in this study and cannot run\. "
    ):
        blocked.run_command(["POWERS~1.EXE", "-NoProfile", "-Command", "x"], timeout_seconds=5)
    assert ide.calls == []
    denials = [e for e in blocked.events if e["event_type"] == "agent.tool.denied"]
    assert [e["payload"]["denial_reason"] for e in denials] == ["command_blocked"]

    # Not blocked: the IDE still gets the name exactly as written.
    allowed = _tools(tmp_path, blocked=["git"], acp_backend=ide)
    result = allowed.run_command(["POWERS~1.EXE", "-NoProfile"], timeout_seconds=5)
    assert (result.backend_type, result.stdout) == ("acp", "ran")
    assert ide.calls[0]["command"] == "POWERS~1.EXE"
    assert ide.calls[0]["args"] == ["-NoProfile"]


def test_the_ide_terminal_batch_rule_sees_the_file_the_blocked_check_sees(tmp_path, monkeypatch):
    # The blocked-command check looks a bare name up on PATH only. The batch rule used
    # ``shutil.which``, which on Windows searches the agent's current directory (the
    # workspace) first: a ``tool.exe`` there hid the ``tool.cmd`` on PATH and let
    # cmd.exe metacharacters through to the IDE's terminal.
    bin_dir = tmp_path / "bin"
    _batch(bin_dir / "tool.cmd", "echo real %*")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(command_tools_module, "_windows_host", lambda: True)
    ide = _IdeTerminal()
    tools = _tools(tmp_path, acp_backend=ide)
    workspace = tools.workspace_root
    (workspace / "tool.exe").write_bytes(b"MZ")
    _batch(workspace / "build.cmd", "echo planted %*")
    monkeypatch.chdir(workspace)
    # ``shutil.which`` as on Windows, on every host: the current directory first.
    found_here = {"tool": workspace / "tool.exe", "build": workspace / "build.cmd"}
    monkeypatch.setattr(
        command_tools_module.shutil,
        "which",
        lambda name, *args, **kwargs: str(found_here[name]) if name in found_here else None,
    )

    with pytest.raises(PermissionError, match="tool runs as a batch file"):
        tools.run_command(["tool", "a&whoami"], timeout_seconds=5)
    # Still refused: a batch file only the current directory has (the IDE's shell may
    # start it), as before.
    with pytest.raises(PermissionError, match="build runs as a batch file"):
        tools.run_command(["build", "x&calc"], timeout_seconds=5)
    assert ide.calls == []
    denials = [e for e in tools.events if e["event_type"] == "agent.tool.denied"]
    assert [e["payload"]["denial_reason"] for e in denials] == ["unsafe_batch_arguments"] * 2

    # A safe argument reaches the IDE with the name as written.
    assert tools.run_command(["tool", "a"], timeout_seconds=5).stdout == "ran"
    assert (ide.calls[0]["command"], ide.calls[0]["args"]) == ("tool", ["a"])


def test_cmd_metacharacters_and_parentheses_are_refused_for_batch_files(tmp_path):
    tools = _tools(tmp_path)
    # ``x)else,calc,(`` closes an IF block in the batch file and runs calc.
    for argument in ("x)else,calc,(", "(", "a^b", "!PATH!", "50%"):
        with pytest.raises(PermissionError, match="runs as a batch file"):
            tools.run_command(["build.cmd", argument], timeout_seconds=5)
    denials = [e for e in tools.events if e["event_type"] == "agent.tool.denied"]
    assert {e["payload"]["denial_reason"] for e in denials} == {"unsafe_batch_arguments"}


def test_windows_system_variables_reach_commands_only_on_windows():
    from code4me2_agent.command_tools import _external_command_environment

    source = {
        "PATH": r"C:\Windows\System32",
        "OS": "Windows_NT",
        "PROCESSOR_ARCHITECTURE": "AMD64",
        "NUMBER_OF_PROCESSORS": "8",
        "CommonProgramFiles": r"C:\Program Files\Common Files",
        "CODE4ME_ACP_TOKEN": "secret",
        "AWS_SECRET_ACCESS_KEY": "secret",
    }

    assert _external_command_environment(source, windows=True) == {
        "PATH": r"C:\Windows\System32",
        "OS": "Windows_NT",
        "PROCESSOR_ARCHITECTURE": "AMD64",
        "NUMBER_OF_PROCESSORS": "8",
        "CommonProgramFiles": r"C:\Program Files\Common Files",
    }
    assert _external_command_environment(source, windows=False) == {"PATH": r"C:\Windows\System32"}


def test_the_system_prompt_names_the_windows_shell_and_its_syntax(tmp_path, monkeypatch):
    import code4me2_agent.adapters as adapters_module
    import code4me2_agent.command_tools as command_tools_module
    from code4me2_agent.adapters import OpenAICompatibleReactAdapter

    monkeypatch.setattr(
        command_tools_module, "available_commands", lambda commands: list(commands)
    )
    adapter = object.__new__(OpenAICompatibleReactAdapter)
    adapter._config = AgentConfig(
        workspace_root=tmp_path, trace_path=tmp_path / "t.jsonl", session_id="s"
    )

    monkeypatch.setattr(adapters_module, "_windows_host", lambda: True)
    windows = adapter._system_context(tool_names=["run_command"])
    monkeypatch.setattr(adapters_module, "_windows_host", lambda: False)
    posix = adapter._system_context(tool_names=["run_command"])

    assert (
        'no implicit shell (for pipes, redirects or cd run e.g. ["pwsh", "-NoProfile", "-Command", "..."] '
        "(PowerShell syntax))" in windows
    )
    assert '"bash"' not in windows
    assert 'no implicit shell (for pipes, redirects or cd run e.g. ["bash", "-c", "..."])' in posix

    # No PowerShell 7 (a consumer Windows 11): Windows PowerShell 5.1 with its own syntax.
    monkeypatch.setattr(
        command_tools_module, "available_commands", lambda commands: [c for c in commands if c != "pwsh"]
    )
    monkeypatch.setattr(adapters_module, "_windows_host", lambda: True)
    windows_powershell = adapter._system_context(tool_names=["run_command"])
    assert (
        'no implicit shell (for pipes, redirects or cd run e.g. ["powershell", "-NoProfile", '
        "\"-Command\", \"...\"] (Windows PowerShell 5.1 syntax: separate commands with ';', since "
        "'&&' and '||' are errors there; if a bare name such as npm is refused because running "
        "scripts is disabled, use its .cmd shim (npm.cmd)))."
    ) in windows_powershell


def test_windows_children_write_utf8_python_output_and_posix_is_unchanged():
    source = {"PATH": r"C:\Windows\System32", "PYTHONIOENCODING": "cp1252"}

    assert command_environment(source, windows=True)["PYTHONIOENCODING"] == "utf-8"
    assert command_environment(source, windows=False)["PYTHONIOENCODING"] == "cp1252"
    assert "PYTHONIOENCODING" not in command_environment({"PATH": "/bin"}, windows=False)


def test_output_that_is_not_utf8_is_read_in_the_console_code_page_on_windows(monkeypatch):
    monkeypatch.setattr(command_tools_module, "_windows_console_codec", lambda: "cp850")
    folder = "Résumé"

    # cmd.exe / Windows PowerShell output in the console code page.
    assert decode_command_output(f"{folder}\r\n".encode("cp850"), windows=True) == "Résumé\r\n"
    # UTF-8 output (Python children, git, node) stays UTF-8, even cut mid-character
    # where a slice can start inside one (the tail of truncated output).
    check = "✓ passed é".encode()
    assert decode_command_output(check, windows=True) == "✓ passed é"
    assert decode_command_output(check[1:-1], windows=True, cut_start=True, cut_end=True) == (
        "\ufffd\ufffd passed \ufffd"
    )
    assert decode_command_output(b"", windows=True) == ""
    # Off Windows nothing changes: invalid UTF-8 becomes replacement characters.
    assert decode_command_output(folder.encode("cp850"), windows=False) == "R\ufffdsum\ufffd"


@pytest.mark.parametrize("codec", ["cp850", "cp437"])
@pytest.mark.parametrize("text", ["élan\r\n", "Ça va", "über", "ñandú", "áé", "é"])
def test_whole_output_that_starts_with_an_accented_letter_keeps_it(monkeypatch, codec, text):
    monkeypatch.setattr(command_tools_module, "_windows_console_codec", lambda: codec)
    data = text.encode(codec)
    assert 0x80 <= data[0] <= 0xBF  # a UTF-8 continuation byte, and a letter here

    # Whole output begins at a character: the leading byte is a letter, not a cut.
    assert decode_command_output(data, windows=True) == text
    # Only a slice that can begin inside a character skips a leading continuation
    # byte: there é reads as the cut-off end of a UTF-8 character.
    cut = decode_command_output("élan".encode(codec), windows=True, cut_start=True)
    assert cut[1:] == "lan" and cut[0] != "é"


def test_only_slices_that_can_start_inside_a_character_tolerate_a_cut(monkeypatch):
    from functools import partial
    from io import BytesIO

    from code4me2_agent.command_tools import _deliver_stream, _PipeCollector

    monkeypatch.setattr(command_tools_module, "_windows_console_codec", lambda: "cp850")
    monkeypatch.setattr(
        command_tools_module,
        "decode_command_output",
        partial(command_tools_module.decode_command_output, windows=True),
    )

    def collect(data: bytes, max_bytes: int) -> _PipeCollector:
        collector = _PipeCollector(BytesIO(data), max_bytes)
        collector.run()
        return collector

    def streamed(collector: _PipeCollector) -> str:
        updates: list[str] = []
        _deliver_stream(updates.append, collector, collect(b"", 100))
        return updates[0]

    # Whole output (rendered and streamed) starts at a character: é stays é.
    whole = collect("élan\r\n".encode("cp850"), 100)
    assert whole.render() == ("élan\r\n", False)
    assert whole.recent(100) == ("élan\r\n".encode("cp850"), False)
    assert streamed(whole).startswith("élan")
    # The tail of truncated output starts inside ✓ (0x9c 0x93) and is still UTF-8;
    # max 12 bytes keeps 4 head and 8 tail bytes.
    cut = collect(b"a" * 30 + "✓".encode() + b" done!", 12)
    assert cut.render() == ("aaaa\n[... 27 bytes truncated ...]\n\ufffd\ufffd done!", True)
    assert cut.recent(8) == (b"\x9c\x93 done!", True)
    assert streamed(cut).endswith("\ufffd\ufffd done!")
    # A streaming window inside the head can start inside a character too.
    window = collect(b"x" * 20 + "✓ ok".encode(), 100)
    assert window.recent(5) == ("✓ ok".encode()[1:], True)
    assert window.recent(100) == (b"x" * 20 + "✓ ok".encode(), False)


def test_the_windows_console_codec_falls_back_to_the_oem_code_page():
    command_tools_module._windows_console_codec.cache_clear()
    try:
        codec = command_tools_module._windows_console_codec()
    finally:
        command_tools_module._windows_console_codec.cache_clear()
    if os.name == "nt":
        import codecs

        assert codecs.lookup(codec)  # a code page Python can decode
    else:
        assert codec == "oem"  # no kernel32 here; the name is only used on Windows


# Gradle's Turkish "build successful" and javac's letters, as a JVM writes them on a
# Turkish Windows (ANSI 1254, console/OEM 857) and an English one (1252, 850).
JVM_TEXT = {"cp1254": "Derleme başarılı: ığüşöç İĞÜŞÖÇ é\r\n", "cp1252": "Ölçüm: café über ñ\r\n"}
OEM_OF = {"cp1254": "cp857", "cp1252": "cp850"}


@pytest.mark.parametrize("ansi", ["cp1254", "cp1252"])
@pytest.mark.parametrize(
    "program",
    [
        r"C:\Program Files\Java\jdk-21\bin\java.exe",
        "javac.exe",
        "JAVAW.EXE",
        r"C:\ws\gradlew.bat",
        "gradle.bat",
        "mvn.cmd",
        r"C:\ws\mvnw.cmd",
        "kotlinc.bat",
        "kotlin.bat",
        "sbt.bat",
        "ant.cmd",
        "jshell.exe",
    ],
)
def test_jvm_output_that_is_not_utf8_is_read_in_the_ansi_code_page(monkeypatch, ansi, program):
    monkeypatch.setattr(command_tools_module, "_windows_ansi_codec", lambda: ansi)
    monkeypatch.setattr(command_tools_module, "_windows_console_codec", lambda: OEM_OF[ansi])
    text = JVM_TEXT[ansi]

    assert decode_command_output(text.encode(ansi), windows=True, program=program) == text
    # A JVM told to write UTF-8 (-Dstdout.encoding=UTF-8, file.encoding before JDK 19).
    assert decode_command_output(text.encode(), windows=True, program=program) == text
    # Off Windows nothing changes.
    assert "\ufffd" in decode_command_output(text.encode(ansi), windows=False, program=program)


@pytest.mark.parametrize(
    "program", [None, "cmd.exe", r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                "git.exe", "npm.cmd", "python.exe", "javascript.exe", "my-java-tool.bat"]
)
def test_other_programs_stay_in_the_console_code_page(monkeypatch, program):
    monkeypatch.setattr(command_tools_module, "_windows_ansi_codec", lambda: "cp1254")
    monkeypatch.setattr(command_tools_module, "_windows_console_codec", lambda: "cp857")
    text = JVM_TEXT["cp1254"]

    assert decode_command_output(text.encode("cp857"), windows=True, program=program) == text
    assert decode_command_output(text.encode("cp1254"), windows=True, program=program) == (
        text.encode("cp1254").decode("cp857", errors="replace")
    )


def test_a_jvm_programs_collected_and_streamed_output_is_read_in_the_ansi_code_page(monkeypatch):
    from functools import partial
    from io import BytesIO

    from code4me2_agent.command_tools import _deliver_stream, _PipeCollector

    monkeypatch.setattr(command_tools_module, "_windows_ansi_codec", lambda: "cp1254")
    monkeypatch.setattr(command_tools_module, "_windows_console_codec", lambda: "cp857")
    monkeypatch.setattr(
        command_tools_module,
        "decode_command_output",
        partial(command_tools_module.decode_command_output, windows=True),
    )
    text = JVM_TEXT["cp1254"]
    data = text.encode("cp1254")

    def collect(program: str | None, max_bytes: int = 1000) -> _PipeCollector:
        collector = _PipeCollector(BytesIO(data), max_bytes, program=program)
        collector.run()
        return collector

    gradle, cmd = collect(r"C:\ws\gradlew.bat"), collect("cmd.exe")
    assert gradle.render() == (text, False)
    assert cmd.render() == (data.decode("cp857", errors="replace"), False)
    # Truncated: the head and the tail are both read in the ANSI code page.
    head, _, tail = collect("java.exe", 12).render()[0].partition(" bytes truncated ...]\n")
    assert head.startswith("Derl") and text.endswith(tail)
    updates: list[str] = []
    _deliver_stream(updates.append, gradle, _PipeCollector(BytesIO(b""), 100, program="java"))
    assert updates == [text.rstrip("\r\n")]


@pytest.mark.skipif(os.name == "nt", reason="a POSIX script stands in for the Gradle wrapper")
def test_run_command_reads_a_jvm_programs_output_in_the_ansi_code_page(tmp_path, monkeypatch):
    from functools import partial

    monkeypatch.setattr(command_tools_module, "_windows_ansi_codec", lambda: "cp1254")
    monkeypatch.setattr(command_tools_module, "_windows_console_codec", lambda: "cp857")
    monkeypatch.setattr(
        command_tools_module,
        "decode_command_output",
        partial(command_tools_module.decode_command_output, windows=True),
    )
    tools = _tools(tmp_path)
    text = JVM_TEXT["cp1254"].rstrip("\r\n")
    octal = "".join(f"\\{byte:03o}" for byte in text.encode("cp1254"))
    for name in ("gradlew", "tool"):
        script = tools.workspace_root / name
        script.write_text(f"#!/bin/sh\nprintf '{octal}\\n'\nprintf '{octal}\\n' >&2\n")
        script.chmod(0o755)

    gradle = tools.run_command(["./gradlew", "test"], timeout_seconds=30)
    other = tools.run_command(["./tool"], timeout_seconds=30)

    assert (gradle.exit_code, gradle.stdout.strip(), gradle.stderr.strip()) == (0, text, text)
    assert other.stdout.strip() == text.encode("cp1254").decode("cp857", errors="replace")
    completed = [e for e in tools.events if e["event_type"] == "agent.tool.completed"]
    assert completed[0]["payload"]["stdout"].strip() == text  # telemetry sees the same text


@pytest.mark.parametrize("program", ["java.exe", "cmd.exe"])
def test_output_that_ended_is_checked_for_utf8_to_its_last_byte(monkeypatch, program):
    # A last byte 0xC0-0xF4 starts a UTF-8 sequence, but output that ended cannot stop
    # inside one: there it is a letter of the program's code page.
    monkeypatch.setattr(command_tools_module, "_windows_ansi_codec", lambda: "cp1252")
    monkeypatch.setattr(command_tools_module, "_windows_console_codec", lambda: "cp1252")
    for text in ("BUILD OK caf\u00e9", "\u00c3", "build \u00f0"):
        data = text.encode("cp1252")
        assert decode_command_output(data, windows=True, program=program) == text
        # Only a slice that may end inside a character (a streaming window, the head of
        # truncated or a killed program's output) allows an unfinished last one.
        assert decode_command_output(data, windows=True, cut_end=True, program=program) == (
            data.decode("utf-8", errors="replace")
        )
    utf8 = "✓ caf\u00e9".encode()
    assert decode_command_output(utf8[:-1], windows=True, cut_end=True) == "✓ caf\ufffd"


def test_a_collector_checks_its_end_only_when_the_output_ended(monkeypatch):
    from functools import partial
    from io import BytesIO

    from code4me2_agent.command_tools import _deliver_stream, _PipeCollector

    monkeypatch.setattr(command_tools_module, "_windows_ansi_codec", lambda: "cp1252")
    monkeypatch.setattr(command_tools_module, "_windows_console_codec", lambda: "cp850")
    monkeypatch.setattr(
        command_tools_module,
        "decode_command_output",
        partial(command_tools_module.decode_command_output, windows=True),
    )

    def collect(data: bytes, max_bytes: int = 1000) -> _PipeCollector:
        collector = _PipeCollector(BytesIO(data), max_bytes, program="java.exe")
        collector.run()
        return collector

    ended = collect(b"BUILD OK caf\xe9")
    assert ended.render() == ("BUILD OK café", False)
    assert ended.render(complete=False) == ("BUILD OK caf\ufffd", False)
    # A killed program's UTF-8 output cut inside its last character stays UTF-8.
    killed = collect("✓ done ✓".encode()[:-1])
    assert killed.render(complete=False) == ("✓ done \ufffd", False)
    # Truncated: the head may end inside a character, the tail of ended output may not.
    truncated = collect(b"ab" + "✓".encode() + b"x" * 30 + b"caf\xe9", 12)
    text, cut = truncated.render()
    assert cut and text.startswith("ab\ufffd\n[...") and text.endswith("\nxxxxcafé")
    updates: list[str] = []
    _deliver_stream(updates.append, collect("✓ ok ✓".encode()[:-1]), collect(b""))
    assert updates == ["✓ ok \ufffd"]


@pytest.mark.parametrize(
    ("pages", "ansi", "console"),
    [
        # English system locale, Turkish regional format: the JVM writes Cp1254.
        ({"user_ansi": 1254, "ansi": 1252, "console": 850}, "cp1254", "cp850"),
        ({"user_ansi": 1252, "ansi": 1254, "console": 857}, "cp1252", "cp857"),
        # A format without an ANSI code page (the JVM writes UTF-8), or none readable.
        ({"user_ansi": 0, "ansi": 1251, "console": 866}, "cp1251", "cp866"),
        ({}, "mbcs", "oem"),
    ],
)
def test_the_jvm_code_page_follows_the_users_regional_format(monkeypatch, pages, ansi, console):
    monkeypatch.setattr(command_tools_module, "_windows_code_page", lambda which: pages.get(which, 0))
    for cached in (command_tools_module._windows_ansi_codec, command_tools_module._windows_console_codec):
        cached.cache_clear()
    try:
        assert command_tools_module._windows_ansi_codec() == ansi
        assert command_tools_module._windows_console_codec() == console
    finally:
        command_tools_module._windows_ansi_codec.cache_clear()
        command_tools_module._windows_console_codec.cache_clear()


def test_the_code_page_query_is_harmless_off_windows():
    if os.name == "nt":
        # 0 is a real answer here: a regional format Windows has no ANSI code page for
        # (a custom one such as en-NL) reports 0 without an error, and the codec then
        # falls back to GetACP.
        assert command_tools_module._windows_code_page("user_ansi") >= 0
        assert command_tools_module._windows_code_page("ansi") > 0
    else:
        assert {command_tools_module._windows_code_page(w) for w in ("user_ansi", "ansi", "console")} == {0}


def test_the_windows_ansi_codec_falls_back_to_pythons_ansi_codec():
    command_tools_module._windows_ansi_codec.cache_clear()
    try:
        codec = command_tools_module._windows_ansi_codec()
    finally:
        command_tools_module._windows_ansi_codec.cache_clear()
    if os.name == "nt":
        import codecs

        assert codecs.lookup(codec)
    else:
        assert codec == "mbcs"  # no kernel32 here; the name is only used on Windows


@pytest.mark.parametrize("windows_host", [False, True])
def test_powershell_and_cmd_scripts_are_verification_like_bash_scripts(monkeypatch, windows_host):
    import code4me2_agent.adapters as adapters_module
    from code4me2_agent.adapters import _is_verification_command

    monkeypatch.setattr(adapters_module, "_windows_host", lambda: windows_host)
    inspection = (
        ["bash", "-c", "ls -la"],
        ["pwsh", "-NoProfile", "-Command", "Get-ChildItem"],
        ["powershell.exe", "-NoProfile", "-c", "cd src; Get-ChildItem | Select-Object -First 5"],
        ["pwsh", "-Command", "$env:X = 1; git status | Out-String"],
        ["cmd", "/d", "/c", "dir"],
        ["cmd.exe", "/c", "cd src && dir /b & type a.py | findstr x"],
        ["cmd", "/d", "/c", "@echo off & where python"],
        ["pwsh", "-c", "npm install"],
    )
    if windows_host:
        inspection += ([r"C:\Windows\System32\cmd.exe", "/C", "git diff"],)
    verification = (
        ["bash", "-c", "cd src && pytest -q"],
        ["pwsh", "-NoProfile", "-Command", "cd src; pytest -q | Select-Object -Last 20"],
        ["powershell", "-Command", "& .\\gradlew.bat test"],
        ["pwsh", "-File", "check.ps1"],
        ["pwsh", "-EncodedCommand", "ZQBjAGgAbwA="],
        ["cmd", "/d", "/c", "cd src && pytest -q"],
        ["cmd", "/c", "call mvnw.cmd test"],
        ["cmd", "/c", ".\\gradlew test"],
        ["cmd"],
    )
    for argv in inspection:
        assert not _is_verification_command(argv), argv
    for argv in verification:
        assert _is_verification_command(argv), argv
    # Direct argv: Windows names count as inspection only on a Windows host.
    assert _is_verification_command(["where", "python"]) is not windows_host


@pytest.mark.parametrize("windows_host", [False, True])
def test_a_powershell_assignment_counts_by_the_command_it_runs(monkeypatch, windows_host):
    import code4me2_agent.adapters as adapters_module
    from code4me2_agent.adapters import _is_verification_command

    monkeypatch.setattr(adapters_module, "_windows_host", lambda: windows_host)
    verification = (
        ["pwsh", "-c", "$r = pytest -q; $r"],
        ["powershell", "-Command", "$out=python -m pytest tests"],
        ["pwsh", "-Command", "$r = (pytest -q); $LASTEXITCODE"],
        ["pwsh", "-Command", "$r = $(npm test) | Out-String"],
        ["pwsh", "-Command", "$global:code = & .\\gradlew.bat test"],
        ["pwsh", "-Command", "$log += mvn -q test"],
    )
    inspection = (
        ["pwsh", "-c", "$env:X = 1; git status"],
        ["pwsh", "-c", "$files = Get-ChildItem -Recurse; $files.Count"],
        ["pwsh", "-c", "$n = (Get-ChildItem).Count; $n"],
        ["pwsh", "-c", "$name = 'pytest'; $ok = $true; $no = -not $ok; $h = @{a = 1}"],
        ["pwsh", "-c", "$diff = git diff | Out-String; $diff"],
        ["pwsh", "-c", "$x = (1 + 2); $s = [string]$x; $b = { pytest }"],
    )
    for argv in verification:
        assert _is_verification_command(argv), argv
    for argv in inspection:
        assert not _is_verification_command(argv), argv
    # POSIX shells keep their own rule: an unparsed assignment still counts.
    assert _is_verification_command(["bash", "-c", "r=$(pytest -q)"])
    assert not _is_verification_command(["bash", "-c", "X=1 && git status"])


def test_shell_wrapped_test_runs_are_summarised_in_every_shell():
    from code4me2_agent.runner_output import summarize_test_output

    output = "3 passed in 0.10s"
    for argv in (
        ["bash", "-c", "cd src && pytest -q"],
        ["pwsh", "-NoProfile", "-Command", "cd src; pytest -q"],
        ["powershell.exe", "-Command", "cd src; python -m pytest"],
        ["cmd", "/d", "/c", "cd src && pytest -q"],
    ):
        summary = summarize_test_output(argv, output, "")
        assert summary is not None and summary.passed == 3, argv


def test_a_bare_stdio_mcp_command_resolves_on_path_never_in_the_workspace(tmp_path, monkeypatch):
    from code4me2_agent.mcp_tools import _ServerConfigError, stdio_server_command

    real, repo = tmp_path / "node", tmp_path / "repo"
    real.mkdir()
    repo.mkdir()
    (real / "npx.cmd").write_text("real")
    (repo / "npx.cmd").write_text("planted")
    (repo / "only-here.exe").write_text("planted")
    monkeypatch.chdir(repo)  # the agent's current directory is the workspace
    lookup = dict(
        windows=True, search_path=os.pathsep.join(["", ".", str(real)]), pathext=LOOKUP_PATHEXT
    )

    assert stdio_server_command("npx", **lookup) == str(real / "npx.cmd")
    with pytest.raises(_ServerConfigError, match="not found on PATH"):
        stdio_server_command("only-here", **lookup)
    # Written with a path: as written. Off Windows: unchanged (mcp runs it as given).
    assert stdio_server_command(r".\only-here.exe", **lookup) == r".\only-here.exe"
    assert stdio_server_command(r"C:\tools\srv.exe", **lookup) == r"C:\tools\srv.exe"
    assert stdio_server_command("npx", windows=False) == "npx"


# ------------------------------------------------------ real processes (Windows)


def _alive(pid: int) -> bool:
    """Whether ``pid`` is running (os.kill(pid, 0) would terminate it on Windows)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel32.CloseHandle(handle)


def _wait_until_gone(pid: int, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return
        time.sleep(0.1)
    pytest.fail(f"process {pid} survived the tree kill")


TREE_SCRIPT = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(60)\n"
)


@pytest.fixture
def python_on_path(monkeypatch):
    monkeypatch.setenv("PATH", f"{PYTHON.parent}{os.pathsep}{os.environ.get('PATH', '')}")


@WINDOWS_ONLY
def test_a_cmd_shim_on_path_runs_by_its_bare_name(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _batch(bin_dir / "shim.cmd", "echo shim %*")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    tools = _tools(tmp_path)

    bare = tools.run_command(["shim", "a", "b c"], timeout_seconds=30)
    explicit = tools.run_command(["SHIM.CMD", "x"], timeout_seconds=30)

    assert bare.exit_code == 0 and bare.stdout.strip() == 'shim a "b c"'
    assert explicit.exit_code == 0 and explicit.stdout.strip() == "shim x"
    with pytest.raises(PermissionError, match="runs as a batch file"):
        tools.run_command(["shim", "a&whoami"], timeout_seconds=30)

    blocked = _tools(tmp_path, blocked=["shim"])
    for argv in (["shim"], ["SHIM.CMD"], ["cmd", "/c", "shim x"]):
        with pytest.raises(PermissionError, match="shim is blocked"):
            blocked.run_command(argv, timeout_seconds=30)


@WINDOWS_ONLY
@pytest.mark.parametrize("program", ["npm", "npx", "yarn", "mvn", "gradle"])
def test_installed_batch_launchers_run_by_bare_name(tmp_path, program):
    if shutil.which(program) is None:
        pytest.skip(f"{program} is not installed on this runner")
    tools = _tools(tmp_path)

    result = tools.run_command([program, "--version"], timeout_seconds=300)

    output = f"{result.stdout}\n{result.stderr}"
    assert "is not recognized as an internal or external command" not in output
    if program in ("mvn", "gradle") and result.exit_code != 0:
        # The launcher ran (what this test is about) and then refused the runner's
        # default JAVA_HOME (Gradle 9 needs Java 17): not the agent's resolution.
        assert re.search(r"JAVA_HOME|JVM|Java", output), output
        return
    assert result.exit_code == 0, output
    assert result.stdout.strip() or result.stderr.strip()


@WINDOWS_ONLY
def test_gradlew_bat_in_the_project_runs_as_gradlew(tmp_path):
    tools = _tools(tmp_path)
    workspace = tools.workspace_root
    # A Gradle project ships both: the POSIX script must not be picked on Windows.
    (workspace / "gradlew").write_bytes(b"#!/bin/sh\necho posix-wrapper\n")
    _batch(workspace / "gradlew.bat", "echo wrapper %*")
    (workspace / "sub").mkdir()

    dotted = tools.run_command([".\\gradlew", "test"], timeout_seconds=30)
    slashed = tools.run_command(["./gradlew", "build"], timeout_seconds=30)
    bare = tools.run_command(["gradlew", "check"], timeout_seconds=30)
    from_sub = tools.run_command(["gradlew", "x"], cwd="sub", timeout_seconds=30)
    with_suffix = tools.run_command(["gradlew.bat", "y"], timeout_seconds=30)

    for result, expected in (
        (dotted, "wrapper test"),
        (slashed, "wrapper build"),
        (bare, "wrapper check"),
        (from_sub, "wrapper x"),
        (with_suffix, "wrapper y"),
    ):
        assert (result.exit_code, result.stdout.strip()) == (0, expected)
    completed = [e for e in tools.events if e["event_type"] == "agent.tool.completed"]
    assert completed[0]["payload"]["command"] == "gradlew"


@WINDOWS_ONLY
def test_a_program_planted_in_the_repository_does_not_shadow_path(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _batch(bin_dir / "tool.cmd", "echo real")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    tools = _tools(tmp_path)
    workspace = tools.workspace_root
    _batch(workspace / "tool.cmd", "echo planted")
    _batch(workspace / "only-here.cmd", "echo planted")
    # The agent's own current directory is the workspace, as in a real session.
    monkeypatch.chdir(workspace)

    assert tools.run_command(["tool"], timeout_seconds=30).stdout.strip() == "real"
    with pytest.raises(CommandNotFoundError, match="Command not found: only-here"):
        tools.run_command(["only-here"], timeout_seconds=30)
    # Written with a path, the project's own file runs.
    assert tools.run_command([".\\only-here"], timeout_seconds=30).stdout.strip() == "planted"
    assert tools.run_command([".\\tool"], timeout_seconds=30).stdout.strip() == "planted"


@WINDOWS_ONLY
def test_a_file_windows_cannot_start_is_a_clear_tool_error(tmp_path):
    tools = _tools(tmp_path)
    (tools.workspace_root / "notes.txt").write_text("not a program")

    with pytest.raises(ToolError) as error:
        tools.run_command([".\\notes.txt"], timeout_seconds=30)

    assert error.value.code == "command_not_executable"
    assert "run other scripts through their interpreter" in str(error.value)


@WINDOWS_ONLY
def test_timeout_kills_the_whole_tree_with_taskkill(tmp_path, python_on_path):
    tools = _tools(tmp_path)

    result = tools.run_command([PYTHON.name, "-c", TREE_SCRIPT], timeout_seconds=5)

    assert (result.timed_out, result.status, result.exit_code) == (True, "timeout", None)
    _wait_until_gone(int(result.stdout.strip().splitlines()[0]))


@WINDOWS_ONLY
def test_timeout_kills_a_batch_file_and_everything_it_started(tmp_path, python_on_path):
    tools = _tools(tmp_path)
    workspace = tools.workspace_root
    (workspace / "tree.py").write_text(TREE_SCRIPT)
    _batch(workspace / "run-tree.cmd", f'"{PYTHON}" "%~dp0tree.py"')

    result = tools.run_command([".\\run-tree"], timeout_seconds=5)

    assert (result.timed_out, result.status) == (True, "timeout")
    _wait_until_gone(int(result.stdout.strip().splitlines()[0]))


@WINDOWS_ONLY
def test_cancel_kills_the_whole_tree(tmp_path, python_on_path):
    tools = _tools(tmp_path)
    cancel = Event()
    Thread(target=lambda: (time.sleep(4.0), cancel.set()), daemon=True).start()

    started = time.monotonic()
    result = tools.run_command(
        [PYTHON.name, "-c", TREE_SCRIPT], timeout_seconds=60, cancel_event=cancel
    )

    assert (result.status, result.exit_code) == ("cancelled", None)
    assert time.monotonic() - started < 20
    _wait_until_gone(int(result.stdout.strip().splitlines()[0]))


@WINDOWS_ONLY
def test_running_output_is_streamed_on_windows(tmp_path, python_on_path):
    tools = _tools(tmp_path)
    streamed: list[str] = []
    code = (
        "import time\nfor i in range(4):\n    print('line', i, flush=True)\n    time.sleep(0.6)\n"
    )

    result = tools.run_command(
        [PYTHON.name, "-c", code], timeout_seconds=30, on_output=streamed.append
    )

    assert result.exit_code == 0
    assert result.stdout.splitlines() == ["line 0", "line 1", "line 2", "line 3"]
    assert streamed, "expected at least one streamed update"
    assert all("line" in text and "\r" not in text for text in streamed)
    assert len(streamed) <= 4  # rate limited to one update per second


@WINDOWS_ONLY
def test_non_ascii_output_survives_python_cmd_and_powershell(tmp_path, python_on_path):
    tools = _tools(tmp_path)

    python = tools.run_command([PYTHON.name, "-c", "print('✓ Résumé')"], timeout_seconds=30)
    echoed = tools.run_command(["cmd", "/d", "/c", "echo Résumé"], timeout_seconds=30)
    (tools.workspace_root / "Résumé").mkdir()
    listed = tools.run_command(["cmd", "/d", "/c", "dir /b"], timeout_seconds=30)
    powershell = tools.run_command(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", "Get-ChildItem -Name"],
        timeout_seconds=120,
    )

    assert (python.exit_code, python.stdout.strip()) == (0, "✓ Résumé"), python.stderr
    assert (echoed.exit_code, echoed.stdout.strip()) == (0, "Résumé")
    assert "Résumé" in listed.stdout.splitlines()
    assert "Résumé" in powershell.stdout.splitlines(), powershell.stderr


@WINDOWS_ONLY
def test_non_ascii_java_output_survives(tmp_path):
    # Piped, the JVM writes the ANSI code page (Cp1252 on the runner), not the console's.
    if shutil.which("java") is None or shutil.which("javac") is None:
        pytest.skip("no JDK on this runner")
    tools = _tools(tmp_path)
    (tools.workspace_root / "Hello.java").write_text(
        'class Hello { public static void main(String[] a) {'
        ' System.out.println("caf\\u00e9 \\u00fcber"); System.err.println("na\\u00efve"); } }',
        encoding="ascii",
    )

    compiled = tools.run_command(["javac", "Hello.java"], timeout_seconds=300)
    result = tools.run_command(["java", "-cp", ".", "Hello"], timeout_seconds=120)

    assert compiled.exit_code == 0, compiled.stdout + compiled.stderr
    assert (result.exit_code, result.stdout.strip()) == (0, "café über"), result.stderr
    assert "naïve" in result.stderr.splitlines()  # after any "Picked up ..." line


@WINDOWS_ONLY
def test_a_short_8_3_path_obeys_the_blocked_list_by_its_long_name(tmp_path):
    import ctypes

    program = _batch(tmp_path / "bin" / "longprogramname.cmd", "echo ran")
    buffer = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(program), buffer, len(buffer)):
        pytest.skip("no short path for this file")
    short = buffer.value
    if Path(short).name.lower() == program.name.lower():
        pytest.skip("8.3 names are disabled on this volume")
    tools = _tools(tmp_path, blocked=["longprogramname"])

    with pytest.raises(PermissionError, match=r"^longprogramname is blocked"):
        tools.run_command([short], timeout_seconds=30)


@WINDOWS_ONLY
def test_a_bare_8_3_name_obeys_the_blocked_list_on_the_ide_terminal_too(tmp_path, monkeypatch):
    import ctypes

    program = _batch(tmp_path / "bin" / "longprogramname.cmd", "echo ran")
    buffer = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(program), buffer, len(buffer)):
        pytest.skip("no short path for this file")
    short_name = Path(buffer.value).name
    if short_name.lower() == program.name.lower():
        pytest.skip("8.3 names are disabled on this volume")
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    ide = _IdeTerminal()
    tools = _tools(tmp_path, blocked=["longprogramname"], acp_backend=ide)

    with pytest.raises(PermissionError, match=r"^longprogramname is blocked"):
        tools.run_command([short_name], timeout_seconds=30)
    assert ide.calls == []


@WINDOWS_ONLY
def test_a_stdio_mcp_server_is_never_started_from_the_workspace(tmp_path, monkeypatch):
    from code4me2_agent.mcp_tools import _server_spec

    bin_dir = tmp_path / "bin"
    _batch(bin_dir / "mcp-tool.cmd", "echo real")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    workspace = tmp_path / "ws"
    _batch(workspace / "mcp-tool.cmd", "echo planted")
    monkeypatch.chdir(workspace)

    spec = _server_spec(
        {"name": "tool", "command": "mcp-tool", "args": [], "env": []},
        index=0,
        name="tool",
        transport="stdio",
        cwd=workspace,
    )

    assert spec.stdio_parameters is not None
    assert Path(spec.stdio_parameters.command) == bin_dir / "mcp-tool.cmd"
