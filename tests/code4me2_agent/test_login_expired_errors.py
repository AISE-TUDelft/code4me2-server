"""What the ACP client gets when the participant's Code4Me login has expired (issue 25).

The plugin's auth bridge (``ManagedAuthBridge``) refuses a grant with
``401 {"error": "login_expired", "message": <what to do>}``. Every managed path that asks
the bridge for a grant hands that sentence to the client, instead of a bare
"Authentication required" (or, inside a turn, "I couldn't reach the model service"); every
other refusal keeps the error it had, exactly.

A loopback HTTP server plays the IDE bridge and another the Code4Me backend. The runtime
runs under the ACP SDK's own ``run_agent`` (as ``run_acp_stdio`` does) on an in-memory
message transport, so each assertion is the JSON-RPC answer the client reads.
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from acp import RequestError, run_agent

from code4me2_agent import runtime_auth, telemetry
from code4me2_agent.acp_runtime import create_acp_agent
from code4me2_agent.cli import _managed_config

BRIDGE_MESSAGE = "Your Code4Me login has expired. Sign in again in Settings > Tools > Code4Me V2, then start a new chat."
LOGIN_EXPIRED = {"code": -32603, "message": BRIDGE_MESSAGE, "data": {"reason": "login_expired"}}
# What every other refusal answers, as before this change.
AUTHORIZATION_REJECTED = {
    "code": -32000,
    "message": "Authentication required",
    "data": {"reason": "authorization_rejected"},
}

POLICY = {
    "managed_protocol_version": "1",
    "transport": "managed_backend",
    "agent_profile": "arm-a",
    "framework_version": "code4me2-agent",
    "model": "model",
    "tools": ["read_file"],
    "commands_denylist": [],
    "max_iterations": 3,
    "max_context_tokens": 1000,
    "approval_policy": "auto",
    "temperature": None,
    "store_agent_content": False,
}


class _Http:
    """A loopback JSON server: ``routes[(method, path)] = (status, body)``; anything else is 404."""

    def __init__(self, routes: dict[tuple[str, str], tuple[int, dict[str, Any]]]) -> None:
        self.routes = routes
        self.requests: list[tuple[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                path = self.path.split("?", 1)[0]
                outer.requests.append((self.command, path))
                answer = outer.routes.get((self.command, path), (404, {"detail": "Not Found"}))
                if isinstance(answer, list):  # scripted: one answer per request, in order
                    answer = answer.pop(0) if answer else (599, {"detail": "no answer left"})
                status, body = answer
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = _answer

            def log_message(self, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()

    def calls(self, method: str, path: str) -> int:
        return self.requests.count((method, path))

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _End:
    """The agent's end of an in-memory message transport (``acp`` ``Transport`` shape)."""

    def __init__(self, inbox: asyncio.Queue, outbox: asyncio.Queue) -> None:
        self._inbox, self._outbox = inbox, outbox

    async def send(self, message: dict[str, Any]) -> None:
        await self._outbox.put(message)

    async def receive(self) -> dict[str, Any] | None:
        return await self._inbox.get()

    async def close(self) -> None:
        return None


class _Client:
    """Plays the ACP client (AI Assistant): sends requests, reads the agent's answers off the wire."""

    def __init__(self) -> None:
        self._to_agent: asyncio.Queue = asyncio.Queue()
        self._from_agent: asyncio.Queue = asyncio.Queue()
        self.agent_end = _End(inbox=self._to_agent, outbox=self._from_agent)
        self._next_id = 0
        self.notifications: list[dict[str, Any]] = []

    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        await self._to_agent.put(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        while True:
            message = await asyncio.wait_for(self._from_agent.get(), 30)
            if "method" not in message and message.get("id") == request_id:
                return message
            if "method" in message and "id" not in message:
                self.notifications.append(message)  # session/update

    async def hang_up(self) -> None:
        await self._to_agent.put(None)


class _Stack:
    def __init__(self, workspace, bridge: _Http, backend: _Http, agent: Any) -> None:
        self.workspace, self.bridge, self.backend, self.agent = workspace, bridge, backend, agent

    def grant_answers(self, status: int, body: dict[str, Any]) -> None:
        self.bridge.routes[("POST", "/v1/grant")] = (status, body)

    def converse(self, steps):
        async def scenario():
            client = self.client = _Client()
            runner = asyncio.create_task(
                run_agent(self.agent, client.agent_end, use_unstable_protocol=True)
            )
            try:
                await client.call(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        # No client file system or terminal: tools act on the workspace
                        # directly (this client answers no agent requests).
                        "clientCapabilities": {
                            "fs": {"readTextFile": False, "writeTextFile": False},
                            "terminal": False,
                        },
                    },
                )
                return await steps(client)
            finally:
                await client.hang_up()
                await asyncio.wait_for(runner, 10)

        return asyncio.run(scenario())


