"""Opt-in IDE-layer steps for issues 10 and 11 (written, not yet run).

They run inside the UI layer after its own ACP conversation passed, only when
named with ``--ide-steps`` (``test`` and ``ui-test``); the default gate never
runs them. Each is recorded as its own report step ``ide:<name>``.

* ``parallel_chats`` (issue 10): two chats on the registered managed entry and
  one on a registered Goose/Codex entry, prompted at the same moment; then, in
  PostgreSQL, each chat's emitter has its own complete ``interaction.*`` /
  ``agent.*`` events for its own ACP session, and no (emitter, sequence) pair
  is stored twice.
* ``fault_sigkill_upload``, ``fault_sigkill_compaction``,
  ``fault_capability_expiry``, ``fault_login_expiry``, ``fault_spool_quota``
  (issue 11, scenarios 3-6) against the real plugin.

What each step needs from the plugin side is checked first; a missing piece
makes the step BLOCKED with the exact name of what is missing, never a pass.
The list is in the run's ``evidence/11-e2e-plugin-needs.md``.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from chain import proxy_status

from . import acp, process, stack
from .fault_proxy import PluginHop, Rule
from .spool_replay import BATCHES_PATH
from .steps import StepBlocked, StepFailure, StepResult

IDE_STEP_ORDER: List[str] = [
    "parallel_chats",
    "fault_sigkill_upload",
    "fault_sigkill_compaction",
    "fault_capability_expiry",
    "fault_login_expiry",
    "fault_spool_quota",
]

IDE_STEP_DESCRIPTIONS = {
    "parallel_chats": "issue 10: two managed chats and one Goose/Codex chat at once, each run complete and separate",
    "fault_sigkill_upload": "issue 11 scenario 3a: SIGKILL the IDE while a batch is in flight; restart and drain",
    "fault_sigkill_compaction": "issue 11 scenario 3b: SIGKILL the IDE during a spool compaction; restart and drain",
    "fault_capability_expiry": "issue 11 scenario 4: the IDE sleeps past the session capability; rotation loses nothing",
    "fault_login_expiry": "issue 11 scenario 5: the login expires; events wait in the spool and upload after sign-in",
    "fault_spool_quota": "issue 11 scenario 6: the spool passes its quota offline; nothing dropped silently",
}

#: The session capability lifetime the backend signs (BootstrapSigningContext).
CAPABILITY_TTL_SECONDS = 900
#: Test-only plugin switches the fault steps rely on (see 11-e2e-plugin-needs.md).
SPOOL_JOURNAL_ENV = "CODE4ME_UI_SPOOL_JOURNAL"
SPOOL_MAX_BYTES_ENV = "CODE4ME_UI_SPOOL_MAX_BYTES"
COMPACTION_PAUSE_ENV = "CODE4ME_UI_COMPACTION_PAUSE_MS"
SIGN_IN_TEST = "ui.Code4MeUiNavigationTest.signInAgain"


def resolve_ide_steps(value: Optional[str]) -> List[str]:
    """``--ide-steps a,b`` or ``all``; unknown names are refused; default none."""
    if not value:
        return []
    names = [item.strip() for item in value.split(",") if item.strip()]
    if names == ["all"]:
        return list(IDE_STEP_ORDER)
    unknown = [name for name in names if name not in IDE_STEP_ORDER]
    if unknown:
        raise ValueError(f"unknown IDE step(s) {', '.join(unknown)}; known: {', '.join(IDE_STEP_ORDER)}, all")
    return [name for name in IDE_STEP_ORDER if name in names]


@dataclass
class IdeContext:
    """What an IDE step may use: the live sandbox IDE of the UI layer and its stack."""

    scenario: Any
    run_path: Path
    state: Dict[str, Any]
    stub: Any
    hop: PluginHop
    home: Path
    plugin: Path
    gradle_args: List[str]
    env: Dict[str, str]
    robot_port: int
    restarts: List[float] = field(default_factory=list)

    @property
    def robot_url(self) -> str:
        return f"http://127.0.0.1:{self.robot_port}"

    def spool_root(self) -> Path:
        return self.home / "system" / "code4me" / "research"


# -- pure helpers (unit-tested) --------------------------------------------------


def spool_record_ids(spool_root: Path) -> Dict[str, Tuple[str, int]]:
    """``event_id -> (emitter_id, emitter_sequence)`` of every record in every spool.log.

    A compaction removes acknowledged lines, so one read is a snapshot; the
    fault steps use the journal (``CODE4ME_UI_SPOOL_JOURNAL``) when it exists.
    """
    recorded: Dict[str, Tuple[str, int]] = {}
    for path in sorted(spool_root.glob("*/spool.log")) if spool_root.is_dir() else []:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(line)
                recorded[str(record["event_id"])] = (str(record.get("emitter_id") or ""),
                                                     int(record.get("emitter_sequence") or 0))
            except (ValueError, KeyError, TypeError):
                continue  # a torn tail line; the plugin quarantines it the same way
    return recorded


def journal_ids(journal: Path) -> List[str]:
    """Event ids from the plugin's test-only append journal (one id per line)."""
    if not journal.is_file():
        return []
    return [line.strip() for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]


def evaluate_exactly_once(recorded_ids: Sequence[str], stored_ids: Sequence[str], *,
                          dropped: int = 0) -> Dict[str, Any]:
    """Recorded == stored, nothing twice; ``dropped`` must account for every missing id exactly."""
    recorded, stored = set(recorded_ids), list(stored_ids)
    duplicates = sorted({item for item in stored if stored.count(item) > 1})
    missing = sorted(recorded - set(stored))
    unexpected = sorted(set(stored) - recorded)
    return {"recorded": len(recorded), "stored": len(set(stored)), "duplicates": duplicates,
            "missing": len(missing), "unexpected": len(unexpected), "dropped": dropped,
            "ok": not duplicates and not unexpected and len(missing) == dropped}


