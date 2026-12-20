"""Authed inference relay backing POST /api/agent/inference.

This is the observation point for **third-party** agents (Goose, Codex). We
don't control their reasoning loops, so instead of asking them to report
telemetry, the plugin's local proxy transparently intercepts every inference
call they make and forwards it here (merge decision 2). That gives us:

* per-call telemetry written into the shared ``agent_event`` table, identical in
  shape to what the self-reporting ``code4me2-agent`` runtime produces;
* server-authoritative model / temperature / tool policy — the agent sends
  whatever its own config says, and we override it from the profile snapshotted
  onto the task, so an A/B arm actually takes effect;
* reconstruction of the tool calls the agent ran locally between requests, by
  diffing the conversation against what we saw last time.

The upstream is a *generic* OpenAI-compatible endpoint resolved from the task's
profile (merge decision 6) — Ollama, Groq, OpenRouter and OpenAI all work
through the same path. Codex's proprietary Responses API is the one special
case, handled as a normalization branch rather than the default.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
import weakref
from collections import Counter
from typing import TYPE_CHECKING, AbstractSet, Any, Optional

import httpx
from fastapi import Response
from fastapi.responses import StreamingResponse

_ORIGINAL_ASYNC_CLIENT = httpx.AsyncClient
_LOOP_CLIENTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[float, httpx.AsyncClient]]" = (
    weakref.WeakKeyDictionary()
)


def _acquire_upstream_client(timeout_seconds: float) -> tuple[httpx.AsyncClient, bool]:
    """Return ``(client, caller_must_close)``.

    Reuses a pooled ``httpx.AsyncClient`` per event loop in production so
    upstream LLM calls keep TCP/TLS sessions alive. Falls back to an owned
    fresh client whenever ``httpx.AsyncClient`` is monkeypatched (e.g. unit
    tests injecting ``MockTransport``).
    """
    if httpx.AsyncClient is not _ORIGINAL_ASYNC_CLIENT:
        return httpx.AsyncClient(timeout=timeout_seconds), True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return httpx.AsyncClient(timeout=timeout_seconds), True
    per_loop = _LOOP_CLIENTS.get(loop)
    if per_loop is None:
        per_loop = {}
        _LOOP_CLIENTS[loop] = per_loop
    client = per_loop.get(timeout_seconds)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=timeout_seconds,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=40),
        )
        per_loop[timeout_seconds] = client
    return client, False

from agents import provider as provider_module
from agents.event_writer import write_model_call_event, write_tool_call_events
from agents.normalize import (
    extract_from_response,
    extract_from_responses_api,
    extract_tool_executions,
    first_user_message_text,
    is_meta_request,
    normalize_responses_api_body,
    parse_responses_api_stream,
    parse_stream,
    reconcile_openai_passthrough,
    sanitize_schema,
    snippet,
    strip_info_msg,
)
from agents.telemetry import InferenceRecord
from agents.tool_call_filter import SseToolCallFilter, filter_chat_completion_body, tool_allowed
from agents.tools import KNOWN_AGENT_TOOLS
from database import crud
from research.budget.usage import explicit_error, failed_without_output

if TYPE_CHECKING:
    from datetime import datetime

    from research.budget.meter import InferenceMeter

    from App import App

# Upstream request timeout. Agent turns with large contexts are slow, and a
# premature timeout looks to the developer like the agent hung.
_UPSTREAM_TIMEOUT_SECONDS = 120


def _cap_responses_output_tokens(body: dict, configured_limit: str) -> Optional[int]:
    """Apply an operator limit to non-OpenAI Responses requests, if configured.

    Codex may advertise a very large default output budget. Some compatible
    providers reject the request before generating anything when that budget
    exceeds the account's available tokens. Never raise a caller's lower cap.
    """
    try:
        limit = int(configured_limit)
    except (TypeError, ValueError):
        return None
    if limit <= 0:
        return None
    requested = body.get("max_output_tokens")
    if isinstance(requested, int) and not isinstance(requested, bool) and requested > 0:
        body["max_output_tokens"] = min(requested, limit)
    else:
        body["max_output_tokens"] = limit
    return body["max_output_tokens"]


def _tool_name(tool: Any) -> Optional[str]:
    """The function name of one Chat Completions tool definition, if any."""
    if not isinstance(tool, dict):
        return None
    function = tool.get("function")
    name = function.get("name") if isinstance(function, dict) else None
    return name if isinstance(name, str) and name else None


def restrict_chat_completion_tools(
    body: dict, allowlist: AbstractSet[str]
) -> tuple[list[str], list[dict]]:
    """Keep only the Chat Completions tools named in ``allowlist``, in place.

    ``mcp__*`` in the allowlist admits every ``mcp__`` tool. With nothing kept,
    ``tools`` and ``tool_choice`` are removed; a ``tool_choice`` that names a
    removed function is dropped too, so the provider is never asked to call a
    tool it was not given. Schemas are not touched. Returns the requested
    names and the kept tool definitions.
    """
    raw = body.get("tools")
    requested = raw if isinstance(raw, list) else []
    names = [name for name in (_tool_name(tool) for tool in requested) if name]
    if raw is None:
        return names, []
    kept = [tool for tool in requested if tool_allowed(_tool_name(tool), allowlist)]
    if kept:
        body["tools"] = kept
        _restrict_tool_choice(body, {_tool_name(tool) for tool in kept})
    else:
        # Providers reject these without tools.
        body.pop("tools", None)
        body.pop("tool_choice", None)
        body.pop("parallel_tool_calls", None)
    return names, kept


def _restrict_tool_choice(body: dict, kept_names: set) -> None:
    """Drop a ``tool_choice`` that names a removed tool; narrow an ``allowed_tools`` list."""
    choice = body.get("tool_choice")
    if not isinstance(choice, dict):
        return
    if choice.get("type") == "allowed_tools":
        allowed = choice.get("allowed_tools")
        listed = allowed.get("tools") if isinstance(allowed, dict) else None
        if isinstance(listed, list):
            narrowed = [item for item in listed if _tool_name(item) in kept_names]
            if narrowed:
                allowed["tools"] = narrowed
            else:
                body.pop("tool_choice", None)
        return
    function = choice.get("function")
    chosen = function.get("name") if isinstance(function, dict) else None
    if chosen is not None and chosen not in kept_names:
        body.pop("tool_choice", None)


def _filter_chat_completion_tools(
    body: dict, profile_tools_json: Optional[str]
) -> tuple[list[str], int, int]:
    """Apply a task's frozen tool selection on the agent relay (Chat Completions).

    An explicit empty profile is a no-tools arm. A missing/invalid selection
    retains the legacy catalogue fallback for old profiles. Kept schemas are
    sanitised for the upstream provider.
    """
    raw = body.get("tools")
    if not raw:
        return [], 0, 0

    profile_tools: Optional[set[str]] = None
    if profile_tools_json is not None:
        try:
            parsed = json.loads(profile_tools_json)
            if isinstance(parsed, list):
                profile_tools = {str(item) for item in parsed}
        except (json.JSONDecodeError, TypeError):
            pass
    allowlist = profile_tools if profile_tools is not None else KNOWN_AGENT_TOOLS
    requested_count = len(raw) if isinstance(raw, list) else 0
    names, kept = restrict_chat_completion_tools(body, allowlist)
    for tool in kept:
        parameters = tool["function"].get("parameters")
        if isinstance(parameters, dict):
            sanitize_schema(parameters)
    logging.info(
        "[Agent/inference] tools — allowlist=%s requested=%s kept=%s stripped=%s",
        "profile" if profile_tools is not None else "catalogue",
        names,
        len(kept),
        requested_count - len(kept),
    )
    return names, len(kept), requested_count - len(kept)


def _retry_after_seconds(headers: httpx.Headers, body: bytes) -> Optional[int]:
    """Extract a provider rate-limit delay so agents can back off correctly."""
    header_value = headers.get("retry-after")
    try:
        if header_value:
            return max(1, min(120, math.ceil(float(header_value))))
    except ValueError:
        pass

    body_text = body.decode("utf-8", errors="replace")
    match = re.search(r"try again in\s+([0-9]+(?:\.[0-9]+)?)s", body_text, re.IGNORECASE)
    if match:
        return max(1, min(120, math.ceil(float(match.group(1)))))
    return None


# -- provider failures as the agent receives them (issue 20, readiness findings F1-F4) --
#
# Runtimes up to 0.0.8-rc read any 401 from the relay as their own session
# expiring (they re-prepare the IDE grant and repeat the call), retry
# 408/409/429/500/502/503/504 up to four times, tell the participant "please send
# your message again" for every status but 401/402/403, and show only the error
# body's string ``code``. So a provider failure that the participant cannot fix
# by sending again is answered as 403 (402 for the study's empty provider
# account), with a ``code`` a newer runtime words precisely; everything else is
# relayed as the provider sent it. A 200 carrying the provider's error that was
# charged (it generated output or reported usage) is answered as 424, which no
# runtime and no Goose retries: every repeat would be charged again.

# A rate limit without a retry hint whose window resets later than this is not
# worth retrying (OpenRouter's free-models-per-day limit, about a day).
_LONG_RATE_LIMIT_SECONDS = 600

# A 200 that carried the provider's error after it generated output (or reported
# usage): the call is charged (settled, or the hold forfeited), so it must not be
# repeated automatically. 424 is outside every runtime's retry set
# (408/409/429/500/502/503/504) and not 401 (re-authentication) or 402/403 ("will not
# help"): runtimes up to 0.0.8-rc say "please send your message again", which may work.
_CHARGED_FAILURE_STATUS = 424
_CHARGED_FAILURE = {
    "message": (
        "The model provider stopped part-way through its answer, so no answer is relayed. "
        "Sending the request again may work."
    ),
    "type": "upstream_error",
    "code": "provider_failed_partway",
}

_PROVIDER_FAILURES = {
    401: (403, "provider_auth_failed", (
        "The study's model provider did not accept the study's access key (provider HTTP 401). "
        "This is not a problem with your Code4Me sign-in, and sending the request again will not "
        "help. Please tell the research team."
    )),
    402: (402, "provider_credits_exhausted", (
        "The study's account with the model provider has run out of credit (provider HTTP 402). "
        "This is not your own study budget. Please tell the research team."
    )),
    404: (403, "model_unavailable", (
        "The study's model is not available from the model provider (provider HTTP 404). Sending "
        "the request again will not help. Please tell the research team."
    )),
    429: (403, "provider_limit_reached", (
        "The study's model provider has reached a usage limit that does not reset soon (provider "
        "HTTP 429). Sending the request again will not help for now. Please tell the research team."
    )),
}


def _rate_limit_resets_late(headers: httpx.Headers, now: Optional[float] = None) -> bool:
    """An exhausted rate-limit window (``X-RateLimit-Remaining: 0``) whose
    ``X-RateLimit-Reset`` lies more than ``_LONG_RATE_LIMIT_SECONDS`` ahead.

    Only an epoch reset is read: milliseconds (OpenRouter, 1e12..1e14) or seconds
    (1e9..1e11). A relative value cannot be told apart in seconds or milliseconds
    (``60000``), so it, like anything else odd, keeps the retried 429 (fail-safe).
    """
    if (headers.get("x-ratelimit-remaining") or "").strip() != "0":
        return False
    try:
        reset = float((headers.get("x-ratelimit-reset") or "").strip())
    except ValueError:
        return False
    if not math.isfinite(reset):
        return False
    if 1e12 <= reset < 1e14:
        reset /= 1000.0
    elif not 1e9 <= reset < 1e11:
        return False
    return reset - (time.time() if now is None else now) > _LONG_RATE_LIMIT_SECONDS


def _relayed_media_type(content_type: Optional[str], parsed: bool) -> str:
    """JSON only for a body that is JSON; otherwise the provider's own label, never JSON (F3)."""
    if parsed:
        return "application/json"
    if content_type and "json" not in content_type.lower():
        return content_type
    return "text/plain; charset=utf-8"


