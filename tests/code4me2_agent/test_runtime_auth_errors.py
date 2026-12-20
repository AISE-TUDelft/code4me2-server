"""Backend and IDE-bridge refusals keep a short, sanitized reason (never the raw body).

The secrets below have the shape of the backend's ``secrets.token_urlsafe(32)`` values
(43 characters starting with a letter); they are test values, not real credentials.
"""

from __future__ import annotations

import io
import json
import logging
import threading
import time
from pathlib import Path

import httpx
import pytest

from code4me2_agent import adapters as adapters_module
from code4me2_agent import runtime_auth
from code4me2_agent.adapters import (
    OpenAICompatibleProvider,
    ProviderRequestFailed,
    RetryPolicy,
    _model_failure_details,
    _provider_error_text,
)
from code4me2_agent.runtime_auth import (
    AcpAuthorizationFailure,
    AcpBackendAuthorization,
    AcpSessionExpired,
    error_reason,
    reason_text,
)

TOKEN = "pc5F3JfekgwRyyr6BPVv6HZL1zjfmPTT9ohY7ZpEWzI"
NEW_TOKEN = "Fq9Lr2Wd7Xk-pN4sT8vB1zYh6Mc3Ge5Ja0UoRiEtQnS"
GRANT = "yveXgQ-Hgxyao10OZ4bGUhI4stAXpyUDwuuxWjUYB-8"
CAPABILITY = "pX5i3icCSsnTXl-LjqRCI7PtNmcbNIgmpKtLVrpYU1g"
API_KEY = "z6NSpcCQ-PTDqinvSIMu8cHR7w44ojrY8COaVMGd7aA"
BACKEND = "https://backend.example"
ENROLLMENT = {
    "detail": {"code": "ENROLLMENT_NOT_ACTIVE", "message": "this account has no active study enrollment"}
}
FAST = RetryPolicy(max_attempts=4, base_delay=0.001, max_delay=0.002, max_total_wait=1.0)
# Secrets no heuristic recognises (plain words): only the exact match can remove them,
# so a call site that stops passing its secret fails these tests.
PLAIN = {
    "token": "correct-horse-battery-staple-value",
    "new_token": "amber-falcon-orchard-velvet-plain",
    "grant": "orange-violet-meadow-river-stone",
    "capability": "quiet-harbor-lantern-window-moss",
    "api_key": "purple-mountain-silent-garden-lamp",
}
RANDOM = {"token": TOKEN, "new_token": NEW_TOKEN, "grant": GRANT, "capability": CAPABILITY, "api_key": API_KEY}
STYLES = pytest.mark.parametrize("secrets_", [RANDOM, PLAIN], ids=["random", "plain"])


@pytest.fixture(autouse=True)
def _fresh_readers():
    """No test inherits another's "skip reading bodies" window."""
    runtime_auth._reason_reads_skipped_until = 0.0
    yield
    runtime_auth._reason_reads_skipped_until = 0.0


def _body(payload) -> bytes:
    return payload if isinstance(payload, bytes) else json.dumps(payload).encode()


def _echo(secret: str) -> dict:
    """An error body that quotes ``secret`` as its code and in its message (no marker words)."""
    return {"detail": {"code": secret, "message": f"we saw {secret} here and {secret} there"}}


# ----------------------------------------------------------------- error_reason


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (ENROLLMENT, ("ENROLLMENT_NOT_ACTIVE", "this account has no active study enrollment")),
        ({"detail": "Managed run does not exist"}, (None, "Managed run does not exist")),
        ({"message": "ACP authorization is invalid or expired."}, (None, "ACP authorization is invalid or expired.")),
        # A budget refusal and a relayed provider error (OpenAI shape; OpenRouter's int code).
        (
            {"error": {"message": "Your study's AI budget is used up.", "type": "insufficient_quota", "code": "quota_exhausted"}},
            ("quota_exhausted", "Your study's AI budget is used up."),
        ),
        (
            {"error": {"message": "Key limit exceeded", "code": 403, "metadata": {"raw": "x"}}},
            (None, "Key limit exceeded"),
        ),
        ({"error": {"message": "nope", "type": "permission_denied", "code": 403}}, ("permission_denied", "nope")),
        # The IDE bridge.
        ({"error": "signed_out"}, ("signed_out", None)),
        # Nothing readable.
        (b"<html>403 Forbidden</html>", (None, None)),
        (b"", (None, None)),
        ([1, 2], (None, None)),
        ({"detail": {"code": "has spaces; drop table", "message": 7}}, (None, None)),
        ({"error": {"message": ["a", "b"], "code": 123}}, (None, None)),
    ],
)
def test_the_reason_comes_from_known_fields_only(payload, expected):
    assert error_reason(_body(payload)) == expected


