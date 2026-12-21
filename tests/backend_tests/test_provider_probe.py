"""The production probe (issue 07, P1/P2) without a database or a network.

The rows and the HTTP transport are injected: ``FakeProvider`` answers like an
OpenAI-compatible provider (OpenRouter's ``/key`` included) and records what it
was asked. Every key here is fake; the tests also prove none of them leaves the
probe.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import pytest

from agents import provider_probe as probe
from agents.provider_probe import HttpRequest, HttpResponse, Options, TransportError

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
BUILD = "0123456789abcdef0123456789abcdef01234567"
PLUGIN = "89abcdef0123456789abcdef0123456789abcdef"
KEY = "sk-or-v1-fake0000probe0000key0000never0000real"
OTHER_KEY = "fake-opencode-key-0000-never-real-0000"
DB_PASSWORD = "fake-db-password-never-real"
MODEL = "vendor/model-a:free"
CONNECTION = "11111111-1111-1111-1111-111111111111"
OPENCODE = "22222222-2222-2222-2222-222222222222"
ENV = {"OPENROUTER_PROBE_KEY": KEY, "OPENCODE_PROBE_KEY": OTHER_KEY, "CODE4ME_BUILD_SHA": BUILD,
       "DB_PASSWORD": DB_PASSWORD}


def body(value: Any) -> bytes:
    return value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")


def answer(model: str = MODEL) -> Dict[str, Any]:
    return {"id": "gen-1", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10}}


def provider_error(status: int, message: str, error_type: str) -> HttpResponse:
    return HttpResponse(status, {"content-type": "application/json"},
                        body({"error": {"code": status, "message": message, "metadata": {"error_type": error_type}}}))


class FakeProvider:
    """``(method, path suffix) -> HttpResponse | TransportError | callable``; records every request."""

    def __init__(self, *, models: Tuple[str, ...] = (MODEL, "vendor/other"), key: Optional[Dict[str, Any]] = None,
                 chat: Any = None, models_auth: bool = False) -> None:
        #: With ``models_auth``, ``GET /models`` refuses any bearer but the real keys (like OpenAI's);
        #: without it the list is public (like OpenRouter's).
        self.models_auth = models_auth
        self.requests: List[HttpRequest] = []
        self.routes: Dict[Tuple[str, str], Any] = {
            ("GET", "/models"): HttpResponse(200, {}, body({"object": "list", "data": [{"id": m} for m in models]})),
            ("GET", "/key"): HttpResponse(200, {}, body({"data": {
                "label": "sk-or-v1-fak...real", "usage": 1.5, "limit": 10, "limit_remaining": 8.5,
                "is_free_tier": False, "rate_limit": {"requests": 20, "interval": "10s"}, **(key or {})}})),
            ("POST", "/chat/completions"): chat if chat is not None else HttpResponse(200, {}, body(answer())),
        }

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        path = urlsplit(request.url).path
        if self.models_auth and request.method == "GET" and path.endswith("/models") \
                and request.headers.get("Authorization") not in (f"Bearer {KEY}", f"Bearer {OTHER_KEY}"):
            return HttpResponse(401, {}, body({"error": {"message": "Incorrect API key provided",
                                                         "type": "invalid_request_error", "code": "invalid_api_key"}}))
        route = next((value for (method, suffix), value in self.routes.items()
                      if method == request.method and path.endswith(suffix)), None)
        if route is None:
            return HttpResponse(404, {}, body({"error": {"message": "not found"}}))
        if callable(route) and not isinstance(route, HttpResponse):
            route = route(request)
        if isinstance(route, TransportError):
            raise route
        return route

    def paths(self) -> List[str]:
        return [f"{request.method} {urlsplit(request.url).path}" for request in self.requests]


def connection_record(connection_id: str = CONNECTION, *, label: str = "openrouter-free",
                      base_url: str = "https://openrouter.ai/api/v1", secret_ref: str = "OPENROUTER_PROBE_KEY",
                      models: Tuple[str, ...] = (MODEL,), active: bool = True) -> Dict[str, Any]:
    return {"connection_id": connection_id, "label": label, "base_url": base_url, "secret_ref": secret_ref,
            "models_json": json.dumps(list(models)), "is_active": active}


def arm_record(*, model: str = MODEL, connection_id: Optional[str] = CONNECTION, framework: str = "code4me2-agent",
               live_connection_id: Optional[str] = None, study: str = "study-1", profile: str = "profile-1",
               as_text: bool = False) -> Dict[str, Any]:
    snapshot = {"profile_id": profile, "model": model, "framework_version": framework, "connection_id": connection_id}
    return {"study_id": study, "profile_id": profile, "snapshot": json.dumps(snapshot) if as_text else snapshot,
            "live_connection_id": live_connection_id if live_connection_id is not None else connection_id}


def rows(arms=None, connections=None, prices=None) -> probe.Rows:
    """Rows as the database adapter builds them; every arm's model is priced unless ``prices`` says otherwise."""
    arms = [arm_record()] if arms is None else arms
    connections = [connection_record()] if connections is None else connections
    if prices is None:
        parsed = probe.rows_from_records(arms, [], [])
        prices = [{"connection_id": connection_id, "model": arm.model}
                  for arm in parsed.arms for connection_id in arm.connection_ids]
    return probe.rows_from_records(arms, connections, prices)


