"""The chain's scenario chats: what the shipped runtime does with each model or edge failure.

:data:`EXPECTATIONS` is the one table. A row names a chat (``id``), the model double's scenario
its prompt selects with ``[c4m-scenario:<model>]``, the edge rules the driver arms before the
prompt, and what reaches the participant: how many model requests arrive, an answer (which of
the model's text steps) or an error (its wording family, and the HTTP status and attempt count
where the text carries them), and the stop reason. The rows were pinned on 2026-12-19 by running
the chain against the runtime and proxy built from this branch (evidence:
``.agent/runs/2026-12-19-readiness-test-platform/evidence/03-chain/``) and by reading the code
that produces them:

* retries, ``src/code4me2_agent/adapters.py``: ``RetryPolicy`` (4 attempts within 60 s, statuses
  408, 409, 429, 500, 502, 503, 504; 52x and 4xx refusals are not retried) and
  ``_classify_managed_error`` (an error without an HTTP status is retried only when the backend
  client marked it ``transient``);
* the backend client, ``runtime_auth.py`` ``authorized_json_request`` (since study-hardening
  issue 20): an HTTP error becomes ``AcpAuthorizationFailure(status_code=n)``; a 2xx body that is
  not JSON an ``AcpUnreadableResponse`` (not transient: the relay charged the hold); a connection
  closed before the answer arrived (``http.client.HTTPException``, ``ConnectionError``) an
  ``AcpTransportFailure``, transient and retried;
* the text the participant reads, ``adapters.py`` ``_provider_error_text``: a status with a code
  the relay names (``provider_auth_failed``, ``model_unavailable``, ``provider_credits_exhausted``,
  ``provider_limit_reached``) its own sentence ("The study's ... (HTTP n: code)", "Sending the
  message again will not help"); 401/402/403/404 "The model service refused this request (HTTP
  n[: code])" with "Sending the message again is unlikely to help"; any other status "I couldn't
  reach the model service (HTTP n after k attempts)"; an unreadable answer "I couldn't read the
  model service's answer (k attempts)"; no status "I couldn't reach the model service (<cause>;
  k attempts)"; the last three end with "please send your message again";
* stop reasons, ``_stop_reason_from_finish`` (``length`` is ``max_tokens``) and
  ``acp_runtime._acp_stop_reason``: a failed turn ends with ``end_turn``, its cause in
  ``_meta.code4me2.adapterStopReason`` (``error``);
* the relay, ``src/agents/inference.py`` since issue 20 (mirrored by ``chain.fakes.relay_answer``):
  a provider 401 / 402 / 404 / daily-limit 429 is answered in the relay's own words (403
  ``provider_auth_failed``, 402 ``provider_credits_exhausted``, 403 ``model_unavailable``, 403
  ``provider_limit_reached``); a 200 carrying an explicit error is answered as that error; any
  other status and body pass through, labelled JSON only when they are JSON, with ``Retry-After``
  on a 429;
* the verify-first note (``adapters.py`` ``_VERIFY_NUDGE``, ``emit_answer=False``, dcf4b2d) and
  the self-review side call after a turn that changed files (``_stop_gate``), which is why
  ``verify-first-single-answer`` costs four model requests and shows only the second answer.

Where the runtime's behaviour is wrong for a participant the row states the right behaviour, the
check fails, and ``wrong_for_participant`` says why. Such a behaviour can be a recorded finding
instead (:data:`FINDINGS`): its row pins what the runtime does, the check that judges the right
behaviour is replaced by ``pinned_finding``, which passes while the finding reproduces (the report
lists it under ``findings``) and fails with :data:`FIXED_MESSAGE` once it no longer does, so a fix
cannot go unnoticed. F4-F6 of the run's ``decisions/findings.md`` were such findings until
study-hardening issue 20 fixed them in the runtime (and F4 also at the relay); their rows now pin
the fixed behaviour and their checks (``no_futile_resend_advice``, ``lost_response_handled``,
``no_rejected_wording``) are hard checks again. The owner decided that a 524 is shown, not retried
(SPEC decision, 2026-12-19).

The checks every chat gets, old and new (:func:`invariants`): exactly one final answer or error;
every tool call the model issued got a result, or the turn ended with an error the participant
can see; the turn ended inside its bound; no raw HTML page or provider error body in the chat.
They are never findings.
Reports keep metadata only: the participant's text is read here and never written out, except an
excerpt of the runtime's own error sentence.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from doubles import scenario as engine

from . import fakes

ANSWER, ERROR = "answer", "error"
#: The runtime's wording families (``adapters.py`` ``_provider_error_text``): "refused", "could not reach",
#: and since issue 20 the relay-named failures ("The study's ...") and "could not read".
REFUSED, UNREACHABLE = "refused", "could not reach"
NAMED, UNREADABLE = "named failure", "could not read"
#: The runtime's advice to resend; futile when the cause never goes away.
RESEND_ADVICE = "please send your message again"
#: Every edge rule a scenario arms applies to the model-call path only.
INFERENCE_PATH = "/api/acp/inference"
#: The failure of a ``pinned_finding`` check whose finding no longer reproduces.
FIXED_MESSAGE = "finding no longer reproduces: remove it and update the table"
#: How the runtime prefixes a failure without an HTTP status (``adapters.py`` ``_classify_managed_error``), and
#: how its own sentences start (``runtime_auth.py`` ``authorized_json_request``); anything else is raw exception text.
_MANAGED_FAILURE = "The managed model request failed: "
#: Since issue 20 the runtime also names a transport failure in its own words, lower-cased inside the parentheses
#: (``runtime_auth.py`` ``AcpTransportFailure``: "the Code4Me server could not be reached", "... did not answer in
#: time", "the connection to the Code4Me server closed before its answer arrived").
_RUNTIME_SENTENCES = ("Code4Me ", "The Code4Me ", "the Code4Me ", "the connection to the Code4Me server ")
#: Other runtime texts that end a turn instead of an answer (``adapters.py``).
OTHER_FAILURES = ("The model returned an unreadable response", "The model returned an empty response twice",
                  "The model request failed:", "The fake provider stopped before returning a final answer")
_REFUSED_AT = "The model service refused this request ("
_UNREACHABLE_AT = "I couldn't reach the model service ("
_UNREADABLE_AT = "I couldn't read the model service's answer ("
#: The runtime's sentences for the failures the relay names (``adapters.py`` ``_NAMED_PROVIDER_FAILURES``, and the
#: review round's ``provider_failed_partway``, which says sending again may work).
_NAMED_AT = ("The model service stopped part-way through its answer (",
             "The study's model service did not accept the study's access key; this is not a problem with your "
             "sign-in (",
             "The study's model is not available from the model service (",
             "The study's account with the model service has run out of credit; this is not your own study budget (",
             "The study's model service has reached its usage limit for now (")
_NAMED_TEXT = re.compile(r"HTTP (\d+): ([a-z_]+)\)")
_UNREADABLE_TEXT = re.compile(r"(\d+) attempts?\)")
_REFUSED_TEXT = re.compile(r"HTTP (\d+)(?:: [^)]*)?\)")
_UNREACHABLE_STATUS = re.compile(r"HTTP (\d+) after (\d+) attempts?\)")
_UNREACHABLE_OTHER = re.compile(r"(.*?); (\d+) attempts?\)", re.S)
#: What a raw page or provider body looks like in a chat.
_RAW_MARKUP = (("html", re.compile(r"<!doctype|<html|<head\b|<body\b|<title>", re.I)),
               ("provider error body", re.compile(r"\{\s*\"error\"\s*:")))


@dataclass(frozen=True)
class Finding:
    """A behaviour of the shipped runtime that is wrong for a participant, recorded instead of failing.

    ``concern`` is the check of :func:`judge` that states the right behaviour; it fails today.
    """

    id: str
    #: One sentence a participant-facing person understands.
    title: str
    severity: str
    concern: str
    code: Tuple[str, ...]


#: Recorded findings of the runtime: none. F4-F6 of decisions/findings.md (runtime.model_gone_advises_resend,
#: runtime.lost_response_not_retried, runtime.unreadable_body_called_rejected) were fixed by study-hardening issue 20;
#: their rows pin the fixed behaviour with hard checks. They reach participants with the next runtime release.
FINDINGS: Dict[str, Finding] = {}


@dataclass(frozen=True)
class Expectation:
    """One scenario chat and what the shipped runtime must do with it."""

    id: str
    #: The model double's scenario the prompt selects (the shared pack or ``chain-*.json``).
    model: str
    #: Model requests that reach the model through the relay.
    model_requests: int
    outcome: str
    #: ANSWER: the model's text step the participant sees.
    answer_step: Optional[str] = None
    #: ERROR: REFUSED, UNREACHABLE, NAMED or UNREADABLE.
    wording: Optional[str] = None
    #: ERROR: the HTTP status the text names (None: it names none).
    status: Optional[int] = None
    #: ERROR, NAMED: the relay's code the text names.
    code: Optional[str] = None
    #: ERROR, UNREACHABLE: the attempt count the text names.
    attempts: Optional[int] = None
    #: ``PromptResponse.stopReason``.
    stop_reason: str = "end_turn"
    #: ``PromptResponse._meta.code4me2.adapterStopReason``.
    adapter_stop_reason: str = "end_turn"
    #: ``doubles.edge.Rule`` fields armed on :data:`INFERENCE_PATH` before the prompt, in order.
    edge: Tuple[Mapping[str, Any], ...] = ()
    #: Edge actions on the model-call path (None: every model request passed, ``{"pass": n}``).
    edge_actions: Optional[Mapping[str, int]] = None
    #: After the edge answered 524: the status the origin finished with.
    late_upstream_status: Optional[int] = None
    #: Why the runtime's current behaviour fails a check of this row (empty: it should pass).
    wrong_for_participant: str = ""
    #: A :data:`FINDINGS` id this row shows today: pinned as observed and reported, not failed.
    finding: Optional[str] = None
    evidence: str = ""

    def expected_edge_actions(self) -> Dict[str, int]:
        return dict(self.edge_actions) if self.edge_actions is not None else {"pass": self.model_requests}


def _table(*rows: Expectation) -> Dict[str, Expectation]:
    table: Dict[str, Expectation] = {}
    for row in rows:
        if row.id in table:
            raise ValueError(f"duplicate scenario {row.id!r}")
        if row.finding is not None and row.finding not in FINDINGS:
            raise ValueError(f"scenario {row.id!r} names {row.finding!r}, which is not a recorded finding")
        table[row.id] = row
    return table


_FAILED = dict(stop_reason="end_turn", adapter_stop_reason="error")

EXPECTATIONS: Dict[str, Expectation] = _table(
    Expectation("verify-first-single-answer", "verify-first-single-answer", 4, ANSWER, answer_step="second-answer",
                evidence="write_file, first answer (held: _VERIFY_NUDGE with emit_answer=False), second answer, then "
                         "the self-review side call (the turn changed a file); only the second answer is shown"),
    Expectation("provider-429-then-ok", "provider-429-then-ok", 2, ANSWER, answer_step="answer",
                evidence="429 is in RetryPolicy.retry_statuses; the managed path backs off 0.5-1 s (Retry-After unused)"),
    Expectation("provider-5xx-burst", "provider-5xx-burst", 3, ANSWER, answer_step="answer",
                evidence="502 and 503 are retried; the third attempt answers"),
    Expectation("provider-402-quota", "provider-402-quota", 1, ERROR, wording=NAMED, status=402,
                code="provider_credits_exhausted", **_FAILED,
                evidence="the relay answers a provider 402 as 402 provider_credits_exhausted (issue 20); the runtime "
                         "names the study's empty account, not the participant's budget, and does not retry (M16)"),
    Expectation("provider-403-refused", "provider-403-refused", 1, ERROR, wording=REFUSED, status=403, **_FAILED,
                evidence="403 is refused and not retried (only a 401 re-authenticates)"),
    Expectation("provider-404-model-gone", "provider-404-model-gone", 1, ERROR, wording=NAMED, status=403,
                code="model_unavailable", **_FAILED,
                evidence="F4 fixed (issue 20): the relay answers a provider 404 as 403 model_unavailable, which no "
                         "runtime retries; the runtime says the study's model is not available and that sending again "
                         "will not help (M20); a raw 404 would read 'refused' (M21), never 'send again'"),
    Expectation("truncated-length", "truncated-length", 1, ANSWER, answer_step="cut-off", stop_reason="max_tokens",
                adapter_stop_reason="max_tokens",
                evidence="finish_reason length is max_tokens; the cut-off continuation note is headless-only "
                         "(config.autonomous) and needs a tool run, so the cut answer is shown as it came"),
    Expectation("reasoning-fields", "reasoning-fields", 2, ANSWER, answer_step="answer",
                evidence="reasoning travels as thoughts, never in the agent message"),
    Expectation("malformed-tool-arguments", "malformed-tool-arguments", 3, ANSWER, answer_step="answer",
                evidence="invalid JSON arguments get an invalid_arguments tool result; the model then calls again"),
    Expectation("parallel-tool-calls", "parallel-tool-calls", 2, ANSWER, answer_step="answer",
                evidence="both calls run (read-only, parallel-safe) and both results go back in one request"),
    Expectation("provider-malformed-body", "provider-malformed-body", 1, ERROR, wording=UNREADABLE, status=None,
                attempts=1, **_FAILED,
                evidence="F6 fixed (issue 20): the relay passes the cut-off 200 body on as text/plain (F3); the "
                         "runtime raises AcpUnreadableResponse, not transient (the relay charged the hold), and says "
                         "it could not read the answer, never 'rejected' (M2)"),
    Expectation("edge-524-timeout", "chain-edge-slow-answer", 1, ERROR, wording=UNREACHABLE, status=524, attempts=1,
                **_FAILED, edge=({"mode": "timeout", "count": 1, "timeout_seconds": 1.0},),
                edge_actions={"timeout": 1}, late_upstream_status=200,
                evidence="524 is not in RetryPolicy.retry_statuses: shown, not retried (owner decision); the origin "
                         "still finishes the model call after the edge answered"),
    Expectation("edge-502-burst", "chain-edge-answer", 1, ANSWER, answer_step="answer",
                edge=({"mode": "status", "fixture": "edge/cloudflare-502", "count": 2},),
                edge_actions={"status": 2, "pass": 1},
                evidence="the edge's own 502 page is retried like any 502; the model sees only the third attempt"),
    Expectation("edge-drop-response", "chain-edge-answer", 2, ANSWER, answer_step="answer",
                edge=({"mode": "drop_response", "count": 1},), edge_actions={"drop_response": 1, "pass": 1},
                evidence="F5 fixed (issue 20): the backend answered (the model request was made and metered), the "
                         "edge dropped the answer; the closed connection is an AcpTransportFailure, transient, so the "
                         "runtime retries and the second model request's answer is shown once (a repeated call the "
                         "relay charges again, the contract's decision)"),
)


def select(spec: str) -> List[Expectation]:
    """``all`` (table order), ``none``, or a comma list of ids (in the order given)."""
    text = (spec or "").strip()
    if text == "all":
        return list(EXPECTATIONS.values())
    if text == "none":
        return []
    wanted = [item.strip() for item in text.split(",") if item.strip()]
    unknown = [item for item in wanted if item not in EXPECTATIONS]
    if unknown or not wanted:
        raise ValueError(f"unknown scenario(s) {', '.join(unknown) or repr(spec)}; "
                         f"use all, none or a comma list of: {', '.join(EXPECTATIONS)}")
    return [EXPECTATIONS[item] for item in dict.fromkeys(wanted)]


def values_for(model_id: str, tag: str) -> Dict[str, str]:
    """A model scenario's variables for one run: every ``*_token`` unique, everything else its sample."""
    return {name: (f"C4M-{name.upper().replace('_', '-')}-{tag}" if name.endswith("_token") else sample)
            for name, sample in fakes.model_samples(model_id).items()}