@pytest.mark.parametrize(
    "code",
    [
        "ENROLLMENT_NOT_ACTIVE", "ENROLLMENT_STUDY_MISMATCH", "KILL_SWITCH_ENGAGED", "STUDY_NOT_OPEN",
        "quota_exhausted", "insufficient_quota", "invalid_api_key", "rate_limit_exceeded",
        "context_length_exceeded", "signed_out", "workspace_not_open", "grant_unavailable",
        "upstream_unavailable", "permission_denied", "authentication_error", "invalid_request_error",
        # CamelCase error types (vLLM, LiteLLM, AWS) and long snake_case codes.
        "BadRequestError", "RateLimitError", "ContextWindowExceededError", "UnsupportedParamsError",
        "MissingSessionID", "InternalServerError", "ThrottlingException", "AccessDeniedException",
        "ResourceExhausted", "RESOURCE_EXHAUSTED", "unsupported_country_region_territory",
        "HTTP_429_TOO_MANY", "s3_upload_failed",
    ],
)
def test_our_codes_and_the_usual_provider_codes_pass(code):
    assert error_reason(_body({"error": {"code": code, "message": "m"}})) == (code, "m")


@pytest.mark.parametrize(
    "code",
    [
        "www.evil-example.com",  # the chat would link it
        "javascript:alert",
        "evil.example",
        TOKEN,  # random-looking, even without being told it is a secret
        GRANT, CAPABILITY, API_KEY,
        "f0e4c2f76c58916ec258f246851bea09",  # secrets.token_hex(16)
        "Abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG",
        "x" * 49,
    ],
)
def test_a_link_shaped_or_secret_looking_code_is_dropped(code):
    for payload in ({"error": {"code": code, "message": "m"}}, {"detail": {"code": code}}, {"error": code},
                    {"code": code}, {"error": {"type": code}}):
        assert error_reason(_body(payload))[0] is None, payload


def test_a_code_holding_or_inside_a_known_secret_is_dropped():
    short = "ab12cd34"  # a known secret need not look random
    assert error_reason(_body({"error": {"code": f"bad_{short}"}}), secrets=[short]) == (None, None)
    assert error_reason(_body({"error": {"code": TOKEN[:20]}}), secrets=[TOKEN]) == (None, None)
    assert error_reason(_body({"error": {"code": "bad"}}), secrets=[TOKEN]) == ("bad", None)


def test_a_validation_errors_input_never_becomes_the_reason():
    body = {"detail": [{"type": "missing", "loc": ["body", "request"], "msg": "Field required",
                        "input": {"messages": [{"role": "user", "content": "my secret prompt"}]}}]}

    assert error_reason(_body(body)) == (None, "Field required")


