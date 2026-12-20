"""The Cloudflare-like edge double, pinned against a small loopback origin written here.

Every test waits on events, never on a race: an origin that must still be busy blocks on an event
the test sets, and timeouts under test are sub-second with generous upper bounds for slow runners.
"""
from __future__ import annotations

import ast
import collections
import http.client
import inspect
import json
import re
import socket
import socketserver
import sys
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from dataclasses import fields
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from doubles import edge as edge_module
from doubles import fixtures
from doubles.edge import EdgeDouble, Exchange, Rule

WAIT = 10.0  # upper bound for anything that should take milliseconds
UA = "edge-test/1"
_STARTED: List[float] = []


def setUpModule() -> None:
    _STARTED.append(time.monotonic())


def tearDownModule() -> None:  # INV6: the whole file stays well under 30 s, even on a slow runner
    elapsed = time.monotonic() - _STARTED[0]
    if elapsed > 30.0:
        raise AssertionError(f"test_doubles_edge took {elapsed:.1f} s; the budget is 30 s")


class _Origin:
    """A loopback origin; it records what reached it, and the tests hold it busy with events."""

    #: Larger than any loopback socket buffers, so only a reader that reads to the end lets it complete.
    BIG = 16 * 1024 * 1024

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.completed: List[str] = []
        self.release = threading.Event()
        self.next_event = threading.Event()
        self._lock = threading.Lock()
        self._done = threading.Condition(self._lock)
        origin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                return

            def version_string(self) -> str:
                return "origin-test"

            def _reply(self, status: int, body: bytes, extra: Tuple[Tuple[str, str], ...] = (),
                       content_type: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                for name, value in extra:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                route = self.path.split("?", 1)[0]
                seen = {"method": self.command, "path": self.path, "body": body,
                        "headers": {name.lower(): value for name, value in self.headers.items()}}
                with origin._lock:
                    origin.requests.append(seen)
                if route == "/slow":
                    origin.release.wait(WAIT)
                    self._reply(200, b'{"slow": "done"}')
                elif route == "/slow-big":
                    origin.release.wait(WAIT)
                    self._reply(200, b"x" * origin.BIG, content_type="application/octet-stream")
                elif route == "/sse":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"data: one\n\n")
                    self.wfile.flush()
                    origin.next_event.wait(WAIT)
                    self.wfile.write(b"data: two\n\n")
                    self.wfile.flush()
                elif route == "/hop":
                    self._reply(200, b"{}", (("Connection", "close, X-Hop-Out"), ("X-Hop-Out", "1"),
                                             ("Keep-Alive", "timeout=5"), ("X-Origin", "yes")))
                elif route == "/echo":
                    echoed = {"method": self.command, "path": self.path, "headers": seen["headers"],
                              "body": body.decode("utf-8")}
                    self._reply(201, json.dumps(echoed).encode())
                else:
                    self._reply(200, b'{"ok": true}', (("X-Origin", "yes"),))
                with origin._done:
                    origin.completed.append(route)
                    origin._done.notify_all()

            do_GET = do_POST = do_PUT = do_HEAD = _handle

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 64

            def server_bind(self) -> None:
                # HTTPServer.server_bind calls socket.getfqdn, which can stall on macOS.
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = str(self.server_address[0]), int(self.server_address[1])

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                        daemon=True)
        self._thread.start()

    def paths(self) -> List[str]:
        with self._lock:
            return [request["path"] for request in self.requests]

    def wait_completed(self, count: int) -> List[str]:
        """The routes whose response the origin finished writing, once there are ``count`` of them."""
        with self._done:
            self._done.wait_for(lambda: len(self.completed) >= count, WAIT)
            return list(self.completed)

    def stop(self) -> None:
        self.release.set()
        self.next_event.set()
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(WAIT)


def _request(url: str, path: str = "/ok", method: str = "GET", body: Optional[bytes] = None,
             headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], bytes]:
    """One request with http.client (no proxy settings apply); lower-cased response headers."""
    port = int(url.rsplit(":", 1)[1])
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=WAIT)
    try:
        connection.request(method, path, body=body, headers={"User-Agent": UA} if headers is None else headers)
        response = connection.getresponse()
        return response.status, {name.lower(): value for name, value in response.getheaders()}, response.read()
    finally:
        connection.close()


