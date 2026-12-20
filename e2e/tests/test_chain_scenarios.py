"""Chain test: the scenario table, the engine behind the relay, the edge in the path, the report fields.

Nothing here builds or launches the runtime: the judges run on synthetic turns, and the fakes,
the model double and the edge double run on loopback.
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import driver, fakes, report, scenarios  # noqa: E402
from doubles import scenario as engine  # noqa: E402
from doubles.edge import EdgeDouble, Exchange, Rule  # noqa: E402

#: The scenario chats issue 03 (C3) asks for, and no others.
C3 = {"verify-first-single-answer", "provider-429-then-ok", "provider-5xx-burst", "provider-402-quota",
      "provider-403-refused", "provider-404-model-gone", "truncated-length", "reasoning-fields",
      "malformed-tool-arguments", "parallel-tool-calls", "provider-malformed-body",
      "edge-524-timeout", "edge-502-burst", "edge-drop-response"}
ADAPTERS = E2E.parent / "src" / "code4me2_agent" / "adapters.py"
RUNTIME_AUTH = E2E.parent / "src" / "code4me2_agent" / "runtime_auth.py"
#: decisions/findings.md F4-F6 were the chain's recorded findings; study-hardening issue 20 fixed all three, so no
#: chain behaviour is a recorded finding now. The rows that showed them, and the hard check each one is again.
CLOSED_FINDINGS = {"provider-404-model-gone": ("runtime.model_gone_advises_resend", "no_futile_resend_advice"),
                   "edge-drop-response": ("runtime.lost_response_not_retried", "lost_response_handled"),
                   "provider-malformed-body": ("runtime.unreadable_body_called_rejected", "no_rejected_wording")}
#: What the runtime showed before issue 20 for those rows (M18, M3 and M1 of evidence/20-provider-errors.md).
BEFORE_ISSUE_20 = {
    "provider-404-model-gone": "I couldn't reach the model service (HTTP 404 after 1 attempt). Nothing further was "
                               "changed; please send your message again.",
    "edge-drop-response": "I couldn't reach the model service (The managed model request failed: Remote end closed "
                          "connection without response; 1 attempt). Nothing further was changed; please send your "
                          "message again.",
    "provider-malformed-body": "I couldn't reach the model service (The managed model request failed: Code4Me ACP "
                               "authorized request was rejected.; 1 attempt). Nothing further was changed; please send "
                               "your message again.",
}
#: The runtime's sentences for the failures the relay names (adapters.py _NAMED_PROVIDER_FAILURES; M13 M16 M20 M24).
NAMED_SENTENCES = {
    "provider_auth_failed": "The study's model service did not accept the study's access key; this is not a problem "
                            "with your sign-in",
    "model_unavailable": "The study's model is not available from the model service",
    "provider_credits_exhausted": "The study's account with the model service has run out of credit; this is not your "
                                  "own study budget",
    "provider_limit_reached": "The study's model service has reached its usage limit for now",
}
ACP_STOP_REASONS = {"end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"}


def runtime_error_text(wording, status, attempts, cause="The managed model request failed: boom", code=None):
    """What ``adapters._provider_error_text`` writes (copied; WordingTest pins the source)."""
    if wording == scenarios.NAMED:
        return (f"{NAMED_SENTENCES[code]} (HTTP {status}: {code}). Nothing further was changed. Sending the message "
                "again will not help; please let the research team know.")
    if wording == scenarios.REFUSED:
        return (f"The model service refused this request (HTTP {status}). Nothing further was changed. "
                "Sending the message again is unlikely to help; please let the research team know.")
    plural = "s" if attempts != 1 else ""
    if wording == scenarios.UNREADABLE:
        return (f"I couldn't read the model service's answer ({attempts} attempt{plural}). Nothing further was "
                "changed; please send your message again.")
    if status is not None:
        return (f"I couldn't reach the model service (HTTP {status} after {attempts} attempt{plural}). "
                "Nothing further was changed; please send your message again.")
    return (f"I couldn't reach the model service ({cause}; {attempts} attempt{plural}). Nothing further was "
            "changed; please send your message again.")


def exchange(action, late=None, path=scenarios.INFERENCE_PATH, user_agent="code4me2-agent/0.0.0"):
    return Exchange("POST", path, action, 200, 200, 0.0, user_agent, late)


def turn_for(row, model, *, text=None, ended=True, receipts=None, issued=(), verdicts=None, expected=(),
             stop=None, edge=None, spool_rejected=0):
    if text is None:
        if row.outcome == scenarios.ANSWER:
            text = next(step.text for step in model.steps if step.id == row.answer_step)
        else:
            text = runtime_error_text(row.wording, row.status, row.attempts, code=row.code)
    if receipts is None:
        receipts = tuple({"receipt": n, "served": "text", "scenario": model.id} for n in range(row.model_requests))
    if edge is None:
        edge = tuple(exchange(action, row.late_upstream_status if action == "timeout" else None)
                     for action, count in row.expected_edge_actions().items() for _ in range(count))
    stop = stop or (row.stop_reason, row.adapter_stop_reason)
    activity = fakes.ModelActivity(tuple(receipts), tuple(issued), dict(verdicts or {}), tuple(expected))
    return scenarios.Turn(text=text, seconds=1.0, bound=60.0, ended=ended, stop_reason=stop[0],
                          adapter_stop_reason=stop[1], failure=None if ended else "TimeoutError",
                          activity=activity, spool_rejected=spool_rejected, edge=tuple(edge))


def verdicts(turn, row, model):
    return {check.name: check for check in scenarios.invariants(turn, model) + scenarios.judge(row, turn, model)}


class TableTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.models = scenarios.load_models(scenarios.EXPECTATIONS.values(), "TEST")

    def test_the_rows_are_the_issues_scenarios(self):
        self.assertEqual(C3, set(scenarios.EXPECTATIONS))

    def test_every_row_is_consistent_with_its_model_and_the_runtime_rules(self):
        for row in scenarios.EXPECTATIONS.values():
            with self.subTest(row=row.id):
                model = self.models[row.model]
                self.assertNotIn(row.model, (fakes.TOOLS_SCENARIO, fakes.WINDOWS_TOOLS_SCENARIO, fakes.HANG_SCENARIO))
                self.assertGreaterEqual(row.model_requests, 1)
                self.assertIn(row.stop_reason, ACP_STOP_REASONS)
                self.assertTrue(row.evidence.strip())
                texts = {step.id for step in model.steps if step.text}
                if row.outcome == scenarios.ANSWER:
                    self.assertIn(row.answer_step, texts)
                    self.assertIsNone(row.wording)
                else:
                    self.assertEqual(scenarios.ERROR, row.outcome)
                    self.assertIsNone(row.answer_step)
                    # The runtime's rule (issue 20): a code the relay names gets its own sentence; otherwise
                    # 401/402/403/404 are "refused", an unreadable answer "could not read", every other status
                    # "could not reach".
                    self.assertEqual(row.wording == scenarios.NAMED, row.code in NAMED_SENTENCES)
                    if row.wording == scenarios.REFUSED:
                        self.assertIn(row.status, (401, 402, 403, 404))
                    if row.wording == scenarios.UNREACHABLE:
                        self.assertNotIn(row.status, (401, 402, 403, 404))
                    self.assertEqual("error", row.adapter_stop_reason)
                    if row.wording in (scenarios.UNREACHABLE, scenarios.UNREADABLE):
                        self.assertGreaterEqual(row.attempts, 1)
                self.assertGreaterEqual(sum(row.expected_edge_actions().values()), row.model_requests)

    def test_edge_rules_build_and_their_fixtures_load(self):
        edge = EdgeDouble("http://127.0.0.1:9", profile="plain")
        for row in scenarios.EXPECTATIONS.values():
            for fields in row.edge:
                with self.subTest(row=row.id, rule=fields):
                    edge.add(Rule(path_prefix=scenarios.INFERENCE_PATH, **fields))

    def test_the_524_rule_gives_up_before_the_model_answers(self):
        row = scenarios.EXPECTATIONS["edge-524-timeout"]
        (rule,) = row.edge
        delay = max(step.delay_seconds for step in self.models[row.model].steps)
        self.assertEqual("timeout", rule["mode"])
        self.assertLess(rule["timeout_seconds"] * 2, delay)
        self.assertEqual(200, row.late_upstream_status)
        self.assertEqual(524, row.status)  # the owner's decision: shown, not retried

    def test_every_row_as_pinned_passes_and_reports_no_finding(self):
        # A row's own synthetic "as pinned" turn passes every check; since issue 20 no row is a recorded finding.
        for row in scenarios.EXPECTATIONS.values():
            with self.subTest(row=row.id):
                model = self.models[row.model]
                judged = verdicts(turn_for(row, model), row, model)
                self.assertEqual(set(), {name for name, check in judged.items() if not check.ok})
                self.assertEqual("", row.wrong_for_participant, "no hard failure is documented as expected")
                checks = scenarios.invariants(turn_for(row, model), model) + scenarios.judge(row, turn_for(row, model),
                                                                                             model)
                self.assertNotIn("pinned_finding", judged)
                self.assertEqual([], scenarios.findings_of(row, checks))
                if row.id in CLOSED_FINDINGS:
                    self.assertIn(CLOSED_FINDINGS[row.id][1], judged, "the closed finding's check is a hard check")

    def test_no_runtime_behaviour_is_a_recorded_finding_any_more(self):
        # INV1: F4-F6 were the only ones; issue 20 fixed them. The mechanism stays for a future finding.
        self.assertEqual({}, scenarios.FINDINGS)
        self.assertEqual([], [row.id for row in scenarios.EXPECTATIONS.values() if row.finding])
        with self.assertRaisesRegex(ValueError, "not a recorded finding"):
            scenarios._table(dataclasses.replace(scenarios.EXPECTATIONS["edge-502-burst"],
                                                 finding="runtime.model_gone_advises_resend"))

    def test_selection(self):
        self.assertEqual(list(scenarios.EXPECTATIONS.values()), scenarios.select("all"))
        self.assertEqual([], scenarios.select("none"))
        picked = scenarios.select(" edge-502-burst,provider-429-then-ok,edge-502-burst ")
        self.assertEqual(["edge-502-burst", "provider-429-then-ok"], [row.id for row in picked])
        with self.assertRaisesRegex(ValueError, "nope.*verify-first-single-answer"):
            scenarios.select("provider-429-then-ok,nope")
        with self.assertRaises(ValueError):
            scenarios.select("")
        parser = driver.build_parser()
        self.assertEqual(list(scenarios.EXPECTATIONS.values()),
                         parser.parse_args(["--runtime-root", "r", "--proxy-root", "p"]).scenarios)
        self.assertEqual([], parser.parse_args(["--runtime-root", "r", "--proxy-root", "p", "--scenarios", "none"])
                         .scenarios)
        with contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            parser.parse_args(["--runtime-root", "r", "--proxy-root", "p", "--scenarios", "nope"])
        self.assertIn("unknown scenario(s) nope", stderr.getvalue())

    def test_values_are_unique_per_run_and_samples_otherwise(self):
        first = scenarios.values_for("verify-first-single-answer", "AAAA")
        second = scenarios.values_for("verify-first-single-answer", "BBBB")
        samples = fakes.model_samples("verify-first-single-answer")
        self.assertEqual(set(samples), set(first))
        for name in samples:
            if name.endswith("_token"):
                self.assertNotEqual(samples[name], first[name])
                self.assertNotEqual(first[name], second[name])
            else:
                self.assertEqual(samples[name], first[name])
        self.assertIn("[c4m-scenario:chain-edge-answer]", scenarios.prompt_for(scenarios.EXPECTATIONS["edge-502-burst"]))

    def test_never_recovers_is_read_from_the_model(self):
        never = {row.id for row in scenarios.EXPECTATIONS.values() if scenarios.never_recovers(self.models[row.model])}
        self.assertEqual({"provider-402-quota", "provider-403-refused", "provider-404-model-gone"}, never)


class WordingTest(unittest.TestCase):
    def test_the_runtime_texts_parse(self):
        cases = [
            (runtime_error_text(scenarios.REFUSED, 402, None), (scenarios.REFUSED, 402, None)),
            ("The model service refused this request (HTTP 402: quota_exhausted). Nothing further was changed.",
             (scenarios.REFUSED, 402, None)),
            (runtime_error_text(scenarios.UNREACHABLE, 524, 1), (scenarios.UNREACHABLE, 524, 1)),
            (runtime_error_text(scenarios.UNREACHABLE, 503, 4), (scenarios.UNREACHABLE, 503, 4)),
            (runtime_error_text(scenarios.UNREACHABLE, None, 1, "The managed model request failed: Remote end "
                                "closed connection without response"), (scenarios.UNREACHABLE, None, 1)),
            (BEFORE_ISSUE_20["provider-malformed-body"], (scenarios.UNREACHABLE, None, 1)),
            ("The model returned an unreadable response; please try again.", ("other", None, None)),
            (runtime_error_text(scenarios.UNREADABLE, None, 1), (scenarios.UNREADABLE, None, 1)),
            (runtime_error_text(scenarios.UNREADABLE, None, 4), (scenarios.UNREADABLE, None, 4)),
            *[(runtime_error_text(scenarios.NAMED, status, None, code=code), (scenarios.NAMED, status, None))
              for code, status in (("provider_auth_failed", 403), ("model_unavailable", 403),
                                   ("provider_credits_exhausted", 402), ("provider_limit_reached", 403))],
            ("I couldn't reach the model service (the connection to the Code4Me server closed before its answer "
             "arrived; 4 attempts). Nothing further was changed; please send your message again.",
             (scenarios.UNREACHABLE, None, 4)),
            ("The model service stopped part-way through its answer (HTTP 424: provider_failed_partway). Nothing "
             "further was changed; sending the message again may work.", (scenarios.NAMED, 424, None)),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                (error,) = scenarios.errors_in(text)
                self.assertEqual(expected, (error.family, error.status, error.attempts))
                self.assertLessEqual(len(error.excerpt), 240)
        self.assertEqual([], scenarios.errors_in("All chain steps are done."))
        (lost,) = scenarios.errors_in(BEFORE_ISSUE_20["edge-drop-response"])
        self.assertEqual("The managed model request failed: Remote end closed connection without response", lost.cause)
        self.assertTrue(scenarios.raw_cause(lost))
        (rejected,) = scenarios.errors_in(BEFORE_ISSUE_20["provider-malformed-body"])
        self.assertFalse(scenarios.raw_cause(rejected), "the runtime's own sentence")
        (named,) = scenarios.errors_in(runtime_error_text(scenarios.NAMED, 403, None, code="model_unavailable"))
        self.assertEqual("model_unavailable", named.code)
        (closed,) = scenarios.errors_in("I couldn't reach the model service (the connection to the Code4Me server "
                                        "closed before its answer arrived; 4 attempts).")
        self.assertFalse(scenarios.raw_cause(closed), "issue 20's transport sentence is the runtime's own, not Python's")
        (with_status,) = scenarios.errors_in(runtime_error_text(scenarios.UNREACHABLE, 502, 4))
        self.assertIsNone(with_status.cause)
        self.assertFalse(scenarios.raw_cause(with_status))
        two = runtime_error_text(scenarios.UNREACHABLE, 502, 4) + "\n" + runtime_error_text(scenarios.REFUSED, 403, None)
        self.assertEqual([(scenarios.UNREACHABLE, 502), (scenarios.REFUSED, 403)],
                         [(error.family, error.status) for error in scenarios.errors_in(two)])

    def test_the_pinned_words_are_still_the_runtimes(self):
        if not ADAPTERS.is_file():
            self.skipTest("the runtime source is not beside the harness")
        source = ADAPTERS.read_text(encoding="utf-8")
        for fragment in ("The model service refused this request (HTTP {status}",
                         "I couldn't reach the model service (HTTP {exc.status_code} after {exc.attempts} ",
                         "I couldn't reach the model service ({exc}; {exc.attempts} attempt",
                         "I couldn't read the model service's answer ({attempts})",
                         "I couldn't reach the model service ({detail}; {attempts})",
                         "(HTTP {status}: {code}). Nothing further was ",
                         "Sending the message again will not help; please let the research team know.",
                         "The model service stopped part-way through its answer (HTTP {status}: {code}). ",
                         "Nothing further was changed; sending the message again may work.",
                         "please send ", "your message again.",
                         "_REFUSED_STATUSES = frozenset({401, 402, 403, 404})",
                         "frozenset({408, 409, 429, 500, 502, 503, 504})",
                         'if finish_reason == "length":\n        return "max_tokens"'):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, source, "the runtime changed: re-pin chain/scenarios.py")
        self.assertIn('message = f"The managed model request failed: {exc}"', source)

    def test_the_runtimes_own_sentences_are_still_its_own(self):
        if not RUNTIME_AUTH.is_file():
            self.skipTest("the runtime source is not beside the harness")
        source = RUNTIME_AUTH.read_text(encoding="utf-8")
        for fragment in ('f"Code4Me ACP authorized request was rejected (HTTP {exc.code}{because}).",',
                         'f"The Code4Me server or its model provider failed (HTTP {exc.code}',
                         '"The connection to the Code4Me server closed before its answer arrived."',
                         'raise AcpUnreadableResponse("The Code4Me server\'s answer could not be read.")'):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, source, "the runtime changed: re-pin scenarios._RUNTIME_SENTENCES")


class JudgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.models = scenarios.load_models(scenarios.EXPECTATIONS.values(), "JUDGE")

    def judged(self, row_id, **overrides):
        row = scenarios.EXPECTATIONS[row_id]
        model = self.models[row.model]
        return verdicts(turn_for(row, model, **overrides), row, model)

    def text_of(self, row_id, step_id):
        model = self.models[scenarios.EXPECTATIONS[row_id].model]
        return next(step.text for step in model.steps if step.id == step_id)

    def test_two_answers_fail(self):
        both = self.text_of("verify-first-single-answer", "first-answer") + "\n\n" + \
            self.text_of("verify-first-single-answer", "second-answer")
        checks = self.judged("verify-first-single-answer", text=both)
        self.assertFalse(checks["single_answer"].ok)
        self.assertIn("2 model answer(s)", checks["single_answer"].detail)
        self.assertFalse(checks["outcome"].ok)
        again = self.text_of("provider-429-then-ok", "answer") * 2
        self.assertFalse(self.judged("provider-429-then-ok", text=again)["single_answer"].ok)

    def test_an_answer_and_an_error_fail(self):
        text = self.text_of("edge-502-burst", "answer") + runtime_error_text(scenarios.UNREACHABLE, 502, 4)
        checks = self.judged("edge-502-burst", text=text)
        self.assertFalse(checks["single_answer"].ok)
        self.assertFalse(checks["outcome"].ok)

    def test_a_model_that_is_gone_f4_fixed_is_pinned_both_ways(self):
        checks = self.judged("provider-404-model-gone")
        self.assertTrue(checks["outcome"].ok)
        self.assertTrue(checks["no_futile_resend_advice"].ok, "M20 says sending again will not help")
        self.assertNotIn("pinned_finding", checks)
        before = self.judged("provider-404-model-gone", text=BEFORE_ISSUE_20["provider-404-model-gone"])
        self.assertFalse(before["outcome"].ok, "the old wording coming back fails the pinned outcome")
        self.assertFalse(before["no_futile_resend_advice"].ok, "and the hard check")
        raw_404 = runtime_error_text(scenarios.REFUSED, 404, None)  # M21: a new runtime behind an old relay
        self.assertTrue(self.judged("provider-404-model-gone", text=raw_404)["no_futile_resend_advice"].ok)
        self.assertFalse(self.judged("provider-404-model-gone", text=raw_404)["outcome"].ok, "the relay must say 403")
        self.assertNotIn("no_futile_resend_advice", self.judged("edge-524-timeout"))  # it recovers

    def test_futile_resend_advice_is_a_hard_check_on_every_row_that_never_recovers(self):
        advised = runtime_error_text(scenarios.NAMED, 402, None, code="provider_credits_exhausted") \
            + " Otherwise please send your message again."
        checks = self.judged("provider-402-quota", text=advised)
        self.assertFalse(checks["no_futile_resend_advice"].ok)
        self.assertNotIn("pinned_finding", checks)
        self.assertTrue(self.judged("provider-403-refused")["no_futile_resend_advice"].ok)
        self.assertTrue(self.judged("provider-402-quota")["no_futile_resend_advice"].ok)

    def test_a_lost_response_f5_fixed_is_retried_and_pinned_both_ways(self):
        pinned = self.judged("edge-drop-response")
        self.assertTrue(pinned["outcome"].ok)
        self.assertTrue(pinned["lost_response_handled"].ok)
        self.assertTrue(pinned["model_requests"].ok, "the retry reaches the model a second time")
        self.assertNotIn("pinned_finding", pinned)
        before = self.judged("edge-drop-response", text=BEFORE_ISSUE_20["edge-drop-response"])
        self.assertFalse(before["outcome"].ok, "an error instead of the answer fails")
        self.assertFalse(before["lost_response_handled"].ok, "and the raw exception text fails the hard check")
        windows = runtime_error_text(scenarios.UNREACHABLE, None, 1, "The managed model request failed: [WinError "
                                     "10054] An existing connection was forcibly closed by the remote host")
        self.assertFalse(self.judged("edge-drop-response", text=windows)["lost_response_handled"].ok,
                         "any OS's exception text")
        not_retried = self.judged("edge-drop-response", receipts=({"served": "text"},),
                                  edge=(exchange("drop_response"),))
        self.assertFalse(not_retried["model_requests"].ok)
        self.assertFalse(not_retried["edge_path"].ok)
        gave_up = runtime_error_text(scenarios.UNREACHABLE, None, 4, "the connection to the Code4Me server closed "
                                     "before its answer arrived")  # M4: the edge kept dropping
        self.assertTrue(self.judged("edge-drop-response", text=gave_up)["lost_response_handled"].ok,
                        "the runtime's own words are no raw exception text")

    def test_an_unreadable_reply_f6_fixed_is_pinned_both_ways(self):
        pinned = self.judged("provider-malformed-body")
        self.assertTrue(pinned["outcome"].ok)
        self.assertTrue(pinned["no_rejected_wording"].ok)
        self.assertTrue(pinned["single_answer"].ok, "the new sentence counts as the one error shown")
        self.assertNotIn("pinned_finding", pinned)
        before = self.judged("provider-malformed-body", text=BEFORE_ISSUE_20["provider-malformed-body"])
        self.assertFalse(before["outcome"].ok)
        self.assertFalse(before["no_rejected_wording"].ok)
        self.assertNotIn("lost_response_handled", pinned, "judged only where the edge drops a response")

    def test_a_finding_whose_check_was_not_judged_fails(self):
        synthetic = scenarios.Finding("test.lost_response", "A synthetic finding.", "low", "lost_response_handled",
                                      ("src/x.py:1",))
        with patch.dict(scenarios.FINDINGS, {synthetic.id: synthetic}):
            (check,) = [item for item in scenarios.pin_finding(synthetic.id, [scenarios.Check("outcome", True, "ok")])
                        if item.name == "pinned_finding"]
        self.assertFalse(check.ok)
        self.assertIn("was not judged", check.detail)

    def test_wrong_family_status_or_attempts_fail(self):
        self.assertFalse(self.judged("provider-402-quota", text=runtime_error_text(
            scenarios.UNREACHABLE, 402, 1))["outcome"].ok)
        self.assertFalse(self.judged("edge-524-timeout", text=runtime_error_text(
            scenarios.UNREACHABLE, 524, 2))["outcome"].ok)
        self.assertFalse(self.judged("edge-524-timeout", text=runtime_error_text(
            scenarios.UNREACHABLE, 504, 1))["outcome"].ok)
        self.assertFalse(self.judged("edge-524-timeout", stop=("end_turn", "end_turn"))["stop_reason"].ok)

    def test_a_raw_page_or_body_in_the_chat_fails(self):
        page = "<!DOCTYPE html><html><head><title>524</title></head><body>A timeout occurred</body></html>"
        self.assertFalse(self.judged("edge-524-timeout", text=runtime_error_text(
            scenarios.UNREACHABLE, 524, 1) + page)["no_raw_markup"].ok)
        body = '{"error": {"code": 404, "message": "No endpoints found"}}'
        self.assertFalse(self.judged("provider-404-model-gone", text=body)["no_raw_markup"].ok)

    def test_a_hang_fails_its_bound(self):
        checks = self.judged("provider-429-then-ok", text="", ended=False)
        self.assertFalse(checks["bound"].ok)
        self.assertIn("no end", checks["bound"].detail)
        self.assertFalse(self.judged("provider-429-then-ok", text="")["single_answer"].ok)

    def test_tool_results_or_a_visible_error(self):
        missing = self.judged("parallel-tool-calls", issued=("parallel-list", "parallel-read"),
                              verdicts={"parallel-list": {"ok": True, "detail": "", "step": "both"}})
        self.assertFalse(missing["tool_results"].ok)
        self.assertIn("parallel-read", missing["tool_results"].detail)
        excused = self.judged("provider-malformed-body", issued=("x",))
        self.assertTrue(excused["tool_results"].ok)
        failed = self.judged("parallel-tool-calls", issued=("parallel-list",), expected=("parallel-list",),
                             verdicts={"parallel-list": {"ok": False, "detail": "missing", "step": "both"}})
        self.assertFalse(failed["tool_verdicts"].ok)

    def test_requests_edge_and_origin(self):
        self.assertFalse(self.judged("provider-5xx-burst", receipts=({"served": "text"},))["model_requests"].ok)
        self.assertFalse(self.judged("edge-502-burst", edge=(exchange("pass"),))["edge_path"].ok)
        self.assertFalse(self.judged("edge-524-timeout", edge=(exchange("timeout"),))["origin_completed"].ok)
        self.assertFalse(self.judged("provider-429-then-ok", spool_rejected=1)["spool_events_bind"].ok)

    def test_reasoning_in_the_answer_fails(self):
        model = self.models["reasoning-fields"]
        thought = next(step.reasoning for step in model.steps if step.reasoning)
        leaked = self.judged("reasoning-fields", text=thought + "\n" + self.text_of("reasoning-fields", "answer"))
        self.assertFalse(leaked["reasoning_hidden"].ok)
        self.assertTrue(self.judged("reasoning-fields")["reasoning_hidden"].ok)


def chat(content, tools=True):
    request = {"messages": [{"role": "user", "content": content}]}
    if tools:
        request["tools"] = [{"type": "function", "function": {"name": "read_file"}}]
    return request


class EngineRelayTest(unittest.TestCase):
    """InferenceScript is the model double's engine; the relay passes its answers on as the server does."""

    def setUp(self):
        self.chain = fakes.ChainScenario.create(windows=False)
        self.models = scenarios.load_models(scenarios.EXPECTATIONS.values(), "RELAY")
        self.script = fakes.InferenceScript(self.chain, "m", self.models.values())

    def test_provider_errors_are_relayed_as_the_server_does_with_its_retry_after(self):
        mark = self.script.mark()
        refused = self.script.relay(chat("[c4m-scenario:provider-402-quota] go"))
        self.assertEqual(402, refused.status)
        self.assertEqual(("upstream_error", "provider_credits_exhausted", 402),
                         tuple(json.loads(refused.body)["error"][key] for key in ("type", "code", "upstream_status")))
        self.assertEqual(((), "application/json"), (refused.headers, refused.content_type))
        limited = self.script.relay(chat("[c4m-scenario:provider-429-then-ok] go"))
        self.assertEqual((429, (("Retry-After", "1"),)), (limited.status, limited.headers))
        answered = self.script.relay(chat("[c4m-scenario:provider-429-then-ok] go"))
        self.assertEqual(200, answered.status)
        activity = self.script.since(mark)
        self.assertEqual(["fault:provider/openrouter-402-insufficient-credits",
                          "fault:provider/openrouter-429-rate-limited", "text"],
                         [receipt["served"] for receipt in activity.receipts])
        self.assertEqual(3, self.script.requests)
        self.assertEqual([], self.script.issued)  # scenario chats are not the tools chat
        self.assertEqual(3.0, self.script.relay(chat("[c4m-scenario:chain-edge-slow-answer] go")).delay)
        gone = self.script.relay(chat("[c4m-scenario:provider-404-model-gone] go"))
        self.assertEqual((403, "model_unavailable"), (gone.status, json.loads(gone.body)["error"]["code"]))
        forbidden = self.script.relay(chat("[c4m-scenario:provider-403-refused] go"))
        self.assertEqual(403, forbidden.status)
        self.assertNotIn("upstream_status", json.loads(forbidden.body)["error"], "a 403 passes as the provider sent it")
        unreadable = self.script.relay(chat("[c4m-scenario:provider-malformed-body] go"))
        self.assertEqual((200, "text/plain; charset=utf-8"), (unreadable.status, unreadable.content_type))

    def test_the_relay_mirror_follows_the_server(self):
        json_type = (("Content-Type", "application/json"),)
        # The review round: an error with nothing generated is answered with its own status (free); after output
        # or any usage it is charged and answered 424 provider_failed_partway, its partial output dropped.
        alone = json.dumps({"choices": [{"error": {"code": 503, "message": "x"}, "message": {"role": "assistant"}}]})
        self.assertEqual((503, {"error": {"code": 503, "message": "x"}}),
                         (lambda answer: (answer[0], json.loads(answer[1])))(
                             fakes.relay_answer(200, json_type, alone.encode())))
        for partway in ({"choices": [{"error": {"code": 503}, "message": {"content": "partial output"}}]},
                        {"error": {"code": 502}, "usage": {"prompt_tokens": 30, "completion_tokens": 20}},
                        {"error": {"code": 502}, "usage": {"cost": 0.0004}},
                        {"error": {"code": 502}, "usage": {"input_tokens": 30, "output_tokens": 20}}):
            with self.subTest(body=partway):
                status, body, _, headers = fakes.relay_answer(200, json_type, json.dumps(partway).encode())
                self.assertEqual((424, "provider_failed_partway", ()),
                                 (status, json.loads(body)["error"]["code"], headers))
                self.assertNotIn(b"partial output", body)
        self.assertEqual(502, fakes.relay_answer(200, json_type, b'{"error": {"code": "weird"}}')[0])
        self.assertEqual(403, fakes.relay_answer(200, json_type, b'{"error": {"code": 401}}')[0], "then rewritten")
        page = fakes.relay_answer(502, (("Content-Type", "text/html"),), b"<html>bad gateway</html>")
        self.assertEqual((502, "text/html"), (page[0], page[2]))
        daily = (("Content-Type", "application/json"), ("X-RateLimit-Remaining", "0"),
                 ("X-RateLimit-Reset", str(int((time.time() + 86400) * 1000))))
        self.assertEqual(403, fakes.relay_answer(429, daily, b'{"error": {"code": 429}}')[0])
        soon = (("Content-Type", "application/json"), ("X-RateLimit-Remaining", "0"),
                ("X-RateLimit-Reset", str(int((time.time() + 30) * 1000))))
        self.assertEqual((429, ()), fakes.relay_answer(429, soon, b'{"error": {"code": 429}}')[::3])
        relative = (("Content-Type", "application/json"), ("X-RateLimit-Remaining", "0"), ("X-RateLimit-Reset", "86400"))
        self.assertEqual(429, fakes.relay_answer(429, relative, b'{"error": {"code": 429}}')[0],
                         "a relative reset (ambiguous unit) keeps the retried 429")
        seconds = (("Content-Type", "application/json"), ("X-RateLimit-Remaining", "0"),
                   ("X-RateLimit-Reset", str(int(time.time() + 86400))))
        self.assertEqual(403, fakes.relay_answer(429, seconds, b'{"error": {"code": 429}}')[0], "epoch seconds too")
        hinted = daily + (("Retry-After", "5"),)
        self.assertEqual((429, (("Retry-After", "5"),)), fakes.relay_answer(429, hinted, b"{}")[::3])

    def test_retry_after_mirrors_the_relay(self):
        self.assertEqual(1, fakes.retry_after_seconds((("retry-after", "0"),), b""))
        self.assertEqual(120, fakes.retry_after_seconds((("Retry-After", "500"),), b""))
        self.assertEqual(3, fakes.retry_after_seconds((), b'{"error": "Please try again in 2.5s."}'))
        self.assertIsNone(fakes.retry_after_seconds((("X-RateLimit-Reset", "1"),), b"{}"))

    def test_a_chat_reports_its_calls_and_their_results(self):
        mark = self.script.mark()
        first = self.script.respond(chat("[c4m-scenario:parallel-tool-calls] go"))
        calls = first["choices"][0]["message"]["tool_calls"]
        self.assertEqual(["parallel-list", "parallel-read"], [call["id"] for call in calls])
        followed = chat("[c4m-scenario:parallel-tool-calls] go")
        followed["messages"] += [{"role": "assistant", "content": None, "tool_calls": calls},
                                 {"role": "tool", "tool_call_id": "parallel-list", "content": '{"entries": ["notes.txt"]}'},
                                 {"role": "tool", "tool_call_id": "parallel-read", "content": '{"status": "ok"}'}]
        self.script.respond(followed)
        activity = self.script.since(mark)
        self.assertEqual(("parallel-list", "parallel-read"), activity.issued)
        self.assertEqual({"parallel-list": True, "parallel-read": True},
                         {call: verdict["ok"] for call, verdict in activity.verdicts.items()})
        self.assertEqual(("parallel-list", "parallel-read"), activity.expected)
        self.assertEqual({}, self.script.results)  # the tools chat's steps are untouched

    def test_the_tools_chat_scenarios(self):
        self.assertEqual(fakes.TOOLS_SCENARIO, self.chain.tool_scenario().id)
        windows = fakes.ChainScenario.create(windows=True)
        loop = windows.tool_scenario()
        self.assertEqual(fakes.WINDOWS_TOOLS_SCENARIO, loop.id)
        self.assertIn("chain-windows-commands.json", loop.source)
        self.assertEqual(["list_files", "read_file", "edit_file", "write_file", "git_version", "cmd_shim",
                          "bat_relative", "system_command", "answer"], [step.id for step in loop.steps])
        self.assertEqual(("notes.txt", windows.bat_name), loop.steps[0].calls[0].expect.contains)
        self.assertEqual(("notes.txt",), self.chain.tool_scenario().steps[0].calls[0].expect.contains)
        for index, step in enumerate(windows.tool_steps()):
            self.assertEqual(fakes.InferenceScript.call_id("tools", index, step), loop.steps[index].calls[0].id)
        (hang,) = windows.hang_steps()
        self.assertEqual(fakes.InferenceScript.call_id("hang", 0, hang), windows.hang_scenario().steps[0].calls[0].id)
        self.assertEqual(windows.final_answer(), loop.steps[-1].text)

    def test_the_hang_marker_still_selects_the_hang_chat(self):
        message = self.script.respond(chat(fakes.HANG_MARKER + " run it"))["choices"][0]["message"]
        self.assertEqual("chain-hang-1-long_command", message["tool_calls"][0]["id"])
        self.assertEqual(["chain-hang-1-long_command"], self.script.issued)