def load_models(rows: Iterable[Expectation], tag: Optional[str] = None) -> Dict[str, engine.Scenario]:
    """The model scenarios the rows select, loaded with this run's values."""
    tag = tag or secrets.token_hex(4).upper()
    return {row.model: fakes.model_scenario(row.model, values_for(row.model, tag)) for row in rows}


def prompt_for(row: Expectation) -> str:
    """The participant's message: the marker selects the model; the id keeps each chat's first message unique."""
    return f"[c4m-scenario:{row.model}] Chain scenario {row.id}: please answer."


def never_recovers(model: engine.Scenario) -> bool:
    """A step of the model fails on every attempt (``"attempts": "all"``): sending again cannot help."""
    return any(fault.attempts is None for step in model.steps for fault in step.faults)


# ---------------------------------------------------------------------------
# What the participant saw
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ErrorMessage:
    """A runtime error sentence in the chat (its own words, never the model's)."""

    family: str
    status: Optional[int]
    attempts: Optional[int]
    excerpt: str
    #: UNREACHABLE without a status: what the parentheses name instead of a status.
    cause: Optional[str] = None
    #: NAMED: the relay's code the text names.
    code: Optional[str] = None


def errors_in(text: str) -> List[ErrorMessage]:
    """Every runtime error sentence in ``text``, in order."""
    found: List[Tuple[int, ErrorMessage]] = []
    for start in _positions(text, _REFUSED_AT):
        rest = text[start + len(_REFUSED_AT):]
        match = _REFUSED_TEXT.match(rest)
        found.append((start, ErrorMessage(REFUSED, int(match.group(1)) if match else None, None,
                                          _excerpt(text[start:]))))
    for prefix in _NAMED_AT:
        for start in _positions(text, prefix):
            match = _NAMED_TEXT.match(text[start + len(prefix):])
            found.append((start, ErrorMessage(NAMED, int(match.group(1)) if match else None, None,
                                              _excerpt(text[start:]), code=match.group(2) if match else None)))
    for start in _positions(text, _UNREADABLE_AT):
        match = _UNREADABLE_TEXT.match(text[start + len(_UNREADABLE_AT):])
        found.append((start, ErrorMessage(UNREADABLE, None, int(match.group(1)) if match else None,
                                          _excerpt(text[start:]))))
    for start in _positions(text, _UNREACHABLE_AT):
        rest = text[start + len(_UNREACHABLE_AT):]
        with_status = _UNREACHABLE_STATUS.match(rest)
        other = None if with_status else _UNREACHABLE_OTHER.match(rest)
        status = int(with_status.group(1)) if with_status else None
        attempts = int(with_status.group(2)) if with_status else (int(other.group(2)) if other else None)
        cause = " ".join(other.group(1).split()) if other else None
        found.append((start, ErrorMessage(UNREACHABLE, status, attempts, _excerpt(text[start:]), cause)))
    for phrase in OTHER_FAILURES:
        for start in _positions(text, phrase):
            found.append((start, ErrorMessage("other", None, None, _excerpt(text[start:]))))
    return [message for _, message in sorted(found, key=lambda item: item[0])]


