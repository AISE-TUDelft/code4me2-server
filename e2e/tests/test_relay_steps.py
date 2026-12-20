"""The relay steps (issue 04) against an in-process stand-in for the backend relay.

The stand-in forwards to the real model double the way the relay does (policy
model, tool policy, a hold per call, the provider's status and body), with
switches for the relay behaviours the steps judge. What the real relay does is
pinned by the backend layer against the real stack, not here; these tests pin
the harness: its runtime play, its receipt counting, its table and its verdicts.
"""
from __future__ import annotations

import json
import math
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

from code4me_e2e import relay_steps, stack, steps
from code4me_e2e.config import AgentConfig, load_scenario
from code4me_e2e.http import HttpResponse
from code4me_e2e.steps import Ctx, StepFailure
from code4me_e2e.stub_provider import StubProvider
from doubles import fixtures, scenario
from doubles.model import MALFORMED_BODIES, ModelDouble

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PRICE = {"input_usd_per_million": "1", "output_usd_per_million": "4"}
HOLD = 1000
#: The real relay after study-hardening issue 20 and its review round (relay_steps.EXPECTATIONS): the pinned table
#: passes and only F1(b) reproduces (a failed 200 whose cost the relay cannot tell keeps its hold, by decision).
REAL = {"old_failures": False, "charge_unknown": True, "label_json": False, "old_header": False, "round1": False}
#: The relay before issue 20 (as the backend layer pinned it on 2026-12-19): every row issue 20 changed fails, and
#: so does each hard check that pins one of its fixes.
BEFORE = {"old_failures": True, "charge_unknown": True, "label_json": True, "old_header": True, "round1": False}
#: Issue 20's first round: every 200 carrying an error was voided and answered with its own status.
ROUND1 = dict(REAL, round1=True)
#: A relay that also voids a failed 200 of unknown cost: F1(b) no longer reproduces, which fails until the table and
#: the finding are updated (G2).
IDEAL = dict(REAL, charge_unknown=False)
#: The relay's own words for the provider failures it rewrites since issue 20 (src/agents/inference.py).
REWRITES = {401: (403, "provider_auth_failed"), 402: (402, "provider_credits_exhausted"),
            404: (403, "model_unavailable"), 429: (403, "provider_limit_reached")}


