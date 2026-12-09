"""Run the real proxy + real managed runtime through two chats and judge them.

Chat 1 ("tools") lists, reads, edits and writes files and runs ``git --version``
(on Windows also a ``.cmd`` shim on PATH and ``.\\tool.bat`` in the workspace),
then answers with a per-run token; it ends gracefully by closing the proxy's
stdin. Chat 2 ("hang") starts a long command and the proxy is then killed hard.
Every result is a named assertion in the JSON report (see ``--report``).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import fakes, launch, procs
from .acp_client import AcpClosed, AcpConnection, AcpError
from .report import (
    FAIL,
    INFO,
    PASS,
    Report,
    bounded_tail,
    event_counts,
    excerpt,
    longest_path,
    missing_events,
    required_acp_event_counts,
    tree_changes,
    tree_digest,
)

IS_WINDOWS = os.name == "nt"
#: Image names on Windows (renamed, PSF-signed python.exe launchers).
WINDOWS_PROXY_IMAGE = "telemetry-acp-proxy.exe"
WINDOWS_AGENT_IMAGE = "code4me2-agent.exe"
#: Console hosts Windows may attach under a console process; never ours.
IGNORED_CHILD_IMAGES = {"conhost.exe"}
SLEEPER_IMAGES = {"ping.exe"} if IS_WINDOWS else {"sleep"}
#: Steps that run a tool the runner provides from a third party (not shipped by us).
THIRD_PARTY_STEPS = {"git_version"}
END_EVENT = "interaction.completed"
END_REASON_HOST_CLOSED = "host_closed"
POSIX_ORPHAN_GRACE_SECONDS = 30
#: ``WindowsPathLimit.MAX_PATH_LENGTH`` (plugin ``RuntimeHostSafety.kt``): the plugin refuses an
#: install whose longest file path reaches it (``readyUnlessPathTooLong``, ``ProxyRuntimeResolver``).
WINDOWS_PATH_GUARD = 248


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_chain.py",
        description="Run one research chat through the packaged proxy and managed runtime against local fakes.",
    )
    parser.add_argument("--runtime-root", required=True, type=Path,
                        help="Extracted managed-runtime archive (code4me2-agent[.exe], code4me-launch.json on Windows).")
    proxy = parser.add_mutually_exclusive_group(required=True)
    proxy.add_argument("--proxy-root", type=Path, help="Staged proxy root holding proxy-manifest.json.")
    proxy.add_argument("--proxy-platform-dir", type=Path,
                       help="A bare platforms/<id> bundle (its own code4me-launch.json or a single executable).")
    parser.add_argument("--workspace", type=Path,
                        help="Project directory for the chat (default: 'C4M chain wörk' under a temp dir).")
    parser.add_argument("--report", type=Path, default=Path("chain-report") / "report.json",
                        help="Report JSON path; stderr logs and fake logs go beside it.")
    parser.add_argument("--adapter-id", default=None, help="Optional --adapter the release declares (default none).")
    parser.add_argument("--startup-timeout", type=float, default=180.0, help="initialize/session/new bound (s).")
    parser.add_argument("--prompt-timeout", type=float, default=420.0, help="session/prompt bound (s).")
    parser.add_argument("--graceful-timeout", type=float, default=30.0,
                        help="Bound for proxy and agent to exit after stdin closes (s).")
    parser.add_argument("--hard-kill-timeout", type=float, default=20.0,
                        help="Bound for the agent and its tool child to be gone after the proxy is killed (s).")
    parser.add_argument("--skip-hard-kill", action="store_true", help="Run only the graceful chat.")
    parser.add_argument("--third-party-tools", choices=("gate", "report"), default="gate",
                        help="Whether the runner's own third-party tools (git) gate the run or are only reported. "
                             "Under real Smart App Control their trust is their own cloud reputation (a SPEC "
                             "non-goal); the Microsoft-signed system_command step still gates.")
    parser.add_argument("--keep-temp", action="store_true", help="Keep the temporary workspace and IDE state.")
    return parser


class _Throttled:
    """Re-evaluate an expensive predicate at most every ``interval`` seconds."""

    def __init__(self, predicate: Callable[[], bool], interval: float = 0.5) -> None:
        self._predicate = predicate
        self._interval = interval
        self._last = 0.0
        self._value = False

    def __call__(self) -> bool:
        now = time.monotonic()
        if not self._value and now - self._last >= self._interval:
            self._last = now
            self._value = bool(self._predicate())
        return self._value


def _write_text(path: Path, text: str, newline: str = "\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline=newline) as stream:
        stream.write(text)


def _write_owner_only(path: Path, text: str) -> None:
    """``writeOwnerOnlyFileAtomically``: 0600 temp file, then an atomic replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
        stream.write(text)
    os.replace(temporary, path)


