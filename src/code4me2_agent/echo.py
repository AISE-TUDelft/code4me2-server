from __future__ import annotations

import logging
from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING
from uuid import uuid4

from code4me2_agent.adapters import MemoryWindow, create_agent_adapter
from code4me2_agent.command_tools import WorkspaceCommandTools
from code4me2_agent.file_tools import WorkspaceFileTools
from code4me2_agent.session_state import SessionToolState
from code4me2_agent.telemetry import AgentTelemetryRecorder

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from threading import Event

    from code4me2_agent.config import AgentConfig
    from code4me2_agent.events import AgentEventSink
    from code4me2_agent.mcp_tools import StdioMcpToolBroker


@dataclass(frozen=True)
class EchoPromptResult:
    run_id: str
    final_response: str
    stop_reason: str
    run_status: str
    thoughts: tuple[str, ...] = ()
    duration_ms: float = 0.0
    # True when the adapter already streamed the final text to the client.
    response_emitted: bool = False
    usage: dict[str, int] | None = None


class EchoAgentCore:
    def __init__(
        self,
        config: AgentConfig,
        *,
        event_sink: AgentEventSink | None = None,
        acp_file_backend: object | None = None,
        acp_command_backend: object | None = None,
        mcp_tools: StdioMcpToolBroker | None = None,
    ) -> None:
        self._config = config
        self._event_sink = event_sink
        self._telemetry = AgentTelemetryRecorder(config)
        # What the model has read and what each turn changed: kept for the
        # whole chat, across the tool rebuilds every policy refresh causes.
        self.session_state = SessionToolState()
        self._acp_file_backend = acp_file_backend
        self._acp_command_backend = acp_command_backend
        self._mcp_tools = mcp_tools
        self.file_tools = WorkspaceFileTools(
            config,
            acp_backend=acp_file_backend,
            telemetry=self._telemetry,
            change_observer=self.session_state.record_change,
        )
        self.command_tools = WorkspaceCommandTools(
            config,
            acp_backend=acp_command_backend,
            telemetry=self._telemetry,
        )
        self._session_memory = self._build_session_memory()
        self._adapter = create_agent_adapter(
            config,
            telemetry=self._telemetry,
            file_tools=self.file_tools,
            command_tools=self.command_tools,
            event_sink=self._event_sink,
            mcp_tools=mcp_tools,
            session_state=self.session_state,
        )

    def rebuild_tools(
        self,
        *,
        acp_file_backend: object | None = None,
        acp_command_backend: object | None = None,
        mcp_tools: StdioMcpToolBroker | None = None,
    ) -> None:
        self._acp_file_backend = acp_file_backend
        self._acp_command_backend = acp_command_backend
        self._mcp_tools = mcp_tools
        self.file_tools = WorkspaceFileTools(
            self._config,
            acp_backend=acp_file_backend,
            telemetry=self._telemetry,
            change_observer=self.session_state.record_change,
        )
        self.command_tools = WorkspaceCommandTools(
            self._config,
            acp_backend=acp_command_backend,
            telemetry=self._telemetry,
        )
        self.rebuild_adapter(mcp_tools=mcp_tools)

    def apply_config(self, config: AgentConfig) -> None:
        """Apply an immutable server policy and rebuild every enforcement point."""
        previous_memory = self.session_memory_snapshot()
        self._config = config
        self._telemetry.apply_config(config)
        # Memory limits are part of the assigned A/B policy. Recreate the
        # window so a policy refresh cannot leave an existing session using
        # the previous arm's context budget, while retaining its conversation.
        self._session_memory = self._build_session_memory()
        if self._session_memory is not None and previous_memory is not None:
            self._session_memory.replace_messages(previous_memory)
        self.rebuild_tools(
            acp_file_backend=self._acp_file_backend,
            acp_command_backend=self._acp_command_backend,
            mcp_tools=self._mcp_tools,
        )

    def rebuild_adapter(
        self,
        *,
        mcp_tools: StdioMcpToolBroker | None = None,
    ) -> None:
        self._adapter = create_agent_adapter(
            self._config,
            telemetry=self._telemetry,
            file_tools=self.file_tools,
            command_tools=self.command_tools,
            event_sink=self._event_sink,
            mcp_tools=mcp_tools,
            session_state=self.session_state,
        )

    def _build_session_memory(self) -> MemoryWindow | None:
        memory_config = self._config.adapter.memory_window
        if memory_config.scope != "session":
            return None
        return MemoryWindow(
            strategy=memory_config.strategy,
            max_messages=memory_config.max_messages,
            max_tokens=memory_config.max_tokens,
        )

    def load_session_memory(self, messages: list[dict]) -> None:
        if self._session_memory is None:
            return
        self._session_memory.replace_messages(messages)

    def session_memory_snapshot(self) -> list[dict] | None:
        if self._session_memory is None:
            return None
        return self._session_memory.snapshot()

    def handle_prompt(
        self,
        prompt: str,
        request_id: str | None = None,
        message_id: str | None = None,
        run_id: str | None = None,
        cancellation_event: Event | None = None,
    ) -> EchoPromptResult:
        started_at = perf_counter()
        request_id = request_id or uuid4().hex
        run_id = run_id or uuid4().hex
        run_start = self._telemetry.record(
            event_type="agent.run.started",
            run_id=run_id,
            request_id=request_id,
            parent_event_id=None,
            payload={"status": "started"},
        )
        prompt_event = self._telemetry.record(
            event_type="agent.request.received",
            run_id=run_id,
            request_id=request_id,
            parent_event_id=run_start["event_id"],
            message_id=message_id,
            payload={"role": "user", "content": prompt},
            contains_user_prompt=True,
            raw_payload={"role": "user", "content": prompt, "message_id": message_id},
        )

        adapter_result = self._adapter.handle_prompt(
            prompt=prompt,
            run_id=run_id,
            request_id=request_id,
            message_id=message_id,
            memory=self._session_memory,
            cancellation_event=cancellation_event,
        )
        final_response = adapter_result.final_response

        response_event = self._telemetry.record(
            event_type="agent.response.completed",
            run_id=run_id,
            request_id=request_id,
            parent_event_id=prompt_event["event_id"],
            message_id=message_id,
            payload={
                "role": "agent",
                "content": final_response,
                "stop_reason": adapter_result.stop_reason,
            },
            metrics={"response_character_count": len(final_response)},
            contains_agent_response=True,
            raw_payload={
                "role": "agent",
                "content": final_response,
                "message_id": message_id,
                "stop_reason": adapter_result.stop_reason,
            },
        )
        duration_ms = round((perf_counter() - started_at) * 1000, 3)
        run_payload: dict = {"status": adapter_result.run_status}
        run_metrics: dict = {
            "duration_ms": duration_ms,
            "prompt_character_count": len(prompt),
            "response_character_count": len(final_response),
        }
        # Optional model calls (self-review, summary) that failed have no
        # closing event of their own; the run reports them.
        side_call_failures = list(getattr(adapter_result, "side_call_failures", ()) or ())
        if side_call_failures:
            run_payload["side_call_failures"] = side_call_failures
            run_metrics["failed_side_calls"] = len(side_call_failures)
        self._telemetry.record(
            event_type="agent.run.completed",
            run_id=run_id,
            request_id=request_id,
            parent_event_id=response_event["event_id"],
            payload=run_payload,
            metrics=run_metrics,
        )
        return EchoPromptResult(
            run_id=run_id,
            final_response=final_response,
            stop_reason=adapter_result.stop_reason,
            run_status=adapter_result.run_status,
            thoughts=adapter_result.thoughts,
            duration_ms=duration_ms,
            response_emitted=bool(getattr(adapter_result, "response_emitted", False)),
            usage=getattr(adapter_result, "usage", None),
        )
