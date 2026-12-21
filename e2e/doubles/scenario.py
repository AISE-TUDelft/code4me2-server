"""Scenario files: what the scripted model (:mod:`doubles.model`) does, step by step.

A scenario describes the model only, never what the system under test should do
with it; those expectations are pinned by the tests that use the scenario.

One JSON file per scenario in ``e2e/doubles/scenarios/``, its ``id`` equal to
the file stem::

    {"id": "tool-loop-basic", "description": "what this scenario is for",
     "variables": {"answer_token": "C4M-ANSWER-SAMPLE"},
     "steps": [
       {"id": "list", "tool_calls": [
          {"id": "c-list", "name": "list_files", "arguments": {"path": "."},
           "expect": {"kind": "text", "contains": ["notes.txt"]}}]},
       {"id": "answer", "text": "All steps are done. ${answer_token}"}]}

``variables`` declares every ``${name}`` the file uses, with a sample value. A
scenario is loaded either with its samples (``variables=None``) or with the
caller's mapping, never a mix, so a value the caller forgot cannot be filled
in by a sample silently. Step kinds, modifiers, faults and ``expect`` are
listed in ``e2e/doubles/README.md``; an unknown key is an error.

Position (SPEC decision D2) is derived from the request alone: a ``tool_calls``
step is done when each of its call ids has a result in the request, a ``text``
step when its text is in an assistant message, and every step before a done one
counts as done too, so history trimmed from the front cannot send the model back
to step one. Retries of one request therefore get the same step on every OS.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple, Union

from doubles import fixtures

SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"
#: The scenario a double serves when nothing else is selected; not a file.
BUILTIN = "builtin"
MALFORMED_KINDS = ("truncated_json", "empty_body", "html")
FINISH_REASONS = ("stop", "length", "tool_calls", "content_filter", "error")
EXPECT_KINDS = ("text", "command", "success")
MAX_DELAY_SECONDS = 600.0

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_PLACEHOLDER = re.compile(r"\$\{([^}]*)\}")
#: Whatever sits between the colon and the bracket is looked up, so a typo is an
#: unknown scenario instead of silently falling back to the default.
_MARKER = re.compile(r"\[c4m-scenario:([^\]\n]*)\]")
_FAILED_STATUSES = ("error", "denied", "failed", "rejected", "cancelled", "skipped")
#: Tool-result status values a detail may name; any other value is reported as
#: ``<other>`` so a result's own text never reaches a report.
_KNOWN_STATUSES = _FAILED_STATUSES + ("ok", "success", "succeeded", "completed", "done", "applied")

_TOP_KEYS = frozenset({"id", "description", "variables", "steps"})
_STEP_KEYS = frozenset({"id", "tool_calls", "text", "content", "finish_reason", "reasoning", "usage",
                        "delay_seconds", "faults"})
_CALL_KEYS = frozenset({"id", "name", "arguments", "raw_arguments", "expect"})
_FAULT_KEYS = frozenset({"attempts", "fixture", "malformed", "reset_in_seconds"})
#: The rate-limit reset header a fault may move to "now + reset_in_seconds" when it is served.
RESET_HEADER = "X-RateLimit-Reset"
_USAGE_KEYS = frozenset({"prompt_tokens", "completion_tokens"})


class ScenarioError(ValueError):
    """A scenario file is invalid; the message names the file, step and field."""


# ---------------------------------------------------------------------------
# The model of a scenario
# ---------------------------------------------------------------------------


def _parsed(content: str) -> Any:
    try:
        return json.loads(content)
    except (TypeError, ValueError):
        return None


def _status_label(status: Any) -> Optional[str]:
    if status is None:
        return None
    return status if isinstance(status, str) and status in _KNOWN_STATUSES else "<other>"


@dataclass(frozen=True)
class Expect:
    """What a tool result must show; the verdicts port ``chain.fakes.expect_*`` exactly.

    The details differ on purpose: they hold metadata only (exit code, status
    word, which needles are missing), never the result's own text.
    """

    kind: str
    contains: Tuple[str, ...] = ()
    ignore_case: bool = False

    def check(self, raw: str) -> Tuple[bool, str]:
        result = _parsed(raw)
        status = result.get("status") if isinstance(result, dict) else None
        if self.kind == "command":
            code = result.get("exit_code") if isinstance(result, dict) else None
            code = code if isinstance(code, int) and not isinstance(code, bool) else None
            text = "".join(str(result.get(key) or "") for key in ("stdout", "stderr", "output")) \
                if isinstance(result, dict) else ""
            needle = self.contains[0]
            found = needle.lower() in text.lower() if self.ignore_case else needle in text
            return code == 0 and found, f"exit_code={code} found={found} output_chars={len(text.strip())}"
        if self.kind == "text":
            text = json.dumps(result, ensure_ascii=False) if result is not None else raw
            missing = [needle for needle in self.contains if needle not in text]
            failed = status in _FAILED_STATUSES
            if missing or failed:
                return False, f"status={_status_label(status)} missing={missing}"
            return True, "found " + ", ".join(self.contains)
        error = result.get("error") if isinstance(result, dict) else None
        ok = isinstance(result, dict) and not error and status not in _FAILED_STATUSES
        return ok, f"status={_status_label(status)} error={'present' if error else None}"


@dataclass(frozen=True)
class Call:
    """One function call; ``arguments`` is the exact string sent on the wire."""

    id: str
    name: str
    arguments: str
    expect: Optional[Expect] = None


@dataclass(frozen=True)
class Fault:
    """Answer attempt ``n`` of a step with a fixture or a malformed body instead."""

    attempts: Optional[FrozenSet[int]]  # None: every attempt, the step never recovers
    fixture: Optional[fixtures.Fixture] = None
    fixture_ref: Optional[str] = None
    malformed: Optional[str] = None
    #: Serve the fixture's ``X-RateLimit-Reset`` as "now + this many seconds" (in the fixture's own unit:
    #: epoch milliseconds or seconds), so a scenario never depends on the date the fixture was written.
    reset_in_seconds: Optional[int] = None

    def applies(self, attempt: int) -> bool:
        return self.attempts is None or attempt in self.attempts

    @property
    def label(self) -> str:
        return f"fault:{self.fixture_ref}" if self.fixture is not None else f"malformed:{self.malformed}"


@dataclass(frozen=True)
class Step:
    id: str
    text: Optional[str] = None
    calls: Tuple[Call, ...] = ()
    content: Optional[str] = None
    finish_reason: Optional[str] = None
    reasoning: Optional[str] = None
    usage: Optional[Tuple[int, int]] = None  # (prompt_tokens, completion_tokens)
    delay_seconds: float = 0.0
    faults: Tuple[Fault, ...] = ()

    @property
    def kind(self) -> str:
        return "tool_calls" if self.calls else "text"


@dataclass(frozen=True)
class RequestView:
    """The parts of a model request that position and selection read; never stored."""

    user_texts: Tuple[str, ...]
    assistant_texts: Tuple[str, ...]
    tool_results: Mapping[str, str]
    has_tools: bool
    message_count: int

    @classmethod
    def from_chat(cls, payload: Mapping[str, Any]) -> "RequestView":
        messages = payload.get("messages")
        messages = messages if isinstance(messages, list) else []
        users: List[str] = []
        assistants: List[str] = []
        results: Dict[str, str] = {}
        for message in messages:
            if not isinstance(message, dict):
                continue
            role, text = message.get("role"), _text(message.get("content"))
            if role == "user":
                users.append(text)
            elif role == "assistant":
                assistants.append(text)
            elif role == "tool" and message.get("tool_call_id") is not None:
                results.setdefault(str(message["tool_call_id"]), text)
        return cls(tuple(users), tuple(assistants), results, bool(payload.get("tools")), len(messages))

    @classmethod
    def from_responses(cls, payload: Mapping[str, Any]) -> "RequestView":
        items = payload.get("input")
        if isinstance(items, str):
            return cls((items,), (), {}, bool(payload.get("tools")), 1)
        items = items if isinstance(items, list) else []
        users: List[str] = []
        assistants: List[str] = []
        results: Dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "function_call_output" and item.get("call_id") is not None:
                results.setdefault(str(item["call_id"]), _text(item.get("output")))
            elif item.get("role") == "user":
                users.append(_text(item.get("content")))
            elif item.get("role") == "assistant":
                assistants.append(_text(item.get("content")))
        return cls(tuple(users), tuple(assistants), results, bool(payload.get("tools")), len(items))

    def marker(self) -> Optional[str]:
        """The scenario id named by the first ``[c4m-scenario:<id>]`` in a user message."""
        for text in self.user_texts:
            found = _MARKER.search(text)
            if found:
                return found.group(1).strip()[:64]
        return None

    def conversation(self, scenario_id: str) -> str:
        """Fault-attempt key: the scenario and the first user message, hashed."""
        first = self.user_texts[0] if self.user_texts else ""
        return hashlib.sha256(f"{scenario_id}\0{first}".encode("utf-8")).hexdigest()[:16]


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return ""


@dataclass(frozen=True)
class Scenario:
    id: str
    description: str
    steps: Tuple[Step, ...]
    source: str = "<memory>"

    def _done(self, step: Step, view: RequestView) -> bool:
        if step.calls:
            return all(call.id in view.tool_results for call in step.calls)
        return bool(step.text) and any(step.text in text for text in view.assistant_texts)

    def next_step(self, view: RequestView) -> Step:
        """The step to serve for this request (see the module docstring)."""
        done_through = max((index for index, step in enumerate(self.steps) if self._done(step, view)), default=-1)
        for step in self.steps[done_through + 1:]:
            if step.calls and not view.has_tools:
                continue
            return step
        return [step for step in self.steps if step.text is not None][-1]

    def judge(self, view: RequestView) -> Dict[str, Dict[str, Any]]:
        """``{call id: {"ok", "detail", "step"}}`` for every call whose result is in the request."""
        verdicts: Dict[str, Dict[str, Any]] = {}
        for step in self.steps:
            for call in step.calls:
                if call.id not in view.tool_results:
                    continue
                if call.expect is None:
                    ok, detail = True, "result returned; no expectation"
                else:
                    ok, detail = call.expect.check(view.tool_results[call.id])
                verdicts[call.id] = {"ok": ok, "detail": detail, "step": step.id}
        return verdicts


def builtin(text: str) -> Scenario:
    """The default scenario: the same answer to every request."""
    return Scenario(BUILTIN, "answers every request with one fixed text", (Step("answer", text=text),))


# ---------------------------------------------------------------------------
# Loading and validation
# ---------------------------------------------------------------------------


class _Reader:
    """Raises :class:`ScenarioError` with the file, step and field in the message."""

    def __init__(self, source: str) -> None:
        self.source = source

    def fail(self, where: str, problem: str) -> ScenarioError:
        return ScenarioError(f"{self.source}: {where}: {problem}")

    def keys(self, value: Any, allowed: FrozenSet[str], where: str) -> Dict[str, Any]:
        if not isinstance(value, dict):
            raise self.fail(where, "must be a JSON object")
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise self.fail(where, f"unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")
        return value

    def string(self, value: Any, where: str, *, name: bool = False) -> str:
        if not isinstance(value, str) or not value.strip():
            raise self.fail(where, "must be a non-empty string")
        if name and not _NAME.match(value):
            raise self.fail(where, f"{value!r} must match {_NAME.pattern}")
        return value


def _placeholders(value: Any) -> List[str]:
    if isinstance(value, str):
        return _PLACEHOLDER.findall(value)
    if isinstance(value, dict):
        return [name for item in value.values() for name in _placeholders(item)]
    if isinstance(value, list):
        return [name for item in value for name in _placeholders(item)]
    return []


def _substitute(value: Any, values: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return _PLACEHOLDER.sub(lambda match: values[match.group(1)], value)
    if isinstance(value, dict):
        return {key: _substitute(item, values) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, values) for item in value]
    return value


def _resolve_variables(raw: Dict[str, Any], variables: Optional[Mapping[str, str]], read: _Reader) -> Dict[str, Any]:
    declared = raw.get("variables", {})
    if not isinstance(declared, dict):
        raise read.fail("variables", "must map variable names to sample values")
    for name, sample in declared.items():
        if not _VARIABLE.match(name) or not isinstance(sample, str):
            raise read.fail(f"variables.{name}", "names match [A-Za-z_][A-Za-z0-9_]* and samples are strings")
    body = {key: value for key, value in raw.items() if key != "variables"}
    used = set(_placeholders(body))
    undeclared, unused = sorted(used - set(declared)), sorted(set(declared) - used)
    if undeclared:
        raise read.fail(f"${{{undeclared[0]}}}", "is used but not declared (with a sample) under variables")
    if unused:
        raise read.fail(f"variables.{unused[0]}", "is declared but never used")
    values = declared if variables is None else variables
    missing = sorted(name for name in used if not isinstance(values.get(name), str))
    if missing:
        raise read.fail(f"${{{missing[0]}}}", "has no value (unresolved placeholder)")
    return _substitute(body, values)


def _expect(raw: Any, read: _Reader, where: str) -> Expect:
    kind = raw.get("kind") if isinstance(raw, dict) else None
    if kind not in EXPECT_KINDS:
        raise read.fail(f"{where}.kind", f"must be one of {', '.join(EXPECT_KINDS)}")
    if kind == "success":
        read.keys(raw, frozenset({"kind"}), where)
        return Expect("success")
    if kind == "text":
        read.keys(raw, frozenset({"kind", "contains"}), where)
        contains = raw.get("contains")
        if not isinstance(contains, list) or not contains or not all(isinstance(item, str) and item for item in contains):
            raise read.fail(f"{where}.contains", "must be a non-empty list of non-empty strings")
        return Expect("text", tuple(contains))
    read.keys(raw, frozenset({"kind", "contains", "ignore_case"}), where)
    contains = read.string(raw.get("contains"), f"{where}.contains")
    ignore_case = raw.get("ignore_case", False)
    if not isinstance(ignore_case, bool):
        raise read.fail(f"{where}.ignore_case", "must be true or false")
    return Expect("command", (contains,), ignore_case)


def _call(raw: Any, read: _Reader, step_where: str, number: int) -> Call:
    read.keys(raw, _CALL_KEYS, f"{step_where}.tool_calls[{number}]")
    call_id = read.string(raw.get("id"), f"{step_where}.tool_calls[{number}].id", name=True)
    where = f"{step_where} call {call_id!r}"
    name = read.string(raw.get("name"), f"{where}.name")
    if ("arguments" in raw) == ("raw_arguments" in raw):
        raise read.fail(where, "give exactly one of arguments (an object) and raw_arguments (a string)")
    if "arguments" in raw:
        if not isinstance(raw["arguments"], dict):
            raise read.fail(f"{where}.arguments", "must be a JSON object (use raw_arguments for anything else)")
        arguments = json.dumps(raw["arguments"])
    else:
        if not isinstance(raw["raw_arguments"], str):
            raise read.fail(f"{where}.raw_arguments", "must be a string, sent verbatim")
        arguments = raw["raw_arguments"]
    expect = _expect(raw["expect"], read, f"{where}.expect") if "expect" in raw else None
    return Call(call_id, name, arguments, expect)


ProviderFixtures = Callable[[], Mapping[str, fixtures.Fixture]]


def _fault(raw: Any, read: _Reader, where: str, provider_fixtures: ProviderFixtures) -> Fault:
    read.keys(raw, _FAULT_KEYS, where)
    attempts = raw.get("attempts")
    if attempts == "all":
        counted: Optional[FrozenSet[int]] = None
    elif (isinstance(attempts, list) and attempts and len(set(attempts)) == len(attempts)
          and all(type(item) is int and item >= 1 for item in attempts)):
        counted = frozenset(attempts)
    else:
        raise read.fail(f"{where}.attempts", 'must be "all" or a list of distinct 1-based attempt numbers')
    if ("fixture" in raw) == ("malformed" in raw):
        raise read.fail(where, "give exactly one of fixture and malformed")
    if "malformed" in raw:
        if raw["malformed"] not in MALFORMED_KINDS:
            raise read.fail(f"{where}.malformed", f"must be one of {', '.join(MALFORMED_KINDS)}")
        if "reset_in_seconds" in raw:
            raise read.fail(f"{where}.reset_in_seconds", "belongs to a fixture with an X-RateLimit-Reset header")
        return Fault(counted, malformed=raw["malformed"])
    ref = read.string(raw.get("fixture"), f"{where}.fixture")
    group, _, identifier = ref.partition("/")
    if group != "provider":
        raise read.fail(f"{where}.fixture", f"{ref!r}: the model double replays provider/<id> fixtures only "
                                            "(edge responses belong to the edge double)")
    try:
        provider = provider_fixtures()
    except fixtures.FixtureError as error:
        raise read.fail(f"{where}.fixture", str(error)) from None
    if identifier not in provider:
        raise read.fail(f"{where}.fixture", f"{ref!r} does not resolve; known: {', '.join(sorted(provider)) or 'none'}")
    reset: Optional[int] = None
    if "reset_in_seconds" in raw:
        reset = raw["reset_in_seconds"]
        if type(reset) is not int or not 1 <= reset <= 30 * 86400:
            raise read.fail(f"{where}.reset_in_seconds", "must be a whole number of seconds from 1 to 30 days")
        if absolute_reset(provider[identifier]) is None:
            raise read.fail(f"{where}.reset_in_seconds", f"{ref!r} has no absolute {RESET_HEADER} (epoch ms or s)")
    return Fault(counted, fixture=provider[identifier], fixture_ref=ref, reset_in_seconds=reset)


def absolute_reset(fixture: fixtures.Fixture) -> Optional[str]:
    """``"ms"`` or ``"s"`` when the fixture's ``X-RateLimit-Reset`` is an epoch time (a fixed date), else None.

    A value at or below 1e9 is seconds from now (``src/agents/inference.py`` ``_rate_limit_resets_late``): it
    does not age, so it needs no ``reset_in_seconds``.
    """
    value = (fixture.header(RESET_HEADER) or "").strip()
    try:
        number = float(value)
    except ValueError:
        return None
    if number > 1e11:
        return "ms"
    if number > 1e9:
        return "s"
    return None


def _step(raw: Any, read: _Reader, index: int, provider: ProviderFixtures) -> Step:
    read.keys(raw, _STEP_KEYS, f"steps[{index}]")
    step_id = read.string(raw.get("id"), f"steps[{index}].id", name=True)
    where = f"step {step_id!r}"
    if ("tool_calls" in raw) == ("text" in raw):
        raise read.fail(where, "give exactly one of tool_calls and text")
    calls: Tuple[Call, ...] = ()
    text: Optional[str] = None
    if "tool_calls" in raw:
        if not isinstance(raw["tool_calls"], list) or not raw["tool_calls"]:
            raise read.fail(f"{where}.tool_calls", "must be a non-empty list")
        calls = tuple(_call(item, read, where, number) for number, item in enumerate(raw["tool_calls"]))
    else:
        text = read.string(raw["text"], f"{where}.text")
    content = raw.get("content")
    if content is not None and (text is not None or not isinstance(content, str) or not content.strip()):
        raise read.fail(f"{where}.content", "is a non-empty string beside tool_calls only")
    finish = raw.get("finish_reason")
    if finish is not None and finish not in FINISH_REASONS:
        raise read.fail(f"{where}.finish_reason", f"must be one of {', '.join(FINISH_REASONS)}")
    reasoning = raw.get("reasoning")
    if reasoning is not None and not isinstance(reasoning, str):
        raise read.fail(f"{where}.reasoning", "must be a string")
    usage = None
    if "usage" in raw:
        read.keys(raw["usage"], _USAGE_KEYS, f"{where}.usage")
        tokens = [raw["usage"].get(key) for key in ("prompt_tokens", "completion_tokens")]
        if not all(type(item) is int and item >= 0 for item in tokens):
            raise read.fail(f"{where}.usage", "needs prompt_tokens and completion_tokens as non-negative integers")
        usage = (tokens[0], tokens[1])
    delay = raw.get("delay_seconds", 0)
    if type(delay) not in (int, float) or not 0 <= delay <= MAX_DELAY_SECONDS:
        raise read.fail(f"{where}.delay_seconds", f"must be a number from 0 to {MAX_DELAY_SECONDS:g}")
    faults = raw.get("faults", [])
    if not isinstance(faults, list):
        raise read.fail(f"{where}.faults", "must be a list")
    return Step(step_id, text=text, calls=calls, content=content, finish_reason=finish, reasoning=reasoning,
                usage=usage, delay_seconds=float(delay),
                faults=tuple(_fault(item, read, f"{where}.faults[{number}]", provider)
                             for number, item in enumerate(faults)))


def _check_unique(steps: Tuple[Step, ...], read: _Reader) -> None:
    seen_steps: set = set()
    seen_calls: set = set()
    for step in steps:
        if step.id in seen_steps:
            raise read.fail(f"step {step.id!r}", "step ids must be unique")
        seen_steps.add(step.id)
        for call in step.calls:
            if call.id in seen_calls:
                raise read.fail(f"step {step.id!r} call {call.id!r}", "call ids must be unique across the scenario")
            seen_calls.add(call.id)
    if not any(step.text is not None for step in steps):
        raise read.fail("steps", "need at least one text step (served once every step is done)")
    # Position reads a text step as done when its text is in an assistant message,
    # so no other assistant text of the scenario may contain it.
    for step in steps:
        if step.text is None:
            continue
        for other in steps:
            if other is not step and step.text in (other.text or other.content or ""):
                raise read.fail(f"step {step.id!r}.text", f"must be unique: step {other.id!r} contains it")


def parse(data: Any, variables: Optional[Mapping[str, str]] = None, *, source: str = "<memory>",
          provider_fixtures: Optional[Mapping[str, fixtures.Fixture]] = None) -> Scenario:
    """A validated :class:`Scenario` from decoded JSON.

    ``provider_fixtures`` defaults to the shipped ``provider`` group, loaded
    (and verified against its manifest) only when a fault names a fixture.
    """
    read = _Reader(source)
    read.keys(data, _TOP_KEYS, "scenario")
    raw = _resolve_variables(data, variables, read)
    scenario_id = read.string(raw.get("id"), "id", name=True)
    if scenario_id == BUILTIN:
        raise read.fail("id", f"{BUILTIN!r} is reserved for the double's default scenario")
    description = read.string(raw.get("description"), "description")
    steps = raw.get("steps")
    if not isinstance(steps, list) or not steps:
        raise read.fail("steps", "must be a non-empty list")
    loaded: List[Mapping[str, fixtures.Fixture]] = [] if provider_fixtures is None else [provider_fixtures]

    def provider() -> Mapping[str, fixtures.Fixture]:
        if not loaded:
            loaded.append(fixtures.load("provider"))
        return loaded[0]

    parsed = tuple(_step(item, read, index, provider) for index, item in enumerate(steps))
    _check_unique(parsed, read)
    return Scenario(scenario_id, description, parsed, source)


def load(path: Union[str, Path], variables: Optional[Mapping[str, str]] = None, *,
         provider_fixtures: Optional[Mapping[str, fixtures.Fixture]] = None) -> Scenario:
    """One scenario file; its ``id`` must equal the file stem."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ScenarioError(f"{path.name}: not readable JSON ({error})") from None
    scenario = parse(data, variables, source=path.name, provider_fixtures=provider_fixtures)
    if scenario.id != path.stem:
        raise ScenarioError(f"{path.name}: id: {scenario.id!r} must equal the file stem {path.stem!r}")
    return scenario


def named(scenario_id: str, variables: Optional[Mapping[str, str]] = None) -> Scenario:
    """A scenario of the shipped pack by id."""
    return load(SCENARIO_DIR / f"{scenario_id}.json", variables)


def samples(scenario_id: str) -> Dict[str, str]:
    """The documented sample variables of a shipped scenario."""
    data = json.loads((SCENARIO_DIR / f"{scenario_id}.json").read_text(encoding="utf-8"))
    return dict(data.get("variables") or {})


def load_pack(values: Optional[Mapping[str, Mapping[str, str]]] = None,
              directory: Path = SCENARIO_DIR) -> Dict[str, Scenario]:
    """Every scenario in ``directory`` by id; ``values`` gives variables per scenario id.

    A scenario without an entry in ``values`` is loaded with its samples.
    """
    values = values or {}
    paths = sorted(directory.glob("*.json"))
    unknown = sorted(set(values) - {path.stem for path in paths})
    if unknown:
        raise ScenarioError(f"values given for unknown scenario(s): {', '.join(unknown)}")
    provider = fixtures.load("provider")
    return {path.stem: load(path, values.get(path.stem), provider_fixtures=provider) for path in paths}
