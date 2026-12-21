"""``code4me2-agent --probe-backend <base URL>``: does the edge let this runtime through?

One ``GET <base URL>/api/health`` with no credential, over the code path the runtime's
own backend and model calls take: ``urllib`` with :func:`code4me2_agent.tls.https_context`
(platform trust plus the bundled roots), the runtime's ``User-Agent``
(:data:`code4me2_agent.tls.USER_AGENT`) and the system proxy settings. Unlike those calls it
does not follow a redirect: a 3xx is reported (``http_error``), so nothing but the backend
named can answer ``ok``. A Cloudflare edge
that blocks the runtime (403 ``error code: 1010`` for a refused User-Agent) answers this
request the way it answers a participant's model call.

It prints one sorted JSON line::

    {"blocked_by_edge": false, "build": "<40 hex or null>", "elapsed_seconds": 0.21,
     "error": null, "http_status": 200, "runtime_version": "0.0.8", "server_header": "cloudflare",
     "status": "ok"}

``status`` is ``ok`` (HTTP 200 with the backend's health document), ``edge_blocked``,
``http_error``, ``not_backend`` (HTTP 200 that is not the backend's health document, such
as a website page), ``tls_error``, ``timeout``, ``connection_error`` or ``invalid_url``.
Exit 0 only for ``ok``; 2 for an invalid URL; 1 otherwise. Standard library only, so it
runs wherever ``--version`` and ``--self-check`` run.
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import ssl
import time
from typing import Any, Dict, Optional, Tuple
from urllib import error, parse, request

from code4me2_agent._build_version import RUNTIME_VERSION
from code4me2_agent.tls import USER_AGENT, https_context

TIMEOUT_SECONDS = 20.0
HEALTH_PATH = "/api/health"
BODY_LIMIT = 64 * 1024
TEXT_LIMIT = 200
#: Cloudflare's 1xxx errors as API clients see them (``error code: 1010``).
_EDGE_CODE = re.compile(rb"error code:\s*(1\d{3})", re.IGNORECASE)
#: The statuses an edge block comes with (1010/1020/1006-1009 are 403, 1015 is 429).
_BLOCK_STATUSES = frozenset({403, 429})
_BUILD = re.compile(r"[0-9a-f]{40}")


def health_url(base_url: str) -> str:
    """``<base URL>/api/health``; refuses anything but a credential-free http(s) URL."""
    parts = parse.urlsplit(str(base_url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("the base URL must look like https://host[:port][/path]")
    if parts.username is not None or parts.password is not None:
        raise ValueError("the base URL must not carry credentials")
    if parts.query or parts.fragment:
        raise ValueError("the base URL must not carry a query or a fragment")
    parts.port  # noqa: B018 - raises ValueError for an invalid port
    return parse.urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + HEALTH_PATH, "", ""))


def _text(value: Any) -> str:
    value = " ".join(str(value).split())
    return value if len(value) <= TEXT_LIMIT else value[: TEXT_LIMIT - 1] + "…"


def _classify(reason: BaseException) -> str:
    if isinstance(reason, (ssl.SSLError, ssl.CertificateError)):
        return "tls_error"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "timeout"
    return "connection_error"


class _NoRedirect(request.HTTPRedirectHandler):
    """A redirect is answered, never followed: a 3xx ends as an ``HTTPError`` with its own status.

    Following one could let a captive portal or a misconfigured edge send the probe to
    some other healthy JSON endpoint and report ``ok`` for a backend it never reached.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, ANN001
        return None


def urlopen(http_request: request.Request, *, timeout: float, context: ssl.SSLContext):
    """``urllib.request.urlopen`` (system proxies, ``context`` for HTTPS) that does not follow redirects.

    Named like the call it replaces, with ``context`` passed at the call site, so the TLS
    guard in ``tests/code4me2_agent/test_tls.py`` checks this call like every other one.
    """
    opener = request.build_opener(request.HTTPSHandler(context=context), _NoRedirect)
    return opener.open(http_request, timeout=timeout)


def _read(response) -> bytes:
    try:
        return response.read(BODY_LIMIT) or b""
    except (OSError, http.client.HTTPException):
        return b""


def _build(body: bytes) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, None
    if not isinstance(document, dict):
        return None, None
    build = document.get("build")
    return (build if isinstance(build, str) and _BUILD.fullmatch(build) else None), document


def probe_backend(base_url: str, *, timeout: float = TIMEOUT_SECONDS) -> Tuple[Dict[str, Any], int]:
    """``(result, exit code)`` of one credential-free health request."""
    result: Dict[str, Any] = {
        "status": "invalid_url", "http_status": None, "build": None, "server_header": None,
        "blocked_by_edge": False, "elapsed_seconds": 0.0, "runtime_version": RUNTIME_VERSION, "error": None,
    }
    try:
        url = health_url(base_url)
    except ValueError as invalid:
        result["error"] = _text(invalid)
        return result, 2
    http_request = request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                                   method="GET")
    started = time.monotonic()
    status: Optional[int] = None
    headers = None
    body = b""
    try:
        with urlopen(http_request, timeout=timeout, context=https_context()) as response:
            status, headers, body = int(response.status), response.headers, _read(response)
    except error.HTTPError as answered:
        status, headers, body = int(answered.code), answered.headers, _read(answered)
    except error.URLError as failed:
        reason = failed.reason if isinstance(failed.reason, BaseException) else failed
        result["status"], result["error"] = _classify(reason), _text(f"{type(reason).__name__}: {reason}")
    except (ssl.SSLError, ssl.CertificateError) as failed:
        result["status"], result["error"] = "tls_error", _text(f"{type(failed).__name__}: {failed}")
    except (TimeoutError, socket.timeout) as failed:
        result["status"], result["error"] = "timeout", _text(f"{type(failed).__name__}: {failed}")
    except (OSError, http.client.HTTPException, ValueError) as failed:
        result["status"], result["error"] = "connection_error", _text(f"{type(failed).__name__}: {failed}")
    result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    if status is None:
        return result, 1

    result["http_status"] = status
    server = headers.get("Server") if headers is not None else None
    result["server_header"] = _text(server)[:100] if server else None
    build, document = _build(body)
    result["build"] = build
    edge = _EDGE_CODE.search(body)
    if status in _BLOCK_STATUSES and edge is not None:
        result["status"], result["blocked_by_edge"] = "edge_blocked", True
        result["error"] = f"the edge refused the request (error code {edge.group(1).decode('ascii')})"
        return result, 1
    if 300 <= status < 400:
        result["status"], result["error"] = "http_error", f"HTTP {status}: a redirect, not followed"
        return result, 1
    if status != 200:
        result["status"], result["error"] = "http_error", f"HTTP {status}" + (
            f" (error code {edge.group(1).decode('ascii')})" if edge is not None else "")
        return result, 1
    if document is None or document.get("status") != "ok" or not isinstance(document.get("checks"), dict):
        result["status"], result["error"] = "not_backend", "HTTP 200 without the backend's health document"
        return result, 1
    result["status"] = "ok"
    return result, 0


def main(base_url: str, *, timeout: float = TIMEOUT_SECONDS) -> int:
    """Print the result as one sorted, ASCII-only JSON line and return the exit code."""
    result, exit_code = probe_backend(base_url, timeout=timeout)
    print(json.dumps(result, sort_keys=True), flush=True)
    return exit_code
