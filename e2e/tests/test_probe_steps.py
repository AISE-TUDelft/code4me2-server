"""The ``provider_probe`` step (issue 07, P5) against a stand-in for the backend container.

``FakeContainer`` answers the step's ``docker compose exec`` calls the way the real probe
does: it reads the double's ``/v1/models`` and ``/v1/key`` over loopback with the
connection's key and the provider User-Agent, makes one chat call per state file, and
prints a lane record. Switches make it misbehave the ways the step must catch. What the
real probe prints is pinned by ``tests/backend_tests/test_provider_probe.py`` and by the
backend layer against the real stack; these tests pin the step's orchestration and verdicts.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from code4me_e2e import probe_steps, steps
from code4me_e2e.config import load_scenario
from code4me_e2e.http import HttpResponse
from code4me_e2e.steps import Ctx, StepFailure
from code4me_e2e.stub_provider import StubProvider

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LABEL = "e2e-stub-probe-test"


def _json(status: int, payload: Any) -> HttpResponse:
    return HttpResponse(status, payload, json.dumps(payload), {"content-type": "application/json"})


def _http(method: str, url: str, headers: Dict[str, str], body: Optional[bytes] = None):
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with _OPENER.open(request, timeout=10) as answer:
            return answer.status, json.loads(answer.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, None


class FakeContainer:
    """``stack.compose`` for the step: the probe's exec, played against the double; ``rm`` succeeds."""

    def __init__(self, ctx: Ctx, *, always_pass: bool = False, leak: bool = False, call_twice: bool = False,
                 user_agent: str = probe_steps.PROVIDER_USER_AGENT, fail_with: Optional[BaseException] = None,
                 call_without_permission: bool = False, scope: Any = "label"):
        self.ctx = ctx
        self.always_pass, self.leak, self.call_twice = always_pass, leak, call_twice
        self.user_agent, self.fail_with = user_agent, fail_with
        self.call_without_permission, self.scope = call_without_permission, scope
        self.calls: List[List[str]] = []
        self.called: set = set()

    def __call__(self, scenario, args, *, check=False, timeout=900):
        self.calls.append(list(args))
        if "rm" in args:
            return subprocess.CompletedProcess(args, 0, "", "")
        if self.fail_with is not None:
            raise self.fail_with
        build = args[args.index("-e") + 1].split("=", 1)[1]
        allowed = "--allow-call" in args
        state_file = args[args.index("--state-file") + 1] if "--state-file" in args else None
        label = args[args.index("--connection") + 1]
        model = scenario.agent.model
        base = f"http://127.0.0.1:{self.ctx.get('stub_port')}/v1"
        headers = {"Authorization": f"Bearer {scenario.stack.stub_secret_value}", "User-Agent": self.user_agent}
        status, listing = _http("GET", base + "/models", headers)
        listed = status == 200 and model in [item["id"] for item in (listing or {}).get("data", [])]
        key_status, _ = _http("GET", base + "/key", headers)
        calls = 0
        answers = "NOT_ATTEMPTED"
        if (allowed or self.call_without_permission) and (self.call_twice or (state_file, model) not in self.called):
            self.called.add((state_file, model))
            calls = 1
            chat_status, _ = _http("POST", base + "/chat/completions", {**headers, "Content-Type": "application/json"},
                                   json.dumps({"model": model, "messages": [{"role": "user", "content": "x"}],
                                               "max_tokens": 1}).encode())
            answers = "PASS" if chat_status == 200 else "FAIL"
        checks = {"key_valid": "PASS" if key_status == 200 else "FAIL",
                  "model_listed": "PASS" if (listed or self.always_pass) else "FAIL",
                  "model_priced": "PASS", "quota_headroom": "PASS", "one_token_call": answers}
        leg = "FAIL" if "FAIL" in checks.values() else "PASS"

        def claim(needed):
            if not needed:
                return {"PASS": "PROVEN", "FAIL": "FAILED"}[leg]
            values = [checks[name] for name in needed]
            return "FAILED" if "FAIL" in values else "PROVEN" if set(values) == {"PASS"} else "NOT_RUN"

        document = {
            "schema": "code4me-e2e-lane/1", "lane": "production", "origin": "production",
            "deployed": {"code4me2-server": build, "code4me2": None},
            "model": {"mode": "production", "allow_call": allowed, "one_token_calls": calls},
            "legs": [{"id": "probe", "status": leg, "reason": "", "seconds": 0.1, "report": None, "checks": checks}],
            "claims": [{"id": f"production.{name}", "status": claim(needed)} for name, needed in (
                ("probe", ()), ("key_valid", ("key_valid",)), ("model_listed", ("model_listed", "model_priced")),
                ("quota_headroom", ("quota_headroom",)), ("one_token_call", ("one_token_call",)))],
            "connections": [{"label": label, "openrouter": True, "models": [{
                "model": model,
                "listed": {"status": checks["model_listed"], "code": None if listed else "model_not_listed"},
                "answers": {"status": answers,
                            "code": "within_12_hours" if answers == "NOT_ATTEMPTED" and allowed else None},
            }]}],
        }
        if self.scope == "label":
            document["scope"] = {"connection_labels": [label]}
        elif self.scope is not None:
            document["scope"] = self.scope
        stderr = f"debug: key {scenario.stack.stub_secret_value}\n" if self.leak else ""
        return subprocess.CompletedProcess(args, 0 if leg == "PASS" else 1, json.dumps(document), stderr)