class Clock:
    def __init__(self, start: datetime = NOW) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


class MemoryState:
    """``save_state`` in memory, with what the transport had seen when each save happened."""

    def __init__(self, provider: Optional[FakeProvider] = None, calls=None) -> None:
        self.calls: Dict[str, Dict[str, Any]] = {key: dict(value) for key, value in (calls or {}).items()}
        self.saves: List[Tuple[Dict[str, Dict[str, Any]], int]] = []
        self.provider = provider

    def __call__(self, calls) -> None:
        self.calls = json.loads(json.dumps(calls))
        self.saves.append((self.calls, len(self.provider.requests) if self.provider else 0))


def run(provider: FakeProvider, probe_rows: Optional[probe.Rows] = None, *, options: Options = Options(),
        state: Optional[MemoryState] = None, environ=None, clock=None) -> Dict[str, Any]:
    return probe.run_probe(probe_rows or rows(), environ=ENV if environ is None else environ, transport=provider,
                           options=options, state=state.calls if state else None, save_state=state,
                           clock=clock or Clock(), secrets=[KEY, OTHER_KEY, DB_PASSWORD])


def model_result(document: Dict[str, Any], key: str, *, label: str = "openrouter-free", model: str = MODEL):
    entry = next(item for item in document["connections"] if item["label"] == label)
    return next(item for item in entry["models"] if item["model"] == model)[key]


def checks(document: Dict[str, Any]) -> Dict[str, str]:
    return document["legs"][0]["checks"]


def claims(document: Dict[str, Any]) -> Dict[str, str]:
    return {item["id"]: item["status"] for item in document["claims"]}


CALL = Options(allow_call=True)


# ---------------------------------------------------------------------------
# All healthy, and the record readiness reads
# ---------------------------------------------------------------------------


def test_all_healthy_passes_every_check_with_one_call():
    provider = FakeProvider()
    state = MemoryState(provider)
    document = run(provider, options=Options(allow_call=True, plugin_commit=PLUGIN), state=state)

    assert document["ok"] is True
    assert document["legs"][0]["status"] == "PASS"
    assert checks(document) == {name: "PASS" for name in probe.CHECK_IDS}
    assert set(claims(document).values()) == {"PROVEN"}
    assert provider.paths() == ["GET /api/v1/models", "GET /api/v1/key", "POST /api/v1/chat/completions"]
    assert document["model"] == {"mode": "production", "allow_call": True, "one_token_calls": 1}
    allowance = document["connections"][0]["allowance"]
    assert allowance == {"limit": 10, "limit_remaining": 8.5, "usage": 1.5, "is_free_tier": False,
                         "rate_limit": {"requests": 20, "interval": "10s"}}
    assert "label" not in allowance  # OpenRouter's key label is a masked key


def test_the_record_is_a_production_lane_record():
    document = run(FakeProvider(), options=Options(allow_call=True, plugin_commit=PLUGIN), state=MemoryState())
    assert (document["schema"], document["lane"], document["origin"]) == ("code4me-e2e-lane/1", "production",
                                                                          "production")
    assert document["deployed"] == {"code4me2-server": BUILD, "code4me2": PLUGIN}
    assert "tree" not in document
    assert document["finished_at"] == NOW.isoformat() and document["run_id"] == "probe-20261219T120000Z"
    leg = document["legs"][0]
    assert set(leg) == {"id", "status", "reason", "seconds", "report", "checks"}
    assert leg["id"] == "probe" and list(leg["checks"]) == list(probe.CHECK_IDS)
    assert [item["id"] for item in document["claims"]] == [
        "production.probe", "production.key_valid", "production.model_listed", "production.quota_headroom",
        "production.one_token_call"]


def test_the_claims_match_the_e2e_catalogue(monkeypatch):
    # src/ never imports e2e/; this test pins that the two copies of the claim ids agree.
    spec = importlib.util.spec_from_file_location("_e2e_claims", REPO / "e2e" / "code4me_e2e" / "claims.py")
    catalogue = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, catalogue)  # its dataclasses resolve annotations through it
    spec.loader.exec_module(catalogue)
    production = {claim.id: tuple(claim.checks) for claim in catalogue.CLAIMS if claim.leg == "probe"}
    assert production == dict(probe.CLAIMS)
    assert {check for needed in production.values() for check in needed} <= set(probe.CHECK_IDS)


def test_requests_carry_the_key_the_relay_user_agent_and_a_20_second_timeout():
    provider = FakeProvider()
    run(provider, options=CALL, state=MemoryState())
    for request in provider.requests:
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        assert request.headers["User-Agent"] == "code4me-research/1.0"
        assert request.timeout == 20.0
    sent = json.loads(provider.requests[-1].body)
    assert sent == {"model": MODEL, "messages": [{"role": "user", "content": probe.PROBE_PROMPT}], "max_tokens": 1,
                    "stream": False}