@pytest.mark.parametrize(
    ("message", "kept", "gone"),
    [
        (f"Incorrect API key provided: sk-proj-****abcd. Bearer {TOKEN} was sent",
         "Incorrect API key provided: [redacted]. Bearer [redacted] was sent", ["sk-proj", TOKEN]),
        ("Authorization: Basic dXNlcjpwYXNzd29yZA== rejected", "rejected", ["dXNlcjpwYXNzd29yZA"]),
        ("proxy https://user:hunter2@proxy.example/ failed", "https://[redacted]@proxy.example/", ["hunter2"]),
        ("GET /v1?key=abc123SECRETshort&x=1 failed", "key=[redacted]", ["abc123SECRETshort"]),
        ('{"password": "hunter2", "secret": "s3cr3t", "api_key": "k1", "token": "t1"}', "password", ["hunter2", "s3cr3t", '"k1"', '"t1"']),
        ("{'api_key': 'k1x', 'password': 'hunter2'} and password = 'hunter3'", "'api_key': '", ["k1x", "hunter2", "hunter3"]),
        ("The security token AKIAIOSFODNN7EXAMPLE is invalid", "security token", ["AKIAIOSFODNN7EXAMPLE"]),
        ("token abcdefghij0123456789~abcdefghij0123456789~xyz", "token [redacted]", ["0123456789~"]),
        ("t=abcdefghij0123456789%2Babcdefghij0123456789%2F", "[redacted]", ["abcdefghij0123456789%2B"]),
        ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
         "jwt [redacted]", ["eyJhbGciOiJIUzI1NiJ9"]),
        ("request id 3f9a0c7e5b2d4a6c8e1f0b3d5a7c9e2f4b6d8a0c failed", "request id [redacted] failed", ["3f9a0c7e"]),
        # Words and model names stay.
        ("model meta-llama/Llama-3.3-70B-Instruct-Turbo is busy", "meta-llama/Llama-3.3-70B-Instruct-Turbo", []),
        ("mistralai/Mixtral-8x22B-Instruct-v0.1 and Qwen/Qwen2.5-Coder-32B-Instruct", "Mixtral-8x22B-Instruct-v0.1", []),
        ("anthropic/claude-sonnet-4-20250514: token limit exceeded", "token limit exceeded", []),
        ("InvalidParameterValueException: ContextLengthExceededError", "ContextLengthExceededError", []),
    ],
)
def test_third_party_secret_shapes_are_redacted_and_words_kept(message, kept, gone):
    _, text = error_reason(_body({"error": {"message": message}}))

    assert kept in text, text
    for fragment in gone:
        assert fragment not in text, (fragment, text)


def test_the_reason_message_is_one_short_printable_line():
    message = "line one\r\nline two ‮evil‬ ​zero⁦width\x00\x1b[31m " + "word " * 80
    _, text = error_reason(_body({"error": {"message": message}}))

    assert text is not None and len(text) <= 200 and text.endswith("...")
    assert text.startswith("line one line two evil zerowidth[31m word")
    assert all(char.isprintable() for char in text)
    assert reason_text("CODE", "text") == "CODE: text"
    assert reason_text(None, "text") == "text" and reason_text("CODE", None) == "CODE"
    assert reason_text(None, None) is None


def test_a_body_that_is_not_utf8_never_raises():
    assert error_reason(b'{"detail": "caf\xe9 \xff refused"}') == (None, "caf� � refused")
    assert error_reason(json.dumps({"detail": "x"}).encode("utf-16")) == (None, None)
    assert error_reason(b"\xef\xbb\xbf" + _body({"detail": "x"})) == (None, None)


def test_deep_nesting_never_raises(monkeypatch):
    # Windows' embeddable Python stops at a C recursion depth of 3000; emulate any limit.
    def too_deep(*_args, **_kwargs):
        raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")

    monkeypatch.setattr(runtime_auth.json, "loads", too_deep)
    assert error_reason(_body({"detail": "x"})) == (None, None)
    monkeypatch.undo()
    # And a real one, past this platform's limit.
    assert error_reason(b"[" * 200_000) == (None, None)


# ------------------------------------------------------- HTTP refusals, per call site


class _Refusing:
    """``urlopen`` that answers with ``status`` and ``payload`` (``{path suffix: (status, payload)}``)."""

    def __init__(self, routes: dict, ok: dict | None = None) -> None:
        self.routes, self.ok, self.urls = routes, ok or {}, []

    def __call__(self, http_request, timeout=None, context=None):
        url = http_request.full_url
        self.urls.append(url.rsplit("/", 1)[-1])
        for suffix, payload in self.ok.items():
            if url.split("?", 1)[0].endswith(suffix):
                return _Ok(_body(payload))
        for suffix, (status, payload) in self.routes.items():
            if url.split("?", 1)[0].endswith(suffix):
                if callable(payload):
                    payload = payload()
                raise runtime_auth.error.HTTPError(
                    url, status, "refused", {"Set-Cookie": "auth_token=cookie-secret"},
                    payload if hasattr(payload, "read") else io.BytesIO(_body(payload)),
                )
        raise AssertionError(url)


