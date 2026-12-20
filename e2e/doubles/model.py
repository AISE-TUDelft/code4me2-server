"""The scripted OpenAI-compatible model the readiness gate runs against.

One standard-library server for every model call the gate makes: Chat
Completions (JSON and SSE), the Responses API (JSON and SSE), a model list and
an OpenRouter-like key document. What it answers comes from a scenario
(:mod:`doubles.scenario`): the request names one with ``[c4m-scenario:<id>]`` in
a user message, otherwise the double's default is served. With no scenario at
all it answers like the two fakes it replaces (``StubProvider`` for Chat
Completions, ``AgentProvider`` for Responses).

The server only listens. Receipts are metadata (route, counts, scenario, step,
what was served); never a request body, prompt, tool result, Authorization
value or cookie. The only state besides receipts is the fault-attempt counter
per (conversation, step); where the conversation stands is read from each
request, so a retried request gets the same answer on every OS.
"""
from __future__ import annotations

import json
import os
import socketserver
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from doubles import fixtures
from doubles.scenario import BUILTIN, RequestView, Scenario, Step, absolute_reset, builtin

__all__ = ["CHAT_ROUTES", "DEFAULT_MODEL", "KEY_ROUTE", "MODELS_ROUTE", "ModelDouble", "OPTIONAL_ROUTES",
           "RESPONSES_ROUTES"]

CHAT_ROUTES = ("/v1/chat/completions", "/api/research/inference/v1/chat/completions")
RESPONSES_ROUTES = ("/v1/responses", "/responses")
MODELS_ROUTE = "/v1/models"
KEY_ROUTE = "/v1/key"
#: Routes a double can leave unserved (``unserved=``); chat routes are set with ``chat_routes=``.
OPTIONAL_ROUTES = (MODELS_ROUTE, KEY_ROUTE, *RESPONSES_ROUTES)
DEFAULT_MODEL = "e2e-stub-model"
#: ``(prompt, completion)`` tokens when a step sets no usage: the values the
#: replaced fakes reported (StubProvider for chat, AgentProvider for Responses).
DEFAULT_USAGE = {"chat": (3, 4), "responses": (1, 1)}
KEY_FIELDS = ("label", "usage", "limit", "limit_remaining", "is_free_tier", "rate_limit")
INVALID_KEY_FIXTURE = "provider/openrouter-401-invalid-key"
MALFORMED_BODIES: Mapping[str, Tuple[str, bytes]] = {
    "truncated_json": ("application/json",
                       b'{"id":"chatcmpl-e2e","object":"chat.completion","created":0,"choices":[{"index":0,'
                       b'"message":{"role":"assistant","content":"The answer is'),
    "empty_body": ("application/json", b""),
    "html": ("text/html; charset=utf-8",
             b"<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head>"
             b"<body><h1>502 Bad Gateway</h1></body></html>"),
}
_SKIPPED_FIXTURE_HEADERS = frozenset({"content-length", "connection", "transfer-encoding", "content-type"})


def reset_header(fixture: fixtures.Fixture, reset_in_seconds: int, now: float) -> str:
    """The fixture's ``X-RateLimit-Reset`` moved to ``now + reset_in_seconds``, in the fixture's own epoch unit."""
    unit = absolute_reset(fixture)
    if unit is None:
        raise ValueError(f"{fixture.id} has no absolute X-RateLimit-Reset to move")
    moment = now + reset_in_seconds
    return str(int(moment * 1000)) if unit == "ms" else str(int(moment))


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second socket bind a port that is already
    # listening, so a busy port would be shared instead of refused.
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        # HTTPServer.server_bind also resolves the host name (socket.getfqdn), a
        # lookup that can leave the machine and stall for seconds; nothing reads it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), int(self.server_address[1])


@dataclass
class _Reply:
    status: int
    body: bytes = b""
    content_type: str = "application/json"
    headers: Tuple[Tuple[str, str], ...] = ()
    frames: Optional[List[bytes]] = None  # an SSE stream, written frame by frame
    delay: float = 0.0


def _json(status: int, payload: Any) -> _Reply:
    return _Reply(status, json.dumps(payload, separators=(",", ":")).encode("utf-8"))


def _error(status: int, code: str, message: str) -> _Reply:
    return _json(status, {"error": {"message": message, "type": "invalid_request_error", "code": code}})


