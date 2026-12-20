"""Ledger transitions the meter makes for each way a provider call can fail (issue 20, F1).

Real database and ledger, no HTTP: one reservation per case, then exactly one
``resolve_*`` with the body or status the relay saw. Bodies are copies of
``e2e/doubles/fixtures/provider/*.json``.

- (a) 200 + explicit error + no usage: RESERVED -> VOIDED (nothing charged) only
  when the provider generated nothing: the body is the error alone, with no output
  and no usage of any kind. Generated output (a choice error after partial text) or
  a usage signal the ledger cannot price (``cost`` only, Responses-API token keys)
  means the provider may have billed: FORFEITED (review M1, L8).
- (b) 200 + unreadable body: RESERVED -> FORFEITED (the full hold is charged).
- (c) non-2xx: RESERVED -> VOIDED (nothing charged).
- usage with tokens is always SETTLED at that usage, error or not.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from research.budget import InferenceMeter
from research.budget import usage

from .test_inference_gateway_http import CONTENT_CHUNK, MODEL, USAGE_CHUNK, _Fixture, _sse
from .test_provider_error_relay import CHOICE_ERROR, LIMIT, OK_BODY, OK_CHARGE, ROLE_ONLY_CHUNK, TOP_LEVEL_ERROR
from .test_research_api_contract import http_runtime  # noqa: F401 - fixture

BUDGET_HEADER = "X-Inference-Budget-Available-Micro-USD"


def _reserved(http_runtime, monkeypatch):
    _, session_factory, _ = http_runtime
    fx = _Fixture(session_factory, monkeypatch, limit_micro_usd=LIMIT)
    meter = InferenceMeter(
        app=SimpleNamespace(get_db_session=session_factory),
        enrollment_id=fx.enrollment_id,
        study_id=fx.study_id,
        connection_id=fx.connection_id,
        model=MODEL,
        entry_point="acp_inference",
    )
    body = {"model": MODEL, "messages": [{"role": "user", "content": "hello"}]}
    refused = asyncio.run(meter.reserve(body, request_id="r-1", upstream_base_url="https://provider.test/v1"))
    assert refused is None
    hold = meter.reservation.hold_micro_usd
    assert hold > 0 and fx.balance().reserved_micro_usd == hold
    # Before resolution the header is the balance minus the hold, as before.
    assert meter.response_headers() == {BUDGET_HEADER: str(LIMIT - hold)}
    return fx, meter, hold


def _row(fx) -> dict:
    rows = fx.reservations()
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize(
    "body",
    [TOP_LEVEL_ERROR, {"type": "error", "error": {"type": "GoUsageLimitError"}}],
    ids=["top-level-error", "typed-error"],
)
def test_a_200_that_is_only_an_explicit_error_is_voided(http_runtime, monkeypatch, body):
    fx, meter, _ = _reserved(http_runtime, monkeypatch)

    asyncio.run(meter.resolve_response(body, upstream_status=200))

    row = _row(fx)
    assert (row["state"], row["charged_micro_usd"], row["resolution_reason"]) == ("VOIDED", 0, "upstream_error_body")
    assert row["upstream_status"] == 200 and row["usage_source"] is None
    balance = fx.balance()
    assert (balance.settled_micro_usd, balance.reserved_micro_usd) == (0, 0)
    assert meter.response_headers() == {BUDGET_HEADER: str(LIMIT)}


def test_an_error_whose_usage_is_reported_as_zero_settles_at_zero(http_runtime, monkeypatch):
    # The provider said it billed nothing: settled at 0 (as before this change), free either way.
    fx, meter, _ = _reserved(http_runtime, monkeypatch)

    asyncio.run(meter.resolve_response(
        {**TOP_LEVEL_ERROR, "usage": {"prompt_tokens": 0, "completion_tokens": 0}}, upstream_status=200
    ))

    row = _row(fx)
    assert (row["state"], row["charged_micro_usd"]) == ("SETTLED", 0)
    assert meter.response_headers() == {BUDGET_HEADER: str(LIMIT)}


@pytest.mark.parametrize(
    "body",
    [
        None, "<html>", [], {"id": "x", "choices": []}, CHOICE_ERROR,
        {**TOP_LEVEL_ERROR, "usage": {"cost": 0.0004}},
        {**TOP_LEVEL_ERROR, "usage": {"input_tokens": 30, "output_tokens": 20}},
    ],
    ids=["unparsed", "text", "list", "no-usage", "choice-error-after-output", "error-cost-only", "error-responses-usage"],
)
def test_a_200_without_usage_or_an_explicit_error_forfeits_the_hold(http_runtime, monkeypatch, body):
    fx, meter, hold = _reserved(http_runtime, monkeypatch)

    asyncio.run(meter.resolve_response(body, upstream_status=200))

    row = _row(fx)
    assert (row["state"], row["charged_micro_usd"], row["resolution_reason"]) == ("FORFEITED", hold, "usage_missing")
    balance = fx.balance()
    assert (balance.settled_micro_usd, balance.reserved_micro_usd) == (hold, 0)
    assert meter.response_headers() == {BUDGET_HEADER: str(LIMIT - hold)}


@pytest.mark.parametrize("status", [400, 401, 402, 404, 429, 500, 502, 503])
def test_a_non_2xx_answer_is_voided(http_runtime, monkeypatch, status):
    fx, meter, _ = _reserved(http_runtime, monkeypatch)

    asyncio.run(meter.resolve_upstream_error(status))

    row = _row(fx)
    assert (row["state"], row["charged_micro_usd"], row["resolution_reason"]) == ("VOIDED", 0, "upstream_status")
    assert row["upstream_status"] == status
    assert fx.balance().settled_micro_usd == 0
    assert meter.response_headers() == {BUDGET_HEADER: str(LIMIT)}


@pytest.mark.parametrize(
    "body",
    [OK_BODY, {**TOP_LEVEL_ERROR, "usage": OK_BODY["usage"]}, {**CHOICE_ERROR, "usage": OK_BODY["usage"]}],
    ids=["answer", "top-level-error-with-usage", "choice-error-with-usage"],
)
def test_usage_with_tokens_is_settled_at_that_usage_error_or_not(http_runtime, monkeypatch, body):
    fx, meter, _ = _reserved(http_runtime, monkeypatch)

    asyncio.run(meter.resolve_response(body, upstream_status=200))

    row = _row(fx)
    assert (row["state"], row["charged_micro_usd"]) == ("SETTLED", OK_CHARGE)
    assert fx.balance().settled_micro_usd == OK_CHARGE
    assert meter.response_headers() == {BUDGET_HEADER: str(LIMIT - OK_CHARGE)}


@pytest.mark.parametrize(
    ("chunks", "state"),
    [
        ((TOP_LEVEL_ERROR,), "VOIDED"),
        ((ROLE_ONLY_CHUNK, TOP_LEVEL_ERROR), "VOIDED"),
        ((CONTENT_CHUNK, TOP_LEVEL_ERROR), "FORFEITED"),
        ((CONTENT_CHUNK,), "FORFEITED"),
        ((CONTENT_CHUNK, TOP_LEVEL_ERROR, USAGE_CHUNK), "SETTLED"),
    ],
    ids=["error-only", "role-then-error", "output-then-error", "no-usage", "error-with-usage"],
)
def test_a_stream_is_voided_only_when_it_carried_nothing_but_an_error(http_runtime, monkeypatch, chunks, state):
    fx, meter, hold = _reserved(http_runtime, monkeypatch)

    asyncio.run(meter.resolve_stream(_sse(*chunks).decode(), upstream_status=200))

    row = _row(fx)
    assert row["state"] == state
    expected = {"VOIDED": 0, "FORFEITED": hold, "SETTLED": 40 * 1 + 10 * 4}[state]
    assert row["charged_micro_usd"] == expected


def test_a_second_resolution_changes_nothing(http_runtime, monkeypatch):
    fx, meter, _ = _reserved(http_runtime, monkeypatch)

    asyncio.run(meter.resolve_response(TOP_LEVEL_ERROR, upstream_status=200))
    asyncio.run(meter.resolve_response(None, upstream_status=200))

    assert _row(fx)["state"] == "VOIDED"
    assert fx.balance().settled_micro_usd == 0


# --------------------------------------------------------------------- body classification


def test_explicit_error_is_an_error_object_at_the_top_or_in_a_choice():
    explicit_error = usage.explicit_error
    assert explicit_error(TOP_LEVEL_ERROR) == TOP_LEVEL_ERROR["error"]
    assert explicit_error(CHOICE_ERROR) == CHOICE_ERROR["choices"][0]["error"]
    for body in (None, "x", [], OK_BODY, {"error": None}, {"error": "boom"}, {"choices": [{"finish_reason": "error"}]}):
        assert explicit_error(body) is None, body


def test_failed_without_output_needs_the_error_and_no_generated_output():
    assert usage.failed_without_output(TOP_LEVEL_ERROR)
    assert usage.failed_without_output({"type": "error", "error": {"type": "GoUsageLimitError"}})
    assert usage.failed_without_output({"choices": [{"message": {"role": "assistant", "content": ""}, "error": {}}]})
    assert not usage.failed_without_output(CHOICE_ERROR)  # "partial output"
    assert not usage.failed_without_output({"choices": [{"message": {"tool_calls": [{}]}, "error": {}}]})
    assert not usage.failed_without_output(OK_BODY)
    # Review L8: any usage the provider reports means it billed something.
    assert not usage.failed_without_output({**TOP_LEVEL_ERROR, "usage": {"cost": 0.0004}})
    assert not usage.failed_without_output({**TOP_LEVEL_ERROR, "usage": {"cost": "0.0004"}})
    assert not usage.failed_without_output({**TOP_LEVEL_ERROR, "usage": {"input_tokens": 3}})
    assert not usage.failed_without_output({**TOP_LEVEL_ERROR, "usage": {"total_tokens": 3}})
    assert usage.failed_without_output({**TOP_LEVEL_ERROR, "usage": {"prompt_tokens": 0, "cost": 0}})
    assert usage.failed_without_output({**TOP_LEVEL_ERROR, "usage": {"is_byok": True}})
    assert not usage.failed_without_output(None)


def test_a_stream_failed_without_output_only_when_every_chunk_is_silent_and_one_is_an_error():
    stream_failed_without_output = usage.stream_failed_without_output

    def sse(*chunks):
        return _sse(*chunks).decode()

    assert stream_failed_without_output(sse(TOP_LEVEL_ERROR))
    assert stream_failed_without_output(sse(ROLE_ONLY_CHUNK, TOP_LEVEL_ERROR))
    assert stream_failed_without_output(": OPENROUTER PROCESSING\n\n" + sse(TOP_LEVEL_ERROR))
    assert stream_failed_without_output(sse({"choices": [{"index": 0, "delta": {}, "error": {"code": 502}}]}))
    assert not stream_failed_without_output("")
    assert not stream_failed_without_output(sse(ROLE_ONLY_CHUNK))  # no error: outcome unknown
    assert not stream_failed_without_output(sse(CONTENT_CHUNK, TOP_LEVEL_ERROR))
    tool_call = {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "x"}}]}}]}
    assert not stream_failed_without_output(sse(tool_call, TOP_LEVEL_ERROR))
    reasoning = {"choices": [{"index": 0, "delta": {"reasoning": "thinking"}}]}
    assert not stream_failed_without_output(sse(reasoning, TOP_LEVEL_ERROR))
    # A shape this rule does not know (a Responses API event) is never judged silent.
    assert not stream_failed_without_output(sse({"type": "response.output_text.delta", "delta": "hi"}, TOP_LEVEL_ERROR))
    assert not stream_failed_without_output("data: not json\n\n" + sse(TOP_LEVEL_ERROR))
    # Review L8: a usage chunk the ledger cannot price still says the provider billed.
    assert not stream_failed_without_output(sse(TOP_LEVEL_ERROR, {"choices": [], "usage": {"cost": 0.0004}}))
