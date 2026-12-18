"""Loopback fakes of everything the chain talks to, in the standard library.

Shapes are copied from the real implementations. Source map for reviewers
(server tree at af284d2 plus this branch's working tree, plugin b10544a,
2026-12-09; line numbers drift, the names do not):

* plugin auth bridge (:class:`FakeBridge`), ``code4me2/src/main/kotlin/me/code4me/services/agent/ManagedAuthBridge.kt``:
  routes ``:64-65``; ``/v1/grant`` ``handleGrant`` ``:97`` with its errors
  ``invalid_capability`` ``:101``, ``request_too_large`` ``:108``,
  ``unsupported_protocol`` ``:112``, ``invalid_workspace`` ``:115``,
  ``workspace_not_open`` ``:117``, ``path_format_mismatch`` ``:122``,
  ``launch_id_required`` ``:124``, ``grant_unavailable`` ``:146``, the grant
  answer plus ``backend_url`` ``:141`` (grant from ``prepareManagedAcpGrant`` ``:44``);
  ``/v1/status`` ``:150-152``; capability as Bearer or ``X-Code4Me-Capability``
  ``:156-159``; discovery record ``writeDiscovery`` ``:163-174``
  (``ide_instance``, ``capability``, ``workspaces``); workspace
  normalisation ``normalizeRequestedWorkspace`` ``:205``.
  Agent side, ``src/code4me2_agent/runtime_auth.py``: ``/v1/status`` probe
  ``:704``, ``discover_plugin_bridge`` ``:720`` (record parsing ``:741``),
  ``ManagedBridgeAuthorization`` ``:769`` with the grant request body
  ``:784-787`` (``workspace``, ``path_format``, ``managed_protocol_version``,
  ``launch_id``) posted to ``/v1/grant`` ``:790``.
* managed backend (:class:`FakeBackend`), ``src/backend/routers/acp/__init__.py``:
  ``POST /session/exchange`` ``:480`` (``ExchangeAcpGrantPostResponse``,
  ``src/backend/Responses.py:251``); ``POST /session/validate-or-refresh``
  ``:510`` (``ValidateAcpSessionPostResponse``, ``Responses.py:259``);
  ``GET /agent-config`` ``:547`` with ``managed_protocol_version`` ``:551`` and
  its 426 check ``:742-743`` (``AcpAgentConfigGetResponse``, ``Responses.py:268``);
  ``POST /runs`` ``:1136`` answering ``{task_id, run_id, policy}`` with 201
  ``:1279-1280`` and ``RESEARCH_CONTEXT_MISMATCH`` ``:1201``/``:1217``/``:1231``;
  ``_managed_policy`` ``:910`` (document ``:987-1001``); ``POST /inference``
  ``:1314`` with its 400 guards ``:1322``/``:1324`` and
  ``_enforce_inference_tool_policy`` ``:1482`` (403 ``:1506``). The grant the
  bridge hands out mirrors ``PrepareAcpGrantPostResponse`` (``Responses.py:239``,
  route ``:411``). Memory: ``src/backend/routers/agent/memory.py`` GET ``:80``
  (404 ``:92``), PUT ``:112`` (``message_count`` ``:143``). Ingest:
  ``src/backend/routers/agent/ingest.py`` ``:332`` (201 with
  ``ingested_event_count``/``duplicate_event_ids``/``content_stored`` ``:399-405``).
  Agent-side callers: ``runtime_auth.py`` exchange ``:152``, validate ``:191``,
  agent-config ``:298``, runs ``:419``, inference ``:426``;
  ``acp_runtime.py`` memory ``:808``/``:828``.
* IDE spool (:class:`FakeSpool`),
  ``code4me2/src/main/kotlin/me/code4me/research/spool/ResearchSpoolIpcServer.kt``:
  contract comment ``:85-87``; 401 ``invalid capability`` ``:171``;
  ``unsupported schema_version`` ``:195-197``; per-event ``parseEvent`` ``:279``
  (``CanonicalEvent.fromCanonicalMap``, ``research/telemetry/CanonicalEvent.kt``
  ``:106-142``, with ``EventSource``/``CanonicalFidelity``/``CoverageState``
  ``fromWire`` and ``Provenance.fromCanonicalMap`` in ``CapabilityAndProvenance.kt``)
  answered ``invalid_event``, and ``SpoolEventContext.bind`` ``:58-77`` answered
  ``context_mismatch`` ``:215-226``; ack ``{accepted, duplicate, rejected}``
  ``:233-235``; ``X-Research-Capability``, ``/spool`` and 500 events per request
  ``:330-334``.

The model is a deterministic script (:class:`InferenceScript`): it derives the
next step from the tool results already present in the request, so it is
stateless across retries and identical on every OS.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlparse

if TYPE_CHECKING:
    from pathlib import Path

MANAGED_PROTOCOL_VERSION = "1"
MANAGED_RUNTIME = "code4me2-agent"
HANG_MARKER = "[c4m-chain:hang]"
TOOLS_MARKER = "[c4m-chain:tools]"
MAX_BRIDGE_REQUEST_BYTES = 64 * 1024
#: The hard-kill chat's command timeout. Longer than the Windows hard-kill bound,
#: so only the proxy's Job Object can explain a prompt cleanup there.
HANG_COMMAND_TIMEOUT_SECONDS = 45


def path_format() -> str:
    return "windows" if os.name == "nt" else "posix"


def bridge_workspace(value: str) -> Optional[str]:
    """``normalizeRequestedWorkspace``: real path with forward slashes."""
    try:
        if not value or not os.path.exists(value):
            return None
        return os.path.realpath(value).replace("\\", "/")
    except (OSError, ValueError):
        return None


class _Recorder:
    """Thread-safe request log shared by the fakes (no secrets: values are fake)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.entries: List[Dict[str, Any]] = []

    def add(self, **entry: Any) -> None:
        entry.setdefault("at", round(time.time(), 3))
        with self._lock:
            self.entries.append(entry)

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(entry) for entry in self.entries]