def _positions(text: str, needle: str) -> List[int]:
    positions, start = [], text.find(needle)
    while start >= 0:
        positions.append(start)
        start = text.find(needle, start + 1)
    return positions


def _excerpt(text: str, limit: int = 240) -> str:
    sentence = " ".join(text.split())
    end = sentence.find("message again.")
    sentence = sentence[: end + len("message again.")] if 0 <= end < limit else sentence
    return sentence if len(sentence) <= limit else sentence[: limit - 3] + "..."


def raw_cause(error: ErrorMessage) -> bool:
    """The error names an exception's own text instead of one of the runtime's sentences."""
    if error.cause is None:
        return False
    inner = error.cause[len(_MANAGED_FAILURE):] if error.cause.startswith(_MANAGED_FAILURE) else error.cause
    return not inner.startswith(_RUNTIME_SENTENCES)


def shown_steps(text: str, model: engine.Scenario) -> Dict[str, int]:
    """How often each of the model's text steps appears in the chat (only those that do)."""
    counts = {step.id: text.count(step.text.strip()) for step in model.steps if step.text and step.text.strip()}
    return {step_id: count for step_id, count in counts.items() if count}


# ---------------------------------------------------------------------------
# Judging one chat
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Turn:
    """What one chat turn did. ``text`` is what the participant saw; it never leaves the process."""

    text: str
    seconds: float
    bound: float
    ended: bool
    stop_reason: Optional[str] = None
    adapter_stop_reason: Optional[str] = None
    #: Why no prompt response arrived in the bound, or the JSON-RPC error that ended the prompt.
    failure: Optional[str] = None
    acp_error: bool = False
    activity: fakes.ModelActivity = field(default_factory=lambda: fakes.ModelActivity((), (), {}))
    #: Events the spool refused during the turn (None: judged elsewhere, as for the old chats).
    spool_rejected: Optional[int] = None
    #: ``doubles.edge.Exchange`` entries on the model-call path during the turn.
    edge: Tuple[Any, ...] = ()


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    data: Mapping[str, Any] = field(default_factory=dict)