class FakeBackend:
    def __init__(self, ctx: Ctx, *, base_url: Optional[str] = None, health: Optional[Dict[str, Any]] = None):
        self.ctx, self.base_url = ctx, base_url
        self.health = health if health is not None else {"status": "ok", "checks": {}, "build": None}

    def client(self, role: str) -> "FakeBackend":
        return self

    def get(self, path: str, **_: Any) -> HttpResponse:
        if path == "/api/research/provider-connections":
            return _json(200, {"connections": [{
                "connection_id": self.ctx.get("connection_id"), "label": LABEL, "is_active": True,
                "base_url": self.base_url or f"http://host.docker.internal:{self.ctx.get('stub_port')}/v1"}]})
        if path == "/api/health":
            return _json(200, self.health)
        raise AssertionError(f"unexpected GET {path}")


class ProbeStepTest(unittest.TestCase):
    def setUp(self) -> None:
        self.scenario = load_scenario()
        self.stub = StubProvider(expected_bearer=self.scenario.stack.stub_secret_value)
        self.stub.start(0)
        self.addCleanup(self.stub.stop)
        self.port = self.stub.port
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state = {"accounts": {}, "connection_id": "c-1", "study_id": "s-1", "stub_token": self.stub.token,
                 "stub_port": self.port}
        self.ctx = Ctx(self.scenario, state, Path(temporary.name) / "run-probe")
        self.ctx.stub = self.stub

    def run_step(self, container: Optional[FakeContainer] = None, backend: Optional[FakeBackend] = None):
        container = container or FakeContainer(self.ctx)
        backend = backend or FakeBackend(self.ctx)
        with patch.object(Ctx, "client", side_effect=backend.client), \
                patch.object(probe_steps.stack, "compose", side_effect=container):
            return container, probe_steps.provider_probe(self.ctx)

    def assert_stub_is_back(self) -> None:
        self.assertEqual(self.port, self.stub.port)
        status, payload = _http("GET", f"http://127.0.0.1:{self.port}/health", {})
        self.assertEqual((200, self.stub.token), (status, payload["token"]))
        # The stub still serves no model list: the step changed nothing on it.
        self.assertEqual(404, _http("GET", f"http://127.0.0.1:{self.port}/v1/models", {})[0])

    def test_a_faithful_probe_passes_healthy_then_fails_on_the_delisted_model(self):
        before = self.stub.request_count()
        container, details = self.run_step()
        probes = [call for call in container.calls if "agents.provider_probe" in call]
        self.assertEqual(3, len(probes))
        free, healthy, delisted = probes
        self.assertNotIn("--allow-call", free)  # the first run has no permission to call...
        self.assertNotIn("--state-file", free)
        self.assertEqual(healthy, delisted)  # ...the others share one state file: the 12-hour rule is exercised
        self.assertEqual(free, [item for item in healthy if item != "--allow-call"
                                and item != healthy[healthy.index("--state-file") + 1] and item != "--state-file"])
        self.assertEqual([["GET", "/v1/models"], ["GET", "/v1/key"]], details["free"]["double_received"])
        self.assertIn(["one_token_call", "NOT_ATTEMPTED"], details["free"]["checks"])
        self.assertEqual(0, details["free"]["exit_code"])
        command = healthy
        for flag, value in (("--state-file", None), ("--connection", LABEL), ("--openrouter-host", "host.docker.internal")):
            self.assertIn(flag, command)
            if value is not None:
                self.assertEqual(value, command[command.index(flag) + 1])
        self.assertEqual(["exec", "-T", "-e", f"CODE4ME_BUILD_SHA={details['build']}", "backend"], command[:5])
        self.assertEqual(["-m", "agents.provider_probe", "--json"], command[6:9])
        self.assertRegex(details["build"], r"^[0-9a-f]{40}$")
        self.assertTrue(any("rm" in call for call in container.calls))
        self.assertNotIn(self.scenario.stack.stub_secret_value, json.dumps(container.calls))
        self.assertEqual(0, details["healthy"]["exit_code"])
        self.assertEqual(1, details["delisted"]["exit_code"])
        self.assertEqual([["GET", "/v1/models"], ["GET", "/v1/key"], ["POST", "/v1/chat/completions"]],
                         details["healthy"]["double_received"])
        self.assertEqual([["GET", "/v1/models"], ["GET", "/v1/key"]], details["delisted"]["double_received"])
        self.assertIn(["model_listed", "FAIL"], details["delisted"]["checks"])
        self.assertIn(["one_token_call", "PASS"], details["healthy"]["checks"])
        self.assertEqual({"http_status": 200, "build": None}, details["health"])
        self.assert_stub_is_back()
        self.assertEqual(before, self.stub.request_count())  # no receipt landed on the stub

    def test_a_probe_that_says_ok_while_the_model_is_gone_fails_the_step(self):
        with self.assertRaises(StepFailure) as failure:
            self.run_step(FakeContainer(self.ctx, always_pass=True))
        problems = failure.exception.details["problems"]
        self.assertIn("delisted: the probe exited 0, expected 1", problems)
        self.assertIn("delisted: check model_listed is PASS, expected FAIL", problems)
        self.assert_stub_is_back()

    def test_a_probe_that_prints_the_key_fails_the_step_and_the_report_keeps_it_out(self):
        with self.assertRaises(StepFailure) as failure:
            self.run_step(FakeContainer(self.ctx, leak=True))
        details = failure.exception.details
        self.assertIn("healthy: the probe printed the connection's key", details["problems"])
        self.assertNotIn(self.scenario.stack.stub_secret_value, json.dumps(details))

    def test_a_probe_that_calls_without_permission_fails_the_step(self):
        with self.assertRaises(StepFailure) as failure:
            self.run_step(FakeContainer(self.ctx, call_without_permission=True))
        problems = failure.exception.details["problems"]
        self.assertIn("free: the double received [('GET', '/v1/models'), ('GET', '/v1/key'), ('POST', "
                      "'/v1/chat/completions')], expected [('GET', '/v1/models'), ('GET', '/v1/key')]", problems)
        self.assertIn("free: the record says 1 one-token call(s), expected 0", problems)

    def test_a_record_without_its_scope_fails_the_step(self):
        for scope in (None, {"connection_labels": None}):
            with self.subTest(scope=scope), self.assertRaises(StepFailure) as failure:
                self.run_step(FakeContainer(self.ctx, scope=scope))
            self.assertTrue(any(text.startswith("free: the record's scope is")
                                for text in failure.exception.details["problems"]))

    def test_a_stored_claim_that_disagrees_with_the_checks_fails_the_step(self):
        problems = probe_steps.judge(
            {"exit_code": 0, "document": {
                "schema": "code4me-e2e-lane/1", "lane": "production", "origin": "production",
                "deployed": {"code4me2-server": "1" * 40}, "scope": {"connection_labels": [LABEL]},
                "model": {"one_token_calls": 0},
                "legs": [{"id": "probe", "status": "PASS", "checks": dict(probe_steps.FREE_CHECKS, model_priced="FAIL")}],
                "claims": [{"id": claim_id, "status": "PROVEN"} for claim_id in probe_steps.PRODUCTION_CLAIMS]}},
            expected_exit=0, expected_checks=probe_steps.FREE_CHECKS, label=LABEL, model="m", build="1" * 40,
            chat_calls=0)
        self.assertIn("stored claim production.one_token_call is PROVEN, expected NOT_RUN", problems)
        self.assertIn("check model_priced is FAIL, expected PASS", problems)

    def test_an_unpriced_model_never_proves_model_listed(self):
        expected = probe_steps.expected_claims(dict(probe_steps.HEALTHY_CHECKS, model_priced="FAIL"), "FAIL")
        self.assertEqual("FAILED", expected["production.model_listed"])
        self.assertEqual("NOT_RUN", probe_steps.expected_claims(probe_steps.FREE_CHECKS, "PASS")[
            "production.one_token_call"])

    def test_a_second_call_within_12_hours_fails_the_step(self):
        with self.assertRaises(StepFailure) as failure:
            self.run_step(FakeContainer(self.ctx, call_twice=True))
        problems = " | ".join(failure.exception.details["problems"])
        self.assertIn("delisted: the double received", problems)
        self.assertIn("delisted: the record says 1 one-token call(s), expected 0", problems)

    def test_a_probe_without_the_provider_user_agent_fails_the_step(self):
        with self.assertRaises(StepFailure) as failure:
            self.run_step(FakeContainer(self.ctx, user_agent="Python-urllib/3.12"))
        self.assertTrue(any("User-Agent 'Python-urllib/3.12'" in text for text in failure.exception.details["problems"]))

    def test_the_stub_comes_back_when_the_probe_cannot_run(self):
        container = FakeContainer(self.ctx, fail_with=subprocess.TimeoutExpired(["docker"], 240))
        with self.assertRaises(StepFailure) as failure:
            self.run_step(container)
        self.assertIn("running the probe in the backend container failed", failure.exception.message)
        self.assert_stub_is_back()

    def test_a_connection_that_is_not_the_double_is_refused_before_the_probe_runs(self):
        container = FakeContainer(self.ctx)
        with self.assertRaises(StepFailure):
            self.run_step(container, FakeBackend(self.ctx, base_url="https://openrouter.ai/api/v1"))
        self.assertEqual([], container.calls)
        self.assert_stub_is_back()

    def test_health_without_the_build_field_fails_the_step(self):
        container = FakeContainer(self.ctx)
        with self.assertRaises(StepFailure) as failure:
            self.run_step(container, FakeBackend(self.ctx, health={"status": "ok", "checks": {}}))
        self.assertIn("build identity", failure.exception.message)
        self.assertEqual([], container.calls)