class _Server:
    """A ThreadingHTTPServer on 127.0.0.1 with an ephemeral port."""

    def __init__(self, name: str, handle: Callable[["_Handler"], None]) -> None:
        class Handler(_Handler):
            def dispatch(self) -> None:
                handle(self)

        Handler.owner_name = name
        self.name = name
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name=f"chain-{name}", daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "_Server":
        self.thread.start()
        return self

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "c4m-chain-fake/1"
    owner_name = "fake"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - quiet server
        return

    def dispatch(self) -> None:  # pragma: no cover - replaced per server
        self.send_json(500, {"error": "no handler"})

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self.dispatch()

    def do_PUT(self) -> None:  # noqa: N802
        self.dispatch()

    def do_DELETE(self) -> None:  # noqa: N802
        self.dispatch()

    @property
    def route(self) -> str:
        return urlparse(self.path).path

    @property
    def query(self) -> Dict[str, List[str]]:
        return parse_qs(urlparse(self.path).query)

    def body_bytes(self, limit: int = 8 * 1024 * 1024) -> Optional[bytes]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            return None
        return self.rfile.read(length) if length else b""

    def json_body(self, limit: int = 8 * 1024 * 1024) -> Tuple[Any, Optional[str]]:
        raw = self.body_bytes(limit)
        if raw is None:
            return None, "too_large"
        try:
            return json.loads(raw.decode("utf-8") or "null"), None
        except (UnicodeDecodeError, ValueError):
            return None, "malformed_json"

    def bearer(self) -> Optional[str]:
        value = self.headers.get("Authorization") or ""
        return value[len("Bearer "):] if value.startswith("Bearer ") else None

    def send_json(self, status: int, payload: Any) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


# ---------------------------------------------------------------------------
# Scripted model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScriptStep:
    """One scripted tool call and the predicate its result must satisfy."""

    name: str
    tool: str
    arguments: Dict[str, Any]
    expect: Callable[[Any, str], Tuple[bool, str]]


def _parsed(content: str) -> Any:
    try:
        return json.loads(content)
    except (TypeError, ValueError):
        return None


def _command_output(result: Any) -> Tuple[Optional[int], str]:
    if not isinstance(result, dict):
        return None, ""
    code = result.get("exit_code")
    text = "".join(str(result.get(key) or "") for key in ("stdout", "stderr", "output"))
    return (code if isinstance(code, int) and not isinstance(code, bool) else None), text


def expect_command(token: str, *, ignore_case: bool = False) -> Callable[[Any, str], Tuple[bool, str]]:
    def check(result: Any, raw: str) -> Tuple[bool, str]:
        code, text = _command_output(result)
        found = token.lower() in text.lower() if ignore_case else token in text
        ok = code == 0 and found
        return ok, f"exit_code={code} output={text.strip()[:200]!r}"

    return check