class _Ok(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _authorization() -> AcpBackendAuthorization:
    return AcpBackendAuthorization(backend_url=BACKEND, grant=GRANT, acp_token=TOKEN)


def _assert_absent(secret: str, *texts: object) -> None:
    for text in texts:
        assert secret not in str(text), text


def test_a_refused_model_call_keeps_and_logs_the_backends_reason(monkeypatch, caplog):
    monkeypatch.setattr(runtime_auth.request, "urlopen", _Refusing({"/inference": (403, ENROLLMENT)}))

    with caplog.at_level(logging.WARNING, logger="code4me2_agent.runtime_auth"):
        with pytest.raises(AcpAuthorizationFailure) as refused:
            _authorization().managed_inference(run_id="r", session_id="s", model_request={"messages": []})

    failure = refused.value
    assert (failure.status_code, failure.reason_code) == (403, "ENROLLMENT_NOT_ACTIVE")
    assert failure.reason == "ENROLLMENT_NOT_ACTIVE: this account has no active study enrollment"
    # The exception's text names the code only; the server's words are logged.
    assert str(failure) == "Code4Me ACP authorized request was rejected (HTTP 403: ENROLLMENT_NOT_ACTIVE)."
    [record] = caplog.records
    assert "HTTP status 403" in record.getMessage()
    assert "reason=ENROLLMENT_NOT_ACTIVE: this account has no active study enrollment" in record.getMessage()
    _assert_absent("cookie-secret", caplog.text)


def test_a_401_is_still_an_expired_session_and_a_5xx_still_a_server_failure(monkeypatch):
    monkeypatch.setattr(runtime_auth.request, "urlopen", _Refusing({"/runs": (401, {"message": "expired"})}))
    with pytest.raises(AcpSessionExpired) as expired:
        _authorization().authorized_json_request("POST", "/api/acp/runs", {})
    assert (expired.value.status_code, expired.value.reason) == (401, "expired")

    upstream = {"error": {"message": "The model provider could not be reached (ConnectError). Try again shortly.",
                          "type": "upstream_unavailable", "code": 502}}
    monkeypatch.setattr(runtime_auth.request, "urlopen", _Refusing({"/inference": (502, upstream)}))
    with pytest.raises(AcpAuthorizationFailure) as failed:
        _authorization().authorized_json_request("POST", "/api/acp/inference", {})
    assert str(failed.value) == (
        "The Code4Me server or its model provider failed (HTTP 502: upstream_unavailable). Try again shortly."
    )
    assert failed.value.reason.startswith("upstream_unavailable: The model provider could not be reached")


def _managed_provider(managed_request) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        kind="managed_backend", base_url="http://backend", model="m", api_key_env="",
        timeout_seconds=5.0, tool_definitions=[], managed_request=managed_request, retry_policy=FAST,
    )


def _model_call(managed_request) -> ProviderRequestFailed:
    with pytest.raises(ProviderRequestFailed) as failed:
        _managed_provider(managed_request).generate([{"role": "user", "content": "hi"}], run_id="r")
    return failed.value


def _participant_and_telemetry(failed: ProviderRequestFailed) -> tuple[str, str]:
    return _provider_error_text(failed), _model_failure_details(failed, started_at=0.0, purpose="turn")[0]["error_message"]


@STYLES
def test_the_inference_call_never_repeats_its_token(monkeypatch, caplog, secrets_):
    token = secrets_["token"]
    monkeypatch.setattr(runtime_auth.request, "urlopen", _Refusing({"/inference": (403, _echo(token))}))
    authorization = AcpBackendAuthorization(backend_url=BACKEND, grant=secrets_["grant"], acp_token=token)

    with caplog.at_level(logging.DEBUG):
        failed = _model_call(authorization.managed_inference)

    participant, telemetry = _participant_and_telemetry(failed)
    assert (failed.status_code, failed.attempts, failed.reason_code) == (403, 1, None)
    assert participant.startswith("The model service refused this request (HTTP 403). Nothing further")
    assert "reason=we saw [redacted] here and [redacted] there" in caplog.text  # logged, without it
    _assert_absent(token, caplog.text, failed, failed.__cause__, participant, telemetry)


