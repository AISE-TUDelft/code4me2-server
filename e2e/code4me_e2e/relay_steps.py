"""Backend-layer steps that drive the real relay the way a runtime and a model do (issue 04).

The harness plays the managed runtime: it creates a run and sends Chat
Completions requests to ``POST /api/acp/inference`` with the participant's ACP
bearer, appending the assistant message and the tool results in the runtime's
wire format (``code4me2_agent/adapters.py::_to_openai_message``). The provider
behind the relay is the scripted model double (:class:`StubProvider`), so each
model turn, tool call and provider error comes from a scenario file in
``e2e/doubles/scenarios/relay/relay-*.json`` and every request that reaches the
provider leaves a metadata receipt the steps count.

* ``relay_tool_loop``: tool-call turns (one with two parallel calls) through the
  relay's tool policy and metering, then the final answer; a request offering a
  tool outside the run policy is refused before any provider call.
* ``relay_provider_errors``: every provider error body of the fixture library,
  the malformed 200 bodies, a normal answer and a provider that is not
  listening, each with what the relay answers and what the participant's budget
  pays (:data:`EXPECTATIONS`, pinned from runs against the real backend). Every
  pinned field gates both ways: a row that changes, even for the better, fails
  the step, so a fix updates the table in the same change. What must never
  happen (a secret or an upstream address in a body, a hold left open) fails
  the step (:data:`CONCERNS`), and so does a concern a row names in
  ``Expectation.concerns``: the fixes of study-hardening issue 20 (F1 for an
  explicit error with nothing generated, F2, F3) are hard checks on the rows they
  fixed. A concern the real relay still violates by decision is a recorded finding
  instead (:data:`FINDINGS`: a failed 200 whose cost the relay cannot tell keeps its
  hold, F1(b)): reported under ``findings`` in the step details, never failing the
  step; a finding that no longer reproduces fails it (:data:`FIXED_MESSAGE`).

Step details hold metadata only (ids, counts, statuses, header values, budget
numbers); never a prompt, a tool result, a cookie, a capability or a key.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from doubles import scenario as scenario_files
from doubles.model import MALFORMED_BODIES
from doubles.scenario import Scenario, Step

from .http import HttpResponse
from .steps import Ctx, StepFailure, _expect

RELAY_PATH = "/api/acp/inference"
#: Beside the shared pack, not in it (like ``scenarios/chain/``): these scenarios exist for these steps.
SCENARIO_DIR = scenario_files.SCENARIO_DIR / "relay"
TOOL_LOOP = "relay-tool-loop"
PROVIDER_ERRORS = "relay-provider-errors"
BUDGET_HEADER = "X-Inference-Budget-Available-Micro-USD"
#: B6: what every relay step reports about the model behind the relay.
MODEL_DETAILS = {"mode": "double", "provider_is_double": True}
#: The runtime sends its own model name; the relay must replace it with the policy's.
CLIENT_MODEL = "e2e-client-requested-model"
#: A real runtime tool (``code4me2_agent/tool_catalog.py``) the default run policy does not enable.
OUTSIDE_POLICY_TOOL = "delete_file"
#: The relay's refusal of a broader tool set (``backend/routers/acp/__init__.py:1511-1515``).
POLICY_REFUSAL_STATUS = 403
LEDGER_FIELDS = ("state", "hold_micro_usd", "charged_micro_usd", "prompt_tokens", "completion_tokens",
                 "usage_source", "resolution_reason", "upstream_status", "entry_point", "model")
LEDGER_STATES = {"VOIDED": "voided", "SETTLED": "settled", "FORFEITED": "forfeited", "RESERVED": "open",
                 "EXPIRED": "expired"}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def header(response: HttpResponse, name: str) -> Optional[str]:
    """A response header, case-insensitively (uvicorn sends lower-case names)."""
    return next((value for key, value in response.headers.items() if key.lower() == name.lower()), None)


def relay_scenario(scenario_id: str, variables: Optional[Mapping[str, str]] = None) -> Scenario:
    """A scenario of ``scenarios/relay/``, validated like the shared pack (its samples when no variables)."""
    return scenario_files.load(SCENARIO_DIR / f"{scenario_id}.json", variables)


def scenario_variables(scenario_id: str, stub_token: str) -> Dict[str, str]:
    """The scenario's samples with ``SAMPLE`` replaced by a value unique to this run's stub."""
    suffix = hashlib.sha256(stub_token.encode("utf-8")).hexdigest()[:12].upper()
    samples = json.loads((SCENARIO_DIR / f"{scenario_id}.json").read_text(encoding="utf-8")).get("variables") or {}
    return {name: value.replace("SAMPLE", suffix) for name, value in samples.items()}


def _register(ctx: Ctx, scenario_id: str) -> Scenario:
    ctx.ensure_stub()
    assert ctx.stub is not None
    loaded = relay_scenario(scenario_id, scenario_variables(scenario_id, ctx.stub_token))
    if loaded.id not in ctx.stub.scenarios:
        ctx.stub.add(loaded)
    return loaded


def charge_micro_usd(prompt_tokens: int, completion_tokens: int, price: Mapping[str, Any]) -> int:
    """What the ledger charges for usage: ``ceil(tokens * USD per million)`` per side (budget/pricing.py:74-78)."""
    def cost(tokens: int, per_million: Any) -> int:
        return int(math.ceil(Decimal(int(tokens)) * Decimal(str(per_million)))) if tokens > 0 else 0
    return cost(prompt_tokens, price["input_usd_per_million"]) + cost(completion_tokens, price["output_usd_per_million"])


def tool_definition(name: str) -> Dict[str, Any]:
    """A Chat Completions tool in the runtime's shape (``tool_catalog._function_tool``)."""
    return {"type": "function", "function": {
        "name": name, "description": f"The runtime's {name} tool.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "Workspace path."}},
                       "required": [], "additionalProperties": True}}}