def expect_text(*needles: str) -> Callable[[Any, str], Tuple[bool, str]]:
    def check(result: Any, raw: str) -> Tuple[bool, str]:
        text = json.dumps(result, ensure_ascii=False) if result is not None else raw
        missing = [needle for needle in needles if needle not in text]
        status = result.get("status") if isinstance(result, dict) else None
        failed = status in ("error", "denied", "failed", "rejected", "cancelled", "skipped")
        detail = f"status={status} missing={missing}" if missing or failed else "found " + ", ".join(needles)
        return not missing and not failed, detail

    return check


def expect_success() -> Callable[[Any, str], Tuple[bool, str]]:
    def check(result: Any, raw: str) -> Tuple[bool, str]:
        status = result.get("status") if isinstance(result, dict) else None
        error = result.get("error") if isinstance(result, dict) else None
        ok = isinstance(result, dict) and not error and status not in ("error", "denied", "failed", "rejected", "cancelled", "skipped")
        return ok, f"status={status} error={str(error)[:200] if error else None}"

    return check


@dataclass
class ChainScenario:
    """The workspace facts the tool script reads and writes."""

    token: str
    #: Only the scripted final answer carries this one; the workspace files and
    #: tool arguments carry ``token``, so an echoed tool result cannot pass
    #: ``answer.token``.
    answer_token: str
    read_marker: str
    edit_old: str
    edit_new: str
    created_name: str
    created_content: str
    windows: bool
    shim_name: str = "c4mshim"
    bat_name: str = "tool.bat"

    @classmethod
    def create(cls, *, windows: bool) -> "ChainScenario":
        token = "C4M-CHAIN-" + secrets.token_hex(4).upper()
        return cls(
            token=token,
            answer_token="C4M-ANSWER-" + secrets.token_hex(4).upper(),
            read_marker=f"read-marker {token}",
            edit_old=f"status: pending {token}",
            edit_new=f"status: edited {token}",
            created_name="created-by-agent.txt",
            created_content=f"written by the chain agent {token}\ngrüße ✓ ünïcode\n",
            windows=windows,
        )

    def notes_text(self) -> str:
        return f"Chain test workspace notes\n{self.read_marker}\n{self.edit_old}\n"

    def tool_steps(self) -> List[ScriptStep]:
        steps = [
            ScriptStep("list_files", "list_files", {"path": "."},
                       expect_text("notes.txt", *( [self.bat_name] if self.windows else []))),
            ScriptStep("read_file", "read_file", {"path": "notes.txt"}, expect_text(self.read_marker)),
            ScriptStep("edit_file", "edit_file",
                       {"path": "notes.txt", "edits": [{"old_text": self.edit_old, "new_text": self.edit_new}]},
                       expect_success()),
            ScriptStep("write_file", "write_file", {"path": self.created_name, "content": self.created_content},
                       expect_success()),
            ScriptStep("git_version", "run_command", {"argv": ["git", "--version"], "timeout_seconds": 60},
                       expect_command("git version")),
        ]
        if self.windows:
            steps += [
                ScriptStep("cmd_shim", "run_command", {"argv": [self.shim_name, "alpha"], "timeout_seconds": 60},
                           expect_command("C4M-SHIM-OK alpha")),
                ScriptStep("bat_relative", "run_command", {"argv": [".\\" + self.bat_name, "beta"], "timeout_seconds": 60},
                           expect_command("C4M-BAT-OK beta")),
                # An external program that ships with Windows (Microsoft-signed): unlike the
                # runner's Git, its trust never depends on a third party's cloud reputation.
                ScriptStep("system_command", "run_command", {"argv": ["where", "where"], "timeout_seconds": 60},
                           expect_command("where.exe", ignore_case=True)),
            ]
        return steps

    def hang_steps(self) -> List[ScriptStep]:
        """A command that outlives the chat; its own timeout bounds orphans on POSIX."""
        argv = ["ping", "-n", "600", "127.0.0.1"] if self.windows else ["sleep", "600"]
        return [ScriptStep("long_command", "run_command",
                           {"argv": argv, "timeout_seconds": HANG_COMMAND_TIMEOUT_SECONDS}, expect_success())]

    def final_answer(self) -> str:
        return f"All chain steps are done. {self.answer_token}"


def _user_text(messages: List[Any]) -> str:
    parts: List[str] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(str(block.get("text", "")) for block in content if isinstance(block, dict))
    return "\n".join(parts)