def _ensure_executable(path: Path, report: Report, label: str) -> None:
    """The plugin's ``setExecutable``; archives and artifacts may drop the bit."""
    if IS_WINDOWS or os.access(path, os.X_OK):
        return
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    report.info(f"setup.{label}_made_executable", str(path))


def judge_path_length(report: Report, label: str, longest: Dict[str, Any], *, windows: bool) -> None:
    """``paths.<label>_longest``: on Windows it gates on the plugin's own 248-character guard.

    The tree is staged where the plugin installs it, so the plugin would accept
    it at this depth (this runner's user name and IDE system directory). A longer
    user name shortens the headroom; the plugin then refuses with a clear message.
    """
    headroom = WINDOWS_PATH_GUARD - 1 - longest["length"]
    detail = (f"{longest['length']} chars, {longest['files']} files; the plugin refuses at {WINDOWS_PATH_GUARD} "
              f"(WindowsPathLimit.MAX_PATH_LENGTH), headroom {headroom}")
    if windows:
        report.check(f"paths.{label}_longest", longest["length"] < WINDOWS_PATH_GUARD, detail, **longest)
    else:
        report.info(f"paths.{label}_longest", f"{longest['length']} chars, {longest['files']} files", **longest)


def judge_status_document(report: Report, name: str, path: Path) -> bool:
    """``telemetry.<name>``: the proxy's delivery status file reports nothing dropped.

    The proxy counts every event the spool did not acknowledge (refused, timed
    out, queue full, lost at shutdown) as dropped and writes the counters there
    (``write_status_document``); ``healthy`` is ``dropped == 0``.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return report.check(name, False, f"no readable status document at {path.name}: {type(error).__name__}: {error}")
    if not isinstance(document, dict):
        return report.check(name, False, "the status document is not a JSON object")
    dropped = document.get("dropped")
    ok = type(dropped) is int and dropped == 0 and document.get("healthy") is True
    counters = {key: document.get(key) for key in ("enqueued", "delivered", "dropped", "dropped_full", "dropped_error",
                                                   "dropped_shutdown", "pending", "healthy")}
    return report.check(name, ok, ", ".join(f"{key}={value}" for key, value in counters.items()), counters=counters)


class FrameLog:
    """Method-level ACP trace (no message content) for debugging."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._stream = path.open("w", encoding="utf-8")
        self._start = time.monotonic()

    def __call__(self, direction: str, frame: Dict[str, Any]) -> None:
        entry: Dict[str, Any] = {"t": round(time.monotonic() - self._start, 3), "dir": direction}
        for key in ("id", "method"):
            if key in frame:
                entry[key] = frame[key]
        params = frame.get("params")
        if isinstance(params, dict) and isinstance(params.get("update"), dict):
            update = params["update"]
            entry["update"] = update.get("sessionUpdate")
            if update.get("status"):
                entry["status"] = update.get("status")
        if "error" in frame:
            entry["error"] = frame["error"]
        self._stream.write(json.dumps(entry) + "\n")
        self._stream.flush()

    def close(self) -> None:
        self._stream.close()