class FakeRelayBackend:
    """Just enough of the backend for the relay steps: connection, run, relay, budget and ledger."""

    def __init__(self, ctx: Ctx, *, old_failures: bool, charge_unknown: bool, label_json: bool,
                 old_header: bool, round1: bool) -> None:
        self.ctx = ctx
        self.old_failures, self.charge_unknown, self.round1 = old_failures, charge_unknown, round1
        self.label_json, self.old_header = label_json, old_header
        self.policy = {"model": ctx.scenario.agent.model, "tools": list(AgentConfig().tools)}
        self.enforce_policy = True
        self.calls_per_relay = 1
        self.tamper: Optional[Callable[[Dict[str, Any]], None]] = None
        self.status_override: Dict[int, int] = {}
        self.base_url: Optional[str] = None
        self.balance = {"limit": 25_000_000, "consumed": 0, "reserved": 0, "calls": 0}
        self.ledger: List[Dict[str, Any]] = []

    # -- routing ------------------------------------------------------------

    def client(self, role: str) -> "FakeClient":
        return FakeClient(self, role)

    def handle(self, method: str, path: str, payload: Any, bearer: Optional[str]) -> HttpResponse:
        stub = self.ctx.stub
        if path == "/api/research/provider-connections":
            return _json(200, {"connections": [{
                "connection_id": self.ctx.get("connection_id"), "is_active": True,
                "base_url": self.base_url or f"http://host.docker.internal:{stub.port}/v1",
                "secret_ref": self.ctx.scenario.stack.stub_secret_env,
                "model_prices": {self.policy["model"]: dict(PRICE)}}]})
        if path == "/api/acp/runs":
            return _json(201, {"run_id": payload["run_id"], "policy": dict(self.policy)})
        if path.endswith("/budget"):
            balance = self.balance
            return _json(200, {"metered": True, "balance": {
                "available_micro_usd": balance["limit"] - balance["consumed"] - balance["reserved"],
                "reserved_micro_usd": balance["reserved"], "consumed_micro_usd": balance["consumed"],
                "call_count": balance["calls"]}})
        if "/budget/ledger?limit=" in path:
            limit = int(path.rsplit("=", 1)[1])
            return _json(200, {"entries": list(reversed(self.ledger))[:limit]})
        if path == relay_steps.RELAY_PATH:
            assert bearer == self.ctx.get("acp_token")
            return self.relay(payload["request"])
        raise AssertionError(f"unexpected {method} {path}")

    # -- the relay ------------------------------------------------------------

    def relay(self, request: Dict[str, Any]) -> HttpResponse:
        request = dict(request, model=self.policy["model"])
        for tool in request.get("tools") or []:
            name = tool["function"]["name"]
            if self.enforce_policy and name not in self.policy["tools"]:
                return _json(403, {"detail": f"Tool {name!r} is not enabled by the managed run policy"})
        entry = {"state": "RESERVED", "hold_micro_usd": HOLD, "charged_micro_usd": 0, "prompt_tokens": None,
                 "completion_tokens": None, "resolution_reason": None, "upstream_status": None}
        available = self.balance["limit"] - self.balance["consumed"] - self.balance["reserved"]
        self.balance["reserved"] += HOLD
        self.balance["calls"] += 1
        self.ledger.append(entry)
        for _ in range(self.calls_per_relay):
            sent = urllib.request.Request(
                self.ctx.stub.base_url + "/v1/chat/completions", data=json.dumps(request).encode(), method="POST",
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {self.ctx.scenario.stack.stub_secret_value}"})
            try:
                with _OPENER.open(sent, timeout=10) as answer:
                    status, raw, headers = answer.status, answer.read(), dict(answer.headers.items())
            except urllib.error.HTTPError as error:
                status, raw, headers = error.code, error.read(), dict(error.headers.items())
            except urllib.error.URLError:
                self._resolve(entry, "VOIDED", 0, "transport:ConnectError", None)
                return _json(502, {"error": {"message": "The model provider could not be reached (ConnectError). "
                                             "Try again shortly.", "type": "upstream_unavailable", "code": 502}})
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        explicit = relay_steps.provider_error(raw) if status < 400 else None
        raw_usage = body.get("usage") if isinstance(body, dict) and isinstance(body.get("usage"), dict) else None
        usage = raw_usage if raw_usage and {"prompt_tokens", "completion_tokens"} <= set(raw_usage) else None
        free = explicit is not None and (self.round1 or _nothing_generated(body))
        partway = explicit is not None and not free and not self.old_failures
        if status >= 400:
            self._resolve(entry, "VOIDED", 0, "upstream_status", status)
        elif free and not self.old_failures and not (self.round1 and usage):
            self._resolve(entry, "VOIDED", 0, "upstream_error_body", status)
        elif usage:
            charge = relay_steps.charge_micro_usd(usage["prompt_tokens"], usage["completion_tokens"], PRICE)
            self._resolve(entry, "SETTLED", charge, "settled", status, usage)
        elif self.charge_unknown or explicit is not None and self.old_failures:
            self._resolve(entry, "FORFEITED", HOLD, "usage_missing", status)
        else:
            self._resolve(entry, "VOIDED", 0, "usage_missing", status)
        if body is not None and self.tamper is not None:
            self.tamper(body)
            raw = json.dumps(body).encode()
        provider_type = next((value for key, value in headers.items() if key.lower() == "content-type"), "")
        parsed = body is not None
        content_type = ("application/json" if parsed or self.label_json
                        else provider_type if provider_type and "json" not in provider_type.lower()
                        else "text/plain; charset=utf-8")
        retry_after = headers.get("Retry-After") if status == 429 else None
        if partway:
            status, retry_after, content_type = 424, None, "application/json"
            raw = json.dumps({"error": {"message": "The model provider stopped part-way.", "type": "upstream_error",
                                        "code": "provider_failed_partway", "upstream_status": 200}}).encode()
        elif not self.old_failures and (status >= 400 or explicit is not None):
            if explicit is not None:
                code = explicit.get("code")
                status = code if type(code) is int and 400 <= code <= 599 else 502
                raw, content_type = json.dumps({"error": explicit}).encode(), "application/json"
            daily = status == 429 and retry_after is None and _resets_late(headers)
            if status in REWRITES and (status != 429 or daily):
                upstream_status = status
                status, code = REWRITES[status]
                raw = json.dumps({"error": {"message": "The study's model provider failed.", "type": "upstream_error",
                                            "code": code, "upstream_status": upstream_status}}).encode()
                content_type, retry_after = "application/json", None
        status = self.status_override.get(status, status)
        after = self.balance["limit"] - self.balance["consumed"] - self.balance["reserved"]
        response_headers = {relay_steps.BUDGET_HEADER: str(available - HOLD if self.old_header else after),
                            "Content-Type": content_type}
        if retry_after is not None:
            response_headers["Retry-After"] = retry_after
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        return HttpResponse(status, payload, raw.decode("utf-8"), response_headers)

    def _resolve(self, entry: Dict[str, Any], state: str, charged: int, reason: str, status: Optional[int],
                 usage: Optional[Dict[str, int]] = None) -> None:
        entry.update(state=state, charged_micro_usd=charged, resolution_reason=reason, upstream_status=status,
                     prompt_tokens=(usage or {}).get("prompt_tokens"),
                     completion_tokens=(usage or {}).get("completion_tokens"))
        self.balance["reserved"] -= entry["hold_micro_usd"]
        self.balance["consumed"] += charged


class FakeClient:
    def __init__(self, backend: FakeRelayBackend, role: str) -> None:
        self.backend, self.role = backend, role

    def request(self, method: str, path: str, *, json_body: Any = None, body: Optional[bytes] = None,
                bearer: Optional[str] = None, **_ignored: Any) -> HttpResponse:
        payload = json.loads(body) if body is not None else json_body
        return self.backend.handle(method, path, payload, bearer)

    def get(self, path: str, **kwargs: Any) -> HttpResponse:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, json_body: Any = None, **kwargs: Any) -> HttpResponse:
        return self.request("POST", path, json_body=json_body, **kwargs)


def _json(status: int, payload: Any) -> HttpResponse:
    return HttpResponse(status, payload, json.dumps(payload), {"content-type": "application/json"})