def _raw(port: int, request: bytes) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=WAIT)
    sock.sendall(request)
    return sock


def _read_until(sock: socket.socket, marker: bytes) -> bytes:
    data = b""
    while marker not in data:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    return data


def _read_to_eof(sock: socket.socket) -> bytes:
    data = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return data
        data += chunk


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class _EdgeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.origin = _Origin()
        self.addCleanup(self.origin.stop)

    def edge(self, **options: Any) -> EdgeDouble:
        edge = EdgeDouble(options.pop("upstream", self.origin.url), **options).start()
        self.addCleanup(edge.stop)
        return edge

    def assertDropped(self, edge: EdgeDouble, path: str = "/ok", **options: Any) -> None:
        with self.assertRaises((OSError, http.client.HTTPException)):
            _request(edge.url, path, **options)

    def assertIdle(self, edge: EdgeDouble) -> None:
        self.assertTrue(edge.wait_idle(WAIT), "the edge never became idle")


class LifecycleAndUpstreamTest(_EdgeTestCase):
    """E1, INV2: construction, lifecycle, and no path to anything but a loopback origin."""

    def test_signature_has_no_option_to_reach_another_host(self) -> None:
        parameters = inspect.signature(EdgeDouble).parameters
        self.assertEqual(["upstream", "host", "port", "upstream_timeout", "profile", "edge_timeout_seconds"],
                         list(parameters))
        defaults = {name: parameter.default for name, parameter in parameters.items() if name != "upstream"}
        self.assertEqual({"host": "127.0.0.1", "port": 0, "upstream_timeout": 60.0, "profile": "cloudflare",
                          "edge_timeout_seconds": 100.0}, defaults)

    def test_refuses_every_upstream_that_is_not_plain_http_on_loopback(self) -> None:
        refused = ["http://example.com", "http://api.code4me.me:80", "http://10.0.0.5:8000", "http://192.168.1.10",
                   "http://172.16.0.1:8008", "http://169.254.169.254", "http://0.0.0.0:8000", "http://[fe80::1]:80",
                   "https://127.0.0.1:8443", "ftp://127.0.0.1", "127.0.0.1:8000", "http://user:pw@127.0.0.1:8000",
                   "http://127.0.0.1:8000/api", "http://127.0.0.1:8000?x=1", "http://localhost.:80",
                   "http://127.0.0.1:99999"]
        for upstream in refused:
            with self.subTest(upstream=upstream), self.assertRaises(ValueError):
                EdgeDouble(upstream, profile="plain")
        for upstream in ("http://127.0.0.1:1", "http://127.9.8.7", "http://localhost:8000", "http://[::1]:8000",
                         "http://LOCALHOST:8000/"):
            with self.subTest(upstream=upstream):
                EdgeDouble(upstream, profile="plain")

    def test_a_connection_that_resolved_off_loopback_is_refused(self) -> None:
        class FakeSocket:
            def __init__(self, address: str) -> None:
                self.address = address

            def getpeername(self) -> Tuple[str, int]:
                return self.address, 80

        for address in ("127.0.0.1", "127.3.2.1", "::1", "::ffff:127.0.0.1"):
            edge_module._require_loopback_peer(FakeSocket(address))
        for address in ("10.0.0.5", "93.184.216.34", "::ffff:10.0.0.5", "2001:db8::1"):
            with self.subTest(address=address), self.assertRaises(OSError):
                edge_module._require_loopback_peer(FakeSocket(address))

    def test_bad_profile_and_timeouts_are_refused(self) -> None:
        for options in ({"profile": "akamai"}, {"upstream_timeout": 0}, {"edge_timeout_seconds": -1.0}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                EdgeDouble(self.origin.url, **options)

    def test_start_stop_context_manager_url_and_port(self) -> None:
        with EdgeDouble(self.origin.url, profile="plain") as edge:
            port = edge.port
            self.assertEqual(f"http://127.0.0.1:{port}", edge.url)
            self.assertIs(edge, edge.start())  # already running: the same server
            self.assertEqual(200, _request(edge.url)[0])
        with self.assertRaises(RuntimeError):
            _ = edge.port
        edge.stop()  # stopping twice is harmless
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=WAIT).close()

    def test_start_performs_no_reverse_name_lookup(self) -> None:
        def forbid(*_args: Any, **_kwargs: Any) -> str:
            raise AssertionError("EdgeDouble resolved a host name on bind")

        with patch.object(socket, "getfqdn", forbid), patch.object(socket, "gethostbyaddr", forbid):
            with EdgeDouble(self.origin.url, profile="plain") as edge:
                self.assertEqual(200, _request(edge.url)[0])