def evaluate_parallel(rows: Sequence[Tuple[str, str, str, int]], chats: Dict[str, str],
                      duplicate_sequences: Sequence[str]) -> Dict[str, Any]:
    """Each emitter (chat) has the required events, only for its own ACP session.

    ``rows`` are ``(emitter_id, event_type, payload_session_id, count)``;
    ``chats`` maps each chat's emitter id to the ACP session id it was given.
    """
    per_chat: Dict[str, Dict[str, Any]] = {}
    problems: List[str] = []
    for emitter, session_id in chats.items():
        counts: Dict[str, int] = {}
        sessions = set()
        for row_emitter, event_type, row_session, count in rows:
            if row_emitter != emitter:
                continue
            counts[event_type] = counts.get(event_type, 0) + count
            if row_session:
                sessions.add(row_session)
        missing = {event_type: minimum for event_type, minimum in acp.REQUIRED_ACP_EVENT_COUNTS.items()
                   if counts.get(event_type, 0) < minimum}
        foreign = sorted(sessions - {session_id})
        if missing:
            problems.append(f"{emitter}: missing {missing}")
        if foreign:
            problems.append(f"{emitter}: events of another chat {foreign}")
        per_chat[emitter] = {"counts": counts, "sessions": sorted(sessions)}
    if duplicate_sequences:
        problems.append(f"stored twice: {list(duplicate_sequences)[:5]}")
    return {"chats": per_chat, "problems": problems, "ok": not problems}


def ide_pids(listing: str, home: Path, robot_port: int) -> List[int]:
    """PIDs of this run's sandbox IDE only (its unique home and robot port)."""
    pids = []
    for line in listing.splitlines():
        if f"-Duser.home={home}" in line and f"-Drobot-server.port={robot_port}" in line:
            try:
                pids.append(int(line.strip().split()[0]))
            except (ValueError, IndexError):
                continue
    return pids


# -- IDE control -----------------------------------------------------------------


def _ide_process_ids(ctx: IdeContext) -> List[int]:
    listing = subprocess.run(["ps", "-ww", "-eo", "pid=,command="], capture_output=True, text=True).stdout
    return ide_pids(listing, ctx.home, ctx.robot_port)


def _signal_ide(ctx: IdeContext, signum: int) -> List[int]:
    pids = _ide_process_ids(ctx)
    if not pids:
        raise StepFailure("the sandbox IDE process was not found")
    for pid in pids:
        os.kill(pid, signum)
    return pids


