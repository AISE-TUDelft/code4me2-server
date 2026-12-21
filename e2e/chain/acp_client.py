"""A minimal ACP host over a child process's stdio (newline-delimited JSON-RPC).

It plays JetBrains AI Assistant's part: ``initialize`` with the client
capabilities AI Assistant is known to advertise (elicitation forms and URLs;
no client file system and no client terminal, so the agent uses its own
tools), ``session/new``, ``session/prompt``, and "Allow once" for every
``session/request_permission``. Any other agent-to-client request is refused
with JSON-RPC -32601 and recorded, so an unexpected host call is visible.
"""
from __future__ import annotations

import json
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

#: AI Assistant 2026.2 advertises elicitation (verified by disassembly,
#: 2026-10-04); file system and terminal support are not known, so none.
CLIENT_CAPABILITIES: Dict[str, Any] = {
    "fs": {"readTextFile": False, "writeTextFile": False},
    "terminal": False,
    "elicitation": {"form": {}, "url": {}},
}
CLIENT_INFO = {"name": "code4me-chain-test", "version": "1"}
PROTOCOL_VERSION = 1


class AcpError(RuntimeError):
    def __init__(self, method: str, error: Any) -> None:
        super().__init__(f"ACP {method} failed: {error}")
        self.method = method
        self.error = error


class AcpClosed(RuntimeError):
    pass


@dataclass
class ToolCallRecord:
    tool_call_id: str
    title: str = ""
    kind: str = ""
    statuses: List[str] = field(default_factory=list)


@dataclass
class PermissionRecord:
    tool_call_id: str
    title: str
    option_id: Optional[str]
    option_kinds: List[str]


def choose_allow_option(options: Any) -> Optional[str]:
    """The option a participant clicking "Allow once" picks (else "allow always")."""
    if not isinstance(options, list):
        return None
    for wanted in ("allow_once", "allow_always"):
        for option in options:
            if isinstance(option, dict) and option.get("kind") == wanted:
                identifier = option.get("optionId", option.get("option_id"))
                if isinstance(identifier, str) and identifier:
                    return identifier
    return None


class AcpConnection:
    """Drives one ACP connection; all reads happen on a background thread."""

    def __init__(self, stdin, stdout, *, on_frame: Optional[Callable[[str, Dict[str, Any]], None]] = None) -> None:
        self._stdin = stdin
        self._stdout = stdout
        self._incoming: "queue.Queue[Any]" = queue.Queue()
        self._responses: Dict[int, Dict[str, Any]] = {}
        self._next_id = 0
        self._write_lock = threading.Lock()
        self._on_frame = on_frame
        self.closed = False
        self.chunks: Dict[str, List[str]] = {}
        self.tool_calls: Dict[str, ToolCallRecord] = {}
        self.permissions: List[PermissionRecord] = []
        self.unexpected_requests: List[str] = []
        self.malformed_lines = 0
        self.methods: List[str] = []
        threading.Thread(target=self._read, name="chain-acp-reader", daemon=True).start()

    # -- transport -----------------------------------------------------------------

    def _read(self) -> None:
        try:
            while True:
                line = self._stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except ValueError:
                    self.malformed_lines += 1
                    continue
                if isinstance(message, dict):
                    self._incoming.put(message)
        except (OSError, ValueError):
            pass
        finally:
            self._incoming.put(AcpClosed("the ACP process closed its stdout"))

    def send(self, payload: Dict[str, Any]) -> None:
        frame = dict({"jsonrpc": "2.0"}, **payload)
        if self._on_frame is not None:
            self._on_frame("host->agent", frame)
        data = (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            self._stdin.write(data)
            self._stdin.flush()

    def close_stdin(self) -> None:
        with self._write_lock:
            try:
                self._stdin.close()
            except OSError:
                pass

    # -- protocol ------------------------------------------------------------------

    def start_request(self, method: str, params: Dict[str, Any]) -> int:
        self._next_id += 1
        self.methods.append(method)
        self.send({"id": self._next_id, "method": method, "params": params})
        return self._next_id

    def wait_response(self, request_id: int, method: str, timeout: float) -> Dict[str, Any]:
        self.pump(lambda: request_id in self._responses, timeout)
        if request_id not in self._responses:
            raise TimeoutError(f"ACP {method} did not finish within {timeout:.0f}s")
        message = self._responses.pop(request_id)
        if "error" in message:
            raise AcpError(method, message["error"])
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def request(self, method: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        return self.wait_response(self.start_request(method, params), method, timeout)

    def pump(self, done: Callable[[], bool], timeout: float) -> bool:
        """Handle incoming frames until ``done()`` or the deadline; True if done."""
        deadline = time.monotonic() + timeout
        while not done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                message = self._incoming.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if isinstance(message, AcpClosed):
                self.closed = True
                if done():
                    return True
                raise message
            self._handle(message)
        return True

    def _handle(self, message: Dict[str, Any]) -> None:
        if self._on_frame is not None:
            self._on_frame("agent->host", message)
        method = message.get("method")
        if isinstance(method, str) and "id" in message:
            self._answer(message["id"], method, message.get("params") or {})
        elif isinstance(method, str):
            if method == "session/update":
                self._record_update(message.get("params") or {})
        elif "id" in message:
            self._responses[message["id"]] = message

    def _answer(self, request_id: Any, method: str, params: Dict[str, Any]) -> None:
        if method == "session/request_permission":
            options = params.get("options")
            tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            option_id = choose_allow_option(options)
            self.permissions.append(PermissionRecord(
                tool_call_id=str(tool_call.get("toolCallId") or ""),
                title=str(tool_call.get("title") or "")[:200],
                option_id=option_id,
                option_kinds=[str(item.get("kind")) for item in options or [] if isinstance(item, dict)],
            ))
            if option_id is None:
                self.send({"id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
            else:
                self.send({"id": request_id, "result": {"outcome": {"outcome": "selected", "optionId": option_id}}})
            return
        self.unexpected_requests.append(method)
        self.send({"id": request_id, "error": {"code": -32601, "message": f"Unsupported host method {method}"}})

    def _record_update(self, params: Dict[str, Any]) -> None:
        session_id = str(params.get("sessionId") or "")
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        kind = update.get("sessionUpdate")
        if kind in ("agent_message_chunk", "agent_message"):
            content = update.get("content")
            blocks = content if isinstance(content, list) else [content]
            for block in blocks:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    self.chunks.setdefault(session_id, []).append(block["text"])
        elif kind in ("tool_call", "tool_call_update"):
            identifier = str(update.get("toolCallId") or "")
            record = self.tool_calls.setdefault(identifier, ToolCallRecord(identifier))
            if update.get("title"):
                record.title = str(update["title"])[:200]
            if update.get("kind"):
                record.kind = str(update["kind"])
            if update.get("status"):
                record.statuses.append(str(update["status"]))

    def answer_text(self, session_id: str) -> str:
        return "".join(self.chunks.get(session_id, []))

    # -- steps ---------------------------------------------------------------------

    def initialize(self, timeout: float) -> Dict[str, Any]:
        return self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": CLIENT_CAPABILITIES,
            "clientInfo": CLIENT_INFO,
        }, timeout)

    def new_session(self, cwd: str, timeout: float) -> str:
        result = self.request("session/new", {"cwd": cwd, "mcpServers": []}, timeout)
        session_id = result.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise AcpError("session/new", "no sessionId in the response")
        return session_id

    def start_prompt(self, session_id: str, text: str) -> int:
        return self.start_request("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": text}],
        })
