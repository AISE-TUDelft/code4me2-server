"""Scenario files: format, validation, the shipped pack and position derivation (e2e/doubles/scenario.py)."""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import fakes  # noqa: E402
from doubles import fixtures, scenario  # noqa: E402
from doubles.scenario import RequestView, ScenarioError  # noqa: E402

PACK = {
    "tool-loop-basic", "verify-first-single-answer", "provider-429-then-ok", "provider-5xx-burst",
    "provider-402-quota", "provider-404-model-gone", "provider-403-refused", "truncated-length",
    "reasoning-fields", "malformed-tool-arguments", "parallel-tool-calls", "provider-malformed-body",
}

#: The example of the contract (issue 01, M4), verbatim apart from the declared sample.
EXAMPLE = {
    "id": "tool-loop-basic", "description": "what this scenario is for",
    "variables": {"answer_token": "C4M-ANSWER-SAMPLE"},
    "steps": [
        {"id": "list", "tool_calls": [
            {"id": "c-list", "name": "list_files", "arguments": {"path": "."},
             "expect": {"kind": "text", "contains": ["notes.txt"]}}]},
        {"id": "answer", "text": "All steps are done. ${answer_token}"}],
}


def chat(*messages, tools=True):
    payload = {"messages": list(messages)}
    if tools:
        payload["tools"] = [{"type": "function", "function": {"name": "list_files"}}]
    return RequestView.from_chat(payload)


def user(text):
    return {"role": "user", "content": text}


def assistant(text):
    return {"role": "assistant", "content": text}


def result(call_id, content="{}"):
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def parsed_or_none(raw):
    """``chain.fakes._parsed``: the chain hands its predicates the decoded result or None."""
    try:
        return json.loads(raw)
    except ValueError:
        return None


def edited(base, mutate):
    data = copy.deepcopy(base)
    mutate(data)
    return data