def _resets_late(headers: Dict[str, str], now: Optional[float] = None) -> bool:
    """The relay's rule (src/agents/inference.py _rate_limit_resets_late): window exhausted and an epoch reset
    (ms or s) more than 600 s ahead; a relative reset keeps the retried 429."""
    lower = {key.lower(): value for key, value in headers.items()}
    if (lower.get("x-ratelimit-remaining") or "").strip() != "0":
        return False
    try:
        reset = float((lower.get("x-ratelimit-reset") or "").strip())
    except ValueError:
        return False
    if 1e12 <= reset < 1e14:
        reset /= 1000.0
    elif not 1e9 <= reset < 1e11:
        return False
    return reset - (time.time() if now is None else now) > 600


def _nothing_generated(body: Any) -> bool:
    """research/budget/usage.py failed_without_output: the error and nothing else (no output, no usage)."""
    if not isinstance(body, dict):
        return False
    usage = body.get("usage")
    if isinstance(usage, dict) and any(not isinstance(value, bool) and isinstance(value, (int, float)) and value > 0
                                       for value in usage.values()):
        return False
    for choice in body.get("choices") or []:
        part = (choice or {}).get("message") or (choice or {}).get("delta") or {}
        if any(value for key, value in part.items() if key != "role"):
            return False
    return True


class RelayStepTest(unittest.TestCase):
    def setUp(self) -> None:
        self.scenario = load_scenario()
        stub = StubProvider(expected_bearer=self.scenario.stack.stub_secret_value)
        stub.start(0)
        self.addCleanup(stub.stop)
        state = {"accounts": {}, "acp_token": "acp-token", "research_session_id": "rs-1", "study_id": "s-1",
                 "enrollment_id": "e-1", "connection_id": "c-1", "stub_token": stub.token, "stub_port": stub.port}
        self.ctx = Ctx(self.scenario, state, Path("."))
        self.ctx.stub = stub

    def backend(self, **behaviour: bool) -> FakeRelayBackend:
        backend = FakeRelayBackend(self.ctx, **(behaviour or REAL))
        patcher = patch.object(Ctx, "client", side_effect=backend.client)
        patcher.start()
        self.addCleanup(patcher.stop)
        return backend


class ToolLoopTest(RelayStepTest):
    def test_the_runtime_play_passes_through_a_relay_that_forwards_faithfully(self):
        self.backend()
        details = relay_steps.relay_tool_loop(self.ctx)
        loop = relay_steps.relay_scenario(relay_steps.TOOL_LOOP)
        self.assertEqual(relay_steps.MODEL_DETAILS, details["model"])
        self.assertEqual([item.id for item in loop.steps], [turn["step"] for turn in details["turns"]])
        self.assertEqual(["tool_calls", "tool_calls", "tool_calls", "text"], [turn["served"] for turn in details["turns"]])
        self.assertEqual([0, 1, 3, 4], [turn["tool_results_sent"] for turn in details["turns"]])
        self.assertEqual(2, len(details["turns"][1]["tool_calls"]), "one turn carries two parallel calls")
        self.assertEqual({self.scenario.agent.model}, {turn["provider_model"] for turn in details["turns"]})
        self.assertEqual([relay_steps.charge_micro_usd(*item.usage, PRICE) for item in loop.steps],
                         [turn["charged_micro_usd"] for turn in details["turns"]])
        self.assertTrue(all(details["tool_results_received"].values()))
        self.assertEqual((4, 5), (details["provider_requests"], details["relay_calls"]))
        self.assertEqual({"status": 403, "detail": "Tool 'delete_file' is not enabled by the managed run policy",
                          "provider_requests": 0, "budget_calls_added": 0, "available_change": 0},
                         details["policy_refusal"])
        self.assertEqual(4, self.ctx.stub.request_count(), "B6: one provider request per admitted relay call")

    def test_a_relay_that_changes_a_tool_call_fails_the_turn(self):
        backend = self.backend()

        def tamper(body: Dict[str, Any]) -> None:
            for call in body["choices"][0]["message"].get("tool_calls") or []:
                call["function"]["arguments"] = json.dumps(json.loads(call["function"]["arguments"]), indent=1)

        backend.tamper = tamper
        with self.assertRaisesRegex(StepFailure, "turn 'list'") as raised:
            relay_steps.relay_tool_loop(self.ctx)
        self.assertIn("changed the tool calls", " ".join(raised.exception.details["problems"]))

    def test_a_tool_outside_the_policy_must_never_reach_the_provider(self):
        self.backend().enforce_policy = False
        with self.assertRaisesRegex(StepFailure, "outside the run policy") as raised:
            relay_steps.relay_tool_loop(self.ctx)
        self.assertEqual((200, 1), (raised.exception.details["policy_refusal"]["status"],
                                    raised.exception.details["policy_refusal"]["provider_requests"]))

    def test_a_relay_that_calls_the_provider_twice_is_counted(self):
        self.backend().calls_per_relay = 2
        with self.assertRaises(StepFailure) as raised:
            relay_steps.relay_tool_loop(self.ctx)
        self.assertIn("2 provider requests for one relay call", " ".join(raised.exception.details["problems"]))

    def test_a_connection_that_points_elsewhere_stops_the_step_before_any_call(self):
        self.backend().base_url = "https://openrouter.ai/api/v1"
        with self.assertRaisesRegex(StepFailure, "does not point at this run's model double"):
            relay_steps.relay_tool_loop(self.ctx)
        self.assertEqual(0, self.ctx.stub.request_count())

    def test_details_hold_no_prompt_tool_result_or_key(self):
        self.backend()
        details = json.dumps(relay_steps.relay_tool_loop(self.ctx))
        values = relay_steps.scenario_variables(relay_steps.TOOL_LOOP, self.ctx.stub_token)
        for secret in (values["read_marker"], values["old_text"], "Mark the status line",
                       self.scenario.stack.stub_secret_value, "acp-token"):
            self.assertNotIn(secret, details)