class InferenceScript:
    """Answers managed inference requests with the scenario's tool calls."""

    def __init__(self, scenario: ChainScenario, model: str) -> None:
        self.scenario = scenario
        self.model = model
        self._lock = threading.Lock()
        self.results: Dict[str, Dict[str, Any]] = {}
        self.issued: List[str] = []
        self.requests = 0

    @staticmethod
    def call_id(kind: str, index: int, step: ScriptStep) -> str:
        return f"chain-{kind}-{index + 1}-{step.name}"

    def respond(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        messages = request.get("messages") if isinstance(request.get("messages"), list) else []
        kind = "hang" if HANG_MARKER in _user_text(messages) else "tools"
        steps = self.scenario.hang_steps() if kind == "hang" else self.scenario.tool_steps()
        results = {
            str(message.get("tool_call_id")): str(message.get("content") or "")
            for message in messages
            if isinstance(message, dict) and message.get("role") == "tool"
        }
        with self._lock:
            self.requests += 1
            for index, step in enumerate(steps):
                call_id = self.call_id(kind, index, step)
                if call_id in results:
                    if step.name not in self.results:
                        raw = results[call_id]
                        ok, detail = step.expect(_parsed(raw), raw)
                        self.results[step.name] = {"ok": ok, "detail": detail, "kind": kind}
                    continue
                if "tools" not in request:
                    break
                self.issued.append(call_id)
                return self._completion(tool_call=(call_id, step))
        return self._completion(text=self.scenario.final_answer())

    def _completion(self, *, tool_call: Optional[Tuple[str, ScriptStep]] = None, text: Optional[str] = None) -> Dict[str, Any]:
        if tool_call is not None:
            call_id, step = tool_call
            message: Dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": step.tool, "arguments": json.dumps(step.arguments)},
                }],
            }
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": text}
            finish = "stop"
        return {
            "id": f"chatcmpl-chain-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": self.model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        }


# ---------------------------------------------------------------------------
# Managed backend
# ---------------------------------------------------------------------------

DEFAULT_TOOLS = (
    "read_file", "list_files", "glob_files", "grep_files", "create_file",
    "write_file", "replace_text", "edit_file", "run_command",
)


@dataclass
class BackendConfig:
    enrollment_id: str
    research_session_id: str
    model: str = "c4m-chain-stub-model"
    agent_profile: str = "c4m-chain-profile"
    tools: Tuple[str, ...] = DEFAULT_TOOLS
    approval_policy: str = "per_step"
    max_iterations: int = 20
    max_context_tokens: int = 32_000
    commands_denylist: Tuple[str, ...] = ()
    store_agent_content: bool = False
    project_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def policy(self) -> Dict[str, Any]:
        """``_managed_policy`` for a prompt-less, harness-less arm."""
        return {
            "version": MANAGED_PROTOCOL_VERSION,
            "transport": "managed_backend",
            "agent_profile": self.agent_profile,
            "framework_version": MANAGED_RUNTIME,
            "model": self.model,
            "tools": list(self.tools),
            "approval_policy": self.approval_policy,
            "temperature": None,
            "max_iterations": self.max_iterations,
            "max_context_tokens": self.max_context_tokens,
            "commands_allowlist": [],
            "commands_denylist": list(self.commands_denylist),
            "store_agent_content": self.store_agent_content,
        }

    def agent_config(self, managed: bool) -> Dict[str, Any]:
        """``AcpAgentConfigGetResponse`` (managed: transport + protocol set)."""
        return {
            "message": "ACP agent configuration retrieved successfully.",
            "agent_profile": self.agent_profile,
            "framework_version": MANAGED_RUNTIME,
            "model": self.model,
            "base_url": None,
            "api_key_ref": None,
            "commands_allowlist": [],
            "commands_denylist": list(self.commands_denylist),
            "tools": list(self.tools),
            "max_iterations": self.max_iterations,
            "max_context_tokens": self.max_context_tokens,
            "approval_policy": self.approval_policy,
            "temperature": None,
            "system_prompt": None,
            "command_timeout_seconds": None,
            "harness_options": None,
            "store_agent_content": self.store_agent_content,
            "transport": "managed_backend" if managed else None,
            "managed_protocol_version": MANAGED_PROTOCOL_VERSION if managed else None,
        }