def invariants(turn: Turn, model: engine.Scenario) -> List[Check]:
    """The checks every chat gets (C5)."""
    errors = errors_in(turn.text) + ([ErrorMessage("acp error", None, None, turn.failure or "")] if turn.acp_error else [])
    shown = shown_steps(turn.text, model)
    answers = sum(shown.values())
    families = [error.family for error in errors]
    checks = [Check("single_answer", answers + len(errors) == 1,
                    f"{answers} model answer(s) shown" + (f" {shown}" if shown else "")
                    + f", {len(errors)} error message(s)" + (f" {families}" if families else ""),
                    {"answers": shown, "errors": families})]
    missing = [call for call in turn.activity.issued if call not in turn.activity.verdicts]
    checks.append(Check("tool_results", not missing or bool(errors),
                        f"{len(turn.activity.issued)} tool call(s) issued, "
                        f"{len(turn.activity.issued) - len(missing)} result(s) reached the model"
                        + (f"; missing {missing}" if missing else "")
                        + ("; the turn ended with an error the participant sees" if missing and errors else ""),
                        {"missing": missing}))
    inside = turn.ended and turn.seconds <= turn.bound
    checks.append(Check("bound", inside, (f"ended after {turn.seconds:.2f}s" if turn.ended else
                                          f"no end after {turn.seconds:.2f}s: {turn.failure}")
                        + f" (bound {turn.bound:.0f}s)"))
    raw = [label for label, pattern in _RAW_MARKUP if pattern.search(turn.text)]
    checks.append(Check("no_raw_markup", not raw, "no HTML page or provider error body in the chat" if not raw
                        else f"the chat shows a raw {', '.join(raw)}"))
    if turn.spool_rejected is not None:
        checks.append(Check("spool_events_bind", turn.spool_rejected == 0,
                            f"{turn.spool_rejected} event(s) refused by the spool during the chat"))
    return checks