def test_without_allow_call_nothing_is_called_and_the_call_check_is_not_attempted():
    provider = FakeProvider()
    document = run(provider)
    assert provider.paths() == ["GET /api/v1/models", "GET /api/v1/key"]
    assert checks(document)["one_token_call"] == "NOT_ATTEMPTED"
    assert claims(document)["production.one_token_call"] == "NOT_RUN"
    assert document["legs"][0]["status"] == "PASS" and document["ok"] is True
    assert "one_token_call not attempted" in document["legs"][0]["reason"]


# ---------------------------------------------------------------------------
# The failures the free checks must catch
# ---------------------------------------------------------------------------


def test_a_delisted_model_fails_model_listed():
    provider = FakeProvider(models=("vendor/other",))
    document = run(provider)
    result = model_result(document, "listed")
    assert (result["status"], result["code"]) == ("FAIL", "model_not_listed")
    assert MODEL in result["detail"]
    assert checks(document)["model_listed"] == "FAIL" and checks(document)["key_valid"] == "PASS"
    assert claims(document)["production.model_listed"] == "FAILED"
    assert claims(document)["production.probe"] == "FAILED"
    assert document["ok"] is False and "model_listed FAIL" in document["legs"][0]["reason"]


def test_a_missing_key_fails_before_any_request():
    provider = FakeProvider()
    document = run(provider, environ={"CODE4ME_BUILD_SHA": BUILD})
    key = document["connections"][0]["key_valid"]
    assert (key["status"], key["code"]) == ("FAIL", "secret_missing")
    assert "$OPENROUTER_PROBE_KEY" in key["detail"]
    assert provider.requests == []
    assert model_result(document, "listed")["status"] == "NOT_ATTEMPTED"
    assert checks(document)["key_valid"] == "FAIL" and document["ok"] is False


@pytest.mark.parametrize("route", ["/models", "/key"])
def test_a_refused_key_fails_key_valid(route):
    provider = FakeProvider()
    provider.routes[("GET", route)] = provider_error(401, "User not found.", "authentication")
    document = run(provider, options=CALL, state=MemoryState(provider))
    key = document["connections"][0]["key_valid"]
    assert (key["status"], key["http_status"], key["code"]) == ("FAIL", 401, "authentication")
    assert checks(document)["key_valid"] == "FAIL"
    assert "POST /api/v1/chat/completions" not in provider.paths()  # no call with a refused key
    assert model_result(document, "answers")["status"] == "NOT_ATTEMPTED"


def test_a_refused_key_on_another_host_fails_through_models():
    provider = FakeProvider()
    provider.routes[("GET", "/models")] = HttpResponse(401, {}, body(
        {"error": {"message": f"Incorrect API key provided: {OTHER_KEY[:6]}***", "type": "invalid_request_error",
                   "code": "invalid_api_key"}}))
    probe_rows = rows([arm_record(connection_id=OPENCODE)], [connection_record(
        OPENCODE, label="opencode-go", base_url="https://opencode.ai/zen/go/v1", secret_ref="OPENCODE_PROBE_KEY")])
    document = run(provider, probe_rows)
    key = document["connections"][0]["key_valid"]
    assert (key["status"], key["http_status"], key["code"]) == ("FAIL", 401, "invalid_api_key")


def test_zero_allowance_fails_and_a_low_one_warns():
    exhausted = run(FakeProvider(key={"limit_remaining": 0}))
    result = model_result(exhausted, "allowance")
    assert (result["status"], result["code"]) == ("FAIL", "allowance_exhausted")
    assert checks(exhausted)["quota_headroom"] == "FAIL" and exhausted["ok"] is False
    assert claims(exhausted)["production.quota_headroom"] == "FAILED"

    low = run(FakeProvider(key={"limit_remaining": 0.5}), options=Options(min_remaining=1.0))
    result = model_result(low, "allowance")
    assert (result["status"], result["code"]) == ("WARN", "allowance_low")
    assert checks(low)["quota_headroom"] == "PASS" and low["ok"] is True  # a warning, not a failure
    assert any("allowance_low" in text or "below --min-remaining" in text for text in low["warnings"])

    unlimited = run(FakeProvider(key={"limit": None, "limit_remaining": None, "is_free_tier": True}))
    assert model_result(unlimited, "allowance")["status"] == "PASS"
    assert unlimited["connections"][0]["allowance"]["is_free_tier"] is True


def test_rate_limited_models_fails_listing_and_the_key_check_on_a_host_without_key_endpoint():
    provider = FakeProvider()
    provider.routes[("GET", "/models")] = provider_error(429, "Rate limit exceeded", "rate_limit_exceeded")
    probe_rows = rows([arm_record(connection_id=OPENCODE)], [connection_record(
        OPENCODE, label="opencode-go", base_url="https://opencode.ai/zen/go/v1", secret_ref="OPENCODE_PROBE_KEY")])
    document = run(provider, probe_rows)
    key = document["connections"][0]["key_valid"]
    listed = model_result(document, "listed", label="opencode-go")
    assert (key["status"], key["http_status"], key["code"]) == ("FAIL", 429, "rate_limit_exceeded")
    assert (listed["status"], listed["http_status"]) == ("FAIL", 429)
    assert document["ok"] is False