@STYLES
@pytest.mark.parametrize("site", ["exchange", "validate", "agent_config"])
def test_grant_validation_and_agent_config_never_repeat_their_secret(monkeypatch, caplog, site, secrets_):
    path, secret = {
        "exchange": ("/session/exchange", secrets_["grant"]),
        "validate": ("/session/validate-or-refresh", secrets_["token"]),
        "agent_config": ("/agent-config", secrets_["token"]),
    }[site]
    monkeypatch.setattr(runtime_auth.request, "urlopen", _Refusing({path: (403, _echo(secret))}))
    authorization = AcpBackendAuthorization(
        backend_url=BACKEND, grant=secrets_["grant"], acp_token=secrets_["token"]
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AcpAuthorizationFailure) as refused:
            if site == "exchange":
                authorization._post("/api/acp/session/exchange", {"grant": secrets_["grant"]})
            elif site == "validate":
                authorization.validate()
            else:
                authorization._get("/api/acp/agent-config")

    failure = refused.value
    # The reason is kept and logged; the classification is the one it always had.
    assert failure.status_code is None and failure.reason == "we saw [redacted] here and [redacted] there"
    assert failure.reason_code is None
    assert "HTTP status 403" in caplog.text and "reason=we saw [redacted] here" in caplog.text
    _assert_absent(secret, caplog.text, failure, failure.reason, failure.reason_code)


# --------------------------------------------- re-authentication of a model call


def _reauthenticating(monkeypatch, *, routes: dict, ok: dict | None = None, grant=None, secrets_=RANDOM):
    """A managed authorization whose model call gets 401, so it re-authenticates."""
    backend = _Refusing({"/inference": (401, {"message": "expired"}), **routes}, ok)
    monkeypatch.setattr(runtime_auth.request, "urlopen", backend)
    bridge = runtime_auth.PluginBridge("http://127.0.0.1:1", secrets_["capability"], Path("/tmp/bridge.json"))
    monkeypatch.setattr(runtime_auth, "discover_plugin_bridge", lambda workspace: bridge)
    monkeypatch.setattr(
        runtime_auth, "_loopback_urlopen",
        grant or (lambda request_, timeout=None, context=None: _Ok(_body({"backend_url": BACKEND, "grant": secrets_["grant"]}))),
    )
    authorization = runtime_auth.ManagedBridgeAuthorization()
    authorization._workspace_root = Path("/tmp")
    authorization._backend_url, authorization._acp_token = BACKEND, secrets_["token"]
    return authorization, backend


def _record_sleeps(monkeypatch) -> list[float]:
    """The retry loop's pauses (``sleep_fn`` is bound when ``_call_with_retries`` is defined)."""
    sleeps: list[float] = []
    monkeypatch.setitem(adapters_module._call_with_retries.__kwdefaults__, "sleep_fn", sleeps.append)
    return sleeps


HEAD_REAUTH_TEXT = (
    "I couldn't reach the model service (The managed model request failed: Code4Me ACP "
    "authorization request was rejected.; 1 attempt). Nothing further was changed; please send your "
    "message again."
)


@pytest.mark.parametrize("status", [503, 429, 408, 409, 403])
def test_a_refused_reauthentication_is_tried_once_as_before(monkeypatch, status):
    # At HEAD (before the reason was kept) this was one attempt with this text, no pause.
    sleeps = _record_sleeps(monkeypatch)
    authorization, backend = _reauthenticating(monkeypatch, routes={"/session/exchange": (status, {"detail": "down"})})

    failed = _model_call(authorization.managed_inference)

    assert (failed.attempts, failed.status_code, failed.reason_code) == (1, None, None)
    assert _provider_error_text(failed) == HEAD_REAUTH_TEXT
    assert backend.urls == ["inference", "exchange"] and sleeps == []


