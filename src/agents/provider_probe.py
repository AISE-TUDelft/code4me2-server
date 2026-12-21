"""The production probe: can participants get a model answer, without spending their allowance?

    PYTHONPATH=src python -m agents.provider_probe [--json] [--state-file PATH] [--allow-call]
        [--connection LABEL] [--min-remaining USD] [--plugin-commit SHA] [--openrouter-host HOST]

Run it where the backend runs (``docker compose exec backend python -m agents.provider_probe``):
the keys come from the backend's environment, exactly as the relay reads them
(:func:`agents.provider.resolve_api_key`), and the connections from its database.

What it probes: every provider connection that a metered arm (``code4me2-agent`` or
``goose``; Codex signs in with ChatGPT and uses no connection) of a live research study
uses, once per model that arm pins. A live study is ``is_research AND is_active`` and not
ended; one scheduled to start is included, so a deploy before its start is checked. The
model is the arm's frozen snapshot model (what the relay sends); the connection is the
snapshot's and, when it differs, the live profile row's (the managed relay reads that one).

1. Checks that cost no model call, per connection and model (the check ids of the record):

   * ``key_valid``: the connection is active, its secret's environment variable is set and
     the provider accepts the key. On OpenRouter, whose model list is public,
     ``GET <base_url>/key`` must answer 200. Elsewhere ``GET <base_url>/models`` must answer
     200 with the key AND refuse (401/403) the same request with an obviously invalid key; when
     it accepts that too, ``/models`` is public and only the one-token call can prove the key
     (``NOT_ATTEMPTED`` without ``--allow-call``: a dead subscription must not look valid);
   * ``model_listed``: the connection allows the model and ``/models`` lists it (a model that
     is gone is the 2026-12-11 failure);
   * ``model_priced``: a ``provider_model_price`` row exists (metered calls fail closed);
   * ``quota_headroom``: on OpenRouter, the remaining allowance of ``/key`` (FAIL at zero,
     WARN below ``--min-remaining``) with the free-tier flag and the rate limit; other hosts
     have no allowance endpoint, so only a passing one-token call shows headroom there.

2. Only with ``--allow-call``, which needs ``--state-file``: ``one_token_call``, one
   ``max_tokens: 1`` chat completion per connection and model, at most once per 12 hours.
   The call is written to the state file before it is sent, so neither a loop nor a crash
   can spend the participants' allowance. Within the 12 hours a remembered pass is
   ``NOT_ATTEMPTED`` (never a pass from memory) and a remembered failure stays ``FAIL``.

Output: one lane record (``code4me-e2e-lane/1``, lane and origin ``production``, the
deployed commits instead of a tree, one leg ``probe``) for ``python3 -m code4me_e2e
readiness --level production --evidence <file>``, with the per-connection detail beside it,
and ``scope.connection_labels``: null when every connection was in scope, else the
``--connection`` labels (such a record speaks for those connections only). Exit 0 only when
nothing failed, something was probed and ``key_valid``, ``model_listed`` and ``model_priced``
passed everywhere; 1 otherwise; 2 when the invocation is refused (nothing was read or sent).

Read-only on the database (a read-only transaction of SELECTs). Never printed or stored:
a key, an Authorization header, a URL's user info or query, OpenRouter's key ``label`` (a
masked key), more than 200 characters of a provider's free text.

The record's field names follow ``e2e/code4me_e2e/{lanes,claims,readiness}.py``; they are
repeated here because ``src/`` never imports ``e2e/``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

from agents.provider import OPENCODE_USER_AGENT, Upstream, upstream_request_headers
from research.study.agents.enums import METERED_FRAMEWORKS

__all__ = [
    "CHECK_IDS",
    "Connection",
    "ArmUse",
    "HttpRequest",
    "HttpResponse",
    "Options",
    "Rows",
    "TransportError",
    "build_sha",
    "main",
    "read_rows",
    "rows_from_records",
    "run_probe",
]

#: The lane-record schema ``readiness`` reads (``e2e/code4me_e2e/lanes.py::SCHEMA``).
SCHEMA = "code4me-e2e-lane/1"
STATE_SCHEMA = "code4me-provider-probe-state/1"
LANE = ORIGIN = "production"
LEG_ID = "probe"
PASS, FAIL, WARN, BLOCKED, NOT_ATTEMPTED = "PASS", "FAIL", "WARN", "BLOCKED", "NOT_ATTEMPTED"
PROVEN, FAILED, NOT_RUN = "PROVEN", "FAILED", "NOT_RUN"
PENDING = "PENDING"
#: The leg's check ids. ``model_priced`` has no claim of its own; ``production.model_listed`` needs it.
CHECK_IDS = ("key_valid", "model_listed", "model_priced", "quota_headroom", "one_token_call")
#: ``e2e/code4me_e2e/claims.py``: the production claims and the checks each needs (() = the whole leg).
#: A listed model without a price is refused by the relay, so it never proves ``production.model_listed``.
CLAIMS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("production.probe", ()),
    ("production.key_valid", ("key_valid",)),
    ("production.model_listed", ("model_listed", "model_priced")),
    ("production.quota_headroom", ("quota_headroom",)),
    ("production.one_token_call", ("one_token_call",)),
)
#: Checks that never need a model call: the leg passes only when all of them passed (and nothing failed).
REQUIRED_CHECKS = ("key_valid", "model_listed", "model_priced")
CALL_INTERVAL = timedelta(hours=12)
TIMEOUT_SECONDS = 20.0
TEXT_LIMIT = 200
REASON_LIMIT = 500
MAX_BODY_BYTES = 16 * 1024 * 1024
OPENROUTER_HOSTS = ("openrouter.ai",)
BUILD_SHA_ENV = "CODE4ME_BUILD_SHA"
#: One stable OpenCode session id for the probe (OpenCode refuses a call without one).
PROBE_SESSION_KEY = "code4me-provider-probe"
PROBE_PROMPT = "Reply with one word."

_SHA = re.compile(r"[0-9a-f]{40}")
_BEARER = re.compile(r"(?i)bearer\s+[^\s\"',;]+")
_KEY_LIKE = re.compile(r"(?i)\b(?:sk|rk|pk)-[A-Za-z0-9_.*\-]{4,}")
_CODE_CHARS = re.compile(r"[^A-Za-z0-9_.:\-]")


# ---------------------------------------------------------------------------
# Rows (the database adapter fills them; tests build them directly)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Connection:
    connection_id: str
    label: str
    base_url: str
    secret_ref: str
    #: ``models_json``: the models the connection allows (the relay refuses any other).
    models: Tuple[str, ...]
    is_active: bool


@dataclass(frozen=True)
class ArmUse:
    """One arm of a live study: the frozen model and the connection(s) its calls use."""

    study_id: str
    profile_id: str
    framework_version: str
    model: str
    connection_ids: Tuple[str, ...]


@dataclass(frozen=True)
class Rows:
    connections: Mapping[str, Connection]
    arms: Sequence[ArmUse]
    #: ``(connection_id, model)`` of every price row.
    prices: FrozenSet[Tuple[str, str]]


def _json_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def rows_from_records(arms: Iterable[Mapping[str, Any]], connections: Iterable[Mapping[str, Any]],
                      prices: Iterable[Mapping[str, Any]]) -> Rows:
    """The probe's rows from plain records (the shape :data:`ARMS_SQL` and friends return)."""
    parsed: Dict[str, Connection] = {}
    for record in connections:
        models = _json_value(record.get("models_json"))
        connection_id = str(record["connection_id"])
        parsed[connection_id] = Connection(
            connection_id=connection_id,
            label=str(record.get("label") or ""),
            base_url=str(record.get("base_url") or "").strip(),
            secret_ref=str(record.get("secret_ref") or "").strip(),
            models=tuple(str(item) for item in models) if isinstance(models, list) else (),
            is_active=bool(record.get("is_active")),
        )
    uses: List[ArmUse] = []
    for record in arms:
        snapshot = _json_value(record.get("snapshot"))
        snapshot = snapshot if isinstance(snapshot, Mapping) else {}
        ids: List[str] = []
        for value in (snapshot.get("connection_id"), record.get("live_connection_id")):
            if value and str(value) not in ids:
                ids.append(str(value))
        uses.append(ArmUse(
            study_id=str(record.get("study_id")),
            profile_id=str(record.get("profile_id")),
            # The registry's default when a snapshot names no runtime (agents/registry.py).
            framework_version=str(snapshot.get("framework_version") or "code4me2-agent").strip().lower(),
            model=str(snapshot.get("model") or ""),
            connection_ids=tuple(ids),
        ))
    return Rows(parsed, uses, frozenset((str(item["connection_id"]), str(item["model"])) for item in prices))