def _sse(payload: Any, event: Optional[str] = None) -> bytes:
    data = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    return (f"event: {event}\n" if event else "").encode("utf-8") + f"data: {data}\n\n".encode("utf-8")


def _halves(text: str) -> List[str]:
    """Arguments split in two deltas, so a client that keeps only the first fails."""
    middle = len(text) // 2
    return [part for part in (text[:middle], text[middle:]) if part] or [""]


class ModelDouble:
    """A deterministic, loopback, OpenAI-compatible model driven by scenarios.

    ``token`` and ``answer`` shape the built-in default scenario: Chat
    Completions answer ``answer`` (default ``Stub answer: <token>``), Responses
    answer ``token``. ``expected_bearer`` lets a receipt say whether the
    ``Authorization`` header matched (the value is never stored); only
    ``GET /v1/key`` refuses a mismatch, the way a provider's key check does.

    Three options exist so the fakes this double replaced keep their exact
    behaviour as thin wrappers (issue 04); their defaults change nothing.
    ``unserved`` names routes of :data:`OPTIONAL_ROUTES` that answer 404 without
    a receipt, as on a provider that has no such route. ``chat_refusal`` is a
    provider fixture (``provider/<id>``) every chat-route request is answered
    with before any scenario is read; Responses requests are unaffected.
    ``default_usage`` replaces the ``(prompt, completion)`` tokens of a step that
    sets none, per API (``chat``, ``responses``).
    """

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        scenarios: Iterable[Scenario] = (),
        default: Optional[str] = None,
        chat_routes: Optional[Sequence[str]] = None,
        models: Sequence[str] = (DEFAULT_MODEL,),
        expected_bearer: Optional[str] = None,
        key: Optional[Mapping[str, Any]] = None,
        answer: Optional[str] = None,
        unserved: Iterable[str] = (),
        chat_refusal: Optional[str] = None,
        default_usage: Optional[Mapping[str, Sequence[int]]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.token = token or f"E2E_MODEL_ANSWER_{uuid.uuid4().hex}"
        #: Wall clock for a fault's ``reset_in_seconds`` (tests pass a fixed one).
        self._clock = clock
        self.chat_routes = tuple(chat_routes or CHAT_ROUTES)
        self.expected_bearer = expected_bearer
        self.requests: List[Dict[str, Any]] = []
        self.port: Optional[int] = None
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._server: Optional[_Server] = None
        self._thread: Optional[threading.Thread] = None
        self._scenarios: Dict[str, Scenario] = {BUILTIN: builtin(answer or f"Stub answer: {self.token}")}
        self._attempts: Dict[Tuple[str, str], int] = {}
        self._results: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._issued: List[str] = []
        self._models: Tuple[str, ...] = ()
        self._default = BUILTIN
        self._key: Dict[str, Any] = {"label": "e2e-model-double", "usage": 0.0, "limit": None,
                                     "limit_remaining": None, "is_free_tier": False,
                                     "rate_limit": {"requests": 20, "interval": "10s"}}
        for scenario in scenarios:
            self.add(scenario)
        self.use(default)
        self.set_models(models)
        self.set_key(**dict(key or {}))
        self._unserved = frozenset(unserved)
        stray = sorted(self._unserved - set(OPTIONAL_ROUTES))
        if stray:
            raise ValueError(f"unserved route(s) {', '.join(stray)}; only {', '.join(OPTIONAL_ROUTES)} can be left out "
                             "(chat routes are chosen with chat_routes)")
        self._chat_refusal = (chat_refusal, fixtures.get(chat_refusal)) if chat_refusal is not None else None
        self._default_usage: Dict[str, Tuple[int, int]] = dict(DEFAULT_USAGE)
        for api, tokens in dict(default_usage or {}).items():
            pair = tuple(tokens)
            if api not in DEFAULT_USAGE or len(pair) != 2 or not all(type(item) is int and item >= 0 for item in pair):
                raise ValueError(f"default_usage maps {' or '.join(DEFAULT_USAGE)} to (prompt_tokens, "
                                 f"completion_tokens) as non-negative integers, got {api!r}: {tokens!r}")
            self._default_usage[api] = (pair[0], pair[1])

    # -- configuration ------------------------------------------------------

    def add(self, scenario: Scenario) -> None:
        with self._lock:
            if scenario.id in self._scenarios:
                raise ValueError(f"scenario {scenario.id!r} is already registered")
            self._scenarios[scenario.id] = scenario

    def use(self, scenario_id: Optional[str]) -> None:
        """Serve ``scenario_id`` to requests without a marker (None: the built-in one)."""
        chosen = scenario_id or BUILTIN
        with self._lock:
            if chosen not in self._scenarios:
                raise KeyError(f"unknown scenario {chosen!r}; registered: {', '.join(sorted(self._scenarios))}")
            self._default = chosen

    @property
    def scenarios(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._scenarios))

    def reset(self) -> None:
        """Forget fault attempts, so every faulted step fails again from attempt 1."""
        with self._lock:
            self._attempts.clear()

    def set_models(self, model_ids: Sequence[str]) -> None:
        """The ids ``GET /v1/models`` lists; the first also names an answer when a request names none."""
        model_ids = (model_ids,) if isinstance(model_ids, str) else model_ids
        with self._lock:
            self._models = tuple(str(model) for model in model_ids)

    def set_key(self, **values: Any) -> None:
        """Change fields of the ``GET /v1/key`` document (OpenRouter's ``data`` object)."""
        unknown = sorted(set(values) - set(KEY_FIELDS))
        if unknown:
            raise ValueError(f"unknown key field(s) {', '.join(unknown)}; known: {', '.join(KEY_FIELDS)}")
        with self._lock:
            self._key.update(values)

    # -- lifecycle ----------------------------------------------------------

    def start(self, port: int = 0, host: str = "127.0.0.1") -> int:
        """Listen and return the port. ``host`` other than loopback only for a Docker bridge."""
        if self._server is not None:
            return int(self.port or 0)
        server = _Server((host, port), _make_handler(self))
        self._stopping.clear()
        self._server = server
        self.port = int(server.server_address[1])
        # A short poll keeps stop() at tens of milliseconds instead of half a second per double.
        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                                        name="c4m-model-double", daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        """Close the socket and join the thread (Windows rebinding needs both); repeatable."""
        server, thread = self._server, self._thread
        self._server = self._thread = None
        self._stopping.set()
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def __enter__(self) -> "ModelDouble":
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        if self.port is None:
            raise RuntimeError("ModelDouble has not been started")
        return f"http://127.0.0.1:{self.port}"

    # -- receipts -----------------------------------------------------------

    def request_count(self) -> int:
        with self._lock:
            return len(self.requests)

    def add_receipt(self, entry: Mapping[str, Any]) -> Dict[str, Any]:
        """Append a caller's own receipt with the next receipt number and return a copy.

        For the wrappers' manual ``record`` (issue 04). The caller keeps it to
        metadata; keys the double reads (``scenario``, ``step``, ``served``,
        ``attempt``) default to None.
        """
        with self._lock:
            item = {"scenario": None, "step": None, "served": None, "attempt": None, **dict(entry),
                    "receipt": len(self.requests) + 1}
            self.requests.append(item)
            return dict(item)

    def requests_since(self, receipt: int) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self.requests if item["receipt"] > int(receipt)]

    @property
    def results(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """``{scenario id: {call id: {"ok", "detail", "step"}}}``; the first verdict per call stands."""
        with self._lock:
            return {scenario: {call: dict(verdict) for call, verdict in calls.items()}
                    for scenario, calls in self._results.items()}

    @property
    def issued(self) -> List[str]:
        """Call ids in the order they were sent (a re-served step appears again)."""
        with self._lock:
            return list(self._issued)

    @property
    def served(self) -> List[Dict[str, Any]]:
        """What each model request got, in order: scenario, step, served, attempt."""
        with self._lock:
            return [{key: item[key] for key in ("receipt", "scenario", "step", "served", "attempt")}
                    for item in self.requests if item["scenario"] is not None]

    # -- answering ----------------------------------------------------------

    def handle(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> _Reply:
        """The reply to one HTTP request (the handler only writes it)."""
        route = urlsplit(path).path
        if method == "GET" and route == "/health":
            return _json(200, {"status": "ok", "token": self.token})
        if route in self._unserved:
            return _json(404, {"error": {"message": f"unsupported route {method} {route}",
                                         "type": "invalid_request_error", "code": "not_found"}})
        if method == "GET" and route == MODELS_ROUTE:
            self._record(self._base(route, method, headers), served="models")
            with self._lock:
                data = [{"id": model, "object": "model", "created": 0, "owned_by": "code4me-e2e"} for model in self._models]
            return _json(200, {"object": "list", "data": data})
        if method == "GET" and route == KEY_ROUTE:
            base = self._base(route, method, headers)
            if base.get("bearer_matches") is False:
                self._record(base, served="error:invalid_key")
                return self._fixture(fixtures.get(INVALID_KEY_FIXTURE))
            self._record(base, served="key")
            with self._lock:
                return _json(200, {"data": json.loads(json.dumps(self._key))})
        if method == "POST" and (route in self.chat_routes or route in RESPONSES_ROUTES):
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, ValueError):
                return _error(400, "invalid_json", "the request body is not JSON")
            if not isinstance(payload, dict):
                return _error(400, "invalid_request", "the request body must be a JSON object")
            api = "chat" if route in self.chat_routes else "responses"
            return self._model_call(api, route, payload, headers)
        return _json(404, {"error": {"message": f"unsupported route {method} {route}",
                                     "type": "invalid_request_error", "code": "not_found"}})

    def _base(self, route: str, method: str, headers: Mapping[str, str],
              payload: Optional[Mapping[str, Any]] = None, view: Optional[RequestView] = None) -> Dict[str, Any]:
        authorization = headers.get("Authorization") or ""
        bearer = authorization[len("Bearer "):] if authorization.startswith("Bearer ") else ""
        model = payload.get("model") if payload is not None else None
        tools = payload.get("tools") if payload is not None else None
        base: Dict[str, Any] = {
            "route": route, "method": method,
            "model": str(model)[:200] if model is not None else None,
            "stream": bool(payload.get("stream")) if payload is not None else False,
            "message_count": view.message_count if view is not None else 0,
            "tool_result_count": len(view.tool_results) if view is not None else 0,
            "tools_count": len(tools) if isinstance(tools, list) else 0,
            "user_agent": (headers.get("User-Agent") or "")[:200],
            "bearer_present": bool(bearer.strip()),
        }
        if self.expected_bearer is not None:
            base["bearer_matches"] = bearer == self.expected_bearer
        return base

    def _record(self, base: Dict[str, Any], *, served: str, scenario: Optional[str] = None,
                step: Optional[str] = None, attempt: Optional[int] = None) -> None:
        with self._lock:
            self._record_locked(base, served=served, scenario=scenario, step=step, attempt=attempt)

    def _record_locked(self, base: Dict[str, Any], *, served: str, scenario: Optional[str],
                       step: Optional[str], attempt: Optional[int]) -> None:
        self.requests.append({"receipt": len(self.requests) + 1, **base, "scenario": scenario, "step": step,
                              "served": served, "attempt": attempt})

    def _model_call(self, api: str, route: str, payload: Mapping[str, Any], headers: Mapping[str, str]) -> _Reply:
        view = RequestView.from_chat(payload) if api == "chat" else RequestView.from_responses(payload)
        base = self._base(route, "POST", headers, payload, view)
        if api == "chat" and self._chat_refusal is not None:
            reference, refusal = self._chat_refusal
            self._record(base, served=f"fault:{reference}")
            return self._fixture(refusal)
        with self._lock:
            scenario_id = view.marker()
            scenario_id = self._default if scenario_id is None else scenario_id
            scenario = self._scenarios.get(scenario_id)
            if scenario is None:
                self._record_locked(base, served="error:unknown_scenario", scenario=scenario_id, step=None, attempt=None)
                known = ", ".join(sorted(self._scenarios))
                return _error(400, "unknown_scenario", f"unknown scenario {scenario_id!r}; registered: {known}")
            for call_id, verdict in scenario.judge(view).items():
                self._results.setdefault(scenario.id, {}).setdefault(call_id, verdict)
            step = scenario.next_step(view)
            key = (view.conversation(scenario.id), step.id)
            attempt = self._attempts[key] = self._attempts.get(key, 0) + 1
            fault = next((item for item in step.faults if item.applies(attempt)), None)
            if fault is None and step.calls:
                self._issued.extend(call.id for call in step.calls)
            served = fault.label if fault is not None else step.kind
            self._record_locked(base, served=served, scenario=scenario.id, step=step.id, attempt=attempt)
            number = len(self.requests)
        if fault is not None and fault.fixture is not None:
            reply = self._fixture(fault.fixture, fault.reset_in_seconds, self._clock)
        elif fault is not None:
            content_type, body = MALFORMED_BODIES[str(fault.malformed)]
            reply = _Reply(200, body, content_type)
        else:
            model = str(payload.get("model") or (self._models[0] if self._models else DEFAULT_MODEL))
            text = self.token if (scenario.id == BUILTIN and api == "responses") else step.text
            reply = self._answer(api, step, text, model, number, payload)
        reply.delay = step.delay_seconds
        return reply

    @staticmethod
    def _fixture(fixture: fixtures.Fixture, reset_in_seconds: Optional[int] = None,
                 clock: Callable[[], float] = time.time) -> _Reply:
        headers = tuple((name, value) for name, value in fixture.headers
                        if name.lower() not in _SKIPPED_FIXTURE_HEADERS)
        if reset_in_seconds is not None:
            headers = tuple((name, reset_header(fixture, reset_in_seconds, clock()) if name.lower() == "x-ratelimit-reset"
                             else value) for name, value in headers)
        return _Reply(fixture.status, fixture.body, fixture.header("Content-Type") or "application/json", headers)

    def _answer(self, api: str, step: Step, text: Optional[str], model: str, number: int,
                payload: Mapping[str, Any]) -> _Reply:
        prompt, completion = step.usage or self._default_usage[api]
        stream = bool(payload.get("stream"))
        if api == "chat":
            body = _chat_body(step, text, model, number, prompt, completion)
            if not stream:
                return _json(200, body)
            options = payload.get("stream_options")
            include_usage = isinstance(options, dict) and bool(options.get("include_usage"))
            return _Reply(200, frames=_chat_frames(body, include_usage))
        body = _responses_body(step, text, model, number, prompt, completion)
        return _json(200, body) if not stream else _Reply(200, frames=_responses_frames(body))

    def _wait(self, seconds: float) -> None:
        """Sleep for a step's delay; returns early when the double stops."""
        self._stopping.wait(seconds)


# ---------------------------------------------------------------------------
# Wire formats
# ---------------------------------------------------------------------------


def _chat_body(step: Step, text: Optional[str], model: str, number: int, prompt: int, completion: int) -> Dict[str, Any]:
    message: Dict[str, Any] = {"role": "assistant", "content": step.content if step.calls else text}
    if step.calls:
        message["tool_calls"] = [{"id": call.id, "type": "function",
                                  "function": {"name": call.name, "arguments": call.arguments}} for call in step.calls]
    if step.reasoning is not None:
        message["reasoning"] = message["reasoning_content"] = step.reasoning
    return {
        "id": f"chatcmpl-e2e-{number}", "object": "chat.completion", "created": 0, "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": step.finish_reason or ("tool_calls" if step.calls else "stop")}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion},
    }