@STYLES
@pytest.mark.parametrize("site", ["bridge", "exchange", "agent_config"])
def test_a_reauthentication_never_repeats_its_secrets(monkeypatch, caplog, site, secrets_):
    secret = {"bridge": secrets_["capability"], "exchange": secrets_["grant"], "agent_config": secrets_["new_token"]}[site]
    routes, ok, grant = {}, {}, None
    if site == "bridge":
        def grant(request_, timeout=None, context=None):  # noqa: F811 - the bridge refuses
            raise runtime_auth.error.HTTPError(
                "http://127.0.0.1:1/v1/grant", 401, "refused", {},
                io.BytesIO(_body({"error": {"code": secret, "message": f"we saw {secret} here"}})),
            )
    elif site == "exchange":
        routes["/session/exchange"] = (403, _echo(secret))
    else:
        ok["/session/exchange"] = {"acp_token": secret, "project_id": "p", "workspace": "/tmp"}
        routes["/agent-config"] = (403, _echo(secret))
    authorization, _ = _reauthenticating(monkeypatch, routes=routes, ok=ok, grant=grant, secrets_=secrets_)

    with caplog.at_level(logging.DEBUG):
        failed = _model_call(authorization.managed_inference)

    participant, telemetry = _participant_and_telemetry(failed)
    assert failed.attempts == 1 and failed.status_code is None
    assert "reason=we saw [redacted] here" in caplog.text
    for value in secrets_.values():
        _assert_absent(value, caplog.text, failed, participant, telemetry)


# ------------------------------------------------------------ the SDK (direct) path


def _direct_provider(monkeypatch, api_key: str, status: int, body) -> OpenAICompatibleProvider:
    from openai import OpenAI

    monkeypatch.setenv("CODE4ME_TEST_PROVIDER_KEY", api_key)
    provider = OpenAICompatibleProvider(
        kind="openai", base_url="http://model.test", model="m", api_key_env="CODE4ME_TEST_PROVIDER_KEY",
        timeout_seconds=5.0, tool_definitions=[], retry_policy=FAST,
    )
    client = OpenAI(api_key="x", base_url="http://model.test/v1", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body))))
    monkeypatch.setattr(provider, "_client", lambda: client)
    return provider


@STYLES
def test_a_direct_provider_never_repeats_its_api_key(monkeypatch, caplog, secrets_):
    key = secrets_["api_key"]
    body = {"error": {"code": key, "type": key, "message": f"Incorrect API key provided: {key}. Bearer {key}"}}
    provider = _direct_provider(monkeypatch, key, 401, body)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ProviderRequestFailed) as error_:
            provider.generate([{"role": "user", "content": "hi"}])

    failed = error_.value
    participant, telemetry = _participant_and_telemetry(failed)
    assert (failed.status_code, failed.reason_code) == (401, None)
    assert str(failed) == (
        "The model request failed with HTTP 401: Incorrect API key provided: [redacted]. [redacted]"
    )
    assert participant.startswith("The model service refused this request (HTTP 401). Nothing further")
    _assert_absent(key, caplog.text, failed, participant, telemetry)


def test_an_unsupported_provider_kind_still_fails_as_a_provider_failure():
    provider = OpenAICompatibleProvider(
        kind="bogus", base_url="http://x", model="m", api_key_env="", timeout_seconds=1.0,
        tool_definitions=[], retry_policy=RetryPolicy(max_attempts=1),
    )

    with pytest.raises(ProviderRequestFailed, match="Unsupported provider kind: bogus"):
        provider.generate([{"role": "user", "content": "hi"}])


# --------------------------------------------------------------- unreadable bodies


def test_a_deeply_nested_error_body_keeps_every_refusal_path(monkeypatch, caplog):
    monkeypatch.setattr(runtime_auth, "_REASON_BODY_BYTES", 200_000)
    deep = b"[" * 200_000
    monkeypatch.setattr(runtime_auth.request, "urlopen", _Refusing({
        "/validate-or-refresh": (403, deep), "/agent-config": (403, deep), "/inference": (503, deep),
    }))

    authorization = _authorization()
    with caplog.at_level(logging.DEBUG, logger="code4me2_agent.runtime_auth"):
        with pytest.raises(AcpAuthorizationFailure):
            authorization.validate()
    assert authorization._acp_token is None  # cleared, as for any refusal
    # Logged by type only (RecursionError, or ValueError where the parser stops first).
    assert "An error body's reason could not be read (" in caplog.text and "[[[" not in caplog.text
    with pytest.raises(AcpAuthorizationFailure):
        _authorization()._get("/api/acp/agent-config")
    sleeps = _record_sleeps(monkeypatch)
    calls = []

    def inference(**kwargs):
        calls.append(1)
        return _authorization().managed_inference(**kwargs)

    failed = _model_call(inference)
    assert (len(calls), failed.attempts, failed.status_code) == (4, 4, 503)  # still retried
    assert len(sleeps) >= 3  # the pause hook is live (and empty above for a reason)