def _parses_as_json(content: bytes) -> bool:
    try:
        json.loads(content)
    except (ValueError, RecursionError):  # too deeply nested: unreadable here
        return False
    return True


def _json_bytes(value: Any) -> Optional[bytes]:
    """``json.dumps`` of a provider's object, or ``None`` when it is too deeply nested."""
    try:
        return json.dumps(value).encode()
    except (ValueError, TypeError, RecursionError):
        return None


def _error_status(error: dict) -> int:
    """The HTTP status a provider's in-body error names (its ``code``), else 502."""
    code = error.get("code")
    if isinstance(code, int) and not isinstance(code, bool) and 400 <= code <= 599:
        return code
    return 502


def _relay_upstream_failure(
    status: int, headers: httpx.Headers, content: bytes, parsed: bool
) -> tuple[int, bytes, str, Optional[int]]:
    """``(status, body, media type, Retry-After)`` the agent receives for a provider failure.

    The Retry-After is the provider's for any relayed status (the streaming path passes
    it on whatever the status, the non-streaming path for a 429 only, as before)."""
    retry_after = _retry_after_seconds(headers, content)
    rewrite = _PROVIDER_FAILURES.get(status)
    if rewrite is not None and (status != 429 or (retry_after is None and _rate_limit_resets_late(headers))):
        relayed_status, code, message = rewrite
        body = {"error": {"message": message, "type": "upstream_error", "code": code, "upstream_status": status}}
        return relayed_status, json.dumps(body).encode(), "application/json", None
    return status, content, _relayed_media_type(headers.get("content-type"), parsed), retry_after


