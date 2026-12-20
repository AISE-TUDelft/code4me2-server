"""``code4me2-agent --probe-backend`` against loopback servers (issue 07, P4).

Every server here listens on 127.0.0.1 only; nothing leaves the machine.
"""

from __future__ import annotations

import datetime
import ipaddress
import json
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from code4me2_agent import cli, edge_probe, tls
from code4me2_agent._build_version import RUNTIME_VERSION

BUILD = "0123456789abcdef0123456789abcdef01234567"
HEALTH = {"status": "ok", "checks": {"database": "ok", "redis": "ok"}, "build": BUILD}
FIELDS = {"blocked_by_edge", "build", "elapsed_seconds", "error", "http_status", "runtime_version",
          "server_header", "status"}


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    # urllib honours proxy settings (as the runtime does); loopback tests must not go through one.
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")


class Server:
    """A loopback HTTP(S) server answering every request with one fixed response; records the requests."""

    def __init__(self, status: int, body: bytes, *, content_type: str = "application/json",
                 server: str = "cloudflare", tls_context: Optional[ssl.SSLContext] = None,
                 headers: Optional[Dict[str, str]] = None) -> None:
        self.requests: List[Dict[str, object]] = []
        recorder = self
        extra_headers = dict(headers or {})

        class Handler(BaseHTTPRequestHandler):
            server_version = server
            sys_version = ""

            def log_message(self, *args):  # noqa: D401 - silence
                return

            def do_GET(self):  # noqa: N802
                recorder.requests.append({"path": self.path, "headers": dict(self.headers.items())})
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for name, value in extra_headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

        class Quiet(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):  # a refused TLS handshake is expected
                return

        self.httpd = Quiet(("127.0.0.1", 0), Handler)
        if tls_context is not None:
            self.httpd.socket = tls_context.wrap_socket(self.httpd.socket, server_side=True)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return int(self.httpd.server_address[1])

    def url(self, scheme: str = "http", path: str = "") -> str:
        return f"{scheme}://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def serve():
    servers: List[Server] = []

    def start(*args, **kwargs) -> Server:
        server = Server(*args, **kwargs)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


def probe(url: str, timeout: float = 5.0) -> Tuple[dict, int]:
    result, code = edge_probe.probe_backend(url, timeout=timeout)
    assert set(result) == FIELDS
    assert result["runtime_version"] == RUNTIME_VERSION
    return result, code


def test_200_from_the_backend_is_ok_and_names_the_build(serve):
    server = serve(200, json.dumps(HEALTH).encode())
    result, code = probe(server.url(path="/prefix/"))
    assert code == 0
    assert {key: result[key] for key in ("status", "http_status", "build", "server_header", "blocked_by_edge",
                                         "error")} == {"status": "ok", "http_status": 200, "build": BUILD,
                                                       "server_header": "cloudflare", "blocked_by_edge": False,
                                                       "error": None}
    assert result["elapsed_seconds"] >= 0
    request = server.requests[0]
    assert request["path"] == "/prefix/api/health"
    headers = {key.lower(): value for key, value in request["headers"].items()}
    assert headers["user-agent"] == tls.USER_AGENT  # the runtime's own name, never Python-urllib
    assert "authorization" not in headers and "cookie" not in headers


def test_a_health_document_without_a_build_reports_null(serve):
    server = serve(200, json.dumps({"status": "ok", "checks": {}, "build": None}).encode())
    result, code = probe(server.url())
    assert (code, result["status"], result["build"]) == (0, "ok", None)


def test_403_with_error_code_1010_is_an_edge_block(serve):
    server = serve(403, b"error code: 1010", content_type="text/plain; charset=UTF-8")
    result, code = probe(server.url())
    assert code == 1
    assert (result["status"], result["http_status"], result["blocked_by_edge"]) == ("edge_blocked", 403, True)
    assert "1010" in result["error"]


def test_a_403_from_the_backend_itself_is_no_edge_block(serve):
    server = serve(403, json.dumps({"detail": "Forbidden"}).encode(), server="uvicorn")
    result, code = probe(server.url())
    assert (code, result["status"], result["blocked_by_edge"], result["server_header"]) == (
        1, "http_error", False, "uvicorn")


def test_502_is_an_http_error(serve):
    server = serve(502, b"<html><body>502 Bad Gateway</body></html>", content_type="text/html")
    result, code = probe(server.url())
    assert (code, result["status"], result["http_status"], result["blocked_by_edge"]) == (1, "http_error", 502, False)