def test_a_reader_that_cannot_start_never_breaks_the_refusal(monkeypatch):
    class NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(runtime_auth, "Thread", NoThread)
    live = runtime_auth._reason_readers_live
    backend = _Refusing({"/validate-or-refresh": (403, ENROLLMENT), "/session/exchange": (403, ENROLLMENT)})
    monkeypatch.setattr(runtime_auth.request, "urlopen", backend)
    authorization = _authorization()

    with pytest.raises(AcpAuthorizationFailure) as refused:
        authorization.authenticate()

    assert authorization._acp_token is None and backend.urls == ["validate-or-refresh", "exchange"]
    assert refused.value.reason is None  # no body read
    assert runtime_auth._reason_readers_live == live  # its slot is given back


class _Slow(io.RawIOBase):
    """A response body that trickles ``step`` bytes per read, or stalls until released."""

    def __init__(self, release: threading.Event, *, trickle: float | None = None) -> None:
        self.release, self.trickle = release, trickle

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.trickle is None:
            self.release.wait(10)
            return 0
        time.sleep(self.trickle)
        buffer[:1] = b" "
        return 1


def _readers() -> int:
    return sum(t.name == "code4me-error-body" and t.is_alive() for t in threading.enumerate())


def test_a_stalled_error_body_is_given_up_on(monkeypatch, caplog):
    monkeypatch.setattr(runtime_auth, "_REASON_READ_SECONDS", 0.2)
    release = threading.Event()
    monkeypatch.setattr(runtime_auth.request, "urlopen",
                        _Refusing({"/inference": (503, lambda: io.BufferedReader(_Slow(release)))}))
    started = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING, logger="code4me2_agent.runtime_auth"):
            with pytest.raises(AcpAuthorizationFailure) as failed:
                _authorization().managed_inference(run_id="r", session_id="s", model_request={})
        elapsed = time.monotonic() - started
        # Once a read has hit its deadline, bodies go unread for a while: no new reader.
        with pytest.raises(AcpAuthorizationFailure):
            _authorization().managed_inference(run_id="r", session_id="s", model_request={})
        assert _readers() == 1
    finally:
        release.set()

    assert elapsed < 2.0
    assert (failed.value.status_code, failed.value.reason) == (503, None)
    assert "reason=(none given)" in caplog.text


def test_a_trickling_error_body_ends_its_reader_at_the_deadline(monkeypatch):
    monkeypatch.setattr(runtime_auth, "_REASON_READ_SECONDS", 0.2)
    body = io.BufferedReader(_Slow(threading.Event(), trickle=0.02), buffer_size=1)
    refusal = runtime_auth.error.HTTPError("https://b/x", 503, "x", {}, body)

    started = time.monotonic()
    assert runtime_auth._read_error_body(refusal) == b""  # incomplete by the deadline
    assert time.monotonic() - started < 1.0
    time.sleep(0.1)
    assert _readers() == 0  # it stopped at its next piece, not at the end of the body
    assert runtime_auth._reason_reads_skipped_until > time.monotonic()


def test_stalled_readers_are_capped(monkeypatch):
    monkeypatch.setattr(runtime_auth, "_REASON_READ_SECONDS", 0.05)
    monkeypatch.setattr(runtime_auth, "_REASON_SKIP_SECONDS", 0.0)
    monkeypatch.setattr(runtime_auth, "_REASON_READERS_MAX", 2)
    release = threading.Event()
    try:
        for _ in range(5):
            refusal = runtime_auth.error.HTTPError("https://b/x", 503, "x", {}, io.BufferedReader(_Slow(release)))
            assert runtime_auth._read_error_body(refusal) == b""
        assert _readers() == 2
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while _readers() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert _readers() == 0 and runtime_auth._reason_readers_live == 0


# ------------------------------------------------------------- participant wording


