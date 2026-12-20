"""Loopback OpenAI transport for native Goose and Codex ACP probes.

The provider implements only the two wire protocols exercised by the native
agents: Chat Completions for Goose and Responses for the vendored Codex ACP
adapter.  It deliberately keeps request receipts to metadata, never request
bodies or authentication headers, so a test can prove a fresh outbound call
without preserving prompt or credential material.

Since issue 04 the serving is done by the scripted model double
(:class:`doubles.model.ModelDouble`); this class keeps its public API, its
routes and its receipt shape.
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from doubles.model import KEY_ROUTE, MODELS_ROUTE, ModelDouble

__all__ = ["AgentProvider", "NativeAgentProvider"]


#: The research inference gateway's Chat Completions path (no leading slash
#: on the Goose side; the provider serves it with one).
GATEWAY_CHAT_ROUTE = "/api/research/inference/v1/chat/completions"

#: The research gateway's ``402 quota_exhausted`` body, as a provider fixture
#: (the same body :meth:`AgentProvider.quota_refusal` returns).
QUOTA_REFUSAL_FIXTURE = "provider/gateway-402-quota-exhausted"


def _receipt(item: Dict[str, Any]) -> Dict[str, Any]:
    """The receipt shape this provider has always exposed, from a double's receipt."""
    return {
        "route": item.get("route"),
        "model": item.get("model"),
        "stream": bool(item.get("stream")),
        "count": item["receipt"],
        # Kept for drop-in compatibility with ``StubProvider`` callers.
        "receipt": item["receipt"],
        # None when no expected bearer was configured.
        "auth_matched": item.get("bearer_matches"),
    }


class AgentProvider:
    """A deterministic, ephemeral-port OpenAI-compatible loopback provider.

    ``chat_routes`` are the Chat Completions paths it answers (the classic
    ``/v1/chat/completions`` and the research gateway path by default).
    ``expected_bearer`` lets a receipt record whether the ``Authorization``
    header matched (equality only; the value is never stored). With
    ``quota_exhausted`` every chat call is refused with the research gateway's
    ``402 quota_exhausted`` body, which is how a used-up participant budget
    looks to the agent.
    """

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        chat_routes: Optional[List[str]] = None,
        expected_bearer: Optional[str] = None,
        quota_exhausted: bool = False,
    ) -> None:
        self.token = token or f"E2E_NATIVE_ANSWER_{uuid.uuid4().hex}"
        self.chat_routes = list(chat_routes or ["/v1/chat/completions", GATEWAY_CHAT_ROUTE])
        self.expected_bearer = expected_bearer
        self.quota_exhausted = bool(quota_exhausted)
        # The research gateway refuses before anything reaches a provider; 402
        # is deliberately not a retried status. Responses calls are unaffected.
        self.double = ModelDouble(
            self.token,
            answer=self.token,
            chat_routes=self.chat_routes,
            expected_bearer=expected_bearer,
            unserved=(MODELS_ROUTE, KEY_ROUTE, "/responses"),
            chat_refusal=QUOTA_REFUSAL_FIXTURE if self.quota_exhausted else None,
            default_usage={"chat": (1, 1), "responses": (1, 1)},
        )

    @property
    def port(self) -> Optional[int]:
        return self.double.port

    def start(self, port: int = 0) -> int:
        """Start on ``127.0.0.1`` and return the selected port."""
        return self.double.start(port)

    def stop(self) -> None:
        """Stop the serving thread cleanly; repeated calls are harmless."""
        self.double.stop()

    @property
    def base_url(self) -> str:
        if self.port is None:
            raise RuntimeError("AgentProvider has not been started")
        return f"http://127.0.0.1:{self.port}"

    @property
    def requests(self) -> List[Dict[str, Any]]:
        return [_receipt(item) for item in self.double.requests_since(0)]

    def record(
        self, *, route: str, model: Any, stream: bool, auth_matched: Optional[bool] = None
    ) -> None:
        """Add a metadata-only, monotonic request receipt (never a header value)."""
        entry: Dict[str, Any] = {"route": route, "model": str(model) if model is not None else None,
                                 "stream": bool(stream)}
        if auth_matched is not None:
            entry["bearer_matches"] = auth_matched
        self.double.add_receipt(entry)

    def quota_refusal(self) -> Dict[str, Any]:
        """The research gateway's refusal body for a used-up budget."""
        return {
            "error": {
                "message": (
                    "Your study's AI budget is used up (available $0.00; this request "
                    "needs at least $0.01). Ask the study team for a top-up."
                ),
                "type": "insufficient_quota",
                "code": "quota_exhausted",
            }
        }

    def request_count(self) -> int:
        return self.double.request_count()

    def requests_since(self, receipt: int) -> List[Dict[str, Any]]:
        return [_receipt(item) for item in self.double.requests_since(receipt)]

    def chat_completion(self, model: Any) -> Dict[str, Any]:
        return {
            "id": "chatcmpl-e2e-native",
            "object": "chat.completion",
            "created": 0,
            "model": str(model or "e2e-stub-model"),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": self.token},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    def response(self, model: Any) -> Dict[str, Any]:
        message = {
            "id": "msg_e2e_native",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": self.token, "annotations": []}],
        }
        return {
            "id": "resp_e2e_native",
            "object": "response",
            "status": "completed",
            "model": str(model or "e2e-stub-model"),
            "output": [message],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }


# A descriptive alias helps callers distinguish this native-agent fixture from
# the existing backend relay ``StubProvider`` while retaining one implementation.
NativeAgentProvider = AgentProvider
