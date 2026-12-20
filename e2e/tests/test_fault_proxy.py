"""Every fault-proxy mode against a stub backend that counts what it committed."""
from __future__ import annotations

import http.client
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from code4me_e2e.fault_proxy import FaultProxy, Rule

BATCHES = "/api/research/telemetry/batches"


class _Backend:
    """Commits every request it receives and answers 200 with what it saw."""

    def __init__(self) -> None:
        self.committed: list = []
        backend = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                return

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                backend.committed.append((self.command, self.path, body, self.headers.get("Host")))
                payload = json.dumps({"seen": len(backend.committed)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("X-Backend", "stub")
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _request(proxy: FaultProxy, method: str = "POST", path: str = BATCHES, body: bytes = b'{"batch":1}'):
    """(status, body) or the exception type the client saw."""
    connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    try:
        connection.request(method, path, body=body if method != "GET" else None,
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, response.read()
    except (ConnectionError, http.client.HTTPException, OSError) as error:
        return type(error).__name__, None
    finally:
        connection.close()


class FaultProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = _Backend()
        self.proxy = FaultProxy(self.backend.url).start()

    def tearDown(self) -> None:
        self.proxy.stop()
        self.backend.stop()

    def test_pass_forwards_the_request_and_the_response(self):
        status, body = _request(self.proxy, body=b'{"x":1}')
        self.assertEqual(200, status)
        self.assertEqual({"seen": 1}, json.loads(body))
        method, path, sent, host = self.backend.committed[0]
        self.assertEqual(("POST", BATCHES, b'{"x":1}'), (method, path, sent))
        self.assertEqual(self.backend.url.split("//")[1], host)
        self.assertEqual({"pass": 1}, self.proxy.counts())

    def test_drop_request_never_reaches_the_backend(self):
        self.proxy.add(Rule("drop_request", path_prefix=BATCHES, count=1))
        status, _ = _request(self.proxy)
        self.assertNotIsInstance(status, int)  # the client saw a closed connection
        self.assertEqual([], self.backend.committed)
        self.assertEqual(200, _request(self.proxy)[0])  # used up after one
        self.assertEqual(1, len(self.backend.committed))

    def test_drop_response_commits_on_the_backend_but_the_client_sees_nothing(self):
        self.proxy.add(Rule("drop_response", path_prefix=BATCHES, count=1))
        status, _ = _request(self.proxy)
        self.assertNotIsInstance(status, int)
        self.assertEqual(1, len(self.backend.committed))  # the server committed
        self.assertEqual([200], [entry.upstream_status for entry in self.proxy.log])
        self.assertEqual([None], [entry.client_status for entry in self.proxy.log])
        # The client's retry reaches the backend a second time.
        self.assertEqual(200, _request(self.proxy)[0])
        self.assertEqual(2, len(self.backend.committed))

    def test_status_answers_for_the_next_n_requests_then_recovers(self):
        self.proxy.add(Rule("status", status=524, path_prefix=BATCHES, count=2))
        self.proxy.add(Rule("status", status=502, path_prefix=BATCHES, count=1))
        self.proxy.add(Rule("status", status=503, path_prefix=BATCHES, count=1))
        statuses = [_request(self.proxy)[0] for _ in range(5)]
        self.assertEqual([524, 524, 502, 503, 200], statuses)
        self.assertEqual(1, len(self.backend.committed))
        self.assertEqual({"status": 4, "pass": 1}, self.proxy.counts())

    def test_delay_holds_the_request_before_forwarding(self):
        self.proxy.add(Rule("delay", delay_seconds=0.4, count=1))
        started = time.monotonic()
        self.assertEqual(200, _request(self.proxy)[0])
        self.assertGreaterEqual(time.monotonic() - started, 0.4)
        self.assertEqual(1, len(self.backend.committed))

    def test_offline_drops_everything_for_a_period_then_comes_back(self):
        self.proxy.add(Rule("offline", for_seconds=0.5))
        self.assertNotIsInstance(_request(self.proxy)[0], int)
        self.assertNotIsInstance(_request(self.proxy, "GET", "/api/health")[0], int)
        self.assertEqual([], self.backend.committed)
        time.sleep(0.6)
        self.assertEqual(200, _request(self.proxy)[0])
        self.assertEqual(1, len(self.backend.committed))

    def test_a_path_rule_leaves_other_routes_alone(self):
        self.proxy.add(Rule("status", status=503, path_prefix=BATCHES))
        self.assertEqual(200, _request(self.proxy, "GET", "/api/health")[0])
        self.assertEqual(503, _request(self.proxy)[0])
        self.assertEqual(503, _request(self.proxy, path=BATCHES + "?x=1")[0])
        self.assertEqual(["/api/health"], [path for _, path, _, _ in self.backend.committed])
        self.assertEqual({"status": 2}, self.proxy.counts(path_prefix=BATCHES))

    def test_a_method_rule_only_matches_that_method(self):
        self.proxy.add(Rule("drop_request", method="POST"))
        self.assertEqual(200, _request(self.proxy, "GET", "/api/health")[0])
        self.assertNotIsInstance(_request(self.proxy)[0], int)

    def test_a_dead_backend_is_a_502_from_the_proxy(self):
        self.backend.stop()
        status, _ = _request(self.proxy)
        self.assertEqual(502, status)
        self.assertEqual(["pass:upstream_unreachable"], [entry.action for entry in self.proxy.log])

    def test_invalid_rules_are_refused(self):
        with self.assertRaises(ValueError):
            Rule("explode")
        with self.assertRaises(ValueError):
            Rule("status", count=0)
        with self.assertRaises(ValueError):
            FaultProxy("https://example.com")


class OneProxyImplementationTests(unittest.TestCase):
    """Issue 21 (readiness issue 10): the fault proxy is the edge double's plain profile, not a second proxy."""

    def test_the_fault_proxy_is_the_edge_double_with_the_plain_profile(self):
        from code4me_e2e import fault_proxy
        from doubles import edge

        self.assertTrue(issubclass(FaultProxy, edge.EdgeDouble))
        self.assertIs(edge.Rule, Rule)
        self.assertIs(edge.Exchange, fault_proxy.Exchange)
        self.assertIs(edge.MODES, fault_proxy.MODES)
        proxy = FaultProxy("http://127.0.0.1:9")
        self.assertEqual("plain", proxy.profile)
        self.assertEqual("cloudflare", FaultProxy("http://127.0.0.1:9", profile="cloudflare").profile)

    def test_the_plain_profile_adds_no_edge_behaviour(self):
        backend = _Backend()
        self.addCleanup(backend.stop)
        with FaultProxy(backend.url) as proxy:
            connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
            try:
                connection.request("GET", "/api/health", headers={"User-Agent": "Python-urllib/3.12"})
                response = connection.getresponse()
                response.read()
            finally:
                connection.close()
        self.assertEqual(200, response.status, "no standing User-Agent block")
        self.assertIsNone(response.getheader("CF-RAY"))
        self.assertEqual("stub", response.getheader("X-Backend"))
        self.assertEqual({"pass": 1}, proxy.counts())

    def test_the_upstream_must_be_loopback(self):
        for upstream in ("http://example.com", "http://10.0.0.1:8008", "http://127.0.0.1:8008/api"):
            with self.subTest(upstream), self.assertRaises(ValueError):
                FaultProxy(upstream)
        FaultProxy("http://localhost:28008")  # the stack's default base_url


if __name__ == "__main__":
    unittest.main()