def _failed(failure: BaseException) -> ProviderRequestFailed:
    def managed_request(*, run_id, session_id, model_request):
        raise failure

    return _model_call(managed_request)


def test_a_refused_model_call_tells_the_participant_it_was_refused():
    reason = "ENROLLMENT_NOT_ACTIVE: this account has no active study enrollment"
    failed = _failed(
        AcpAuthorizationFailure("x", status_code=403, reason_code="ENROLLMENT_NOT_ACTIVE", reason=reason)
    )

    assert (failed.status_code, failed.attempts, failed.reason_code) == (403, 1, "ENROLLMENT_NOT_ACTIVE")
    text, telemetry = _participant_and_telemetry(failed)
    assert text == (
        "The model service refused this request (HTTP 403: ENROLLMENT_NOT_ACTIVE). Nothing further "
        "was changed. Sending the message again is unlikely to help; please let the research team know."
    )
    # Telemetry's existing error field carries the code; no new field.
    assert telemetry == "The managed model request failed with HTTP 403 (ENROLLMENT_NOT_ACTIVE)."
    payload, metrics = _model_failure_details(failed, started_at=0.0, purpose="turn")
    assert set(payload) == {"call_purpose", "error_type", "error_message"}
    assert set(metrics) == {"duration_ms", "status_code", "attempts"}


def test_a_refusal_without_a_reason_and_a_budget_refusal():
    assert _provider_error_text(_failed(AcpAuthorizationFailure("x", status_code=401))).startswith(
        "The model service refused this request (HTTP 401). Nothing further was changed."
    )
    budget = _failed(AcpAuthorizationFailure("x", status_code=402, reason_code="quota_exhausted", reason="quota_exhausted: used up"))
    assert _provider_error_text(budget).startswith("The model service refused this request (HTTP 402: quota_exhausted).")


@pytest.mark.parametrize("status", [400, 413, 422])
def test_other_client_errors_keep_heads_wording_on_both_paths(monkeypatch, status):
    head = (
        f"I couldn't reach the model service (HTTP {status} after 1 attempt). Nothing further was "
        "changed; please send your message again."
    )
    managed = _failed(AcpAuthorizationFailure("x", status_code=status, reason_code="model_not_found"))
    direct = _direct_provider(monkeypatch, API_KEY, status, {"error": {"message": "context length exceeded", "code": "context_length_exceeded"}})
    with pytest.raises(ProviderRequestFailed) as error_:
        direct.generate([{"role": "user", "content": "hi"}])

    assert _provider_error_text(managed) == head
    assert _provider_error_text(error_.value) == head


def test_a_404_is_not_worth_sending_again_on_both_paths(monkeypatch):
    # Issue 20 (F4): a model that no longer exists answers 404 on every attempt; until
    # then this status kept "please send your message again" (HEAD's wording above).
    managed = _failed(AcpAuthorizationFailure("x", status_code=404, reason_code="model_not_found"))
    direct = _direct_provider(monkeypatch, API_KEY, 404, {"error": {"message": "No endpoints found", "code": "not_found"}})
    with pytest.raises(ProviderRequestFailed) as error_:
        direct.generate([{"role": "user", "content": "hi"}])

    assert _provider_error_text(managed) == (
        "The model service refused this request (HTTP 404: model_not_found). Nothing further was changed. "
        "Sending the message again is unlikely to help; please let the research team know."
    )
    assert _provider_error_text(error_.value).startswith("The model service refused this request (HTTP 404")
    assert (managed.attempts, error_.value.attempts) == (1, 1)


@pytest.mark.parametrize(
    ("failure", "start"),
    [
        (AcpAuthorizationFailure("x", status_code=503, reason="upstream_unavailable"), "I couldn't reach the model service (HTTP 503 after 4 attempts)"),
        (AcpAuthorizationFailure("x", status_code=429, reason_code="rate_limited"), "I couldn't reach the model service (HTTP 429 after 4 attempts)"),
        (AcpAuthorizationFailure("x", transient=True), "I couldn't reach the model service (The managed model request failed: x; 4 attempts)"),
    ],
)
def test_unreachable_and_retried_failures_keep_their_wording_and_retries(failure, start):
    text = _provider_error_text(_failed(failure))

    assert text.startswith(start) and text.endswith("please send your message again.")
