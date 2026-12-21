# Doubles: the scripted model and its scenarios

Standard library only (Python 3.10–3.13, Linux, macOS and Windows). Nothing here
makes a model call or opens an outbound connection; tests pin both
(`tests/test_doubles_model.py`, `NoOutboundConnectionTest`).

## The model double (`doubles/model.py`)

```python
from doubles import scenario
from doubles.model import ModelDouble

with ModelDouble(token="T", scenarios=scenario.load_pack().values()) as model:
    base = model.base_url              # http://127.0.0.1:<port>
    before = model.request_count()
    ...                                # point the system under test at `base`
    receipts = model.requests_since(before)
```

| Route | Answer |
|---|---|
| `POST /v1/chat/completions`, `POST /api/research/inference/v1/chat/completions` (`chat_routes=`) | Chat Completions; SSE (`chat.completion.chunk` frames, tool calls as argument deltas, a usage frame with `stream_options.include_usage`, `data: [DONE]`) when `stream: true` |
| `POST /v1/responses`, `POST /responses` | Responses API, JSON or SSE, with `function_call` items |
| `GET /v1/models` | `{"object": "list", "data": [...]}` from `models=` / `set_models()` |
| `GET /v1/key` | OpenRouter-like `{"data": {label, usage, limit, limit_remaining, is_free_tier, rate_limit}}` from `key=` / `set_key()`; with `expected_bearer=` a wrong bearer gets `provider/openrouter-401-invalid-key` |
| `GET /health` | `{"status": "ok", "token": ...}` (no receipt) |
| anything else | 404 JSON error (no receipt) |

- **Selection.** `[c4m-scenario:<id>]` in any user message picks the scenario
  (the first marker wins); otherwise the default (`default=`, `use(id)`), which is
  the built-in one unless set. An unknown id is HTTP 400 `unknown_scenario` and
  leaves a receipt, so a typo never passes silently.
- **Built-in scenario.** Chat Completions answer `Stub answer: <token>` (or
  `answer=`) with the requested model echoed and usage 3/4/7, like
  `StubProvider.completion_body`; Responses answer `<token>` with usage 1/1/2, like
  `AgentProvider.response`.
- **Position** is read from each request (SPEC D2): a `tool_calls` step is done
  when every call id has a result (`role: tool` / `function_call_output`), a
  `text` step when its text is in an assistant message, and every step before a
  done one counts as done (history trimmed from the front keeps the position).
  The first step not done is served; a request without `tools` skips
  `tool_calls` steps; once all are done the last `text` step is served again.
- **Fault attempts** are the only state: a counter per (scenario + first user
  message, step). `reset()` clears it.
- **Wrapper options** (issue 04; the defaults change nothing). They let the old
  fakes, now thin wrappers over this double, keep their exact behaviour:
  `unserved=` names routes of `OPTIONAL_ROUTES` (`/v1/models`, `/v1/key`, the
  Responses routes) that answer 404 without a receipt, as on a provider without
  them (`StubProvider` leaves out models, key and Responses; `AgentProvider`
  models, key and `/responses`); `chat_refusal=` is a provider fixture
  (`provider/<id>`) every chat-route request is answered with before any scenario
  is read (`AgentProvider(quota_exhausted=True)` uses
  `provider/gateway-402-quota-exhausted`; Responses requests are unaffected);
  `default_usage=` replaces the `(prompt, completion)` tokens of a step that sets
  none, per API (`{"chat": (1, 1), "responses": (1, 1)}` for `AgentProvider`);
  `add_receipt(entry)` appends a caller's own metadata receipt with the next
  receipt number (keys the double reads default to None), for the wrappers' manual
  `record`.
- **Receipts** (`requests`, `request_count()`, `requests_since(n)`) hold
  `receipt, route, method, model, stream, message_count, tool_result_count,
  tools_count, scenario, step, served, attempt, user_agent, bearer_present` and
  `bearer_matches` when `expected_bearer` is set. `served` is `tool_calls`,
  `text`, `fault:provider/<id>`, `malformed:<kind>`, `error:<code>`, `models` or
  `key`. `results` is `{scenario: {call id: {"ok", "detail", "step"}}}` (first
  verdict wins), `issued` the call ids in the order sent, `served` the per-request
  summary. None of them holds a body, prompt, tool result, Authorization value or
  cookie; `detail` names exit codes, known status words and missing needles only.

## Scenario files (`doubles/scenario.py`, `doubles/scenarios/`)

A scenario says what the model does; what the system should do with it belongs
to the test that uses it. One file per scenario, `id` equal to the file stem.