def test_rate_limited_models_on_openrouter_fails_listing_but_the_key_check_reads_key():
    provider = FakeProvider()
    provider.routes[("GET", "/models")] = provider_error(429, "Rate limit exceeded", "rate_limit_exceeded")
    document = run(provider)
    assert document["connections"][0]["key_valid"]["status"] == "PASS"
    assert (model_result(document, "listed")["status"], checks(document)["model_listed"]) == ("FAIL", "FAIL")


def test_models_that_cannot_be_reached_fail_with_the_transport_kind():
    provider = FakeProvider()
    provider.routes[("GET", "/models")] = TransportError("timeout", "no answer within 20 s (ReadTimeout)")
    document = run(provider)
    listed = model_result(document, "listed")
    assert (listed["status"], listed["code"]) == ("FAIL", "timeout")


def test_a_model_the_connection_does_not_allow_fails_and_is_never_called():
    provider = FakeProvider()
    probe_rows = rows([arm_record(model="vendor/other")])
    document = run(provider, probe_rows, options=CALL, state=MemoryState(provider))
    listed = model_result(document, "listed", model="vendor/other")
    assert (listed["status"], listed["code"]) == ("FAIL", "model_not_allowed")
    assert model_result(document, "answers", model="vendor/other")["status"] == "NOT_ATTEMPTED"
    assert "POST /api/v1/chat/completions" not in provider.paths()


def test_a_missing_price_fails_model_priced():
    document = run(FakeProvider(), rows(prices=[]))
    priced = model_result(document, "priced")
    assert (priced["status"], priced["code"]) == ("FAIL", "price_missing")
    assert checks(document)["model_priced"] == "FAIL"
    assert claims(document)["production.probe"] == "FAILED"


def test_an_inactive_or_missing_connection_a_live_arm_uses_fails():
    inactive = run(FakeProvider(), rows(connections=[connection_record(active=False)]))
    assert inactive["connections"][0]["key_valid"]["code"] == "connection_inactive"
    assert inactive["ok"] is False
    provider = FakeProvider()
    missing = run(provider, rows(connections=[]))
    assert missing["connections"][0]["key_valid"]["code"] == "connection_missing"
    assert missing["ok"] is False and provider.requests == []


# ---------------------------------------------------------------------------
# The one-token call
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status,error_type", [(402, "payment_required"), (403, "content_policy_violation"),
                                               (404, "not_found"), (429, "rate_limit_exceeded")])
def test_a_refused_one_token_call_fails_with_its_status_and_code(status, error_type):
    provider = FakeProvider(chat=provider_error(status, "refused " + "x" * 600, error_type))
    state = MemoryState(provider)
    document = run(provider, options=CALL, state=state)
    result = model_result(document, "answers")
    assert (result["status"], result["http_status"], result["code"]) == ("FAIL", status, error_type)
    assert "x" * 200 not in result["detail"]  # never the body's free text beyond 200 characters
    assert checks(document)["one_token_call"] == "FAIL" and document["ok"] is False
    assert claims(document)["production.one_token_call"] == "FAILED"
    assert state.calls[f"{CONNECTION}|{MODEL}"]["status"] == "FAIL"


def test_a_one_token_call_that_times_out_fails():
    provider = FakeProvider(chat=TransportError("timeout", "no answer within 20 s (ReadTimeout)"))
    result = model_result(run(provider, options=CALL, state=MemoryState(provider)), "answers")
    assert (result["status"], result["code"]) == ("FAIL", "timeout")


@pytest.mark.parametrize("payload,code", [
    ({"error": {"code": 502, "message": "Provider returned error", "metadata": {"error_type": "provider_unavailable"}}},
     "provider_unavailable"),
    ({"choices": [{"index": 0, "message": {"role": "assistant", "content": ""}, "finish_reason": "error",
                   "error": {"code": 502, "message": "upstream died"}}]}, "502"),
    ({"choices": []}, "no_choice"),
    (b"<html>502</html>", "invalid_json"),
])
def test_a_2xx_without_a_usable_choice_fails(payload, code):
    provider = FakeProvider(chat=HttpResponse(200, {}, body(payload)))
    result = model_result(run(provider, options=CALL, state=MemoryState(provider)), "answers")
    assert (result["status"], result["code"]) == ("FAIL", code)


def test_the_call_is_recorded_before_it_is_sent():
    provider = FakeProvider()
    state = MemoryState(provider)
    run(provider, options=CALL, state=state)
    (first, seen_before), (second, _) = state.saves
    key = f"{CONNECTION}|{MODEL}"
    assert first[key]["status"] == "PENDING" and seen_before == 2  # /models and /key only: the POST came after
    assert second[key]["status"] == "PASS" and second[key]["called_at"] == NOW.isoformat()