#: The recorded finding each row of the real relay reproduces: F1(b), kept by issue 20's decision (a failed 200 whose
#: cost the relay cannot tell: unreadable, partial output without usage, usage it cannot price).
UNKNOWN_COST = ("openrouter-200-choice-error", "openrouter-200-error-cost-only-usage",
                "openrouter-200-error-responses-usage", "malformed-truncated-json", "malformed-empty-body",
                "malformed-html")
REAL_FINDINGS = {(case, "relay.failed_200_hold_kept") for case in UNKNOWN_COST}
#: The hard checks that pin issue 20's fixes on the rows they fixed (F1 (a), F2, F3).
FIXED_BY_ISSUE_20 = {
    ("openrouter-401-invalid-key", "provider_401_not_session_401"),
    ("openrouter-401-user-not-found-captured", "provider_401_not_session_401"),
    ("openrouter-200-top-level-error", "failed_call_not_charged"),
    ("malformed-truncated-json", "not_json_not_labelled_json"),
    ("malformed-empty-body", "not_json_not_labelled_json"),
    ("malformed-html", "not_json_not_labelled_json"),
}
#: A 200 carrying an error after output or usage: charged, answered 424 (issue 20's review round).
PARTWAY = ("openrouter-200-choice-error", "openrouter-200-error-with-usage", "openrouter-200-error-cost-only-usage",
           "openrouter-200-error-responses-usage")
#: The pinned fields issue 20 changed, row by row (evidence/20-provider-errors.md, "before issue 20" -> "after").
CHANGED_BY_ISSUE_20 = {
    *{(case, field) for case in ("openrouter-401-invalid-key", "openrouter-401-user-not-found-captured",
                                 "openrouter-404-no-endpoints", "openrouter-429-free-daily-limit", *PARTWAY)
      for field in ("status", "body")},
    ("openrouter-402-insufficient-credits", "body"), ("gateway-402-quota-exhausted", "body"),
    *{("openrouter-200-top-level-error", field) for field in ("status", "budget", "ledger_reason")},
    *{(case, "content_type") for case in ("malformed-truncated-json", "malformed-empty-body", "malformed-html")},
}


def finding_cases(findings):
    return {(case, finding["id"]) for finding in findings for case in finding["cases"]}


