from __future__ import annotations

import http.client
import json
import logging
import os
import platform
import re
import stat
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock, Thread
from typing import TYPE_CHECKING, Any, Iterable
from urllib import error, request
from urllib.parse import urlparse

from code4me2_agent.tls import USER_AGENT, https_context

if TYPE_CHECKING:
    import ssl

    from code4me2_agent.config import ServerAgentConfig

logger = logging.getLogger(__name__)


def _log_secrets_enabled() -> bool:
    return os.environ.get("CODE4ME_ACP_LOG_SECRETS", "").lower() in {"1", "true", "yes"}


def _secret_for_log(value: str | None) -> str:
    if not value:
        return "missing"
    if _log_secrets_enabled():
        return value
    return "present"


class AcpAuthorizationFailure(Exception):
    """A backend request was rejected or could not complete.

    ``status_code`` carries the HTTP status when one was received and
    ``transient`` marks network-level failures, so callers can decide whether
    a retry is worthwhile without parsing messages. ``reason_code`` and
    ``reason`` are what the error body said (see ``error_reason``), when it said
    anything readable.
    """

    def __init__(
        self,
        message: str = "",
        *,
        status_code: int | None = None,
        transient: bool = False,
        reason_code: str | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.transient = transient
        self.reason_code = reason_code
        self.reason = reason


class AcpTransportFailure(AcpAuthorizationFailure):
    """The backend could not be reached, or its answer never arrived (transient).

    The message is a plain sentence about the connection, never Python's own text.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, transient=True)


class AcpUnreadableResponse(AcpAuthorizationFailure):
    """The backend answered 2xx, but its body could not be read (not retried: the
    call it answered may already have been charged)."""


#: At most this much of an error body is read, within this many seconds, and this much
#: of its message kept (see ``_read_error_body`` for the reader limits).
_REASON_BODY_BYTES = 8192
_REASON_READ_SECONDS = 2.0
_REASON_READ_CHUNK = 1024
_REASON_READERS_MAX = 4
_REASON_SKIP_SECONDS = 60.0
_REASON_MESSAGE_CHARS = 200
_reason_readers_lock = Lock()
_reason_readers_live = 0
_reason_reads_skipped_until = 0.0
#: A reason code is a short identifier (``ENROLLMENT_NOT_ACTIVE``, ``quota_exhausted``):
#: no ``.`` or ``:``, so the chat cannot turn it into a link (``www.example.com``).
_REASON_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,47}")
_REDACTED = "[redacted]"
# Third-party secret shapes (each linear-time; applied in this order):
#: a value after an auth scheme (``Bearer x``; ``Authorization: Basic <base64>``);
_BEARER_VALUE = re.compile(r"(?i)\b(bearer)(\s+|:)([^\s\"',;]+)")
_BASIC_VALUE = re.compile(r"(?i)\b(basic)(\s+)([A-Za-z0-9+/]{8,}=*)")
_SECRET_MARKER = (
    r"(?:proxy-authorization|authorization|x-api-key|api[_-]?key|apikey|access[_-]?key"
    r"|secret[_-]?key|private[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token"
    r"|auth[_-]?token|token|key|password|passwd|pwd|client[_-]?secret|secret|signature|sig"
    r"|credentials?|cookie|session[_-]?id|grant|capability)"
)
#: a value assigned to a secret-sounding name (``api_key=x``, ``"password": "x"``,
#: ``{'api_key': 'x'}``, ``password = 'x'``);
_ASSIGNED_VALUE = re.compile(rf"(?i)(?<![A-Za-z0-9])({_SECRET_MARKER})([\"']?\s*[:=]\s*[\"']?)([^\s\"',;&]+)")
#: a long value after such a name and a space (``Invalid key abcd...``, not ``token limit``);
_SPACED_VALUE = re.compile(rf"(?i)(?<![A-Za-z0-9])({_SECRET_MARKER})(\s+)([A-Za-z0-9_~+/=%*.-]{{16,}})")
#: credentials in a URL (``https://user:pass@host``);
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,15}://)[^\s/@]+@")
#: well-known key formats (OpenAI/Anthropic, AWS, Google, GitHub, Slack), and a JWT
#: (a dotted run holding ``eyJ``, judged per run so the pattern stays linear);
_KNOWN_KEY = re.compile(
    r"\b(?:(?:sk|pk|rk)-[\w*-]{4,}|A[KS]IA[0-9A-Z]{12,}|AIza[\w-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[\w-]{6,})"
)
_DOTTED_RUN = re.compile(r"[\w.-]{20,}")
#: and a long run of token characters that does not read as words (see ``_looks_random``).
_TOKEN_RUN = re.compile(r"[A-Za-z0-9_~+/=%*-]{20,}")
_RUN_SEPARATORS = re.compile(r"(?:%[0-9A-Fa-f]{2}|[-_~+/=%*])+")


def _change_rate(text: str) -> float:
    """How often the character class (lower, upper, digit) changes between neighbours."""
    kinds = ["d" if c.isdigit() else "u" if c.isupper() else "l" for c in text]
    return sum(a != b for a, b in zip(kinds, kinds[1:])) / max(len(kinds) - 1, 1)


def _looks_random(run: str) -> bool:
    """Whether a run of token characters is a key, not words or a model name.

    Random text (base64, hex) changes character class (lower, upper, digit) at about
    every second character; words, CamelCase and names like ``Mixtral-8x22B-Instruct``
    rarely do. Judged on a 12+ character piece between separators, and on the whole
    run without them when that is 24+ characters long; a 16+ character piece of
    letters and digits counts as well (no word or model-name piece is that long).
    Percent escapes (``%2B``) separate pieces.
    """

    pieces = [piece for piece in _RUN_SEPARATORS.split(run) if piece]
    if any(len(piece) >= 12 and _change_rate(piece) >= 1 / 3 for piece in pieces):
        return True
    if any(
        len(piece) >= 16 and re.search(r"\d", piece) and re.search(r"[A-Za-z]", piece)
        for piece in pieces
    ):
        return True
    joined = "".join(pieces)
    return len(joined) >= 24 and _change_rate(joined) >= 0.45


def _code_looks_random(code: str) -> bool:
    """Whether a code is a key, not an identifier: ``_looks_random`` is too eager for
    codes, where CamelCase (``BadRequestError``, ``RateLimitError``) is normal.

    A code is random-looking when one of its pieces is 16+ characters changing class at
    every second character or more (random letters and digits; CamelCase changes at
    most every third), or when it mixes digits into letters (two or more digits,
    changing class at every third character or more: ``HTTP_429_TOO_MANY`` does not).
    """
    pieces = [piece for piece in _RUN_SEPARATORS.split(code) if piece]
    if any(len(piece) >= 16 and _change_rate(piece) >= 0.5 for piece in pieces):
        return True
    joined = "".join(pieces)
    digits = sum(c.isdigit() for c in joined)
    return digits >= 2 and digits < len(joined) and _change_rate(joined) >= 0.3


def _base64_like(value: str) -> bool:
    """Not a plain word: a digit, ``+``, ``/`` or ``=``, or both letter cases (``Basic`` values)."""
    return any(c.isdigit() or c in "+/=" for c in value) or (
        any(c.islower() for c in value) and any(c.isupper() for c in value)
    )


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        text = text.replace(secret, _REDACTED)
    text = _BEARER_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
    text = _BASIC_VALUE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}" if _base64_like(m.group(3)) else m.group(0),
        text,
    )
    text = _ASSIGNED_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
    text = _SPACED_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
    text = _URL_CREDENTIALS.sub(lambda m: f"{m.group(1)}{_REDACTED}@", text)
    text = _KNOWN_KEY.sub(_REDACTED, text)
    text = _DOTTED_RUN.sub(
        lambda m: _REDACTED if "eyJ" in m.group(0) and m.group(0).count(".") >= 2 else m.group(0), text
    )
    return _TOKEN_RUN.sub(lambda m: _REDACTED if _looks_random(m.group(0)) else m.group(0), text)


def _clean_reason_code(code: object, secrets: tuple[str, ...]) -> str | None:
    """A short identifier made of words, else None: never one holding a secret or 4+
    characters of one, a random-looking one, or one with a piece over 32 characters."""
    if not isinstance(code, str) or not _REASON_CODE.fullmatch(code):
        return None
    if any(secret in code or (len(code) >= 4 and code in secret) for secret in secrets):
        return None
    if any(len(piece) > 32 for piece in _RUN_SEPARATORS.split(code)):
        return None
    return None if _code_looks_random(code) or _redact(code, ()) != code else code


def _clean_reason_message(message: object, secrets: tuple[str, ...]) -> str | None:
    """One printable line of at most ``_REASON_MESSAGE_CHARS``, secrets redacted."""
    if not isinstance(message, str):
        return None
    # Whitespace (line breaks too) becomes one space; control, format (bidi,
    # zero-width) and other non-printable characters go.
    text = "".join(char for char in " ".join(message.split()) if char.isprintable())
    text = _redact(text, secrets).strip()
    if len(text) > _REASON_MESSAGE_CHARS:
        text = text[: _REASON_MESSAGE_CHARS - 3].rstrip() + "..."
    return text or None


def error_reason(
    body: bytes, *, secrets: Iterable[str | None] = (), text_fallback: bool = False
) -> tuple[str | None, str | None]:
    """``(code, message)`` an HTTP error body gives, each short, single-line and sanitized.

    Read only from known fields: the backend's own refusals (``{"detail": "..."}``,
    ``{"detail": {"code", "message"}}``, ``{"message": "..."}``), a provider error or
    budget refusal the backend relays (``{"error": {"message", "code"|"type"}}``) and
    the IDE bridge's (``{"error": "signed_out"}``). Never a header or a validation
    error's input, and the raw body only with ``text_fallback`` (a body that is not
    such JSON, as plain text). Never raises: an unreadable body gives ``(None, None)``.

    Guaranteed: each of ``secrets`` (the runtime's own token, grant, capability or
    key) is removed from the message by exact match (after line breaks, control and
    format characters are gone), and a code holding one, or 4+ characters of one, is
    dropped; a code is at most 48 characters of letters, digits, ``_`` and ``-``. Best
    effort: other secrets in third-party free text, by their usual shapes (an auth
    scheme's value, ``key=``/``token=``/``password=`` values, URL credentials, known
    key formats, long random-looking runs); a message is one line of at most
    ``_REASON_MESSAGE_CHARS`` characters, but its words are the server's. Not
    covered: a secret the text disguises (percent-escaping every character, splitting
    it with spaces), and a short third-party key that looks like a word.
    """
    known = tuple(secret for secret in secrets if secret)
    try:
        text = body.decode("utf-8", errors="replace")
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        code: object = None
        message: object = None
        if isinstance(payload, dict):
            code, message = payload.get("code"), payload.get("message")
            detail = payload.get("detail")
            if isinstance(detail, str):
                message = detail
            elif isinstance(detail, dict):
                code, message = detail.get("code"), detail.get("message")
            elif isinstance(detail, list) and detail and isinstance(detail[0], dict):
                message = detail[0].get("msg")  # a validation error: its text, never its input
            failure = payload.get("error")
            if isinstance(failure, dict):
                message = failure.get("message", message)
                code = failure.get("code") if isinstance(failure.get("code"), str) else failure.get("type")
            elif isinstance(failure, str):
                if _REASON_CODE.fullmatch(failure):
                    code = failure
                else:
                    message = failure
        clean_code = _clean_reason_code(code, known)
        clean_message = _clean_reason_message(message, known)
        if clean_code is None and clean_message is None and text_fallback:
            clean_message = _clean_reason_message(text, known)
        return clean_code, clean_message
    except Exception as exc:  # noqa: BLE001 - deep nesting (RecursionError), odd types: no reason
        logger.debug("An error body's reason could not be read (%s).", type(exc).__name__)
        return None, None


def reason_text(code: str | None, message: str | None) -> str | None:
    """``code: message`` (either alone when the other is missing), else None."""
    return ": ".join(part for part in (code, message) if part) or None


#: The IDE bridge's refusal when the participant's Code4Me login has expired (plugin
#: ``ManagedAuthBridge``: ``401 {"error": "login_expired", "message": ...}``), and what the
#: participant reads when the bridge names the expiry without a sentence of its own.
LOGIN_EXPIRED = "login_expired"
LOGIN_EXPIRED_FALLBACK = (
    "Your Code4Me login has expired. Sign in again in Settings > Tools > Code4Me V2."
)


def login_expired_message(exc: BaseException | None) -> str | None:
    """What the participant must do when a grant was refused because their Code4Me
    login has expired, else None (any other failure).

    The bridge's sentence is ``exc.reason`` without its ``login_expired: `` prefix
    (``reason_text``), already one sanitized line.
    """
    if not isinstance(exc, AcpAuthorizationFailure) or exc.reason_code != LOGIN_EXPIRED:
        return None
    prefix = f"{LOGIN_EXPIRED}: "
    reason = exc.reason or ""
    message = reason[len(prefix) :].strip() if reason.startswith(prefix) else ""
    return message or LOGIN_EXPIRED_FALLBACK


def _read_error_body(exc: error.HTTPError) -> bytes:
    """Up to ``_REASON_BODY_BYTES`` of a failed response, or b"" (never raises).

    The body is read on a daemon thread in pieces of ``_REASON_READ_CHUNK`` (one
    ``recv`` each), and the reader stops at the first piece after its deadline of
    ``_REASON_READ_SECONDS``, so the caller waits at most that long and a trickling
    server cannot keep the reader going. A fully stalled server keeps one reader
    blocked in its ``recv`` until the request's own timeout; at most
    ``_REASON_READERS_MAX`` readers live at once, and after a read has hit its deadline
    (a stall or a trickle) no body is read for ``_REASON_SKIP_SECONDS``, so the retries
    and re-authentication of a model call add nothing more. The response is never
    closed from here, which could wait for the reader's lock. A body not complete by
    the deadline gives b"".
    """
    global _reason_readers_live, _reason_reads_skipped_until
    try:
        started = time.monotonic()
        with _reason_readers_lock:
            if started < _reason_reads_skipped_until or _reason_readers_live >= _REASON_READERS_MAX:
                return b""
            _reason_readers_live += 1
    except Exception:  # noqa: BLE001 - reading a reason must never fail the request's handling
        return b""
    deadline = started + _REASON_READ_SECONDS
    chunks: list[bytes] = []
    outcome = {"complete": False, "late": False}

    def read() -> None:
        global _reason_readers_live
        try:
            read_piece = getattr(exc, "read1", None) or exc.read
            size = 0
            while size < _REASON_BODY_BYTES:
                if time.monotonic() >= deadline:
                    outcome["late"] = True
                    return
                piece = read_piece(min(_REASON_READ_CHUNK, _REASON_BODY_BYTES - size))
                if not isinstance(piece, bytes) or not piece:
                    break
                chunks.append(piece)
                size += len(piece)
            outcome["complete"] = True
        except Exception:  # noqa: BLE001 - no body, a closed one: no reason
            pass
        finally:
            with _reason_readers_lock:
                _reason_readers_live -= 1

    running = False
    try:
        reader = Thread(target=read, name="code4me-error-body", daemon=True)
        reader.start()
        running = True
        reader.join(_REASON_READ_SECONDS)
        if reader.is_alive() or outcome["late"]:
            with _reason_readers_lock:
                _reason_reads_skipped_until = time.monotonic() + _REASON_SKIP_SECONDS
            return b""
        return b"".join(chunks) if outcome["complete"] else b""
    except Exception:  # noqa: BLE001 - no thread to read with, or any other failure: no reason
        return b""
    finally:
        if not running:
            with _reason_readers_lock:
                _reason_readers_live -= 1


def _http_error_reason(
    exc: error.HTTPError, *secrets: str | None
) -> tuple[str | None, str | None]:
    """``error_reason`` of a failed response's body (the headers are never read)."""
    return error_reason(_read_error_body(exc), secrets=secrets)