def _wait_robot(ctx: IdeContext, timeout: float = 600, stdout_log: Optional[Path] = None) -> None:
    from . import ui
    started = time.monotonic()
    deadline, stall_at, stalled = started + timeout, started + ui.stall_dump_seconds(), False
    label = f"ide-restart-{len(ctx.restarts)}"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(ctx.robot_url + "/hello", timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        if not stalled and time.monotonic() >= stall_at:
            stalled = True  # the threads while it is still slow; the IDE keeps running
            ui.capture_startup_state(ctx.run_path, ctx.home, ctx.robot_port, label=f"{label}-stall", stdout_log=stdout_log)
        time.sleep(1)
    diagnostics = ui.capture_startup_state(ctx.run_path, ctx.home, ctx.robot_port, label=label, stdout_log=stdout_log)
    raise StepFailure("the restarted IDE never answered robot-server", details={"diagnostics": diagnostics})


def _restart_ide(ctx: IdeContext) -> subprocess.Popen:
    """Start the sandbox IDE again with the same home, port and settings."""
    log_path = ctx.run_path / f"ui-ide-restart-{len(ctx.restarts) + 1}.log"
    with log_path.open("w") as log:
        child = subprocess.Popen([str(ctx.plugin / "gradlew"), ":runIdeForUiTests", *ctx.gradle_args,
                                  "--no-daemon", "--console=plain"], cwd=ctx.plugin, env=ctx.env,
                                 stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    ctx.restarts.append(time.monotonic())
    _wait_robot(ctx, stdout_log=log_path)
    return child


def _sign_in_again(ctx: IdeContext) -> None:
    """Drive the plugin's own sign-in once more (needs the UI-test entry point).

    When it fails, what decides between a plugin defect and a UI-test defect is captured before
    anything else touches the IDE: its thread dump, the tail of its ``idea.log`` and every
    visible window's component tree and painting (:mod:`ide_diagnostics`).
    """
    attempt = len(list(ctx.run_path.glob("ui-sign-in-again*.log"))) + 1
    log_name = "ui-sign-in-again.log" if attempt == 1 else f"ui-sign-in-again-{attempt}.log"
    rc = process.run([str(ctx.plugin / "gradlew"), ":ui-tests:test", "--tests", SIGN_IN_TEST,
                      "--rerun", "--console=plain"], cwd=ctx.plugin, env=ctx.env,
                     log_path=ctx.run_path / log_name, timeout=600)
    if rc:
        diagnostics = capture_ide_state(ctx, f"sign-in-again-{attempt}",
                                        f"{SIGN_IN_TEST} failed (exit {rc}); see {log_name}")
        raise StepBlocked(f"signing in again needs the UI test {SIGN_IN_TEST}; see {log_name}",
                          details={"diagnostics": diagnostics})


def capture_ide_state(ctx: IdeContext, label: str, reason: str) -> Dict[str, Any]:
    """Thread dump, ``idea.log`` tail and window dump of this run's IDE into ``diagnostics/<label>/``."""
    from . import ide_diagnostics, ui
    logs = sorted(ctx.run_path.glob("ui-ide*.log"), key=lambda path: path.stat().st_mtime)
    return ide_diagnostics.capture(reason, ctx.run_path / "diagnostics" / label, pids=_ide_process_ids(ctx),
                                   ide_log=ui.ide_log_path(ctx.home), stdout_log=logs[-1] if logs else None,
                                   robot_url=ctx.robot_url)


def _chat(ctx: IdeContext, entry: Dict[str, Any], registered: Dict[str, Any], prompt: str,
          barrier: Optional[threading.Barrier] = None) -> Dict[str, Any]:
    """One ACP chat on a registered entry, under its own emitter id."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CODE4ME_", "OPENAI_", "ANTHROPIC_"))}
    env.update({str(key): str(value) for key, value in (registered.get("env") or {}).items()})
    env["HOME"] = str(ctx.home)
    emitter = "acp-proxy:e2e-" + uuid.uuid4().hex
    child = subprocess.Popen([entry["command"], "--emitter-id", emitter, *entry["args"]],
                             cwd=ctx.run_path / "ui-project", env=env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
                             start_new_session=True)
    try:
        client = acp.AcpClient(child)
        client.request("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                      "clientInfo": {"name": "code4me-e2e", "version": "1"}})
        session = client.request("session/new", {"cwd": str(ctx.run_path / "ui-project"), "mcpServers": []})
        if barrier is not None:
            barrier.wait(timeout=120)  # every chat prompts at the same moment
        outcome = client.request("session/prompt", {"sessionId": session["sessionId"],
                                                    "prompt": [{"type": "text", "text": prompt}]},
                                 ctx.scenario.timeouts.step_seconds)
        return {"emitter": emitter, "session_id": session["sessionId"],
                "stop_reason": outcome.get("stopReason"), "answer": "".join(client.chunks)}
    finally:
        try:
            child.stdin.close()
            child.wait(timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass
        process.stop(child)


def _research_entries(ctx: IdeContext) -> List[Dict[str, Any]]:
    registry = json.loads((ctx.home / ".jetbrains/acp.json").read_text(encoding="utf-8"))
    return [{"name": name, **entry} for name, entry in (registry.get("agent_servers") or {}).items()
            if name.startswith("Code4Me Research Proxy")]


#: The model the derived Codex chat asks the in-process double for (no paid call: the double is local).
CODEX_DOUBLE_MODEL = "e2e-stub-model"
#: The research proxy's Codex adapter (telemetry_acp_proxy/adapters: ``codex-v1``).
CODEX_PROXY_ADAPTER = "codex-v1"


def derive_codex_entry(managed: Dict[str, Any], launcher: str, launcher_digest: str, model_url: str,
                       codex_home: str) -> Dict[str, Any]:
    """The registered entry with its agent swapped for the vendored Codex ACP adapter (issue 10).

    Same proxy executable and research arguments (capability, spool endpoint, policy, status file,
    workspace, run id) and the same entry environment: only ``--agent-digest`` and ``--agent-cmd``
    (always last) change, and the adapter's model route reaches the child through ``--agent-env``,
    the proxy's one channel for BYOA configuration (the rest of its environment is allowlisted).
    """
    args = [str(item) for item in managed.get("args") or []]
    if "--agent-cmd" not in args or "--agent-digest" not in args:
        raise StepFailure("the registered entry has no --agent-cmd/--agent-digest to swap", details={"args": args})
    head = args[:args.index("--agent-cmd")]
    digest_at = head.index("--agent-digest") + 1
    head[digest_at] = launcher_digest
    if "--adapter" in head:
        head[head.index("--adapter") + 1] = CODEX_PROXY_ADAPTER
    else:
        head += ["--adapter", CODEX_PROXY_ADAPTER]
    for binding in (f"CODEX_PROXY_URL={model_url}", f"CODEX_MODEL={CODEX_DOUBLE_MODEL}",
                    "OPENAI_API_KEY=e2e-placeholder", f"CODEX_HOME={codex_home}"):
        head += ["--agent-env", binding]
    return {**managed, "name": f"{managed.get('name', 'entry')} [codex, derived by the e2e harness]",
            "args": [*head, "--agent-cmd", launcher]}


def _codex_launcher() -> Tuple[Optional[str], str]:
    """``(launcher path, why not)``: the harness launcher of the plugin's vendored Codex ACP adapter."""
    from . import prereqs
    resolved: Dict[str, str] = {}
    check = prereqs.check_codex_acp(False, executables=resolved, write_wrapper=False)
    path = resolved.get("codex")
    if path and Path(path).is_file():
        return path, ""
    return None, f"{check.status}: {check.detail}"


def _byoa_framework(entry: Dict[str, Any]) -> Optional[str]:
    text = " ".join(str(item) for item in [entry.get("command"), *(entry.get("args") or [])]).lower()
    return next((framework for framework in ("goose", "codex") if framework in text), None)


def _stored(ctx: IdeContext, where: str) -> List[str]:
    rows = stack.psql(ctx.scenario, f"SELECT event_id FROM research_event WHERE {where};")
    return [line.strip() for line in rows.splitlines() if line.strip()]


def _require_hop(ctx: IdeContext) -> None:
    if ctx.hop.proxy is None:
        raise StepBlocked("needs the fault-proxy hop: --set stack.fault_proxy_port=<free port>")


def _require_env(ctx: IdeContext, name: str, purpose: str) -> str:
    value = ctx.env.get(name) or ""
    if not value:
        raise StepBlocked(f"needs the plugin test switch {name} ({purpose})")
    return value


def _recorded(ctx: IdeContext) -> List[str]:
    journal = Path(_require_env(ctx, SPOOL_JOURNAL_ENV, "an append-only journal of spooled event ids"))
    return journal_ids(journal)


def _wait_drained(ctx: IdeContext, recorded: Callable[[], List[str]], timeout: float = 300) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    result: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        ids = recorded()
        if ids:
            quoted = ",".join(f"'{uuid.UUID(item)}'" for item in ids)
            result = evaluate_exactly_once(ids, _stored(ctx, f"event_id IN ({quoted})"))
            if result["ok"]:
                return result
        time.sleep(2)
    raise StepFailure("the spool did not drain exactly once", details=result)


# -- steps -------------------------------------------------------------------------


def step_parallel_chats(ctx: IdeContext) -> Dict[str, Any]:
    entries = _research_entries(ctx)
    managed = [item for item in entries if _byoa_framework(item) is None]
    byoa = [item for item in entries if _byoa_framework(item) is not None]
    if len(managed) != 1:
        raise StepFailure(f"expected one managed research entry, found {len(managed)}")
    managed_identity = acp.entry_identity(ctx.run_path)
    plan = [(managed_identity, managed[0]), (managed_identity, managed[0])]
    blocked, second, double = None, None, None
    if byoa:
        plan.append(({"command": byoa[0]["command"], "args": list(byoa[0].get("args") or [])}, byoa[0]))
        second = {"framework": _byoa_framework(byoa[0]), "source": "registered by the plugin"}
    else:
        # Issue 10: "two ACP sessions on the registered entry (one managed agent, one Goose or Codex)". A
        # participant has one study arm, so the plugin registers one agent; the harness swaps the registered
        # entry's agent for the vendored Codex adapter, which talks to an in-process model double.
        launcher, why_not = _codex_launcher()
        if launcher is None:
            blocked = ("no Goose/Codex research entry is registered and the vendored Codex ACP adapter is not "
                       f"ready ({why_not}): run `python3 -m code4me_e2e setup --layer agents`")
        else:
            import hashlib
            from .agent_provider import AgentProvider
            double = AgentProvider()
            double.start()
            codex_home = ctx.run_path / f"codex-home-{uuid.uuid4().hex[:8]}"
            codex_home.mkdir(parents=True, exist_ok=True)
            derived = derive_codex_entry(managed[0], launcher, hashlib.sha256(Path(launcher).read_bytes()).hexdigest(),
                                         double.base_url + "/v1", str(codex_home))
            plan.append(({"command": derived["command"], "args": list(derived["args"])}, derived))
            second = {"framework": "codex", "source": "the registered entry with the vendored Codex ACP adapter "
                      "as its agent (derived by the harness)", "launcher": launcher}
    barrier = threading.Barrier(len(plan))
    results: List[Optional[Dict[str, Any]]] = [None] * len(plan)
    errors: List[str] = []
    started_at = datetime.now(timezone.utc).isoformat()

    def run(index: int) -> None:
        identity, registered = plan[index]
        try:
            results[index] = _chat(ctx, identity, registered, f"Parallel chat {index + 1}: say hello.", barrier)
        except Exception as error:  # noqa: BLE001 - reported per chat
            errors.append(f"chat {index + 1}: {error}")

    threads = [threading.Thread(target=run, args=(index,)) for index in range(len(plan))]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=ctx.scenario.timeouts.step_seconds + 180)
    finally:
        model_calls = len(double.requests) if double is not None else None
        if double is not None:
            double.stop()
    if second is not None and model_calls is not None:
        second["model_double_calls"] = model_calls
    if errors or any(item is None for item in results):
        raise StepFailure("a parallel chat failed", details={"errors": errors, "second_agent": second})
    chats = {item["emitter"]: item["session_id"] for item in results if item}
    emitters = ",".join(f"'{emitter}'" for emitter in chats)
    time.sleep(5)  # let the proxies' spool deliveries reach the uploader
    deadline, evaluation = time.monotonic() + 90, {}
    while time.monotonic() < deadline:
        rows = stack.psql(ctx.scenario, (
            "SELECT emitter_id, event_type, coalesce(envelope_json->'payload'->>'session_id', ''), count(*) "
            f"FROM research_event WHERE emitter_id IN ({emitters}) AND occurred_at >= '{started_at}' "
            "GROUP BY 1,2,3;"))
        parsed = [(parts[0], parts[1], parts[2], int(parts[3])) for parts in
                  (line.split("|") for line in rows.splitlines()) if len(parts) == 4]
        duplicates = stack.psql(ctx.scenario, (
            "SELECT emitter_id || ':' || emitter_sequence FROM research_event "
            f"WHERE emitter_id IN ({emitters}) GROUP BY emitter_id, emitter_sequence HAVING count(*) > 1;"))
        evaluation = evaluate_parallel(parsed, chats, [line for line in duplicates.splitlines() if line])
        if evaluation["ok"]:
            break
        time.sleep(3)
    details = {"chats": [{k: v for k, v in item.items() if k != "answer"} for item in results if item],
               "evaluation": evaluation, "second_agent": second}
    if not evaluation.get("ok"):
        raise StepFailure("parallel chats mixed, lost or duplicated events", details=details)
    if blocked:
        raise StepBlocked(blocked, details=details)
    return details


def step_fault_sigkill_upload(ctx: IdeContext) -> Dict[str, Any]:
    _require_hop(ctx)
    _recorded(ctx)
    # Hold every upload so one is in flight when the IDE dies.
    hold = ctx.hop.proxy.add(Rule("delay", path_prefix=BATCHES_PATH, delay_seconds=30))
    managed = acp.entry_identity(ctx.run_path)
    _chat(ctx, managed, _research_entries(ctx)[0], "Say hello before the IDE is killed.")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and hold.applied == 0:
        time.sleep(0.5)
    if hold.applied == 0:
        raise StepFailure("no telemetry upload started within 60 s")
    killed = _signal_ide(ctx, signal.SIGKILL)
    ctx.hop.proxy.clear()
    _restart_ide(ctx)
    _sign_in_again(ctx)  # MEMORY_ONLY credentials do not survive the kill
    return {"killed": killed, **_wait_drained(ctx, lambda: _recorded(ctx))}


def step_fault_sigkill_compaction(ctx: IdeContext) -> Dict[str, Any]:
    _require_hop(ctx)
    _recorded(ctx)
    pause_ms = _require_env(ctx, COMPACTION_PAUSE_ENV, "hold each spool compaction so a kill lands inside it")
    # DurableSpool.shouldCompact compacts only past 500 acknowledged records or 4 MiB, or over its quota: a
    # small quota makes every acknowledged upload compact (found in issue 21's real run: one chat never did).
    _require_env(ctx, SPOOL_MAX_BYTES_ENV, "a small spool quota, so an acknowledged upload compacts the spool")
    marker = ctx.spool_root()
    managed = acp.entry_identity(ctx.run_path)
    _chat(ctx, managed, _research_entries(ctx)[0], "Say hello so the spool compacts.")
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and not any(marker.glob("*/spool.log.tmp")):
        time.sleep(0.2)  # DurableSpool writes spool.log.tmp while it compacts
    if not any(marker.glob("*/spool.log.tmp")):
        raise StepFailure("no compaction started within 120 s", details={"pause_ms": pause_ms})
    killed = _signal_ide(ctx, signal.SIGKILL)
    _restart_ide(ctx)
    _sign_in_again(ctx)
    return {"killed": killed, **_wait_drained(ctx, lambda: _recorded(ctx))}


def step_fault_capability_expiry(ctx: IdeContext) -> Dict[str, Any]:
    _recorded(ctx)
    sleep_seconds = int(os.environ.get("CODE4ME_E2E_SLEEP_SECONDS", str(CAPABILITY_TTL_SECONDS + 60)))
    managed = acp.entry_identity(ctx.run_path)
    sessions_before = stack.psql(ctx.scenario, "SELECT count(*) FROM research_session WHERE enrollment_id='"
                                 + str(uuid.UUID(str(ctx.state["enrollment_id"]))) + "';")
    _chat(ctx, managed, _research_entries(ctx)[0], "Say hello before the laptop sleeps.")
    paused = _signal_ide(ctx, signal.SIGSTOP)  # the laptop sleeps
    try:
        time.sleep(sleep_seconds)
    finally:
        for pid in paused:
            os.kill(pid, signal.SIGCONT)
    _chat(ctx, managed, _research_entries(ctx)[0], "Say hello after the laptop woke up.")
    drained = _wait_drained(ctx, lambda: _recorded(ctx), timeout=600)
    sessions_after = stack.psql(ctx.scenario, "SELECT count(*) FROM research_session WHERE enrollment_id='"
                                + str(uuid.UUID(str(ctx.state["enrollment_id"]))) + "';")
    return {"slept_seconds": sleep_seconds, "research_sessions": [sessions_before, sessions_after], **drained}


#: What the managed runtime answers a new chat once the plugin found the login expired (evidence 25, runtime; round 10):
#: -32603 (the SDK's internal-error code; -32000 made the 2026.2.2 AI Assistant wait for an authentication), the
#: bridge's sentence, ``data.reason = "login_expired"``. The step judges the reason and the sentence, not the code.
LOGIN_EXPIRED_REASON = "login_expired"
#: How long a new chat may take to be answered after the new sign-in (re-activation, a new entry registration).
CHAT_AFTER_SIGN_IN_SECONDS = 240


def acp_refusal(text: str) -> Dict[str, Any]:
    """``code``, ``message`` and ``data.reason`` of an ``ACP <method> failed: {...}`` error text (None when absent)."""
    code = re.search(r"'code':\s*(-?\d+)", text)
    message = re.search(r"'message':\s*(['\"])(.*?)\1(?:,|\})", text)
    reason = re.search(r"'reason':\s*'([^']*)'", text)
    return {"code": int(code.group(1)) if code else None, "message": message.group(2) if message else None,
            "reason": reason.group(1) if reason else None}


def login_expiry_problems(after_expiry: Dict[str, Any], status_bar: Dict[str, Any],
                          chat_after_sign_in: Dict[str, Any]) -> List[str]:
    """What the participant must meet once the login expired, and after signing in again (issues 25 and 26)."""
    problems: List[str] = []
    refusal = after_expiry.get("chat_refusal") or {}
    if after_expiry.get("chat") == "answered":
        problems.append("a new chat after the login expired was answered")
    elif refusal.get("reason") != LOGIN_EXPIRED_REASON:
        problems.append(f"a new chat after the expiry was refused without reason {LOGIN_EXPIRED_REASON!r} "
                        f"({refusal.get('reason')!r}: {refusal.get('message')!r})")
    if not (status_bar or {}).get("shown"):
        problems.append("the status bar never asked the participant to sign in again")
    if not (chat_after_sign_in or {}).get("answered"):
        problems.append("no new chat was answered after signing in again")
    return problems


def _chat_after_sign_in(ctx: IdeContext, timeout: float = CHAT_AFTER_SIGN_IN_SECONDS) -> Dict[str, Any]:
    """A new chat on the (possibly re-registered) entry until one is answered; attempts and the last refusal."""
    started, attempts, last = time.monotonic(), 0, None
    while True:
        attempts += 1
        try:
            _chat(ctx, acp.entry_identity(ctx.run_path), _research_entries(ctx)[0], "Say hello after signing in again.")
            return {"answered": True, "attempts": attempts, "seconds": int(time.monotonic() - started)}
        except Exception as error:  # noqa: BLE001 - the study may still be re-activating; recorded
            last = f"{error}"[:400]
        if time.monotonic() - started >= timeout:
            return {"answered": False, "attempts": attempts, "last_error": last}
        time.sleep(10)


def _quarantine_dirs(ctx: IdeContext) -> List[str]:
    """Spool quarantine directories under the sandbox's research root (paths only)."""
    root = ctx.spool_root()
    return sorted(str(path) for path in root.rglob("*quarantine*") if path.is_dir()) if root.is_dir() else []


def _activity_after_expiry(ctx: IdeContext) -> Dict[str, Any]:
    """Make the plugin record something while the login is expired; it must wait in the spool.

    A chat first: the managed agent authenticates with the participant's login, so it may refuse the session
    ("Authentication required"); what it answered is kept, it is not the step's verdict (issue 21's 2026.2.2 run).
    Then IDE activity, which needs no login: ``Activity.kt`` opened and closed through robot-server.
    """
    from . import ide_diagnostics
    before = len(_recorded(ctx))
    outcome: Dict[str, Any] = {}
    try:
        _chat(ctx, acp.entry_identity(ctx.run_path), _research_entries(ctx)[0], "Say hello after the login expired.")
        outcome["chat"] = "answered"
    except Exception as error:  # noqa: BLE001 - recorded: what a participant's new chat meets after the expiry
        outcome["chat"] = f"refused: {error}"[:400]
        outcome["chat_refusal"] = acp_refusal(str(error))
    outcome["ide_activity"] = ide_diagnostics.run_script(
        ctx.robot_url, ide_diagnostics.OPEN_CLOSE_SCRIPT, ctx.run_path / "diagnostics" / "open-close.json",
        PROJECT=str(ctx.run_path / "ui-project"), FILE=str(ctx.run_path / "ui-project" / "Activity.kt"))
    deadline = time.monotonic() + 60
    while len(_recorded(ctx)) <= before and time.monotonic() < deadline:
        time.sleep(2)
    outcome["spooled_after_expiry"] = len(_recorded(ctx)) - before
    if outcome["spooled_after_expiry"] <= 0:
        raise StepFailure("nothing was spooled after the login expired", details={"after_expiry": outcome})
    return outcome


#: The status-bar text the plugin shows once a research request was refused for an expired login.
SIGN_IN_AGAIN_HINT = "sign in again"
#: How long the login-expiry step waits for the plugin to notice the expiry (its uploader retries in the background).
LOGIN_EXPIRY_NOTICE_SECONDS = 180


#: How long the status bar is still watched after the first match: the headline label and its tooltip are separate
#: texts and may change one refresh apart (issue 21, final6: tooltip "…sign in again…" with headline "Research: active").
STATUS_BAR_SETTLE_SECONDS = 20
#: The status-bar headline of the research widget (``Research: <state>``).
HEADLINE_PREFIX = "research:"


def status_headlines(texts: Optional[Sequence[str]]) -> List[str]:
    """The research widget's headline label(s) among the status-bar texts (tooltips excluded)."""
    return [text for text in texts or [] if text.lower().startswith(HEADLINE_PREFIX)]


def _wait_status_bar(ctx: IdeContext, needle: str, timeout: float,
                     settle: float = STATUS_BAR_SETTLE_SECONDS) -> Dict[str, Any]:
    """Poll the status bars for ``needle`` (case-insensitive) in any text, headline or tooltip.

    After the first match it keeps polling for ``settle`` seconds and records when the headline label itself showed
    ``needle`` (``headline_seconds``, from the start of the wait), and every headline seen.
    """
    from . import ide_diagnostics
    started = time.monotonic()
    deadline, texts, first, headline_at, headlines = started + timeout, None, None, None, []
    target = ctx.run_path / "diagnostics" / "status-bar.json"
    while True:
        texts = ide_diagnostics.status_bar_texts(ctx.robot_url, target)
        now = time.monotonic() - started
        for headline in status_headlines(texts):
            if headline not in headlines:
                headlines.append(headline)
            if headline_at is None and needle in headline.lower():
                headline_at = round(now, 1)
        if first is None and texts and any(needle in text.lower() for text in texts):
            first = round(now, 1)
        if first is not None and (headline_at is not None or now - first >= settle):
            break
        if first is None and time.monotonic() >= deadline:
            break
        time.sleep(2 if first is not None else 5)
    return {"shown": first is not None, "texts": texts, "first_seconds": first, "headlines": headlines,
            "headline_seconds": headline_at}


#: Rhino script: open Settings at the Code4Me page (without blocking robot-server), keep the visible label and button
#: texts of the dialog (no text field, nothing with an '@'), then close it with Cancel.
SETTINGS_NOTICE_SCRIPT = r"""
var holder = {texts: []};
var app = com.intellij.openapi.application.ApplicationManager.getApplication();
var want = String(new java.io.File(PROJECT).getCanonicalPath());
var project = null;
var ps = com.intellij.openapi.project.ProjectManager.getInstance().getOpenProjects();
for (var i = 0; i < ps.length; i++) {
    var base = ps[i].getBasePath();
    try { if (base != null && String(new java.io.File(base).getCanonicalPath()) == want) project = ps[i]; } catch (e) {}
}
app.invokeLater(new java.lang.Runnable({ run: function() {
    com.intellij.openapi.options.ShowSettingsUtil.getInstance().showSettingsDialog(project, PAGE);
}}));
var dialog = null;
for (var t = 0; t < 30 && dialog == null; t++) {
    java.lang.Thread.sleep(500);
    var windows = java.awt.Window.getWindows();
    for (var w = 0; w < windows.length; w++) {
        var win = windows[w];
        if (win.isVisible() && win.getDialogWrapper && win.getTitle && String(win.getTitle()).indexOf("Settings") >= 0) dialog = win;
    }
}
function walk(c) {
    if (!c.isVisible()) return;
    if (c instanceof javax.swing.JLabel || c instanceof javax.swing.AbstractButton) {
        try { var t = c.getText(); if (t != null) { t = String(t); if (t.trim() != "" && t.indexOf("@") < 0) holder.texts.push(t.substring(0, 300)); } } catch (e) {}
    }
    if (c.getComponents) { var cs = c.getComponents(); for (var k = 0; k < cs.length; k++) walk(cs[k]); }
}
if (dialog == null) { holder.error = "no Settings dialog"; }
else {
    java.lang.Thread.sleep(2000);
    walk(dialog);
    app.invokeLater(new java.lang.Runnable({ run: function() {
        dialog.getDialogWrapper().close(com.intellij.openapi.ui.DialogWrapper.CANCEL_EXIT_CODE);
    }}), com.intellij.openapi.application.ModalityState.any());
    java.lang.Thread.sleep(1500);
    holder.closed = !dialog.isVisible();
}
java.nio.file.Files.writeString(java.nio.file.Path.of(OUT), JSON.stringify(holder));
"""
#: The Code4Me settings page (plugin.xml ``applicationConfigurable displayName``).
SETTINGS_PAGE = "Code4Me V2"


def _settings_notice(ctx: IdeContext) -> Dict[str, Any]:
    """What Settings > Tools > Code4Me V2 shows now: its label and button texts (or why they could not be read)."""
    from . import ide_diagnostics
    answer = ide_diagnostics.run_script(ctx.robot_url, SETTINGS_NOTICE_SCRIPT, ctx.run_path / "diagnostics" / "settings.json",
                                        timeout=60, PROJECT=str(ctx.run_path / "ui-project"), PAGE=SETTINGS_PAGE)
    if answer is None:
        return {"error": "robot-server did not answer"}
    texts = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip() for text in answer.get("texts") or []]
    return {**{k: v for k, v in answer.items() if k != "texts"},
            "expired_notice": [text for text in texts if "expired" in text.lower()], "texts": texts[:60]}