def test_the_12_hour_rule_makes_no_second_call_and_says_so():
    provider = FakeProvider()
    state = MemoryState(provider)
    clock = Clock()
    run(provider, options=CALL, state=state, clock=clock)
    clock.now = NOW + timedelta(hours=11, minutes=59)
    again = run(provider, options=CALL, state=state, clock=clock)
    assert provider.paths().count("POST /api/v1/chat/completions") == 1
    result = model_result(again, "answers")
    assert (result["status"], result["code"]) == ("NOT_ATTEMPTED", "within_12_hours")
    assert "12 h" in result["detail"] and NOW.isoformat() in result["detail"]
    assert again["model"]["one_token_calls"] == 0
    assert checks(again)["one_token_call"] == "NOT_ATTEMPTED"  # never a pass from memory

    clock.now = NOW + timedelta(hours=12)
    third = run(provider, options=CALL, state=state, clock=clock)
    assert provider.paths().count("POST /api/v1/chat/completions") == 2
    assert model_result(third, "answers")["status"] == "PASS"


def test_a_remembered_failure_stays_a_failure_without_a_new_call():
    key = f"{CONNECTION}|{MODEL}"
    provider = FakeProvider()
    failed = MemoryState(provider, {key: {"called_at": (NOW - timedelta(hours=1)).isoformat(), "status": "FAIL",
                                          "http_status": 402, "code": "payment_required", "detail": "no credits"}})
    result = model_result(run(provider, options=CALL, state=failed), "answers")
    assert (result["status"], result["http_status"], result["code"]) == ("FAIL", 402, "payment_required")
    assert "remembered" in result["detail"]
    pending = MemoryState(provider, {key: {"called_at": (NOW - timedelta(hours=1)).isoformat(), "status": "PENDING"}})
    result = model_result(run(provider, options=CALL, state=pending), "answers")
    assert (result["status"], result["code"]) == ("FAIL", "result_unknown")
    assert "POST /api/v1/chat/completions" not in provider.paths()


def test_run_probe_refuses_allow_call_without_a_state_store():
    with pytest.raises(ValueError):
        probe.run_probe(rows(), environ=ENV, transport=FakeProvider(), options=CALL)


# ---------------------------------------------------------------------------
# Hosts, selection and rows
# ---------------------------------------------------------------------------


def opencode_rows() -> probe.Rows:
    return rows([arm_record(connection_id=OPENCODE)], [connection_record(
        OPENCODE, label="opencode-go", base_url="https://opencode.ai/zen/go/v1", secret_ref="OPENCODE_PROBE_KEY")])


def test_a_host_that_is_not_openrouter_gets_no_key_request():
    provider = FakeProvider()
    document = run(provider, opencode_rows(), options=CALL, state=MemoryState(provider))
    # /models with the key, the invalid-key control (public here, so the call decides the key), the call.
    assert provider.paths() == ["GET /zen/go/v1/models", "GET /zen/go/v1/models", "POST /zen/go/v1/chat/completions"]
    assert document["connections"][0]["openrouter"] is False
    assert all(request.headers.get("x-opencode-session", "").startswith("c4m-") for request in provider.requests)
    assert model_result(document, "allowance", label="opencode-go")["detail"] == "a one-token call succeeded in this run"
    without_call = run(FakeProvider(models_auth=True), opencode_rows())
    assert model_result(without_call, "allowance", label="opencode-go")["status"] == "NOT_ATTEMPTED"


# -- B5: on a host that is not OpenRouter a 200 from /models proves the key only against a negative control


def test_models_that_refuses_an_invalid_key_proves_the_key_without_a_call():
    provider = FakeProvider(models_auth=True)
    document = run(provider, opencode_rows())
    key = document["connections"][0]["key_valid"]
    assert key["status"] == "PASS" and "refused an invalid one (HTTP 401)" in key["detail"]
    assert provider.paths() == ["GET /zen/go/v1/models", "GET /zen/go/v1/models"]  # no model call
    real, control = provider.requests
    assert real.headers["Authorization"] == f"Bearer {OTHER_KEY}"
    assert control.headers["Authorization"] == f"Bearer {probe.INVALID_KEY}"
    assert not any(OTHER_KEY in value or KEY in value for value in control.headers.values())
    assert document["connections"][0]["requests"] == [
        {"request": "GET /models", "http_status": 200},
        {"request": "GET /models (invalid-key control)", "http_status": 401}]
    assert checks(document)["key_valid"] == "PASS" and document["ok"] is True


def test_a_public_models_list_does_not_prove_the_key_without_a_call():
    provider = FakeProvider()  # /models accepts the invalid key too
    document = run(provider, opencode_rows())
    key = document["connections"][0]["key_valid"]
    assert (key["status"], key["code"]) == ("NOT_ATTEMPTED", "key_unproven")
    assert "public" in key["detail"] and "--allow-call" in key["detail"]
    assert "POST /zen/go/v1/chat/completions" not in provider.paths()
    assert checks(document)["key_valid"] == "NOT_ATTEMPTED"
    assert document["legs"][0]["status"] == "NOT_ATTEMPTED" and document["ok"] is False  # never a pass
    assert claims(document)["production.key_valid"] == "NOT_RUN"
    assert claims(document)["production.probe"] == "NOT_RUN"
    code, out, _ = cli(["--json"], reader=lambda environ, now: opencode_rows())
    assert code == 1 and json.loads(out)["legs"][0]["reason"].startswith("not proven: ")