| Level | Keys (anything else is an error) |
|---|---|
| top | `id`, `description`, `variables` (`{name: sample}`, every `${name}` used must be declared and every declared one used), `steps` |
| step | `id`, exactly one of `tool_calls` (list) or `text`; optional `content` (beside `tool_calls` only), `finish_reason` (`stop`, `length`, `tool_calls`, `content_filter`, `error`), `reasoning` (sent as `reasoning` and `reasoning_content`, or a Responses reasoning item), `usage` (`prompt_tokens`, `completion_tokens`), `delay_seconds` (0–600), `faults` |
| call | `id` (unique across the scenario), `name`, exactly one of `arguments` (object) or `raw_arguments` (string, sent verbatim), optional `expect` |
| expect | `{"kind": "text", "contains": [...]}`, `{"kind": "command", "contains": "...", "ignore_case": false}`, `{"kind": "success"}`: the verdicts of `chain.fakes.expect_text/expect_command/expect_success` |
| fault | `attempts` (1-based list, or `"all"`: never recovers) and exactly one of `fixture` (`provider/<id>`) or `malformed` (`truncated_json`, `empty_body`, `html`; HTTP 200); optional `reset_in_seconds` (fixture only, 1 s to 30 days): the fixture's epoch `X-RateLimit-Reset` is served as now + that many seconds in its own unit, so a case never ages past a fixed date |

Texts must be unique: no step's `text` may appear in another step's text or content.
`scenario.load(path, variables)` loads one file with the caller's values, or with
its samples when `variables` is None, never a mix. `scenario.named(id)` and
`scenario.load_pack({id: values})` read the shipped pack.

| Scenario | The model | Variables (samples in the file) |
|---|---|---|
| `tool-loop-basic` | the chain's five tool steps, then the final answer (same call ids as `InferenceScript`) | `read_marker`, `edit_old`, `edit_new`, `created_name`, `created_content`, `answer_token` |
| `verify-first-single-answer` | writes a file, answers, then answers again once that answer is in the request (dcf4b2d) | `file_name`, `file_content`, `first_token`, `second_token` |
| `provider-429-then-ok` | 429 with `Retry-After: 1` and `X-RateLimit-*`, then an answer | `answer_token` |
| `provider-5xx-burst` | 502, 503, then an answer | `answer_token` |
| `provider-402-quota` | 402 insufficient credits, always | `answer_token` |
| `provider-404-model-gone` | 404 no endpoints, always | `answer_token` |
| `provider-403-refused` | 403 moderation, always | `answer_token` |
| `truncated-length` | an answer cut at `finish_reason: length`, then the rest | `cut_token`, `answer_token` |
| `reasoning-fields` | reasoning beside a tool call and beside the answer | `reasoning_text`, `answer_token` |
| `malformed-tool-arguments` | a call with invalid JSON arguments, a valid call, an answer | `answer_token` |
| `parallel-tool-calls` | two calls and text in one message, then an answer | `answer_token` |
| `provider-malformed-body` | HTTP 200 with cut-off JSON, then an answer | `answer_token` |

Two directories beside the shared pack hold scenarios that exist for one test
each; `load_pack()` does not read them, and their own tests pin them:

| Directory | Scenario | Used by |
|---|---|---|
| `scenarios/chain/` | `chain-edge-answer` (one plain answer), `chain-edge-slow-answer` (an answer after 3 s, so the edge's 1 s timeout answers 524 while the origin finishes), `chain-windows-commands` (the Windows-only command steps of the tools chat) | the chain test (`chain/fakes.py` `model_scenario`, `chain/scenarios.py`) |
| `scenarios/relay/` | `relay-tool-loop` (four turns through the real relay, one with two parallel calls, each with its own usage), `relay-provider-errors` (every provider fixture and malformed body once, never recovering, then an answer) | the backend layer's `relay_tool_loop` and `relay_provider_errors` steps (`code4me_e2e/relay_steps.py`, which loads them with `relay_scenario`) |

## Provider fixtures (`doubles/fixtures/provider/`)

Error responses the scenarios replay, pinned by `MANIFEST.sha256`
(`doubles/fixtures.py`). Add-only: to correct one, add a new id, then run
`python3 -m doubles.fixtures manifest provider` from `e2e/`. `documented` means
the shape follows the provider's documentation (URL and date in `source`; the
`notes` say which values were written here); `constructed` means written for the
gate. Nothing in this group is `captured`.

| Id | Status | Kind |
|---|---|---|
| `openrouter-400-context-length` | 400 | documented |
| `openrouter-401-invalid-key` | 401 | documented |
| `openrouter-402-insufficient-credits` | 402 | documented |
| `openrouter-403-moderation` | 403 | documented |
| `openrouter-404-no-endpoints` | 404 | documented |
| `openrouter-408-timeout` | 408 | documented |
| `openrouter-429-rate-limited` | 429 (`Retry-After`, `X-RateLimit-*`) | documented |
| `openrouter-429-free-daily-limit` | 429 (`X-RateLimit-*`) | constructed |
| `openrouter-500-internal` | 500 | documented |
| `openrouter-502-provider-error` | 502 (with metadata) | constructed |
| `openrouter-503-no-provider` | 503 | documented |
| `openrouter-200-choice-error` | 200, `choices[0].error` | documented |
| `openrouter-200-top-level-error` | 200, top-level `error` | constructed |
| `gateway-402-quota-exhausted` | 402, the research gateway's `quota_exhausted` | constructed |