def backend_login_seconds(ctx: IdeContext) -> Optional[int]:
    """The login lifetime the running backend container really has (None when it cannot be read)."""
    result = stack.compose(ctx.scenario, ["exec", "-T", "backend", "printenv", "AUTHENTICATION_TOKEN_EXPIRES_IN_SECONDS"],
                           timeout=60)
    text = (result.stdout or "").strip()
    return int(text) if result.returncode == 0 and text.isdigit() else None


def step_fault_login_expiry(ctx: IdeContext) -> Dict[str, Any]:
    _recorded(ctx)
    lifetime = int(ctx.scenario.stack.auth_token_seconds)
    if lifetime > 600:
        raise StepBlocked("needs the stack started with a short login: --set stack.auth_token_seconds=<= 600")
    # Issue 21: an exported E2E_AUTH_TOKEN_SECONDS once never reached the backend, so the login never expired and
    # the step measured something else. The running backend must really have the short login.
    running = backend_login_seconds(ctx)
    if running is None or running > 600:
        raise StepBlocked(f"the running backend's login lasts {running} s, not <= 600 s: restart the stack with "
                          "--set stack.auth_token_seconds=600", details={"backend_login_seconds": running})
    time.sleep(running + 5)
    after_expiry = _activity_after_expiry(ctx)
    waiting = _recorded(ctx)
    # The plugin must have met the expiry (a refused request) before the participant is asked to sign in again
    # (evidence 22, part C): wait for its status bar to say so, and keep what it showed either way.
    seen = _wait_status_bar(ctx, SIGN_IN_AGAIN_HINT, timeout=LOGIN_EXPIRY_NOTICE_SECONDS)
    details: Dict[str, Any] = {"login_seconds": running, "waiting_before_sign_in": len(waiting), "status_bar": seen,
                               "after_expiry": after_expiry, "settings": _settings_notice(ctx)}
    try:
        _sign_in_again(ctx)
    except StepBlocked as error:
        raise StepBlocked(error.message, details={**error.details, **details}, fix_hint=error.fix_hint)
    # Chats open before the new sign-in are stopped by it (evidence 26): the proof the study recovered without a
    # restart is a new chat that is answered.
    details["chat_after_sign_in"] = _chat_after_sign_in(ctx)
    try:
        details.update(_wait_drained(ctx, lambda: _recorded(ctx), timeout=600))
    except StepFailure as error:
        # Issue 26 item 1: telemetry held back during the expiry must arrive; before round 6 it stayed in
        # spool-<enrollment>-quarantine-*. Their paths (never their contents) say where it went.
        raise StepFailure(error.message, details={**error.details, **details, "quarantine_dirs": _quarantine_dirs(ctx)})
    problems = login_expiry_problems(after_expiry, seen, details["chat_after_sign_in"])
    if problems:
        raise StepFailure("; ".join(problems), details=details)
    return details


