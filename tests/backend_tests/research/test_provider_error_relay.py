"""Provider failures through the relay (issue 20: readiness findings F1–F4 and the smaller observations).

Real database, real router, mocked provider. The provider bodies are copies of
``e2e/doubles/fixtures/provider/*.json`` (named above each constant). Every case
checks what the agent receives and what the participant's budget ledger recorded.
The managed runtime's ``/api/acp/inference`` and the research gateway both answer
through ``agents.inference.run_inference``; the gateway is driven here because it
needs no runtime session.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest

from .test_inference_gateway_http import CONTENT_CHUNK, GATEWAY, _Fixture, _request, _sse, _upstream
from .test_research_api_contract import http_runtime  # noqa: F401 - fixture

BUDGET_HEADER = "X-Inference-Budget-Available-Micro-USD"
LIMIT = 5_000_000

# openrouter-200-top-level-error.json
TOP_LEVEL_ERROR = {
    "error": {"code": 502, "message": "Provider returned error", "metadata": {"error_type": "provider_unavailable"}}
}
# openrouter-200-choice-error.json
CHOICE_ERROR = {
    "id": "gen-e2e-choice-error",
    "object": "chat.completion",
    "created": 0,
    "model": "e2e/sample-model",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "partial output"},
            "finish_reason": "error",
            "error": {"code": 502, "message": "Provider returned error", "metadata": {"error_type": "provider_unavailable"}},
        }
    ],
}
# openrouter-401-invalid-key.json
INVALID_KEY = {"error": {"code": 401, "message": "User not found.", "metadata": {"error_type": "authentication"}}}
# openrouter-401-user-not-found-captured.json (the captured bytes)
USER_NOT_FOUND_CAPTURED = b'{"error":{"message":"User not found.","code":401}}'
# openrouter-404-no-endpoints.json
NO_ENDPOINTS = {
    "error": {"code": 404, "message": "No endpoints found for e2e/retired-model.", "metadata": {"error_type": "not_found"}}
}
# openrouter-402-insufficient-credits.json
INSUFFICIENT_CREDITS = {
    "error": {
        "code": 402,
        "message": "Insufficient credits. Add more credits and retry the request.",
        "metadata": {"error_type": "payment_required"},
    }
}
# openrouter-429-free-daily-limit.json
FREE_DAILY_LIMIT = {
    "error": {
        "code": 429,
        "message": "Rate limit exceeded: free-models-per-day. Add 10 credits to unlock 1000 free model requests per day",
        "metadata": {"error_type": "rate_limit_exceeded"},
    }
}
# openrouter-429-rate-limited.json
RATE_LIMITED = {
    "error": {
        "code": 429,
        "message": "Rate limit exceeded",
        "metadata": {"error_type": "rate_limit_exceeded", "provider_code": "rate_limited"},
    }
}
# openrouter-400-context-length.json
CONTEXT_LENGTH = {
    "error": {
        "code": 400,
        "message": (
            "This endpoint's maximum context length is 32768 tokens. However, you requested about 40960 tokens "
            "(36864 of text input, 4096 in the output). Please reduce the length of either one."
        ),
        "metadata": {"error_type": "context_length_exceeded"},
    }
}
# openrouter-500-internal.json
INTERNAL = {"error": {"code": 500, "message": "Internal Server Error", "metadata": {"error_type": "server"}}}
# openrouter-503-no-provider.json
NO_PROVIDER = {"error": {"code": 503, "message": "There is no available model provider that meets your routing requirements"}}
OK_BODY = {
    "id": "x",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 30, "completion_tokens": 20},
}
# seed_connection prices the model at 1 micro-USD per input and 4 per output token.
OK_CHARGE = 30 * 1 + 20 * 4


def _answer(status: int, body=None, *, content: bytes | None = None, headers: dict | None = None):
    if content is None:
        content = json.dumps(body).encode()
    merged = {"content-type": "application/json", **(headers or {})}
    return lambda request: httpx.Response(status, content=content, headers=merged)


def _call(http_runtime, monkeypatch, handler, *, stream: bool = False):
    client, session_factory, _ = http_runtime
    fx = _Fixture(session_factory, monkeypatch, limit_micro_usd=LIMIT)
    with _upstream(handler):
        response = client.post(GATEWAY, json=_request(stream=stream), headers={"Authorization": fx.bearer()})
    return fx, response


def _only_reservation(fx) -> dict:
    rows = fx.reservations()
    assert len(rows) == 1, rows
    return rows[0]


def _assert_voided(fx, *, upstream_status: int, reason: str) -> None:
    row = _only_reservation(fx)
    assert (row["state"], row["charged_micro_usd"]) == ("VOIDED", 0)
    assert (row["resolution_reason"], row["upstream_status"]) == (reason, upstream_status)
    balance = fx.balance()
    assert (balance.settled_micro_usd, balance.reserved_micro_usd) == (0, 0)


# --------------------------------------------------------------------- F1 (a)


def test_f1_a_200_that_is_only_an_explicit_error_is_a_free_failed_call(http_runtime, monkeypatch):
    fx, response = _call(http_runtime, monkeypatch, _answer(200, TOP_LEVEL_ERROR))

    # Budget: the hold is released like any refused call, not charged in full.
    _assert_voided(fx, upstream_status=200, reason="upstream_error_body")
    # The agent receives the failure as one, with the status the provider's error names.
    assert response.status_code == 502, response.text
    assert response.json() == {"error": TOP_LEVEL_ERROR["error"]}
    # The budget header shows what the participant really has after the release.
    assert response.headers[BUDGET_HEADER] == str(LIMIT)


def _assert_charged_failure(response) -> None:
    """A failed call that was charged: answered with a status no runtime retries (424)."""
    assert response.status_code == 424, response.text
    assert "retry-after" not in response.headers
    error = response.json()["error"]
    assert (error["code"], error["upstream_status"]) == ("provider_failed_partway", 200)
    assert "part-way" in error["message"] and "may work" in error["message"]
    assert "partial output" not in response.text  # generated text of a broken answer is not relayed


def test_m1_a_choice_error_after_generated_output_is_charged_and_not_offered_for_retry(http_runtime, monkeypatch):
    # openrouter-200-choice-error: the provider generated "partial output" (and normally bills
    # it), then failed; no usage. Outcome unknown -> the hold is forfeited, never voided.
    fx, response = _call(http_runtime, monkeypatch, _answer(200, CHOICE_ERROR))

    row = _only_reservation(fx)
    assert row["state"] == "FORFEITED" and row["charged_micro_usd"] == row["hold_micro_usd"] > 0
    assert (row["resolution_reason"], row["upstream_status"]) == ("usage_missing", 200)
    _assert_charged_failure(response)
    assert response.headers[BUDGET_HEADER] == str(LIMIT - row["hold_micro_usd"])


@pytest.mark.parametrize(
    "usage",
    [{"cost": 0.0004}, {"input_tokens": 30, "output_tokens": 20}],
    ids=["cost-only", "responses-api-keys"],
)
def test_l8_an_error_body_that_reports_usage_the_ledger_cannot_price_is_not_free(http_runtime, monkeypatch, usage):
    fx, response = _call(http_runtime, monkeypatch, _answer(200, {**TOP_LEVEL_ERROR, "usage": usage}))

    row = _only_reservation(fx)
    assert row["state"] == "FORFEITED" and row["charged_micro_usd"] == row["hold_micro_usd"]
    _assert_charged_failure(response)


def test_f1_a_failed_call_that_reports_usage_is_still_charged(http_runtime, monkeypatch):
    body = {**TOP_LEVEL_ERROR, "usage": {"prompt_tokens": 30, "completion_tokens": 20}}
    fx, response = _call(http_runtime, monkeypatch, _answer(200, body))

    row = _only_reservation(fx)
    assert (row["state"], row["charged_micro_usd"]) == ("SETTLED", OK_CHARGE)
    assert fx.balance().settled_micro_usd == OK_CHARGE
    # L1: charged, so not a 502 that every runtime repeats (and pays) up to four times.
    _assert_charged_failure(response)
    assert response.headers[BUDGET_HEADER] == str(LIMIT - OK_CHARGE)


def test_a_normal_answer_is_settled_and_its_header_shows_the_balance_after_the_charge(http_runtime, monkeypatch):
    fx, response = _call(http_runtime, monkeypatch, _answer(200, OK_BODY))

    row = _only_reservation(fx)
    assert (row["state"], row["charged_micro_usd"]) == ("SETTLED", OK_CHARGE)
    assert response.status_code == 200 and response.json() == OK_BODY
    assert response.headers["content-type"] == "application/json"
    assert response.headers[BUDGET_HEADER] == str(LIMIT - OK_CHARGE)


# --------------------------------------------------------------------- F1 (b), F3


@pytest.mark.parametrize(
    ("content", "content_type", "relayed_type"),
    [
        (b"<html><body>502 Bad Gateway</body></html>", "text/html", "text/html; charset=utf-8"),
        (b"", "application/json", "text/plain; charset=utf-8"),
        (b'{"id":"x","choices":[{"index":0,"mess', "application/json", "text/plain; charset=utf-8"),
    ],
    ids=["html", "empty", "truncated-json"],
)
def test_f1_b_an_unreadable_200_keeps_the_conservative_charge_and_is_not_labelled_json(
    http_runtime, monkeypatch, content, content_type, relayed_type
):
    fx, response = _call(
        http_runtime, monkeypatch, _answer(200, content=content, headers={"content-type": content_type})
    )

    # Outcome unknown (the provider may have generated and billed): the hold is charged.
    row = _only_reservation(fx)
    assert row["state"] == "FORFEITED"
    assert row["charged_micro_usd"] == row["hold_micro_usd"] > 0
    assert (row["resolution_reason"], row["upstream_status"]) == ("usage_missing", 200)
    assert fx.balance().settled_micro_usd == row["hold_micro_usd"]
    # The body is relayed as it came, under a label that does not claim JSON (F3).
    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"] == relayed_type
    assert response.headers[BUDGET_HEADER] == str(LIMIT - row["hold_micro_usd"])


# --------------------------------------------------------------------- F1 (c)


@pytest.mark.parametrize(
    ("status", "body"),
    [(400, CONTEXT_LENGTH), (500, INTERNAL), (502, TOP_LEVEL_ERROR), (503, NO_PROVIDER)],
    ids=["400-context-length", "500-internal", "502-provider-error", "503-no-provider"],
)
def test_f1_c_a_non_2xx_answer_releases_the_hold_and_is_relayed_unchanged(http_runtime, monkeypatch, status, body):
    fx, response = _call(http_runtime, monkeypatch, _answer(status, body))

    _assert_voided(fx, upstream_status=status, reason="upstream_status")
    assert response.status_code == status
    assert response.json() == body
    assert response.headers[BUDGET_HEADER] == str(LIMIT)


# --------------------------------------------------------------------- F2


@pytest.mark.parametrize(
    "content", [json.dumps(INVALID_KEY).encode(), USER_NOT_FOUND_CAPTURED], ids=["documented", "captured"]
)
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_f2_the_providers_401_never_reaches_the_agent_as_the_relays_own_401(http_runtime, monkeypatch, content, stream):
    fx, response = _call(http_runtime, monkeypatch, _answer(401, content=content), stream=stream)

    # 403 (not 401): runtimes up to 0.0.8-rc re-authenticate on any 401 and do not
    # retry a 403; the code tells a newer runtime what happened.
    assert response.status_code == 403, response.text
    error = response.json()["error"]
    assert error["code"] == "provider_auth_failed" and error["upstream_status"] == 401
    assert "sign-in" in error["message"] and "research team" in error["message"]
    assert "User not found" not in response.text
    _assert_voided(fx, upstream_status=401, reason="upstream_status")


# --------------------------------------------------------------------- F4


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_f4_a_model_that_is_gone_is_reported_as_unavailable_without_its_name(http_runtime, monkeypatch, stream):
    fx, response = _call(http_runtime, monkeypatch, _answer(404, NO_ENDPOINTS), stream=stream)

    # 403: a runtime up to 0.0.8-rc then says "unlikely to help; tell the research team"
    # instead of "send your message again".
    assert response.status_code == 403, response.text
    error = response.json()["error"]
    assert error["code"] == "model_unavailable" and error["upstream_status"] == 404
    assert "research team" in error["message"]
    assert "retired-model" not in response.text  # the arm's model stays out of the participant's view
    _assert_voided(fx, upstream_status=404, reason="upstream_status")


# --------------------------------------------------------------------- smaller observations


def test_the_study_accounts_empty_credit_has_its_own_code(http_runtime, monkeypatch):
    fx, response = _call(http_runtime, monkeypatch, _answer(402, INSUFFICIENT_CREDITS))

    assert response.status_code == 402, response.text
    error = response.json()["error"]
    # The participant's own empty budget is ``quota_exhausted`` (meter.quota_refusal_response).
    assert error["code"] == "provider_credits_exhausted" and error["upstream_status"] == 402
    assert "not your own" in error["message"]
    _assert_voided(fx, upstream_status=402, reason="upstream_status")
    assert response.headers[BUDGET_HEADER] == str(LIMIT)


def _reset_in(seconds: float) -> str:
    return str(int((time.time() + seconds) * 1000))  # epoch milliseconds, as OpenRouter sends


def test_a_daily_limit_without_retry_after_is_not_offered_for_retry(http_runtime, monkeypatch):
    headers = {"X-RateLimit-Limit": "50", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": _reset_in(6 * 3600)}
    fx, response = _call(http_runtime, monkeypatch, _answer(429, FREE_DAILY_LIMIT, headers=headers))

    # Not a 429: every runtime retries a 429 up to four times within a minute.
    assert response.status_code == 403, response.text
    assert "retry-after" not in response.headers
    error = response.json()["error"]
    assert error["code"] == "provider_limit_reached" and error["upstream_status"] == 429
    _assert_voided(fx, upstream_status=429, reason="upstream_status")


@pytest.mark.parametrize(
    ("body", "headers", "retry_after"),
    [
        (RATE_LIMITED, {"Retry-After": "1", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1798761600000"}, "1"),
        (FREE_DAILY_LIMIT, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": _reset_in(30)}, None),
        (FREE_DAILY_LIMIT, {}, None),
    ],
    ids=["retry-after-given", "resets-soon", "no-rate-limit-headers"],
)
def test_a_429_that_may_pass_soon_stays_a_429(http_runtime, monkeypatch, body, headers, retry_after):
    fx, response = _call(http_runtime, monkeypatch, _answer(429, body, headers=headers))

    assert response.status_code == 429
    assert response.headers.get("retry-after") == retry_after
    assert response.json() == body
    _assert_voided(fx, upstream_status=429, reason="upstream_status")


# --------------------------------------------------------------------- F1 for streams


ROLE_ONLY_CHUNK = {"id": "x", "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]}


@pytest.mark.parametrize(
    "chunks", [(TOP_LEVEL_ERROR,), (ROLE_ONLY_CHUNK, TOP_LEVEL_ERROR)], ids=["error-only", "role-then-error"]
)
def test_f1_a_stream_that_carried_only_an_error_releases_the_hold(http_runtime, monkeypatch, chunks):
    stream = _sse(*chunks)
    fx, response = _call(
        http_runtime, monkeypatch, _answer(200, content=stream, headers={"content-type": "text/event-stream"}), stream=True
    )

    assert response.status_code == 200  # the headers were sent before the error arrived
    _assert_voided(fx, upstream_status=200, reason="upstream_error_body")


def test_a_stream_that_delivered_output_before_its_error_keeps_the_forfeit(http_runtime, monkeypatch):
    stream = _sse(CONTENT_CHUNK, TOP_LEVEL_ERROR)
    fx, response = _call(
        http_runtime, monkeypatch, _answer(200, content=stream, headers={"content-type": "text/event-stream"}), stream=True
    )

    row = _only_reservation(fx)
    assert row["state"] == "FORFEITED" and row["charged_micro_usd"] == row["hold_micro_usd"]
    assert row["resolution_reason"] == "usage_missing"


# --------------------------------------------------------------------- review L6, L9, L5


def test_l6_a_streamed_error_keeps_its_retry_after_whatever_the_status(http_runtime, monkeypatch):
    fx, response = _call(
        http_runtime, monkeypatch, _answer(503, NO_PROVIDER, headers={"Retry-After": "7"}), stream=True
    )

    assert response.status_code == 503 and response.headers.get("retry-after") == "7"
    assert response.json() == NO_PROVIDER
    _assert_voided(fx, upstream_status=503, reason="upstream_status")


def test_a_non_streamed_error_passes_retry_after_on_for_a_429_only_as_before(http_runtime, monkeypatch):
    fx, response = _call(http_runtime, monkeypatch, _answer(503, NO_PROVIDER, headers={"Retry-After": "7"}))

    assert response.status_code == 503 and "retry-after" not in response.headers
    _assert_voided(fx, upstream_status=503, reason="upstream_status")


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
def test_l9_a_too_deeply_nested_error_body_still_releases_the_hold(http_runtime, monkeypatch, stream):
    nested = ('{"error":' * 100_000 + "1" + "}" * 100_000).encode()
    fx, response = _call(http_runtime, monkeypatch, _answer(500, content=nested), stream=stream)

    assert response.status_code == 500
    assert response.content == nested
    assert response.headers["content-type"] == "text/plain; charset=utf-8"  # not readable as JSON here
    _assert_voided(fx, upstream_status=500, reason="upstream_status")


def _headers(**values) -> httpx.Headers:
    return httpx.Headers({key.replace("_", "-"): value for key, value in values.items()})


NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z


@pytest.mark.parametrize(
    ("reset", "late"),
    [
        (str(int(NOW + 6 * 3600)), True),  # epoch seconds, six hours ahead
        (str(int((NOW + 6 * 3600) * 1000)), True),  # epoch milliseconds (OpenRouter)
        (str(int(NOW + 60)), False),  # epoch seconds, a minute ahead
        (str(int((NOW + 60) * 1000)), False),  # epoch milliseconds, a minute ahead
        (str(int((NOW - 3600) * 1000)), False),  # already reset
        ("60000", False),  # relative, unit unknown (60000 s or 60 s): keep the retried 429
        ("30", False),  # relative seconds
        ("86400", False),  # relative and long, but seconds or milliseconds cannot be told apart
        ("", False),
        ("soon", False),
        ("nan", False),
        ("inf", False),
        ("-5", False),
        ("1e400", False),
    ],
)
def test_l5_only_an_unambiguous_late_reset_turns_a_429_into_a_limit(reset, late):
    from agents.inference import _rate_limit_resets_late

    assert _rate_limit_resets_late(_headers(x_ratelimit_remaining="0", x_ratelimit_reset=reset), now=NOW) is late
    # Without an exhausted window there is no limit to report, whatever the reset says.
    assert _rate_limit_resets_late(_headers(x_ratelimit_remaining="3", x_ratelimit_reset=reset), now=NOW) is False
    assert _rate_limit_resets_late(_headers(x_ratelimit_reset=reset), now=NOW) is False