class Chain:
    def __init__(self, args: argparse.Namespace, report: Report) -> None:
        self.args = args
        self.report = report
        self.out_dir = args.report.resolve().parent
        self.temp = Path(os.path.realpath(tempfile.mkdtemp(prefix="c4m-chain-")))
        self.closers: List[Callable[[], None]] = []
        self.watches: List[procs.Watch] = []
        self.processes: List[subprocess.Popen] = []

    # -- setup ---------------------------------------------------------------------

    def resolve_inputs(self) -> bool:
        report, args = self.report, self.args
        report.info("setup.host_platform", f"{launch.host_os()}-{launch.host_arch()}")
        try:
            self.agent = launch.agent_launch(args.runtime_root)
            report.check("setup.agent_launch", True, " ".join(self.agent.argv[1:]),
                         executable=str(self.agent.executable), digest=self.agent.digest,
                         launch_args=self.agent.launch_args)
        except launch.ChainSetupError as error:
            report.check("setup.agent_launch", False, str(error))
            return False
        try:
            if args.proxy_root is not None:
                self.proxy = launch.resolve_proxy_root(args.proxy_root)
            else:
                self.proxy = launch.resolve_proxy_platform_dir(args.proxy_platform_dir)
            report.check("setup.proxy_resolved", True,
                         f"{self.proxy.source} {self.proxy.platform_id}, {self.proxy.verified_files} files verified",
                         argv=self.proxy.argv, digest=self.proxy.digest)
        except launch.ChainSetupError as error:
            report.check("setup.proxy_resolved", False, str(error))
            return False
        if self.proxy.source == "manifest":
            report.check("proxy.no_undeclared_files", not self.proxy.undeclared_files,
                         f"{len(self.proxy.undeclared_files)} undeclared", files=self.proxy.undeclared_files[:50])
        _ensure_executable(self.agent.executable, report, "agent")
        _ensure_executable(Path(self.proxy.argv[0]), report, "proxy")
        self.runtime_root = Path(os.path.abspath(args.runtime_root))
        self.proxy_root = self.proxy.root
        for label, root in (("runtime", self.runtime_root), ("proxy", self.proxy_root)):
            judge_path_length(report, label, longest_path(root), windows=IS_WINDOWS)
        self.runtime_before = tree_digest(self.runtime_root)
        self.proxy_before = tree_digest(self.proxy_root)
        return True

    def prepare_workspace(self) -> None:
        self.scenario = fakes.ChainScenario.create(windows=IS_WINDOWS)
        workspace = self.args.workspace or (self.temp / "C4M chain wörk")
        workspace.mkdir(parents=True, exist_ok=True)
        self.workspace = Path(os.path.realpath(workspace))
        _write_text(self.workspace / "notes.txt", self.scenario.notes_text())
        created = self.workspace / self.scenario.created_name
        if created.exists():
            created.unlink()
        self.shims = self.temp / "shims"
        if IS_WINDOWS:
            _write_text(self.workspace / self.scenario.bat_name, "@echo off\r\necho C4M-BAT-OK %1\r\n", newline="")
            _write_text(self.shims / f"{self.scenario.shim_name}.cmd", "@echo off\r\necho C4M-SHIM-OK %*\r\n", newline="")
        self.report.info("setup.workspace", str(self.workspace))

    def start_fakes(self) -> None:
        self.enrollment_id = str(uuid.uuid4())
        self.research_session_id = str(uuid.uuid4())
        config = fakes.BackendConfig(self.enrollment_id, self.research_session_id)
        self.script = fakes.InferenceScript(self.scenario, config.model)
        self.backend = fakes.FakeBackend(config, self.script).start()
        self.closers.append(self.backend.close)
        ide = self.temp / "ide system ö" / "code4me"
        self.bridge_dir = ide / "bridges"
        self.bridge = fakes.FakeBridge(self.backend, self.workspace, self.bridge_dir).start()
        self.closers.append(self.bridge.close)
        # The run the plugin mints per activation (--agent-run-id); the spool binds events to it.
        self.agent_run_id = uuid.uuid4().hex
        context = fakes.SpoolContext(enrollment_id=self.enrollment_id, research_session_id=self.research_session_id,
                                     agent_run_id=self.agent_run_id)
        self.spool = fakes.FakeSpool(context=context).start()
        self.closers.append(self.spool.close)
        research = ide / "research" / uuid.uuid4().hex[:16]
        self.capability_file = research / "capability"
        _write_owner_only(self.capability_file, self.spool.capability)
        policy_text, self.policy_digest = launch.telemetry_policy_document()
        self.policy_file = research / "telemetry-policy.json"
        _write_owner_only(self.policy_file, policy_text)
        self.status_file = research / "telemetry-status.json"

    def entry(self) -> None:
        inputs = launch.EntryInputs(
            agent_argv=self.agent.argv,
            agent_digest=self.agent.digest,
            spool_endpoint=self.spool.endpoint,
            capability_file=self.capability_file,
            capability=self.spool.capability,
            policy_file=self.policy_file,
            policy_digest=self.policy_digest,
            status_file=self.status_file,
            adapter_id=self.args.adapter_id,
            agent_run_id=self.agent_run_id,
            env={
                launch.PROXY_DIGEST_ENV_VAR: self.proxy.digest,
                launch.ENROLLMENT_ENV_VAR: self.enrollment_id,
                launch.SESSION_ENV_VAR: self.research_session_id,
                launch.BRIDGE_DIR_ENV_VAR: str(self.bridge_dir),
            },
        )
        self.command, entry_env = launch.proxy_entry(self.proxy.argv, inputs)
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("CODE4ME_")}
        if IS_WINDOWS:
            env["PATH"] = str(self.shims) + os.pathsep + env.get("PATH", "")
        else:
            home = self.temp / "home"
            home.mkdir(exist_ok=True)
            env["HOME"] = str(home)
        env.update(entry_env)
        self.env = env
        self.report.sections["entry"] = {
            "command": self.command[0],
            "args": self.command[1:],
            "env_keys": sorted(entry_env),
        }

    # -- processes -------------------------------------------------------------------

    def launch_proxy(self, label: str):
        stderr_path = self.out_dir / f"{label}-proxy-agent.stderr.log"
        stderr = stderr_path.open("wb")
        self.closers.append(stderr.close)
        process = subprocess.Popen(
            self.command, cwd=str(self.workspace), env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
        )
        self.processes.append(process)
        frames = FrameLog(self.out_dir / f"{label}-acp-frames.jsonl")
        self.closers.append(frames.close)
        return process, AcpConnection(process.stdin, process.stdout, on_frame=frames), stderr_path

    def agent_child(self, process: subprocess.Popen, timeout: float = 30.0) -> Optional[procs.Proc]:
        found: List[procs.Proc] = []

        def ready() -> bool:
            table = procs.snapshot()
            found[:] = [child for child in procs.children(table, process.pid)
                        if child.name.lower() not in IGNORED_CHILD_IMAGES]
            return bool(found)

        procs.wait_until(ready, timeout)
        return found[0] if found else None

    def failure_detail(self, error: BaseException, stderr_path: Path) -> str:
        tail = " | ".join(bounded_tail(stderr_path, 6))
        return excerpt(f"{type(error).__name__}: {error}; stderr tail: {tail}", 600)

    # -- chat 1 ----------------------------------------------------------------------

    def tools_chat(self) -> None:
        report, args = self.report, self.args
        process, conn, stderr_path = self.launch_proxy("session1")
        session_id = None
        agent: Optional[procs.Proc] = None
        try:
            try:
                result = conn.initialize(args.startup_timeout)
                version = result.get("protocolVersion")
                report.check("initialize.ok", type(version) is int and version == 1, f"protocolVersion={version!r}",
                             agent_info=result.get("agentInfo"))
            except (AcpError, AcpClosed, TimeoutError) as error:
                report.check("initialize.ok", False, self.failure_detail(error, stderr_path))
                return
            try:
                session_id = conn.new_session(str(self.workspace), args.startup_timeout)
                report.check("session.created", True, session_id)
            except (AcpError, AcpClosed, TimeoutError) as error:
                report.check("session.created", False, self.failure_detail(error, stderr_path))
                return
            agent = self.agent_child(process)
            self.record_images(process, agent)
            prompt = (f"{fakes.TOOLS_MARKER} List the project, read notes.txt, edit it, write a new file "
                      "and run the commands, then answer with the token.")
            try:
                response = conn.wait_response(conn.start_prompt(session_id, prompt), "session/prompt", args.prompt_timeout)
                stop = response.get("stopReason")
                report.check("answer.stop_reason", stop == "end_turn", f"stopReason={stop!r}",
                             meta=response.get("_meta"))
            except (AcpError, AcpClosed, TimeoutError) as error:
                report.check("answer.stop_reason", False, self.failure_detail(error, stderr_path))
            self.judge_tools(conn, session_id)
            self.record_loaded_modules(process, agent)
        finally:
            self.graceful_end(process, conn, agent, stderr_path, session_id is not None)

    def record_images(self, process: subprocess.Popen, agent: Optional[procs.Proc]) -> None:
        table = procs.snapshot()
        proxy_proc = table.get(process.pid)
        names = {
            "proxy": proxy_proc.name if proxy_proc else None,
            "agent": agent.name if agent else None,
            "proxy_children": [child.name for child in procs.children(table, process.pid)],
        }
        self.report.sections.setdefault("processes", {})["session1"] = names
        if IS_WINDOWS:
            ok = (names["proxy"] or "").lower() == WINDOWS_PROXY_IMAGE and (names["agent"] or "").lower() == WINDOWS_AGENT_IMAGE
            self.report.check("windows.image_names", ok, f"proxy={names['proxy']} agent={names['agent']}")
        else:
            self.report.skip("windows.image_names", "not Windows")
            self.report.info("processes.images", f"proxy={names['proxy']} agent={names['agent']}")

    def record_loaded_modules(self, process: subprocess.Popen, agent: Optional[procs.Proc]) -> None:
        """Windows: the shipped images the live proxy and agent loaded during the chat.

        App Control positive controls (``controls.py positive --observed``) must
        load each of them; files no process loads are only reported.
        """
        if not IS_WINDOWS:
            self.report.skip("processes.loaded_modules", "Windows only")
            return
        observed: Dict[str, Any] = {}
        errors: Dict[str, str] = {}
        for label, pid, root in (("proxy", process.pid, self.proxy_root), ("agent", agent.pid if agent else None,
                                                                          self.runtime_root)):
            if pid is None:
                errors[label] = "no process"
                continue
            try:
                observed[label] = procs.under(procs.modules(pid), str(root))
            except Exception as error:  # noqa: BLE001 - evidence only; it must never fail the chat
                errors[label] = f"{type(error).__name__}: {error}"
        self.report.sections["loaded_modules"] = {**observed, "errors": errors}
        self.report.info("processes.loaded_modules",
                         ", ".join(f"{label}: {len(paths)} shipped images" for label, paths in observed.items())
                         + (f"; errors: {errors}" if errors else ""))

    def judge_tools(self, conn: AcpConnection, session_id: str) -> None:
        report, scenario, args = self.report, self.scenario, self.args
        results = self.script.results
        for step in scenario.tool_steps():
            outcome = results.get(step.name)
            name = f"tool.{step.name}"
            if step.name in THIRD_PARTY_STEPS and args.third_party_tools == "report":
                verdict = "worked" if outcome and outcome["ok"] else "did NOT work"
                report.info(name, f"third-party tool on the runner, reported only (--third-party-tools report): "
                                  f"{verdict}; {outcome['detail'] if outcome else 'no result reached the model'}",
                            ok=bool(outcome and outcome["ok"]))
                continue
            if outcome is None:
                report.check(name, False, "the agent never returned this tool's result to the model",
                             issued=list(self.script.issued))
                continue
            ok, detail = outcome["ok"], outcome["detail"]
            if step.name == "edit_file":
                text = (self.workspace / "notes.txt").read_text(encoding="utf-8", errors="replace")
                on_disk = scenario.edit_new in text and scenario.edit_old not in text
                ok, detail = ok and on_disk, f"{detail}; edited on disk={on_disk}"
            elif step.name == "write_file":
                path = self.workspace / scenario.created_name
                content = path.read_bytes().decode("utf-8", errors="replace") if path.is_file() else None
                on_disk = content is not None and content.replace("\r\n", "\n") == scenario.created_content
                ok, detail = ok and on_disk, f"{detail}; UTF-8 content on disk={on_disk}"
            report.check(name, ok, detail)
        if not IS_WINDOWS:
            report.skip("tool.cmd_shim", "Windows only")
            report.skip("tool.bat_relative", "Windows only")
            report.skip("tool.system_command", "Windows only")
        answer = conn.answer_text(session_id)
        # The answer token is in no file and no tool argument: only the model's
        # final message can carry it to the client.
        report.check("answer.token", scenario.answer_token in answer, excerpt(answer, 200))
        granted = [record for record in conn.permissions if record.option_id]
        report.check("permission.round_trip", bool(granted) and len(granted) == len(conn.permissions),
                     f"{len(granted)}/{len(conn.permissions)} permission requests answered with an allow option",
                     titles=[record.title for record in conn.permissions])
        report.check("acp.no_unexpected_host_requests", not conn.unexpected_requests,
                     ", ".join(conn.unexpected_requests) or "none")
        runs = list(self.backend.runs)
        attributed = bool(runs) and all(
            run.get("enrollment_id") == self.enrollment_id and run.get("research_session_id") == self.research_session_id
            for run in runs
        )
        report.check("backend.research_attribution", attributed,
                     f"{len(runs)} managed run(s); enrollment and research session ids "
                     f"{'reached' if attributed else 'did NOT reach'} the backend")
        report.check("backend.bridge_grant", self.bridge.grants_issued >= 1,
                     f"{self.bridge.grants_issued} grant(s) issued through the IDE bridge")
        report.check("backend.tool_policy", not self.backend.violations,
                     ", ".join(self.backend.violations) or "every requested tool is in the run policy")

    def graceful_end(self, process: subprocess.Popen, conn: AcpConnection, agent: Optional[procs.Proc],
                     stderr_path: Path, chat_started: bool) -> None:
        report, args = self.report, self.args
        watch = procs.Watch(agent) if agent else None
        if watch:
            self.watches.append(watch)
        started = time.monotonic()
        conn.close_stdin()
        try:
            code = process.wait(timeout=args.graceful_timeout)
        except subprocess.TimeoutExpired:
            code = None
        proxy_seconds = round(time.monotonic() - started, 1)
        remaining = max(0.0, args.graceful_timeout - (time.monotonic() - started))
        agent_gone = watch is None or procs.wait_until(lambda: not watch.alive(), remaining)
        if chat_started:
            report.check(
                "end.graceful_exit",
                code == 0 and agent_gone,
                f"proxy exit={code} after {proxy_seconds}s; agent gone={agent_gone} "
                f"(bound {args.graceful_timeout:.0f}s)",
            )
        if code is None:
            process.kill()
            process.wait(timeout=30)
        session_events = self.spool.snapshot()
        self.session1_events = session_events
        self.judge_telemetry(session_events, chat_started)
        # The proxy wrote its final counters on the way out (or the last ones before a kill).
        judge_status_document(self.report, "telemetry.nothing_dropped_session1", self.status_file)

    def judge_telemetry(self, events: List[Dict[str, Any]], chat_started: bool) -> None:
        report = self.report
        counts = event_counts(events)
        self.report.sections["telemetry"] = {"session1_event_counts": counts}
        report.check("telemetry.capability_header", self.spool.unauthorized == 0 and bool(events),
                     f"{len(events)} events accepted; {self.spool.unauthorized} unauthorized request(s)")
        rejected = self.spool.rejections()
        report.check("telemetry.spool_accepts_every_event", not rejected,
                     "the spool refused none (canonical event fields and the study context, as the IDE spool checks)"
                     if not rejected else f"{len(rejected)} refused: {rejected[:5]}", rejected=rejected[:20])
        acp = [event for event in events if str(event.get("source") or "").strip().lower() == "acp"]
        foreign = sorted({str(event.get("agent_run_id")) for event in acp
                          if event.get("agent_run_id") not in (None, self.agent_run_id)})
        stamped = sum(1 for event in acp if event.get("agent_run_id") == self.agent_run_id)
        report.check("telemetry.agent_run_id", bool(acp) and not foreign,
                     f"{stamped}/{len(acp)} ACP events carry this activation's run id, the rest none"
                     + (f"; other run ids: {foreign}" if foreign else ""))
        try:
            required = required_acp_event_counts()
        except (OSError, ValueError, SyntaxError) as error:
            report.check("telemetry.required_events", False, f"cannot read REQUIRED_ACP_EVENT_COUNTS: {error}")
        else:
            missing = missing_events(counts, required)
            report.check("telemetry.required_events", not missing,
                         f"missing={missing}" if missing else f"required {required} present",
                         counts=counts)
        if chat_started:
            ends = [event for event in events if event["event_type"] == END_EVENT]
            reasons = sorted({str(event.get("end_reason")) for event in ends})
            report.check("end.graceful_telemetry", END_REASON_HOST_CLOSED in reasons,
                         f"{len(ends)} {END_EVENT} event(s), end_reason={reasons}")

    # -- chat 2 ----------------------------------------------------------------------

    def hang_chat(self) -> None:
        report, args = self.report, self.args
        process, conn, stderr_path = self.launch_proxy("session2")
        try:
            try:
                conn.initialize(args.startup_timeout)
                session_id = conn.new_session(str(self.workspace), args.startup_timeout)
            except (AcpError, AcpClosed, TimeoutError) as error:
                report.check("end.hard_kill", False, "chat 2 did not start: " + self.failure_detail(error, stderr_path))
                return
            agent = self.agent_child(process)
            if agent is None:
                report.check("end.hard_kill", False, "no agent child of the proxy was found")
                return
            conn.start_prompt(session_id, f"{fakes.HANG_MARKER} Run the long command.")
            sleeper: List[procs.Proc] = []

            def tool_child_running() -> bool:
                found = procs.find_descendant(agent.pid, lambda proc: proc.name.lower() in SLEEPER_IMAGES)
                if found:
                    sleeper.append(found)
                return found is not None

            try:
                conn.pump(_Throttled(tool_child_running), args.prompt_timeout)
            except AcpClosed as error:
                report.check("end.hard_kill", False, "the proxy closed before the tool ran: "
                             + self.failure_detail(error, stderr_path))
                return
            if not sleeper:
                report.check("end.hard_kill", False, f"the long command never started (issued={self.script.issued})")
                return
            tool_started = time.monotonic()
            tree = procs.descendants(procs.snapshot(), agent.pid)
            watches = [procs.Watch(agent)] + [procs.Watch(proc) for proc in tree]
            self.watches.extend(watches)
            process.kill()
            process.wait(timeout=30)
            killed_at = time.monotonic()
            procs.wait_until(lambda: not procs.alive_among(watches), args.hard_kill_timeout)
            survivors = procs.alive_among(watches)
            elapsed = round(time.monotonic() - killed_at, 1)
            observed = {
                "tree": [watch.to_dict() for watch in watches],
                "survivors": [watch.to_dict() for watch in survivors],
                "seconds_observed": elapsed,
            }
            self.report.sections.setdefault("processes", {})["session2_hard_kill"] = observed
            agent_alive = watches[0] in survivors
            children_alive = [watch for watch in survivors if watch is not watches[0]]
            detail = (f"after {elapsed}s: agent alive={agent_alive}, "
                      f"tool children alive={[w.proc.name for w in children_alive]}")
            if IS_WINDOWS:
                # D7: the proxy's Job Object (kill on close) takes the agent and
                # every tool child with it, even under TerminateProcess. The
                # bound is shorter than the command's own timeout, so the
                # agent's timeout kill cannot explain a pass.
                report.check("end.hard_kill", not survivors, detail + f" (bound {args.hard_kill_timeout:.0f}s)")
            else:
                self.judge_posix_hard_kill(watches, tool_started, detail)
        finally:
            conn.close_stdin()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=30)

    def judge_posix_hard_kill(self, watches: List[procs.Watch], tool_started: float, detail: str) -> None:
        """Existing POSIX behaviour, recorded rather than redefined.

        The proxy starts the agent in its own session, so SIGKILL on the proxy
        reaches neither the agent nor its tool child. Observed on macOS
        (2026-12-09): both keep running; the agent finishes the command at its
        own timeout, then exits on stdin EOF. The assertion is that bound: no
        process outlives the command timeout plus a grace period.
        """
        self.report.info("end.hard_kill.posix_observation", detail)
        bound = fakes.HANG_COMMAND_TIMEOUT_SECONDS + POSIX_ORPHAN_GRACE_SECONDS
        remaining = max(0.0, bound - (time.monotonic() - tool_started))
        procs.wait_until(lambda: not procs.alive_among(watches), remaining)
        survivors = procs.alive_among(watches)
        elapsed = round(time.monotonic() - tool_started, 1)
        self.report.sections.setdefault("processes", {})["session2_posix_survivors"] = [w.to_dict() for w in survivors]
        self.report.check(
            "end.hard_kill",
            not survivors,
            f"POSIX existing behaviour: orphans end by the command timeout ({fakes.HANG_COMMAND_TIMEOUT_SECONDS}s) "
            f"+ {POSIX_ORPHAN_GRACE_SECONDS}s; {len(survivors)} alive {elapsed}s after the command started",
        )

    # -- final checks ----------------------------------------------------------------

    def judge_roots(self) -> None:
        for label, root, before in (("runtime", self.runtime_root, self.runtime_before),
                                    ("proxy", self.proxy_root, self.proxy_before)):
            changes = tree_changes(before, tree_digest(root))
            changed = {key: value[:20] for key, value in changes.items() if value}
            self.report.check(f"roots.{label}_unchanged", not changed,
                              "no file written" if not changed else f"changes: {changed}")

    def write_evidence(self) -> None:
        document = {
            "backend_requests": self.backend.log.snapshot() if hasattr(self, "backend") else [],
            "bridge_requests": self.bridge.log.snapshot() if hasattr(self, "bridge") else [],
            "spool_requests": self.spool.log.snapshot() if hasattr(self, "spool") else [],
            "spool_events": self.spool.snapshot() if hasattr(self, "spool") else [],
            "managed_runs": list(self.backend.runs) if hasattr(self, "backend") else [],
            "script_results": dict(self.script.results) if hasattr(self, "script") else {},
            "script_issued": list(self.script.issued) if hasattr(self, "script") else [],
        }
        (self.out_dir / "fakes.json").write_text(json.dumps(document, indent=2, ensure_ascii=False, default=str) + "\n",
                                                encoding="utf-8")

    def cleanup(self) -> None:
        leftovers = [watch for watch in self.watches if watch.alive()]
        for watch in leftovers:
            watch.kill()
        if leftovers:
            self.report.info("cleanup.killed", ", ".join(f"{w.proc.name}:{w.proc.pid}" for w in leftovers))
        for watch in self.watches:
            watch.close()
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
        for close in reversed(self.closers):
            try:
                close()
            except Exception:  # noqa: BLE001 - best-effort teardown
                pass
        if not self.args.keep_temp:
            shutil.rmtree(self.temp, ignore_errors=True)

    def run(self) -> None:
        if not self.resolve_inputs():
            return
        self.prepare_workspace()
        self.start_fakes()
        self.entry()
        self.tools_chat()
        if self.args.skip_hard_kill:
            self.report.skip("end.hard_kill", "--skip-hard-kill")
        else:
            self.hang_chat()
            # The last counters the killed proxy wrote (session 1's drops are carried forward).
            judge_status_document(self.report, "telemetry.nothing_dropped_session2", self.status_file)
            rejected = self.spool.rejections()
            self.report.check("telemetry.spool_accepts_every_event_session2", not rejected,
                              f"{len(rejected)} refused over both chats" + (f": {rejected[:5]}" if rejected else ""))
        self.judge_roots()
        litter = sorted(path.name for path in self.workspace.iterdir())
        self.report.info("workspace.final_entries", ", ".join(litter))