def _summary(run_id: str, request: Mapping[str, Any]) -> Dict[str, Any]:
    """What the exchange log keeps of a relay request: shape, never text."""
    messages = request.get("messages") or []
    return {"run_id": run_id, "model": request.get("model"), "message_roles": [m.get("role") for m in messages],
            "tools": [tool["function"]["name"] for tool in request.get("tools") or []]}


class Relay:
    """The participant's side of the relay: one run, its bearer, the budget read by the study owner."""

    def __init__(self, ctx: Ctx, step: str) -> None:
        ctx.require("acp_token", "research_session_id", "study_id", "enrollment_id", "connection_id")
        self.ctx = ctx
        self.step = step
        self.connection = self._connection_is_the_double()
        session_id = ctx.get("research_session_id")
        self.run_id = str(uuid.uuid4())
        created = ctx.client("participant").post(
            "/api/acp/runs", {"run_id": self.run_id, "session_id": session_id, "research_session_id": session_id},
            bearer=ctx.get("acp_token"))
        self.policy = (_expect(created, (200, 201), step, "creating the managed run failed") or {}).get("policy") or {}
        self.model = str(self.policy.get("model") or "")
        prices = (self.connection.get("model_prices") or {}).get(self.model)
        if not self.model or not prices:
            raise StepFailure("the run policy names no priced model", details={"policy_model": self.model or None},
                              fix_hint="the provider_connection step prices the scenario's agent.model")
        self.price = prices

    def _connection_is_the_double(self) -> Dict[str, Any]:
        """B6: the connection the run resolves points at this run's double, so no call can go elsewhere."""
        port = self.ctx.ensure_stub()
        listing = _expect(self.ctx.client("admin").get("/api/research/provider-connections"), (200,), self.step,
                          "listing the provider connections failed")
        connection = next((item for item in (listing or {}).get("connections", [])
                           if item.get("connection_id") == self.ctx.get("connection_id")), None) or {}
        expected = f"http://host.docker.internal:{port}/v1"
        if connection.get("base_url") != expected or not connection.get("is_active") \
                or connection.get("secret_ref") != self.ctx.scenario.stack.stub_secret_env:
            raise StepFailure(
                "the run's provider connection does not point at this run's model double",
                details={"expected_base_url": expected, "connection": {
                    key: connection.get(key) for key in ("connection_id", "base_url", "is_active", "secret_ref")}},
                fix_hint="rerun from provider_connection so the connection names the double's port")
        return connection

    def send(self, request: Mapping[str, Any], *, timeout: Optional[float] = None) -> HttpResponse:
        body = json.dumps({"run_id": self.run_id, "session_id": self.ctx.get("research_session_id"),
                           "request": request}).encode("utf-8")
        return self.ctx.client("participant").request(
            "POST", RELAY_PATH, body=body, content_type="application/json",
            record_request=_summary(self.run_id, request), bearer=self.ctx.get("acp_token"), timeout=timeout)

    def budget(self) -> Dict[str, int]:
        """The participant's balance as the study owner reads it (``/budget``, micro-USD)."""
        path = f"/api/research/studies/{self.ctx.get('study_id')}/enrollments/{self.ctx.get('enrollment_id')}/budget"
        payload = _expect(self.ctx.client("researcher").get(path), (200,), self.step,
                          "reading the participant's budget failed") or {}
        balance = payload.get("balance") or {}
        if not payload.get("metered") or not balance:
            raise StepFailure("the participant's enrollment has no metered budget", details={"metered": payload.get("metered")},
                              fix_hint="create_study sets default_budget_usd so the arm is metered")
        return {"available": int(balance["available_micro_usd"]), "reserved": int(balance["reserved_micro_usd"]),
                "consumed": int(balance["consumed_micro_usd"]), "calls": int(balance["call_count"])}

    def ledger(self, count: int) -> List[Dict[str, Any]]:
        """The newest ``count`` metered calls, newest first (``/budget/ledger``)."""
        path = (f"/api/research/studies/{self.ctx.get('study_id')}/enrollments/{self.ctx.get('enrollment_id')}"
                f"/budget/ledger?limit={int(count)}")
        payload = _expect(self.ctx.client("researcher").get(path), (200,), self.step,
                          "reading the participant's ledger failed") or {}
        return [{key: entry.get(key) for key in LEDGER_FIELDS} for entry in payload.get("entries") or []]

    def receipts_since(self, before: int) -> List[Dict[str, Any]]:
        assert self.ctx.stub is not None
        return self.ctx.stub.requests_since(before)