# ---------------------------------------------------------------------------
# HTTP (the transport is injected; :func:`httpx_transport` is the real one)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HttpRequest:
    method: str
    url: str
    headers: Mapping[str, str]
    body: Optional[bytes] = None
    timeout: float = TIMEOUT_SECONDS


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""


class TransportError(Exception):
    """No HTTP answer: ``kind`` is ``timeout``, ``connection``, ``tls`` or ``protocol``."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


Transport = Callable[[HttpRequest], HttpResponse]


def httpx_transport(request: HttpRequest) -> HttpResponse:
    """One request with httpx, the client the relay uses (same TLS roots and proxy settings)."""
    import httpx

    try:
        with httpx.Client(timeout=request.timeout, follow_redirects=False) as client:
            with client.stream(request.method, request.url, headers=dict(request.headers),
                               content=request.body) as response:
                chunks: List[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_BODY_BYTES:
                        break
                    chunks.append(chunk)
                headers = {key.lower(): value for key, value in response.headers.items()}
                return HttpResponse(response.status_code, headers, b"".join(chunks))
    except httpx.TimeoutException as error:
        raise TransportError("timeout", f"no answer within {request.timeout:g} s ({type(error).__name__})") from None
    except httpx.ConnectError as error:
        text = str(error)
        kind = "tls" if re.search(r"(?i)ssl|certificate|tls", text) else "connection"
        raise TransportError(kind, _transport_text(error, request.url)) from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        raise TransportError("protocol", _transport_text(error, request.url)) from None


def _transport_text(error: BaseException, url: str) -> str:
    return f"{type(error).__name__}: {str(error).replace(url, safe_url(url))}"


def safe_url(url: str) -> str:
    """``scheme://host[:port]/path``: never user info, a query or a fragment."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "<unparseable URL>"
    if ":" in host:
        host = f"[{host}]"
    return urlunsplit((parts.scheme, host + (f":{port}" if port else ""), parts.path, "", ""))


def is_openrouter(base_url: str, extra_hosts: Sequence[str] = ()) -> bool:
    try:
        host = (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        return False
    hosts = [*OPENROUTER_HOSTS, *(item.strip().lower() for item in extra_hosts if item.strip())]
    return any(host == known or host.endswith("." + known) for known in hosts)


def request_headers(base_url: str, api_key: str) -> Dict[str, str]:
    """The relay's provider headers (``agents.provider.upstream_request_headers``) plus its User-Agent."""
    headers = dict(upstream_request_headers(Upstream(base_url=base_url, api_key=api_key, model=""),
                                            session_key=PROBE_SESSION_KEY))
    headers.setdefault("User-Agent", OPENCODE_USER_AGENT)
    headers["Accept"] = "application/json"
    return headers


# ---------------------------------------------------------------------------
# Text that may leave the probe
# ---------------------------------------------------------------------------


def scrub(text: Any, secrets: Iterable[str] = (), limit: Optional[int] = TEXT_LIMIT) -> str:
    """One line of text without secrets, bearer values or key-like tokens, at most ``limit`` characters."""
    value = " ".join(str(text).split())
    for secret in sorted({item for item in secrets if item and len(item) >= 4}, key=len, reverse=True):
        value = value.replace(secret, "[redacted]")
    value = _BEARER.sub("Bearer [redacted]", value)
    value = _KEY_LIKE.sub("[redacted]", value)
    if limit is not None and len(value) > limit:
        value = value[: limit - 1] + "…"
    return value


def scrub_tree(value: Any, secrets: Sequence[str]) -> Any:
    """Every string of a JSON-like value with the secrets replaced (the last line of defence)."""
    if isinstance(value, str):
        for secret in sorted({item for item in secrets if item and len(item) >= 4}, key=len, reverse=True):
            value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, Mapping):
        return {scrub_tree(key, secrets): scrub_tree(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_tree(item, secrets) for item in value]
    return value


def _code(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool) or value == "":
        return None
    return _CODE_CHARS.sub("_", str(value))[:64]


def error_fields(body: bytes, secrets: Sequence[str]) -> Tuple[Optional[str], Optional[str]]:
    """``(code, message)`` of a provider error body; the message scrubbed and at most 200 characters.

    The code prefers a word over a number: a string ``error.code`` (OpenAI, the research
    gateway), OpenRouter's ``error.metadata.error_type``, ``error.type`` (OpenCode), then a
    numeric ``error.code``.
    """
    try:
        document = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError):
        document = None
    if not isinstance(document, Mapping):
        text = body.decode("utf-8", "replace") if body else ""
        return None, (scrub(text, secrets) or None)
    error = document.get("error")
    if isinstance(error, str):
        return _code(document.get("code") or document.get("type")), scrub(error, secrets)
    if not isinstance(error, Mapping):
        return _code(document.get("code") or document.get("type")), None
    metadata = error.get("metadata") if isinstance(error.get("metadata"), Mapping) else {}
    raw_code = error.get("code")
    code = next((item for item in (raw_code if isinstance(raw_code, str) else None, metadata.get("error_type"),
                                   error.get("type"), raw_code) if _code(item)), None)
    message = error.get("message")
    return _code(code), (scrub(message, secrets) if message else None)