@pytest.fixture
def stack(tmp_path, monkeypatch):
    runtime_auth._reason_reads_skipped_until = 0.0
    # Loopback only: never an HTTP proxy from the environment.
    for name in (
        "http_proxy",
        "HTTP_PROXY",
        "https_proxy",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "*")
    # Sessions register their upload sink for the exit flush; keep this test's apart.
    monkeypatch.setattr(telemetry, "_exit_flush_sinks", [])
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    backend = _Http(
        {
            ("POST", "/api/acp/session/exchange"): (
                200,
                {
                    "acp_token": "acp-token-1",
                    "project_id": "project-1",
                    "workspace": str(workspace),
                },
            ),
            ("GET", "/api/acp/agent-config"): (200, POLICY),
            ("POST", "/api/acp/session/validate-or-refresh"): (
                200,
                {"project_id": "project-1", "workspace": str(workspace)},
            ),
            ("POST", "/api/acp/runs"): (200, {**POLICY, "run_id": "run-1"}),
        }
    )
    bridge = _Http(
        {
            ("GET", "/v1/status"): (200, {"status": "ok", "protocol_version": "1"}),
            ("POST", "/v1/grant"): (200, {"backend_url": backend.url, "grant": "grant-1"}),
        }
    )
    records = tmp_path / "bridges"
    records.mkdir()
    record = records / "ide.json"
    record.write_text(
        json.dumps(
            {
                "protocol_version": "1",
                "ide_instance": "ide-1",
                "base_url": bridge.url,
                "capability": "capability-1",
                "workspaces": [{"workspace": str(workspace), "path_format": "posix"}],
            }
        ),
        encoding="utf-8",
    )
    record.chmod(0o600)
    monkeypatch.setenv("CODE4ME_BRIDGE_DIR", str(records))
    # The managed runtime's own configuration (``code4me2-agent --managed``), started in the
    # workspace as the plugin starts it.
    monkeypatch.chdir(workspace)
    agent = create_acp_agent(_managed_config())
    yield _Stack(workspace, bridge, backend, agent)
    bridge.close()
    backend.close()
    runtime_auth._reason_reads_skipped_until = 0.0


def _session_request(method: str, workspace) -> dict[str, Any]:
    params: dict[str, Any] = {"cwd": str(workspace), "mcpServers": []}
    if method != "session/new":
        params["sessionId"] = "chat-1"
    return params


def _nothing_left_to_upload() -> bool:
    return all(sink.undelivered() == (0, 0) for sink in telemetry._exit_flush_sinks)


# --------------------------------------------------------------------- opening a chat


@pytest.mark.parametrize("method", ["session/new", "session/load", "session/resume"])
def test_an_expired_login_opening_a_chat_tells_the_participant_what_to_do(stack, method):
    stack.grant_answers(401, {"error": "login_expired", "message": BRIDGE_MESSAGE})

    answer = stack.converse(
        lambda client: client.call(method, _session_request(method, stack.workspace))
    )

    assert answer.get("error") == LOGIN_EXPIRED, answer
    # Asked once, never repeated; the backend is not asked at all.
    assert stack.bridge.calls("POST", "/v1/grant") == 1
    assert stack.backend.requests == []


