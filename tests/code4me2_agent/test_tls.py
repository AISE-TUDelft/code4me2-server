"""The agent verifies HTTPS backends even where the platform trust store is empty.

Regression for the packaged macOS runtime: its Python had no usable CA store,
so the grant exchange with an HTTPS backend failed with
``CERTIFICATE_VERIFY_FAILED`` and every chat reported "auth required".
"""

from __future__ import annotations

import ast
import json
import ssl
from pathlib import Path

import pytest

import code4me2_agent
from code4me2_agent import runtime_auth, telemetry, tls
from code4me2_agent.adapters import OpenAICompatibleProvider


def test_https_context_trusts_bundled_roots_when_the_platform_store_is_empty(monkeypatch):
    # What the packaged runtime's default context looks like: verifying, trusting nothing.
    monkeypatch.setattr(
        tls.ssl, "create_default_context", lambda *args, **kwargs: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    )
    tls.https_context.cache_clear()
    try:
        context = tls.https_context()
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is True
        assert context.cert_store_stats()["x509_ca"] > 0
    finally:
        tls.https_context.cache_clear()


def test_every_agent_urlopen_call_passes_the_tls_context():
    package = Path(code4me2_agent.__file__).parent
    calls, missing = 0, []
    for path in sorted(package.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name not in {"urlopen", "_loopback_urlopen"}:
                continue
            calls += 1
            if not any(keyword.arg == "context" for keyword in node.keywords):
                missing.append(f"{path.name}:{node.lineno}")
    # Five call sites: telemetry upload, authorized backend requests (model calls, managed
    # runs), the one JSON helper behind the grant exchange/validation and agent-config
    # requests (two call sites before they were merged), and two plugin-bridge loopback calls.
    assert calls >= 5
    assert missing == []


def test_telemetry_upload_uses_the_tls_context(monkeypatch):
    seen = {}

    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(http_request, timeout, context=None):
        seen["url"] = http_request.full_url
        seen["context"] = context
        return _Response()

    monkeypatch.setattr(telemetry.request, "urlopen", fake_urlopen)
    telemetry.upload_event_batch_http(
        {}, [], {}, ingest_url="https://backend.example/api/agent/ingest", timeout_seconds=1.0
    )
    assert seen["url"] == "https://backend.example/api/agent/ingest"
    assert seen["context"] is tls.https_context()


def test_backend_requests_name_the_agent_instead_of_python_urllib(monkeypatch):
    # The Cloudflare edge answers urllib's default ``Python-urllib/3.x`` with 403 (error 1010).
    agents = []

    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(http_request, timeout, context=None):
        agents.append(http_request.get_header("User-agent"))
        return _Response()

    monkeypatch.setattr(runtime_auth.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(telemetry.request, "urlopen", fake_urlopen)
    auth = runtime_auth.AcpBackendAuthorization(
        backend_url="https://backend.example", grant=None, acp_token="token"
    )
    auth._post("/api/acp/session/exchange", {"grant": "grant"})
    auth._get("/api/acp/agent-config")
    auth.authorized_json_request("POST", "/api/acp/runs", {})
    telemetry.upload_event_batch_http(
        {}, [], {}, ingest_url="https://backend.example/api/agent/ingest", timeout_seconds=1.0
    )
    assert tls.USER_AGENT.startswith("code4me2-agent/")
    assert agents == [tls.USER_AGENT] * 4


def test_backend_model_calls_name_the_agent_with_the_same_user_agent():
    provider = OpenAICompatibleProvider(
        kind="code4me_backend",
        base_url="https://backend.example",
        model="m",
        api_key_env="",
        timeout_seconds=5.0,
        auth_headers={"Authorization": "Bearer token"},
    )

    assert provider._headers()["User-Agent"] == tls.USER_AGENT


# ------------------------------------------------------------------ proxies


class _Recorder:
    """A local HTTP server that records each request line and answers ``answer`` as JSON."""

    def __init__(self, answer: dict, status: int = 200, headers: dict | None = None) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        self.requests: list[dict] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                recorder.requests.append(
                    {
                        "method": self.command,
                        "target": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "user_agent": self.headers.get("User-Agent"),
                        "body": self.rfile.read(length) if length else b"",
                    }
                )
                body = json.dumps(answer).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _answer

            def log_message(self, *args):
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def system_proxy(monkeypatch):
    """An HTTP proxy every ``urlopen`` must use (as a manual Windows proxy is), recording requests."""
    proxy = _Recorder({}, status=502)
    for name in ("no_proxy", "NO_PROXY", "HTTP_PROXY", "REQUEST_METHOD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", proxy.url)
    yield proxy
    proxy.close()


@pytest.fixture
def bridge():
    server = _Recorder({"protocol_version": "1", "backend_url": "https://backend.example", "grant": "g"})
    yield server
    server.close()


def test_the_ide_bridge_is_reached_directly_even_with_a_system_proxy(system_proxy, bridge, tmp_path, monkeypatch):
    # With a proxy configured, urllib sent bridge requests (and the bearer capability)
    # to the proxy: CPython's ``<local>`` bypass does not cover 127.0.0.1.
    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()
    records = tmp_path / "bridges"
    records.mkdir()
    record = records / "ide.json"
    record.write_text(
        json.dumps(
            {
                "protocol_version": "1",
                "workspaces": [str(workspace)],
                "base_url": bridge.url,
                "capability": "secret-capability",
            }
        ),
        encoding="utf-8",
    )
    record.chmod(0o600)
    monkeypatch.setenv("CODE4ME_BRIDGE_DIR", str(records))

    authorization = runtime_auth.ManagedBridgeAuthorization()
    authorization.prepare_workspace(workspace)

    assert authorization.backend_url == "https://backend.example"
    assert [(r["method"], r["target"]) for r in bridge.requests] == [
        ("GET", "/v1/status"),
        ("POST", "/v1/grant"),
    ]
    assert {r["authorization"] for r in bridge.requests} == {"Bearer secret-capability"}
    assert system_proxy.requests == []


def test_backend_requests_still_use_the_system_proxy_and_name_the_agent(system_proxy):
    auth = runtime_auth.AcpBackendAuthorization(
        backend_url="http://backend.example", grant=None, acp_token="token"
    )

    with pytest.raises(runtime_auth.AcpAuthorizationFailure):
        auth._get("/api/acp/agent-config")  # the recording proxy answers 502

    [proxied] = system_proxy.requests
    assert (proxied["method"], proxied["target"]) == ("GET", "http://backend.example/api/acp/agent-config")
    assert proxied["user_agent"] == tls.USER_AGENT


@pytest.mark.parametrize(("method", "status"), [("GET", 302), ("GET", 307), ("POST", 303)])
def test_the_ide_bridge_never_follows_a_redirect(method, status):
    # urllib follows these by default and forwards the Authorization header; the
    # plugin's bridge never redirects, so a redirect is refused instead.
    target = _Recorder({"protocol_version": "1"})
    redirecting = _Recorder({}, status=status, headers={"Location": f"{target.url}/v1/status"})
    try:
        bridge_request = runtime_auth.request.Request(
            f"{redirecting.url}/v1/grant",
            data=b"{}" if method == "POST" else None,
            headers={"Authorization": "Bearer secret-capability"},
            method=method,
        )
        with pytest.raises(runtime_auth.error.HTTPError) as refused:
            runtime_auth._loopback_urlopen(bridge_request, timeout=5.0, context=tls.https_context())
        assert refused.value.code == status
        bridge = runtime_auth.PluginBridge(redirecting.url, "secret-capability", Path("record.json"))
        assert runtime_auth._bridge_is_live(bridge) is False
        assert len(redirecting.requests) == 2 and target.requests == []
    finally:
        redirecting.close()
        target.close()