class AcpSessionExpired(AcpAuthorizationFailure):
    """The backend specifically rejected a bearer token as invalid/expired."""


@dataclass(frozen=True)
class AcpRuntimeScope:
    project_id: str
    workspace: str


class AcpBackendAuthorization:
    needs_workspace = False
    def __init__(
        self,
        *,
        backend_url: str | None,
        grant: str | None,
        acp_token: str | None = None,
        workspace_root: str | Path | None = None,
    ) -> None:
        self._backend_url = backend_url.rstrip("/") if backend_url else None
        self._grant = grant
        self._acp_token: str | None = acp_token
        self._scope: AcpRuntimeScope | None = None
        self._workspace_root = (
            Path(workspace_root).resolve() if workspace_root is not None else None
        )

    @classmethod
    def from_environment(
        cls,
        *,
        workspace_root: str | Path | None = None,
    ) -> "AcpBackendAuthorization":
        backend_url = os.environ.get("CODE4ME_ACP_BACKEND_URL")
        grant = os.environ.get("CODE4ME_ACP_GRANT")
        acp_token = os.environ.get("CODE4ME_ACP_TOKEN")
        if (
            not backend_url or not grant or not acp_token
        ) and workspace_root is not None:
            logger.info(
                "Loading prepared ACP runtime credentials from workspace handoff file."
            )
            fallback_values = _read_runtime_auth_values(
                Path(workspace_root), include_home=True
            )
            backend_url = backend_url or fallback_values.get("CODE4ME_ACP_BACKEND_URL")
            grant = grant or fallback_values.get("CODE4ME_ACP_GRANT")
            acp_token = acp_token or fallback_values.get("CODE4ME_ACP_TOKEN")
        logger.info(
            "Prepared ACP runtime credentials loaded: backend_url=%s grant=%s acp_token=%s workspace_root=%s.",
            backend_url or "missing",
            _secret_for_log(grant),
            _secret_for_log(acp_token),
            Path(workspace_root).resolve() if workspace_root is not None else "missing",
        )
        return cls(
            backend_url=backend_url,
            grant=grant,
            acp_token=acp_token,
            workspace_root=workspace_root,
        )

    @property
    def is_authenticated(self) -> bool:
        return self._acp_token is not None and self._scope is not None

    @property
    def backend_url(self) -> str | None:
        return self._backend_url

    def authenticate(self) -> AcpRuntimeScope:
        self._refresh_prepared_credentials()
        if self._backend_url and self._acp_token:
            try:
                scope = self.validate()
                self.fetch_agent_config()
                return scope
            except AcpAuthorizationFailure:
                logger.info(
                    "Cached ACP runtime token was not valid; falling back to prepared grant exchange."
                )
        if not self._backend_url or not self._grant:
            logger.warning(
                "ACP authentication failed because prepared credentials are missing: backend_url=%s grant=%s workspace_root=%s.",
                self._backend_url or "missing",
                _secret_for_log(self._grant),
                self._workspace_root or "missing",
            )
            raise AcpAuthorizationFailure(
                "Prepared Code4Me runtime credentials are required."
            )
        logger.info(
            "Exchanging prepared ACP runtime grant with backend_url=%s grant=%s.",
            self._backend_url,
            _secret_for_log(self._grant),
        )
        payload = self._post("/api/acp/session/exchange", {"grant": self._grant})
        self._grant = None
        acp_token = payload.get("acp_token")
        project_id = payload.get("project_id")
        workspace = payload.get("workspace")
        if not acp_token or not project_id or not workspace:
            logger.warning(
                "ACP grant exchange returned an invalid authorization scope."
            )
            raise AcpAuthorizationFailure(
                "ACP grant exchange returned an invalid authorization scope."
            )
        self._acp_token = str(acp_token)
        self._scope = AcpRuntimeScope(
            project_id=str(project_id), workspace=str(workspace)
        )
        self._write_session_cache()
        self.fetch_agent_config()
        logger.info(
            "ACP authentication succeeded for project_id=%s workspace=%s acp_token=%s.",
            project_id,
            workspace,
            _secret_for_log(self._acp_token),
        )
        return self._scope

    def validate(self) -> AcpRuntimeScope:
        if not self._backend_url or not self._acp_token:
            logger.warning(
                "ACP validation failed because authentication state is missing."
            )
            raise AcpAuthorizationFailure("ACP authentication is required.")
        try:
            logger.info(
                "Validating ACP runtime authentication with backend_url=%s acp_token=%s.",
                self._backend_url,
                _secret_for_log(self._acp_token),
            )
            payload = self._post(
                "/api/acp/session/validate-or-refresh",
                {},
                headers={"Authorization": f"Bearer {self._acp_token}"},
            )
        except AcpAuthorizationFailure:
            self._acp_token = None
            self._scope = None
            logger.warning(
                "ACP validation failed; cleared runtime authentication state."
            )
            raise
        project_id = payload.get("project_id")
        workspace = payload.get("workspace")
        if not project_id or not workspace:
            self._acp_token = None
            self._scope = None
            logger.warning("ACP validation returned an invalid authorization scope.")
            raise AcpAuthorizationFailure(
                "ACP validation returned an invalid authorization scope."
            )
        self._scope = AcpRuntimeScope(
            project_id=str(project_id), workspace=str(workspace)
        )
        logger.info(
            "ACP validation succeeded for project_id=%s workspace=%s.",
            project_id,
            workspace,
        )
        self.fetch_agent_config()
        return self._scope

    # The assigned agent profile, as handed down by the backend after auth.
    # Held as one object rather than a field per setting so adding a profile
    # setting doesn't require touching this class at all.
    _server_agent_config: "ServerAgentConfig | None" = None

    @property
    def server_agent_config(self) -> "ServerAgentConfig | None":
        """The backend's assigned configuration, or None if it couldn't be fetched."""
        return self._server_agent_config

    # Backwards-compatible accessors, kept so existing callers and tests that
    # read individual settings keep working.
    @property
    def server_commands_denylist(self) -> list[str] | None:
        return (
            self._server_agent_config.commands_denylist
            if self._server_agent_config
            else None
        )

    @property
    def server_model(self) -> str | None:
        return self._server_agent_config.model if self._server_agent_config else None

    @property
    def server_max_iterations(self) -> int | None:
        return (
            self._server_agent_config.max_iterations
            if self._server_agent_config
            else None
        )

    @property
    def server_base_url(self) -> str | None:
        return (
            self._server_agent_config.base_url if self._server_agent_config else None
        )

    @property
    def server_api_key_ref(self) -> str | None:
        return (
            self._server_agent_config.api_key_ref
            if self._server_agent_config
            else None
        )

    @property
    def server_store_agent_content(self) -> bool:
        """Whether the server will persist content for this user.

        Advisory only. The server enforces its own decision regardless of what
        this agent sends, so this is used purely to avoid transmitting content
        that would be discarded — never to enable capture.
        """
        return (
            self._server_agent_config.store_agent_content
            if self._server_agent_config
            else True
        )

    def fetch_agent_config(self) -> None:
        """Fetch the assigned agent profile's runtime configuration.

        Called once after a successful grant exchange or cached-token
        validation. A failure here is logged and tolerated: the agent then runs
        on whatever the local config file provides, which is a degraded but
        working state rather than a dead one. Note that with the provider
        defaults removed, a local config that specifies no model will fail
        loudly at first use instead — which is the intended outcome, since
        silently substituting a different model would corrupt the experiment.
        """
        if not self._backend_url or not self._acp_token:
            logger.info("Cannot fetch agent config: not authenticated.")
            return
        try:
            payload = self._get(
                "/api/acp/agent-config",
                headers={"Authorization": f"Bearer {self._acp_token}"},
            )
        except AcpAuthorizationFailure:
            logger.info("Failed to fetch server agent config; using local config.")
            return

        from code4me2_agent.config import ServerAgentConfig

        self._server_agent_config = ServerAgentConfig.from_payload(payload)
        config = self._server_agent_config
        logger.info(
            "Server agent config: profile=%s runtime=%s model=%s base_url=%s "
            "api_key_ref=%s tools=%s max_iterations=%s store_content=%s.",
            config.agent_profile,
            config.framework_version,
            config.model,
            config.base_url or "(via backend relay)",
            config.api_key_ref,
            config.tools,
            config.max_iterations,
            config.store_agent_content,
        )

    def telemetry_headers(self) -> dict[str, str]:
        if not self._acp_token:
            logger.warning(
                "Telemetry headers requested before ACP authentication completed."
            )
            raise AcpAuthorizationFailure("ACP authentication is required.")
        return {"Authorization": f"Bearer {self._acp_token}"}

    def authorized_json_request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        timeout: float = 10.0,
    ) -> dict:
        if not self._backend_url or not self._acp_token:
            logger.warning(
                "ACP authorized request failed because authentication state is missing."
            )
            raise AcpAuthorizationFailure("ACP authentication is required.")
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        http_request = request.Request(
            f"{self._backend_url}{path}",
            data=data,
            headers={
                "Authorization": f"Bearer {self._acp_token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method=method,
        )
        logger.info(
            "Sending ACP authorized request method=%s url=%s payload_keys=%s authorization_header=%s.",
            method,
            http_request.full_url,
            sorted(payload.keys()) if payload else [],
            _secret_for_log(f"Bearer {self._acp_token}"),
        )
        try:
            with request.urlopen(http_request, timeout=timeout, context=https_context()) as response:
                try:
                    raw = response.read()
                except (http.client.HTTPException, OSError) as exc:
                    # The backend already answered 2xx (and charged a model call); the
                    # body was cut off (IncompleteRead, a reset, a timeout, a TLS error).
                    # Like an unreadable body: not repeated, a repeat would be charged too.
                    logger.warning(
                        "ACP authorized request's answer was cut off: %s url=%s.",
                        type(exc).__name__,
                        http_request.full_url,
                    )
                    raise AcpUnreadableResponse("The Code4Me server's answer was cut off.") from None
                return json.loads(raw.decode("utf-8"))
        except error.HTTPError as exc:
            if exc.code == 404 and method.upper() == "GET":
                return {}
            code, message = _http_error_reason(exc, self._acp_token)
            reason = reason_text(code, message)
            logger.warning(
                "ACP authorized request failed with HTTP status %s url=%s reason=%s.",
                exc.code,
                http_request.full_url,
                reason or "(none given)",
            )
            failure_type = AcpSessionExpired if exc.code == 401 else AcpAuthorizationFailure
            # The exception's text (it may reach the IDE) names the code only; the
            # server's free text stays in the log above and on ``reason``.
            because = f": {code}" if code else ""
            if int(exc.code) >= 500:
                # A provider outage behind the backend is not an authorization
                # problem; say so instead of "was rejected".
                raise failure_type(
                    f"The Code4Me server or its model provider failed (HTTP {exc.code}{because}). "
                    "Try again shortly.",
                    status_code=int(exc.code),
                    reason_code=code,
                    reason=reason,
                ) from None
            raise failure_type(
                f"Code4Me ACP authorized request was rejected (HTTP {exc.code}{because}).",
                status_code=int(exc.code),
                reason_code=code,
                reason=reason,
            ) from None
        except error.URLError as exc:
            logger.warning(
                "ACP authorized request failed with URL error: %s url=%s.",
                exc.reason,
                http_request.full_url,
            )
            raise AcpTransportFailure("The Code4Me server could not be reached.") from None
        except TimeoutError:
            logger.warning("ACP authorized request timed out.")
            raise AcpTransportFailure("The Code4Me server did not answer in time.") from None
        except ConnectionError as exc:
            # urllib wraps connect-phase errors in URLError, but not a connection that
            # closes after the request was sent, before any answer (RemoteDisconnected):
            # the same transport failure as the others, retried and told in words.
            logger.warning(
                "ACP authorized request lost its connection: %s url=%s.",
                type(exc).__name__,
                http_request.full_url,
            )
            raise AcpTransportFailure(
                "The connection to the Code4Me server closed before its answer arrived."
            ) from None
        except (http.client.HTTPException, OSError) as exc:
            # Anything else on the way to an answer (a TLS error, a garbled status line):
            # never Python's text in front of the participant.
            logger.warning(
                "ACP authorized request failed before an answer: %s url=%s.",
                type(exc).__name__,
                http_request.full_url,
            )
            raise AcpTransportFailure(
                "The connection to the Code4Me server failed before its answer arrived."
            ) from None
        except (ValueError, RecursionError):
            logger.warning("ACP authorized request returned invalid JSON.")
            raise AcpUnreadableResponse("The Code4Me server's answer could not be read.") from None

    def create_managed_run(self, *, run_id: str, session_id: str) -> dict:
        payload: dict[str, str] = {"run_id": run_id, "session_id": session_id}
        # Canonical research attribution (ISSUE-02): the plugin passes the
        # frozen execution context through the proxy environment when the
        # runtime runs under a study; the server validates the ids against the
        # authorized account before persisting them.
        enrollment_id = os.environ.get("CODE4ME_RESEARCH_ENROLLMENT_ID")
        research_session_id = os.environ.get("CODE4ME_RESEARCH_SESSION_ID")
        if enrollment_id:
            payload["enrollment_id"] = enrollment_id
        if research_session_id:
            payload["research_session_id"] = research_session_id
        return self.authorized_json_request("POST", "/api/acp/runs", payload)

    def managed_inference(
        self, *, run_id: str, session_id: str, model_request: dict
    ) -> dict:
        return self.authorized_json_request(
            "POST",
            "/api/acp/inference",
            {"run_id": run_id, "session_id": session_id, "request": model_request},
            timeout=120.0,
        )

    def _refresh_prepared_credentials(self) -> None:
        if self._workspace_root is None:
            return
        fallback_values = _read_runtime_auth_values(
            self._workspace_root, include_home=True
        )
        fallback_backend_url = fallback_values.get("CODE4ME_ACP_BACKEND_URL")
        fallback_grant = fallback_values.get("CODE4ME_ACP_GRANT")
        fallback_acp_token = fallback_values.get("CODE4ME_ACP_TOKEN")
        if fallback_backend_url:
            self._backend_url = fallback_backend_url.rstrip("/")
            logger.info("Refreshed ACP backend URL from handoff file.")
        if fallback_grant:
            self._grant = fallback_grant
            logger.info("Refreshed ACP runtime grant from handoff file.")
        if fallback_acp_token:
            self._acp_token = fallback_acp_token
            logger.info("Refreshed ACP runtime token from handoff file.")

    def _write_session_cache(self) -> None:
        if not self._backend_url or not self._acp_token:
            return
        cache_path = Path("~/.code4me/acp-session.env").expanduser()
        workspace_cache_path = (
            self._workspace_root / ".code4me" / "acp-runtime.env"
            if self._workspace_root is not None
            else None
        )
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                "CODE4ME_ACP_BACKEND_URL="
                f"{self._backend_url}\n"
                "CODE4ME_ACP_TOKEN="
                f"{self._acp_token}\n",
                encoding="utf-8",
            )
            os.chmod(cache_path, 0o600)
            logger.info("Cached ACP runtime session token at %s.", cache_path)
        except OSError as exc:
            logger.info(
                "Could not cache ACP runtime session token at %s: %s.", cache_path, exc
            )
        if workspace_cache_path is not None:
            try:
                _write_runtime_auth_values(
                    workspace_cache_path,
                    {
                        "CODE4ME_ACP_BACKEND_URL": self._backend_url,
                        "CODE4ME_ACP_TOKEN": self._acp_token,
                    },
                )
                os.chmod(workspace_cache_path, 0o600)
                logger.info(
                    "Cached ACP runtime session token in workspace handoff at %s.",
                    workspace_cache_path,
                )
            except OSError as exc:
                logger.info(
                    "Could not cache ACP runtime session token in workspace handoff at %s: %s.",
                    workspace_cache_path,
                    exc,
                )

    def _json_http_call(
        self,
        method: str,
        path: str,
        payload: dict[str, str] | None = None,
        *,
        headers: dict[str, str] | None = None,
        label: str,
        error_message: str,
        redact_grant: bool = False,
    ) -> dict:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        http_request = request.Request(
            f"{self._backend_url}{path}",
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **(headers or {})},
            method=method,
        )
        if payload is not None:
            logger.info(
                "Sending %s request method=%s url=%s payload_keys=%s authorization_header=%s.",
                label,
                method,
                http_request.full_url,
                sorted(payload.keys()),
                _secret_for_log(headers.get("Authorization") if headers else None),
            )
        else:
            logger.info(
                "Sending %s request method=%s url=%s authorization_header=%s.",
                label,
                method,
                http_request.full_url,
                _secret_for_log(headers.get("Authorization") if headers else None),
            )
        try:
            with request.urlopen(http_request, timeout=10.0, context=https_context()) as response:
                parsed = json.loads(response.read().decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}
        except error.HTTPError as exc:
            secrets = (self._acp_token, self._grant) if redact_grant else (self._acp_token,)
            code, message = _http_error_reason(exc, *secrets)
            reason = reason_text(code, message)
            logger.warning(
                "%s request failed with HTTP status %s url=%s reason=%s.",
                label,
                exc.code,
                http_request.full_url,
                reason or "(none given)",
            )
            raise AcpAuthorizationFailure(
                error_message,
                reason_code=code,
                reason=reason,
            ) from None
        except error.URLError as exc:
            logger.warning(
                "%s request failed with URL error: %s url=%s.",
                label,
                exc.reason,
                http_request.full_url,
            )
            raise AcpAuthorizationFailure(error_message) from None
        except TimeoutError:
            logger.warning("%s request timed out.", label)
            raise AcpAuthorizationFailure(error_message) from None
        except ValueError:
            logger.warning("%s request returned invalid JSON.", label)
            raise AcpAuthorizationFailure(error_message) from None

    def _post(
        self,
        path: str,
        payload: dict[str, str],
        *,
        headers: dict[str, str] | None = None,
    ) -> dict:
        return self._json_http_call(
            "POST",
            path,
            payload,
            headers=headers,
            label="ACP authorization",
            error_message="Code4Me ACP authorization request was rejected.",
            redact_grant=True,
        )

    def _get(
        self,
        path: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> dict:
        return self._json_http_call(
            "GET",
            path,
            None,
            headers=headers,
            label="ACP agent-config",
            error_message="Code4Me ACP agent-config request was rejected.",
        )


def _read_env_file(file_path: Path) -> dict[str, str]:
    try:
        raw_lines = file_path.read_text().splitlines()
    except OSError:
        logger.info("ACP runtime env file was not available at %s.", file_path)
        return {}
    values: dict[str, str] = {}
    for line in raw_lines:
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in {"CODE4ME_ACP_BACKEND_URL", "CODE4ME_ACP_GRANT", "CODE4ME_ACP_TOKEN"}:
            values[key] = value.strip()
    return values


def _write_runtime_auth_values(file_path: Path, values: dict[str, str]) -> None:
    existing_values = _read_env_file(file_path)
    merged_values = {**existing_values, **values}
    file_path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(
        f"{key}={value}\n"
        for key, value in merged_values.items()
        if key in {"CODE4ME_ACP_BACKEND_URL", "CODE4ME_ACP_GRANT", "CODE4ME_ACP_TOKEN"}
    )
    file_path.write_text(payload, encoding="utf-8")


def _read_runtime_auth_values(
    workspace_root: Path, *, include_home: bool = False
) -> dict[str, str]:
    candidates = [
        workspace_root.resolve() / ".idea" / "code4me" / "acp-runtime.env",
        workspace_root.resolve() / ".code4me" / "acp-runtime.env",
    ]
    if include_home:
        candidates.extend(
            [
                Path("~/.code4me/acp-runtime.env").expanduser(),
                Path("~/.code4me/acp-session.env").expanduser(),
            ]
        )
    available: list[tuple[float, Path, dict[str, str]]] = []
    for handoff_path in candidates:
        values = _read_env_file(handoff_path)
        if values:
            try:
                modified_at = handoff_path.stat().st_mtime
            except OSError:
                modified_at = 0.0
            available.append((modified_at, handoff_path, values))
            continue
        logger.info("ACP runtime handoff file was not available at %s.", handoff_path)
    if available:
        merged: dict[str, str] = {}
        for _, handoff_path, values in sorted(
            available, key=lambda item: item[0], reverse=True
        ):
            logger.info("Considering ACP runtime handoff file at %s.", handoff_path)
            for key, value in values.items():
                merged.setdefault(key, value)
        return merged
    return {}


def _read_runtime_handoff_file(
    workspace_root: Path, *, include_home: bool = False
) -> tuple[str | None, str | None]:
    values = _read_runtime_auth_values(workspace_root, include_home=include_home)
    return values.get("CODE4ME_ACP_BACKEND_URL"), values.get("CODE4ME_ACP_GRANT")


def _path_format() -> str:
    return "windows" if os.name == "nt" else "posix"


def _bridge_directories() -> list[Path]:
    override = os.environ.get("CODE4ME_BRIDGE_DIR", "").strip()
    if override:
        return [Path(override).expanduser()]
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return [root / "Code4Me" / "bridges"]
    if platform.system() == "Darwin":
        return [Path.home() / "Library" / "Caches" / "JetBrains" / "Code4Me" / "bridges"]
    candidates: list[Path] = []
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        candidates.append(Path(runtime_dir) / "code4me" / "bridges")
    candidates.append(Path.home() / ".cache" / "JetBrains" / "Code4Me" / "bridges")
    return candidates


def _record_is_private(path: Path) -> bool:
    if os.name == "nt":
        return True
    try:
        return not bool(stat.S_IMODE(path.stat().st_mode) & 0o077)
    except OSError:
        return False


def _canonical_workspace(value: str | Path) -> str:
    return os.path.normcase(str(Path(value).expanduser().resolve()))


@dataclass(frozen=True)
class PluginBridge:
    endpoint: str
    capability: str
    record_path: Path


class _RefuseRedirects(request.HTTPRedirectHandler):
    """A redirect is an ``HTTPError``, never followed (with the bridge's bearer capability)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _loopback_urlopen(http_request: request.Request, *, timeout: float, context: ssl.SSLContext):
    """``urlopen`` for the IDE bridge, which only listens on loopback: no proxy, no redirect.

    ``urlopen`` honours the system proxy settings (on Windows, the registry's manual
    proxy), and their ``<local>`` bypass does not cover ``127.0.0.1``: through a proxy
    the bridge is not found, and its bearer capability reaches the proxy server. The
    plugin's bridge never redirects.
    """
    opener = request.build_opener(
        request.ProxyHandler({}), _RefuseRedirects(), request.HTTPSHandler(context=context)
    )
    return opener.open(http_request, timeout=timeout)


def _bridge_is_live(bridge: PluginBridge) -> bool:
    status_request = request.Request(
        f"{bridge.endpoint}/v1/status",
        headers={"Authorization": f"Bearer {bridge.capability}"},
        method="GET",
    )
    try:
        with _loopback_urlopen(status_request, timeout=0.75, context=https_context()) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return (
            response.status == 200
            and isinstance(payload, dict)
            and payload.get("protocol_version") == "1"
        )
    except (error.HTTPError, error.URLError, TimeoutError, ValueError, OSError):
        return False


def discover_plugin_bridge(workspace: str | Path) -> PluginBridge:
    """Return the single private, loopback-only IDE bridge for a workspace."""
    expected = _canonical_workspace(workspace)
    matches: list[PluginBridge] = []
    for directory in _bridge_directories():
        if not directory.is_dir():
            continue
        for record_path in directory.glob("*.json"):
            if not _record_is_private(record_path):
                logger.warning("Ignoring unsafe bridge record %s", record_path)
                continue
            try:
                payload = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict) or str(payload.get("protocol_version")) != "1":
                continue
            raw_workspaces = payload.get("workspaces", [])
            claimed: list[str] = []
            if isinstance(raw_workspaces, list):
                for item in raw_workspaces:
                    value = item.get("workspace") if isinstance(item, dict) else item
                    if isinstance(value, str):
                        claimed.append(_canonical_workspace(value))
            if expected not in claimed:
                continue
            endpoint = str(payload.get("base_url") or "").rstrip("/")
            capability = str(payload.get("capability") or "")
            parsed = urlparse(endpoint)
            if (
                parsed.scheme != "http"
                or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
                or not capability
            ):
                continue
            bridge = PluginBridge(endpoint, capability, record_path)
            if _bridge_is_live(bridge):
                matches.append(bridge)
    if not matches:
        raise AcpAuthorizationFailure(
            "No authenticated Code4Me IDE instance is available for this workspace."
        )
    if len(matches) != 1:
        raise AcpAuthorizationFailure(
            "Multiple Code4Me IDE instances claim this workspace."
        )
    return matches[0]


class ManagedBridgeAuthorization(AcpBackendAuthorization):
    """Acquire short-lived backend credentials from the local plugin bridge."""

    needs_workspace = True

    def __init__(self) -> None:
        super().__init__(backend_url=None, grant=None, workspace_root=None)
        self._launch_id = uuid.uuid4().hex

    def prepare_workspace(self, workspace: str | Path) -> None:
        resolved = Path(workspace).expanduser().resolve()
        if self._workspace_root == resolved and self.is_authenticated:
            return
        bridge = discover_plugin_bridge(resolved)
        payload = {
            "workspace": str(resolved),
            "path_format": _path_format(),
            "managed_protocol_version": "1",
            "launch_id": self._launch_id,
        }
        http_request = request.Request(
            f"{bridge.endpoint}/v1/grant",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {bridge.capability}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with _loopback_urlopen(http_request, timeout=5.0, context=https_context()) as response:
                bridge_payload = json.loads(response.read().decode("utf-8"))
        except error.HTTPError as exc:
            # The plugin says why: {"error": "signed_out"}, "workspace_not_open", ...
            code, message = _http_error_reason(exc, bridge.capability)
            reason = reason_text(code, message)
            logger.warning(
                "The Code4Me IDE bridge refused a runtime grant with HTTP status %s reason=%s.",
                exc.code,
                reason or "(none given)",
            )
            raise AcpAuthorizationFailure(
                "The Code4Me IDE authentication bridge rejected this workspace.",
                reason_code=code,
                reason=reason,
            ) from exc
        except (error.URLError, TimeoutError, ValueError) as exc:
            raise AcpAuthorizationFailure(
                "The Code4Me IDE authentication bridge rejected this workspace."
            ) from exc
        backend_url = bridge_payload.get("backend_url") if isinstance(bridge_payload, dict) else None
        grant = bridge_payload.get("grant") if isinstance(bridge_payload, dict) else None
        if not backend_url or not grant:
            raise AcpAuthorizationFailure("The Code4Me IDE returned an invalid runtime grant.")
        self._workspace_root = resolved
        self._backend_url = str(backend_url).rstrip("/")
        self._grant = str(grant)
        self._acp_token = None
        self._scope = None

    def _refresh_prepared_credentials(self) -> None:
        return

    def _write_session_cache(self) -> None:
        return

    def authorized_json_request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        timeout: float = 10.0,
    ) -> dict:
        try:
            return super().authorized_json_request(
                method, path, payload, timeout=timeout
            )
        except AcpSessionExpired:
            if self._workspace_root is None:
                raise
            workspace = self._workspace_root
            self._acp_token = None
            self._scope = None
            self.prepare_workspace(workspace)
            self.authenticate()
            return super().authorized_json_request(
                method, path, payload, timeout=timeout
            )

    def fetch_agent_config(self) -> None:
        if not self._backend_url or not self._acp_token:
            raise AcpAuthorizationFailure("Managed agent configuration requires authentication.")
        self._server_agent_config = None
        payload = self._get(
            "/api/acp/agent-config?managed_protocol_version=1",
            headers={"Authorization": f"Bearer {self._acp_token}"},
        )
        from code4me2_agent.config import ServerAgentConfig

        try:
            self._server_agent_config = ServerAgentConfig.from_managed_payload(payload)
        except ValueError as exc:
            # The ACP client only sees "authorization rejected"; keep the reason
            # (for example a server older than this runtime) in the agent log.
            logger.warning("Refused the server's managed-agent policy: %s", exc)
            raise AcpAuthorizationFailure(
                "The Code4Me server returned an invalid managed-agent policy."
            ) from exc