class FakeBackend:
    def __init__(self, config: BackendConfig, script: InferenceScript) -> None:
        self.config = config
        self.script = script
        self.log = _Recorder()
        self._lock = threading.Lock()
        self._grants: Dict[str, Dict[str, str]] = {}
        self._tokens: Dict[str, Dict[str, str]] = {}
        self.memory: Dict[str, Any] = {}
        self.runs: List[Dict[str, Any]] = []
        self.violations: List[str] = []
        self.ingested_batches = 0
        self.server = _Server("backend", self._handle)

    @property
    def base_url(self) -> str:
        return self.server.base_url

    def start(self) -> "FakeBackend":
        self.server.start()
        return self

    def close(self) -> None:
        self.server.close()

    def issue_grant(self, workspace: str, path_format_value: str, launch_id: str) -> Dict[str, Any]:
        """What the plugin's ``prepareManagedAcpGrant`` returns from the server."""
        grant = "grant-" + secrets.token_hex(16)
        with self._lock:
            self._grants[grant] = {"workspace": workspace, "launch_id": launch_id}
        return {
            "message": "ACP agent session prepared successfully.",
            "grant": grant,
            "workspace": workspace,
            "expires_in_seconds": 300,
            "launch_id": launch_id,
            "path_format": path_format_value,
            "managed_protocol_version": MANAGED_PROTOCOL_VERSION,
        }

    def _scope(self, handler: _Handler) -> Optional[Dict[str, str]]:
        token = handler.bearer()
        with self._lock:
            return self._tokens.get(token or "")

    def _handle(self, handler: _Handler) -> None:
        route, method = handler.route, handler.command
        status = 500
        try:
            status = self._route(handler, route, method)
        finally:
            self.log.add(server="backend", method=method, path=route, status=status)

    def _route(self, handler: _Handler, route: str, method: str) -> int:
        if route == "/api/acp/session/exchange" and method == "POST":
            body, _ = handler.json_body()
            grant = body.get("grant") if isinstance(body, dict) else None
            with self._lock:
                issued = self._grants.pop(str(grant), None)  # single use
                if issued is not None:
                    token = "acp-" + secrets.token_hex(16)
                    self._tokens[token] = {"workspace": issued["workspace"], "project_id": self.config.project_id}
            if issued is None:
                handler.send_json(401, {"message": "ACP grant is invalid or expired."})
                return 401
            handler.send_json(200, {
                "message": "ACP grant exchanged successfully.",
                "acp_token": token,
                "project_id": self.config.project_id,
                "workspace": issued["workspace"],
                "expires_in_seconds": 3600,
            })
            return 200
        scope = self._scope(handler)
        if scope is None:
            handler.send_json(401, {"message": "ACP authorization is required."})
            return 401
        if route == "/api/acp/session/validate-or-refresh" and method == "POST":
            handler.json_body()
            handler.send_json(200, {
                "message": "ACP authorization validated successfully.",
                "project_id": scope["project_id"],
                "workspace": scope["workspace"],
                "expires_in_seconds": 3600,
            })
            return 200
        if route == "/api/acp/agent-config" and method == "GET":
            requested = handler.query.get("managed_protocol_version", [None])[0]
            if requested is not None and requested != MANAGED_PROTOCOL_VERSION:
                handler.send_json(426, {"detail": "Unsupported managed protocol"})
                return 426
            handler.send_json(200, self.config.agent_config(requested is not None))
            return 200
        if route == "/api/acp/runs" and method == "POST":
            body, _ = handler.json_body()
            if not isinstance(body, dict) or not str(body.get("run_id") or "") or not str(body.get("session_id") or ""):
                handler.send_json(422, {"detail": "run_id and session_id are required"})
                return 422
            with self._lock:
                self.runs.append({
                    "run_id": body.get("run_id"),
                    "session_id": body.get("session_id"),
                    "enrollment_id": body.get("enrollment_id"),
                    "research_session_id": body.get("research_session_id"),
                })
            if body.get("enrollment_id") is not None and body.get("enrollment_id") != self.config.enrollment_id:
                handler.send_json(409, {"detail": {"code": "RESEARCH_CONTEXT_MISMATCH",
                                                   "message": "the supplied enrollment does not match the active context"}})
                return 409
            if (body.get("research_session_id") is not None
                    and body.get("research_session_id") != self.config.research_session_id):
                handler.send_json(409, {"detail": {"code": "RESEARCH_CONTEXT_MISMATCH",
                                                   "message": "the supplied research session is not the active context"}})
                return 409
            handler.send_json(201, {"task_id": str(uuid.uuid4()), "run_id": body["run_id"], "policy": self.config.policy()})
            return 201
        if route == "/api/acp/inference" and method == "POST":
            body, _ = handler.json_body()
            request = body.get("request") if isinstance(body, dict) else None
            if not isinstance(request, dict):
                handler.send_json(422, {"detail": "request must be an object"})
                return 422
            if request.get("stream"):
                handler.send_json(400, {"detail": "Managed protocol v1 requires non-streaming inference"})
                return 400
            if "input" in request or not isinstance(request.get("messages"), list):
                handler.send_json(400, {"detail": "Managed protocol v1 requires a Chat Completions request"})
                return 400
            for definition in request.get("tools") or []:
                function = definition.get("function") if isinstance(definition, dict) else None
                name = function.get("name") if isinstance(function, dict) else None
                if name not in self.config.tools:
                    with self._lock:
                        self.violations.append(str(name))
                    handler.send_json(403, {"detail": f"Tool {name!r} is not enabled by the managed run policy"})
                    return 403
            handler.send_json(200, self.script.respond(request))
            return 200
        if route.startswith("/api/agent/memory/"):
            session_id = route[len("/api/agent/memory/"):]
            if method == "GET":
                with self._lock:
                    stored = self.memory.get(session_id)
                if stored is None:
                    handler.send_json(404, {"detail": "Agent memory not found."})
                    return 404
                handler.send_json(200, {"session_id": session_id, "messages": stored})
                return 200
            if method == "PUT":
                body, _ = handler.json_body()
                messages = body.get("messages") if isinstance(body, dict) else None
                if not isinstance(messages, list):
                    handler.send_json(422, {"detail": "messages must be a list"})
                    return 422
                with self._lock:
                    self.memory[session_id] = messages
                handler.send_json(200, {"session_id": session_id, "messages": messages,
                                        "message_count": len(messages)})
                return 200
        if route == "/api/agent/events/ingest" and method == "POST":
            body, _ = handler.json_body()
            run = body.get("run") if isinstance(body, dict) else None
            events = body.get("events") if isinstance(body, dict) else None
            with self._lock:
                self.ingested_batches += 1
            handler.send_json(201, {
                "run_id": run.get("run_id") if isinstance(run, dict) else None,
                "task_id": str(uuid.uuid4()),
                "ingested_event_count": len(events) if isinstance(events, list) else 0,
                "duplicate_event_ids": [],
                "content_stored": False,
            })
            return 201
        handler.send_json(404, {"detail": "Not Found"})
        return 404