def test_an_expired_login_without_the_bridges_sentence_gets_the_fixed_one(stack):
    stack.grant_answers(401, {"error": "login_expired"})

    answer = stack.converse(
        lambda client: client.call("session/new", _session_request("session/new", stack.workspace))
    )

    assert answer.get("error") == {
        "code": -32603,
        "message": "Your Code4Me login has expired. Sign in again in Settings > Tools > Code4Me V2.",
        "data": {"reason": "login_expired"},
    }, answer


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (502, {"error": "grant_unavailable"}),  # an older plugin with an expired login
        (401, {"error": "signed_out"}),
        (403, {"error": "workspace_not_open"}),
        (401, {"error": "invalid_capability"}),
        (500, {}),
    ],
    ids=["old-plugin-502", "signed-out", "workspace-not-open", "invalid-capability", "no-reason"],
)
@pytest.mark.parametrize("method", ["session/new", "session/load", "session/resume"])
def test_every_other_bridge_refusal_keeps_its_error(stack, method, status, body):
    stack.grant_answers(status, body)

    answer = stack.converse(
        lambda client: client.call(method, _session_request(method, stack.workspace))
    )

    assert answer.get("error") == AUTHORIZATION_REJECTED, answer


# --------------------------------------------------------------------- a prompt on an open chat


def _prompt_after_the_login_expired(stack, *, expire, bridge_status=401, bridge_body=None):
    """Open a chat while signed in, let the login expire (``expire``), then send a prompt."""

    async def steps(client):
        opened = await client.call("session/new", _session_request("session/new", stack.workspace))
        session_id = opened["result"]["sessionId"]
        expire()
        stack.grant_answers(
            bridge_status, bridge_body or {"error": "login_expired", "message": BRIDGE_MESSAGE}
        )
        return await client.call(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": "hello"}]},
        )

    return stack.converse(steps)


def test_an_expired_login_found_when_a_prompt_renews_its_authorisation(stack):
    # The runtime's backend token was refused, so the prompt asks the bridge for a new grant.
    def expire():
        stack.backend.routes[("POST", "/api/acp/session/validate-or-refresh")] = (
            401,
            {"detail": "expired"},
        )

    answer = _prompt_after_the_login_expired(stack, expire=expire)

    assert answer.get("error") == LOGIN_EXPIRED, answer
    assert (
        stack.bridge.calls("POST", "/v1/grant") == 2
    )  # opening the chat, then once for the prompt
    assert stack.backend.calls("POST", "/api/acp/runs") == 0
    assert stack.backend.calls("POST", "/api/acp/inference") == 0
    assert len(telemetry._exit_flush_sinks) == 1 and _nothing_left_to_upload()


def test_an_expired_login_found_when_the_prompts_run_renews_its_authorisation(stack):
    # validate-or-refresh still passed, but the run's own request met an expired token.
    def expire():
        stack.backend.routes[("POST", "/api/acp/runs")] = (401, {"detail": "expired"})

    answer = _prompt_after_the_login_expired(stack, expire=expire)

    assert answer.get("error") == LOGIN_EXPIRED, answer
    assert stack.bridge.calls("POST", "/v1/grant") == 2
    assert stack.backend.calls("POST", "/api/acp/runs") == 1
    assert stack.backend.calls("POST", "/api/acp/inference") == 0
    assert len(telemetry._exit_flush_sinks) == 1 and _nothing_left_to_upload()


def test_an_older_plugins_refusal_on_a_prompt_keeps_its_error(stack):
    def expire():
        stack.backend.routes[("POST", "/api/acp/session/validate-or-refresh")] = (
            401,
            {"detail": "expired"},
        )

    answer = _prompt_after_the_login_expired(
        stack, expire=expire, bridge_status=502, bridge_body={"error": "grant_unavailable"}
    )

    assert answer.get("error") == AUTHORIZATION_REJECTED, answer


def test_an_older_plugins_refusal_on_a_prompts_run_keeps_its_error(stack):
    def expire():
        stack.backend.routes[("POST", "/api/acp/runs")] = (401, {"detail": "expired"})

    answer = _prompt_after_the_login_expired(
        stack, expire=expire, bridge_status=502, bridge_body={"error": "grant_unavailable"}
    )

    # Unchanged: the SDK's internal error carrying the runtime's sentence.
    assert answer.get("error") == {
        "code": -32603,
        "message": "Internal error",
        "data": {"details": "The Code4Me IDE authentication bridge rejected this workspace."},
    }, answer