def budget_effect(before: Mapping[str, int], after: Mapping[str, int],
                  entry: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """What one call did to the balance: the ledger state of its reservation and the money it moved."""
    if after["calls"] == before["calls"]:
        return {"budget": "none", "charged_micro_usd": 0, "hold_micro_usd": 0,
                "available_before": before["available"], "available_after": after["available"]}
    entry = entry or {}
    return {
        "budget": LEDGER_STATES.get(str(entry.get("state")), f"unknown:{entry.get('state')}"),
        "charged_micro_usd": int(entry.get("charged_micro_usd") or 0),
        "hold_micro_usd": int(entry.get("hold_micro_usd") or 0),
        "available_before": before["available"],
        "available_after": after["available"],
        "ledger_reason": entry.get("resolution_reason"),
        "ledger_upstream_status": entry.get("upstream_status"),
    }


def budget_problems(effect: Mapping[str, Any], budget_header: Optional[str]) -> List[str]:
    """The balance must move by exactly the ledger's charge, and the header must show the balance after the call.

    Since study-hardening issue 20 the header is read after the call was resolved (``research/budget/meter.py``
    ``available_now``): a voided call shows the balance it left untouched, a settled one the balance minus the
    actual charge, a forfeited one the balance minus the hold; before, it was always the balance minus the hold.
    """
    problems = []
    moved = effect["available_before"] - effect["available_after"]
    if effect["budget"] != "open" and moved != effect["charged_micro_usd"]:
        problems.append(f"the balance moved by {moved} micro-USD but the ledger charged {effect['charged_micro_usd']}")
    if budget_header is not None and effect["budget"] not in ("none", "open"):
        shown = int(budget_header) if budget_header.strip().lstrip("-").isdigit() else None
        if shown != effect["available_after"]:
            problems.append(f"{BUDGET_HEADER}={budget_header} is not the balance after the call "
                            f"({effect['available_after']}: {effect['available_before']} before, "
                            f"{effect['charged_micro_usd']} charged)")
    return problems


def receipt_problems(receipt: Mapping[str, Any], *, model: str, scenario_id: str, step_id: str, served: str,
                     tools: int, tool_results: int) -> List[str]:
    """B6 and B2: one call that reached the double, from the backend, as the relay must have built it."""
    expected = {"route": "/v1/chat/completions", "model": model, "stream": False, "scenario": scenario_id,
                "step": step_id, "served": served, "tools_count": tools, "tool_result_count": tool_results,
                "bearer_matches": True}
    return [f"the provider received {key}={receipt.get(key)!r}, expected {value!r}"
            for key, value in expected.items() if receipt.get(key) != value]


# ---------------------------------------------------------------------------
# relay_tool_loop
# ---------------------------------------------------------------------------


def tool_result(call_name: str, call_id: str, variables: Mapping[str, str]) -> Dict[str, Any]:
    """What the runtime would append after running one tool: its JSON result in a ``tool`` message."""
    outputs = {
        "list_files": {"entries": ["notes.txt", "src/"]},
        "read_file": {"path": "notes.txt", "content": f"1|{variables['read_marker']}\n2|{variables['old_text']}\n",
                      "total_lines": 2, "truncated": False},
        "search_files": {"matches": [{"path": "notes.txt", "line": 2, "text": variables["old_text"]}]},
        "replace_text": {"path": "notes.txt", "replacements": 1},
    }
    if call_name not in outputs:
        raise StepFailure(f"the relay-tool-loop scenario calls {call_name!r}, which this harness cannot answer")
    result = {"status": "ok", "tool_name": call_name, "tool_call_id": call_id, **outputs[call_name]}
    return {"role": "tool", "tool_call_id": call_id, "content": json.dumps(result, sort_keys=True)}


def _assistant_message(message: Mapping[str, Any]) -> Dict[str, Any]:
    """The runtime parses each call's arguments and sends them back re-serialised, sorted."""
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        calls.append({"id": call.get("id"), "type": "function", "function": {
            "name": function.get("name"),
            "arguments": json.dumps(json.loads(function.get("arguments") or "{}"), sort_keys=True, default=str)}})
    return {"role": "assistant", "content": message.get("content") or "", "tool_calls": calls}


def relay_tool_loop(ctx: Ctx) -> Dict[str, Any]:
    step = "relay_tool_loop"
    relay = Relay(ctx, step)
    loop = _register(ctx, TOOL_LOOP)
    variables = scenario_variables(TOOL_LOOP, ctx.stub_token)
    tools = [str(name) for name in relay.policy.get("tools") or []]
    if OUTSIDE_POLICY_TOOL in tools:
        raise StepFailure(f"the run policy enables {OUTSIDE_POLICY_TOOL!r}; the refusal check needs a tool it does not")
    definitions = [tool_definition(name) for name in tools]
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": "You are the Code4Me agent working in the participant's workspace."},
        {"role": "user", "content": f"[c4m-scenario:{TOOL_LOOP}] Mark the status line in notes.txt as done."},
    ]
    turns: List[Dict[str, Any]] = []
    budget = relay.budget()
    calls_made = 0
    for scripted in loop.steps:
        before = ctx.stub.request_count() if ctx.stub else 0
        request = {"model": CLIENT_MODEL, "messages": messages, "tools": definitions, "tool_choice": "auto"}
        response = relay.send(request)
        calls_made += 1
        payload = _expect(response, (200,), step, f"the relay refused model turn {scripted.id!r}")
        receipts = relay.receipts_since(before)
        after = relay.budget()
        entry = (relay.ledger(1) or [None])[0]
        tool_results = sum(1 for message in messages if message.get("role") == "tool")
        problems: List[str] = []
        if len(receipts) != 1:
            problems.append(f"{len(receipts)} provider requests for one relay call (B6: every call is counted)")
        else:
            problems += receipt_problems(receipts[0], model=relay.model, scenario_id=TOOL_LOOP, step_id=scripted.id,
                                         served=scripted.kind, tools=len(definitions), tool_results=tool_results)
        message = ((payload or {}).get("choices") or [{}])[0].get("message") or {}
        sent = [(call.get("id"), (call.get("function") or {}).get("name"), (call.get("function") or {}).get("arguments"))
                for call in message.get("tool_calls") or []]
        scripted_calls = [(call.id, call.name, call.arguments) for call in scripted.calls]
        if sent != scripted_calls:
            problems.append(f"the relay changed the tool calls: sent {[c[:2] for c in sent]}, "
                            f"scripted {[c[:2] for c in scripted_calls]} (arguments compared byte for byte)")
        if scripted.text is not None and scripted.text not in str(message.get("content") or ""):
            problems.append("the final answer did not carry the scripted answer token")
        effect = budget_effect(budget, after, entry)
        usage = scripted.usage or (3, 4)
        expected_charge = charge_micro_usd(usage[0], usage[1], relay.price)
        if (effect["budget"], effect["charged_micro_usd"]) != ("settled", expected_charge) \
                or (entry or {}).get("prompt_tokens") != usage[0] or (entry or {}).get("completion_tokens") != usage[1]:
            problems.append(f"metering: expected settled {expected_charge} micro-USD for {usage[0]}+{usage[1]} tokens, "
                            f"got {effect['budget']} {effect['charged_micro_usd']} for "
                            f"{(entry or {}).get('prompt_tokens')}+{(entry or {}).get('completion_tokens')}")
        problems += budget_problems(effect, header(response, BUDGET_HEADER))
        turn = {"step": scripted.id, "served": receipts[0].get("served") if receipts else None,
                "tool_calls": [{"id": call_id, "name": name} for call_id, name, _ in sent],
                "tool_results_sent": tool_results, "provider_model": receipts[0].get("model") if receipts else None,
                "stream": receipts[0].get("stream") if receipts else None, **effect,
                "budget_header": header(response, BUDGET_HEADER)}
        turns.append(turn)
        if problems:
            raise StepFailure(f"model turn {scripted.id!r} through the relay is not what the runtime needs",
                              details={"model": MODEL_DETAILS, "turns": turns, "problems": problems},
                              fix_hint="see problems; the relay is backend/routers/acp/__init__.py:1322-1417 "
                                       "and agents/inference.py")
        budget = after
        if scripted.calls:
            messages.append(_assistant_message(message))
            messages.extend(tool_result(name, call_id, variables) for call_id, name, _ in sent)

    verdicts = (ctx.stub.results if ctx.stub else {}).get(TOOL_LOOP, {})
    scripted_ids = [call.id for scripted in loop.steps for call in scripted.calls]
    forwarded = {call_id: verdicts.get(call_id, {}).get("ok") for call_id in scripted_ids}
    if not all(forwarded.values()):
        raise StepFailure("the provider did not receive every tool result intact through the relay",
                          details={"model": MODEL_DETAILS, "turns": turns, "tool_results_received": forwarded,
                                   "verdicts": {key: value.get("detail") for key, value in verdicts.items()}})

    refusal = _policy_refusal(relay, definitions, messages)
    return {"model": MODEL_DETAILS, "run_id": relay.run_id, "policy_model": relay.model, "policy_tools": tools,
            "relay_calls": calls_made + 1, "provider_requests": calls_made, "turns": turns,
            "tool_results_received": forwarded, "policy_refusal": refusal}