def check(status: str, detail: str, *, http_status: Optional[int] = None, code: Optional[str] = None,
          secrets: Sequence[str] = ()) -> Dict[str, Any]:
    result: Dict[str, Any] = {"status": status, "detail": scrub(detail, secrets, limit=REASON_LIMIT)}
    if http_status is not None:
        result["http_status"] = int(http_status)
    if code:
        result["code"] = _code(code)
    return result


def answered(what: str, response: HttpResponse, secrets: Sequence[str]) -> Dict[str, Any]:
    """FAIL for a request that answered with a status other than the one wanted."""
    code, message = error_fields(response.body, secrets)
    detail = f"{what} answered HTTP {response.status}" + (f": {message}" if message else "")
    return check(FAIL, detail, http_status=response.status, code=code, secrets=secrets)


def unreachable(what: str, error: TransportError, secrets: Sequence[str]) -> Dict[str, Any]:
    return check(FAIL, f"{what} got no answer: {error.detail}", code=error.kind, secrets=secrets)


# ---------------------------------------------------------------------------
# The probe (pure: rows, environment, transport, state and clock are injected)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Options:
    allow_call: bool = False
    connections: Tuple[str, ...] = ()
    min_remaining: Optional[float] = None
    openrouter_hosts: Tuple[str, ...] = ()
    plugin_commit: Optional[str] = None


@dataclass
class _Target:
    connection_id: str
    model: str
    studies: List[str] = field(default_factory=list)
    profiles: List[str] = field(default_factory=list)


@dataclass
class _Run:
    environ: Mapping[str, str]
    transport: Transport
    options: Options
    state: Dict[str, Dict[str, Any]]
    save_state: Optional[Callable[[Mapping[str, Mapping[str, Any]]], None]]
    clock: Callable[[], datetime]
    prices: FrozenSet[Tuple[str, str]]
    secrets: List[str]
    calls_made: int = 0


def build_sha(environ: Mapping[str, str]) -> Optional[str]:
    """The deployed commit from ``CODE4ME_BUILD_SHA`` (40 hex, lower-cased), else None."""
    value = str(environ.get(BUILD_SHA_ENV) or "").strip().lower()
    return value if _SHA.fullmatch(value) else None


def plan(rows: Rows, labels: Sequence[str]) -> Tuple[Dict[str, List[_Target]], List[Dict[str, Any]]]:
    """The (connection, model) pairs to probe, by connection id, and the arms that use no connection."""
    by_key: Dict[Tuple[str, str], _Target] = {}
    not_probed: List[Dict[str, Any]] = []
    for arm in rows.arms:
        if arm.framework_version not in METERED_FRAMEWORKS:
            not_probed.append({"study_id": arm.study_id, "profile_id": arm.profile_id,
                               "framework_version": arm.framework_version,
                               "why": "this runtime uses no provider connection (not metered)"})
            continue
        for connection_id in arm.connection_ids or ("",):
            target = by_key.setdefault((connection_id, arm.model), _Target(connection_id, arm.model))
            if arm.study_id not in target.studies:
                target.studies.append(arm.study_id)
            if arm.profile_id not in target.profiles:
                target.profiles.append(arm.profile_id)
    grouped: Dict[str, List[_Target]] = {}
    for (connection_id, _), target in by_key.items():
        connection = rows.connections.get(connection_id)
        if labels and (connection is None or connection.label not in labels):
            continue
        grouped.setdefault(connection_id, []).append(target)

    def order(connection_id: str) -> Tuple[str, str]:
        connection = rows.connections.get(connection_id)
        return (connection.label if connection else "", connection_id)

    return ({connection_id: sorted(grouped[connection_id], key=lambda item: item.model)
             for connection_id in sorted(grouped, key=order)}, not_probed)


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def state_key(connection_id: str, model: str) -> str:
    return f"{connection_id}|{model}"


def _listed_ids(body: bytes) -> Optional[set]:
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    data = document.get("data") if isinstance(document, Mapping) else document
    if not isinstance(data, list):
        return None
    return {str(item["id"]) for item in data if isinstance(item, Mapping) and item.get("id")} | {
        item for item in data if isinstance(item, str)}


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def allowance_report(data: Mapping[str, Any]) -> Dict[str, Any]:
    """What ``/key`` says about the allowance; never its ``label`` (OpenRouter puts a masked key there)."""
    rate = data.get("rate_limit") if isinstance(data.get("rate_limit"), Mapping) else {}
    return {
        "limit": _number(data.get("limit")),
        "limit_remaining": _number(data.get("limit_remaining")),
        "usage": _number(data.get("usage")),
        "is_free_tier": data.get("is_free_tier") if isinstance(data.get("is_free_tier"), bool) else None,
        "rate_limit": {"requests": _number(rate.get("requests")),
                       "interval": scrub(rate.get("interval"), limit=20) if rate.get("interval") is not None else None},
    }


