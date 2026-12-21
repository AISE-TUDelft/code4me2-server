"""What the participant reads when a managed model call fails (issue 20: findings F2, F4, F5, F6).

A real loopback HTTP server plays the backend's ``/api/acp/inference``; the runtime's
own managed call path (authorized request -> classification -> retries -> participant
text) runs unchanged. The error bodies are what the relay answers since issue 20
(``agents/inference.py``); provider bodies are copies of
``e2e/doubles/fixtures/provider/*.json``.
"""

from __future__ import annotations

import json
import socket
import ssl
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from code4me2_agent import runtime_auth
from code4me2_agent.adapters import (
    OpenAICompatibleProvider,
    ProviderRequestFailed,
    RetryPolicy,
    _provider_error_text,
)

FAST = RetryPolicy(max_attempts=4, base_delay=0.001, max_delay=0.002, max_total_wait=1.0)
RESEND = "please send your message again"
TELL_THE_TEAM = "Sending the message again will not help; please let the research team know."


@pytest.fixture(autouse=True)
def _fresh_readers():
    runtime_auth._reason_reads_skipped_until = 0.0
    yield
    runtime_auth._reason_reads_skipped_until = 0.0


@contextmanager
def _backend(status: int | None, body: bytes = b"", content_type: str = "application/json", *, cut_at: int | None = None):
    """A backend answering every POST with ``status``/``body`` (``None``: close without answering;
    ``cut_at``: announce the whole body but close after that many bytes)."""
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(self.path)
            if status is None:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body if cut_at is None else body[:cut_at])
            if cut_at is not None:
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


class _Bridge(runtime_auth.ManagedBridgeAuthorization):
    """The plugin-bridge authorization, with the bridge itself replaced by a counter."""

    def __init__(self, backend_url: str) -> None:
        super().__init__()
        self._backend_url, self._acp_token, self._workspace_root = backend_url, "token-1", "/tmp"
        self.reauthentications = 0

    def prepare_workspace(self, workspace) -> None:
        self.reauthentications += 1

    def authenticate(self) -> None:
        self._acp_token = "token-2"


def _model_call(authorization) -> ProviderRequestFailed:
    provider = OpenAICompatibleProvider(
        kind="managed_backend", base_url="http://backend", model="m", api_key_env="", timeout_seconds=5.0,
        tool_definitions=[], managed_request=authorization.managed_inference, retry_policy=FAST,
    )
    with pytest.raises(ProviderRequestFailed) as failed:
        provider.generate([{"role": "user", "content": "hi"}], run_id="r")
    return failed.value


def _relay_error(status: int, code: str, upstream_status: int) -> bytes:
    """The shape the relay answers a provider failure with (agents.inference)."""
    return json.dumps({
        "error": {"message": "relay text", "type": "upstream_error", "code": code, "upstream_status": upstream_status}
    }).encode()


# --------------------------------------------------------------------- F2, F4, credits, limits


@pytest.mark.parametrize(
    ("status", "code", "upstream_status", "lead"),
    [
        (403, "provider_auth_failed", 401,
         "The study's model service did not accept the study's access key; this is not a problem with your sign-in"),
        (403, "model_unavailable", 404, "The study's model is not available from the model service"),
        (402, "provider_credits_exhausted", 402,
         "The study's account with the model service has run out of credit; this is not your own study budget"),
        (403, "provider_limit_reached", 429, "The study's model service has reached its usage limit for now"),
    ],
    ids=["F2-provider-key-refused", "F4-model-gone", "provider-credits", "provider-daily-limit"],
)
def test_a_provider_failure_the_relay_names_is_told_as_such_and_not_retried(status, code, upstream_status, lead):
    with _backend(status, _relay_error(status, code, upstream_status)) as (url, seen):
        authorization = _Bridge(url)
        failed = _model_call(authorization)

    assert (failed.status_code, failed.reason_code, failed.attempts) == (status, code, 1)
    assert len(seen) == 1 and authorization.reauthentications == 0
    assert _provider_error_text(failed) == (
        f"{lead} (HTTP {status}: {code}). Nothing further was changed. {TELL_THE_TEAM}"
    )


def test_the_participants_own_budget_keeps_its_wording():
    body = json.dumps({"error": {"message": "used up", "type": "insufficient_quota", "code": "quota_exhausted"}}).encode()
    with _backend(402, body) as (url, _):
        failed = _model_call(_Bridge(url))

    assert _provider_error_text(failed) == (
        "The model service refused this request (HTTP 402: quota_exhausted). Nothing further was changed. "
        "Sending the message again is unlikely to help; please let the research team know."
    )


def test_f4_a_404_from_an_older_server_does_not_ask_to_send_the_message_again():
    # openrouter-404-no-endpoints.json, as a server before issue 20 relayed it.
    body = json.dumps({
        "error": {"code": 404, "message": "No endpoints found for e2e/retired-model.", "metadata": {"error_type": "not_found"}}
    }).encode()
    with _backend(404, body) as (url, seen):
        failed = _model_call(_Bridge(url))

    text = _provider_error_text(failed)
    assert (failed.status_code, failed.attempts, len(seen)) == (404, 1, 1)
    assert RESEND not in text and "research team" in text
    assert "retired-model" not in text