def step_fault_spool_quota(ctx: IdeContext) -> Dict[str, Any]:
    _require_hop(ctx)
    before = set(_recorded(ctx))
    _require_env(ctx, SPOOL_MAX_BYTES_ENV, "a small spool quota for the sandbox IDE")
    offline = ctx.hop.proxy.add(Rule("offline", path_prefix=BATCHES_PATH))
    managed = acp.entry_identity(ctx.run_path)
    for index in range(20):
        _chat(ctx, managed, _research_entries(ctx)[0], f"Offline chat {index + 1}: say hello.")
        if any(ctx.spool_root().glob("*/spool_quota_exceeded*")):
            break
    over_quota = any(ctx.spool_root().glob("*/spool_quota_exceeded*"))
    if not over_quota:
        raise StepFailure("the spool never reported spool_quota_exceeded")
    deadline = time.monotonic() + 60  # the uploader polls every 5 s: an upload must really have met the outage
    while time.monotonic() < deadline and offline.applied == 0:
        time.sleep(0.5)
    if offline.applied == 0:
        raise StepFailure("no telemetry upload was refused while offline within 60 s")
    if not set(_recorded(ctx)) - before:
        raise StepFailure("the offline chats added no event to the spool journal")  # nothing to compare below
    losses = _proxy_losses(ctx)
    ctx.hop.proxy.clear()
    try:
        drained = _wait_drained_with_drops(ctx, losses["dropped"])
    except StepFailure as error:
        raise StepFailure(error.message, details={**error.details, "proxy_losses": losses})
    return {"quota_indicator": True, **drained}