class JudgeTest(unittest.TestCase):
    def test_a_record_naming_another_deployed_commit_is_a_problem(self):
        document = {"schema": "code4me-e2e-lane/1", "lane": "production", "origin": "production",
                    "deployed": {"code4me2-server": "0" * 40}, "legs": [], "claims": []}
        problems = probe_steps.judge({"exit_code": 0, "document": document}, expected_exit=0,
                                     expected_checks=probe_steps.HEALTHY_CHECKS, label=LABEL, model="m",
                                     build="1" * 40, chat_calls=1)
        self.assertTrue(any("deployed code4me2-server" in text for text in problems))

    def test_no_record_at_all_is_a_problem(self):
        problems = probe_steps.judge({"exit_code": 1, "document": None}, expected_exit=0,
                                     expected_checks=probe_steps.HEALTHY_CHECKS, label=LABEL, model="m",
                                     build="1" * 40, chat_calls=1)
        self.assertEqual(["the probe exited 1, expected 0", "the probe printed no JSON lane record"], problems)

    def test_receipts_need_the_key_the_user_agent_and_the_policy_model(self):
        receipts = [{"method": "GET", "route": "/v1/models", "bearer_matches": False,
                     "user_agent": probe_steps.PROVIDER_USER_AGENT},
                    {"method": "POST", "route": "/v1/chat/completions", "bearer_matches": True,
                     "user_agent": probe_steps.PROVIDER_USER_AGENT, "model": "other", "stream": False}]
        problems = probe_steps.receipt_problems(receipts, [("GET", "/v1/models"), ("POST", "/v1/chat/completions")],
                                                model="m")
        self.assertEqual(2, len(problems))


class RegistrationTest(unittest.TestCase):
    def test_the_probe_runs_right_before_send_message_and_the_relay_slice_is_unchanged(self):
        order = steps.STEP_ORDER
        self.assertEqual(["acp_prepare", "provider_probe", "send_message"],
                         order[order.index("acp_prepare"): order.index("send_message") + 1])
        self.assertLess(order.index("provider_probe"), order.index("relay_provider_errors"))
        self.assertEqual(["send_message", "relay_tool_loop", "relay_provider_errors", "telemetry"],
                         order[order.index("send_message"): order.index("telemetry") + 1])
        self.assertIs(steps.STEPS["provider_probe"], steps.step_provider_probe)
        self.assertIn("provider_probe", steps.STEP_DESCRIPTIONS)


if __name__ == "__main__":
    unittest.main()