def _policy_refusal(relay: Relay, definitions: List[Dict[str, Any]], messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    """B2: a broader tool set is refused by the relay and never reaches the provider or the ledger."""
    ctx = relay.ctx
    before = ctx.stub.request_count() if ctx.stub else 0
    budget = relay.budget()
    request = {"model": CLIENT_MODEL, "messages": messages, "tool_choice": "auto",
               "tools": [*definitions, tool_definition(OUTSIDE_POLICY_TOOL)]}
    response = relay.send(request)
    after = relay.budget()
    detail = (response.json or {}).get("detail") if isinstance(response.json, dict) else None
    expected_detail = f"Tool {OUTSIDE_POLICY_TOOL!r} is not enabled by the managed run policy"
    observed = {"status": response.status, "detail": detail, "provider_requests": len(relay.receipts_since(before)),
                "budget_calls_added": after["calls"] - budget["calls"],
                "available_change": after["available"] - budget["available"]}
    if (response.status, detail) != (POLICY_REFUSAL_STATUS, expected_detail) or observed["provider_requests"] \
            or observed["budget_calls_added"] or observed["available_change"]:
        raise StepFailure("a request offering a tool outside the run policy was not refused before the provider",
                          details={"model": MODEL_DETAILS, "policy_refusal": observed,
                                   "expected": {"status": POLICY_REFUSAL_STATUS, "detail": expected_detail}},
                          fix_hint="backend/routers/acp/__init__.py:1392 and :1490-1532 (_enforce_inference_tool_policy)")
    return observed


# ---------------------------------------------------------------------------
# relay_provider_errors
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Concern:
    """Something the relay must not do to a participant or to the study's money.

    ``fields`` are the observed fields it judges (documentation: every row pins
    every field of :data:`PINNED`, whatever its concerns).
    """

    description: str
    holds: Callable[[Mapping[str, Any]], bool]
    reference: str
    fields: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Finding:
    """A concern the real relay violates today, recorded instead of failing (``decisions/findings.md``).

    A row lists it in ``Expectation.findings`` and pins what the relay does
    now. While the concern does not hold on that row the finding is reported
    (step details ``findings``) and the step passes; once it holds the step
    fails with :data:`FIXED_MESSAGE`. Only the owner's decision or a fix
    (``e2e/known-findings.json``) lets a candidate through with it open.
    """

    id: str
    #: One sentence a participant-facing person understands.
    title: str
    severity: str
    code: Tuple[str, ...]


CONCERNS: Dict[str, Concern] = {
    "failed_call_not_charged": Concern(
        "a call that failed (an error or unreadable body, no usage) must not cost the participant's budget",
        lambda seen: seen["budget"] in ("voided", "none"),
        "agents/inference.py:959-970 and :1000-1015: meter.resolve_response voids a 200 that is the provider's explicit "
        "error and nothing else (research/budget/usage.py failed_without_output); partial output, usage it cannot "
        "price, or an unreadable body forfeit the hold (research/budget/meter.py; ledger.py:560-583), kept by "
        "issue 20's decision (the provider may have billed)",
        ("budget", "ledger_reason")),
    "not_json_not_labelled_json": Concern(
        "a body that is not JSON must not be labelled application/json",
        lambda seen: not str(seen["content_type"] or "").startswith("application/json"),
        "agents/inference.py:317-326 _relayed_media_type: JSON only for a body that parses, else the provider's own "
        "non-JSON type, else text/plain",
        ("content_type",)),
    "provider_401_not_session_401": Concern(
        "a provider's 401 (the study's key was refused) must not reach the runtime as HTTP 401: the runtime reads a "
        "401 from /api/acp/inference as its own ACP session expiring and re-authenticates through the IDE",
        lambda seen: seen["status"] != 401,
        "agents/inference.py:273-279 and :350-362 answer a provider 401 as 403 provider_auth_failed; "
        "code4me2_agent/runtime_auth.py maps a 401 from the relay to AcpSessionExpired and re-prepares the grant",
        ("status",)),
    "no_secret_or_upstream_in_body": Concern(
        "an answer must not carry the provider key or the upstream address",
        lambda seen: not seen["leaks"],
        "agents/inference.py:_upstream_unreachable (the relay's own 502) and :1000-1020 (upstream bodies relayed)"),
    "no_open_hold": Concern(
        "every hold is resolved by the time the participant has the answer",
        lambda seen: seen["budget"] != "open",
        "agents/inference.py:928-930 (transport) and :966-970: exactly one meter resolution before the response"),
}
#: Checked on every row.
GENERAL_CONCERNS = ("no_secret_or_upstream_in_body", "no_open_hold")

#: The concerns the real relay still violates, keyed by concern. Nothing else may be listed here: every other
#: concern is a hard check. Of decisions/findings.md F1-F3, study-hardening issue 20 fixed F1 for an explicit error,
#: F2 and F3 (hard checks on their rows now: ``Expectation.concerns``); F1 for an unreadable 200 body was kept by
#: decision (outcome unknown, the provider may have billed; no cheaper safe bound) and stays a finding until the
#: owner records a decision in ``e2e/known-findings.json`` or it changes.
FINDINGS: Dict[str, Finding] = {
    "failed_call_not_charged": Finding(
        "relay.failed_200_hold_kept",
        "A model call that failed with an HTTP 200 whose cost the relay cannot tell (an unreadable answer, partial "
        "output without usage, or usage it cannot price) costs the participant the full hold, about 3.3 cents, "
        "although no answer reached them; an error with nothing generated is free since issue 20.",
        "medium",
        ("src/agents/inference.py:966-970", "src/agents/inference.py:1001-1006", "src/research/budget/usage.py:159-204",
         "src/research/budget/meter.py:345", "src/research/budget/ledger.py:560-583")),
}
#: The failure of a row whose recorded finding no longer reproduces.
FIXED_MESSAGE = "finding no longer reproduces: remove it and update the table"
STEP_ID = "relay_provider_errors"

#: The cases that are not scenario steps (they need the provider gone).
UNREACHABLE = "provider-not-listening"


@dataclass(frozen=True)
class Expectation:
    """What the relay answers for one provider behaviour, pinned from runs against the real backend.

    Every field is pinned, including the ones a recorded finding judges: a
    change in either direction fails the row. ``retry_after`` None means no
    header. ``body`` is ``upstream`` (the provider's bytes, unchanged),
    ``provider_error`` (``{"error": <the provider's error object>}``, taken out
    of a 200 body), ``answer`` (the scripted answer) or
    ``relay:<error type>[:<code>]`` (the relay's own error and its code).
    ``findings`` names concerns of :data:`FINDINGS` this row violates today;
    ``concerns`` names concerns this row must hold (hard checks, beside
    :data:`GENERAL_CONCERNS`).
    """

    status: Optional[int]
    content_type: Optional[str]
    retry_after: Optional[str]
    body: str
    budget: Optional[str]
    ledger_reason: Optional[str]
    budget_header: bool
    reference: str
    findings: Tuple[str, ...] = ()
    concerns: Tuple[str, ...] = ()


_PASSED_THROUGH = ("agents/inference.py:350-362 _relay_upstream_failure: a status without a rewrite passes with the "
                   "provider's body and its JSON label (:317-326); meter.resolve_upstream_error voids the hold; the "
                   "budget header is the balance after the void (research/budget/meter.py:177 available_now)")
_RATE_LIMITED = _PASSED_THROUGH + "; Retry-After from the header or 'try again in Ns', clamped 1..120"
#: Provider failures the relay answers in its own words since issue 20 (agents/inference.py:273-292).
_REWRITTEN = ("agents/inference.py:273-292 _PROVIDER_FAILURES and :350-362 _relay_upstream_failure: the relay's own "
              "upstream_error body with the code; the provider's text and the model name are not relayed; voided")
_DAILY_LIMIT = (_REWRITTEN + "; a 429 is rewritten only with X-RateLimit-Remaining 0, an epoch reset (ms or s) more "
                "than 600 s ahead and no retry hint (:294-314 _rate_limit_resets_late; the scenario serves the epoch "
                "reset 24 h ahead, reset_in_seconds)")
_EXPLICIT_ERROR = ("agents/inference.py:959-970 and :1007-1015: a 200 that is the provider's explicit error and nothing "
                   "else (research/budget/usage.py failed_without_output) is answered as {\"error\": <that object>} "
                   "with the error's code if 400-599, else 502; the meter voids the hold, reason upstream_error_body")
_PARTWAY = ("agents/inference.py:257-271 and :1001-1006: a 200 carrying the provider's error after it generated output "
            "or reported usage is charged (usage settled, else the hold forfeited) and answered 424 "
            "provider_failed_partway, outside every runtime's retry set; the partial output is not relayed")
_UNREADABLE = ("agents/inference.py:966-970 meter.resolve_response finds no usage in an unreadable 200 body and "
               "forfeits the hold (research/budget/meter.py:345, 289; kept by issue 20's decision); the body passes "
               "with its own non-JSON type, else text/plain (:317-326)")


def _upstream_error(status: int, *, retry_after: Optional[str] = None) -> Expectation:
    return Expectation(status, "application/json", retry_after, "upstream", "voided", "upstream_status", True,
                       _RATE_LIMITED if status == 429 else _PASSED_THROUGH)


def _rewritten(status: int, code: str, *, reference: str = _REWRITTEN, concerns: Tuple[str, ...] = ()) -> Expectation:
    return Expectation(status, "application/json", None, f"relay:upstream_error:{code}", "voided", "upstream_status",
                       True, reference, concerns=concerns)


def _explicit_error(body: str) -> Expectation:
    """F1 (a), fixed by issue 20: a failed call is free, and the participant gets an error, not a 200."""
    return Expectation(502, "application/json", None, body, "voided", "upstream_error_body", True, _EXPLICIT_ERROR,
                       concerns=("failed_call_not_charged",))


def _failed_partway(budget: str, ledger_reason: str, *findings: str) -> Expectation:
    """Issue 20's review round: a 200 error after output or usage is charged and never repeated (424)."""
    return Expectation(424, "application/json", None, "relay:upstream_error:provider_failed_partway", budget,
                       ledger_reason, True, _PARTWAY, findings=findings)


def _unreadable(content_type: str) -> Expectation:
    """F1 (b), kept by decision: the hold is forfeited (a finding); F3 fixed: never labelled JSON (a hard check)."""
    return Expectation(200, content_type, None, "upstream", "forfeited", "usage_missing", True, _UNREADABLE,
                       findings=("failed_call_not_charged",), concerns=("not_json_not_labelled_json",))


#: Pinned from the real relay after study-hardening issue 20 (evidence/20-provider-errors.md "relay after", and
#: the backend layer of issue 21); a row issue 20 deliberately kept is pinned as it was.
EXPECTATIONS: Dict[str, Expectation] = {
    "openrouter-400-context-length": _upstream_error(400),
    # F2 fixed: never a 401 the runtime would read as its own sign-in expiring.
    "openrouter-401-invalid-key": _rewritten(403, "provider_auth_failed", concerns=("provider_401_not_session_401",)),
    "openrouter-401-user-not-found-captured": _rewritten(403, "provider_auth_failed",
                                                         concerns=("provider_401_not_session_401",)),
    # The study's provider account is empty: 402 in the relay's words, told apart from the participant's own budget.
    "openrouter-402-insufficient-credits": _rewritten(402, "provider_credits_exhausted"),
    "gateway-402-quota-exhausted": _rewritten(402, "provider_credits_exhausted"),
    "openrouter-403-moderation": _upstream_error(403),
    # F4 at the relay: a model that is gone is a refusal (403), which no runtime retries or asks to resend.
    "openrouter-404-no-endpoints": _rewritten(403, "model_unavailable"),
    "openrouter-408-timeout": _upstream_error(408),
    "openrouter-429-rate-limited": _upstream_error(429, retry_after="1"),
    "openrouter-429-free-daily-limit": _rewritten(403, "provider_limit_reached", reference=_DAILY_LIMIT),
    "opencode-go-429-usage-limit-captured": _upstream_error(429),
    "openrouter-500-internal": _upstream_error(500),
    "openrouter-502-provider-error": _upstream_error(502),
    "openrouter-503-no-provider": _upstream_error(503),
    # F1 (a) fixed: an error with nothing generated is free (a top-level error body is already the relayed shape).
    "openrouter-200-top-level-error": _explicit_error("upstream"),
    # The review round: an error after output or usage is charged and answered 424, its partial output dropped.
    # With usage the call settles at it; partial output without usage, or usage the ledger cannot price, keeps
    # the hold (F1 (b), a recorded finding).
    "openrouter-200-choice-error": _failed_partway("forfeited", "usage_missing", "failed_call_not_charged"),
    "openrouter-200-error-with-usage": _failed_partway("settled", "settled"),
    "openrouter-200-error-cost-only-usage": _failed_partway("forfeited", "usage_missing", "failed_call_not_charged"),
    "openrouter-200-error-responses-usage": _failed_partway("forfeited", "usage_missing", "failed_call_not_charged"),
    # F1 (b): an unreadable 200 still costs the hold (a recorded finding); F3 fixed on all three.
    "malformed-truncated-json": _unreadable("text/plain; charset=utf-8"),
    "malformed-empty-body": _unreadable("text/plain; charset=utf-8"),
    "malformed-html": _unreadable("text/html; charset=utf-8"),
    "answer": Expectation(200, "application/json", None, "answer", "settled", "settled", True,
                          "agents/inference.py:966-970 meter.resolve_response settles the provider's usage at the "
                          "connection's price (research/budget/meter.py, pricing.py); the header shows the balance "
                          "minus the actual charge"),
    UNREACHABLE: Expectation(502, "application/json", None, "relay:upstream_unavailable", "voided",
                             "transport:ConnectError", False,
                             "agents/inference.py:928-930 and _upstream_unreachable (the relay's own 502, no budget header); "
                             "a connect-phase error is voided (research/budget/meter.py)"),
}
PINNED = ("status", "content_type", "retry_after", "body", "budget", "ledger_reason", "budget_header")


def expected_body(scripted: Step) -> Optional[bytes]:
    """The bytes the provider sent for a faulted step (None for an answer)."""
    if not scripted.faults:
        return None
    fault = scripted.faults[0]
    if fault.fixture is not None:
        return fault.fixture.body
    return MALFORMED_BODIES[str(fault.malformed)][1]


def provider_error(upstream: Optional[bytes]) -> Optional[Dict[str, Any]]:
    """The provider's explicit error object in a 200 body: top level first, then a choice (usage.py explicit_error)."""
    try:
        parsed = json.loads(upstream) if upstream else None
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    if isinstance(parsed.get("error"), dict):
        return parsed["error"]
    for choice in parsed.get("choices") if isinstance(parsed.get("choices"), list) else []:
        if isinstance(choice, dict) and isinstance(choice.get("error"), dict):
            return choice["error"]
    return None


def body_kind(response: HttpResponse, upstream: Optional[bytes], answer: Optional[str]) -> str:
    if upstream is not None and response.text.encode("utf-8") == upstream:
        return "upstream"
    if answer is not None and isinstance(response.json, dict):
        content = ((response.json.get("choices") or [{}])[0].get("message") or {}).get("content")
        if content == answer:
            return "answer"
    explicit = provider_error(upstream)
    if explicit is not None and response.json == {"error": explicit}:
        return "provider_error"
    error = response.json.get("error") if isinstance(response.json, dict) else None
    if isinstance(error, dict) and error.get("type"):
        code = error.get("code")
        return f"relay:{error['type']}" + (f":{code}" if isinstance(code, str) and code else "")
    return "other"


def judge(case: str, seen: Mapping[str, Any], expectation: Expectation) -> Tuple[List[Dict[str, str]], List[str]]:
    """One row: its failed checks, and the recorded findings (by concern) that reproduce on it.

    A failure is a changed pinned field (``changed``), a hard concern that does
    not hold (``wrong``) or a recorded finding that no longer reproduces
    (``fixed``). A recorded finding that reproduces is no failure.
    """
    failures = []
    reproduced: List[str] = []
    for field in PINNED:
        expected = getattr(expectation, field)
        if seen.get(field) != expected:
            failures.append({"case": case, "kind": "changed", "check": field,
                             "message": f"{field}: pinned {expected!r}, the relay now gives {seen.get(field)!r}",
                             "reference": expectation.reference})
    for name in expectation.findings:
        concern = CONCERNS[name]
        if concern.holds(seen):
            failures.append({"case": case, "kind": "fixed", "check": name, "finding": FINDINGS[name].id,
                             "message": f"{FIXED_MESSAGE} ({FINDINGS[name].id}: {concern.description})",
                             "reference": concern.reference})
        else:
            reproduced.append(name)
    for name in (*GENERAL_CONCERNS, *expectation.concerns):
        concern = CONCERNS[name]
        if not concern.holds(seen):
            failures.append({"case": case, "kind": "wrong", "check": name, "message": concern.description,
                             "reference": concern.reference})
    return failures, reproduced


def finding_records(reproduced: Mapping[str, List[str]]) -> List[Dict[str, Any]]:
    """The step's ``findings``: one record per reproduced finding (G1 shape), in :data:`FINDINGS` order."""
    records = []
    for name, finding in FINDINGS.items():
        cases = reproduced.get(name) or []
        if cases:
            records.append({"id": finding.id, "title": finding.title, "severity": finding.severity,
                            "where": {"leg": "backend", "step": STEP_ID, "check": name},
                            "code": list(finding.code), "cases": list(cases)})
    return records


def _observe(relay: Relay, request: Mapping[str, Any], budget: Mapping[str, int], *, upstream: Optional[bytes],
             answer: Optional[str], timeout: Optional[float] = None) -> Tuple[Dict[str, Any], HttpResponse, Dict[str, int]]:
    before = relay.ctx.stub.request_count() if relay.ctx.stub else 0
    response = relay.send(request, timeout=timeout)
    receipts = relay.receipts_since(before)
    after = relay.budget()
    entry = (relay.ledger(1) or [None])[0] if after["calls"] != budget["calls"] else None
    effect = budget_effect(budget, after, entry)
    content_type = header(response, "Content-Type")
    port = relay.ctx.stub.port if relay.ctx.stub else None
    needles = {"provider key": relay.ctx.scenario.stack.stub_secret_value, "upstream host": "host.docker.internal",
               "upstream address": f"127.0.0.1:{port}"}
    seen = {
        "status": response.status,
        "content_type": content_type,
        "retry_after": header(response, "Retry-After"),
        "body": body_kind(response, upstream, answer),
        "budget_header": header(response, BUDGET_HEADER) is not None,
        "budget_header_value": header(response, BUDGET_HEADER),
        **effect,
        "ledger_reason": effect.get("ledger_reason"),
        "provider_requests": len(receipts),
        "served": receipts[0].get("served") if len(receipts) == 1 else None,
        "receipt": receipts[0] if len(receipts) == 1 else None,
        "leaks": sorted(name for name, needle in needles.items() if needle and needle in response.text),
    }
    return seen, response, after


def relay_provider_errors(ctx: Ctx) -> Dict[str, Any]:
    step = STEP_ID
    relay = Relay(ctx, step)
    errors = _register(ctx, PROVIDER_ERRORS)
    missing = sorted({scripted.id for scripted in errors.steps} ^ (set(EXPECTATIONS) - {UNREACHABLE}))
    if missing:
        raise StepFailure("the relay-provider-errors scenario and the pinned table disagree",
                          details={"cases_without_both": missing})
    rows: List[Dict[str, Any]] = []
    failures: List[Dict[str, str]] = []
    reproduced: Dict[str, List[str]] = {}
    budget = relay.budget()
    for index, scripted in enumerate(errors.steps):
        messages: List[Dict[str, Any]] = [
            {"role": "user", "content": f"[c4m-scenario:{PROVIDER_ERRORS}] Answer once the provider recovers."}]
        if index:
            # The previous step's text as an earlier answer selects this step (doubles/scenario.py next_step).
            messages += [{"role": "assistant", "content": errors.steps[index - 1].text},
                         {"role": "user", "content": "Try again."}]
        seen, _, budget = _observe(relay, {"model": CLIENT_MODEL, "messages": messages}, budget,
                                   upstream=expected_body(scripted), answer=scripted.text if not scripted.faults else None)
        served = scripted.faults[0].label if scripted.faults else scripted.kind
        receipt = seen.pop("receipt")
        problems = [] if seen["provider_requests"] == 1 else [
            f"{seen['provider_requests']} provider requests for one relay call (B6: every call is counted)"]
        if receipt is not None:
            problems += receipt_problems(receipt, model=relay.model, scenario_id=PROVIDER_ERRORS, step_id=scripted.id,
                                         served=served, tools=0, tool_results=0)
        expectation = EXPECTATIONS[scripted.id]
        if expectation.budget == "settled" and scripted.usage:
            charge = charge_micro_usd(scripted.usage[0], scripted.usage[1], relay.price)
            if seen["charged_micro_usd"] != charge:
                problems.append(f"settled {seen['charged_micro_usd']} micro-USD, the usage costs {charge}")
        problems += budget_problems(seen, seen["budget_header_value"])
        failures += [{"case": scripted.id, "kind": "harness", "check": "provider", "message": problem,
                      "reference": "B6"} for problem in problems]
        row_failures, row_findings = judge(scripted.id, seen, expectation)
        failures += row_failures
        for name in row_findings:
            reproduced.setdefault(name, []).append(scripted.id)
        rows.append({"case": scripted.id, **seen, "findings": [FINDINGS[name].id for name in row_findings]})

    seen = _unreachable(relay, budget)
    failures += [{"case": UNREACHABLE, "kind": "harness", "check": "provider", "reference": "B6",
                  "message": f"{seen['provider_requests']} provider requests while the provider was down"}] \
        if seen["provider_requests"] else []
    row_failures, row_findings = judge(UNREACHABLE, seen, EXPECTATIONS[UNREACHABLE])
    failures += row_failures
    for name in row_findings:
        reproduced.setdefault(name, []).append(UNREACHABLE)
    rows.append({"case": UNREACHABLE, **seen, "findings": [FINDINGS[name].id for name in row_findings]})

    details = {"model": MODEL_DETAILS, "run_id": relay.run_id, "policy_model": relay.model,
               "relay_calls": len(rows), "provider_requests": sum(row["provider_requests"] for row in rows),
               "table": rows, "failures": failures, "findings": finding_records(reproduced)}
    if failures:
        counts = {kind: sum(1 for item in failures if item["kind"] == kind)
                  for kind in ("changed", "fixed", "wrong", "harness")}
        raise StepFailure(
            f"{len(failures)} check(s) failed across {len(rows)} provider behaviours ({counts['changed']} changed "
            f"from the pinned table, {counts['fixed']} recorded finding(s) no longer reproducing, {counts['wrong']} "
            f"wrong for a participant or the study's budget, {counts['harness']} unexpected provider traffic)",
            details=details,
            fix_hint="each failure names the relay code that decides it; 'changed': the relay's answer differs "
                     "from the pinned table (update the table when the change is intended); 'fixed': " + FIXED_MESSAGE
                     + " (relay_steps.FINDINGS and the row's findings); 'wrong': must never happen")
    return details


def _unreachable(relay: Relay, budget: Mapping[str, int]) -> Dict[str, Any]:
    """A provider that is not listening at all: the double is stopped for one call, then restarted on its port."""
    ctx = relay.ctx
    assert ctx.stub is not None
    port, host = int(ctx.stub.port or 0), ctx.scenario.stack.stub_host
    request = {"model": CLIENT_MODEL, "messages": [
        {"role": "user", "content": f"[c4m-scenario:{PROVIDER_ERRORS}] Is anyone there?"}]}
    ctx.stub.stop()
    try:
        seen, _, _ = _observe(relay, request, budget, upstream=None, answer=None)
    finally:
        ctx.stub.start(port, host=host)
    seen.pop("receipt")
    return seen