def _proxy_losses(ctx: IdeContext) -> Dict[str, int]:
    """The proxies' lost events (``dropped``) and how they were lost, read as the plugin reads them (``chain.proxy_status``).

    Each chat's proxy writes its own document under ``<status file>.d/`` (``folded.json`` holds ended
    proxies'); the shared file is their sum at a proxy's start and end only. Per status file: the
    per-proxy documents when there are any, else the shared one. An unreadable document is a failure,
    never a zero.
    """
    totals = {key: 0 for key in ("dropped", *proxy_status.LOSS, "spilled")}
    proxy_status.settle()  # a count of an event just past reaches its document within one publish window
    for status_file in proxy_status.status_files(ctx.home / "system"):
        status = proxy_status.read_status(status_file)
        if status["problems"]:
            raise StepFailure("a proxy status document is unreadable", details={"problems": status["problems"]})
        for key in totals:
            totals[key] += int(status[key] or 0)
    return totals


def _wait_drained_with_drops(ctx: IdeContext, dropped: int, timeout: float = 600) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    result: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        ids = _recorded(ctx)
        quoted = ",".join(f"'{uuid.UUID(item)}'" for item in ids) or "NULL"
        result = evaluate_exactly_once(ids, _stored(ctx, f"event_id IN ({quoted})"), dropped=dropped)
        if result["ok"]:
            return result
        time.sleep(2)
    raise StepFailure("dropped events are not exactly the missing ones", details=result)