class ProviderErrorsTest(RelayStepTest):
    def test_the_real_relays_behaviour_passes_and_reports_only_the_remaining_finding(self):
        self.backend(**REAL)
        details = relay_steps.relay_provider_errors(self.ctx)
        self.assertEqual([], details["failures"])
        cases = [row["case"] for row in details["table"]]
        self.assertEqual([*[item.id for item in relay_steps.relay_scenario(relay_steps.PROVIDER_ERRORS).steps],
                          relay_steps.UNREACHABLE], cases)
        self.assertEqual(23, details["provider_requests"], "one request per scripted case, none while it is down")
        self.assertEqual(relay_steps.MODEL_DETAILS, details["model"])
        rows = {row["case"]: row for row in details["table"]}
        self.assertEqual("1", rows["openrouter-429-rate-limited"]["retry_after"])
        self.assertEqual("text/html; charset=utf-8", rows["malformed-html"]["content_type"])
        self.assertEqual(("forfeited", "usage_missing", HOLD),
                         (rows["malformed-empty-body"]["budget"], rows["malformed-empty-body"]["ledger_reason"],
                          rows["malformed-empty-body"]["charged_micro_usd"]))
        self.assertEqual((403, "relay:upstream_error:provider_auth_failed"),
                         (rows["openrouter-401-invalid-key"]["status"], rows["openrouter-401-invalid-key"]["body"]))
        self.assertEqual((403, "relay:upstream_error:provider_limit_reached"),
                         (rows["openrouter-429-free-daily-limit"]["status"],
                          rows["openrouter-429-free-daily-limit"]["body"]))
        self.assertEqual((424, "relay:upstream_error:provider_failed_partway", "forfeited", "usage_missing", HOLD),
                         tuple(rows["openrouter-200-choice-error"][key] for key in
                               ("status", "body", "budget", "ledger_reason", "charged_micro_usd")))
        self.assertEqual((424, "settled", 30 + 20 * 4),
                         tuple(rows["openrouter-200-error-with-usage"][key] for key in
                               ("status", "budget", "charged_micro_usd")))
        self.assertEqual((502, "voided", 0), tuple(rows["openrouter-200-top-level-error"][key] for key in
                                                   ("status", "budget", "charged_micro_usd")))
        self.assertEqual(("settled", 64 + 12 * 4), (rows["answer"]["budget"], rows["answer"]["charged_micro_usd"]))
        self.assertEqual(str(rows["answer"]["available_after"]), rows["answer"]["budget_header_value"],
                         "the header shows the balance after the actual charge")
        self.assertEqual((502, "relay:upstream_unavailable", False),
                         tuple(rows[relay_steps.UNREACHABLE][key] for key in ("status", "body", "budget_header")))
        self.assertEqual(self.ctx.stub.port, self.ctx.stub.start(), "the double is back on its port")
        # G1: one record per finding, in the shape every result carries, with the rows that showed it.
        findings = details["findings"]
        self.assertEqual(["relay.failed_200_hold_kept"], [finding["id"] for finding in findings])
        self.assertEqual(REAL_FINDINGS, finding_cases(findings))
        for finding in findings:
            self.assertEqual({"id", "title", "severity", "where", "code", "cases"}, set(finding))
            self.assertIn(finding["severity"], ("high", "medium", "low"))
            self.assertEqual(("backend", "relay_provider_errors"), (finding["where"]["leg"], finding["where"]["step"]))
            self.assertIn(finding["where"]["check"], relay_steps.CONCERNS)
            self.assertTrue(finding["code"] and all(ref.startswith("src/") and ":" in ref for ref in finding["code"]))
        self.assertEqual({(row["case"], finding_id) for row in details["table"] for finding_id in row["findings"]},
                         REAL_FINDINGS)

    def test_the_relay_before_issue_20_fails_every_row_it_changed_and_every_fix_check(self):
        # Both directions: the old behaviour coming back fails the pinned fields and the hard checks of the fixes.
        self.backend(**BEFORE)
        with self.assertRaises(StepFailure) as raised:
            relay_steps.relay_provider_errors(self.ctx)
        failures = raised.exception.details["failures"]
        changed = {(item["case"], item["check"]) for item in failures if item["kind"] == "changed"}
        self.assertEqual(CHANGED_BY_ISSUE_20, changed)
        wrong = {(item["case"], item["check"]) for item in failures if item["kind"] == "wrong"}
        self.assertEqual(FIXED_BY_ISSUE_20, wrong)
        header = {item["case"] for item in failures if item["kind"] == "harness"}
        self.assertTrue({"openrouter-400-context-length", "answer"} <= header,
                        "the old budget header (balance minus the hold) fails a voided and a settled row")
        self.assertNotIn("malformed-html", header, "a forfeited hold leaves the same balance under both rules")
        self.assertTrue(all("is not the balance after the call" in item["message"]
                            for item in failures if item["kind"] == "harness"))
        self.assertEqual(REAL_FINDINGS, finding_cases(raised.exception.details["findings"]),
                         "F1(b) is still reported while the step fails")
        self.assertEqual({"changed", "wrong", "harness"}, {item["kind"] for item in failures})

    def test_the_first_round_of_issue_20_fails_every_partway_row(self):
        # The review round in both directions: voiding a 200 error after output or usage, or answering it with a
        # retried status, fails the pinned rows (and voiding one of unknown cost stops the finding reproducing).
        self.backend(**ROUND1)
        with self.assertRaises(StepFailure) as raised:
            relay_steps.relay_provider_errors(self.ctx)
        failures = raised.exception.details["failures"]
        changed = {(item["case"], item["check"]) for item in failures if item["kind"] == "changed"}
        self.assertEqual({(case, field) for case in PARTWAY for field in ("status", "body")}
                         | {(case, field) for case in PARTWAY if case != "openrouter-200-error-with-usage"
                            for field in ("budget", "ledger_reason")}, changed)
        self.assertEqual({(case, "relay.failed_200_hold_kept") for case in PARTWAY
                          if case != "openrouter-200-error-with-usage"},
                         {(item["case"], item["finding"]) for item in failures if item["kind"] == "fixed"})

    def test_a_relay_that_also_voids_a_failed_200_of_unknown_cost_fails_until_the_finding_is_removed(self):
        # G2: a row that got better fails too, so a fix cannot go unnoticed.
        self.backend(**IDEAL)
        with self.assertRaises(StepFailure) as raised:
            relay_steps.relay_provider_errors(self.ctx)
        failures = raised.exception.details["failures"]
        self.assertEqual({(case, "budget") for case in UNKNOWN_COST},
                         {(item["case"], item["check"]) for item in failures if item["kind"] == "changed"})
        fixed = {(item["case"], item["finding"]) for item in failures if item["kind"] == "fixed"}
        self.assertEqual(REAL_FINDINGS, fixed)
        for item in failures:
            if item["kind"] == "fixed":
                self.assertTrue(item["message"].startswith(relay_steps.FIXED_MESSAGE), item["message"])
        self.assertEqual({"changed", "fixed"}, {item["kind"] for item in failures})
        self.assertEqual([], raised.exception.details["findings"])
        self.assertIn("no longer reproducing", str(raised.exception))

    def test_one_fix_regressing_fails_its_rows_and_keeps_reporting_the_finding(self):
        self.backend(**dict(REAL, label_json=True))
        with self.assertRaises(StepFailure) as raised:
            relay_steps.relay_provider_errors(self.ctx)
        failures = raised.exception.details["failures"]
        unreadable = ("malformed-truncated-json", "malformed-empty-body", "malformed-html")
        self.assertEqual({*{(case, "changed") for case in unreadable}, *{(case, "wrong") for case in unreadable}},
                         {(item["case"], item["kind"]) for item in failures})
        self.assertEqual(REAL_FINDINGS, finding_cases(raised.exception.details["findings"]),
                         "findings are reported even when the step fails")

    def test_an_answer_that_differs_from_the_pinned_table_is_reported_as_changed(self):
        self.backend(**REAL).status_override = {500: 503}
        with self.assertRaises(StepFailure) as raised:
            relay_steps.relay_provider_errors(self.ctx)
        self.assertEqual([("openrouter-500-internal", "changed", "status")],
                         [(item["case"], item["kind"], item["check"]) for item in raised.exception.details["failures"]])

    def test_what_must_never_happen_stays_a_hard_failure(self):
        backend = self.backend(**REAL)
        secret = self.scenario.stack.stub_secret_value

        def leak(body: Dict[str, Any]) -> None:
            message = (body.get("choices") or [{}])[0].get("message") if body.get("usage") else None
            if isinstance(message, dict):
                message["content"] = f"key {secret}"

        backend.tamper = leak
        with self.assertRaises(StepFailure) as raised:
            relay_steps.relay_provider_errors(self.ctx)
        failures = raised.exception.details["failures"]
        self.assertIn(("answer", "wrong", "no_secret_or_upstream_in_body"),
                      {(item["case"], item["kind"], item["check"]) for item in failures})
        self.assertNotIn(secret, json.dumps(raised.exception.details), "the step names the leak, never the key")

    def test_details_hold_no_body_prompt_or_key(self):
        self.backend(**REAL)
        details = json.dumps(relay_steps.relay_provider_errors(self.ctx))
        for secret in ("Insufficient credits", "flagged_input", "Answer once the provider recovers",
                       self.scenario.stack.stub_secret_value, "acp-token"):
            self.assertNotIn(secret, details)