# ---------------------------------------------------------------------------
# Plugin auth bridge
# ---------------------------------------------------------------------------


class FakeBridge:
    """``ManagedAuthBridge``: a discovery record plus /v1/status and /v1/grant."""

    def __init__(self, backend: FakeBackend, workspace: Path, discovery_dir: Path) -> None:
        self.backend = backend
        self.capability = secrets.token_urlsafe(32)
        self.ide_instance = str(uuid.uuid4())
        self.discovery_dir = discovery_dir
        canonical = bridge_workspace(str(workspace))
        if canonical is None:
            raise ValueError(f"workspace does not exist: {workspace}")
        self.workspace = canonical
        self.log = _Recorder()
        self.grants_issued = 0
        self.server = _Server("bridge", self._handle)

    @property
    def base_url(self) -> str:
        return self.server.base_url

    @property
    def record_path(self) -> Path:
        return self.discovery_dir / f"{self.ide_instance}.json"

    def start(self) -> "FakeBridge":
        self.server.start()
        self.write_record()
        return self

    def close(self) -> None:
        self.server.close()
        try:
            self.record_path.unlink()
        except OSError:
            pass

    def record(self) -> Dict[str, Any]:
        return {
            "protocol_version": "1",
            "ide_instance": self.ide_instance,
            "base_url": self.base_url,
            "capability": self.capability,
            "workspaces": [{"workspace": self.workspace, "path_format": path_format()}],
        }

    def write_record(self) -> None:
        """Owner-only, like ``writeDiscovery`` (the agent ignores group-readable records)."""
        self.discovery_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self.discovery_dir, 0o700)
        temporary = self.discovery_dir / f".bridge-{secrets.token_hex(4)}.tmp"
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(self.record()))
        os.replace(temporary, self.record_path)

    def _authorized(self, handler: _Handler) -> bool:
        supplied = handler.bearer() or handler.headers.get("X-Code4Me-Capability")
        return bool(supplied) and secrets.compare_digest(supplied, self.capability)

    def _handle(self, handler: _Handler) -> None:
        route, method = handler.route, handler.command
        status = 500
        try:
            status = self._route(handler, route, method)
        finally:
            self.log.add(server="bridge", method=method, path=route, status=status)

    def _route(self, handler: _Handler, route: str, method: str) -> int:
        if route == "/v1/status":
            if method != "GET":
                handler.send_json(405, {"error": "method_not_allowed"})
                return 405
            if not self._authorized(handler):
                handler.send_json(401, {"error": "invalid_capability"})
                return 401
            handler.send_json(200, {"status": "ok", "protocol_version": "1"})
            return 200
        if route == "/v1/grant":
            if method != "POST":
                handler.send_json(405, {"error": "method_not_allowed"})
                return 405
            if not self._authorized(handler):
                handler.send_json(401, {"error": "invalid_capability"})
                return 401
            body, error = handler.json_body(MAX_BRIDGE_REQUEST_BYTES)
            if error == "too_large":
                handler.send_json(413, {"error": "request_too_large"})
                return 413
            if not isinstance(body, dict):
                handler.send_json(502, {"error": "grant_unavailable"})
                return 502
            if str(body.get("managed_protocol_version")) != "1":
                handler.send_json(400, {"error": "unsupported_protocol"})
                return 400
            requested = bridge_workspace(str(body.get("workspace") or ""))
            if requested is None:
                handler.send_json(400, {"error": "invalid_workspace"})
                return 400
            if requested != self.workspace:
                handler.send_json(403, {"error": "workspace_not_open"})
                return 403
            if str(body.get("path_format") or "") != path_format():
                handler.send_json(400, {"error": "path_format_mismatch"})
                return 400
            launch_id = str(body.get("launch_id") or "").strip()
            if not launch_id:
                handler.send_json(400, {"error": "launch_id_required"})
                return 400
            result = self.backend.issue_grant(requested, path_format(), launch_id)
            result["backend_url"] = self.backend.base_url
            self.grants_issued += 1
            handler.send_json(200, result)
            return 200
        handler.send_json(404, {"error": "not_found"})
        return 404


