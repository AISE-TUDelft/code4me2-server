"""Usage extraction that is safe for OpenAI *and* OpenRouter shapes.

OpenAI's ``stream_options.include_usage`` sends a final chunk with
``choices: []`` and a ``usage`` object; OpenRouter's final chunk carries
``usage`` (with ``cost``) next to a choice with an empty delta. The rule here
is shape-agnostic: the last chunk whose ``usage`` is an object wins. An error
object inside a 200 stream (OpenRouter) or a body without usage yields
``None``: the caller then releases the hold when the body was nothing but the
provider's explicit error (``explicit_error``, ``failed_without_output``,
``stream_failed_without_output``) and forfeits it otherwise instead of guessing.
"""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from .models import UsageSnapshot

__all__ = [
    "explicit_error",
    "extract_usage_from_json",
    "extract_usage_from_sse",
    "failed_without_output",
    "stream_failed_without_output",
    "usage_from_object",
]


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0:
        return int(value)
    return None


def _decimal_or_none(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return amount


def usage_from_object(usage: Any, *, finish_reason: Optional[str] = None) -> Optional[UsageSnapshot]:
    if not isinstance(usage, dict):
        return None
    prompt = _int_or_none(usage.get("prompt_tokens"))
    completion = _int_or_none(usage.get("completion_tokens"))
    if prompt is None and completion is None:
        return None
    details = usage.get("prompt_tokens_details")
    cached = _int_or_none(details.get("cached_tokens")) if isinstance(details, dict) else None
    return UsageSnapshot(
        prompt_tokens=prompt,
        completion_tokens=completion,
        cached_prompt_tokens=cached,
        cost_usd=_decimal_or_none(usage.get("cost")),
        finish_reason=finish_reason,
    )


def _finish_reason(payload: dict) -> Optional[str]:
    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict) and choice.get("finish_reason"):
                return str(choice["finish_reason"])
    return None


def extract_usage_from_json(body: Any) -> Optional[UsageSnapshot]:
    """Usage from a non-streaming Chat Completions body (``None`` when absent)."""
    if not isinstance(body, dict):
        return None
    if "error" in body and "usage" not in body:
        return None
    return usage_from_object(body.get("usage"), finish_reason=_finish_reason(body))


def extract_usage_from_sse(raw_sse: str) -> Optional[UsageSnapshot]:
    """Usage from a buffered SSE stream; the last usage-bearing chunk wins."""
    if not raw_sse:
        return None
    usage: Optional[UsageSnapshot] = None
    finish_reason: Optional[str] = None
    saw_error = False
    for line in raw_sse.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if not data or data == "[DONE]":
            continue
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        if not isinstance(chunk, dict):
            continue
        if isinstance(chunk.get("error"), dict):
            saw_error = True
        reason = _finish_reason(chunk)
        if reason:
            finish_reason = reason
        found = usage_from_object(chunk.get("usage"), finish_reason=finish_reason)
        if found is not None:
            usage = found
    if usage is None:
        return None
    if saw_error and not usage.has_tokens:
        return None
    if usage.finish_reason is None and finish_reason is not None:
        usage = UsageSnapshot(
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cached_prompt_tokens=usage.cached_prompt_tokens,
            cost_usd=usage.cost_usd,
            finish_reason=finish_reason,
        )
    return usage


# -- explicit provider errors in a 200 body (issue 20, readiness finding F1) --
#
# OpenRouter answers 200 once a provider accepted a request, and then reports a
# failure inside the body: a top-level ``error`` object, or one inside a choice
# (``finish_reason: "error"``). Such a body is a free failed call only when the
# provider generated nothing: no output and no usage of any kind. Generated output
# (whether or not it reaches the agent), a usage the ledger cannot price (``cost``
# alone, Responses-API token keys) or a body that cannot be read stays "outcome
# unknown": the provider may have billed it.

# Keys of a message or delta that carry no generated output.
_SILENT_KEYS = frozenset({"role"})


def explicit_error(body: Any) -> Optional[dict]:
    """The provider's error object in a 200 body (top level first, then a choice), else ``None``."""
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if isinstance(error, dict):
        return error
    choices = body.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict) and isinstance(choice.get("error"), dict):
                return choice["error"]
    return None


def _reports_usage(payload: dict) -> bool:
    """Any positive amount in ``usage`` (tokens under any key, or ``cost``)."""
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return False
    for value in usage.values():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float, str)):
            amount = _decimal_or_none(value)
            if amount is not None and amount > 0:
                return True
    return False


def _carries_no_output(payload: dict) -> bool:
    """Whether a Chat Completions body or chunk holds no generated output and no usage.

    Conservative: a shape this does not know (a Responses API event, an odd
    choice) counts as output, so it never releases a hold it cannot judge.
    """
    if "type" in payload and not isinstance(payload.get("error"), dict):
        return False
    if _reports_usage(payload):
        return False
    choices = payload.get("choices", [])
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            return False
        for field in ("message", "delta"):
            part = choice.get(field)
            if part is None:
                continue
            if not isinstance(part, dict):
                return False
            if any(value for key, value in part.items() if key not in _SILENT_KEYS):
                return False
    return True


def failed_without_output(body: Any) -> bool:
    """A 200 body that is the provider's explicit error and carries no output and no usage."""
    return explicit_error(body) is not None and _carries_no_output(body)


def stream_failed_without_output(raw_sse: str) -> bool:
    """A 200 stream that carried an explicit error and nothing else.

    Every ``data:`` chunk must be either the error or a chunk without output (a
    role-only first delta); a chunk that cannot be parsed counts as output.
    """
    saw_error = False
    for line in (raw_sse or "").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if not data or data == "[DONE]":
            continue
        try:
            chunk = json.loads(data)
        except ValueError:
            return False
        if not isinstance(chunk, dict) or not _carries_no_output(chunk):
            return False
        if explicit_error(chunk) is not None:
            saw_error = True
    return saw_error