def _never_fail_on_print() -> None:
    """Report lines may hold any text (stderr tails, answers, tool errors).

    On Windows a piped stdout (GitHub Actions) uses the ANSI code page with
    ``errors="strict"``, so one character outside it would raise inside the
    summary loop. Keep the encoding; escape what it cannot encode.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (ValueError, OSError):
            pass


def main(argv: Optional[List[str]] = None) -> int:
    _never_fail_on_print()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.hard_kill_timeout > fakes.HANG_COMMAND_TIMEOUT_SECONDS - 10:
        parser.error(f"--hard-kill-timeout must stay below {fakes.HANG_COMMAND_TIMEOUT_SECONDS - 10}s "
                     "(the hard-kill command's own timeout), or the check proves nothing")
    report = Report()
    args.report = args.report.resolve()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    chain = Chain(args, report)
    try:
        chain.run()
    except Exception as error:  # noqa: BLE001 - every failure must still produce a report
        report.record("driver.unexpected_error", FAIL, f"{type(error).__name__}: {error}",
                      traceback=traceback.format_exc().splitlines()[-12:])
    finally:
        try:
            chain.write_evidence()
        except Exception as error:  # noqa: BLE001
            report.record("driver.evidence_error", INFO, f"{type(error).__name__}: {error}")
        chain.cleanup()
        report.write(args.report)
        for line in report.summary_lines():
            print(line)
        print(f"report: {args.report}")
        sys.stdout.flush()
    return report.exit_code()


__all__ = ["main", "build_parser", "PASS", "FAIL"]