def test_a_public_models_list_lets_the_one_token_call_decide_the_key():
    passed = run(FakeProvider(), opencode_rows(), options=CALL, state=MemoryState())
    key = passed["connections"][0]["key_valid"]
    assert key["status"] == "PASS" and "one-token call accepted the key" in key["detail"]
    assert passed["ok"] is True

    refused = FakeProvider(chat=HttpResponse(401, {}, body({"error": {"message": "Invalid API key",
                                                                    "type": "AuthError"}})))
    key = run(refused, opencode_rows(), options=CALL, state=MemoryState(refused))["connections"][0]["key_valid"]
    assert (key["status"], key["http_status"], key["code"]) == ("FAIL", 401, "AuthError")


def test_a_dead_subscription_behind_a_public_models_list_fails_and_never_looks_valid():
    # The 2026-12-11 failure: the listing still answers, the subscription's calls are refused.
    dead = FakeProvider(chat=HttpResponse(429, {}, body({"type": "error", "error": {
        "type": "GoUsageLimitError", "message": "Go usage limit exceeded"}})))
    document = run(dead, opencode_rows(), options=CALL, state=MemoryState(dead))
    assert document["connections"][0]["key_valid"]["status"] == "NOT_ATTEMPTED"
    answers = model_result(document, "answers", label="opencode-go")
    assert (answers["status"], answers["http_status"], answers["code"]) == ("FAIL", 429, "GoUsageLimitError")
    assert checks(document)["one_token_call"] == "FAIL" and document["ok"] is False


def test_an_inconclusive_control_leaves_the_key_to_the_call():
    provider = FakeProvider()
    original = provider.routes[("GET", "/models")]

    def models(request):
        if request.headers["Authorization"] == f"Bearer {probe.INVALID_KEY}":
            return TransportError("timeout", "no answer within 20 s (ReadTimeout)")
        return original

    provider.routes[("GET", "/models")] = models
    document = run(provider, opencode_rows())
    key = document["connections"][0]["key_valid"]
    assert (key["status"], key["code"]) == ("NOT_ATTEMPTED", "key_unproven") and "inconclusive" in key["detail"]
    assert document["connections"][0]["requests"][1] == {"request": "GET /models (invalid-key control)",
                                                         "error": "timeout"}


def test_openrouter_needs_no_control_because_key_is_authenticated():
    provider = FakeProvider()
    run(provider)
    assert all(request.headers["Authorization"] == f"Bearer {KEY}" for request in provider.requests)


# -- B2: scope


def test_the_record_names_its_scope():
    assert run(FakeProvider())["scope"] == {"connection_labels": None}
    scoped = run(FakeProvider(), options=Options(connections=("openrouter-free", "a-second", "openrouter-free")))
    assert scoped["scope"] == {"connection_labels": ["a-second", "openrouter-free"]}
    code, out, _ = cli(["--json", "--connection", "openrouter-free"])
    assert code == 0 and json.loads(out)["scope"] == {"connection_labels": ["openrouter-free"]}

    def broken(environ, now):
        raise RuntimeError("down")

    blocked = json.loads(cli(["--json", "--connection", "x"], reader=broken)[1])
    assert blocked["scope"] == {"connection_labels": ["x"]}


# -- B1: an unpriced model never proves production.model_listed


def test_a_listed_but_unpriced_model_does_not_prove_model_listed():
    document = run(FakeProvider(), rows(prices=[]))
    assert (model_result(document, "listed")["status"], model_result(document, "priced")["status"]) == ("PASS",
                                                                                                        "FAIL")
    stored = next(item for item in document["claims"] if item["id"] == "production.model_listed")
    assert stored["status"] == "FAILED"
    assert stored["checks"] == {"model_listed": "PASS", "model_priced": "FAIL"}


def test_an_openrouter_compatible_double_is_named_with_openrouter_host():
    provider = FakeProvider()
    probe_rows = rows(connections=[connection_record(base_url="http://host.docker.internal:29199/v1")])
    run(provider, probe_rows)
    assert provider.paths() == ["GET /v1/models", "GET /v1/models"]  # the second is the invalid-key control
    provider = FakeProvider()
    run(provider, probe_rows, options=Options(openrouter_hosts=("host.docker.internal",)))
    assert provider.paths() == ["GET /v1/models", "GET /v1/key"]


def test_arms_of_live_studies_select_the_targets():
    probe_rows = rows(
        [arm_record(as_text=True), arm_record(study="study-2", profile="profile-2"),
         arm_record(framework="codex", profile="profile-codex"),
         arm_record(framework="goose", live_connection_id=OPENCODE, profile="profile-goose")],
        [connection_record(), connection_record(OPENCODE, label="opencode-go", base_url="https://opencode.ai/zen/go/v1",
                                                secret_ref="OPENCODE_PROBE_KEY", models=(MODEL,))],
        [{"connection_id": CONNECTION, "model": MODEL}, {"connection_id": OPENCODE, "model": MODEL}])
    document = run(FakeProvider(), probe_rows)
    assert [entry["label"] for entry in document["connections"]] == ["opencode-go", "openrouter-free"]
    openrouter = document["connections"][1]["models"][0]
    assert openrouter["studies"] == ["study-1", "study-2"]
    assert openrouter["profiles"] == ["profile-1", "profile-2", "profile-goose"]
    assert document["connections"][0]["models"][0]["profiles"] == ["profile-goose"]  # the live row's connection
    assert document["not_probed"] == [{"study_id": "study-1", "profile_id": "profile-codex",
                                       "framework_version": "codex",
                                       "why": "this runtime uses no provider connection (not metered)"}]


