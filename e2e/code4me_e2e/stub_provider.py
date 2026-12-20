"""The OpenAI-compatible provider the backend relay calls in the workflow layers.

The harness points an administrator-managed ``provider_connection`` at this
process so the real inference relay forwards a chat-completions request here.
It answers deterministically with the configured token, which lets the workflow
assert an exact answer end to end without any model or API key.

Since issue 04 it is a thin wrapper over the scripted model double
(:class:`doubles.model.ModelDouble`): with no scenario selected it answers
exactly as before, and a request that names a scenario
(``[c4m-scenario:<id>]`` in a user message) gets that scenario's tool calls,
answers or provider errors, which is how the relay steps drive the real relay.

It serves:

* ``POST /v1/chat/completions`` — OpenAI Chat Completions (non-streaming by
  default; SSE when the request streams).
* ``GET  /health``            — liveness.

Everything else answers 404 without a receipt, as before. It never refuses a
request because of its ``Authorization`` header (the backend always sends the
resolved secret); with ``expected_bearer`` a receipt records whether it matched.
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, Iterable, Optional

from doubles.model import KEY_ROUTE, MODELS_ROUTE, RESPONSES_ROUTES, ModelDouble
from doubles.scenario import Scenario

#: The one chat route the relay's provider connection (``<base>/v1``) resolves to.
CHAT_ROUTE = "/v1/chat/completions"


class StubProvider(ModelDouble):
    """Threaded HTTP server that echoes a deterministic assistant token."""

    def __init__(self, token: Optional[str] = None, *, scenarios: Iterable[Scenario] = (),
                 expected_bearer: Optional[str] = None) -> None:
        super().__init__(
            token or f"E2E_STUB_ANSWER_{uuid.uuid4().hex}",
            scenarios=scenarios,
            chat_routes=(CHAT_ROUTE,),
            expected_bearer=expected_bearer,
            unserved=(MODELS_ROUTE, KEY_ROUTE, *RESPONSES_ROUTES),
        )

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def record(self, entry: Dict[str, Any]) -> None:
        """Add a metadata-only receipt with the next monotonic number.

        A caller records :meth:`request_count` before an action and asserts the
        delta, so a proof is per-turn instead of "the stub was reached at some
        point".
        """
        self.add_receipt(entry)

    def completion_body(self, requested_model: str) -> Dict[str, Any]:
        return {
            "id": "chatcmpl-e2e",
            "object": "chat.completion",
            "created": 0,
            "model": requested_model or "e2e-stub-model",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": f"Stub answer: {self.token}",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 3,
                "completion_tokens": 4,
                "total_tokens": 7,
            },
        }