def test_a_degraded_backend_is_not_ok_but_still_names_its_build(serve):
    server = serve(503, json.dumps({**HEALTH, "status": "degraded"}).encode())
    result, code = probe(server.url())
    assert (code, result["status"], result["build"]) == (1, "http_error", BUILD)


def test_a_200_that_is_not_the_health_document_is_not_the_backend(serve):
    server = serve(200, b"<!doctype html><title>Code4Me</title>", content_type="text/html")
    result, code = probe(server.url())
    assert (code, result["status"]) == (1, "not_backend")


def test_tls_to_a_server_that_speaks_plain_http_is_a_tls_error(serve):
    server = serve(200, json.dumps(HEALTH).encode())
    result, code = probe(server.url("https"))
    assert (code, result["status"], result["http_status"]) == (1, "tls_error", None)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_is_reported_and_never_followed(serve, status):
    # A captive portal or a misconfigured edge must not lead the probe to some other healthy endpoint.
    elsewhere = serve(200, json.dumps(HEALTH).encode())
    server = serve(status, b"", headers={"Location": elsewhere.url(path="/api/health")})
    result, code = probe(server.url())
    assert (code, result["status"], result["http_status"]) == (1, "http_error", status)
    assert "not followed" in result["error"]
    assert elsewhere.requests == []


def test_the_probe_uses_the_runtimes_tls_context(serve, tmp_path, monkeypatch):
    # Trusting the self-signed certificate only through the patched context proves that context is the one used.
    server_context, cert_path = _self_signed(tmp_path, with_path=True)
    server = serve(200, json.dumps(HEALTH).encode(), tls_context=server_context)
    trusting = ssl.create_default_context(cafile=str(cert_path))
    monkeypatch.setattr(edge_probe, "https_context", lambda: trusting)
    result, code = probe(server.url("https"))
    assert (code, result["status"], result["build"]) == (0, "ok", BUILD)


def _self_signed(directory: Path, *, with_path: bool = False):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                       critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return (context, cert_path) if with_path else context


def test_an_untrusted_certificate_is_a_tls_error(serve, tmp_path):
    server = serve(200, json.dumps(HEALTH).encode(), tls_context=_self_signed(tmp_path))
    result, code = probe(server.url("https"))
    assert (code, result["status"]) == (1, "tls_error")
    assert "CERTIFICATE_VERIFY_FAILED" in result["error"]
    assert server.requests == []  # verification failed before any request was sent


def test_a_server_that_never_answers_is_a_timeout():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)  # the kernel accepts the connection; nobody ever answers
    try:
        result, code = probe(f"http://127.0.0.1:{listener.getsockname()[1]}", timeout=0.5)
    finally:
        listener.close()
    assert (code, result["status"], result["http_status"]) == (1, "timeout", None)
    assert 0.4 <= result["elapsed_seconds"] < 5


def test_nothing_listening_is_a_connection_error():
    placeholder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    placeholder.bind(("127.0.0.1", 0))
    port = placeholder.getsockname()[1]
    placeholder.close()
    result, code = probe(f"http://127.0.0.1:{port}")
    assert (code, result["status"]) == (1, "connection_error")


@pytest.mark.parametrize("url", ["https://user:secret-password@127.0.0.1:1/", "ftp://127.0.0.1/",
                                 "https://127.0.0.1:1/?token=secret-token", "not a url", ""])
def test_an_invalid_or_credentialed_url_is_refused_without_a_request(url):
    result, code = probe(url)
    assert (code, result["status"], result["http_status"]) == (2, "invalid_url", None)
    assert "secret" not in json.dumps(result)


def test_the_cli_flag_prints_one_sorted_json_line(serve, capsys):
    server = serve(200, json.dumps(HEALTH).encode())
    with pytest.raises(SystemExit) as exited:
        cli.main(["--probe-backend", server.url()])
    assert exited.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    printed = json.loads(lines[0])
    assert lines[0] == json.dumps(printed, sort_keys=True)
    assert (printed["status"], printed["build"]) == ("ok", BUILD)


def test_the_cli_flag_exits_non_zero_on_an_edge_block(serve, capsys):
    server = serve(403, b"error code: 1010", content_type="text/plain")
    with pytest.raises(SystemExit) as exited:
        cli.main(["--probe-backend", server.url()])
    assert exited.value.code == 1
    assert json.loads(capsys.readouterr().out)["blocked_by_edge"] is True