def judge(row: Expectation, turn: Turn, model: engine.Scenario) -> List[Check]:
    """The row's own checks: model requests, outcome, stop reason, the edge, and what a participant must not see."""
    receipts = turn.activity.receipts
    served = [str(receipt.get("served")) for receipt in receipts]
    checks = [Check("model_requests", len(receipts) == row.model_requests,
                    f"{len(receipts)} model request(s), expected {row.model_requests}; served {served}",
                    {"count": len(receipts), "served": served})]
    errors = errors_in(turn.text)
    shown = shown_steps(turn.text, model)
    if row.outcome == ANSWER:
        ok = shown == {row.answer_step: 1} and not errors
        detail = (f"the answer of step {row.answer_step!r} once" if ok else
                  f"expected step {row.answer_step!r} once and no error; shown {shown}, "
                  f"errors {[error.excerpt for error in errors]}")
    else:
        error = errors[0] if len(errors) == 1 else None
        ok = (error is not None and not shown and error.family == row.wording and error.status == row.status
              and (row.attempts is None or error.attempts == row.attempts)
              and (row.code is None or error.code == row.code))
        expected = (f"{row.wording} (HTTP {row.status}" + (f": {row.code}" if row.code else "")
                    + (f", {row.attempts} attempt(s)" if row.attempts else "") + ")")
        detail = (f"error: {error.family}, status {error.status}"
                  + (f": {error.code}" if error.code else "") + f", attempts {error.attempts}: {error.excerpt!r}"
                  if error is not None else f"{len(errors)} error message(s), answers {shown}")
        detail = detail if ok else f"expected {expected}; got {detail}"
    checks.append(Check("outcome", ok, detail))
    stop = (turn.stop_reason, turn.adapter_stop_reason)
    checks.append(Check("stop_reason", stop == (row.stop_reason, row.adapter_stop_reason),
                        f"stopReason={stop[0]!r} adapterStopReason={stop[1]!r}"
                        + ("" if stop == (row.stop_reason, row.adapter_stop_reason) else
                           f"; expected {row.stop_reason!r}/{row.adapter_stop_reason!r}")))
    actions: Dict[str, int] = {}
    for exchange in turn.edge:
        actions[exchange.action] = actions.get(exchange.action, 0) + 1
    expected_actions = row.expected_edge_actions()
    checks.append(Check("edge_path", actions == expected_actions,
                        f"edge on {INFERENCE_PATH}: {actions}" + ("" if actions == expected_actions
                                                                  else f", expected {expected_actions}"),
                        {"actions": actions}))
    if row.late_upstream_status is not None:
        late = [exchange.late_upstream_status for exchange in turn.edge if exchange.action == "timeout"]
        checks.append(Check("origin_completed", late == [row.late_upstream_status],
                            f"the origin finished with {late} after the edge answered 524"
                            + ("" if late == [row.late_upstream_status] else f", expected [{row.late_upstream_status}]")))
    if turn.activity.expected:
        failed = {call: turn.activity.verdicts[call]["detail"] for call in turn.activity.expected
                  if call in turn.activity.verdicts and not turn.activity.verdicts[call]["ok"]}
        checks.append(Check("tool_verdicts", not failed, f"{len(turn.activity.expected)} tool result(s) checked"
                            + (f"; failed {failed}" if failed else ", all as the scenario expects")))
    reasoning = [step.reasoning for step in model.steps if step.reasoning]
    if reasoning:
        leaked = [text for text in reasoning if text.strip() and text.strip() in turn.text]
        checks.append(Check("reasoning_hidden", not leaked, "the model's reasoning is not in the agent message"
                            if not leaked else f"{len(leaked)} reasoning text(s) shown as the answer"))
    if row.outcome == ERROR and never_recovers(model):
        advised = RESEND_ADVICE in turn.text
        checks.append(Check("no_futile_resend_advice", not advised,
                            "the cause never goes away and the text does not ask to resend" if not advised else
                            f"the cause never goes away, yet the text says {RESEND_ADVICE!r}"))
    if any(fields.get("mode") == "drop_response" for fields in row.edge):
        raw = [error for error in errors if raw_cause(error)]
        checks.append(Check("lost_response_handled", not raw,
                            "no raw exception text in the chat" + (f" ({len(errors)} error message(s))" if errors else "")
                            if not raw else f"the text shows the exception's own words after {raw[0].attempts} "
                                            f"attempt(s): {raw[0].cause!r}"))
    if any(fault.malformed for step in model.steps for fault in step.faults):
        rejected = [error for error in errors if "was rejected" in error.excerpt]
        checks.append(Check("no_rejected_wording", not rejected,
                            "the text does not call an unreadable reply rejected" if not rejected else
                            "the text says the request 'was rejected', but nothing rejected it"))
    if row.finding is not None:
        checks = pin_finding(row.finding, checks)
    return checks