class SharedModesTest(_EdgeTestCase):
    """E2: the modes shared with the telemetry fault proxy, and rule matching."""

    def test_no_rule_forwards_method_path_body_and_headers_unchanged(self) -> None:
        edge = self.edge(profile="plain")
        status, headers, body = _request(edge.url, "/echo?a=1&b=2", "PUT", b'{"x": 1}',
                                         {"User-Agent": UA, "Authorization": "Bearer token-1",
                                          "Content-Type": "application/json", "X-Keep": "yes"})
        self.assertEqual(201, status)
        echoed = json.loads(body)
        self.assertEqual(("PUT", "/echo?a=1&b=2", '{"x": 1}'), (echoed["method"], echoed["path"], echoed["body"]))
        self.assertEqual("Bearer token-1", echoed["headers"]["authorization"])
        self.assertEqual("yes", echoed["headers"]["x-keep"])
        self.assertEqual("8", echoed["headers"]["content-length"])
        self.assertEqual(Exchange("PUT", "/echo", "pass", 201, 201, edge.log[0].at, UA), edge.log[0])

    def test_pass_rule_forwards(self) -> None:
        edge = self.edge(profile="plain")
        rule = edge.add(Rule("pass"))
        self.assertEqual(200, _request(edge.url)[0])
        self.assertEqual((1, {"pass": 1}, ["/ok"]), (rule.applied, edge.counts(), self.origin.paths()))

    def test_drop_request_closes_before_the_origin_sees_it(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("drop_request", path_prefix="/echo", count=1))
        self.assertDropped(edge, "/echo", method="POST", body=b"never")
        self.assertEqual(201, _request(edge.url, "/echo", "POST", b"second")[0])
        self.assertIdle(edge)
        self.assertEqual([b"second"], [request["body"] for request in self.origin.requests])
        dropped = edge.log[0]
        self.assertEqual(("drop_request", None, None), (dropped.action, dropped.upstream_status, dropped.client_status))

    def test_drop_response_after_the_origin_received_and_answered(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("drop_response", path_prefix="/echo"))
        self.assertDropped(edge, "/echo", method="POST", body=b"committed")
        self.assertIdle(edge)
        self.assertEqual([b"committed"], [request["body"] for request in self.origin.requests])
        self.assertEqual(["/echo"], self.origin.wait_completed(1))
        entry = edge.log[0]
        self.assertEqual(("drop_response", 201, None), (entry.action, entry.upstream_status, entry.client_status))

    def test_status_answers_without_forwarding(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("status", status=502, count=1))
        edge.add(Rule("status", fixture="edge/cloudflare-503", count=1))
        status, headers, body = _request(edge.url)
        self.assertEqual((502, b"error code: 502"), (status, body))
        self.assertTrue(headers["content-type"].startswith("text/plain"))
        status, headers, body = _request(edge.url)
        self.assertEqual((503, fixtures.get("edge/cloudflare-503").body), (status, body))
        self.assertTrue(headers["content-type"].startswith("text/html"))
        self.assertEqual(200, _request(edge.url)[0])
        self.assertEqual(["/ok"], self.origin.paths())  # only the third request reached the origin
        self.assertEqual([(None, 502), (None, 503), (200, 200)],
                         [(entry.upstream_status, entry.client_status) for entry in edge.log])

    def test_delay_waits_then_forwards(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("delay", delay_seconds=0.3))
        started = time.monotonic()
        self.assertEqual(200, _request(edge.url)[0])
        self.assertGreaterEqual(time.monotonic() - started, 0.25)  # timer resolution on Windows
        self.assertEqual((["/ok"], {"delay": 1}), (self.origin.paths(), edge.counts()))

    def test_offline_drops_every_matching_request_until_cleared(self) -> None:
        edge = self.edge(profile="plain")
        rule = edge.add(Rule("offline", path_prefix="/ok"))
        for _ in range(3):
            self.assertDropped(edge)
        self.assertEqual(201, _request(edge.url, "/echo")[0])  # another path is still online
        edge.clear()
        self.assertEqual(200, _request(edge.url)[0])
        self.assertIdle(edge)
        self.assertEqual(3, rule.applied)
        self.assertEqual(["/echo", "/ok"], self.origin.paths())
        self.assertEqual({"offline": 3, "pass": 2}, edge.counts())

    def test_for_seconds_expires(self) -> None:
        edge = self.edge(profile="plain")
        rule = edge.add(Rule("offline", for_seconds=0.5))
        self.assertDropped(edge)
        time.sleep(max(0.0, rule.expires_at - time.monotonic()) + 0.05)
        self.assertEqual(200, _request(edge.url)[0])
        self.assertEqual((1, ["/ok"]), (rule.applied, self.origin.paths()))

    def test_count_expires(self) -> None:
        edge = self.edge(profile="plain")
        rule = edge.add(Rule("status", status=503, count=2))
        self.assertEqual([503, 503, 200, 200], [_request(edge.url)[0] for _ in range(4)])
        self.assertEqual(2, rule.applied)

    def test_first_active_match_in_order_with_method_and_path_filters(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("status", status=418, method="post"))
        edge.add(Rule("status", status=502, path_prefix="/ok"))
        edge.add(Rule("status", status=503))
        self.assertEqual(418, _request(edge.url, "/ok", "POST", b"")[0])
        self.assertEqual(502, _request(edge.url, "/ok?q=1")[0])
        self.assertEqual(503, _request(edge.url, "/echo")[0])
        edge.clear()
        self.assertEqual(200, _request(edge.url)[0])

    def test_user_agent_pattern_applies_to_any_mode(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("drop_request", user_agent=r"^bad-bot/"))
        edge.add(Rule("status", status=429, user_agent=r"Slow"))
        self.assertDropped(edge, headers={"User-Agent": "bad-bot/2"})
        self.assertEqual(429, _request(edge.url, headers={"User-Agent": "Mozilla/5.0 Slowpoke"})[0])
        self.assertEqual(200, _request(edge.url, headers={"User-Agent": "good-bot/1 (bad-bot/2)"})[0])
        self.assertEqual(200, _request(edge.url, headers={})[0])  # no User-Agent matches no pattern
        self.assertIdle(edge)
        self.assertEqual(["bad-bot/2", "Mozilla/5.0 Slowpoke", "good-bot/1 (bad-bot/2)", ""],
                         [entry.user_agent for entry in edge.log])

    def test_counts_by_path_prefix(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("status", status=503, path_prefix="/echo"))
        _request(edge.url, "/echo")
        _request(edge.url, "/ok")
        _request(edge.url, "/ok?x=1")
        self.assertEqual({"status": 1}, edge.counts("/echo"))
        self.assertEqual({"pass": 2}, edge.counts(path_prefix="/ok"))
        self.assertEqual({"status": 1, "pass": 2}, edge.counts())

    def test_invalid_rules_are_refused(self) -> None:
        for arguments in ({"mode": "explode"}, {"mode": "status", "count": 0}, {"mode": "status", "status": 99},
                          {"mode": "delay", "delay_seconds": -1}, {"mode": "pass", "fixture": "edge/cloudflare-524"},
                          {"mode": "status", "fixture": "provider/x"}, {"mode": "status", "fixture": "edge/"},
                          {"mode": "pass", "user_agent": "("}, {"mode": "pass", "timeout_seconds": 1.0},
                          {"mode": "timeout", "timeout_seconds": 0}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                Rule(**arguments)
        edge = self.edge(profile="plain")
        with self.assertRaises(fixtures.FixtureError):
            edge.add(Rule("status", fixture="edge/no-such-id"))
        self.assertEqual(200, _request(edge.url)[0])  # the refused rule was not added

    def test_rule_fields_mirror_the_fault_proxy(self) -> None:
        names = [item.name for item in fields(Rule)]
        self.assertEqual(["mode", "path_prefix", "method", "count", "status", "delay_seconds", "for_seconds",
                          "applied", "expires_at"], names[:9])
        self.assertEqual({"pass", "drop_request", "drop_response", "status", "delay", "offline"},
                         set(edge_module.MODES) - {"timeout", "ua_block"})


class EdgeModesTest(_EdgeTestCase):
    """E2: timeout and ua_block."""

    def test_timeout_answers_524_first_and_the_origin_still_completes(self) -> None:
        edge = self.edge(profile="plain")
        rule = edge.add(Rule("timeout", path_prefix="/slow", timeout_seconds=0.2))
        status, headers, body = _request(edge.url, "/slow")
        self.assertEqual((524, fixtures.get("edge/cloudflare-524").body), (status, body))
        self.assertEqual("close", headers["connection"])
        self.assertEqual([], self.origin.completed)  # the origin is held busy: the client was answered first
        self.origin.release.set()
        self.assertIdle(edge)
        self.assertEqual((["/slow"], ["/slow"], 1), (self.origin.paths(), self.origin.wait_completed(1), rule.applied))
        entry = edge.log[0]
        self.assertEqual(("timeout", None, 524, 200),
                         (entry.action, entry.upstream_status, entry.client_status, entry.late_upstream_status))

    def test_a_late_origin_is_read_to_the_end_so_it_completes(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("timeout", timeout_seconds=0.2))
        self.assertEqual(524, _request(edge.url, "/slow-big")[0])
        self.origin.release.set()
        self.assertEqual(["/slow-big"], self.origin.wait_completed(1))  # every byte of a body no buffer holds
        self.assertIdle(edge)
        self.assertEqual(200, edge.log[0].late_upstream_status)

    def test_timeout_passes_a_fast_origin_through(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("timeout", timeout_seconds=5.0))
        status, headers, body = _request(edge.url)
        self.assertEqual((200, b'{"ok": true}', "yes"), (status, body, headers["x-origin"]))
        entry = edge.log[0]
        self.assertEqual(("timeout:answered", 200, 200, None),
                         (entry.action, entry.upstream_status, entry.client_status, entry.late_upstream_status))

    def test_timeout_rule_can_answer_another_edge_fixture(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("timeout", timeout_seconds=0.2, fixture="edge/cloudflare-522"))
        self.assertEqual(522, _request(edge.url, "/slow")[0])
        self.origin.release.set()
        self.assertIdle(edge)
        self.assertEqual((522, 200), (edge.log[0].client_status, edge.log[0].late_upstream_status))

    def test_ua_block_answers_1010_without_forwarding(self) -> None:
        edge = self.edge(profile="plain")
        edge.add(Rule("ua_block", user_agent=r"^curl/"))
        status, headers, body = _request(edge.url, headers={"User-Agent": "curl/8.7.1"})
        self.assertEqual((403, b"error code: 1010"), (status, body))
        self.assertEqual(200, _request(edge.url)[0])
        self.assertEqual(["/ok"], self.origin.paths())
        self.assertEqual({"ua_block": 1, "pass": 1}, edge.counts())

    def test_unreachable_origin_gets_502(self) -> None:
        for profile, body in (("plain", b"error code: 502"), ("cloudflare", fixtures.get("edge/cloudflare-502").body)):
            with self.subTest(profile=profile):
                edge = self.edge(upstream=f"http://127.0.0.1:{_free_port()}", profile=profile)
                self.assertEqual((502, body), _request(edge.url)[::2])
                self.assertEqual({"pass:upstream_unreachable": 1}, edge.counts())


class ProfilesTest(_EdgeTestCase):
    """E3: the cloudflare profile's standing behaviour, and a plain profile that adds nothing."""

    @staticmethod
    def _urllib(url: str) -> Tuple[int, Dict[str, str], bytes]:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never an environment proxy
        try:
            with opener.open(url + "/ok", timeout=WAIT) as response:
                return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read()

    def test_cloudflare_blocks_python_urllib_with_1010_and_brands_every_response(self) -> None:
        edge = self.edge()
        status, headers, body = self._urllib(edge.url)
        self.assertEqual((403, b"error code: 1010"), (status, body))
        self.assertEqual("cloudflare", headers["server"])
        self.assertRegex(headers["cf-ray"], r"^[0-9a-f]{16}-[A-Z]{3}$")
        self.assertEqual([], self.origin.paths())
        self.assertTrue(edge.log[0].user_agent.startswith("Python-urllib/"))
        self.assertEqual({"ua_block": 1}, edge.counts())
        rays = {headers["cf-ray"]}
        for path in ("/ok", "/hop"):
            response = _request(edge.url, path)
            self.assertEqual((200, "cloudflare"), (response[0], response[1]["server"]))
            rays.add(response[1]["cf-ray"])
        edge.add(Rule("status", status=503))
        response = _request(edge.url)
        self.assertEqual((503, "cloudflare"), (response[0], response[1]["server"]))
        rays.add(response[1]["cf-ray"])
        self.assertEqual(4, len(rays))

    def test_an_explicit_rule_comes_before_the_standing_block(self) -> None:
        edge = self.edge()
        edge.add(Rule("pass", user_agent=r"^Python-urllib/"))
        self.assertEqual(200, self._urllib(edge.url)[0])
        self.assertEqual(["/ok"], self.origin.paths())

    def test_cloudflare_edge_timeout_on_every_forwarded_request(self) -> None:
        edge = self.edge(edge_timeout_seconds=0.2)
        status, headers, body = _request(edge.url, "/slow")
        self.assertEqual((524, fixtures.get("edge/cloudflare-524").body, "cloudflare"),
                         (status, body, headers["server"]))
        self.assertEqual([], self.origin.completed)
        self.origin.release.set()
        self.assertIdle(edge)
        self.assertEqual(["/slow"], self.origin.wait_completed(1))
        entry = edge.log[0]
        self.assertEqual(("timeout", None, 524, 200),
                         (entry.action, entry.upstream_status, entry.client_status, entry.late_upstream_status))

    def test_a_delayed_request_that_misses_the_edge_deadline(self) -> None:
        edge = self.edge(edge_timeout_seconds=0.2)
        edge.add(Rule("delay", delay_seconds=0.05, path_prefix="/slow"))
        self.assertEqual(524, _request(edge.url, "/slow")[0])
        self.origin.release.set()
        self.assertIdle(edge)
        self.assertEqual(("delay:timeout", 200), (edge.log[0].action, edge.log[0].late_upstream_status))

    def test_plain_adds_nothing(self) -> None:
        edge = self.edge(profile="plain", edge_timeout_seconds=0.1)
        status, headers, body = self._urllib(edge.url)
        self.assertEqual((200, b'{"ok": true}'), (status, body))
        self.assertEqual("origin-test", headers["server"])
        self.assertNotIn("cf-ray", headers)
        status, headers, _ = _request(edge.url, "/no-such-rule")
        self.assertNotIn("cf-ray", headers)
        timer = threading.Timer(0.4, self.origin.release.set)  # slower than the unused edge timeout
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual(200, _request(edge.url, "/slow")[0])
        self.assertEqual({"pass": 3}, edge.counts())


class LogTest(_EdgeTestCase):
    """E4, INV3: the log is metadata only and stays consistent under concurrency."""

    def test_exchange_fields(self) -> None:
        self.assertEqual(["method", "path", "action", "upstream_status", "client_status", "at", "user_agent",
                          "late_upstream_status"], [item.name for item in fields(Exchange)])

    def test_log_never_holds_bodies_or_credentials(self) -> None:
        marker = "MARKER-5d1c9e"
        edge = self.edge()
        secret = {"User-Agent": UA, "Authorization": f"Bearer {marker}", "Cookie": f"session={marker}",
                  "X-Api-Key": marker, "Content-Type": "application/json"}
        payload = json.dumps({"prompt": marker}).encode()
        self.assertEqual(201, _request(edge.url, f"/echo?token={marker}", "POST", payload, secret)[0])
        edge.add(Rule("status", status=502, count=1))
        _request(edge.url, f"/echo?token={marker}", "POST", payload, secret)
        edge.add(Rule("drop_response", count=1))
        self.assertDropped(edge, f"/echo?token={marker}", method="POST", body=payload, headers=secret)
        self.assertIdle(edge)
        self.assertEqual(f"Bearer {marker}", self.origin.requests[0]["headers"]["authorization"])  # forwarded
        recorded = repr(edge.log) + repr(edge.counts()) + repr(edge.counts("/echo"))
        self.assertNotIn(marker, recorded)
        self.assertEqual({"/echo"}, {entry.path for entry in edge.log})
        self.assertEqual({UA}, {entry.user_agent for entry in edge.log})

    def test_concurrent_requests_keep_the_log_consistent(self) -> None:
        edge = self.edge(profile="plain")
        rule = edge.add(Rule("status", status=503, count=7))
        statuses: List[int] = []
        errors: List[BaseException] = []

        def client() -> None:
            for _ in range(5):
                try:
                    statuses.append(_request(edge.url)[0])
                except BaseException as error:  # noqa: BLE001 - reported below
                    errors.append(error)

        threads = [threading.Thread(target=client) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30.0)
        self.assertEqual([], errors)
        self.assertIdle(edge)
        self.assertEqual({503: 7, 200: 33}, dict(collections.Counter(statuses)))
        self.assertEqual((40, 7, {"status": 7, "pass": 33}), (len(edge.log), rule.applied, edge.counts()))
        self.assertEqual(33, len(self.origin.requests))
        moments = [entry.at for entry in edge.log]
        self.assertEqual(sorted(moments), moments)


class BodiesAndHeadersTest(_EdgeTestCase):
    """E5: buffering, hop-by-hop headers, Host, connection close, and event-stream pass-through."""

    def test_hop_by_hop_headers_are_not_forwarded_and_host_is_the_origins(self) -> None:
        edge = self.edge(profile="plain")
        _, _, body = _request(edge.url, "/echo", headers={
            "User-Agent": UA, "Connection": "X-Hop-In", "X-Hop-In": "1", "Keep-Alive": "timeout=5", "TE": "trailers",
            "Proxy-Authorization": "Basic eA==", "Upgrade": "websocket", "X-Keep": "yes"})
        seen = json.loads(body)["headers"]
        for name in ("connection", "x-hop-in", "keep-alive", "te", "proxy-authorization", "upgrade"):
            self.assertNotIn(name, seen)
        self.assertEqual(("yes", f"127.0.0.1:{self.origin.port}"), (seen["x-keep"], seen["host"]))
        status, headers, _ = _request(edge.url, "/hop")
        self.assertEqual((200, "yes", "close"), (status, headers["x-origin"], headers["connection"]))
        self.assertNotIn("x-hop-out", headers)
        self.assertNotIn("keep-alive", headers)

    def test_chunked_request_is_buffered_and_forwarded_with_a_length(self) -> None:
        edge = self.edge(profile="plain")
        connection = http.client.HTTPConnection("127.0.0.1", edge.port, timeout=WAIT)
        try:
            connection.request("POST", "/echo", body=iter([b"ab", b"cd", b"ef"]), encode_chunked=True,
                               headers={"User-Agent": UA, "Transfer-Encoding": "chunked"})
            echoed = json.loads(connection.getresponse().read())
        finally:
            connection.close()
        self.assertEqual(("abcdef", "6"), (echoed["body"], echoed["headers"]["content-length"]))
        self.assertNotIn("transfer-encoding", echoed["headers"])

    def test_every_response_closes_the_connection(self) -> None:
        edge = self.edge()
        edge.add(Rule("status", status=503, path_prefix="/echo"))
        for path, status in (("/ok", b"200"), ("/echo", b"503")):
            with self.subTest(path=path):
                sock = _raw(edge.port, f"GET {path} HTTP/1.1\r\nHost: x\r\nUser-Agent: {UA}\r\n\r\n".encode())
                with sock:
                    response = _read_to_eof(sock)  # returns only because the edge closed the connection
                head = response.split(b"\r\n\r\n", 1)[0].lower()
                self.assertTrue(head.startswith(b"http/1.1 " + status))
                self.assertIn(b"\r\nconnection: close", head)
                self.assertIn(b"\r\ncontent-length: ", head)

    def test_requests_the_edge_cannot_read_are_answered_by_the_edge(self) -> None:
        edge = self.edge()
        sock = _raw(edge.port, f"POST /echo HTTP/1.1\r\nHost: x\r\nUser-Agent: {UA}\r\nContent-Length: 10\r\n\r\nabc"
                    .encode())
        with sock:
            sock.shutdown(socket.SHUT_WR)  # the body ends 7 bytes short of its Content-Length
            short = _read_to_eof(sock)
        _, headers, _ = _request(edge.url, method="TRACE")  # http.server's own 501 reply
        self.assertTrue(short.startswith(b"HTTP/1.1 400 "))
        self.assertIn(b"\r\nCF-RAY: ", short)
        self.assertEqual(("cloudflare", True), (headers["server"], "cf-ray" in headers))
        self.assertEqual([], self.origin.paths())
        self.assertEqual({"bad_request": 1}, edge.counts())

    def test_event_stream_passes_through_as_it_arrives(self) -> None:
        edge = self.edge(edge_timeout_seconds=0.3)  # the edge deadline covers the response head only
        sock = _raw(edge.port, f"GET /sse HTTP/1.1\r\nHost: x\r\nUser-Agent: {UA}\r\n\r\n".encode())
        with sock:
            first = _read_until(sock, b"data: one\n\n")
            self.assertIn(b"data: one\n\n", first)
            self.assertNotIn(b"data: two", first)  # the origin has not sent it yet: nothing was buffered
            head = first.split(b"\r\n\r\n", 1)[0].lower()
            self.assertIn(b"content-type: text/event-stream", head)
            self.assertIn(b"server: cloudflare", head)
            self.assertNotIn(b"content-length", head)
            time.sleep(0.5)  # longer than the edge timeout: a stream that started in time is not cut
            self.origin.next_event.set()
            rest = _read_to_eof(sock)
        self.assertTrue((first + rest).endswith(b"data: one\n\ndata: two\n\n"))
        self.assertEqual(("pass", 200, 200), (edge.log[0].action, edge.log[0].upstream_status,
                                              edge.log[0].client_status))


class FixturesAndImportsTest(unittest.TestCase):
    """E6, INV1, INV5: the edge fixtures, and a module that stays in the standard library."""

    EXPECTED = {"cloudflare-1010": 403, "cloudflare-502": 502, "cloudflare-503": 503, "cloudflare-520": 520,
                "cloudflare-522": 522, "cloudflare-524": 524}

    def test_edge_fixtures_exist_with_true_provenance(self) -> None:
        self.assertEqual([], fixtures.verify("edge"))
        loaded = fixtures.load("edge")
        self.assertEqual(self.EXPECTED, {identifier: loaded[identifier].status for identifier in self.EXPECTED})
        self.assertEqual(b"error code: 1010", loaded["cloudflare-1010"].body)
        self.assertTrue(loaded["cloudflare-1010"].header("content-type").startswith("text/plain"))
        for identifier, status in self.EXPECTED.items():
            fixture = loaded[identifier]
            with self.subTest(fixture=identifier):
                self.assertIn(fixture.provenance["kind"], ("documented", "constructed"))  # never "captured"
                if fixture.provenance["kind"] == "documented":
                    self.assertIn("https://developers.cloudflare.com/", fixture.provenance["source"])
                self.assertRegex(fixture.provenance["date"], r"^\d{4}-\d{2}-\d{2}$")
                if status != 403:
                    self.assertTrue(fixture.header("content-type").startswith("text/html"))
                    self.assertIn(f"Error code {status}".encode(), fixture.body)

    def test_fixture_files_are_pinned_against_line_ending_conversion(self) -> None:
        attributes = (fixtures.ROOT / "edge" / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("* -text", attributes.splitlines())

    def test_modules_import_only_the_standard_library(self) -> None:
        here = Path(__file__).resolve()
        allowed = set(sys.stdlib_module_names) | {"doubles"}
        for path in (Path(edge_module.__file__), here):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                        for alias in node.names}
            imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                         if isinstance(node, ast.ImportFrom) and node.module and node.level == 0}
            with self.subTest(module=path.name):
                self.assertEqual(set(), imported - allowed)
        edge_imports = re.findall(r"^(?:from|import) (\S+)", Path(edge_module.__file__).read_text(encoding="utf-8"),
                                  flags=re.MULTILINE)
        for forbidden in ("subprocess", "ssl", "urllib.request", "code4me_e2e", "chain"):
            self.assertNotIn(forbidden, edge_imports)  # no Git, Docker, TLS or harness coupling from the double


if __name__ == "__main__":
    unittest.main()