@pytest.mark.parametrize(
    "path",
    ["session/new", "session/load", "session/resume", "prompt/validate", "prompt/run"],
)
def test_an_expired_login_never_uses_the_auth_required_code(stack, path):
    if path in {"session/new", "session/load", "session/resume"}:
        stack.grant_answers(401, {"error": "login_expired", "message": BRIDGE_MESSAGE})
        answer = stack.converse(
            lambda client: client.call(path, _session_request(path, stack.workspace))
        )
    elif path == "prompt/validate":
        def expire():
            stack.backend.routes[("POST", "/api/acp/session/validate-or-refresh")] = (
                401,
                {"detail": "expired"},
            )

        answer = _prompt_after_the_login_expired(stack, expire=expire)
    else:
        def expire():
            stack.backend.routes[("POST", "/api/acp/runs")] = (401, {"detail": "expired"})

        answer = _prompt_after_the_login_expired(stack, expire=expire)

    error = answer.get("error")
    assert error is not None, answer
    assert error["code"] != RequestError.auth_required().code, answer
    assert error["code"] == RequestError.internal_error().code, answer
    assert error["message"] == BRIDGE_MESSAGE, answer
    assert error["data"] == {"reason": "login_expired"}, answer


# --------------------------------------------------------------------- a model call inside a turn

# What a model call says when the token's renewal was refused, for every refusal but an
# expired login (unchanged).
REFUSED_RENEWAL_TEXT = (
    "I couldn't reach the model service (The managed model request failed: The Code4Me IDE "
    "authentication bridge rejected this workspace.; 1 attempt). Nothing further was changed; "
    "please send your message again."
)


@pytest.fixture
def recorded(monkeypatch):
    """Every telemetry event the runtime records (the real recorder still records it)."""
    events: list[dict[str, Any]] = []
    original = telemetry.AgentTelemetryRecorder.record

    def spy(self, **kwargs):
        event = original(self, **kwargs)
        events.append(event)
        return event

    monkeypatch.setattr(telemetry.AgentTelemetryRecorder, "record", spy)
    return events


