"""The scripted model double over real loopback HTTP (e2e/doubles/model.py)."""
from __future__ import annotations

import ast
import json
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from code4me_e2e.agent_provider import AgentProvider  # noqa: E402
from code4me_e2e.stub_provider import StubProvider  # noqa: E402
from doubles import fixtures, model, scenario  # noqa: E402
from doubles.model import ModelDouble  # noqa: E402

CHAT = "/v1/chat/completions"
GATEWAY = "/api/research/inference/v1/chat/completions"
TOOLS = [{"type": "function", "function": {"name": "list_files"}}]
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(double: ModelDouble, method: str, route: str, body: Any = None, *, headers: Optional[Dict[str, str]] = None,
         raw: Optional[bytes] = None) -> Tuple[int, Dict[str, str], bytes]:
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode("utf-8"))
    request = urllib.request.Request(double.base_url + route, data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with _OPENER.open(request, timeout=10) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()


def post(double: ModelDouble, body: Dict[str, Any], route: str = CHAT, **kwargs: Any) -> Tuple[int, Dict[str, str], Any]:
    status, headers, data = http(double, "POST", route, body, **kwargs)
    if headers.get("Content-Type", "").startswith("text/event-stream"):
        return status, headers, data.decode("utf-8")
    try:
        return status, headers, json.loads(data)
    except ValueError:
        return status, headers, data


def ask(scenario_id: Optional[str], *history: Dict[str, Any], tools: bool = True, **extra: Any) -> Dict[str, Any]:
    first = "go" if scenario_id is None else f"[c4m-scenario:{scenario_id}] go"
    body: Dict[str, Any] = {"model": "m", "messages": [{"role": "user", "content": first}, *history], **extra}
    if tools:
        body["tools"] = TOOLS
    return body


def tool_result(call_id: str, content: Any = None) -> Dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": json.dumps(content if content is not None else {})}


def sse_data(text: str) -> List[Any]:
    """Decoded ``data:`` payloads of an SSE body (``[DONE]`` kept as the string)."""
    frames = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                value = line[len("data: "):]
                frames.append(value if value == "[DONE]" else json.loads(value))
    return frames


def sse_events(text: str) -> List[str]:
    return [line[len("event: "):] for line in text.splitlines() if line.startswith("event: ")]


class DoubleTest(unittest.TestCase):
    """Starts a double with the whole shipped pack, its samples as variables."""

    def setUp(self) -> None:
        self.pack = scenario.load_pack()
        self.double = ModelDouble(token="TOKEN-123", scenarios=self.pack.values())
        self.double.start()
        self.addCleanup(self.double.stop)


class LifecycleTest(unittest.TestCase):
    def test_start_stop_restart_and_context_manager(self):
        double = ModelDouble()
        with self.assertRaises(RuntimeError):
            double.base_url
        port = double.start()
        self.assertEqual(port, double.start(), "a second start keeps the port")
        self.assertEqual(f"http://127.0.0.1:{port}", double.base_url)
        double.stop()
        double.stop()
        # The socket was closed and the thread joined: the same port binds again (Windows needs both).
        self.assertEqual(port, double.start(port))
        double.stop()
        with ModelDouble(token="ctx") as running:
            status, _, body = http(running, "GET", "/health")
            self.assertEqual((200, {"status": "ok", "token": "ctx"}), (status, json.loads(body)))
        with self.assertRaises(OSError):
            _OPENER.open(running.base_url + "/health", timeout=2)

    def test_a_busy_port_raises_instead_of_moving(self):
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            with self.assertRaises(OSError):
                ModelDouble().start(occupied.getsockname()[1])

    def test_stop_wakes_a_delayed_answer(self):
        slow = scenario.parse({"id": "slow", "description": "d",
                               "steps": [{"id": "a", "text": "late", "delay_seconds": 30}]})
        double = ModelDouble(scenarios=[slow], default="slow")
        double.start()
        finished: List[float] = []
        worker = threading.Thread(target=lambda: (http(double, "POST", CHAT, ask(None)), finished.append(time.monotonic())))
        worker.start()
        deadline = time.monotonic() + 5
        while double.request_count() == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        started = time.monotonic()
        double.stop()
        worker.join(timeout=10)
        self.assertLess(time.monotonic() - started, 6)
        self.assertTrue(finished, "the delayed request finished once the double stopped")


class RoutesTest(DoubleTest):
    def test_both_chat_routes_and_both_responses_routes_answer(self):
        for route in (CHAT, GATEWAY):
            status, _, body = post(self.double, ask(None), route)
            self.assertEqual((200, "chat.completion"), (status, body["object"]), route)
        for route in ("/v1/responses", "/responses"):
            status, _, body = post(self.double, {"model": "m", "input": "go"}, route)
            self.assertEqual((200, "response"), (status, body["object"]), route)
        self.assertEqual([CHAT, GATEWAY, "/v1/responses", "/responses"], [item["route"] for item in self.double.requests])

    def test_custom_chat_routes_replace_the_defaults(self):
        with ModelDouble(chat_routes=["/custom/chat"]) as double:
            self.assertEqual(200, post(double, ask(None), "/custom/chat")[0])
            self.assertEqual(404, post(double, ask(None), CHAT)[0])

    def listed(self):
        return [item["id"] for item in json.loads(http(self.double, "GET", "/v1/models")[2])["data"]]

    def test_models_lists_the_configured_ids(self):
        status, _, body = http(self.double, "GET", "/v1/models")
        self.assertEqual(200, status)
        self.assertEqual({"object": "list", "data": [{"id": model.DEFAULT_MODEL, "object": "model", "created": 0,
                                                       "owned_by": "code4me-e2e"}]}, json.loads(body))
        self.double.set_models(["a/one", "b/two"])
        self.assertEqual(["a/one", "b/two"], self.listed())
        self.double.set_models("solo/model")
        self.assertEqual(["solo/model"], self.listed())
        self.assertEqual(["models"] * 3, [item["served"] for item in self.double.requests])
        self.assertEqual("GET", self.double.requests[0]["method"])

    def test_key_document_and_invalid_key(self):
        with ModelDouble(key={"limit": 5.0, "limit_remaining": 4.5}, expected_bearer="right") as double:
            status, _, body = http(double, "GET", "/v1/key", headers={"Authorization": "Bearer right"})
            self.assertEqual(200, status)
            self.assertEqual({"data": {"label": "e2e-model-double", "usage": 0.0, "limit": 5.0, "limit_remaining": 4.5,
                                       "is_free_tier": False, "rate_limit": {"requests": 20, "interval": "10s"}}},
                             json.loads(body))
            double.set_key(is_free_tier=True, usage=1.25, rate_limit={"requests": 1, "interval": "1m"})
            data = json.loads(http(double, "GET", "/v1/key", headers={"Authorization": "Bearer right"})[2])["data"]
            self.assertEqual((True, 1.25, {"requests": 1, "interval": "1m"}),
                             (data["is_free_tier"], data["usage"], data["rate_limit"]))
            status, _, body = http(double, "GET", "/v1/key", headers={"Authorization": "Bearer wrong"})
            self.assertEqual(401, status)
            self.assertEqual(fixtures.get(model.INVALID_KEY_FIXTURE).body, body)
            self.assertEqual(["key", "key", "error:invalid_key"], [item["served"] for item in double.requests])
            with self.assertRaises(ValueError):
                double.set_key(balance=3)
        with self.assertRaises(ValueError):
            ModelDouble(key={"balance": 3})

    def test_everything_else_is_a_json_404_without_a_receipt(self):
        for method, route in (("GET", "/v1/embeddings"), ("POST", "/v1/embeddings"), ("GET", CHAT),
                              ("PUT", CHAT), ("DELETE", "/v1/models"), ("POST", "/v1/models"), ("GET", "/")):
            with self.subTest(method=method, route=route):
                status, headers, body = http(self.double, method, route, {} if method != "GET" else None)
                self.assertEqual(404, status)
                self.assertEqual("application/json", headers["Content-Type"])
                self.assertEqual("not_found", json.loads(body)["error"]["code"])
        self.assertEqual(200, http(self.double, "GET", "/health?probe=1")[0])
        self.assertEqual(0, self.double.request_count())

    def test_unparseable_requests_are_400_without_a_receipt(self):
        self.assertEqual(400, http(self.double, "POST", CHAT, raw=b"{")[0])
        self.assertEqual(400, http(self.double, "POST", "/v1/responses", raw=b"[1]")[0])
        self.assertEqual(400, http(self.double, "POST", CHAT, raw=b"\xff\xfe")[0])
        self.assertEqual(0, self.double.request_count())


class BuiltinTest(unittest.TestCase):
    """M8: with no scenario the double answers like StubProvider (chat) and AgentProvider (Responses)."""

    def test_chat_matches_stub_provider_completion_body(self):
        stub = StubProvider(token="TOKEN-123")
        with ModelDouble(token="TOKEN-123") as double:
            for requested in ("e2e-stub-model", "some/model", ""):
                with self.subTest(model=requested):
                    _, _, body = post(double, {"model": requested, "messages": [{"role": "user", "content": "x"}]})
                    expected = stub.completion_body(requested)
                    self.assertEqual("Stub answer: TOKEN-123", body["choices"][0]["message"]["content"])
                    for key in ("object", "created", "model", "choices", "usage"):
                        self.assertEqual(expected[key], body[key], key)
            self.assertEqual(["builtin"] * 3, [item["scenario"] for item in double.requests])
            self.assertEqual(({}, []), (double.results, double.issued))

    def test_responses_match_agent_provider(self):
        provider = AgentProvider(token="TOKEN-123")
        with ModelDouble(token="TOKEN-123") as double:
            _, _, body = post(double, {"model": "codex-model", "input": "x"}, "/v1/responses")
            expected = provider.response("codex-model")
            self.assertEqual(expected["output"][0]["content"], body["output"][0]["content"])
            for key in ("object", "status", "model", "usage"):
                self.assertEqual(expected[key], body[key], key)
            status, headers, text = post(double, {"model": "codex-model", "input": "x", "stream": True}, "/v1/responses")
            self.assertEqual((200, "text/event-stream"), (status, headers["Content-Type"]))
            self.assertIn("event: response.output_text.delta", text)
            self.assertIn('"type":"response.completed"', text)
            self.assertEqual("TOKEN-123", sse_data(text)[-1]["response"]["output"][0]["content"][0]["text"])

    def test_answer_overrides_the_chat_text_and_streams_like_agent_provider(self):
        with ModelDouble(token="TOKEN-123", answer="TOKEN-123") as double:
            _, _, body = post(double, {"model": "goose", "messages": []})
            self.assertEqual("TOKEN-123", body["choices"][0]["message"]["content"])
            status, headers, text = post(double, {"model": "goose", "stream": True, "messages": []})
            self.assertEqual((200, "text/event-stream"), (status, headers["Content-Type"]))
            self.assertIn('"content":"TOKEN-123"', text)
            self.assertTrue(text.endswith("data: [DONE]\n\n"))

    def test_a_token_is_generated_when_none_is_given(self):
        self.assertNotEqual(ModelDouble().token, ModelDouble().token)


class SelectionTest(DoubleTest):
    """M3: the marker in a user message picks the scenario; a typo is a 400 with a receipt."""

    def test_marker_default_and_use(self):
        _, _, body = post(self.double, ask("tool-loop-basic"))
        self.assertEqual("chain-tools-1-list_files", body["choices"][0]["message"]["tool_calls"][0]["id"])
        _, _, body = post(self.double, ask(None))
        self.assertEqual("Stub answer: TOKEN-123", body["choices"][0]["message"]["content"])
        self.double.use("parallel-tool-calls")
        _, _, body = post(self.double, ask(None))
        self.assertEqual(2, len(body["choices"][0]["message"]["tool_calls"]))
        _, _, body = post(self.double, ask("builtin"))
        self.assertEqual("Stub answer: TOKEN-123", body["choices"][0]["message"]["content"])
        self.double.use(None)
        post(self.double, ask(None))
        self.assertEqual("builtin", self.double.requests[-1]["scenario"])
        with self.assertRaises(KeyError):
            self.double.use("no-such-scenario")
        with self.assertRaises(ValueError):
            self.double.add(self.pack["tool-loop-basic"])
        with self.assertRaises(KeyError):
            ModelDouble(default="no-such-scenario")
        self.assertEqual(13, len(self.double.scenarios))

    def test_a_marker_only_counts_in_a_user_message(self):
        body = ask(None, {"role": "assistant", "content": "[c4m-scenario:tool-loop-basic]"})
        body["messages"].insert(0, {"role": "system", "content": "[c4m-scenario:tool-loop-basic]"})
        post(self.double, body)
        self.assertEqual("builtin", self.double.requests[-1]["scenario"])
        listed = {"model": "m", "tools": TOOLS, "messages": [
            {"role": "user", "content": [{"type": "text", "text": "[c4m-scenario:parallel-tool-calls]"}]}]}
        post(self.double, listed)
        self.assertEqual("parallel-tool-calls", self.double.requests[-1]["scenario"])
        post(self.double, {"model": "m", "input": [{"role": "user", "content": "[c4m-scenario:truncated-length] x"}]},
             "/v1/responses")
        self.assertEqual("truncated-length", self.double.requests[-1]["scenario"])

    def test_an_unknown_scenario_is_refused_and_leaves_a_receipt(self):
        for text in ("[c4m-scenario:tool-loop-basik]", "[c4m-scenario: ]"):
            with self.subTest(text=text):
                status, _, body = post(self.double, {"model": "m", "messages": [{"role": "user", "content": text}]})
                self.assertEqual(400, status)
                self.assertEqual("unknown_scenario", body["error"]["code"])
                self.assertEqual("error:unknown_scenario", self.double.requests[-1]["served"])
        self.assertEqual(["tool-loop-basik", ""], [item["scenario"] for item in self.double.requests])
        self.assertEqual({}, self.double.results)


class PositionOverHttpTest(DoubleTest):
    """M5 over the wire: results move the script on, retries and trimmed history do not."""

    def test_tool_loop_basic_end_to_end(self):
        loop = self.pack["tool-loop-basic"]
        history: List[Dict[str, Any]] = []
        good = {"list_files": {"entries": ["notes.txt"]}, "read_file": {"content": "read-marker C4M-CHAIN-SAMPLE"},
                "edit_file": {"status": "ok"}, "write_file": {"error": "denied"},
                "git_version": {"exit_code": 0, "stdout": "git version 2.47"}}
        for step in loop.steps[:-1]:
            _, _, body = post(self.double, ask("tool-loop-basic", *history))
            message = body["choices"][0]["message"]
            self.assertEqual("tool_calls", body["choices"][0]["finish_reason"])
            (issued,) = message["tool_calls"]
            self.assertEqual((step.calls[0].id, step.calls[0].name, step.calls[0].arguments),
                             (issued["id"], issued["function"]["name"], issued["function"]["arguments"]))
            _, _, again = post(self.double, ask("tool-loop-basic", *history))
            self.assertEqual(issued["id"], again["choices"][0]["message"]["tool_calls"][0]["id"], "a retry")
            history += [message, tool_result(issued["id"], good[step.id])]
        _, _, body = post(self.double, ask("tool-loop-basic", *history))
        self.assertEqual("All chain steps are done. C4M-ANSWER-SAMPLE", body["choices"][0]["message"]["content"])
        verdicts = {call: verdict["ok"] for call, verdict in self.double.results["tool-loop-basic"].items()}
        self.assertEqual({"chain-tools-1-list_files": True, "chain-tools-2-read_file": True,
                          "chain-tools-3-edit_file": True, "chain-tools-4-write_file": False,
                          "chain-tools-5-git_version": True}, verdicts)
        self.assertEqual("write_file", self.double.results["tool-loop-basic"]["chain-tools-4-write_file"]["step"])
        ids = [step.calls[0].id for step in loop.steps[:-1]]
        self.assertEqual([call for call in ids for _ in range(2)], self.double.issued)
        # First verdict wins: a later, different result for the same call changes nothing.
        post(self.double, ask("tool-loop-basic", tool_result(ids[3], {"status": "ok"})))
        self.assertFalse(self.double.results["tool-loop-basic"][ids[3]]["ok"])
        # Trimmed history: only the last result is left, the script still goes on to the answer.
        _, _, body = post(self.double, ask("tool-loop-basic", tool_result(ids[-1], good["git_version"])))
        self.assertIn("C4M-ANSWER-SAMPLE", body["choices"][0]["message"]["content"])
        # A request without tools skips to the answer, as the chain's script does.
        _, _, body = post(self.double, ask("tool-loop-basic", tools=False))
        self.assertIn("C4M-ANSWER-SAMPLE", body["choices"][0]["message"]["content"])

    def test_verify_first_answers_again_once_its_first_answer_is_in_the_request(self):
        verify = self.pack["verify-first-single-answer"]
        done = [tool_result("verify-first-write", {"status": "ok"})]
        _, _, body = post(self.double, ask("verify-first-single-answer", *done))
        first = body["choices"][0]["message"]["content"]
        self.assertEqual(verify.steps[1].text, first)
        nudged = done + [{"role": "assistant", "content": first},
                         {"role": "user", "content": "[Runtime check, not a message from the user] You changed x"}]
        _, _, body = post(self.double, ask("verify-first-single-answer", *nudged))
        self.assertEqual(verify.steps[2].text, body["choices"][0]["message"]["content"])

    def test_responses_function_calls_follow_the_same_script(self):
        def respond(*items):
            return post(self.double, {"model": "codex", "tools": TOOLS, "input": [
                {"role": "user", "content": "[c4m-scenario:parallel-tool-calls] go"}, *items]}, "/v1/responses")[2]

        body = respond()
        kinds = [item["type"] for item in body["output"]]
        self.assertEqual(["message", "function_call", "function_call"], kinds)
        self.assertEqual("Listing the workspace and reading the notes at once.", body["output"][0]["content"][0]["text"])
        calls = body["output"][1:]
        self.assertEqual(["parallel-list", "parallel-read"], [item["call_id"] for item in calls])
        outputs = [{"type": "function_call_output", "call_id": item["call_id"], "output": '{"entries": ["notes.txt"]}'}
                   for item in calls]
        body = respond(*calls, *outputs)
        self.assertEqual("Both tools answered. C4M-ANSWER-SAMPLE", body["output"][0]["content"][0]["text"])
        self.assertEqual({"parallel-list": True, "parallel-read": True},
                         {call: verdict["ok"] for call, verdict in self.double.results["parallel-tool-calls"].items()})


class FaultTest(DoubleTest):
    """M6: fault attempts count per (conversation, step); reset() starts them again."""

    def test_burst_then_answer_with_fixture_status_headers_and_body(self):
        library = fixtures.load("provider")
        statuses = []
        for _ in range(3):
            status, headers, body = post(self.double, ask("provider-5xx-burst"))
            statuses.append(status)
            if status == 502:
                self.assertEqual(json.loads(library["openrouter-502-provider-error"].body), body)
        self.assertEqual([502, 503, 200], statuses)
        self.assertEqual(["fault:provider/openrouter-502-provider-error", "fault:provider/openrouter-503-no-provider",
                          "text"], [item["served"] for item in self.double.requests])
        self.assertEqual([1, 2, 3], [item["attempt"] for item in self.double.requests])

        status, headers, body = post(self.double, ask("provider-429-then-ok"))
        self.assertEqual(429, status)
        for name in ("Retry-After", "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset"):
            self.assertEqual(library["openrouter-429-rate-limited"].header(name), headers.get(name), name)
        self.assertEqual("application/json", headers["Content-Type"])
        self.assertEqual(200, post(self.double, ask("provider-429-then-ok"))[0])

    def test_all_never_recovers_and_reset_restarts_the_count(self):
        for scenario_id, status in (("provider-402-quota", 402), ("provider-404-model-gone", 404),
                                    ("provider-403-refused", 403)):
            with self.subTest(scenario=scenario_id):
                self.assertEqual([status] * 3, [post(self.double, ask(scenario_id))[0] for _ in range(3)])
        self.assertEqual([429, 200], [post(self.double, ask("provider-429-then-ok"))[0] for _ in range(2)])
        self.double.reset()
        self.assertEqual([429, 200], [post(self.double, ask("provider-429-then-ok"))[0] for _ in range(2)])

    def test_each_conversation_counts_its_own_attempts(self):
        def opening(text):
            return {"model": "m", "messages": [{"role": "user", "content": f"[c4m-scenario:provider-429-then-ok] {text}"}]}

        self.assertEqual(429, post(self.double, opening("first chat"))[0])
        self.assertEqual(429, post(self.double, opening("second chat"))[0])
        later = opening("first chat")
        later["messages"].append({"role": "user", "content": "a later message does not start a new conversation"})
        self.assertEqual(200, post(self.double, later)[0])

    def test_malformed_bodies_are_http_200(self):
        steps = [{"id": "answer", "text": "recovered", "faults": [
            {"attempts": [1], "malformed": "truncated_json"}, {"attempts": [2], "malformed": "empty_body"},
            {"attempts": [3], "malformed": "html"}]}]
        broken = scenario.parse({"id": "broken", "description": "d", "steps": steps})
        with ModelDouble(scenarios=[broken], default="broken") as double:
            seen = [http(double, "POST", CHAT, ask(None)) for _ in range(4)]
        self.assertEqual([200] * 4, [status for status, _, _ in seen])
        self.assertEqual(model.MALFORMED_BODIES["truncated_json"][1], seen[0][2])
        self.assertRaises(ValueError, json.loads, seen[0][2])
        self.assertEqual(b"", seen[1][2])
        self.assertTrue(seen[2][1]["Content-Type"].startswith("text/html"))
        self.assertEqual("recovered", json.loads(seen[3][2])["choices"][0]["message"]["content"])
        self.assertEqual(set(scenario.MALFORMED_KINDS), set(model.MALFORMED_BODIES))

    def test_a_faulted_tool_step_issues_no_call_and_a_stream_gets_the_plain_error(self):
        steps = [{"id": "call", "faults": [{"attempts": [1], "fixture": "provider/openrouter-500-internal"}],
                  "tool_calls": [{"id": "c1", "name": "list_files", "arguments": {}}]}, {"id": "end", "text": "end"}]
        faulted = scenario.parse({"id": "faulted", "description": "d", "steps": steps})
        with ModelDouble(scenarios=[faulted], default="faulted") as double:
            status, headers, body = post(double, ask(None, stream=True))
            self.assertEqual((500, "application/json"), (status, headers["Content-Type"]))
            self.assertEqual([], double.issued)
            self.assertEqual(200, post(double, ask(None))[0])
            self.assertEqual(["c1"], double.issued)


class ModifierTest(unittest.TestCase):
    """Per-step finish_reason, reasoning, usage, delay_seconds and raw_arguments."""

    def double_for(self, *steps: Dict[str, Any]) -> ModelDouble:
        built = scenario.parse({"id": "modified", "description": "d", "steps": list(steps)})
        double = ModelDouble(scenarios=[built], default="modified")
        double.start()
        self.addCleanup(double.stop)
        return double

    def test_finish_reason_usage_and_reasoning(self):
        double = self.double_for({"id": "cut", "text": "partial", "finish_reason": "length", "reasoning": "why",
                                  "usage": {"prompt_tokens": 120, "completion_tokens": 16}})
        _, _, body = post(double, ask(None))
        choice = body["choices"][0]
        self.assertEqual("length", choice["finish_reason"])
        self.assertEqual(("why", "why"), (choice["message"]["reasoning"], choice["message"]["reasoning_content"]))
        self.assertEqual({"prompt_tokens": 120, "completion_tokens": 16, "total_tokens": 136}, body["usage"])
        _, _, body = post(double, {"model": "m", "input": "x"}, "/v1/responses")
        self.assertEqual(("incomplete", {"reason": "max_output_tokens"}), (body["status"], body["incomplete_details"]))
        self.assertEqual({"input_tokens": 120, "output_tokens": 16, "total_tokens": 136}, body["usage"])
        self.assertEqual({"type": "reasoning", "text": "why"},
                         {"type": body["output"][0]["type"], "text": body["output"][0]["summary"][0]["text"]})
        _, _, text = post(double, {"model": "m", "input": "x", "stream": True}, "/v1/responses")
        self.assertEqual("response.incomplete", sse_events(text)[-1])
        _, _, text = post(double, ask(None, stream=True))
        first = sse_data(text)[0]["choices"][0]["delta"]
        self.assertEqual({"role": "assistant", "reasoning": "why", "reasoning_content": "why", "content": "partial"}, first)

    def test_raw_arguments_are_sent_verbatim_with_content_beside_the_calls(self):
        double = self.double_for(
            {"id": "calls", "content": "doing two things", "tool_calls": [
                {"id": "bad", "name": "read_file", "raw_arguments": '{"path": "notes.txt"'},
                {"id": "good", "name": "list_files", "arguments": {"path": "."}}]},
            {"id": "end", "text": "end"})
        _, _, body = post(double, ask(None))
        message = body["choices"][0]["message"]
        self.assertEqual("doing two things", message["content"])
        self.assertEqual(['{"path": "notes.txt"', '{"path": "."}'],
                         [call["function"]["arguments"] for call in message["tool_calls"]])

    def test_delay_seconds_holds_the_answer(self):
        double = self.double_for({"id": "slow", "text": "late", "delay_seconds": 0.3})
        started = time.monotonic()
        self.assertEqual(200, post(double, ask(None))[0])
        self.assertGreaterEqual(time.monotonic() - started, 0.28)


class StreamingTest(DoubleTest):
    def test_chat_tool_calls_stream_as_deltas_with_usage_then_done(self):
        status, headers, text = post(self.double, ask("parallel-tool-calls", stream=True,
                                                      stream_options={"include_usage": True}))
        self.assertEqual((200, "text/event-stream"), (status, headers["Content-Type"]))
        frames = sse_data(text)
        self.assertEqual("[DONE]", frames[-1])
        self.assertTrue(text.endswith("data: [DONE]\n\n"))
        self.assertNotIn("event:", text, "Chat Completions streams carry data lines only")
        chunks = frames[:-1]
        self.assertTrue(all(chunk["object"] == "chat.completion.chunk" for chunk in chunks))
        self.assertEqual({"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}, chunks[-1]["usage"])
        self.assertEqual([], chunks[-1]["choices"])
        self.assertEqual("tool_calls", chunks[-2]["choices"][0]["finish_reason"])
        calls: Dict[int, Dict[str, str]] = {}
        deltas = 0
        for chunk in chunks[:-1]:
            for delta in chunk["choices"][0]["delta"].get("tool_calls", []):
                deltas += 1
                entry = calls.setdefault(delta["index"], {"id": "", "name": "", "arguments": ""})
                entry["id"] += delta.get("id", "")
                entry["name"] += delta.get("function", {}).get("name", "")
                entry["arguments"] += delta["function"].get("arguments", "")
        expected = self.pack["parallel-tool-calls"].steps[0].calls
        self.assertEqual([{"id": call.id, "name": call.name, "arguments": call.arguments} for call in expected],
                         [calls[index] for index in sorted(calls)])
        self.assertGreater(deltas, len(expected), "arguments arrive in more than one delta")
        _, _, plain = post(self.double, ask("parallel-tool-calls", stream=True))
        self.assertNotIn('"usage"', plain, "no usage frame unless stream_options.include_usage")

    def test_responses_function_calls_stream_as_argument_deltas(self):
        status, headers, text = post(self.double, {"model": "codex", "stream": True, "tools": TOOLS,
                                                   "input": "[c4m-scenario:reasoning-fields] go"}, "/v1/responses")
        self.assertEqual((200, "text/event-stream"), (status, headers["Content-Type"]))
        events = sse_events(text)
        self.assertEqual(["response.created", "response.in_progress"], events[:2])
        self.assertEqual("response.completed", events[-1])
        self.assertIn("response.function_call_arguments.done", events)
        payloads = sse_data(text)
        self.assertEqual(events, [payload["type"] for payload in payloads])
        arguments = "".join(payload["delta"] for payload in payloads
                            if payload["type"] == "response.function_call_arguments.delta")
        self.assertEqual(self.pack["reasoning-fields"].steps[0].calls[0].arguments, arguments)
        final = payloads[-1]["response"]
        self.assertEqual(["reasoning", "function_call"], [item["type"] for item in final["output"]])


class ReceiptTest(DoubleTest):
    """M7: metadata-only receipts with the documented fields."""

    FIELDS = {"receipt", "route", "method", "model", "stream", "message_count", "tool_result_count", "tools_count",
              "scenario", "step", "served", "attempt", "user_agent", "bearer_present"}

    def test_fields_counts_and_monotonic_receipts(self):
        body = ask("tool-loop-basic", {"role": "assistant", "content": None}, tool_result("chain-tools-1-list_files"))
        post(self.double, body, headers={"User-Agent": "c4m-test/1", "Authorization": "Bearer anything"})
        (receipt,) = self.double.requests
        self.assertEqual(self.FIELDS, set(receipt))
        self.assertEqual({"receipt": 1, "route": CHAT, "method": "POST", "model": "m", "stream": False,
                          "message_count": 3, "tool_result_count": 1, "tools_count": 1, "scenario": "tool-loop-basic",
                          "step": "read_file", "served": "tool_calls", "attempt": 1, "user_agent": "c4m-test/1",
                          "bearer_present": True}, receipt)
        before = self.double.request_count()
        post(self.double, ask(None))
        http(self.double, "GET", "/v1/models")
        self.assertEqual([2, 3], [item["receipt"] for item in self.double.requests_since(before)])
        self.assertEqual([], self.double.requests_since(self.double.request_count()))
        self.assertFalse(self.double.requests[-1]["bearer_present"])
        self.assertEqual([{"receipt": 1, "scenario": "tool-loop-basic", "step": "read_file", "served": "tool_calls",
                           "attempt": 1}, {"receipt": 2, "scenario": "builtin", "step": "answer", "served": "text",
                                           "attempt": 1}], self.double.served)

    def test_bearer_matches_only_when_a_bearer_is_expected(self):
        with ModelDouble(expected_bearer="c4m-secret-bearer") as double:
            for bearer in ("c4m-secret-bearer", "wrong", None):
                headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
                self.assertEqual(200, post(double, ask(None), GATEWAY, headers=headers)[0])
            self.assertEqual([True, False, False], [item["bearer_matches"] for item in double.requests])
            self.assertEqual([True, True, False], [item["bearer_present"] for item in double.requests])
            self.assertNotIn("c4m-secret-bearer", repr(double.requests))
        post(self.double, ask(None), headers={"Authorization": "Bearer c4m-secret-bearer"})
        self.assertNotIn("bearer_matches", self.double.requests[-1])

    def test_concurrent_requests_get_distinct_receipts(self):
        threads = [threading.Thread(target=post, args=(self.double, ask(None))) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(list(range(1, 9)), sorted(item["receipt"] for item in self.double.requests))


class PrivacyTest(DoubleTest):
    """INV3: nothing from a body, a prompt, a tool result or a credential is kept."""

    MARKER = "C4M-INV3-PRIVATE-MARKER"

    def test_no_marker_reaches_requests_results_issued_or_served(self):
        secret = self.MARKER
        leaky = {"status": secret, "stdout": secret, "stderr": secret, "output": secret, "error": secret,
                 "exit_code": 0, "entries": [secret]}
        headers = {"Authorization": f"Bearer {secret}", "Cookie": f"session={secret}"}
        call = {"id": "x", "type": "function", "function": {"name": "n", "arguments": secret}}
        history = [{"role": "system", "content": secret}, {"role": "assistant", "content": secret, "tool_calls": [call]}]
        history += [tool_result(f"chain-tools-{index}-{name}", leaky) for index, name in
                    enumerate(("list_files", "read_file", "edit_file", "write_file", "git_version"), 1)]
        body = ask("tool-loop-basic", *history)
        body["messages"][0]["content"] += " " + secret
        body["tools"] = [{"type": "function", "function": {"name": secret, "description": secret}}]
        body["metadata"] = {"note": secret}
        post(self.double, body, headers=headers)
        post(self.double, {**body, "stream": True}, headers=headers)
        post(self.double, ask("provider-429-then-ok", {"role": "user", "content": secret}), headers=headers)
        post(self.double, {"model": "codex", "input": [
            {"role": "user", "content": f"[c4m-scenario:parallel-tool-calls] {secret}"},
            {"type": "function_call_output", "call_id": "parallel-list", "output": json.dumps(leaky)},
            {"type": "function_call_output", "call_id": "parallel-read", "output": json.dumps(leaky)}]},
            "/v1/responses", headers=headers)
        http(self.double, "GET", "/v1/key", headers=headers)
        self.assertEqual(5, self.double.request_count())
        self.assertEqual(7, sum(len(calls) for calls in self.double.results.values()))
        for name, value in (("requests", self.double.requests), ("results", self.double.results),
                            ("issued", self.double.issued), ("served", self.double.served)):
            with self.subTest(view=name):
                self.assertNotIn(secret, json.dumps(value))
                self.assertNotIn(secret, repr(value))


class NoOutboundConnectionTest(unittest.TestCase):
    """INV2: the double and the scenario loader only ever listen."""

    SOURCES = (E2E / "doubles" / "model.py", E2E / "doubles" / "scenario.py")
    FORBIDDEN_MODULES = {"urllib.request", "http.client", "requests", "httpx", "aiohttp", "urllib3", "socket",
                         "ftplib", "smtplib", "asyncio", "ssl", "subprocess"}
    FORBIDDEN_TEXT = ("urllib.request", "http.client", "create_connection", "urlopen", ".connect(")

    def test_sources_import_no_client(self):
        for path in self.SOURCES:
            source = path.read_text(encoding="utf-8")
            imported = set()
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    imported.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module)
                    imported.update(f"{node.module}.{alias.name}" for alias in node.names)
            with self.subTest(source=path.name):
                self.assertEqual(set(), imported & self.FORBIDDEN_MODULES)
                for text in self.FORBIDDEN_TEXT:
                    self.assertNotIn(text, source)

    def test_serving_every_kind_of_answer_opens_no_connection(self):
        main = threading.current_thread()
        outbound: List[str] = []
        real_connect, real_create = socket.socket.connect, socket.create_connection

        def connect(sock, address):
            if threading.current_thread() is not main:
                outbound.append(f"connect {address!r}")
            return real_connect(sock, address)

        def create_connection(address, *args, **kwargs):
            if threading.current_thread() is not main:
                outbound.append(f"create_connection {address!r}")
            return real_create(address, *args, **kwargs)

        def lookup(*args, **kwargs):
            outbound.append(f"name lookup {args!r}")
            raise AssertionError("the double resolved a name")

        for patcher in (patch.object(socket.socket, "connect", connect),
                        patch.object(socket, "create_connection", create_connection),
                        patch.object(socket, "getfqdn", lookup), patch.object(socket, "gethostbyaddr", lookup)):
            patcher.start()
            self.addCleanup(patcher.stop)
        with ModelDouble(scenarios=scenario.load_pack().values(), expected_bearer="b") as double:
            for scenario_id in ("tool-loop-basic", "provider-5xx-burst", "provider-malformed-body", "no-such"):
                post(double, ask(scenario_id))
                post(double, ask(scenario_id, stream=True))
            post(double, {"model": "m", "stream": True, "input": "go"}, "/v1/responses")
            http(double, "GET", "/v1/models")
            http(double, "GET", "/v1/key", headers={"Authorization": "Bearer wrong"})
            self.assertEqual(11, double.request_count())
        self.assertEqual([], outbound)


class WrapperOptionsTest(unittest.TestCase):
    """Issue 04: the additive options StubProvider/AgentProvider need; their defaults change nothing."""

    def start(self, **options: Any) -> ModelDouble:
        double = ModelDouble(token="TOKEN-123", scenarios=scenario.load_pack().values(), **options)
        double.start()
        self.addCleanup(double.stop)
        return double

    def test_defaults_serve_every_optional_route_with_the_usual_usage(self):
        double = self.start()
        self.assertEqual(200, http(double, "GET", "/v1/models")[0])
        self.assertEqual(200, http(double, "GET", "/v1/key")[0])
        for route in model.RESPONSES_ROUTES:
            self.assertEqual(200, post(double, {"model": "m", "input": "x"}, route)[0])
        _, _, body = post(double, ask(None))
        self.assertEqual({"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}, body["usage"])
        _, _, body = post(double, {"model": "m", "input": "x"}, "/v1/responses")
        self.assertEqual({"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}, body["usage"])

    def test_unserved_routes_are_a_404_without_a_receipt(self):
        double = self.start(unserved=(model.MODELS_ROUTE, model.KEY_ROUTE, "/responses"))
        for method, route in (("GET", "/v1/models"), ("GET", "/v1/key"), ("POST", "/responses")):
            with self.subTest(route=route):
                status, headers, body = http(double, method, route, {} if method == "POST" else None)
                self.assertEqual(404, status)
                self.assertEqual("application/json", headers["Content-Type"])
                self.assertEqual("not_found", json.loads(body)["error"]["code"])
        self.assertEqual(0, double.request_count())
        self.assertEqual(200, post(double, {"model": "m", "input": "x"}, "/v1/responses")[0])
        self.assertEqual(200, http(double, "GET", "/health")[0])
        self.assertEqual(1, double.request_count())

    def test_only_optional_routes_can_be_left_unserved(self):
        for route in (CHAT, GATEWAY, "/health", "/v1/embeddings"):
            with self.subTest(route=route), self.assertRaisesRegex(ValueError, "unserved route"):
                ModelDouble(unserved=(route,))

    def test_chat_refusal_answers_every_chat_route_with_the_fixture_and_spares_responses(self):
        double = self.start(chat_refusal="provider/gateway-402-quota-exhausted")
        fixture = fixtures.get("provider/gateway-402-quota-exhausted")
        for route, body in ((CHAT, ask(None)), (GATEWAY, ask("tool-loop-basic")), (CHAT, ask("no-such", stream=True))):
            with self.subTest(route=route):
                status, headers, raw = http(double, "POST", route, body)
                self.assertEqual((fixture.status, fixture.body), (status, raw))
                self.assertEqual("application/json", headers["Content-Type"])
        status, _, body = post(double, {"model": "m", "input": "x"}, "/v1/responses")
        self.assertEqual((200, "TOKEN-123"), (status, body["output"][0]["content"][0]["text"]))
        served = [item["served"] for item in double.requests]
        self.assertEqual(["fault:provider/gateway-402-quota-exhausted"] * 3 + ["text"], served)
        self.assertEqual([None, None, None], [item["scenario"] for item in double.requests[:3]])
        self.assertEqual(([], {}), (double.issued, double.results), "a refused chat call reaches no scenario")

    def test_chat_refusal_must_name_a_shipped_fixture(self):
        with self.assertRaises(fixtures.FixtureError):
            ModelDouble(chat_refusal="provider/no-such-fixture")

    def test_default_usage_replaces_the_built_in_tokens_but_not_a_steps_own(self):
        double = self.start(default_usage={"chat": (1, 1)})
        _, _, body = post(double, ask(None))
        self.assertEqual({"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}, body["usage"])
        _, _, body = post(double, {"model": "m", "input": "x"}, "/v1/responses")
        self.assertEqual({"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}, body["usage"])
        own = scenario.parse({"id": "own", "description": "d", "steps": [
            {"id": "a", "text": "counted", "usage": {"prompt_tokens": 9, "completion_tokens": 8}}]})
        double.add(own)
        _, _, body = post(double, ask("own"))
        self.assertEqual({"prompt_tokens": 9, "completion_tokens": 8, "total_tokens": 17}, body["usage"])
        for bad in ({"embeddings": (1, 1)}, {"chat": (1,)}, {"chat": (-1, 1)}, {"chat": (1.5, 1)}):
            with self.subTest(default_usage=bad), self.assertRaisesRegex(ValueError, "default_usage"):
                ModelDouble(default_usage=bad)

    def test_add_receipt_numbers_caller_receipts_with_the_served_ones(self):
        double = self.start()
        post(double, ask(None))
        added = double.add_receipt({"model": "m", "message_count": 1, "stream": False})
        post(double, ask(None))
        self.assertEqual(2, added["receipt"])
        self.assertEqual([1, 2, 3], [item["receipt"] for item in double.requests])
        self.assertEqual({"model": "m", "message_count": 1, "stream": False, "receipt": 2, "scenario": None,
                          "step": None, "served": None, "attempt": None}, double.requests_since(1)[0])
        self.assertEqual([1, 3], [item["receipt"] for item in double.served], "caller receipts name no scenario")
        added["model"] = "changed"
        self.assertEqual("m", double.requests[1]["model"], "the returned receipt is a copy")


if __name__ == "__main__":
    unittest.main()