def pin_finding(finding_id: str, checks: Sequence[Check]) -> List[Check]:
    """Replace the finding's concern check by ``pinned_finding``: PASS while it reproduces, FAIL once it does not."""
    finding = FINDINGS[finding_id]
    concern = next((check for check in checks if check.name == finding.concern), None)
    others = [check for check in checks if check.name != finding.concern]
    data: Dict[str, Any] = {"finding": finding.id, "concern": finding.concern}
    if concern is None:
        return others + [Check("pinned_finding", False, f"{finding.id}: its check {finding.concern} was not judged "
                                                        "for this chat", dict(data, reproduces=None))]
    reproduces = not concern.ok
    detail = (f"{finding.id} reproduces as pinned ({concern.detail}); recorded as an open finding" if reproduces
              else f"{FIXED_MESSAGE} ({finding.id}: {concern.detail})")
    return others + [Check("pinned_finding", reproduces, detail, dict(data, reproduces=reproduces))]


def findings_of(row: Expectation, checks: Sequence[Check]) -> List[Dict[str, Any]]:
    """The report's ``findings`` records (one per reproduced finding) of one judged chat; metadata only."""
    records = []
    for check in checks:
        if check.name == "pinned_finding" and check.ok and check.data.get("reproduces") is True:
            finding = FINDINGS[str(check.data["finding"])]
            records.append({"id": finding.id, "title": finding.title, "severity": finding.severity,
                            "where": {"leg": "chain", "scenario": row.id, "check": finding.concern},
                            "code": list(finding.code), "cases": [row.id]})
    return records


def scenario_status(checks: Sequence[Check]) -> str:
    return "PASS" if all(check.ok for check in checks) else "FAIL"


__all__ = ["ANSWER", "ERROR", "EXPECTATIONS", "Expectation", "Check", "FINDINGS", "FIXED_MESSAGE", "Finding",
           "Turn", "REFUSED", "UNREACHABLE", "NAMED", "UNREADABLE", "INFERENCE_PATH", "errors_in", "findings_of", "invariants", "judge",
           "load_models", "pin_finding", "prompt_for", "raw_cause", "select", "values_for"]