class FormatTest(unittest.TestCase):
    def test_the_contract_example_parses(self):
        parsed = scenario.parse(EXAMPLE, source="example.json")
        self.assertEqual(["list", "answer"], [step.id for step in parsed.steps])
        self.assertEqual(["tool_calls", "text"], [step.kind for step in parsed.steps])
        call = parsed.steps[0].calls[0]
        self.assertEqual(("c-list", "list_files", json.dumps({"path": "."})), (call.id, call.name, call.arguments))
        self.assertEqual(("text", ("notes.txt",)), (call.expect.kind, call.expect.contains))
        self.assertEqual("All steps are done. C4M-ANSWER-SAMPLE", parsed.steps[1].text)

    def test_variables_come_from_samples_or_the_caller_never_a_mix(self):
        data = edited(EXAMPLE, lambda d: (d["variables"].update(path="sample-dir"),
                                          d["steps"][0]["tool_calls"][0]["arguments"].update(path="${path}")))
        with_samples = scenario.parse(data)
        self.assertEqual({"path": "sample-dir"}, json.loads(with_samples.steps[0].calls[0].arguments))
        given = scenario.parse(data, {"path": "${answer_token}", "answer_token": "REAL", "unused": "fine"})
        # Substitution is one pass: a value that looks like a placeholder stays text.
        self.assertEqual({"path": "${answer_token}"}, json.loads(given.steps[0].calls[0].arguments))
        self.assertEqual("All steps are done. REAL", given.steps[1].text)
        with self.assertRaisesRegex(ScenarioError, r"\$\{path\}.*no value"):
            scenario.parse(data, {"answer_token": "REAL"})

    def test_placeholders_must_be_declared_and_declarations_used(self):
        with self.assertRaisesRegex(ScenarioError, r"x\.json: \$\{other\}: is used but not declared"):
            scenario.parse(edited(EXAMPLE, lambda d: d["steps"][1].update(text="${other}")), source="x.json")
        with self.assertRaisesRegex(ScenarioError, r"variables\.spare: is declared but never used"):
            scenario.parse(edited(EXAMPLE, lambda d: d["variables"].update(spare="s")))
        with self.assertRaisesRegex(ScenarioError, "is used but not declared"):
            scenario.parse(edited(EXAMPLE, lambda d: d["steps"][1].update(text="${ bad }")))

    def test_invalid_scenarios_are_refused_with_file_step_and_field(self):
        def step(index, **changes):
            return lambda d: d["steps"][index].update(changes)

        def call(**changes):
            return lambda d: d["steps"][0]["tool_calls"][0].update(changes)

        cases = {
            "unknown top key": (lambda d: d.update(extra=1), r"scenario: unknown key\(s\) extra"),
            "missing description": (lambda d: d.pop("description"), r"description: must be a non-empty string"),
            "reserved id": (lambda d: d.update(id="builtin"), r"id: 'builtin' is reserved"),
            "bad id": (lambda d: d.update(id="has space"), r"id: 'has space' must match"),
            "no steps": (lambda d: d.update(steps=[]), r"steps: must be a non-empty list"),
            "unknown step key": (step(1, temperature=0), r"steps\[1\]: unknown key\(s\) temperature"),
            "duplicate step id": (step(1, id="list"), r"step 'list': step ids must be unique"),
            "neither kind": (lambda d: d["steps"][1].pop("text"), r"step 'answer': give exactly one of tool_calls"),
            "both kinds": (step(1, tool_calls=[]), r"step 'answer': give exactly one of tool_calls and text"),
            "empty tool_calls": (step(0, tool_calls=[]), r"step 'list'.tool_calls: must be a non-empty list"),
            "content beside text": (step(1, content="x"), r"step 'answer'.content: is a non-empty string beside"),
            "finish reason": (step(1, finish_reason="done"), r"step 'answer'.finish_reason: must be one of"),
            "reasoning type": (step(1, reasoning=1), r"step 'answer'.reasoning: must be a string"),
            "usage key": (step(1, usage={"prompt_tokens": 1, "total_tokens": 2}),
                          r"step 'answer'.usage: unknown key\(s\) total_tokens"),
            "usage missing": (step(1, usage={"prompt_tokens": 1}), r"step 'answer'.usage: needs prompt_tokens"),
            "usage negative": (step(1, usage={"prompt_tokens": 1, "completion_tokens": -1}), r"\.usage: needs"),
            "delay negative": (step(1, delay_seconds=-1), r"step 'answer'.delay_seconds: must be a number"),
            "delay bool": (step(1, delay_seconds=True), r"step 'answer'.delay_seconds"),
            "unknown call key": (call(timeout=1), r"step 'list'.tool_calls\[0\]: unknown key\(s\) timeout"),
            "call id": (call(id=""), r"step 'list'.tool_calls\[0\].id: must be a non-empty string"),
            "both arguments": (call(raw_arguments="{}"), r"step 'list' call 'c-list': give exactly one of arguments"),
            "arguments list": (call(arguments=[1]), r"call 'c-list'.arguments: must be a JSON object"),
            "raw not string": (lambda d: d["steps"][0]["tool_calls"][0].update(raw_arguments=1) or
                               d["steps"][0]["tool_calls"][0].pop("arguments"), r"call 'c-list'.raw_arguments"),
            "expect kind": (call(expect={"kind": "json"}), r"call 'c-list'.expect.kind: must be one of"),
            "expect key": (call(expect={"kind": "success", "contains": "x"}),
                           r"call 'c-list'.expect: unknown key\(s\) contains"),
            "expect contains": (call(expect={"kind": "text", "contains": []}), r"expect.contains: must be a non-empty"),
            "ignore_case type": (call(expect={"kind": "command", "contains": "x", "ignore_case": "yes"}),
                                 r"expect.ignore_case: must be true or false"),
            "fault key": (step(1, faults=[{"attempts": [1], "malformed": "html", "status": 500}]),
                          r"step 'answer'.faults\[0\]: unknown key\(s\) status"),
            "fault attempts zero": (step(1, faults=[{"attempts": [0], "malformed": "html"}]), r"faults\[0\].attempts"),
            "fault attempts word": (step(1, faults=[{"attempts": "some", "malformed": "html"}]), r"\.attempts"),
            "fault attempts repeat": (step(1, faults=[{"attempts": [1, 1], "malformed": "html"}]), r"\.attempts"),
            "fault attempts bool": (step(1, faults=[{"attempts": [True], "malformed": "html"}]), r"\.attempts"),
            "fault both": (step(1, faults=[{"attempts": [1], "malformed": "html", "fixture": "provider/x"}]),
                           r"faults\[0\]: give exactly one of fixture and malformed"),
            "malformed kind": (step(1, faults=[{"attempts": [1], "malformed": "xml"}]), r"faults\[0\].malformed"),
            "fixture unresolved": (step(1, faults=[{"attempts": [1], "fixture": "provider/no-such-fixture"}]),
                                   r"faults\[0\].fixture: 'provider/no-such-fixture' does not resolve"),
            "edge fixture": (step(1, faults=[{"attempts": [1], "fixture": "edge/cloudflare-524"}]),
                             r"faults\[0\].fixture: 'edge/cloudflare-524': the model double replays provider"),
            "no text step": (lambda d: d["steps"].pop(), r"steps: need at least one text step"),
        }
        # Without placeholders, so removing a step cannot trip the variable checks first.
        plain = edited(EXAMPLE, lambda d: (d.pop("variables"), d["steps"][1].update(text="All steps are done.")))
        scenario.parse(plain)
        for name, (mutate, pattern) in cases.items():
            with self.subTest(case=name), self.assertRaisesRegex(ScenarioError, r"^broken\.json: .*" + pattern):
                scenario.parse(edited(plain, mutate), source="broken.json")

    def test_call_ids_texts_and_contents_must_be_unique(self):
        two_calls = edited(EXAMPLE, lambda d: d["steps"].insert(1, {"id": "again", "tool_calls": [
            {"id": "c-list", "name": "read_file", "arguments": {}}]}))
        with self.assertRaisesRegex(ScenarioError, r"step 'again' call 'c-list': call ids must be unique"):
            scenario.parse(two_calls)
        # Different placeholders, the same text after substitution.
        twins = edited(EXAMPLE, lambda d: (d["variables"].update(b="B"), d["variables"].update(a="B"),
                                           d["steps"].__setitem__(1, {"id": "one", "text": "say ${a}"}),
                                           d["steps"].append({"id": "two", "text": "say ${b}"}),
                                           d["variables"].pop("answer_token")))
        with self.assertRaisesRegex(ScenarioError, r"step 'one'.text: must be unique: step 'two' contains it"):
            scenario.parse(twins)
        inside = edited(EXAMPLE, lambda d: d["steps"][0].update(content="Doing it. All steps are done. C4M-ANSWER-SAMPLE"))
        with self.assertRaisesRegex(ScenarioError, r"step 'answer'.text: must be unique: step 'list' contains it"):
            scenario.parse(inside)

    def test_load_reads_utf8_and_requires_the_id_to_be_the_file_stem(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tool-loop-basic.json"
            path.write_text(json.dumps(edited(EXAMPLE, lambda d: d["steps"][1].update(text="grüße ✓ ${answer_token}")),
                                       ensure_ascii=False), encoding="utf-8")
            self.assertEqual("grüße ✓ C4M-ANSWER-SAMPLE", scenario.load(path).steps[1].text)
            other = Path(directory) / "renamed.json"
            other.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            with self.assertRaisesRegex(ScenarioError, r"renamed.json: id: 'tool-loop-basic' must equal the file stem"):
                scenario.load(other)
            broken = Path(directory) / "broken.json"
            broken.write_text("{", encoding="utf-8")
            with self.assertRaisesRegex(ScenarioError, "broken.json: not readable JSON"):
                scenario.load(broken)


class ResetInSecondsTest(unittest.TestCase):
    """Issue 21: a fault can serve a fixture's epoch X-RateLimit-Reset relative to now, so no case ages."""

    def daily(self, **fault):
        return {"id": "daily", "description": "d", "steps": [{"id": "s", "text": "after the limit",
                "faults": [dict({"attempts": "all", "fixture": "provider/openrouter-429-free-daily-limit"}, **fault)]}]}

    def test_it_is_read_and_validated(self):
        self.assertEqual(86400, scenario.parse(self.daily(reset_in_seconds=86400)).steps[0].faults[0].reset_in_seconds)
        self.assertIsNone(scenario.parse(self.daily()).steps[0].faults[0].reset_in_seconds)
        for bad in (0, -1, 1.5, "60", 30 * 86400 + 1, True):
            with self.subTest(bad=bad), self.assertRaisesRegex(ScenarioError, "reset_in_seconds"):
                scenario.parse(self.daily(reset_in_seconds=bad))
        no_reset = self.daily(reset_in_seconds=60)
        no_reset["steps"][0]["faults"][0]["fixture"] = "provider/openrouter-500-internal"
        with self.assertRaisesRegex(ScenarioError, "no absolute X-RateLimit-Reset"):
            scenario.parse(no_reset)
        malformed = {"id": "m", "description": "d", "steps": [{"id": "s", "text": "t", "faults": [
            {"attempts": [1], "malformed": "html", "reset_in_seconds": 60}]}]}
        with self.assertRaisesRegex(ScenarioError, "reset_in_seconds"):
            scenario.parse(malformed)

    def test_no_scenario_file_depends_on_a_fixed_reset_date(self):
        # A fault that serves a fixture whose X-RateLimit-Reset is an epoch time, and no Retry-After, must move it
        # relative to now: the relay reads such a reset to tell a daily limit from a short one, so the case would
        # change meaning once the date has passed (the 2027-01-01 daily-limit fixture). With a Retry-After the
        # relay never reads the reset (openrouter-429-rate-limited).
        paths = sorted(scenario.SCENARIO_DIR.rglob("*.json"))
        self.assertTrue(paths)
        checked = 0
        for path in paths:
            loaded = scenario.load(path)
            for step in loaded.steps:
                for fault in step.faults:
                    if fault.fixture is not None and scenario.absolute_reset(fault.fixture) is not None \
                            and fault.fixture.header("Retry-After") is None:
                        checked += 1
                        with self.subTest(scenario=loaded.id, step=step.id):
                            self.assertIsNotNone(fault.reset_in_seconds,
                                                 f"{path.name}: {fault.fixture_ref} has a fixed reset date")
        self.assertGreaterEqual(checked, 1, "the relay's daily-limit case is among them")


class PackTest(unittest.TestCase):
    def test_all_twelve_scenarios_load_with_their_samples(self):
        self.assertEqual(PACK, {path.stem for path in scenario.SCENARIO_DIR.glob("*.json")})
        pack = scenario.load_pack()
        self.assertEqual(PACK, set(pack))
        for scenario_id, loaded in pack.items():
            with self.subTest(scenario=scenario_id):
                self.assertTrue(loaded.description.strip())
                self.assertEqual(scenario_id + ".json", loaded.source)
                self.assertNotIn("${", repr(loaded))
                self.assertTrue(scenario.samples(scenario_id), "every pack scenario documents its sample variables")
                self.assertEqual(loaded, scenario.named(scenario_id, scenario.samples(scenario_id)))

    def test_values_per_scenario_and_unknown_ids(self):
        pack = scenario.load_pack({"provider-429-then-ok": {"answer_token": "REAL-TOKEN"}})
        self.assertIn("REAL-TOKEN", pack["provider-429-then-ok"].steps[-1].text)
        self.assertIn("C4M-ANSWER-SAMPLE", pack["provider-5xx-burst"].steps[-1].text)
        with self.assertRaisesRegex(ScenarioError, "unknown scenario"):
            scenario.load_pack({"no-such-scenario": {}})
        with self.assertRaisesRegex(ScenarioError, r"\$\{answer_token\}.*no value"):
            scenario.load_pack({"provider-429-then-ok": {}})

    def test_provider_scenarios_name_the_fixtures_they_promise(self):
        pack = scenario.load_pack()

        def faults(scenario_id):
            return [(sorted(fault.attempts) if fault.attempts is not None else "all", fault.label)
                    for step in pack[scenario_id].steps for fault in step.faults]

        self.assertEqual([([1], "fault:provider/openrouter-429-rate-limited")], faults("provider-429-then-ok"))
        self.assertEqual([([1], "fault:provider/openrouter-502-provider-error"),
                          ([2], "fault:provider/openrouter-503-no-provider")], faults("provider-5xx-burst"))
        self.assertEqual([("all", "fault:provider/openrouter-402-insufficient-credits")], faults("provider-402-quota"))
        self.assertEqual([("all", "fault:provider/openrouter-404-no-endpoints")], faults("provider-404-model-gone"))
        self.assertEqual([("all", "fault:provider/openrouter-403-moderation")], faults("provider-403-refused"))
        self.assertEqual([([1], "malformed:truncated_json")], faults("provider-malformed-body"))
        self.assertEqual(429, pack["provider-429-then-ok"].steps[0].faults[0].fixture.status)
        self.assertEqual("length", pack["truncated-length"].steps[0].finish_reason)
        self.assertIsNotNone(pack["reasoning-fields"].steps[0].reasoning)
        self.assertRaises(ValueError, json.loads, pack["malformed-tool-arguments"].steps[0].calls[0].arguments)
        self.assertEqual(2, len(pack["parallel-tool-calls"].steps[0].calls))

    def test_provider_fixture_library(self):
        self.assertEqual([], fixtures.verify("provider"))
        library = fixtures.load("provider")
        required = {
            "openrouter-400-context-length": 400, "openrouter-401-invalid-key": 401,
            "openrouter-402-insufficient-credits": 402, "openrouter-403-moderation": 403,
            "openrouter-404-no-endpoints": 404, "openrouter-408-timeout": 408,
            "openrouter-429-rate-limited": 429, "openrouter-429-free-daily-limit": 429,
            "openrouter-500-internal": 500, "openrouter-502-provider-error": 502,
            "openrouter-503-no-provider": 503, "openrouter-200-choice-error": 200,
            "openrouter-200-top-level-error": 200, "gateway-402-quota-exhausted": 402,
        }
        for identifier, status in required.items():
            with self.subTest(fixture=identifier):
                fixture = library[identifier]
                self.assertEqual(status, fixture.status)
                self.assertEqual("application/json", fixture.header("Content-Type"))
                json.loads(fixture.body)
                # The root adds captured bodies later as new ids; nothing here was captured.
                self.assertIn(fixture.provenance["kind"], ("documented", "constructed"))
                if fixture.provenance["kind"] == "documented":
                    self.assertIn("https://openrouter.ai/docs/", fixture.provenance["source"])
                    self.assertIn("read 2026-12-19", fixture.provenance["source"])
        limited = library["openrouter-429-rate-limited"]
        self.assertTrue(limited.header("Retry-After"))
        for name in ("X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset"):
            self.assertTrue(limited.header(name), name)
        self.assertIn("metadata", json.loads(library["openrouter-502-provider-error"].body)["error"])
        self.assertIn("error", json.loads(library["openrouter-200-top-level-error"].body))
        self.assertIn("error", json.loads(library["openrouter-200-choice-error"].body)["choices"][0])
        gateway = json.loads(library["gateway-402-quota-exhausted"].body)
        from code4me_e2e.agent_provider import AgentProvider
        self.assertEqual(AgentProvider().quota_refusal(), gateway)


class ChainParityTest(unittest.TestCase):
    """``tool-loop-basic`` is the chain's script (``chain/fakes.py``) as a file."""

    def setUp(self):
        self.chain = fakes.ChainScenario.create(windows=False)
        values = {name: getattr(self.chain, name) for name in
                  ("read_marker", "edit_old", "edit_new", "created_name", "created_content", "answer_token")}
        self.loaded = scenario.named("tool-loop-basic", values)

    def test_steps_arguments_and_answer_match_the_chain(self):
        steps = self.chain.tool_steps()
        self.assertEqual([step.name for step in steps] + ["answer"], [step.id for step in self.loaded.steps])
        for index, (mine, theirs) in enumerate(zip(self.loaded.steps, steps)):
            (call,) = mine.calls
            self.assertEqual(fakes.InferenceScript.call_id("tools", index, theirs), call.id)
            self.assertEqual(theirs.tool, call.name)
            self.assertEqual(json.dumps(theirs.arguments), call.arguments)
        self.assertEqual(self.chain.final_answer(), self.loaded.steps[-1].text)

    def test_expectations_reach_the_same_verdicts_as_the_chain_predicates(self):
        samples = [
            {"entries": ["notes.txt"]}, {"status": "error", "entries": ["notes.txt"]}, {"entries": []},
            {"content": f"2|{self.chain.read_marker}"}, {"status": "ok"}, {"error": "denied"}, {"status": "denied"},
            {"exit_code": 0, "stdout": "git version 2.47.1\n"}, {"exit_code": 1, "stdout": "git version"},
            {"exit_code": True, "stdout": "git version"}, {"exit_code": 0, "stderr": "GIT VERSION"}, [], None, "",
        ]
        raws = [json.dumps(item) for item in samples] + ["notes.txt as plain text", "", "{broken"]
        for mine, theirs in zip(self.loaded.steps, self.chain.tool_steps()):
            for raw in raws:
                with self.subTest(step=mine.id, raw=raw):
                    self.assertEqual(theirs.expect(parsed_or_none(raw), raw)[0], mine.calls[0].expect.check(raw)[0])


class ExpectTest(unittest.TestCase):
    """The three predicates, ported exactly; details never repeat the result's text."""

    SECRET = "C4M-PRIVATE-RESULT-TEXT"

    def cases(self):
        return [
            (scenario.Expect("text", ("needle",)), fakes.expect_text("needle")),
            (scenario.Expect("text", ("a", "b")), fakes.expect_text("a", "b")),
            (scenario.Expect("command", ("OK",)), fakes.expect_command("OK")),
            (scenario.Expect("command", ("ok",), ignore_case=True), fakes.expect_command("ok", ignore_case=True)),
            (scenario.Expect("success"), fakes.expect_success()),
        ]

    def test_verdicts_match_chain_fakes(self):
        raws = ['{"x": "needle"}', '{"status": "failed", "x": "needle"}', '{"status": "cancelled"}', "needle",
                '{"x": "a b"}', '{"exit_code": 0, "stdout": "OK"}', '{"exit_code": 0, "output": "ok"}',
                '{"exit_code": 2, "stdout": "OK"}', '{"exit_code": false, "stdout": "OK"}', '{"error": ""}',
                '{"error": "boom"}', '{"status": "completed"}', '"needle"', "[1]", "", "null"]
        for mine, theirs in self.cases():
            for raw in raws:
                with self.subTest(kind=mine.kind, raw=raw):
                    self.assertEqual(theirs(parsed_or_none(raw), raw)[0], mine.check(raw)[0])

    def test_details_hold_metadata_only(self):
        raws = [json.dumps({"status": self.SECRET, "stdout": self.SECRET, "stderr": self.SECRET,
                            "output": self.SECRET, "error": self.SECRET, "exit_code": 0}), self.SECRET]
        for mine, _ in self.cases():
            for raw in raws:
                with self.subTest(kind=mine.kind):
                    self.assertNotIn(self.SECRET, mine.check(raw)[1])
        self.assertEqual("status=denied error=None", scenario.Expect("success").check('{"status": "denied"}')[1])
        self.assertEqual("status=<other> missing=['needle']",
                         scenario.Expect("text", ("needle",)).check(json.dumps({"status": self.SECRET}))[1])


class PositionTest(unittest.TestCase):
    """SPEC D2: the step comes from the request alone."""

    def setUp(self):
        self.loop = scenario.named("tool-loop-basic")
        self.ids = [call.id for step in self.loop.steps for call in step.calls]

    def served(self, view):
        return self.loop.next_step(view).id

    def test_each_result_moves_one_step_and_a_retry_gets_the_same_step(self):
        messages = [user("go")]
        for step in self.loop.steps[:-1]:
            self.assertEqual(step.id, self.served(chat(*messages)))
            self.assertEqual(step.id, self.served(chat(*messages)), "a retried request gets the same step")
            messages.append(result(step.calls[0].id))
        self.assertEqual("answer", self.served(chat(*messages)))
        messages.append(assistant(self.loop.steps[-1].text))
        self.assertEqual("answer", self.served(chat(*messages)), "every step done: the last text step again")

    def test_history_trimmed_from_the_front_keeps_the_position(self):
        # Compaction dropped the first three results; only the fourth survives.
        trimmed = chat(user("summary of earlier work"), result(self.ids[3]))
        self.assertEqual("git_version", self.served(trimmed))
        self.assertEqual("answer", self.served(chat(user("x"), assistant(self.loop.steps[-1].text))))

    def test_requests_without_tools_skip_tool_steps(self):
        self.assertEqual("answer", self.served(chat(user("go"), tools=False)))
        self.assertEqual("answer", self.served(RequestView.from_chat({"messages": [user("go")], "tools": []})))

    def test_text_steps_are_done_when_an_assistant_message_holds_them(self):
        verify = scenario.named("verify-first-single-answer")
        first, second = verify.steps[1].text, verify.steps[2].text
        base = [user("change it"), result("verify-first-write")]
        self.assertEqual("first-answer", verify.next_step(chat(*base)).id)
        # The text in a user message does not count; in an assistant message (with more around it) it does.
        self.assertEqual("first-answer", verify.next_step(chat(*base, user(first))).id)
        nudged = chat(*base, assistant(f"{first}\n\n(kept)"), user("[Runtime check, not a message from the user]"))
        self.assertEqual("second-answer", verify.next_step(nudged).id)
        self.assertEqual("second-answer", verify.next_step(chat(*base, assistant(first), assistant(second))).id)

    def test_parallel_calls_need_every_result(self):
        parallel = scenario.named("parallel-tool-calls")
        self.assertEqual("both", parallel.next_step(chat(user("go"), result("parallel-list"))).id)
        self.assertEqual("answer", parallel.next_step(chat(user("go"), result("parallel-list"),
                                                           result("parallel-read"))).id)

    def test_responses_requests(self):
        view = RequestView.from_responses({"tools": [{}], "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "go [c4m-scenario:tool-loop-basic]"}]},
            {"type": "function_call", "call_id": self.ids[0], "name": "list_files", "arguments": "{}"},
            {"type": "function_call_output", "call_id": self.ids[0], "output": '{"entries": ["notes.txt"]}'},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "listed"}]},
        ]})
        self.assertEqual("read_file", self.served(view))
        self.assertEqual("tool-loop-basic", view.marker())
        self.assertEqual({"chain-tools-1-list_files": {"ok": True, "detail": "found notes.txt", "step": "list_files"}},
                         self.loop.judge(view))
        text_only = RequestView.from_responses({"input": "hello [c4m-scenario:x]"})
        self.assertEqual(("x", 1, False), (text_only.marker(), text_only.message_count, text_only.has_tools))

    def test_marker_and_conversation_key(self):
        view = chat({"role": "system", "content": "[c4m-scenario:system-ignored]"},
                    assistant("[c4m-scenario:assistant-ignored]"),
                    {"role": "user", "content": [{"type": "text", "text": "x [c4m-scenario: spaced-typo ]"}]},
                    user("[c4m-scenario:second]"))
        self.assertEqual("spaced-typo", view.marker())
        self.assertIsNone(chat(user("no marker")).marker())
        self.assertEqual("", chat(user("[c4m-scenario:]")).marker())
        first = chat(user("same start"), result("a"))
        later = chat(user("same start"), result("a"), assistant("x"), user("a nudge"))
        self.assertEqual(first.conversation("s"), later.conversation("s"))
        self.assertNotEqual(first.conversation("s"), first.conversation("t"))
        self.assertNotEqual(first.conversation("s"), chat(user("other start")).conversation("s"))
        self.assertNotIn("same start", first.conversation("s"))


if __name__ == "__main__":
    unittest.main()