async def run_inference(
    *,
    task_uuid: uuid.UUID,
    session_uuid: uuid.UUID,
    openai_body: dict,
    enrichment: Optional[dict],
    agent_profile: Optional[str],
    model: str,
    connection=None,
    temperature: Optional[float] = None,
    framework_version: Optional[str] = None,
    content_included: bool = False,
    profile_tools_json: Optional[str] = None,
    record_observation_events: bool = True,
    meter: Optional["InferenceMeter"] = None,
    tool_filtering: bool = True,
    response_tool_allowlist: Optional[AbstractSet[str]] = None,
    app: App,
) -> Response:
    """Forward one agent inference call upstream and record it as an agent_event.

    ``meter`` (research budgets) reserves the call's worst-case cost before the
    body is serialised and settles/forfeits/voids the hold afterwards; without
    a meter the relay behaves as before. ``tool_filtering=False`` passes the
    agent's tool definitions upstream untouched (the research gateway, which
    applies a release's enforced selection itself before calling this).
    ``response_tool_allowlist`` also withholds, from the response, any model
    call to a tool outside that selection (``agents.tool_call_filter``).

    The task and session are pre-validated by the route handler, so this
    function trusts its inputs — except ``content_included``, which the route
    resolves from the user's stored preference and which is the only thing
    gating whether message text is persisted.

    ``connection`` is the administrator-managed provider connection resolved
    from the task's frozen profile. Resolving it here (and raising
    ``ProviderReadinessError`` on a missing/inactive connection or secret) is
    what makes a revoked grant or rotated/missing secret block inference.

    ``enrichment`` carries plugin-supplied IDE context (active file, observed
    framework version).
    """
    request_id = str(uuid.uuid4())
    enrichment = enrichment or {}

    # Which wire API this request uses is read off the body, not the profile:
    # the Responses API (Codex) sends `input`, Chat Completions (Goose, and the
    # built-in runtime) sends `messages`. Trusting the body means a
    # misconfigured profile can't send a body down the wrong normalization path.
    is_responses_api = "input" in openai_body

    try:
        upstream = provider_module.resolve_upstream(
            model=model,
            connection=connection,
            framework_version=framework_version,
        )
    except provider_module.ProviderReadinessError as exc:
        logging.warning(
            f"[Agent/inference] provider not ready ({exc.code}) for task={task_uuid}"
        )
        from fastapi import HTTPException

        raise HTTPException(
            status_code=503,
            detail={"code": exc.code, "message": exc.message},
        ) from exc

    # Codex → OpenAI is a passthrough: the Responses API is OpenAI's own, so
    # when that's where we're sending it, none of the compat rewrites apply and
    # the payload goes forward essentially untouched. Against any other
    # provider the proprietary fields have to be normalized away.
    is_openai_upstream = "api.openai.com" in upstream.base_url
    use_openai_passthrough = is_responses_api and is_openai_upstream

    requested_model = openai_body.get("model", "unknown")

    if is_responses_api and not use_openai_passthrough:
        logging.info(
            "[Agent/inference] Responses API → non-OpenAI upstream, normalizing"
        )
        normalize_responses_api_body(openai_body)
        capped = _cap_responses_output_tokens(
            openai_body, os.getenv("AGENT_RESPONSES_MAX_OUTPUT_TOKENS", "")
        )
        if capped is not None:
            logging.info("[Agent/inference] non-OpenAI Responses output cap=%s", capped)

    # Override the model with the task's assigned one. The agent sends whatever
    # its local config holds; the server decides authoritatively, from the
    # profile snapshotted at task-creation time, so the A/B arm is real.
    if model and model != requested_model:
        logging.info(
            f"[Agent/inference] model override — requested={requested_model!r} "
            f"→ {model!r}"
        )
        openai_body["model"] = model
    elif not model:
        # Defensive: task row had no model — fall back to the requested one so
        # telemetry still has a concrete value to record.
        model = requested_model

    if use_openai_passthrough:
        reconcile_openai_passthrough(openai_body, model)
    elif temperature is not None:
        # Inject the profile's sampling temperature the same way as the model.
        # Skipped on the OpenAI Responses passthrough, which doesn't accept it.
        openai_body["temperature"] = temperature
        logging.info(f"[Agent/inference] temperature override → {temperature}")

    streaming = bool(openai_body.get("stream", False))
    messages = openai_body.get("messages", []) or []
    max_tokens = openai_body.get("max_output_tokens" if is_responses_api else "max_tokens")
    # The active file path is structural metadata, stored unconditionally.
    active_file: Optional[str] = enrichment.get("active_file")
    observed_framework: Optional[str] = enrichment.get("framework_version")

    current_messages = openai_body.get("input", []) if is_responses_api else messages
    if not isinstance(current_messages, list):
        current_messages = []

    # Count prior assistant turns to derive this call's step index.
    if is_responses_api:
        step_index = sum(
            1
            for item in current_messages
            if isinstance(item, dict) and item.get("role") == "assistant"
        )
    else:
        step_index = sum(
            1 for m in messages if isinstance(m, dict) and m.get("role") == "assistant"
        )

    message_count = len(current_messages)
    context_window_size_bytes = 0
    first_message_hash: Optional[str] = None
    chat_session_index = 0
    new_session_detected = False
    prev_message_count = 0
    prev_call_at: Optional[datetime] = None
    prev_model_call_span_id: Optional[str] = None
    approval_policy: Optional[str] = None
    meta_request = False

    if record_observation_events:
        context_window_size_bytes = len(
            json.dumps(current_messages, default=str).encode("utf-8")
        )
        first_message_hash = (
            hashlib.sha256(
                json.dumps(current_messages[0], default=str, sort_keys=True).encode("utf-8")
            ).hexdigest()
            if current_messages
            else None
        )
        meta_request = is_meta_request(current_messages)

        db_lookup = app.get_db_session()
        try:
            last_event = crud.get_last_agent_event_for_session(
                db_lookup, session_uuid, event_type="model_call"
            )
            if last_event:
                prev_call_at = last_event.created_at
                prev_model_call_span_id = last_event.span_id
                prev_first_hash = last_event.first_message_hash
                chat_session_index = last_event.chat_session_index or 0
                if meta_request:
                    first_message_hash = prev_first_hash
                    message_count = last_event.message_count or message_count
                    prev_message_count = message_count
                elif prev_first_hash is not None and prev_first_hash != first_message_hash:
                    new_session_detected = True
                    chat_session_index += 1
                else:
                    prev_message_count = last_event.message_count or 0

            task = crud.get_agent_task(db_lookup, task_uuid)
            if task is not None:
                approval_policy = task.approval_policy
                if (
                    observed_framework
                    and not task.framework_version
                    and not task.observed_framework_version
                ):
                    crud.set_agent_task_framework_version(
                        db_lookup, task_uuid, observed_framework
                    )
                task_description = task.task_description
                if task_description is None and content_included:
                    first_user_text = first_user_message_text(
                        current_messages, is_responses_api=is_responses_api
                    )
                    if first_user_text:
                        crud.set_agent_task_description(
                            db_lookup, task_uuid, snippet(first_user_text)
                        )
        except Exception as e:
            logging.warning(
                f"[Agent/inference] session-state lookup failed for task={task_uuid} — {e}"
            )
        finally:
            db_lookup.close()

        if 0 <= prev_message_count <= len(current_messages):
            new_messages = current_messages[prev_message_count:]
        else:
            new_messages = current_messages
        tool_executions = extract_tool_executions(
            new_messages, is_responses_api=is_responses_api
        )
        write_tool_call_events(
            app,
            task_uuid,
            chat_session_index,
            tool_executions,
            prev_call_at,
            content_included,
            parent_span_id=prev_model_call_span_id,
        )

    system_content = next(
        (
            m.get("content", "")
            for m in messages
            if isinstance(m, dict) and m.get("role") == "system"
        ),
        "",
    )

    original_tools = openai_body.get("tools", []) or []
    # Whether this condition has any tools available at all — distinguishes a
    # deliberately tool-free arm from one with a non-empty allowlist.
    experiment_tool_access_enabled = bool(original_tools)
    tool_names_requested = [
        name for name in (_tool_name(tool) for tool in original_tools) if name
    ]
    tools_kept = 0
    tools_stripped = 0

    if original_tools and not is_responses_api and tool_filtering:
        # Tool filtering and schema sanitisation apply only to Chat Completions.
        # Codex manages its own tool schemas for the Responses API — those are
        # passed through as-is (already normalized above where needed).
        #
        tool_names_requested, tools_kept, tools_stripped = _filter_chat_completion_tools(
            openai_body, profile_tools_json
        )

    # stream_options.include_usage is a Chat Completions extension and the only
    # way to get token counts out of a stream; the Responses API reports usage
    # in its completion event instead.
    if streaming and not is_responses_api:
        openai_body.setdefault("stream_options", {})["include_usage"] = True

    # Reasoning models add this to assistant messages, but non-reasoning models
    # reject it with a 400 invalid_request_error. Since the server may override
    # the model to a non-reasoning one, strip it defensively.
    if "messages" in openai_body:
        for msg in openai_body["messages"]:
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                msg.pop("reasoning_content", None)

    # Research budgets: the body is final here (model, temperature, tools and
    # stream options applied), so the hold estimate sees exactly what goes
    # upstream. A refusal (402 budget, 503 price missing) is returned before
    # anything is sent; on success the meter has capped max_tokens in place.
    if meter is not None:
        refusal = await meter.reserve(
            openai_body, request_id=request_id, upstream_base_url=upstream.base_url
        )
        if refusal is not None:
            logging.info(
                f"[Agent/inference] refused by budget meter request_id={request_id} "
                f"task={task_uuid} status={refusal.status_code}"
            )
            return refusal
        max_tokens = openai_body.get("max_tokens") or openai_body.get("max_completion_tokens")

    # Schema size is structural telemetry. Token count is estimated in the
    # analytics layer because providers use different tokenizers.
    tool_schema_bytes = len(
        json.dumps(openai_body.get("tools", []), default=str).encode("utf-8")
    )
    body_bytes = json.dumps(openai_body).encode()
    role_counts = Counter(
        m.get("role", "unknown") for m in messages if isinstance(m, dict)
    )
    last_user = next(
        (
            m.get("content", "")
            for m in reversed(messages)
            if isinstance(m, dict) and m.get("role") == "user"
        ),
        None,
    )
    last_user = (
        strip_info_msg(last_user) or None if isinstance(last_user, str) else None
    )

    # Conversation content is only persisted when the user opted in; otherwise
    # these stay null and only the structural columns are written.
    stored_system_message = (system_content or None) if content_included else None
    stored_last_user = last_user if content_included else None

    span = {
        "span_id": request_id,
        "parent_span_id": str(task_uuid),
        "step_index": step_index,
        "context_window_size_bytes": context_window_size_bytes,
        "first_message_hash": first_message_hash,
        "chat_session_index": chat_session_index,
        "chat_new_session_detected": new_session_detected,
        "experiment_tool_access_enabled": experiment_tool_access_enabled,
        "experiment_approval_policy": approval_policy,
    }
    # Non-content structural extras with no typed column of their own.
    extra = {
        "wire_api": "responses" if is_responses_api else "chat_completions",
        "upstream_base_url": upstream.base_url,
        "openai_passthrough": use_openai_passthrough,
        "meta_request": meta_request,
        "requested_model": requested_model,
        "tool_schema_bytes": tool_schema_bytes,
    }

    upstream_url = upstream.endpoint(responses_api=is_responses_api)
    upstream_headers = {
        **provider_module.upstream_request_headers(upstream, session_key=str(session_uuid)),
        "Content-Type": "application/json",
    }

    logging.info(
        f"[Agent/inference] start request_id={request_id} task={task_uuid} "
        f"model={model} stream={streaming} messages={len(messages)} "
        f"max_tokens={max_tokens} → {upstream_url} body={len(body_bytes)}B"
    )

    t0 = time.monotonic()

    def _build_record(
        prompt_tok: Optional[int],
        completion_tok: Optional[int],
        total_tok: Optional[int],
        finish_reason: Optional[str],
        response_text: Optional[str],
        latency_ms: int,
        upstream_status: int,
    ) -> InferenceRecord:
        return InferenceRecord(
            request_id=request_id,
            session_id=str(session_uuid),
            task_id=str(task_uuid),
            agent_profile=agent_profile,
            model=model,
            streaming=streaming,
            message_count=len(messages),
            role_breakdown=dict(role_counts),
            first_system_message=stored_system_message,
            last_user_message=stored_last_user,
            tools_kept=tools_kept,
            tools_stripped=tools_stripped,
            tool_names_requested=tool_names_requested,
            max_tokens=max_tokens,
            active_file=active_file,
            prompt_tokens=prompt_tok,
            completion_tokens=completion_tok,
            total_tokens=total_tok,
            finish_reason=finish_reason,
            response_text=response_text if content_included else None,
            latency_ms=latency_ms,
            upstream_status=upstream_status,
        )

    def _upstream_unreachable(error: Exception) -> Response:
        """502 for a provider we could not reach; the failure is still a finding."""
        latency_ms = int((time.monotonic() - t0) * 1000)
        logging.error(
            f"[Agent/inference] upstream unreachable request_id={request_id} "
            f"url={upstream_url}: {type(error).__name__}: {error}"
        )
        record = _build_record(None, None, None, "upstream_unreachable", None, latency_ms, 502)
        _log_record(record)
        if record_observation_events:
            write_model_call_event(app, task_uuid, record, latency_ms, span, extra)
        body = {
            "error": {
                "message": (
                    "The model provider could not be reached "
                    f"({type(error).__name__}). Try again shortly."
                ),
                "type": "upstream_unavailable",
                "code": 502,
            }
        }
        return Response(
            content=json.dumps(body),
            status_code=502,
            media_type="application/json",
        )

    if streaming:
        sse_buffer: list[bytes] = []
        stream_aborted: list[bool] = [False]
        tool_call_filter = (
            SseToolCallFilter(response_tool_allowlist)
            if response_tool_allowlist is not None
            else None
        )

        stream_client, owns_stream_client = _acquire_upstream_client(_UPSTREAM_TIMEOUT_SECONDS)
        stream_request = stream_client.build_request(
            "POST",
            upstream_url,
            content=body_bytes,
            headers=upstream_headers,
        )
        try:
            upstream_stream = await stream_client.send(stream_request, stream=True)
        except httpx.HTTPError as error:
            if owns_stream_client:
                await stream_client.aclose()
            if meter is not None:
                await meter.resolve_transport_error(error)
            return _upstream_unreachable(error)

        # Do not turn an upstream 429 into a successful-looking SSE response.
        # Goose retries when it sees the status and Retry-After; yielding the
        # error body through StreamingResponse would otherwise default to 200.
        if upstream_stream.status_code >= 400:
            error_body = await upstream_stream.aread()
            await upstream_stream.aclose()
            if owns_stream_client:
                await stream_client.aclose()
            if meter is not None:
                # The provider refused before generating: nothing was billed.
                await meter.resolve_upstream_error(upstream_stream.status_code)
            relayed_status, relayed_body, relayed_type, retry_after = _relay_upstream_failure(
                upstream_stream.status_code,
                upstream_stream.headers,
                error_body,
                _parses_as_json(error_body),
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            record = _build_record(None, None, None, None, None, latency_ms, upstream_stream.status_code)
            _log_record(record)
            if record_observation_events:
                write_model_call_event(app, task_uuid, record, latency_ms, span, extra)
            response_headers = {}
            if retry_after is not None:
                response_headers["Retry-After"] = str(retry_after)
            return Response(
                content=relayed_body,
                status_code=relayed_status,
                headers=response_headers,
                media_type=relayed_type,
            )

        stream_timed_out: list[bool] = [False]
        stream_timeout = (
            meter.settings.stream_total_timeout_seconds if meter is not None else None
        )

        async def _stream():
            try:
                logging.info(
                    f"[Agent/inference] ← upstream "
                    f"status={upstream_stream.status_code} (stream)"
                )
                # A metered stream may not outlive its reservation deadline: the
                # wall-clock cap (checked per chunk; each read is already bounded
                # by the httpx timeout) turns a hung provider into a forfeit
                # instead of an open hold. No cancel scope wraps the yields, so
                # a generator finalised from another task after a client
                # disconnect still settles cleanly in `finally`.
                async for chunk in upstream_stream.aiter_bytes():
                    if stream_timeout is not None and (time.monotonic() - t0) > stream_timeout:
                        stream_aborted[0] = True
                        stream_timed_out[0] = True
                        logging.warning(
                            f"[Agent/inference] stream exceeded {stream_timeout}s — "
                            f"request_id={request_id}"
                        )
                        break
                    sse_buffer.append(chunk)
                    # The agent gets the filtered stream; usage and settlement
                    # still read the provider's original bytes.
                    delivered = tool_call_filter.feed(chunk) if tool_call_filter else chunk
                    if delivered:
                        yield delivered
                if tool_call_filter is not None:
                    rest = tool_call_filter.flush()
                    if rest:
                        yield rest
            except Exception as e:
                stream_aborted[0] = True
                logging.warning(f"[Agent/inference] stream aborted mid-flight — {e}")
            finally:
                await upstream_stream.aclose()
                if owns_stream_client:
                    await stream_client.aclose()
                if tool_call_filter is not None and tool_call_filter.withheld:
                    _log_withheld_tool_calls(request_id, tool_call_filter.withheld)
                if tool_call_filter is not None and tool_call_filter.dropped:
                    logging.warning(
                        "[Agent/inference] dropped %d stream line(s) the tool filter could not judge "
                        "request_id=%s",
                        tool_call_filter.dropped,
                        request_id,
                    )
                # Telemetry is written in `finally` so an aborted stream still
                # produces a row — a dropped connection is itself a finding.
                latency_ms = int((time.monotonic() - t0) * 1000)
                raw_sse = b"".join(sse_buffer).decode("utf-8", errors="replace")
                parser = parse_responses_api_stream if is_responses_api else parse_stream
                (
                    prompt_tok,
                    completion_tok,
                    total_tok,
                    finish_reason,
                    response_text,
                ) = parser(raw_sse)
                if stream_aborted[0]:
                    finish_reason = "stream_aborted"

                record = _build_record(
                    prompt_tok,
                    completion_tok,
                    total_tok,
                    finish_reason,
                    response_text,
                    latency_ms,
                    upstream_stream.status_code,
                )
                _log_record(record)
                if record_observation_events:
                    write_model_call_event(
                        app, task_uuid, record, latency_ms, span, extra
                    )
                # Budget settlement runs whatever ended the stream (completion,
                # upstream read error, client disconnect via aclose(), shutdown):
                # a stream without a usage chunk forfeits its hold. The meter
                # shields this await from cancellation and never raises.
                if meter is not None:
                    if stream_timed_out[0]:
                        await meter.resolve_timeout()
                    else:
                        await meter.resolve_stream(
                            raw_sse, upstream_status=upstream_stream.status_code
                        )

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers=meter.response_headers() if meter is not None else None,
        )

    client, owns_client = _acquire_upstream_client(_UPSTREAM_TIMEOUT_SECONDS)
    try:
        upstream_resp = await client.post(
            upstream_url, content=body_bytes, headers=upstream_headers
        )
    except httpx.HTTPError as error:
        if meter is not None:
            await meter.resolve_transport_error(error)
        return _upstream_unreachable(error)
    finally:
        if owns_client:
            await client.aclose()

    latency_ms = int((time.monotonic() - t0) * 1000)

    if upstream_resp.status_code >= 400:
        logging.error(
            f"[Agent/inference] upstream error {upstream_resp.status_code}: "
            f"{upstream_resp.text}"
        )

    resp_json = None
    parsed = False
    try:
        resp_json = upstream_resp.json()
        parsed = True
    except Exception as e:  # noqa: BLE001 - an unparseable body is handled below
        logging.warning(f"[Agent/inference] could not parse upstream response — {e}")

    # A 2xx body carrying the provider's explicit error (OpenRouter answers 200
    # once a provider accepted the request) is a failed call and reaches the agent
    # as an error, never with its partial output (a runtime would take it for the
    # final answer, and a cut-off tool call for one to run). The meter decides the
    # charge: free only when the provider generated nothing (``failed_without_output``),
    # then answered with the status its error names; otherwise charged (usage settled,
    # or the hold forfeited) and answered with 424, which nobody repeats.
    body_error = explicit_error(resp_json) if upstream_resp.status_code < 400 else None
    if body_error is not None:
        logging.warning(
            f"[Agent/inference] upstream {upstream_resp.status_code} carried an error "
            f"request_id={request_id}: {(_json_bytes(body_error) or b'(too deeply nested)')[:500]!r}"
        )

    if meter is not None:
        if upstream_resp.status_code >= 400:
            await meter.resolve_upstream_error(upstream_resp.status_code)
        else:
            await meter.resolve_response(resp_json, upstream_status=upstream_resp.status_code)

    prompt_tok = completion_tok = total_tok = finish_reason = response_text = None
    try:
        extractor = (
            extract_from_responses_api if is_responses_api else extract_from_response
        )
        if resp_json is not None:
            prompt_tok, completion_tok, total_tok, finish_reason, response_text = extractor(
                resp_json
            )
    except Exception as e:
        # A body we can't parse costs telemetry detail, not the response — the
        # agent still gets whatever the upstream said.
        logging.warning(f"[Agent/inference] could not parse upstream response — {e}")

    record = _build_record(
        prompt_tok,
        completion_tok,
        total_tok,
        finish_reason,
        response_text,
        latency_ms,
        upstream_resp.status_code,
    )
    _log_record(record)
    if record_observation_events:
        write_model_call_event(app, task_uuid, record, latency_ms, span, extra)

    response_headers = {}
    if upstream_resp.status_code >= 400 or body_error is not None:
        if body_error is not None and not failed_without_output(resp_json):
            relayed_status = _CHARGED_FAILURE_STATUS
            relayed_body = json.dumps({"error": {
                **_CHARGED_FAILURE, "upstream_status": upstream_resp.status_code,
            }}).encode()
            relayed_type, retry_after = "application/json", None
        else:
            if body_error is not None:
                body = _json_bytes({"error": body_error})
                failure = (_error_status(body_error), body or upstream_resp.content, body is not None)
            else:
                failure = (upstream_resp.status_code, upstream_resp.content, parsed)
            relayed_status, relayed_body, relayed_type, retry_after = _relay_upstream_failure(
                failure[0], upstream_resp.headers, failure[1], failure[2]
            )
        if retry_after is not None and relayed_status == 429:
            response_headers["Retry-After"] = str(retry_after)
        if meter is not None:
            response_headers.update(meter.response_headers())
        return Response(
            content=relayed_body,
            status_code=relayed_status,
            headers=response_headers,
            media_type=relayed_type,
        )
    if meter is not None:
        response_headers.update(meter.response_headers())

    content = upstream_resp.content
    status_code = upstream_resp.status_code
    media_type = _relayed_media_type(upstream_resp.headers.get("content-type"), parsed)
    if response_tool_allowlist is not None:
        if not isinstance(resp_json, dict):
            # A body nothing here can read could carry a call nothing here can
            # judge: an enforced selection fails closed.
            logging.warning(
                f"[Agent/inference] unreadable upstream body withheld request_id={request_id}"
            )
            content = json.dumps({"error": {
                "message": "The model provider returned a response the study could not check.",
                "type": "upstream_unreadable", "code": 502,
            }}).encode()
            status_code = 502
            media_type = "application/json"
        else:
            withheld = filter_chat_completion_body(resp_json, response_tool_allowlist)
            if withheld:
                _log_withheld_tool_calls(request_id, withheld)
                content = json.dumps(resp_json).encode()

    return Response(
        content=content,
        status_code=status_code,
        headers=response_headers,
        media_type=media_type,
    )


def _log_withheld_tool_calls(request_id: str, names: list[str]) -> None:
    """A model called a tool outside the enforced selection; the agent never saw it."""
    logging.warning(
        "[Agent/inference] withheld %d tool call(s) outside the enforced selection "
        "request_id=%s tools=%s",
        len(names),
        request_id,
        sorted(set(names)),
    )


def _log_record(record: InferenceRecord) -> None:
    status_flag = (
        "OK" if (record.upstream_status or 0) < 400 else f"ERR{record.upstream_status}"
    )
    logging.info(
        f"[Agent/inference] done request_id={record.request_id} "
        f"task_id={record.task_id!r} {status_flag} model={record.model} "
        f"stream={record.streaming} "
        f"tokens(in/out/tot)={record.prompt_tokens}/{record.completion_tokens}/"
        f"{record.total_tokens} finish={record.finish_reason} "
        f"latency_ms={record.latency_ms} "
        f"tools(kept/stripped)={record.tools_kept}/{record.tools_stripped}"
    )