def _chat_frames(body: Mapping[str, Any], include_usage: bool) -> List[bytes]:
    envelope = {key: body[key] for key in ("id", "created", "model")}
    envelope["object"] = "chat.completion.chunk"
    choice = body["choices"][0]
    message = choice["message"]

    def chunk(delta: Dict[str, Any], finish: Optional[str] = None) -> bytes:
        return _sse({**envelope, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

    first: Dict[str, Any] = {"role": "assistant"}
    for key in ("reasoning", "reasoning_content", "content"):
        if message.get(key) is not None:
            first[key] = message[key]
    frames = [chunk(first)]
    for index, call in enumerate(message.get("tool_calls") or []):
        parts = _halves(call["function"]["arguments"])
        frames.append(chunk({"tool_calls": [{"index": index, "id": call["id"], "type": "function",
                                             "function": {"name": call["function"]["name"], "arguments": parts[0]}}]}))
        frames += [chunk({"tool_calls": [{"index": index, "function": {"arguments": part}}]}) for part in parts[1:]]
    frames.append(chunk({}, choice["finish_reason"]))
    if include_usage:
        frames.append(_sse({**envelope, "choices": [], "usage": body["usage"]}))
    frames.append(_sse("[DONE]"))
    return frames


def _responses_body(step: Step, text: Optional[str], model: str, number: int, prompt: int,
                    completion: int) -> Dict[str, Any]:
    output: List[Dict[str, Any]] = []
    if step.reasoning is not None:
        output.append({"id": f"rs_e2e_{number}", "type": "reasoning",
                       "summary": [{"type": "summary_text", "text": step.reasoning}]})
    message_text = step.content if step.calls else text
    if message_text is not None:
        output.append({"id": f"msg_e2e_{number}", "type": "message", "status": "completed", "role": "assistant",
                       "content": [{"type": "output_text", "text": message_text, "annotations": []}]})
    output += [{"id": f"fc_{call.id}", "type": "function_call", "status": "completed", "call_id": call.id,
                "name": call.name, "arguments": call.arguments} for call in step.calls]
    body: Dict[str, Any] = {
        "id": f"resp_e2e_{number}", "object": "response", "status": "completed", "model": model, "output": output,
        "usage": {"input_tokens": prompt, "output_tokens": completion, "total_tokens": prompt + completion},
    }
    if step.finish_reason in ("length", "content_filter"):
        body["status"] = "incomplete"
        body["incomplete_details"] = {"reason": "max_output_tokens" if step.finish_reason == "length"
                                      else "content_filter"}
    return body


def _responses_frames(body: Mapping[str, Any]) -> List[bytes]:
    started = {**body, "status": "in_progress", "output": []}
    started.pop("incomplete_details", None)
    frames = [_sse({"type": "response.created", "response": started}, "response.created"),
              _sse({"type": "response.in_progress", "response": started}, "response.in_progress")]

    def event(kind: str, **fields: Any) -> None:
        frames.append(_sse({"type": kind, **fields}, kind))

    for index, item in enumerate(body["output"]):
        if item["type"] == "message":
            part = item["content"][0]
            event("response.output_item.added", output_index=index, item={**item, "status": "in_progress", "content": []})
            where = {"item_id": item["id"], "output_index": index, "content_index": 0}
            event("response.content_part.added", **where, part={**part, "text": ""})
            event("response.output_text.delta", **where, delta=part["text"])
            event("response.output_text.done", **where, text=part["text"])
            event("response.content_part.done", **where, part=part)
        elif item["type"] == "function_call":
            event("response.output_item.added", output_index=index,
                  item={**item, "status": "in_progress", "arguments": ""})
            for part in _halves(item["arguments"]):
                event("response.function_call_arguments.delta", item_id=item["id"], output_index=index, delta=part)
            event("response.function_call_arguments.done", item_id=item["id"], output_index=index,
                  arguments=item["arguments"])
        else:
            event("response.output_item.added", output_index=index, item=item)
        event("response.output_item.done", output_index=index, item=item)
    final = "response.incomplete" if body["status"] == "incomplete" else "response.completed"
    event(final, response=body)
    return frames


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _make_handler(double: ModelDouble) -> type:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "c4m-model-double/1"

        def log_message(self, *_args: Any) -> None:
            return

        def _serve(self, method: str) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0:
                    raise ValueError
            except ValueError:
                self._write(_error(400, "invalid_request", "invalid Content-Length"))
                return
            body = self.rfile.read(length) if length else b""
            self._write(double.handle(method, self.path, self.headers, body))

        def _write(self, reply: _Reply) -> None:
            if reply.delay:
                double._wait(reply.delay)
            self.close_connection = True
            self.send_response(reply.status)
            self.send_header("Content-Type", "text/event-stream" if reply.frames is not None else reply.content_type)
            for name, value in reply.headers:
                self.send_header(name, value)
            self.send_header("Connection", "close")
            if reply.frames is None:
                self.send_header("Content-Length", str(len(reply.body)))
                self.end_headers()
                self.wfile.write(reply.body)
                return
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for frame in reply.frames:
                self.wfile.write(frame)
                self.wfile.flush()

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            self._serve("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._serve("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._serve("PUT")

        def do_PATCH(self) -> None:  # noqa: N802
            self._serve("PATCH")

        def do_DELETE(self) -> None:  # noqa: N802
            self._serve("DELETE")

    return Handler