def test_connection_selects_by_label_and_nothing_probed_is_not_a_pass():
    provider = FakeProvider()
    selected = run(provider, options=Options(connections=("openrouter-free",)))
    assert [entry["label"] for entry in selected["connections"]] == ["openrouter-free"]
    none = run(FakeProvider(), options=Options(connections=("no-such-label",)))
    assert none["legs"][0]["status"] == "NOT_ATTEMPTED" and none["ok"] is False
    assert "nothing probed" in none["legs"][0]["reason"]
    assert set(claims(none).values()) == {"NOT_RUN"}
    empty = run(FakeProvider(), rows(arms=[]))
    assert empty["ok"] is False and set(checks(empty).values()) == {"NOT_ATTEMPTED"}


def test_an_unset_or_malformed_build_sha_is_null_and_warned():
    for build in (None, "main", BUILD[:12]):
        environ = {"OPENROUTER_PROBE_KEY": KEY, **({"CODE4ME_BUILD_SHA": build} if build else {})}
        document = run(FakeProvider(), environ=environ)
        assert document["deployed"] == {"code4me2-server": None, "code4me2": None}
        assert any("CODE4ME_BUILD_SHA" in text for text in document["warnings"])
    upper = run(FakeProvider(), environ={**ENV, "CODE4ME_BUILD_SHA": BUILD.upper()})
    assert upper["deployed"]["code4me2-server"] == BUILD and not upper["warnings"]


def test_base_urls_are_printed_without_user_info_or_query():
    assert probe.safe_url("https://user:pw@api.example.com:8443/v1?key=abc#x") == "https://api.example.com:8443/v1"
    assert probe.is_openrouter("https://openrouter.ai/api/v1")
    assert probe.is_openrouter("https://eu.openrouter.ai/api/v1")
    assert not probe.is_openrouter("https://openrouter.ai.example.com/v1")


# ---------------------------------------------------------------------------
# The database adapter: SELECT only, read-only transaction
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, rows_: List[Dict[str, Any]]) -> None:
        self.rows = rows_

    def mappings(self):
        return iter(self.rows)


class _Connection:
    def __init__(self, log: List[str], answers: Dict[str, List[Dict[str, Any]]]) -> None:
        self.log, self.answers = log, answers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append("close")
        return False

    def execute(self, statement, parameters=None):
        sql = " ".join(str(statement).split())
        self.log.append(sql)
        for marker, answer_rows in self.answers.items():
            if marker in sql:
                return _Result(answer_rows)
        return _Result([])

    def rollback(self):
        self.log.append("rollback")


class _Engine:
    def __init__(self, log, answers):
        self.log, self.answers = log, answers

    def connect(self):
        return _Connection(self.log, self.answers)

    def dispose(self):
        self.log.append("dispose")


def test_read_rows_reads_in_a_read_only_transaction_with_selects_only():
    log: List[str] = []
    created: Dict[str, Any] = {}

    def factory(url, **kwargs):
        created.update(url=url, **kwargs)
        return _Engine(log, {"FROM public.study ": [arm_record()],
                             "FROM public.provider_connection": [connection_record()],
                             "FROM public.provider_model_price": [{"connection_id": CONNECTION, "model": MODEL}]})

    environ = {"DB_HOST": "db", "DB_PORT": "5432", "DB_NAME": "code4me", "DB_USER": "probe", "DB_PASSWORD": DB_PASSWORD}
    probe_rows = probe.read_rows(environ, NOW, engine_factory=factory)
    assert created["connect_args"]["options"] == "-c default_transaction_read_only=on"
    assert DB_PASSWORD not in str(created["url"])  # SQLAlchemy masks it in text
    statements = [entry for entry in log if entry not in ("rollback", "close", "dispose")]
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert all(sql.startswith("SELECT ") for sql in statements[1:]) and len(statements) == 4
    for sql in statements[1:]:
        assert not any(word in sql.upper().split() for word in ("INSERT", "UPDATE", "DELETE", "ALTER", "CREATE",
                                                                 "DROP", "TRUNCATE", "GRANT"))
    assert log[-3:] == ["rollback", "close", "dispose"]
    assert probe_rows.arms[0].model == MODEL and probe_rows.prices == frozenset({(CONNECTION, MODEL)})


def test_read_rows_needs_the_backend_database_settings():
    with pytest.raises(RuntimeError, match="DB_HOST"):
        probe.read_rows({}, NOW, engine_factory=lambda *a, **k: None)


# ---------------------------------------------------------------------------
# The CLI, the state file and the secrets
# ---------------------------------------------------------------------------