# ---------------------------------------------------------------------------
# IDE spool
# ---------------------------------------------------------------------------


#: ``EventSource``, ``CanonicalFidelity`` and ``CoverageState`` wire values (``fromWire``).
EVENT_SOURCES = ("acp", "ide", "legacy")
FIDELITIES = ("exact", "normalized", "inferred")
COVERAGE_STATES = ("AVAILABLE", "UNAVAILABLE", "UNKNOWN", "PARTIAL", "NEEDS_REVIEW")


def _non_blank(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _number(value: Any) -> bool:
    """Kotlin's ``as? Number``: a JSON number, never a boolean or a string."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def canonical_event_problem(raw: Any) -> Optional[str]:
    """Why ``CanonicalEvent.fromCanonicalMap`` (and its ``init``) would refuse ``raw``, or None.

    The cheap part of the real parser: the required keys and their types, the
    enumerations it parses with ``fromWire``, and the ``init`` checks. Optional
    sub-objects other than provenance and coverage are not re-validated.
    """
    if not isinstance(raw, dict):
        return "not an object"
    for key in ("event_id", "event_type", "emitter_id"):
        if not _non_blank(raw.get(key)):
            return f"{key} missing or blank"
    if not isinstance(raw.get("occurred_at"), str):
        return "occurred_at missing"
    if str(raw.get("source") or "").strip().lower() not in EVENT_SOURCES:
        return f"unknown source {raw.get('source')!r}"
    sequence = raw.get("emitter_sequence")
    if not _number(sequence) or int(sequence) < 1:
        return f"emitter_sequence {sequence!r} is not a number >= 1"
    provenance = raw.get("provenance")
    if not isinstance(provenance, dict):
        return "provenance missing"
    if str(provenance.get("source") or "").strip().lower() not in EVENT_SOURCES:
        return f"unknown provenance source {provenance.get('source')!r}"
    if str(provenance.get("fidelity") or "").strip().lower() not in FIDELITIES:
        return f"unknown provenance fidelity {provenance.get('fidelity')!r}"
    if not isinstance(provenance.get("normalizer_version"), str):
        return "provenance.normalizer_version missing"
    coverage = raw.get("coverage")
    if isinstance(coverage, dict) and str(coverage.get("state") or "").strip().upper() not in COVERAGE_STATES:
        return f"unknown coverage state {coverage.get('state')!r}"
    return None


@dataclass(frozen=True)
class SpoolContext:
    """``SpoolEventContext``: the activation the spool binds events to (``None``: not checked)."""

    study_id: Optional[str] = None
    enrollment_id: Optional[str] = None
    research_session_id: Optional[str] = None
    agent_run_id: Optional[str] = None

    def mismatch(self, raw: Dict[str, Any]) -> Optional[str]:
        """``bind``: a value the event carries must equal the activation's."""
        for key in ("study_id", "enrollment_id", "research_session_id", "agent_run_id"):
            expected, carried = getattr(self, key), raw.get(key)
            if expected is not None and carried is not None and carried != expected:
                return f"{key} {carried!r} is not this activation's"
        return None


class FakeSpool:
    """``ResearchSpoolIpcServer``: capability-checked ``POST /spool`` with acks.

    Each event is parsed as the IDE spool parses it (:func:`canonical_event_problem`)
    and bound to ``context`` (:class:`SpoolContext`); a refused event is answered
    in ``rejected`` (``invalid_event`` or ``context_mismatch``), never stored, and
    the proxy then counts it as dropped.
    """

    SCHEMA_VERSION = "1"
    CAPABILITY_HEADER = "X-Research-Capability"
    MAX_EVENTS_PER_REQUEST = 500

    def __init__(self, capability: Optional[str] = None, context: Optional[SpoolContext] = None) -> None:
        self.capability = capability or uuid.uuid4().hex
        self.context = context or SpoolContext()
        self.log = _Recorder()
        self._lock = threading.Lock()
        self.events: List[Dict[str, Any]] = []
        self.rejected: List[Dict[str, Any]] = []
        self._seen: set = set()
        self.unauthorized = 0
        self.requests = 0
        self.server = _Server("spool", self._handle)

    @property
    def endpoint(self) -> str:
        return self.server.base_url + "/spool"

    def start(self) -> "FakeSpool":
        self.server.start()
        return self

    def close(self) -> None:
        self.server.close()

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(event) for event in self.events]

    def rejections(self) -> List[Dict[str, Any]]:
        """Every event refused so far: ``{event_id, event_type, reason, detail}``."""
        with self._lock:
            return [dict(item) for item in self.rejected]

    def _handle(self, handler: _Handler) -> None:
        route, method = handler.route, handler.command
        status = 500
        try:
            status = self._route(handler, route, method)
        finally:
            self.log.add(server="spool", method=method, path=route, status=status)

    def _route(self, handler: _Handler, route: str, method: str) -> int:
        with self._lock:
            self.requests += 1
        if route != "/spool":
            handler.send_json(404, {"error": "not found"})
            return 404
        if method != "POST":
            handler.send_json(405, {"error": "method not allowed"})
            return 405
        supplied = handler.headers.get(self.CAPABILITY_HEADER) or ""
        if not supplied or not secrets.compare_digest(supplied, self.capability):
            with self._lock:
                self.unauthorized += 1
            handler.send_json(401, {"error": "invalid capability"})
            return 401
        body, error = handler.json_body(2_000_000)
        if error == "too_large":
            handler.send_json(413, {"error": "body too large"})
            return 413
        if not isinstance(body, dict):
            handler.send_json(400, {"error": "body must be a json object"})
            return 400
        if body.get("schema_version") != self.SCHEMA_VERSION:
            handler.send_json(400, {"error": "unsupported schema_version"})
            return 400
        raw_events = body.get("events")
        if not isinstance(raw_events, list):
            handler.send_json(400, {"error": "events must be a list"})
            return 400
        if len(raw_events) > self.MAX_EVENTS_PER_REQUEST:
            handler.send_json(413, {"error": "too many events"})
            return 413
        accepted: List[str] = []
        duplicate: List[str] = []
        rejected: List[Dict[str, Any]] = []
        received = time.monotonic()
        with self._lock:
            for raw in raw_events:
                event_id = raw.get("event_id") if isinstance(raw, dict) else None
                problem = canonical_event_problem(raw)
                reason = "invalid_event"
                if problem is None:
                    problem, reason = self.context.mismatch(raw), "context_mismatch"
                if problem is not None:
                    rejected.append({"event_id": event_id if isinstance(event_id, str) else None, "reason": reason})
                    self.rejected.append({"event_id": event_id, "reason": reason, "detail": problem,
                                          "event_type": raw.get("event_type") if isinstance(raw, dict) else None})
                    continue
                if event_id in self._seen:
                    duplicate.append(event_id)
                    continue
                self._seen.add(event_id)
                accepted.append(event_id)
                payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
                self.events.append({
                    "event_id": event_id,
                    "event_type": raw["event_type"],
                    "source": raw.get("source"),
                    "emitter_id": raw.get("emitter_id"),
                    "agent_run_id": raw.get("agent_run_id"),
                    "end_reason": payload.get("end_reason"),
                    "received": received,
                })
        handler.send_json(200, {"accepted": accepted, "duplicate": duplicate, "rejected": rejected})
        return 200