class TableTest(unittest.TestCase):
    """The scenario files and the pinned table agree with each other and with the fixture library."""

    def test_the_relay_scenarios_load_and_stay_beside_the_shared_pack(self):
        files = sorted(path.stem for path in relay_steps.SCENARIO_DIR.glob("*.json"))
        self.assertEqual([relay_steps.PROVIDER_ERRORS, relay_steps.TOOL_LOOP], files)
        self.assertEqual(relay_steps.SCENARIO_DIR.parent, scenario.SCENARIO_DIR)
        self.assertFalse(set(files) & set(scenario.load_pack()), "the shared pack's own tests pin its members")
        for scenario_id in files:
            with self.subTest(scenario=scenario_id):
                loaded = relay_steps.relay_scenario(scenario_id)
                self.assertEqual(scenario_id + ".json", loaded.source)
                self.assertTrue(loaded.description.strip())
                self.assertTrue(relay_steps.scenario_variables(scenario_id, "t"), "samples are documented")

    def test_the_error_scenario_replays_every_provider_fixture_and_malformed_body_once(self):
        errors = relay_steps.relay_scenario(relay_steps.PROVIDER_ERRORS)
        faults = [item.faults[0] for item in errors.steps if item.faults]
        self.assertTrue(all(len(item.faults) == 1 and item.faults[0].attempts is None
                            for item in errors.steps if item.faults), "each case fails on every attempt")
        self.assertEqual(sorted(fixtures.load("provider")),
                         sorted(fault.fixture.id for fault in faults if fault.fixture is not None),
                         "a new provider fixture needs a row in relay_steps.EXPECTATIONS")
        self.assertEqual(sorted(MALFORMED_BODIES), sorted(fault.malformed for fault in faults if fault.malformed))
        self.assertEqual("answer", errors.steps[-1].id)
        self.assertIsNotNone(errors.steps[-1].usage)
        self.assertEqual({item.id for item in errors.steps} | {relay_steps.UNREACHABLE}, set(relay_steps.EXPECTATIONS))

    def test_the_daily_limit_case_does_not_depend_on_the_date(self):
        # The fixture's X-RateLimit-Reset is fixed at 2027-01-01; after that the relay would see a plain 429. The
        # scenario serves the reset relative to now, so the row holds on any date (issue 21).
        errors = relay_steps.relay_scenario(relay_steps.PROVIDER_ERRORS)
        (fault,) = next(item for item in errors.steps if item.id == "openrouter-429-free-daily-limit").faults
        self.assertIsNotNone(fault.reset_in_seconds, "the date dependence is back: set reset_in_seconds")
        self.assertGreaterEqual(fault.reset_in_seconds, 3600, "well past the relay's 600 s threshold")
        for year_2030 in (1893456000.0, 1798761600.0 + 86400 * 400):
            with self.subTest(now=year_2030):
                double = ModelDouble(scenarios=[errors], clock=lambda: year_2030)
                messages = [{"role": "user", "content": f"[c4m-scenario:{errors.id}] go"}]
                index = [item.id for item in errors.steps].index("openrouter-429-free-daily-limit")
                messages += [{"role": "assistant", "content": errors.steps[index - 1].text}, {"role": "user", "content": "x"}]
                reply = double.handle("POST", "/v1/chat/completions", {}, json.dumps(
                    {"model": "m", "messages": messages}).encode())
                served = dict(reply.headers)
                self.assertEqual(429, reply.status)
                self.assertEqual(str(int((year_2030 + fault.reset_in_seconds) * 1000)), served["X-RateLimit-Reset"])
                self.assertTrue(_resets_late(served, now=year_2030), "the relay treats it as a daily limit")
        # Without it the fixed date would already be in the past then.
        self.assertFalse(_resets_late(dict(fault.fixture.headers), now=1893456000.0))

    def test_each_case_is_reached_by_quoting_the_previous_one(self):
        errors = relay_steps.relay_scenario(relay_steps.PROVIDER_ERRORS)
        with StubProvider(scenarios=[errors]) as stub:
            for index, scripted in enumerate(errors.steps):
                messages = [{"role": "user", "content": f"[c4m-scenario:{errors.id}] go"}]
                if index:
                    messages += [{"role": "assistant", "content": errors.steps[index - 1].text},
                                 {"role": "user", "content": "again"}]
                before = stub.request_count()
                request = urllib.request.Request(stub.base_url + "/v1/chat/completions", method="POST",
                                                 data=json.dumps({"model": "m", "messages": messages}).encode())
                try:
                    _OPENER.open(request, timeout=10).close()
                except urllib.error.HTTPError:
                    pass
                self.assertEqual(scripted.id, stub.requests_since(before)[0]["step"])

    def test_every_row_pins_every_field_and_names_its_code(self):
        for case, expectation in relay_steps.EXPECTATIONS.items():
            with self.subTest(case=case):
                self.assertTrue(expectation.reference)
                for field in ("status", "content_type", "body", "budget", "ledger_reason"):
                    self.assertIsNotNone(getattr(expectation, field), f"{field} is pinned on every row (G2)")
                self.assertTrue(set(expectation.findings) <= set(relay_steps.FINDINGS))
                self.assertTrue(set(expectation.concerns) <= set(relay_steps.CONCERNS))
                self.assertFalse(set(expectation.concerns) & set(expectation.findings),
                                 "a concern is either a hard check or a recorded finding on a row, never both")
                self.assertFalse(set(expectation.concerns) & set(relay_steps.GENERAL_CONCERNS))
        for name in relay_steps.GENERAL_CONCERNS:
            self.assertEqual((), relay_steps.CONCERNS[name].fields)

    def test_only_the_remaining_recorded_relay_finding_is_a_finding(self):
        # INV1: of decisions/findings.md F1-F3 only F1 (b) remains (issue 20 kept it by decision); the fixes are
        # hard checks on the rows they fixed; what must never happen stays a hard check.
        self.assertEqual({"relay.failed_200_hold_kept"}, {finding.id for finding in relay_steps.FINDINGS.values()})
        self.assertEqual(FIXED_BY_ISSUE_20, {(case, name) for case, expectation in relay_steps.EXPECTATIONS.items()
                                             for name in expectation.concerns})
        self.assertEqual(set(), set(relay_steps.FINDINGS) & set(relay_steps.GENERAL_CONCERNS))
        self.assertTrue(set(relay_steps.FINDINGS) <= set(relay_steps.CONCERNS))
        used = {name for expectation in relay_steps.EXPECTATIONS.values() for name in expectation.findings}
        self.assertEqual(set(relay_steps.FINDINGS), used, "every recorded finding is pinned on the rows that show it")
        self.assertEqual({(case, relay_steps.FINDINGS[name].id) for case, expectation in relay_steps.EXPECTATIONS.items()
                          for name in expectation.findings}, REAL_FINDINGS)
        for finding in relay_steps.FINDINGS.values():
            self.assertIn(finding.severity, ("high", "medium", "low"))
            self.assertTrue(finding.title.endswith(".") and "\n" not in finding.title)

    def test_the_tool_loop_is_a_multi_turn_loop_inside_the_default_policy(self):
        loop = relay_steps.relay_scenario(relay_steps.TOOL_LOOP)
        policy = set(AgentConfig().tools)
        tool_steps = [item for item in loop.steps if item.calls]
        self.assertGreaterEqual(len(loop.steps), 3)
        self.assertTrue(any(len(item.calls) >= 2 for item in tool_steps), "one turn has parallel calls")
        self.assertTrue({call.name for item in tool_steps for call in item.calls} <= policy)
        self.assertNotIn(relay_steps.OUTSIDE_POLICY_TOOL, policy)
        self.assertTrue(all(item.usage for item in loop.steps), "every turn reports its own usage")
        self.assertIsNotNone(loop.steps[-1].text)
        values = relay_steps.scenario_variables(relay_steps.TOOL_LOOP, "token")
        for call in (call for item in tool_steps for call in item.calls):
            self.assertEqual("tool", relay_steps.tool_result(call.name, call.id, values)["role"])