def _model_call_after_the_login_expired(stack, *, bridge_status=401, bridge_body=None):
    """The prompt's run starts, then the model call meets an expired token and asks the bridge."""

    def expire():
        stack.backend.routes[("POST", "/api/acp/inference")] = (401, {"detail": "expired"})

    answer = _prompt_after_the_login_expired(
        stack, expire=expire, bridge_status=bridge_status, bridge_body=bridge_body
    )
    text = "".join(
        note["params"]["update"]["content"]["text"]
        for note in stack.client.notifications
        if note.get("method") == "session/update"
        and note["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
    )
    return answer, text


def _loop_failures(events: list[dict[str, Any]]) -> list[str]:
    return [
        event["payload"].get("failure_reason")
        for event in events
        if event["event_type"] == "agent.adapter.loop_failed"
    ]


@pytest.mark.parametrize(
    ("bridge_body", "said"),
    [
        ({"error": "login_expired", "message": BRIDGE_MESSAGE}, BRIDGE_MESSAGE),
        (
            {"error": "login_expired"},
            "Your Code4Me login has expired. Sign in again in Settings > Tools > Code4Me V2.",
        ),
    ],
    ids=["bridge-sentence", "no-sentence"],
)
def test_an_expired_login_found_by_a_model_call_tells_the_participant_what_to_do(
    stack, recorded, bridge_body, said
):
    answer, text = _model_call_after_the_login_expired(stack, bridge_body=bridge_body)

    assert text == said
    # The turn ends like every failed turn: the message was shown, the prompt ends normally.
    assert answer["result"]["stopReason"] == "end_turn", answer
    # Not retried: one model request, one renewal; not recorded as a model-service failure.
    assert stack.backend.calls("POST", "/api/acp/inference") == 1
    assert stack.bridge.calls("POST", "/v1/grant") == 2
    assert _loop_failures(recorded) == ["login_expired"]


@pytest.mark.parametrize(
    ("status", "body"),
    [(502, {"error": "grant_unavailable"}), (401, {"error": "signed_out"})],
    ids=["old-plugin-502", "signed-out"],
)
def test_every_other_refused_renewal_in_a_model_call_keeps_its_text(stack, recorded, status, body):
    answer, text = _model_call_after_the_login_expired(
        stack, bridge_status=status, bridge_body=body
    )

    assert text == REFUSED_RENEWAL_TEXT
    assert answer["result"]["stopReason"] == "end_turn", answer
    assert stack.backend.calls("POST", "/api/acp/inference") == 1
    assert stack.bridge.calls("POST", "/v1/grant") == 2
    assert _loop_failures(recorded) == ["provider_request_failed"]


def test_only_an_expired_login_keeps_its_code_without_a_status():
    from code4me2_agent.adapters import RetryPolicy, _classify_managed_error

    classify = _classify_managed_error(RetryPolicy())
    expired = classify(
        runtime_auth.AcpAuthorizationFailure(
            "The Code4Me IDE authentication bridge rejected this workspace.",
            reason_code="login_expired",
            reason=f"login_expired: {BRIDGE_MESSAGE}",
        )
    )
    signed_out = classify(
        runtime_auth.AcpAuthorizationFailure(
            "The Code4Me IDE authentication bridge rejected this workspace.",
            reason_code="signed_out",
            reason="signed_out",
        )
    )

    assert (expired.reason_code, expired.retryable, expired.status_code) == (
        "login_expired",
        False,
        None,
    )
    assert (signed_out.reason_code, signed_out.retryable) == (None, False)
    # The failure's own text is unchanged in both (logs, telemetry ``error_message``).
    assert (
        expired.message
        == signed_out.message
        == (
            "The managed model request failed: The Code4Me IDE authentication bridge rejected this "
            "workspace."
        )
    )


def test_a_model_services_own_login_expired_code_keeps_the_refused_wording():
    # A model service's answer carries a status; only the bridge's refusal (no status) is a login.
    from code4me2_agent.adapters import ProviderRequestFailed, _provider_error_text

    failed = ProviderRequestFailed(
        "The model request failed with HTTP 401", status_code=401, reason_code="login_expired"
    )

    assert _provider_error_text(failed) == (
        "The model service refused this request (HTTP 401: login_expired). Nothing further was "
        "changed. Sending the message again is unlikely to help; please let the research team know."
    )


# --------------------------------------------------------------------- side calls inside a turn
#
# Context compaction (``_maybe_compact``) and the self-review make their own model calls. A 401
# there also renews through the bridge, which clears the runtime's token first.

EXPIRED_TOKEN = (401, {"detail": "expired"})
# The relay's answer when the model service refused a request (issue 20); never retried.
MODEL_REFUSED = (400, {"error": {"message": "bad request", "type": "invalid_request_error"}})


def _completion(content: str | None = None, tool_calls: list | None = None):
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return (
        200,
        {
            "id": "completion-1",
            "model": "model",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if tool_calls else "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def _write_file_call(path: str, content: str) -> dict[str, Any]:
    return {
        "id": "call-1",
        "type": "function",
        "function": {
            "name": "write_file",
            "arguments": json.dumps({"path": path, "content": content}),
        },
    }


def _long_history(pairs: int = 8) -> list[dict[str, str]]:
    history = []
    for index in range(pairs):
        history.append({"role": "user", "content": f"question {index} " + "q" * 1600})
        history.append({"role": "assistant", "content": f"answer {index} " + "a" * 1600})
    return history


def _turn(stack, *, policy, inference, history=None, bridge_status=401, bridge_body=None):
    """Open a chat while signed in (``session/load`` with ``history``), then send a prompt
    whose model calls get ``inference`` in order; a renewal gets the bridge's answer.

    Returns the prompt's answer and the agent's text sent during that prompt."""
    stack.backend.routes[("GET", "/api/acp/agent-config")] = (200, policy)
    stack.backend.routes[("POST", "/api/acp/runs")] = (200, {**policy, "run_id": "run-1"})
    if history is not None:
        stack.backend.routes[("GET", "/api/agent/memory/chat-1")] = (200, {"messages": history})

    async def steps(client):
        if history is None:
            opened = await client.call(
                "session/new", _session_request("session/new", stack.workspace)
            )
            session_id = opened["result"]["sessionId"]
        else:
            opened = await client.call(
                "session/load", _session_request("session/load", stack.workspace)
            )
            assert "result" in opened, opened
            session_id = "chat-1"
        stack.backend.routes[("POST", "/api/acp/inference")] = list(inference)
        stack.grant_answers(
            bridge_status, bridge_body or {"error": "login_expired", "message": BRIDGE_MESSAGE}
        )
        start = len(client.notifications)  # after the replay of a reopened chat
        answer = await client.call(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": "hello"}]},
        )
        return answer, client.notifications[start:]

    answer, notes = stack.converse(steps)
    text = "".join(
        note["params"]["update"]["content"]["text"]
        for note in notes
        if note.get("method") == "session/update"
        and note["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
    )
    return answer, text


def _purposes(events: list[dict[str, Any]]) -> list[str]:
    return [
        event["payload"].get("call_purpose")
        for event in events
        if event["event_type"] == "agent.model.requested"
    ]


COMPACTING_POLICY = {**POLICY, "max_context_tokens": 6000}


def test_an_expired_login_found_while_compacting_the_context_ends_the_turn_with_the_sentence(
    stack, recorded
):
    answer, text = _turn(
        stack, policy=COMPACTING_POLICY, history=_long_history(), inference=[EXPIRED_TOKEN]
    )

    assert text == BRIDGE_MESSAGE
    assert answer["result"]["stopReason"] == "end_turn", answer
    # The summary's request was the only one: no main call after the expiry.
    assert _purposes(recorded) == ["summarize"]
    assert stack.backend.calls("POST", "/api/acp/inference") == 1
    assert stack.bridge.calls("POST", "/v1/grant") == 2
    assert _loop_failures(recorded) == ["login_expired"]


def test_a_compaction_that_fails_otherwise_is_still_skipped(stack, recorded):
    answer, text = _turn(
        stack,
        policy=COMPACTING_POLICY,
        history=_long_history(),
        inference=[MODEL_REFUSED, _completion("Hi there.")],
    )

    assert text == "Hi there."
    assert _purposes(recorded) == ["summarize", "turn"]
    assert stack.backend.calls("POST", "/api/acp/inference") == 2
    assert _loop_failures(recorded) == []


def test_a_compaction_whose_renewal_an_older_plugin_refuses_keeps_todays_text(stack, recorded):
    answer, text = _turn(
        stack,
        policy=COMPACTING_POLICY,
        history=_long_history(),
        inference=[EXPIRED_TOKEN],
        bridge_status=502,
        bridge_body={"error": "grant_unavailable"},
    )

    # Unchanged: the main call finds no token (the renewal cleared it) and says so.
    assert text == (
        "I couldn't reach the model service (The managed model request failed: ACP "
        "authentication is required.; 1 attempt). Nothing further was changed; please send your "
        "message again."
    )
    assert _purposes(recorded) == ["summarize", "turn"]
    assert stack.backend.calls("POST", "/api/acp/inference") == 1
    assert _loop_failures(recorded) == ["provider_request_failed"]


REVIEWING_POLICY = {**POLICY, "tools": ["read_file", "write_file"], "max_iterations": 6}


@pytest.mark.parametrize(
    "review_answer", [EXPIRED_TOKEN, MODEL_REFUSED], ids=["login-expired", "model-refused"]
)
def test_a_self_review_that_fails_still_delivers_the_answer(stack, recorded, review_answer):
    answer, text = _turn(
        stack,
        policy=REVIEWING_POLICY,
        inference=[
            _completion(tool_calls=[_write_file_call("notes.txt", "hello\n")]),
            _completion("Wrote notes.txt."),
            review_answer,
        ],
    )

    assert (stack.workspace / "notes.txt").read_text() == "hello\n"
    assert _purposes(recorded) == ["turn", "turn", "self_review"]
    assert text == "Wrote notes.txt."
    assert answer["result"]["stopReason"] == "end_turn", answer
    assert stack.backend.calls("POST", "/api/acp/inference") == 3
    assert _loop_failures(recorded) == []