def allowance_check(report: Mapping[str, Any], min_remaining: Optional[float]) -> Dict[str, Any]:
    remaining, limit = report["limit_remaining"], report["limit"]
    free = " (free tier)" if report.get("is_free_tier") else ""
    if remaining is None:
        if limit is None:
            return check(PASS, f"GET /key: no credit limit on this key{free}")
        return check(WARN, f"GET /key: limit {limit} but no remaining allowance reported{free}", code="allowance_unknown")
    if remaining <= 0:
        return check(FAIL, f"GET /key: the remaining allowance is {remaining} of {limit}{free}; every model call "
                           "is refused", code="allowance_exhausted")
    if min_remaining is not None and remaining < min_remaining:
        return check(WARN, f"GET /key: {remaining} remaining of {limit}, below --min-remaining {min_remaining:g}{free}",
                     code="allowance_low")
    return check(PASS, f"GET /key: {remaining} remaining of {limit}{free}")


def _one_token_call(run: _Run, connection: Connection, target: _Target, headers: Mapping[str, str]) -> Dict[str, Any]:
    """POST one ``max_tokens: 1`` chat completion, recorded in the state before it is sent."""
    if run.save_state is None:
        raise ValueError("a one-token call needs a state file (the 12-hour rule)")
    secrets = run.secrets
    now = run.clock()
    key = state_key(connection.connection_id, target.model)
    last = run.state.get(key)
    if last is not None:
        called_at = _parse_time(last.get("called_at"))
        if called_at is None or now - called_at < CALL_INTERVAL:
            when = called_at.isoformat() if called_at else "an unreadable time"
            next_at = ((called_at or now) + CALL_INTERVAL).isoformat()
            status = last.get("status")
            if status == PASS:
                return check(NOT_ATTEMPTED, f"not called: the last call at {when} passed; the next call is allowed "
                                            f"after {next_at} (one call per 12 h)", code="within_12_hours")
            if status == PENDING:
                return check(FAIL, f"the call started at {when} recorded no result; no new call before {next_at}",
                             code="result_unknown")
            remembered = last.get("detail") or "failed"
            return check(FAIL, f"remembered from the call at {when} (no new call before {next_at}): {remembered}",
                         http_status=last.get("http_status") if isinstance(last.get("http_status"), int) else None,
                         code=last.get("code") or "remembered_failure", secrets=secrets)
    record = {"connection_id": connection.connection_id, "label": connection.label, "model": target.model,
              "called_at": now.isoformat(), "status": PENDING}
    run.state[key] = record
    run.save_state(run.state)  # before the call: a crash cannot lead to a second call within 12 h
    run.calls_made += 1
    body = json.dumps({"model": target.model, "messages": [{"role": "user", "content": PROBE_PROMPT}],
                       "max_tokens": 1, "stream": False}).encode("utf-8")
    request = HttpRequest("POST", connection.base_url.rstrip("/") + "/chat/completions",
                          {**headers, "Content-Type": "application/json"}, body, TIMEOUT_SECONDS)
    result = _judge_answer(request, run.transport, secrets)
    run.state[key] = {**record, "status": result["status"], "http_status": result.get("http_status"),
                      "code": result.get("code"), "detail": result["detail"]}
    run.save_state(run.state)
    return result


def _judge_answer(request: HttpRequest, transport: Transport, secrets: Sequence[str]) -> Dict[str, Any]:
    what = "POST /chat/completions (max_tokens 1)"
    try:
        response = transport(request)
    except TransportError as error:
        return unreachable(what, error, secrets)
    if not 200 <= response.status < 300:
        return answered(what, response, secrets)
    try:
        document = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        document = None
    if not isinstance(document, Mapping):
        return check(FAIL, f"{what} answered HTTP {response.status} with a body that is not a JSON object",
                     http_status=response.status, code="invalid_json")
    if document.get("error"):
        code, message = error_fields(response.body, secrets)
        return check(FAIL, f"{what} answered HTTP {response.status} with an error" + (f": {message}" if message else ""),
                     http_status=response.status, code=code or "error_in_body", secrets=secrets)
    choices = document.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(first, Mapping):
        return check(FAIL, f"{what} answered HTTP {response.status} without a choice", http_status=response.status,
                     code="no_choice")
    if first.get("error"):
        code, message = error_fields(json.dumps({"error": first.get("error")}).encode("utf-8"), secrets)
        return check(FAIL, f"{what} answered HTTP {response.status} with an error in its choice"
                           + (f": {message}" if message else ""), http_status=response.status,
                     code=code or "choice_error", secrets=secrets)
    if not isinstance(first.get("message"), Mapping):
        return check(FAIL, f"{what} answered HTTP {response.status} with a choice without a message",
                     http_status=response.status, code="no_message")
    finish = first.get("finish_reason")
    return check(PASS, f"{what} answered HTTP {response.status} with a choice"
                       + (f" (finish_reason {scrub(finish, limit=40)})" if finish else ""), http_status=response.status)