def cli(argv, *, provider: Optional[FakeProvider] = None, reader: Optional[Callable] = None, environ=None,
        clock=None) -> Tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    code = probe.main(argv, environ=ENV if environ is None else environ, transport=provider or FakeProvider(),
                      rows_reader=reader or (lambda environ, now: rows()), clock=clock or Clock(),
                      stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


def test_allow_call_without_a_state_file_is_refused_before_anything_is_read_or_sent():
    provider = FakeProvider()
    read: List[bool] = []
    code, out, err = cli(["--json", "--allow-call"], provider=provider,
                         reader=lambda environ, now: read.append(True) or rows())
    assert code == 2 and provider.requests == [] and read == []
    refusal = json.loads(out)
    assert refusal["refused"] is True and refusal["reason"] == "allow_call_needs_state_file"
    code, _, err = cli(["--allow-call"], provider=provider)
    assert code == 2 and "--state-file" in err


def test_the_cli_exit_code_follows_the_record(tmp_path):
    state_file = tmp_path / "probe-state.json"
    code, out, _ = cli(["--json", "--allow-call", "--state-file", str(state_file)])
    assert code == 0 and json.loads(out)["ok"] is True
    code, out, _ = cli(["--json"], provider=FakeProvider(models=("vendor/other",)))
    assert code == 1 and json.loads(out)["legs"][0]["checks"]["model_listed"] == "FAIL"
    code, out, _ = cli([])
    assert code == 0 and out.startswith("production probe: PASS")


def test_the_state_file_holds_the_call_and_a_second_run_reads_it(tmp_path):
    state_file = tmp_path / "state" / "probe-state.json"
    provider = FakeProvider()
    clock = Clock()
    assert cli(["--json", "--allow-call", "--state-file", str(state_file)], provider=provider, clock=clock)[0] == 0
    saved = json.loads(state_file.read_text())
    assert saved["schema"] == "code4me-provider-probe-state/1"
    assert saved["calls"][f"{CONNECTION}|{MODEL}"]["status"] == "PASS"
    assert oct(state_file.stat().st_mode & 0o777) == "0o600"
    clock.now = NOW + timedelta(hours=1)
    code, out, _ = cli(["--json", "--allow-call", "--state-file", str(state_file)], provider=provider, clock=clock)
    assert code == 0 and provider.paths().count("POST /api/v1/chat/completions") == 1
    assert json.loads(out)["legs"][0]["checks"]["one_token_call"] == "NOT_ATTEMPTED"


def test_an_unreadable_state_file_is_refused(tmp_path):
    state_file = tmp_path / "probe-state.json"
    state_file.write_text("{not json")
    provider = FakeProvider()
    code, out, _ = cli(["--json", "--allow-call", "--state-file", str(state_file)], provider=provider)
    assert code == 2 and json.loads(out)["reason"] == "state_file_unusable" and provider.requests == []


def test_a_held_state_file_is_refused(tmp_path):
    state_file = tmp_path / "probe-state.json"
    with probe.state_lock(state_file):
        code, out, _ = cli(["--json", "--allow-call", "--state-file", str(state_file)])
    assert code == 2 and "another probe" in json.loads(out)["detail"]


def test_an_unreadable_database_is_a_blocked_record(tmp_path):
    def broken(environ, now):
        raise RuntimeError(f"connection to server at db failed: password {DB_PASSWORD} rejected")

    code, out, err = cli(["--json"], reader=broken)
    document = json.loads(out)
    assert code == 1 and document["legs"][0]["status"] == "BLOCKED" and document["ok"] is False
    assert set(claims(document).values()) == {"BLOCKED"}
    assert "could not read the provider connections: RuntimeError" in document["legs"][0]["reason"]
    assert DB_PASSWORD not in out + err


def test_invalid_plugin_commit_and_min_remaining_are_refused():
    assert cli(["--plugin-commit", "main"])[0] == 2
    assert cli(["--min-remaining", "-1"])[0] == 2


def test_no_secret_reaches_stdout_stderr_or_the_state_file(tmp_path):
    echo = (f"Incorrect API key provided: {KEY}. Authorization: Bearer {KEY}; db {DB_PASSWORD}; "
            f"also sk-proj-abcdefghijklmnop")
    provider = FakeProvider(chat=HttpResponse(401, {}, body({"error": {"message": echo, "code": "invalid_api_key"}})))
    provider.routes[("GET", "/key")] = HttpResponse(200, {}, body({"data": {"label": KEY, "limit_remaining": 0.2,
                                                                            "limit": 1, "usage": 0.8}}))
    state_file = tmp_path / "probe-state.json"
    outputs = []
    for argv in (["--json", "--allow-call", "--state-file", str(state_file), "--min-remaining", "1"],
                 ["--allow-call", "--state-file", str(state_file)]):
        code, out, err = cli(argv, provider=provider)
        assert code == 1
        outputs.append(out + err)
    text = "\n".join(outputs) + state_file.read_text()
    for secret in (KEY, OTHER_KEY, DB_PASSWORD, "sk-proj-abcdefghijklmnop", KEY[:20]):
        assert secret not in text
    assert "Bearer [redacted]" in text or "[redacted]" in text
    assert "Authorization: Bearer sk" not in text
    for request in provider.requests:  # the key went only where it belongs: the Authorization header
        assert KEY not in request.url and (request.body is None or KEY.encode() not in request.body)