IDE_STEPS: Dict[str, Callable[[IdeContext], Dict[str, Any]]] = {
    "parallel_chats": step_parallel_chats,
    "fault_sigkill_upload": step_fault_sigkill_upload,
    "fault_sigkill_compaction": step_fault_sigkill_compaction,
    "fault_capability_expiry": step_fault_capability_expiry,
    "fault_login_expiry": step_fault_login_expiry,
    "fault_spool_quota": step_fault_spool_quota,
}


def _run_once(ctx: IdeContext, name: str) -> Tuple[str, Dict[str, Any], str]:
    status, details, hint = "PASS", {}, ""
    try:
        details = IDE_STEPS[name](ctx) or {}
    except StepBlocked as error:
        status, details, hint = "BLOCKED", {**error.details, "message": error.message}, error.fix_hint
    except StepFailure as error:
        status, details, hint = "FAIL", {**error.details, "message": error.message}, error.fix_hint
    except Exception as error:  # noqa: BLE001 - a crash is a failed step
        status, details = "FAIL", {"error": repr(error)}
    return status, details, hint


def managed_part_ok(details: Any) -> bool:
    """``parallel_chats``: the managed chats were complete, separate and stored once (whatever the step's status)."""
    evaluation = details.get("evaluation") if isinstance(details, dict) else None
    return isinstance(evaluation, dict) and evaluation.get("ok") is True


