"""Chain test: the loopback fakes and the scripted model (e2e/chain/fakes.py).

The last class drives the fakes with the real agent client code
(``code4me2_agent.runtime_auth``/``config``) when the server package and its
dependencies are importable, so fake and client cannot drift apart unnoticed.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import fakes  # noqa: E402


def call(method, url, payload=None, headers=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def tool_result(call_id, content):
    return {"role": "tool", "tool_call_id": call_id, "name": "x", "content": json.dumps(content)}


class FakeStack(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.workspace = self.temp / "C4M chain wörk"
        self.workspace.mkdir()
        self.scenario = fakes.ChainScenario.create(windows=False)
        self.config = fakes.BackendConfig(str(uuid.uuid4()), str(uuid.uuid4()))
        self.script = fakes.InferenceScript(self.scenario, self.config.model)
        self.backend = fakes.FakeBackend(self.config, self.script).start()
        self.addCleanup(self.backend.close)
        self.bridge = fakes.FakeBridge(self.backend, self.workspace, self.temp / "bridges").start()
        self.addCleanup(self.bridge.close)

    def grant(self, **overrides):
        body = {"workspace": str(self.workspace), "path_format": fakes.path_format(),
                "managed_protocol_version": "1", "launch_id": "launch-1", **overrides}
        return call("POST", self.bridge.base_url + "/v1/grant", body,
                    {"Authorization": f"Bearer {self.bridge.capability}"})

    def token(self):
        status, granted = self.grant()
        self.assertEqual(status, 200)
        status, exchanged = call("POST", self.backend.base_url + "/api/acp/session/exchange", {"grant": granted["grant"]})
        self.assertEqual(status, 200)
        return {"Authorization": f"Bearer {exchanged['acp_token']}"}


class BridgeTest(FakeStack):
    def test_discovery_record_is_private_and_names_the_workspace(self):
        record = json.loads(self.bridge.record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["protocol_version"], "1")
        self.assertEqual(record["base_url"], self.bridge.base_url)
        self.assertEqual(record["workspaces"], [{"workspace": os.path.realpath(self.workspace).replace("\\", "/"),
                                                 "path_format": fakes.path_format()}])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.bridge.record_path.stat().st_mode), 0o600)

    def test_status_requires_the_capability(self):
        self.assertEqual(call("GET", self.bridge.base_url + "/v1/status")[0], 401)
        status, body = call("GET", self.bridge.base_url + "/v1/status",
                            headers={"Authorization": f"Bearer {self.bridge.capability}"})
        self.assertEqual((status, body), (200, {"status": "ok", "protocol_version": "1"}))

    def test_grant_validation(self):
        other = self.temp / "other"
        other.mkdir()
        self.assertEqual(self.grant(workspace=str(other))[0], 403)
        self.assertEqual(self.grant(workspace=str(self.temp / "missing"))[0], 400)
        self.assertEqual(self.grant(path_format="windows" if os.name != "nt" else "posix")[0], 400)
        self.assertEqual(self.grant(managed_protocol_version="2")[0], 400)
        self.assertEqual(self.grant(launch_id=" ")[0], 400)
        wrong = call("POST", self.bridge.base_url + "/v1/grant", {}, {"Authorization": "Bearer nope"})
        self.assertEqual(wrong[0], 401)
        status, body = self.grant()
        self.assertEqual(status, 200)
        self.assertEqual(body["backend_url"], self.backend.base_url)
        self.assertEqual(body["managed_protocol_version"], "1")
        self.assertEqual(self.bridge.grants_issued, 1)


class BackendTest(FakeStack):
    def test_grant_is_single_use_and_scopes_the_token(self):
        status, granted = self.grant()
        url = self.backend.base_url + "/api/acp/session/exchange"
        status, first = call("POST", url, {"grant": granted["grant"]})
        self.assertEqual(status, 200)
        self.assertEqual(first["workspace"], os.path.realpath(self.workspace).replace("\\", "/"))
        self.assertEqual(call("POST", url, {"grant": granted["grant"]})[0], 401)
        headers = {"Authorization": f"Bearer {first['acp_token']}"}
        status, validated = call("POST", self.backend.base_url + "/api/acp/session/validate-or-refresh", {}, headers)
        self.assertEqual((status, validated["workspace"]), (200, first["workspace"]))
        self.assertEqual(call("POST", self.backend.base_url + "/api/acp/session/validate-or-refresh", {})[0], 401)

    def test_agent_config_managed_and_legacy(self):
        headers = self.token()
        status, managed = call("GET", self.backend.base_url + "/api/acp/agent-config?managed_protocol_version=1",
                               headers=headers)
        self.assertEqual((status, managed["transport"], managed["managed_protocol_version"]),
                         (200, "managed_backend", "1"))
        status, legacy = call("GET", self.backend.base_url + "/api/acp/agent-config", headers=headers)
        self.assertEqual((status, legacy["transport"]), (200, None))
        self.assertEqual(call("GET", self.backend.base_url + "/api/acp/agent-config?managed_protocol_version=9",
                              headers=headers)[0], 426)

    def test_runs_check_research_attribution(self):
        headers = self.token()
        url = self.backend.base_url + "/api/acp/runs"
        status, created = call("POST", url, {"run_id": "r1", "session_id": "s1",
                                             "enrollment_id": self.config.enrollment_id,
                                             "research_session_id": self.config.research_session_id}, headers)
        self.assertEqual(status, 201)
        self.assertEqual(created["policy"]["transport"], "managed_backend")
        self.assertEqual(call("POST", url, {"run_id": "r2", "session_id": "s1",
                                            "enrollment_id": str(uuid.uuid4())}, headers)[0], 409)
        self.assertEqual(call("POST", url, {"session_id": "s1"}, headers)[0], 422)
        self.assertEqual(len(self.backend.runs), 2)

    def test_inference_mirrors_the_managed_guards(self):
        headers = self.token()
        url = self.backend.base_url + "/api/acp/inference"
        base = {"run_id": "r1", "session_id": "s1"}
        self.assertEqual(call("POST", url, {**base, "request": {"messages": [], "stream": True}}, headers)[0], 400)
        self.assertEqual(call("POST", url, {**base, "request": {"input": "x", "messages": []}}, headers)[0], 400)
        forbidden = {"messages": [], "tools": [{"type": "function", "function": {"name": "delete_file"}}]}
        self.assertEqual(call("POST", url, {**base, "request": forbidden}, headers)[0], 403)
        self.assertEqual(self.backend.violations, ["delete_file"])
        allowed = {"messages": [{"role": "user", "content": "go"}],
                   "tools": [{"type": "function", "function": {"name": "read_file"}}]}
        status, completion = call("POST", url, {**base, "request": allowed}, headers)
        self.assertEqual(status, 200)
        self.assertEqual(completion["choices"][0]["finish_reason"], "tool_calls")

    def test_memory_ingest_and_unknown_routes(self):
        headers = self.token()
        memory = self.backend.base_url + "/api/agent/memory/s1"
        self.assertEqual(call("GET", memory, headers=headers)[0], 404)
        self.assertEqual(call("PUT", memory, {"messages": [{"role": "user", "content": "x"}]}, headers)[0], 200)
        status, stored = call("GET", memory, headers=headers)
        self.assertEqual((status, len(stored["messages"])), (200, 1))
        status, ingested = call("POST", self.backend.base_url + "/api/agent/events/ingest",
                                {"run": {"run_id": "r1"}, "events": [{}, {}]}, headers)
        self.assertEqual((status, ingested["ingested_event_count"]), (201, 2))
        self.assertEqual(call("GET", self.backend.base_url + "/api/nothing", headers=headers)[0], 404)
        self.assertEqual(call("GET", memory)[0], 401)


class InferenceScriptTest(unittest.TestCase):
    def setUp(self):
        self.scenario = fakes.ChainScenario.create(windows=True)
        self.script = fakes.InferenceScript(self.scenario, "m")
        self.tools = [{"type": "function", "function": {"name": "read_file"}}]

    def ask(self, messages, tools=True):
        request = {"messages": messages}
        if tools:
            request["tools"] = self.tools
        return self.script.respond(request)["choices"][0]["message"]

    def test_steps_follow_the_results_already_in_the_request(self):
        user = {"role": "user", "content": fakes.TOOLS_MARKER + " go"}
        steps = self.scenario.tool_steps()
        self.assertEqual([step.name for step in steps],
                         ["list_files", "read_file", "edit_file", "write_file", "git_version", "cmd_shim", "bat_relative",
                          "system_command"])
        messages = [user]
        for index, step in enumerate(steps):
            message = self.ask(messages)
            call_ = message["tool_calls"][0]
            self.assertEqual(call_["id"], fakes.InferenceScript.call_id("tools", index, step))
            self.assertEqual(call_["function"]["name"], step.tool)
            # A retried request gets the same answer: the script is stateless.
            self.assertEqual(self.ask(messages)["tool_calls"][0]["id"], call_["id"])
            messages = messages + [{"role": "assistant", "tool_calls": [call_]}, tool_result(call_["id"], {})]
        final = self.ask(messages)
        self.assertIn(self.scenario.answer_token, final["content"])
        self.assertEqual(set(self.script.results), {step.name for step in steps})

    def test_answer_token_is_planted_nowhere_an_agent_could_echo_it_from(self):
        # answer.token must prove the model's final message reached the client,
        # not that a tool result (file content, command output) was echoed.
        for windows in (True, False):
            scenario = fakes.ChainScenario.create(windows=windows)
            self.assertNotEqual(scenario.answer_token, scenario.token)
            planted = [scenario.notes_text(), scenario.read_marker, scenario.edit_old, scenario.edit_new,
                       scenario.created_name, scenario.created_content, scenario.shim_name, scenario.bat_name]
            planted += [json.dumps(step.arguments) for step in scenario.tool_steps() + scenario.hang_steps()]
            for text in planted:
                self.assertNotIn(scenario.answer_token, text)
            self.assertIn(scenario.answer_token, scenario.final_answer())
            self.assertNotIn(scenario.token, scenario.final_answer())

    def test_results_are_judged_by_each_step(self):
        steps = self.scenario.tool_steps()
        results = {
            "list_files": {"entries": ["notes.txt", "tool.bat"]},
            "read_file": {"content": f"2|{self.scenario.read_marker}"},
            "edit_file": {"status": "ok"},
            "write_file": {"error": "denied"},
            "git_version": {"exit_code": 0, "stdout": "git version 2.47.1.windows.1\n"},
            "cmd_shim": {"exit_code": 1, "stdout": "", "stderr": "not found"},
            "bat_relative": {"exit_code": 0, "stdout": "C4M-BAT-OK beta\r\n"},
            "system_command": {"exit_code": 0, "stdout": "C:\\Windows\\System32\\WHERE.EXE\r\n"},
        }
        messages = [{"role": "user", "content": "go"}]
        for index, step in enumerate(steps):
            call_id = fakes.InferenceScript.call_id("tools", index, step)
            messages.append(tool_result(call_id, results[step.name]))
        self.ask(messages)
        verdicts = {name: outcome["ok"] for name, outcome in self.script.results.items()}
        self.assertEqual(verdicts, {"list_files": True, "read_file": True, "edit_file": True, "write_file": False,
                                    "git_version": True, "cmd_shim": False, "bat_relative": True,
                                    "system_command": True})

    def test_hang_scenario_and_tool_less_requests(self):
        message = self.ask([{"role": "user", "content": [{"type": "text", "text": fakes.HANG_MARKER}]}])
        arguments = json.loads(message["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(arguments["argv"][0], "ping")
        self.assertEqual(arguments["timeout_seconds"], fakes.HANG_COMMAND_TIMEOUT_SECONDS)
        posix = fakes.ChainScenario.create(windows=False)
        self.assertEqual(posix.hang_steps()[0].arguments["argv"], ["sleep", "600"])
        self.assertEqual([step.name for step in posix.tool_steps()][-1], "git_version")
        self.assertIn(self.scenario.answer_token, self.ask([{"role": "user", "content": "x"}], tools=False)["content"])


def canonical(**overrides):
    """A canonical event as the proxy serialises it (``CanonicalEventV1.model_dump(mode="json")``)."""
    event = {"event_id": "e1", "schema_version": "1", "event_type": "interaction.completed", "source": "acp",
             "study_id": None, "enrollment_id": None, "research_session_id": None, "agent_run_id": None,
             "occurred_at": "2026-12-09T22:05:28.332293Z", "monotonic_ns": 12, "emitter_id": "acp-proxy:1",
             "emitter_sequence": 1, "correlations": {}, "lifecycle_state": None,
             "payload": {"end_reason": "host_closed"}, "metrics": {}, "privacy": {},
             "provenance": {"source": "acp", "source_event_id": None, "normalizer_version": "1",
                            "adapter_version": None, "fidelity": "normalized", "evidence_digest": None},
             "coverage": {"state": "AVAILABLE", "reason": None, "capability": None}}
    event.update(overrides)
    return event


class SpoolTest(unittest.TestCase):
    def setUp(self):
        self.spool = fakes.FakeSpool().start()
        self.addCleanup(self.spool.close)

    def post(self, body, capability=None):
        return call("POST", self.spool.endpoint, body,
                    {fakes.FakeSpool.CAPABILITY_HEADER: capability or self.spool.capability})

    def test_capability_schema_and_acknowledgements(self):
        event = canonical()
        self.assertEqual(self.post({"schema_version": "1", "events": [event]}, "wrong")[0], 401)
        self.assertEqual(self.spool.unauthorized, 1)
        self.assertEqual(self.post({"schema_version": "2", "events": []})[0], 400)
        self.assertEqual(self.post({"schema_version": "1", "events": "x"})[0], 400)
        status, ack = self.post({"schema_version": "1", "events": [event, event, {"event_type": "x"}]})
        self.assertEqual(status, 200)
        self.assertEqual(ack["accepted"], ["e1"])
        self.assertEqual(ack["duplicate"], ["e1"])
        self.assertEqual(ack["rejected"], [{"event_id": None, "reason": "invalid_event"}])
        stored = self.spool.snapshot()
        self.assertEqual([(e["event_type"], e["end_reason"]) for e in stored], [("interaction.completed", "host_closed")])
        self.assertEqual(call("GET", self.spool.endpoint)[0], 405)

    def intent(self, body, capability=None):
        url = self.spool.server.base_url + fakes.FakeSpool.WRITE_INTENT_PATH
        return call("POST", url, body, {fakes.FakeSpool.CAPABILITY_HEADER: capability or self.spool.capability})

    def test_write_intents_follow_the_plugins_ipc_contract(self):
        # ResearchSpoolIpcServer.handleWriteIntent (issue 09/15 of the hardening run).
        begin = {"op": "begin", "intent_id": "i1", "acp_session_id": "chat-1", "path": "/w/notes.txt"}
        self.assertEqual((401, {"error": "invalid capability"}), self.intent(begin, "wrong"))
        self.assertEqual((200, {"status": "recorded"}), self.intent(begin))
        self.assertEqual(["i1"], self.spool.open_write_intents())
        self.assertEqual((200, {"status": "ended"}), self.intent({"op": "end", "intent_id": "i1"}))
        self.assertEqual([], self.spool.open_write_intents())
        self.assertEqual({"i1": {"acp_session_id": "chat-1", "ended": True}}, self.spool.write_intents,
                         "metadata only: the path is never kept")
        refused = {"op": "begin", "intent_id": "i4", "acp_session_id": "chat-1", "path": "/w/refused.txt"}
        self.assertEqual((200, {"status": "recorded"}), self.intent(refused))
        self.assertEqual((200, {"status": "ended"}), self.intent({"op": "end", "intent_id": "i4", "immediate": True}))
        self.assertEqual({"acp_session_id": "chat-1", "ended": True, "immediate": True}, self.spool.write_intents.pop("i4"),
                         "an end for a refused write may say so (evidence 22)")
        for malformed in ({"op": "begin", "intent_id": "i2"}, {"op": "begin", "path": "/w/x"},
                          {"op": "rename", "intent_id": "i3"}, ["begin"]):
            with self.subTest(notice=malformed):
                self.assertEqual(400, self.intent(malformed)[0])
        self.assertEqual(413, self.intent({"op": "begin", "intent_id": "big", "path": "x" * 20_000})[0])
        self.assertEqual(405, call("GET", self.spool.server.base_url + fakes.FakeSpool.WRITE_INTENT_PATH)[0])
        self.assertEqual([], self.spool.snapshot(), "nothing is appended to the spool")

    def test_too_many_open_write_intents_is_503(self):
        with mock.patch.object(fakes.FakeSpool, "MAX_WRITE_INTENTS", 2):
            for number in (1, 2):
                self.assertEqual(200, self.intent({"op": "begin", "intent_id": f"i{number}", "path": "p"})[0])
            self.assertEqual(503, self.intent({"op": "begin", "intent_id": "i3", "path": "p"})[0])
            self.intent({"op": "end", "intent_id": "i1"})
            self.assertEqual(200, self.intent({"op": "begin", "intent_id": "i3", "path": "p"})[0])

    def test_a_failed_append_is_500_and_stores_nothing_then_recovers(self):
        event = canonical()
        self.spool.fail_appends(2)
        self.assertEqual((500, {"error": "spool unavailable"}), self.post({"schema_version": "1", "events": [event]}))
        self.assertEqual(500, self.post({"schema_version": "1", "events": [event]})[0])
        self.assertEqual(([], 2), (self.spool.snapshot(), self.spool.failed_appends))
        status, ack = self.post({"schema_version": "1", "events": [event]})
        self.assertEqual((200, ["e1"]), (status, ack["accepted"]), "the resend is accepted, once")

    def test_a_closed_pool_is_503_and_ended_collection_is_403(self):
        event = canonical()
        self.spool.close_pool()
        self.assertEqual(503, self.post({"schema_version": "1", "events": [event]})[0])
        self.assertEqual(503, self.post({"schema_version": "1", "events": [event]}, "wrong")[0],
                         "a refused hand-off is answered before anything is read")
        self.spool.close_pool(False)
        self.spool.refuse_deliveries()
        self.assertEqual(403, self.post({"schema_version": "1", "events": [event]})[0])
        self.assertEqual(403, self.intent({"op": "begin", "intent_id": "i", "path": "p"})[0])
        self.assertEqual(401, self.post({"schema_version": "1", "events": [event]}, "wrong")[0])
        self.assertEqual([], self.spool.snapshot())

    def test_events_the_ide_spool_cannot_parse_are_refused_and_never_stored(self):
        # CanonicalEvent.fromCanonicalMap: required keys, their types, the wire enumerations, init checks.
        broken = {
            "no-occurred": canonical(event_id="no-occurred", occurred_at=None),
            "no-provenance": canonical(event_id="no-provenance", provenance=None),
            "bad-source": canonical(event_id="bad-source", source="proxy"),
            "bad-fidelity": canonical(event_id="bad-fidelity", provenance={**canonical()["provenance"],
                                                                           "fidelity": "guessed"}),
            "no-normalizer": canonical(event_id="no-normalizer", provenance={**canonical()["provenance"],
                                                                             "normalizer_version": None}),
            "zero-sequence": canonical(event_id="zero-sequence", emitter_sequence=0),
            "text-sequence": canonical(event_id="text-sequence", emitter_sequence="1"),
            "bool-sequence": canonical(event_id="bool-sequence", emitter_sequence=True),
            "blank-emitter": canonical(event_id="blank-emitter", emitter_id=" "),
            "blank-type": canonical(event_id="blank-type", event_type=""),
            "bad-coverage": canonical(event_id="bad-coverage", coverage={"state": "MAYBE"}),
        }
        status, ack = self.post({"schema_version": "1", "events": list(broken.values())})
        self.assertEqual(status, 200)
        self.assertEqual(ack["accepted"], [])
        self.assertEqual(sorted(item["event_id"] for item in ack["rejected"]), sorted(broken))
        self.assertEqual({item["reason"] for item in ack["rejected"]}, {"invalid_event"})
        self.assertEqual(self.spool.snapshot(), [])
        self.assertEqual(len(self.spool.rejections()), len(broken))
        # Case and spacing the Kotlin fromWire parsers forgive stay accepted.
        status, ack = self.post({"schema_version": "1", "events": [canonical(event_id="ok", source=" ACP ",
                                                                             coverage={"state": "partial"})]})
        self.assertEqual(ack["accepted"], ["ok"])

    def test_events_for_another_activation_are_a_context_mismatch(self):
        spool = fakes.FakeSpool(context=fakes.SpoolContext(enrollment_id="enr", research_session_id="ses",
                                                           agent_run_id="run")).start()
        self.addCleanup(spool.close)
        events = [canonical(event_id="mine", enrollment_id="enr", research_session_id="ses", agent_run_id="run"),
                  canonical(event_id="unstamped"),
                  canonical(event_id="other-run", agent_run_id="someone-else"),
                  canonical(event_id="other-enrollment", enrollment_id="x")]
        status, ack = call("POST", spool.endpoint, {"schema_version": "1", "events": events},
                           {fakes.FakeSpool.CAPABILITY_HEADER: spool.capability})
        self.assertEqual(status, 200)
        self.assertEqual(ack["accepted"], ["mine", "unstamped"])
        self.assertEqual(ack["rejected"], [{"event_id": "other-run", "reason": "context_mismatch"},
                                           {"event_id": "other-enrollment", "reason": "context_mismatch"}])
        self.assertEqual([event["agent_run_id"] for event in spool.snapshot()], ["run", None])

    def test_the_servers_own_canonical_event_passes_the_spool_check(self):
        # The proxy serialises research.telemetry.models.CanonicalEventV1: the fake must accept it.
        source = str(E2E.parent / "src")
        if source not in sys.path:
            sys.path.append(source)
        try:
            from research.telemetry import models
        except Exception as error:  # noqa: BLE001 - optional cross-check
            self.skipTest(f"research.telemetry is not importable here: {error}")
        event = models.CanonicalEventV1(
            event_id=str(uuid.uuid4()), schema_version="1", event_type="interaction.completed", source="acp",
            enrollment_id=str(uuid.uuid4()), agent_run_id="run", occurred_at="2026-12-09T22:05:28Z",
            emitter_id="acp-proxy:1", emitter_sequence=1,
            provenance=models.Provenance(source="acp", normalizer_version="1"))
        self.assertIsNone(fakes.canonical_event_problem(event.model_dump(mode="json")))


class RealAgentClientTest(FakeStack):
    """The agent's own bridge/backend client against the fakes (when importable)."""

    def setUp(self):
        super().setUp()
        source = str(E2E.parent / "src")
        if source not in sys.path:
            sys.path.append(source)
        try:
            from code4me2_agent import runtime_auth
            from code4me2_agent.config import ServerAgentConfig
        except Exception as error:  # noqa: BLE001 - optional cross-check
            self.skipTest(f"code4me2_agent is not importable here: {error}")
        self.runtime_auth = runtime_auth
        self.ServerAgentConfig = ServerAgentConfig

    def test_managed_authorization_flow(self):
        environment = {
            "CODE4ME_BRIDGE_DIR": str(self.temp / "bridges"),
            "CODE4ME_RESEARCH_ENROLLMENT_ID": self.config.enrollment_id,
            "CODE4ME_RESEARCH_SESSION_ID": self.config.research_session_id,
        }
        with patch.dict(os.environ, environment):
            bridge = self.runtime_auth.discover_plugin_bridge(self.workspace)
            self.assertEqual(bridge.endpoint, self.bridge.base_url)
            authorization = self.runtime_auth.ManagedBridgeAuthorization()
            authorization.prepare_workspace(self.workspace)
            scope = authorization.authenticate()
            self.assertEqual(Path(scope.workspace).resolve(), self.workspace.resolve())
            config = authorization.server_agent_config
            self.assertEqual((config.model, config.approval_policy), (self.config.model, "per_step"))
            run = authorization.create_managed_run(run_id="run-1", session_id="session-1")
            policy = self.ServerAgentConfig.from_managed_payload(run)
            self.assertEqual(policy.tools, list(self.config.tools))
            completion = authorization.managed_inference(
                run_id="run-1", session_id="session-1",
                model_request={"messages": [{"role": "user", "content": fakes.TOOLS_MARKER}],
                               "tools": [{"type": "function", "function": {"name": "list_files"}}]},
            )
            self.assertEqual(completion["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "list_files")
        self.assertEqual(self.backend.runs[0]["enrollment_id"], self.config.enrollment_id)


if __name__ == "__main__":
    unittest.main()