# --------------------------------------------------------------------- F5


def test_f5_a_connection_closed_without_an_answer_is_retried_and_told_in_words():
    with _backend(None) as (url, seen):
        authorization = _Bridge(url)
        failed = _model_call(authorization)

    assert failed.status_code is None and failed.retryable
    assert failed.attempts == 4 and len(seen) == 4 and authorization.reauthentications == 0
    text = _provider_error_text(failed)
    assert text == (
        "I couldn't reach the model service (the connection to the Code4Me server closed before its answer "
        "arrived; 4 attempts). Nothing further was changed; please send your message again."
    )
    assert "Remote end closed" not in text and "rejected" not in text


def test_an_unreachable_server_is_retried_and_not_called_rejected():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()  # nothing listens here now

    failed = _model_call(_Bridge(f"http://127.0.0.1:{port}"))

    assert failed.attempts == 4 and failed.retryable
    assert _provider_error_text(failed) == (
        "I couldn't reach the model service (the Code4Me server could not be reached; 4 attempts). "
        "Nothing further was changed; please send your message again."
    )


# --------------------------------------------------------------------- F6


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b"<html><body>502 Bad Gateway</body></html>", "text/html"),
        (b"", "text/plain"),
        (b'{"id":"x","choices":[{"index":0,"mess', "text/plain"),
    ],
    ids=["html", "empty", "truncated-json"],
)
def test_f6_an_unreadable_answer_is_not_called_rejected_and_not_repeated(body, content_type):
    with _backend(200, body, content_type) as (url, seen):
        failed = _model_call(_Bridge(url))

    # Not retried: the relay charged this call's hold, and a repeat would be charged again.
    assert (failed.status_code, failed.attempts, len(seen)) == (None, 1, 1)
    assert _provider_error_text(failed) == (
        "I couldn't read the model service's answer (1 attempt). Nothing further was changed; please send "
        "your message again."
    )


# --------------------------------------------------------------------- review M1, L4


def test_m1_a_failed_answer_that_was_charged_is_told_as_such_and_not_retried():
    with _backend(424, _relay_error(424, "provider_failed_partway", 200)) as (url, seen):
        failed = _model_call(_Bridge(url))

    assert (failed.status_code, failed.reason_code, failed.attempts, len(seen)) == (424, "provider_failed_partway", 1, 1)
    assert _provider_error_text(failed) == (
        "The model service stopped part-way through its answer (HTTP 424: provider_failed_partway). "
        "Nothing further was changed; sending the message again may work."
    )


def test_l4_a_2xx_answer_cut_off_mid_body_is_not_repeated():
    body = json.dumps({"id": "x", "choices": [{"message": {"content": "hi"}}], "padding": "x" * 200}).encode()
    with _backend(200, body, cut_at=20) as (url, seen):
        failed = _model_call(_Bridge(url))

    # The relay answered (and charged) this call; a repeat would be charged again.
    assert (failed.status_code, failed.attempts, len(seen)) == (None, 1, 1)
    assert _provider_error_text(failed) == (
        "I couldn't read the model service's answer (1 attempt). Nothing further was changed; please send "
        "your message again."
    )


class _TlsBrokenAnswer:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        raise ssl.SSLError(1, "[SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] decryption failed or bad record mac")


def test_l4_a_tls_failure_while_reading_the_answer_is_not_python_text_and_not_repeated(monkeypatch):
    calls = []
    monkeypatch.setattr(
        runtime_auth.request, "urlopen", lambda *args, **kwargs: calls.append(1) or _TlsBrokenAnswer()
    )

    failed = _model_call(_Bridge("https://backend.example"))

    text = _provider_error_text(failed)
    assert (failed.attempts, len(calls)) == (1, 1)
    assert text.startswith("I couldn't read the model service's answer (1 attempt).")
    assert "SSL" not in text and "decryption" not in text


def test_l4_a_tls_failure_before_any_answer_is_a_transport_failure_in_words(monkeypatch):
    def urlopen(*args, **kwargs):
        # Raised by getresponse() after the request went out: urllib does not wrap it.
        raise ssl.SSLError(1, "[SSL: SSLV3_ALERT_BAD_RECORD_MAC] sslv3 alert bad record mac")

    monkeypatch.setattr(runtime_auth.request, "urlopen", urlopen)

    failed = _model_call(_Bridge("https://backend.example"))

    text = _provider_error_text(failed)
    assert failed.attempts == 4 and failed.retryable
    assert text == (
        "I couldn't reach the model service (the connection to the Code4Me server failed before its answer "
        "arrived; 4 attempts). Nothing further was changed; please send your message again."
    )