def run_steps(ctx: IdeContext, names: Sequence[str], repeat: Optional[Dict[str, int]] = None) -> List[StepResult]:
    """Run the named IDE steps in order; every outcome is recorded, none raises.

    ``repeat`` runs a step that many times in a row (issue 10: twenty in a row) and records it once: PASS only
    when every iteration passed; the first FAIL stops the loop and is named in ``first_failure``. A BLOCKED
    iteration stops it too, except for ``parallel_chats`` whose managed part still passed: that loop goes on,
    counting ``managed_passes``, and the step stays BLOCKED (never a pass).
    """
    results: List[StepResult] = []
    for name in names:
        started = time.monotonic()
        times = max(1, int((repeat or {}).get(name, 1)))
        if times == 1:
            status, details, hint = _run_once(ctx, name)
        else:
            iterations: List[Dict[str, Any]] = []
            status, details, hint, first_failure = "PASS", {}, "", None
            for iteration in range(1, times + 1):
                began = time.monotonic()
                outcome, details, hint = _run_once(ctx, name)
                managed = managed_part_ok(details) if name == "parallel_chats" else None
                iterations.append({"iteration": iteration, "status": outcome,
                                   "duration_ms": int((time.monotonic() - began) * 1000),
                                   **({"managed_ok": managed} if managed is not None else {})})
                if outcome == "FAIL" or (outcome == "BLOCKED" and not managed):
                    first_failure = {"iteration": iteration, "status": outcome,
                                     "message": details.get("message") or details.get("error")}
                    status = outcome
                    break
                if outcome == "BLOCKED":
                    status = "BLOCKED"
            details = {**details, "repeat": times, "iterations": iterations, "first_failure": first_failure,
                       **({"managed_passes": sum(1 for item in iterations if item.get("managed_ok"))}
                          if name == "parallel_chats" else {})}
        results.append(StepResult(f"ide:{name}", status, int((time.monotonic() - started) * 1000),
                                  details, hint))
    return results
