"""A Cloudflare-like edge on loopback, where Cloudflare stands in production.

Between the runtime (or the plugin) and the backend, the real edge has done things no unit test
reproduced: it answered 502 itself for about a minute (2026-12-12), answered 524 after its read
timeout while the backend still finished the model call, blocked the runtime's default
``Python-urllib`` User-Agent with 403 / error 1010, and, like any proxy, can lose a response after
the origin committed (the classic duplicate-delivery case). :class:`EdgeDouble` does the same on
purpose, deterministically, on Linux, macOS and Windows, in the standard library.

Rules (:class:`Rule`) are matched per request in the order they were added; the first active match
applies; no match forwards unchanged. This is the harness's only proxy implementation: the telemetry
fault proxy (``code4me_e2e/fault_proxy.py``: ``FaultProxy``, ``PluginHop``) is this class with the
``plain`` profile, and its ``Rule`` and ``Exchange`` are the ones below. The modes the telemetry tests
use keep the meaning they had there:

* ``pass``          forward unchanged;
* ``drop_request``  close the client connection before forwarding: the origin never sees it;
* ``drop_response`` forward, read the origin's full response (it has committed), then close the
                    client connection without a byte of it;
* ``status``        answer ``status`` (or ``fixture``) without forwarding;
* ``delay``         wait ``delay_seconds``, then forward;
* ``offline``       like ``drop_request`` for every matching request until the rule expires.

Edge-only modes:

* ``timeout``       forward; if the origin has not answered within ``timeout_seconds`` (default: the
                    edge timeout), answer the 524 fixture and let the origin request finish in the
                    background, recording its status as ``late_upstream_status``;
* ``ua_block``      answer the 1010 fixture (HTTP 403) without forwarding.

Profiles: ``cloudflare`` (the default) adds, after the explicit rules, a ``ua_block`` for
User-Agents matching ``^Python-urllib/``, the edge timeout on every forwarded request, and
``Server: cloudflare`` plus ``CF-RAY`` on every response the proxy sends. ``plain`` adds nothing.

Log actions (:class:`Exchange`): the mode that applied (``pass`` when no rule matched), with these
outcomes of a forward: ``timeout`` (the client got the 524 from a ``timeout`` rule or the standing
edge timeout), ``<mode>:timeout`` (a ``delay`` or ``drop_response`` request missed the edge
deadline), ``timeout:answered`` (a ``timeout`` rule matched but the origin answered in time), and
``<mode>:upstream_unreachable`` (no valid response from the origin; the client got 502). An
exchange is in :attr:`EdgeDouble.log` before the client sees any of its outcome, so a client that
got its answer can read the log at once; ``late_upstream_status`` arrives later, see
:meth:`EdgeDouble.wait_idle`.

Safety: the upstream must be plain ``http://`` on loopback and there is deliberately no option to
lift that, so the harness has no path to another host. The log keeps method, path without its
query, action, statuses, time and User-Agent; never a body, another header value or a credential.
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import socketserver
import struct
import threading
import time
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from doubles import fixtures

MODES = ("pass", "drop_request", "drop_response", "status", "delay", "offline", "timeout", "ua_block")
PROFILES = ("cloudflare", "plain")
TIMEOUT_FIXTURE = "edge/cloudflare-524"
UA_BLOCK_FIXTURE = "edge/cloudflare-1010"
UNREACHABLE_FIXTURE = "edge/cloudflare-502"
#: The cloudflare profile's standing block: urllib's default User-Agent, which production's edge refused.
PYTHON_URLLIB_UA = r"^Python-urllib/"

_FIXTURE_MODES = ("status", "timeout", "ua_block")
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "trailers", "transfer-encoding", "upgrade", "proxy-connection",
})
#: Request headers the edge sets itself (Host, framing) or already answered (Expect: 100-continue).
_NOT_FORWARDED = frozenset({"host", "content-length", "expect"})
_REASONS = {520: "Web Server Returned an Unknown Error", 522: "Connection Timed Out", 524: "A Timeout Occurred"}
#: How long a client may take to send its request before the edge gives up on it.
_CLIENT_SOCKET_TIMEOUT = 60.0
_MAX_LINE = 65537


@dataclass
class Rule:
    """One edge behaviour, applied to matching requests while it is active.

    The fields up to ``expires_at`` are the ones the telemetry fault proxy's callers use, in that
    order and with that meaning (``code4me_e2e.fault_proxy.Rule`` is this class); the rest are the
    edge's own.
    """

    mode: str
    path_prefix: Optional[str] = None
    method: Optional[str] = None
    #: Apply to the next N matching requests only (None: no limit).
    count: Optional[int] = None
    #: What a ``status`` rule without ``fixture`` answers.
    status: int = 503
    delay_seconds: float = 0.0
    #: Active for this long from when the rule is added (None: no limit).
    for_seconds: Optional[float] = None
    #: Filled in by the edge.
    applied: int = 0
    expires_at: Optional[float] = field(default=None, repr=False)
    #: ``"edge/<id>"``: what a ``status``, ``timeout`` or ``ua_block`` rule answers (status included).
    fixture: Optional[str] = None
    #: A regular expression (``re.search``) the request's User-Agent must match; any mode.
    user_agent: Optional[str] = None
    #: ``timeout`` only: how long the origin may take to answer (None: the edge timeout).
    timeout_seconds: Optional[float] = None
    _pattern: Optional[re.Pattern] = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"unknown edge mode {self.mode!r}; one of {', '.join(MODES)}")
        if self.count is not None and self.count < 1:
            raise ValueError("count must be at least 1 when given")
        if self.mode == "status" and not 100 <= int(self.status) <= 599:
            raise ValueError("status must be an HTTP status code")
        if self.delay_seconds < 0 or (self.for_seconds is not None and self.for_seconds < 0):
            raise ValueError("delay_seconds and for_seconds cannot be negative")
        if self.timeout_seconds is not None and (self.mode != "timeout" or not self.timeout_seconds > 0):
            raise ValueError("timeout_seconds is a positive number and belongs to a timeout rule")
        if self.fixture is not None:
            group, _, identifier = self.fixture.partition("/")
            if self.mode not in _FIXTURE_MODES:
                raise ValueError(f"fixture only applies to {', '.join(_FIXTURE_MODES)} rules")
            if group != "edge" or not identifier:
                raise ValueError(f"an edge rule's fixture is 'edge/<id>', got {self.fixture!r}")
        if self.user_agent is not None:
            try:
                self._pattern = re.compile(self.user_agent)
            except re.error as error:
                raise ValueError(f"user_agent is not a regular expression: {error}") from error

    def matches(self, method: str, path: str, now: float, user_agent: str = "") -> bool:
        if self.count is not None and self.applied >= self.count:
            return False
        if self.expires_at is not None and now >= self.expires_at:
            return False
        if self.method is not None and method.upper() != self.method.upper():
            return False
        if self._pattern is not None and self._pattern.search(user_agent) is None:
            return False
        return self.path_prefix is None or path.split("?", 1)[0].startswith(self.path_prefix)


@dataclass(frozen=True)
class Exchange:
    """What the edge did with one request (metadata only: never a body or another header value)."""

    method: str
    #: The request path without its query string (a query can carry a token).
    path: str
    action: str
    #: The origin's status when it answered before the client was answered, else None.
    upstream_status: Optional[int]
    #: The status the client received, else None (connection closed).
    client_status: Optional[int]
    #: ``time.monotonic()`` when the client's outcome was decided.
    at: float
    user_agent: str = ""
    #: The origin's status when it finished after the client was answered (a 524), else None.
    late_upstream_status: Optional[int] = None


class EdgeDouble:
    """Forwards ``http://host:port`` to a loopback ``upstream``, behaving like the edge in front of it."""

    def __init__(self, upstream: str, *, host: str = "127.0.0.1", port: int = 0, upstream_timeout: float = 60.0,
                 profile: str = "cloudflare", edge_timeout_seconds: float = 100.0) -> None:
        """``upstream_timeout`` is how long the edge waits on a silent origin socket beyond any edge
        deadline, so the deadline always fires first and a late origin still has that long to finish.

        ``edge_timeout_seconds`` defaults to the 100 s production's edge applied to model calls;
        Cloudflare's documentation now gives 125 s as the default Proxy Read Timeout.
        """
        self.upstream_host, self.upstream_port, self._origin_netloc = _loopback_origin(upstream)
        if profile not in PROFILES:
            raise ValueError(f"unknown edge profile {profile!r}; one of {', '.join(PROFILES)}")
        if not upstream_timeout > 0 or not edge_timeout_seconds > 0:
            raise ValueError("upstream_timeout and edge_timeout_seconds must be positive")
        self.profile = profile
        self.upstream_timeout = float(upstream_timeout)
        self.edge_timeout_seconds = float(edge_timeout_seconds)
        self._host, self._requested_port = host, port
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._busy = 0
        self._rays = 0
        self._rules: List[Rule] = []
        self._standing: List[Rule] = []
        self._log: List[Exchange] = []
        self._fixtures: Dict[str, fixtures.Fixture] = {}
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        if profile == "cloudflare":
            self._standing.append(Rule("ua_block", user_agent=PYTHON_URLLIB_UA))
            for ref in (TIMEOUT_FIXTURE, UA_BLOCK_FIXTURE, UNREACHABLE_FIXTURE):
                self._fixture(ref)  # a broken fixture group fails here, not mid-request

    # -- lifecycle ------------------------------------------------------------------------------------

    def start(self) -> "EdgeDouble":
        if self._server is not None:
            return self
        edge = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = _CLIENT_SOCKET_TIMEOUT

            def log_message(self, *_args: Any) -> None:  # quiet
                return

            def send_response(self, code: int, message: Optional[str] = None) -> None:
                """Only http.server's own replies (malformed request, unknown method) come here: brand them too."""
                self.send_response_only(code, message)
                self.send_header("Date", self.date_time_string())
                edge._brand(self)

            def _handle(self) -> None:
                edge._serve(self)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle

        server = _Server((self._host, self._requested_port), Handler)
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                                        name="code4me-e2e-edge-double", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Shut down, close and join (Windows keeps the port otherwise). Late origin requests finish alone."""
        server, thread = self._server, self._thread
        self._server, self._thread = None, None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=10.0)

    def __enter__(self) -> "EdgeDouble":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("the edge double is not running")
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        return f"http://{self._host}:{self.port}"

    # -- rules and the log ----------------------------------------------------------------------------

    def add(self, rule: Rule) -> Rule:
        """Add a rule after the existing ones; returns it (its ``applied`` count updates).

        The rule's fixture (or its mode's default) is loaded now, so an unknown id raises
        :class:`doubles.fixtures.FixtureError` here rather than mid-request.
        """
        if rule.mode in ("timeout", "ua_block") or rule.fixture is not None:
            self._fixture(rule.fixture or (TIMEOUT_FIXTURE if rule.mode == "timeout" else UA_BLOCK_FIXTURE))
        if rule.for_seconds is not None:
            rule.expires_at = time.monotonic() + max(0.0, float(rule.for_seconds))
        with self._lock:
            self._rules.append(rule)
        return rule

    def clear(self) -> None:
        """Remove the explicit rules; the profile's standing behaviour and the log stay."""
        with self._lock:
            self._rules.clear()

    @property
    def log(self) -> List[Exchange]:
        """A snapshot of every exchange so far, oldest first."""
        with self._lock:
            return list(self._log)

    def counts(self, path_prefix: Optional[str] = None) -> Dict[str, int]:
        """How many requests (optionally under a path) got each action."""
        totals: Dict[str, int] = {}
        for entry in self.log:
            if path_prefix is None or entry.path.startswith(path_prefix):
                totals[entry.action] = totals.get(entry.action, 0) + 1
        return totals

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Wait until no request is in hand and no late origin request is still running.

        After a 524 the origin keeps going; this is how a caller waits for ``late_upstream_status``
        without sleeping. Returns False when ``timeout`` passed first.
        """
        with self._idle:
            return self._idle.wait_for(lambda: self._busy == 0, timeout)

    # -- internals: bookkeeping -----------------------------------------------------------------------

    def _fixture(self, ref: str) -> fixtures.Fixture:
        with self._lock:
            cached = self._fixtures.get(ref)
        if cached is None:
            cached = fixtures.get(ref)
            with self._lock:
                self._fixtures[ref] = cached
        return cached

    def _decide(self, method: str, path: str, user_agent: str) -> Optional[Rule]:
        now = time.monotonic()
        with self._lock:
            for rule in (*self._rules, *self._standing):
                if rule.matches(method, path, now, user_agent):
                    rule.applied += 1
                    return rule
        return None

    def _record(self, method: str, path: str, user_agent: str, action: str,
                upstream_status: Optional[int], client_status: Optional[int]) -> int:
        with self._lock:
            self._log.append(Exchange(method, path, action, upstream_status, client_status, time.monotonic(),
                                      user_agent))
            return len(self._log) - 1

    def _begin(self) -> None:
        with self._lock:
            self._busy += 1

    def _end(self) -> None:
        with self._lock:
            self._busy -= 1
            if self._busy == 0:
                self._idle.notify_all()

    def _finish_late(self, index: int, status: Optional[int]) -> None:
        """The origin of an already-answered (524) request is done; the log is append-only, so the index holds."""
        try:
            if status is not None:
                with self._lock:
                    self._log[index] = replace(self._log[index], late_upstream_status=status)
        finally:
            self._end()

    def _next_ray(self) -> str:
        with self._lock:
            self._rays += 1
            return f"{self._rays:016x}-AMS"

    # -- internals: one request -----------------------------------------------------------------------

    def _serve(self, handler: BaseHTTPRequestHandler) -> None:
        self._begin()
        handed_off = False
        try:
            handed_off = self._handle(handler)
        finally:
            if not handed_off:
                self._end()

    def _handle(self, handler: BaseHTTPRequestHandler) -> bool:
        """Answer one request; True when a late origin request now owns the end of it."""
        handler.close_connection = True
        method, path = handler.command, handler.path.split("?", 1)[0]
        user_agent = handler.headers.get("User-Agent") or ""

        def note(action: str, upstream_status: Optional[int], client_status: Optional[int]) -> int:
            return self._record(method, path, user_agent, action, upstream_status, client_status)

        try:
            body, framed = _read_body(handler)
        except ValueError:
            note("bad_request", None, 400)
            self._send_plain(handler, 400)
            return False
        rule = self._decide(method, path, user_agent)
        mode = rule.mode if rule is not None else "pass"
        if mode in ("drop_request", "offline"):
            note(mode, None, None)
            _abort(handler)
            return False
        if rule is not None and mode == "status" and rule.fixture is None:
            note(mode, None, int(rule.status))
            self._send_plain(handler, int(rule.status))
            return False
        if rule is not None and mode in ("status", "ua_block"):
            fixture = self._fixture(rule.fixture or UA_BLOCK_FIXTURE)
            note(mode, None, fixture.status)
            self._send_fixture(handler, fixture)
            return False
        if rule is not None and mode == "delay":
            time.sleep(float(rule.delay_seconds))
        return self._forward(handler, body if framed else None, mode, rule, note)

    def _forward(self, handler: BaseHTTPRequestHandler, body: Optional[bytes], mode: str, rule: Optional[Rule],
                 note: Callable[[str, Optional[int], Optional[int]], int]) -> bool:
        if mode == "timeout" and rule is not None:
            deadline: Optional[float] = rule.timeout_seconds or self.edge_timeout_seconds
        else:
            deadline = self.edge_timeout_seconds if self.profile == "cloudflare" else None
        drop = _HOP_BY_HOP | _connection_tokens(handler.headers.get_all("Connection")) | _NOT_FORWARDED
        headers = [(name, value) for name, value in handler.headers.items() if name.lower() not in drop]
        upstream = _Upstream(self, handler.command, handler.path, headers, body,
                             self.upstream_timeout + (deadline or 0.0))
        if deadline is None:
            upstream.run()
        else:
            threading.Thread(target=upstream.run, name="code4me-e2e-edge-origin", daemon=True).start()
            upstream.answered.wait(deadline)
            action = "timeout" if mode in ("pass", "timeout") else f"{mode}:timeout"
            fixture = self._fixture((rule.fixture if mode == "timeout" and rule is not None else None)
                                    or TIMEOUT_FIXTURE)
            if upstream.give_up(lambda: note(action, None, fixture.status)):
                try:
                    self._send_fixture(handler, fixture)
                except OSError:
                    pass  # the client left; the origin request still finishes and is recorded
                return True
        response, connection = upstream.response, upstream.connection
        if response is None or connection is None:
            note(f"{mode}:upstream_unreachable", None, 502)
            self._send_unreachable(handler)
            return False
        try:
            streaming = _is_event_stream(response) and mode != "drop_response"
            try:
                data = b"" if streaming else response.read()
            except (OSError, http.client.HTTPException):
                note(f"{mode}:upstream_unreachable", response.status, 502)
                self._send_unreachable(handler)
                return False
            if mode == "drop_response":
                note(mode, response.status, None)
                _abort(handler)
                return False
            action = "timeout:answered" if mode == "timeout" else mode
            note(action, response.status, response.status)
            self._send(handler, response.status, self._origin_headers(response), None if streaming else data,
                       response.reason)
            if streaming:
                _copy_stream(response, handler)
        finally:
            connection.close()
        return False

    # -- internals: responses -------------------------------------------------------------------------

    def _origin_headers(self, response: http.client.HTTPResponse) -> List[Tuple[str, str]]:
        drop = _HOP_BY_HOP | _connection_tokens(response.msg.get_all("Connection")) | {"content-length"}
        if self.profile == "cloudflare":
            drop |= {"server", "cf-ray"}
        return [(name, value) for name, value in response.getheaders() if name.lower() not in drop]

    def _send(self, handler: BaseHTTPRequestHandler, status: int, headers: Iterable[Tuple[str, str]],
              body: Optional[bytes], reason: Optional[str] = None) -> None:
        """One response that closes the connection; ``body=None`` is close-delimited (the caller streams)."""
        handler.send_response_only(status, reason or _REASONS.get(status))
        for name, value in headers:
            handler.send_header(name, value)
        if body is not None:
            handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        self._brand(handler)
        handler.end_headers()
        if body and handler.command != "HEAD":
            handler.wfile.write(body)

    def _brand(self, handler: BaseHTTPRequestHandler) -> None:
        if self.profile == "cloudflare":
            handler.send_header("Server", "cloudflare")
            handler.send_header("CF-RAY", self._next_ray())

    def _send_fixture(self, handler: BaseHTTPRequestHandler, fixture: fixtures.Fixture) -> None:
        self._send(handler, fixture.status, [("Date", handler.date_time_string()), *fixture.headers], fixture.body)

    def _send_plain(self, handler: BaseHTTPRequestHandler, status: int) -> None:
        self._send(handler, status, [("Date", handler.date_time_string()),
                                     ("Content-Type", "text/plain; charset=UTF-8")],
                   f"error code: {status}".encode())

    def _send_unreachable(self, handler: BaseHTTPRequestHandler) -> None:
        if self.profile == "cloudflare":
            self._send_fixture(handler, self._fixture(UNREACHABLE_FIXTURE))
        else:
            self._send_plain(handler, 502)


class _Upstream:
    """One origin request. Whoever is still waiting for it when the edge deadline passes owns its end."""

    def __init__(self, edge: EdgeDouble, method: str, target: str, headers: Sequence[Tuple[str, str]],
                 body: Optional[bytes], timeout: float) -> None:
        self.edge, self.method, self.target, self.headers, self.body = edge, method, target, headers, body
        self.timeout = timeout
        self.lock = threading.Lock()
        self.answered = threading.Event()
        self.response: Optional[http.client.HTTPResponse] = None
        self.connection: Optional[http.client.HTTPConnection] = None
        #: Set (under ``lock``) when the client got the 524 first: the log entry to complete.
        self.late_index: Optional[int] = None

    def run(self) -> None:
        connection = http.client.HTTPConnection(self.edge.upstream_host, self.edge.upstream_port,
                                                timeout=self.timeout)
        response: Optional[http.client.HTTPResponse] = None
        try:
            connection.connect()
            _require_loopback_peer(connection.sock)
            connection.putrequest(self.method, self.target, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", self.edge._origin_netloc)
            for name, value in self.headers:
                connection.putheader(name, value)
            if self.body is not None:
                connection.putheader("Content-Length", str(len(self.body)))
            connection.endheaders(self.body or None)
            response = connection.getresponse()
        except Exception:  # noqa: BLE001 - any failure here means the origin gave no usable answer
            connection.close()
            response = None
        with self.lock:
            if response is not None:
                self.response, self.connection = response, connection
            late = self.late_index
            self.answered.set()
        if late is None:
            return  # the handler took the response (or reports the failure)
        status = response.status if response is not None else None
        try:
            # Read to the end (keeping nothing), as the real edge does: an origin whose response does not
            # fit in the socket buffers, or a stream, would otherwise fail its writes instead of completing.
            while response is not None and response.read(65536):
                pass
        except Exception:  # noqa: BLE001 - the status is what the record needs
            pass
        finally:
            connection.close()
            self.edge._finish_late(late, status)

    def give_up(self, record: Callable[[], int]) -> bool:
        """Deadline passed: True (and the exchange recorded) when the origin had not answered yet."""
        with self.lock:
            if self.answered.is_set():
                return False
            self.late_index = record()
            return True


class _Server(ThreadingHTTPServer):
    """A dropped connection is the point of most behaviours here: no tracebacks for it."""

    daemon_threads = True
    request_queue_size = 64
    #: On Windows SO_REUSEADDR lets a second socket bind a port that is in use.
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        # HTTPServer.server_bind also resolves the host name (socket.getfqdn), a
        # lookup that can leave the machine and stall for seconds; nothing reads it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), int(self.server_address[1])

    def handle_error(self, request: Any, client_address: Any) -> None:
        return


def _loopback_origin(upstream: str) -> Tuple[str, int, str]:
    """``(host, port, Host header)`` of a plain-http loopback origin; anything else raises ValueError.

    There is deliberately no flag to lift this: the harness must have no path to a non-loopback host.
    """
    try:
        parts = urlsplit(upstream)
        port = parts.port
    except ValueError as error:
        raise ValueError("the edge double's upstream is not a valid URL") from error
    if parts.scheme != "http":
        raise ValueError("the edge double forwards to a plain http:// upstream only")
    if parts.username is not None or parts.password is not None or parts.path not in ("", "/") \
            or parts.query or parts.fragment:
        raise ValueError("the upstream is an origin: http://<loopback host>[:port], no credentials, path or query")
    host = parts.hostname or ""
    if not _is_loopback_name(host):
        raise ValueError(f"the edge double only forwards to loopback (127.0.0.0/8, ::1, localhost), not {host!r}")
    return host, port or 80, parts.netloc


def _is_loopback_name(host: str) -> bool:
    return host == "localhost" or _is_loopback_address(host)


def _is_loopback_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_loopback


def _require_loopback_peer(sock: Any) -> None:
    """``localhost`` goes through the resolver: refuse a connection that did not end on loopback."""
    peer = sock.getpeername()[0] if sock is not None else ""
    if not _is_loopback_address(str(peer)):
        raise OSError("the edge double's upstream resolved to a non-loopback address")


def _connection_tokens(values: Optional[List[str]]) -> frozenset:
    """Header names a ``Connection`` header declares hop-by-hop."""
    return frozenset(token.strip().lower() for value in values or () for token in value.split(",") if token.strip())


def _read_body(handler: BaseHTTPRequestHandler) -> Tuple[bytes, bool]:
    """The whole request body and whether the client framed one (Content-Length or chunked)."""
    if "chunked" in (handler.headers.get("Transfer-Encoding") or "").lower():
        chunks = []
        while True:
            size = int(handler.rfile.readline(_MAX_LINE).split(b";", 1)[0].strip() or b"-", 16)
            if size < 0:
                raise ValueError("negative chunk size")
            if size == 0:
                break
            chunk = handler.rfile.read(size)
            if len(chunk) != size:
                raise ValueError("truncated chunk")
            chunks.append(chunk)
            handler.rfile.readline(_MAX_LINE)
        while handler.rfile.readline(_MAX_LINE) not in (b"\r\n", b"\n", b""):
            pass  # trailers are not forwarded
        return b"".join(chunks), True
    length = handler.headers.get("Content-Length")
    if length is None:
        return b"", False
    size = int(length)
    body = handler.rfile.read(size) if size > 0 else b""
    if size < 0 or len(body) != size:
        raise ValueError("Content-Length does not match the body")
    return body, True


def _is_event_stream(response: http.client.HTTPResponse) -> bool:
    return (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower() == "text/event-stream"


def _copy_stream(response: http.client.HTTPResponse, handler: BaseHTTPRequestHandler) -> None:
    """Pass an event stream on as it arrives (close-delimited), so streaming stays streaming."""
    if handler.command == "HEAD":
        return
    try:
        while True:
            chunk = response.read1(65536)
            if not chunk:
                return
            handler.wfile.write(chunk)
    except (OSError, http.client.HTTPException):
        return  # either side went away; closing the client connection ends the stream


def _abort(handler: BaseHTTPRequestHandler) -> None:
    """Close the client connection without a response (a reset where the OS allows)."""
    linger = struct.pack("HH" if os.name == "nt" else "ii", 1, 0)
    try:
        handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
    except OSError:
        pass
    try:
        handler.connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    handler.close_connection = True