class HelperTest(unittest.TestCase):
    def test_variables_are_unique_per_stub_and_deterministic(self):
        first = relay_steps.scenario_variables(relay_steps.TOOL_LOOP, "token-a")
        self.assertEqual(first, relay_steps.scenario_variables(relay_steps.TOOL_LOOP, "token-a"))
        self.assertNotEqual(first, relay_steps.scenario_variables(relay_steps.TOOL_LOOP, "token-b"))
        self.assertFalse(any("SAMPLE" in value for value in first.values()))

    def test_charges_round_each_side_up_like_the_ledger(self):
        price = {"input_usd_per_million": "0.15", "output_usd_per_million": "0.6"}
        self.assertEqual(math.ceil(Decimal("0.45")) + math.ceil(Decimal("1.2")), relay_steps.charge_micro_usd(3, 2, price))
        self.assertEqual(264, relay_steps.charge_micro_usd(180, 21, PRICE))
        self.assertEqual(0, relay_steps.charge_micro_usd(0, 0, PRICE))

    def test_budget_checks_tie_the_balance_to_the_ledger_and_the_header_to_the_balance_after_the_call(self):
        before = {"available": 1000, "reserved": 0, "consumed": 0, "calls": 1}
        after = {"available": 900, "reserved": 0, "consumed": 100, "calls": 2}
        effect = relay_steps.budget_effect(before, after, {"state": "FORFEITED", "charged_micro_usd": 100,
                                                           "hold_micro_usd": 100, "resolution_reason": "usage_missing"})
        self.assertEqual(("forfeited", 100), (effect["budget"], effect["charged_micro_usd"]))
        self.assertEqual([], relay_steps.budget_problems(effect, "900"))
        self.assertEqual(1, len(relay_steps.budget_problems(effect, "950")))
        # Issue 20: a voided call shows the balance it left untouched, not the balance minus the hold.
        voided = relay_steps.budget_effect(before, dict(before, calls=2), {
            "state": "VOIDED", "charged_micro_usd": 0, "hold_micro_usd": 300, "resolution_reason": "upstream_status"})
        self.assertEqual([], relay_steps.budget_problems(voided, "1000"))
        self.assertIn("is not the balance after the call", relay_steps.budget_problems(voided, "700")[0])
        # A settled call shows the balance minus the actual charge, not minus the hold.
        settled = relay_steps.budget_effect(before, dict(after, available=990, consumed=10), {
            "state": "SETTLED", "charged_micro_usd": 10, "hold_micro_usd": 300, "resolution_reason": "settled"})
        self.assertEqual([], relay_steps.budget_problems(settled, "990"))
        self.assertEqual(1, len(relay_steps.budget_problems(settled, "700")))
        moved = dict(effect, available_after=800)
        self.assertIn("moved by 200", relay_steps.budget_problems(moved, None)[0])
        self.assertEqual("none", relay_steps.budget_effect(before, before, None)["budget"])