def probe_connection(run: _Run, connection_id: str, connection: Optional[Connection],
                     targets: Sequence[_Target]) -> Dict[str, Any]:
    """Every check of one connection and its models."""
    secrets = run.secrets
    options = run.options
    entry: Dict[str, Any] = {
        "connection_id": connection_id or None,
        "label": connection.label if connection else None,
        "base_url": safe_url(connection.base_url) if connection else None,
        "secret_ref": connection.secret_ref if connection else None,
        "openrouter": bool(connection and is_openrouter(connection.base_url, options.openrouter_hosts)),
        "requests": [],
    }
    blocked: Optional[str] = None
    api_key = ""
    if connection is None:
        key_check = check(FAIL, "a live study's arm names a provider connection that does not exist; the relay "
                                "answers 503 CONNECTION_MISSING", code="connection_missing")
        blocked = "the connection does not exist"
    elif not connection.is_active:
        key_check = check(FAIL, "the connection is inactive; the relay answers 503 CONNECTION_INACTIVE",
                          code="connection_inactive")
        blocked = "the connection is inactive"
    elif not connection.secret_ref:
        key_check = check(FAIL, "the connection names no secret; the relay answers 503 SECRET_REF_MISSING",
                          code="secret_ref_missing")
        blocked = "the connection names no secret"
    else:
        api_key = str(run.environ.get(connection.secret_ref) or "").strip()
        if not api_key:
            key_check = check(FAIL, f"${connection.secret_ref} is not set in this environment (the relay answers 503 "
                                    "SECRET_MISSING); run the probe where the backend runs", code="secret_missing")
            blocked = f"${connection.secret_ref} is not set"
        else:
            run.secrets.append(api_key)
            key_check = None

    listed: Optional[set] = None
    #: Why ``key_valid`` waits for the one-token call (a public ``/models``), else None.
    key_pending: Optional[str] = None
    models_response: Optional[HttpResponse] = None
    models_failure: Optional[Dict[str, Any]] = None
    allowance: Optional[Dict[str, Any]] = None
    allowance_result: Optional[Dict[str, Any]] = None
    headers: Dict[str, str] = {}
    if blocked is None and connection is not None:
        headers = request_headers(connection.base_url, api_key)
        base = connection.base_url.rstrip("/")

        def get(path: str) -> Tuple[Optional[HttpResponse], Optional[Dict[str, Any]]]:
            try:
                response = run.transport(HttpRequest("GET", base + path, headers, None, TIMEOUT_SECONDS))
            except TransportError as error:
                entry["requests"].append({"request": f"GET {path}", "error": error.kind})
                return None, unreachable(f"GET {path}", error, secrets)
            entry["requests"].append({"request": f"GET {path}", "http_status": response.status})
            return response, None

        models_response, models_failure = get("/models")
        if models_response is not None and models_response.status == 200:
            listed = _listed_ids(models_response.body)
        elif models_response is not None:
            models_failure = answered("GET /models", models_response, secrets)
        if entry["openrouter"]:
            key_response, key_failure = get("/key")
            data = None
            if key_response is not None and key_response.status == 200:
                try:
                    document = json.loads(key_response.body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    document = None
                data = document.get("data") if isinstance(document, Mapping) else None
                if not isinstance(data, Mapping):
                    key_failure = check(FAIL, "GET /key answered HTTP 200 without a key document",
                                        http_status=200, code="invalid_key_document")
            elif key_response is not None:
                key_failure = answered("GET /key", key_response, secrets)
            if models_response is not None and models_response.status in (401, 403):
                key_check = models_failure
            elif key_failure is None and isinstance(data, Mapping):
                key_check = check(PASS, "GET /key accepted the key")
                allowance = allowance_report(data)
                allowance_result = allowance_check(allowance, options.min_remaining)
            else:
                key_check = key_failure
        elif models_response is not None and models_response.status == 200:
            # A 200 proves the key only if the same request with an invalid key is refused.
            control_status, control_text = _invalid_key_control(run, connection, base, entry)
            if control_status in (401, 403):
                key_check = check(PASS, f"GET /models accepted the key and refused an invalid one (HTTP "
                                        f"{control_status})")
            elif control_status == 200:
                key_pending = "GET /models is public here (an invalid key got HTTP 200 too)"
            else:
                key_pending = f"the invalid-key control of GET /models was inconclusive ({control_text})"
        else:
            key_check = models_failure
    assert key_check is not None or key_pending is not None
    entry["key_valid"] = key_check  # decided after the calls when it is pending
    entry["allowance"] = allowance
    key_ok = key_check is not None and key_check["status"] == PASS

    models: List[Dict[str, Any]] = []
    for target in targets:
        item: Dict[str, Any] = {"model": target.model, "studies": list(target.studies),
                                "profiles": list(target.profiles)}
        # listed
        if connection is not None and target.model not in connection.models:
            item["listed"] = check(FAIL, f"the connection does not allow {target.model!r}; the relay answers 503 "
                                         "MODEL_NOT_ALLOWED", code="model_not_allowed")
        elif blocked is not None:
            item["listed"] = check(NOT_ATTEMPTED, f"not checked: {blocked}")
        elif models_failure is not None:
            item["listed"] = models_failure
        elif listed is None:
            item["listed"] = check(FAIL, "GET /models answered HTTP 200 without a model list",
                                   http_status=200, code="invalid_model_list")
        elif target.model in listed:
            item["listed"] = check(PASS, f"GET /models lists it ({len(listed)} models)")
        else:
            item["listed"] = check(FAIL, f"GET /models does not list {target.model!r} ({len(listed)} models listed): "
                                         "the provider no longer serves it", code="model_not_listed")
        # priced
        if (target.connection_id, target.model) in run.prices:
            item["priced"] = check(PASS, "a provider_model_price row exists")
        else:
            item["priced"] = check(FAIL, "no provider_model_price row: metered calls are refused (503 price_missing)",
                                   code="price_missing")
        # answers
        if not options.allow_call:
            item["answers"] = check(NOT_ATTEMPTED, "not called: --allow-call was not given (the checks above cost "
                                                   "no model call)")
        elif blocked is not None or not (key_ok or key_pending is not None):
            item["answers"] = check(NOT_ATTEMPTED, "not called: the key check did not pass")
        elif connection is not None and target.model not in connection.models:
            item["answers"] = check(NOT_ATTEMPTED, "not called: the relay refuses this model anyway")
        else:
            assert connection is not None
            item["answers"] = _one_token_call(run, connection, target, headers)
        # allowance
        if blocked is not None:
            item["allowance"] = check(NOT_ATTEMPTED, f"not checked: {blocked}")
        elif entry["openrouter"]:
            item["allowance"] = dict(allowance_result) if allowance_result else check(
                NOT_ATTEMPTED, "not checked: the key document could not be read (see key_valid)")
        elif item["answers"]["status"] == PASS:
            item["allowance"] = check(PASS, "a one-token call succeeded in this run")
        else:
            host = urlsplit(connection.base_url).hostname if connection else None
            item["allowance"] = check(NOT_ATTEMPTED, f"{host or 'this host'} has no allowance endpoint; only a "
                                                     "passing one-token call (--allow-call) shows headroom")
        models.append(item)
    if key_pending is not None:
        entry["key_valid"] = key_from_calls(key_pending, [item["answers"] for item in models], options.allow_call)
    entry["models"] = models
    return entry


#: The bearer of the negative control: obviously not a key, and never the connection's real one.
INVALID_KEY = "code4me-provider-probe-invalid-key"


def _invalid_key_control(run: _Run, connection: Connection, base: str,
                         entry: Dict[str, Any]) -> Tuple[Optional[int], str]:
    """``GET /models`` once more with :data:`INVALID_KEY`: ``(status or None, what happened)``."""
    headers = request_headers(connection.base_url, INVALID_KEY)
    label = "GET /models (invalid-key control)"
    try:
        response = run.transport(HttpRequest("GET", base + "/models", headers, None, TIMEOUT_SECONDS))
    except TransportError as error:
        entry["requests"].append({"request": label, "error": error.kind})
        return None, f"no answer: {error.kind}"
    entry["requests"].append({"request": label, "http_status": response.status})
    return response.status, f"HTTP {response.status}"


def key_from_calls(pending: str, answers: Sequence[Mapping[str, Any]], allow_call: bool) -> Dict[str, Any]:
    """``key_valid`` where ``/models`` cannot tell: the one-token call decides, and nothing else does."""
    passed = next((item for item in answers if item.get("status") == PASS), None)
    if passed is not None:
        return check(PASS, f"the one-token call accepted the key ({pending})")
    refused = next((item for item in answers if item.get("status") == FAIL and item.get("http_status") in (401, 403)),
                   None)
    if refused is not None:
        return check(FAIL, f"the one-token call refused the key ({pending}): {refused.get('detail')}",
                     http_status=refused.get("http_status"), code=refused.get("code") or "key_refused")
    if not allow_call:
        return check(NOT_ATTEMPTED, f"not proven: {pending}; only the one-token call (--allow-call) proves the key "
                                    "here", code="key_unproven")
    reason = next((item.get("detail") for item in answers if item.get("detail")), "no call was made")
    return check(NOT_ATTEMPTED, f"not proven: {pending}, and the one-token call did not show it: {reason}",
                 code="key_unproven")


#: Per-model result key -> check id.
_MODEL_CHECKS = (("listed", "model_listed"), ("priced", "model_priced"), ("allowance", "quota_headroom"),
                 ("answers", "one_token_call"))


def aggregate(values: Sequence[str]) -> str:
    """FAIL if any failed; PASS only when every one passed (a WARN passes); else NOT_ATTEMPTED."""
    if not values:
        return NOT_ATTEMPTED
    if FAIL in values:
        return FAIL
    if all(value in (PASS, WARN) for value in values):
        return PASS
    return NOT_ATTEMPTED


def claim_status(checks_needed: Sequence[str], leg: Mapping[str, Any]) -> str:
    """``e2e/code4me_e2e/lanes.py::claim_status`` for one leg record."""
    status = leg.get("status")
    if not checks_needed:
        return {PASS: PROVEN, FAIL: FAILED, BLOCKED: BLOCKED}.get(status, NOT_RUN)
    if status not in (PASS, FAIL, BLOCKED):
        return NOT_RUN
    observed = [leg["checks"].get(name) for name in checks_needed]
    if FAIL in observed:
        return FAILED
    if status == BLOCKED or BLOCKED in observed:
        return BLOCKED
    if all(value == PASS for value in observed):
        return PROVEN
    return NOT_RUN


def _clip(text: str, limit: int = REASON_LIMIT) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def record(*, started: datetime, finished: datetime, deployed_server: Optional[str], options: Options,
           leg_status: str, checks: Mapping[str, str], reason: str, connections: Sequence[Mapping[str, Any]],
           not_probed: Sequence[Mapping[str, Any]], warnings: Sequence[str], calls_made: int) -> Dict[str, Any]:
    """The lane record ``readiness --level production`` reads."""
    leg = {"id": LEG_ID, "status": leg_status, "reason": _clip(reason),
           "seconds": round(max((finished - started).total_seconds(), 0.0), 1), "report": None,
           "checks": {name: checks.get(name, NOT_ATTEMPTED) for name in CHECK_IDS}}
    claims = [{"id": claim_id, "status": claim_status(needed, leg), "leg": LEG_ID, "leg_status": leg_status,
               "checks": {name: leg["checks"].get(name) for name in needed}} for claim_id, needed in CLAIMS]
    return {
        "schema": SCHEMA,
        "run_id": "probe-" + started.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "lane": LANE,
        "origin": ORIGIN,
        "run_url": None,
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "deployed": {"code4me2-server": deployed_server, "code4me2": options.plugin_commit},
        # null: every connection a live study uses was in scope; a list: only these labels (--connection),
        # so the record cannot speak for "every connection" (readiness refuses it for production claims).
        "scope": {"connection_labels": sorted(set(options.connections)) or None},
        "model": {"mode": "production", "allow_call": options.allow_call, "one_token_calls": calls_made},
        "legs": [leg],
        "claims": claims,
        "connections": list(connections),
        "not_probed": list(not_probed),
        "warnings": list(warnings),
        "ok": leg_status == PASS,
    }


def run_probe(rows: Rows, *, environ: Mapping[str, str], transport: Transport, options: Options = Options(),
              state: Optional[Mapping[str, Mapping[str, Any]]] = None,
              save_state: Optional[Callable[[Mapping[str, Mapping[str, Any]]], None]] = None,
              clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
              secrets: Sequence[str] = ()) -> Dict[str, Any]:
    """Probe every connection and model a live study's metered arm uses; return the lane record."""
    if options.allow_call and save_state is None:
        raise ValueError("--allow-call needs a state file (the 12-hour rule)")
    started = clock()
    run = _Run(environ=environ, transport=transport, options=options,
               state={key: dict(value) for key, value in (state or {}).items()}, save_state=save_state,
               clock=clock, prices=rows.prices, secrets=[item for item in secrets if item])
    grouped, not_probed = plan(rows, options.connections)
    entries = [probe_connection(run, connection_id, rows.connections.get(connection_id), targets)
               for connection_id, targets in grouped.items()]

    per_check: Dict[str, List[str]] = {name: [] for name in CHECK_IDS}
    findings: Dict[str, List[str]] = {name: [] for name in CHECK_IDS}
    warnings: List[str] = []
    for entry in entries:
        name = entry["label"] or entry["connection_id"] or "(no connection)"
        per_check["key_valid"].append(entry["key_valid"]["status"])
        findings["key_valid"].append(f"{name}: {entry['key_valid']['detail']}")
        for item in entry["models"]:
            for key, check_id in _MODEL_CHECKS:
                result = item[key]
                per_check[check_id].append(result["status"])
                findings[check_id].append(f"{name}/{item['model']}: {result['detail']}")
                if result["status"] == WARN:
                    warnings.append(f"{check_id} {name}/{item['model']}: {result['detail']}")
    checks = {name: aggregate(values) for name, values in per_check.items()}

    deployed_server = build_sha(environ)
    if deployed_server is None:
        warnings.insert(0, f"{BUILD_SHA_ENV} is not set to a 40-hex commit here: readiness cannot pair this record "
                           "with a deployed server commit")
    if not entries:
        scope = f" on connection(s) {', '.join(options.connections)}" if options.connections else ""
        leg_status, reason = NOT_ATTEMPTED, (f"nothing probed: no metered arm of a live study uses a provider "
                                             f"connection{scope}")
    elif FAIL in checks.values():
        leg_status = FAIL
        reason = "; ".join(f"{name} FAIL ({next((text for status, text in zip(per_check[name], findings[name]) if status == FAIL), '')})"
                           for name in CHECK_IDS if checks[name] == FAIL)
    else:
        # Nothing failed; the leg passes only when what every probe can check without a call passed.
        leg_status = PASS if all(checks[name] == PASS for name in REQUIRED_CHECKS) else NOT_ATTEMPTED
        notes = [f"{name} not attempted ({next((text for status, text in zip(per_check[name], findings[name]) if status == NOT_ATTEMPTED), '')})"
                 for name in CHECK_IDS if checks[name] == NOT_ATTEMPTED]
        reason = "; ".join(notes + [f"WARN {text}" for text in warnings if not text.startswith(BUILD_SHA_ENV)])
        if leg_status == NOT_ATTEMPTED:
            reason = "not proven: " + reason
    document = record(started=started, finished=clock(), deployed_server=deployed_server, options=options,
                      leg_status=leg_status, checks=checks, reason=reason, connections=entries,
                      not_probed=not_probed, warnings=warnings, calls_made=run.calls_made)
    return scrub_tree(document, run.secrets)


def blocked_record(why: str, *, environ: Mapping[str, str], options: Options, started: datetime,
                   finished: datetime) -> Dict[str, Any]:
    """The record of a run that could not read what to probe (nothing was sent)."""
    deployed = build_sha(environ)
    return record(started=started, finished=finished, deployed_server=deployed, options=options,
                  leg_status=BLOCKED, checks={}, reason=why, connections=[], not_probed=[],
                  warnings=[] if deployed else [f"{BUILD_SHA_ENV} is not set to a 40-hex commit here"], calls_made=0)


# ---------------------------------------------------------------------------
# Database adapter (thin: three SELECTs in a read-only transaction)
# ---------------------------------------------------------------------------

#: The arms of live research studies: the frozen snapshot (model, runtime, connection) and the
#: live profile row's connection (what the managed relay resolves).
ARMS_SQL = """
SELECT s.study_id::text AS study_id, sap.profile_id::text AS profile_id,
       sap.profile_snapshot_json AS snapshot, ap.connection_id::text AS live_connection_id
FROM public.study AS s
JOIN public.study_agent_profile AS sap ON sap.study_id = s.study_id
LEFT JOIN public.agent_profile AS ap ON ap.profile_id = sap.profile_id
WHERE s.is_research AND s.is_active AND (s.ends_at IS NULL OR s.ends_at > :now)
ORDER BY s.study_id, sap.selection_order
"""
CONNECTIONS_SQL = """
SELECT connection_id::text AS connection_id, label, base_url, secret_ref, models_json, is_active
FROM public.provider_connection
"""
PRICES_SQL = """
SELECT connection_id::text AS connection_id, model FROM public.provider_model_price
"""
READ_ONLY_OPTIONS = "-c default_transaction_read_only=on"


def database_url(environ: Mapping[str, str]):
    """The backend's database (``DB_*``), as ``App`` builds it; the password never appears in text."""
    from sqlalchemy.engine import URL

    missing = [name for name in ("DB_HOST", "DB_NAME", "DB_USER") if not environ.get(name)]
    if missing:
        raise RuntimeError(f"{', '.join(missing)} not set: run the probe where the backend runs")
    return URL.create("postgresql", username=environ["DB_USER"], password=environ.get("DB_PASSWORD") or None,
                      host=environ["DB_HOST"], port=int(environ.get("DB_PORT") or 5432), database=environ["DB_NAME"])


def read_rows(environ: Mapping[str, str], now: datetime, *, engine_factory: Optional[Callable[..., Any]] = None) -> Rows:
    """Read the arms, connections and prices; SELECT only, in a read-only transaction."""
    from sqlalchemy import text
    from sqlalchemy.pool import NullPool

    if engine_factory is None:
        from sqlalchemy import create_engine as engine_factory
    engine = engine_factory(database_url(environ), poolclass=NullPool,
                            connect_args={"connect_timeout": int(TIMEOUT_SECONDS), "options": READ_ONLY_OPTIONS})
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            arms = [dict(row) for row in connection.execute(text(ARMS_SQL), {"now": now}).mappings()]
            connections = [dict(row) for row in connection.execute(text(CONNECTIONS_SQL)).mappings()]
            prices = [dict(row) for row in connection.execute(text(PRICES_SQL)).mappings()]
            connection.rollback()
    finally:
        engine.dispose()
    return rows_from_records(arms, connections, prices)


# ---------------------------------------------------------------------------
# State file (the 12-hour rule)
# ---------------------------------------------------------------------------


class StateError(RuntimeError):
    pass


def load_state(path: Path) -> Dict[str, Dict[str, Any]]:
    """The remembered calls, or {} for a file that does not exist yet. Anything else unreadable refuses."""
    if not path.exists():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise StateError(f"the state file cannot be read ({type(error).__name__})") from None
    calls = document.get("calls") if isinstance(document, Mapping) else None
    if not isinstance(document, Mapping) or document.get("schema") != STATE_SCHEMA or not isinstance(calls, Mapping):
        raise StateError(f"the state file is not a {STATE_SCHEMA} document")
    for key, value in calls.items():
        if not isinstance(value, Mapping) or not isinstance(value.get("called_at"), str) \
                or not isinstance(value.get("status"), str):
            raise StateError(f"the state file has an unreadable entry for {scrub(key, limit=120)!r}")
    return {str(key): dict(value) for key, value in calls.items()}


def write_state(path: Path, calls: Mapping[str, Mapping[str, Any]], secrets: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    document = scrub_tree({"schema": STATE_SCHEMA, "calls": dict(calls)}, secrets)
    temporary.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


@contextlib.contextmanager
def state_lock(path: Path) -> Iterator[None]:
    """One probe per state file at a time (POSIX ``flock``; elsewhere no lock)."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path.with_name(path.name + ".lock"), "a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise StateError("another probe holds this state file") from None
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


# ---------------------------------------------------------------------------
# CLI (thin)
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agents.provider_probe",
        description="Probe the provider connections live studies use; print a production lane record.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="print the lane record as JSON")
    parser.add_argument("--state-file", type=Path, help="remembers one-token calls (needed by --allow-call)")
    parser.add_argument("--allow-call", action="store_true",
                        help="one max_tokens 1 call per connection and model, at most once per 12 h")
    parser.add_argument("--connection", action="append", default=[], metavar="LABEL",
                        help="probe only this connection label (repeatable)")
    parser.add_argument("--min-remaining", type=float, metavar="USD",
                        help="WARN when OpenRouter's remaining allowance is below this (zero always FAILs)")
    parser.add_argument("--plugin-commit", metavar="SHA", help="the plugin commit participants run (40 hex)")
    parser.add_argument("--openrouter-host", action="append", default=[], metavar="HOST",
                        help="also read GET <base_url>/key on this host (an OpenRouter-compatible double)")
    return parser


def _refuse(reason: str, detail: str, as_json: bool, stdout, stderr) -> int:
    if as_json:
        print(json.dumps({"schema": SCHEMA, "lane": LANE, "refused": True, "reason": reason, "detail": detail},
                         indent=2), file=stdout)
    else:
        print(f"provider probe refused ({reason}): {detail}", file=stderr)
    return 2


def print_summary(document: Mapping[str, Any], stream) -> None:
    leg = document["legs"][0]
    server = document["deployed"]["code4me2-server"]
    print(f"production probe: {leg['status']}  (server {server[:12] if server else 'unknown'}, "
          f"{document['model']['one_token_calls']} one-token call(s))", file=stream)
    print("  " + "  ".join(f"{name} {status}" for name, status in leg["checks"].items()), file=stream)
    for entry in document["connections"]:
        name = entry["label"] or entry["connection_id"]
        print(f"  {name} ({entry['base_url']}): key_valid {entry['key_valid']['status']} "
              f"({entry['key_valid']['detail']})", file=stream)
        for item in entry["models"]:
            parts = "; ".join(f"{key} {item[key]['status']}" + (f" ({item[key]['detail']})"
                                                                if item[key]["status"] != PASS else "")
                              for key, _ in _MODEL_CHECKS)
            print(f"    {item['model']}: {parts}", file=stream)
    for text in document["warnings"]:
        print(f"  warning: {text}", file=stream)
    if leg["reason"]:
        print(f"  {leg['reason']}", file=stream)


def main(argv: Optional[Sequence[str]] = None, *, environ: Optional[Mapping[str, str]] = None,
         transport: Optional[Transport] = None,
         rows_reader: Optional[Callable[[Mapping[str, str], datetime], Rows]] = None,
         clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc), stdout=None, stderr=None) -> int:
    args = build_parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    transport = transport or httpx_transport
    rows_reader = rows_reader or read_rows
    if args.allow_call and args.state_file is None:
        return _refuse("allow_call_needs_state_file", "--allow-call is refused without --state-file: the state file "
                       "is what keeps the calls to one per connection and model per 12 h", args.as_json, stdout, stderr)
    plugin_commit = (args.plugin_commit or "").strip().lower() or None
    if plugin_commit is not None and not _SHA.fullmatch(plugin_commit):
        return _refuse("invalid_plugin_commit", "--plugin-commit must be a 40-hex commit", args.as_json, stdout, stderr)
    if args.min_remaining is not None and not (math.isfinite(args.min_remaining) and args.min_remaining >= 0):
        return _refuse("invalid_min_remaining", "--min-remaining must be a non-negative number", args.as_json,
                       stdout, stderr)
    options = Options(allow_call=args.allow_call, connections=tuple(args.connection),
                      min_remaining=args.min_remaining, openrouter_hosts=tuple(args.openrouter_host),
                      plugin_commit=plugin_commit)
    known_secrets = [str(environ.get("DB_PASSWORD") or "")]

    state_path: Optional[Path] = args.state_file
    lock = state_lock(state_path) if state_path is not None else contextlib.nullcontext()
    try:
        with lock:
            state = load_state(state_path) if state_path is not None else {}
            started = clock()
            try:
                rows = rows_reader(environ, started)
            except Exception as error:  # noqa: BLE001 - reported as a blocked probe, never a traceback
                document = blocked_record(
                    f"could not read the provider connections: {type(error).__name__}: {scrub(error, known_secrets)}",
                    environ=environ, options=options, started=started, finished=clock())
            else:
                secrets = known_secrets + [str(environ.get(item.secret_ref) or "")
                                           for item in rows.connections.values() if item.secret_ref]
                save = (lambda calls: write_state(state_path, calls, secrets)) if state_path is not None else None
                document = run_probe(rows, environ=environ, transport=transport, options=options, state=state,
                                     save_state=save, clock=clock, secrets=secrets)
    except StateError as error:
        return _refuse("state_file_unusable", str(error), args.as_json, stdout, stderr)
    if args.as_json:
        print(json.dumps(document, indent=2), file=stdout)
    else:
        print_summary(document, stdout)
    return 0 if document["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