class EdgeInPathTest(unittest.TestCase):
    """The bridge hands the runtime the edge; the edge relays the backend and refuses urllib's agent."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.workspace = self.temp / "work"
        self.workspace.mkdir()
        self.config = fakes.BackendConfig(str(uuid.uuid4()), str(uuid.uuid4()))
        loaded = engine.parse({"id": "slow", "description": "a slow answer", "steps": [
            {"id": "answer", "text": "slow answer", "delay_seconds": 0.6}]})
        self.script = fakes.InferenceScript(fakes.ChainScenario.create(windows=False), self.config.model,
                                            [loaded, *scenarios.load_models([scenarios.EXPECTATIONS["provider-402-quota"]]).values()])
        self.backend = fakes.FakeBackend(self.config, self.script).start()
        self.addCleanup(self.backend.close)
        self.edge = EdgeDouble(self.backend.base_url, profile="cloudflare").start()
        self.addCleanup(self.edge.stop)
        self.bridge = fakes.FakeBridge(self.backend, self.workspace, self.temp / "bridges",
                                       backend_url=self.edge.url).start()
        self.addCleanup(self.bridge.close)

    def call(self, path, payload=None, headers=None, user_agent="code4me2-agent/0.0.0-test"):
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(self.edge.url + path, data=data, method="POST" if data else "GET",
                                         headers={"Content-Type": "application/json", "User-Agent": user_agent,
                                                  **(headers or {})})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def token(self):
        body = {"workspace": str(self.workspace), "path_format": fakes.path_format(),
                "managed_protocol_version": "1", "launch_id": "l1"}
        request = urllib.request.Request(self.bridge.base_url + "/v1/grant", data=json.dumps(body).encode(),
                                         method="POST", headers={"Authorization": f"Bearer {self.bridge.capability}",
                                                                 "Content-Type": "application/json"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10) as response:
            granted = json.loads(response.read())
        self.assertEqual(self.edge.url, granted["backend_url"])
        status, _, exchanged = self.call("/api/acp/session/exchange", {"grant": granted["grant"]})
        self.assertEqual(200, status)
        return {"Authorization": f"Bearer {json.loads(exchanged)['acp_token']}"}

    def test_the_bridge_hands_out_the_edge_and_the_relay_labels_json(self):
        headers = self.token()
        status, response_headers, body = self.call(
            "/api/acp/inference", {"run_id": "r", "session_id": "s",
                                   "request": chat("[c4m-scenario:provider-402-quota] go")}, headers)
        self.assertEqual(402, status)
        self.assertEqual("application/json", response_headers["Content-Type"])
        self.assertEqual("cloudflare", response_headers["Server"])
        self.assertEqual("provider_credits_exhausted", json.loads(body)["error"]["code"])
        plain = fakes.FakeBridge(self.backend, self.workspace, self.temp / "plain")
        self.assertEqual(self.backend.base_url, plain.backend_url)

    def test_a_late_origin_gets_the_524_and_still_finishes(self):
        headers = self.token()
        self.edge.add(Rule("timeout", path_prefix=scenarios.INFERENCE_PATH, count=1, timeout_seconds=0.2))
        started = time.monotonic()
        status, _, body = self.call("/api/acp/inference", {"run_id": "r", "session_id": "s",
                                                           "request": chat("[c4m-scenario:slow] go")}, headers)
        self.assertEqual(524, status)
        self.assertIn(b"524", body)
        self.assertLess(time.monotonic() - started, 0.6)
        self.assertTrue(self.edge.wait_idle(10))
        (timed_out,) = [entry for entry in self.edge.log if entry.action == "timeout"]
        self.assertEqual(200, timed_out.late_upstream_status)

    def test_the_ua_control_and_the_runtime_verdict(self):
        ok, detail, data = driver.ua_block_control(self.edge)
        self.assertTrue(ok, detail)
        self.assertTrue(data["user_agent"].startswith("Python-urllib/"))
        self.assertEqual(403, data["http_status"])
        with EdgeDouble(self.backend.base_url, profile="plain") as plain:
            self.assertFalse(driver.ua_block_control(plain)[0])

        def judged(exchanges, control=(0,)):
            result = report.Report()
            driver.judge_edge_traffic(result, exchanges, control)
            return result.assertions[0]

        control = exchange("ua_block", user_agent="Python-urllib/3.13", path="/api/health")
        passed = judged([control, exchange("pass"), exchange("timeout")])
        self.assertEqual(report.PASS, passed.status)
        self.assertIn("code4me2-agent/0.0.0", passed.detail)
        self.assertEqual(report.FAIL, judged([control, exchange("ua_block")]).status)
        self.assertEqual(report.FAIL, judged([control, exchange("pass", user_agent="Python-urllib/3.12")]).status)
        self.assertEqual(report.FAIL, judged([control]).status)  # the runtime never used the edge


class PromptTest(unittest.TestCase):
    """A scenario turn past its bound is cancelled and reported, never waited on forever."""

    class Conn:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.sent = []

        def start_prompt(self, session_id, text):
            return 7

        def wait_response(self, request_id, method, timeout):
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        def send(self, payload):
            self.sent.append(payload)

    def test_answered_timed_out_and_refused(self):
        answered = driver.prompt_once(self.Conn([{"stopReason": "end_turn"}]), "s", "hi", 5, cancel_grace=1)
        self.assertEqual(({"stopReason": "end_turn"}, None), (answered.response, answered.error))
        conn = self.Conn([TimeoutError("late"), {"stopReason": "cancelled"}])
        late = driver.prompt_once(conn, "s", "hi", 5, cancel_grace=1)
        self.assertIsNone(late.response)
        self.assertIsInstance(late.error, TimeoutError)
        self.assertEqual([{"method": "session/cancel", "params": {"sessionId": "s"}}], conn.sent)
        quiet = self.Conn([TimeoutError("late")])
        self.assertIsInstance(driver.prompt_once(quiet, "s", "hi", 5).error, TimeoutError)
        self.assertEqual([], quiet.sent)  # the tools chat never cancels (its check is unchanged)
        refused = driver.prompt_once(self.Conn([driver.AcpError("session/prompt", {"code": -32603})]), "s", "hi", 5)
        self.assertIsInstance(refused.error, driver.AcpError)


class ReportFieldsTest(unittest.TestCase):
    def test_scenarios_list_and_named_checks(self):
        result = report.Report()
        result.add_scenario("edge-502-burst", [("model_requests", True, "1 model request", {"count": 1}),
                                               ("outcome", True, "answer", {})], model_requests=1, seconds=2.344,
                            model="chain-edge-answer")
        result.add_scenario("provider-404-model-gone", [("no_futile_resend_advice", False, "advises a resend", {})],
                            model_requests=1, seconds=0.5, wrong_for_participant="why")
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp, True)
        result.write(temp / "report.json")
        document = json.loads((temp / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report.FAIL, document["result"])
        names = [assertion["name"] for assertion in document["assertions"]]
        self.assertEqual(["scenario.edge-502-burst.model_requests", "scenario.edge-502-burst.outcome",
                          "scenario.provider-404-model-gone.no_futile_resend_advice"], names)
        self.assertEqual({"count": 1}, document["assertions"][0]["data"])
        first, second = document["scenarios"]
        self.assertEqual({"id": "edge-502-burst", "status": report.PASS, "model_requests": 1, "seconds": 2.34,
                          "model": "chain-edge-answer"}, {key: first[key] for key in first if key != "checks"})
        self.assertEqual([{"name": "scenario.edge-502-burst.model_requests", "status": report.PASS,
                           "detail": "1 model request"},
                          {"name": "scenario.edge-502-burst.outcome", "status": report.PASS, "detail": "answer"}],
                         first["checks"])
        self.assertEqual((report.FAIL, "why"), (second["status"], second["wrong_for_participant"]))
        lines = report.scenario_summary(document)
        self.assertTrue(lines[0].startswith("PASS  edge-502-burst"))
        self.assertIn("failed: no_futile_resend_advice", lines[1])
        self.assertIn("1/2 passed", lines[-1])
        self.assertEqual([], report.scenario_summary({"assertions": []}))

    def test_the_driver_names_a_documented_wrong_only_when_it_fails(self):
        chain = driver.Chain.__new__(driver.Chain)
        chain.report = report.Report()
        row = dataclasses.replace(scenarios.EXPECTATIONS["provider-402-quota"], wrong_for_participant="why")
        chain.record_scenario(row, [scenarios.Check("outcome", True, "ok")], 1, 0.4)
        chain.record_scenario(row, [scenarios.Check("no_futile_resend_advice", False, "advised")], 1, 0.4)
        passed, failed = chain.report.sections["scenarios"]
        self.assertNotIn("wrong_for_participant", passed)
        self.assertEqual("why", failed["wrong_for_participant"])
        self.assertEqual(row.model, failed["model"])
        self.assertEqual([], chain.report.findings)

    def test_the_driver_reports_a_reproduced_finding_once_and_never_as_a_failure(self):
        # The mechanism, on F4 and F5 as they were pinned before issue 20 fixed them (synthetic rows and findings:
        # since issue 20 no chain row is a recorded finding).
        chain = driver.Chain.__new__(driver.Chain)
        chain.report = report.Report()
        models = scenarios.load_models(scenarios.EXPECTATIONS.values(), "DRIVER")
        gone = scenarios.Finding("runtime.model_gone_advises_resend", "Gone model, resend advice.", "medium",
                                 "no_futile_resend_advice", ("src/code4me2_agent/adapters.py:1",))
        lost = scenarios.Finding("runtime.lost_response_not_retried", "Lost response, raw text.", "medium",
                                 "lost_response_handled", ("src/code4me2_agent/runtime_auth.py:1",))
        failed = dict(stop_reason="end_turn", adapter_stop_reason="error")
        rows = {
            "provider-404-model-gone": dataclasses.replace(
                scenarios.EXPECTATIONS["provider-404-model-gone"], wording=scenarios.UNREACHABLE, status=404,
                attempts=1, code=None, finding=gone.id, **failed),
            "edge-drop-response": dataclasses.replace(
                scenarios.EXPECTATIONS["edge-drop-response"], model_requests=1, outcome=scenarios.ERROR,
                answer_step=None, wording=scenarios.UNREACHABLE, status=None, attempts=1,
                edge_actions={"drop_response": 1}, finding=lost.id, **failed),
            "edge-502-burst": scenarios.EXPECTATIONS["edge-502-burst"],
        }
        with patch.dict(scenarios.FINDINGS, {gone.id: gone, lost.id: lost}):
            for row in rows.values():
                model = models[row.model]
                turn = turn_for(row, model)
                chain.record_scenario(row, scenarios.invariants(turn, model) + scenarios.judge(row, turn, model), 1, 0.1)
        document = chain.report.to_dict()
        self.assertEqual(report.PASS, document["result"])
        self.assertEqual(["runtime.model_gone_advises_resend", "runtime.lost_response_not_retried"],
                         [item["id"] for item in document["findings"]])
        self.assertEqual(["edge-drop-response"], document["findings"][1]["cases"])
        entries = {entry["id"]: entry for entry in document["scenarios"]}
        self.assertEqual(["runtime.model_gone_advises_resend"], entries["provider-404-model-gone"]["findings"])
        self.assertNotIn("findings", entries["edge-502-burst"])
        self.assertEqual(report.PASS, chain.report.status("scenario.provider-404-model-gone.pinned_finding"))
        self.assertIsNone(chain.report.status("scenario.provider-404-model-gone.no_futile_resend_advice"))
        lines = report.findings_summary(document)
        self.assertIn("2; they do not fail the chain", lines[0])
        self.assertIn("runtime.lost_response_not_retried", lines[2])
        self.assertNotIn("boom", json.dumps(document["findings"]), "records hold metadata only")

    def test_findings_merge_by_id_and_keep_only_their_metadata(self):
        result = report.Report()
        result.add_finding({"id": "x", "title": "T.", "severity": "low", "where": {}, "code": [], "cases": ["a"],
                            "body": "never kept"})
        result.add_finding({"id": "x", "cases": ["b", "a"]})
        self.assertEqual([{"id": "x", "title": "T.", "severity": "low", "where": {}, "code": [], "cases": ["a", "b"]}],
                         result.to_dict()["findings"])
        self.assertEqual([], report.Report().to_dict()["findings"])
        self.assertEqual([], report.findings_summary({"assertions": []}))
        with self.assertRaises(ValueError):
            result.add_finding({"title": "no id"})


if __name__ == "__main__":
    unittest.main()