class RegistrationTest(unittest.TestCase):
    def test_new_steps_sit_between_send_message_and_telemetry_and_the_prefix_is_unchanged(self):
        prefix = ["doctor", "create_accounts", "grant_roles", "enable_researcher", "provider_connection",
                  "register_release", "qualify_release", "create_profile", "create_study", "join_code",
                  "plugin_join", "bootstrap"]
        order = steps.STEP_ORDER
        self.assertEqual(prefix, order[: order.index("bootstrap") + 1])
        # Issue 07's harness step provider_probe sits after bootstrap; its own tests pin where.
        between = [step for step in order[order.index("send_message"): order.index("telemetry") + 1]
                   if step != "provider_probe"]
        self.assertEqual(["send_message", "relay_tool_loop", "relay_provider_errors", "telemetry"], between)
        self.assertEqual(order, list(steps.STEPS))
        self.assertEqual(set(order), set(steps.STEP_DESCRIPTIONS))


class NoPaidRouteTest(unittest.TestCase):
    """B6: a provider key in the caller's environment never reaches the stack."""

    def test_the_compose_environment_blanks_every_host_variable(self):
        scenario_ = load_scenario(overrides=["stack.image=e2e-test-image:never-pulled"])
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "sk-or-never-forward"}):
            env = stack.compose_env(scenario_)
            merged = {**__import__("os").environ, **env}
        self.assertEqual("", env["OPENROUTER_API_KEY"])
        self.assertEqual("", merged["OPENROUTER_API_KEY"])
        self.assertEqual(scenario_.stack.stub_secret_value, env["E2E_STUB_API_KEY"])

    def test_the_login_lifetime_is_a_scenario_value_not_a_host_variable(self):
        # Issue 21: an exported E2E_AUTH_TOKEN_SECONDS was blanked like a provider key, so the backend kept its day.
        with patch.dict("os.environ", {"E2E_AUTH_TOKEN_SECONDS": "120"}):
            env = stack.compose_env(load_scenario(overrides=["stack.image=e2e-test-image:never-pulled"]))
        self.assertEqual("86400", env["E2E_AUTH_TOKEN_SECONDS"], "the caller's environment never decides it")
        short = load_scenario(overrides=["stack.image=e2e-test-image:never-pulled", "stack.auth_token_seconds=600"])
        self.assertEqual("600", stack.compose_env(short)["E2E_AUTH_TOKEN_SECONDS"])
        self.assertNotIn("E2E_AUTH_TOKEN_SECONDS", stack.host_variables(stack.compose_env(short)))
        from code4me_e2e.config import ScenarioError
        for wrong in ("59", "86401"):
            with self.subTest(wrong), self.assertRaises(ScenarioError):
                load_scenario(overrides=[f"stack.auth_token_seconds={wrong}"])

    def test_a_variable_added_to_the_compose_file_is_blanked_too(self):
        harness_values = stack.compose_env(load_scenario(overrides=["stack.image=e2e-test-image:never-pulled"]))
        self.assertEqual(("OPENROUTER_API_KEY",), stack.host_variables(
            {name: value for name, value in harness_values.items() if name.startswith("E2E_")}))
        with tempfile.TemporaryDirectory() as directory:
            compose = Path(directory) / "compose.yml"
            compose.write_text("x: ${E2E_DB_PORT:-1}\ny: ${OPENROUTER_API_KEY:-}\nz: ${ANTHROPIC_API_KEY}\n"
                               "h: $$POSTGRES_USER\n")
            self.assertEqual(("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"),
                             stack.host_variables({"E2E_DB_PORT": "1"}, compose))


if __name__ == "__main__":
    unittest.main()
