from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from threading import Condition, Lock, RLock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any, Callable, Protocol
from urllib import request
from uuid import uuid4

from code4me2_agent.tls import USER_AGENT, https_context

if TYPE_CHECKING:
    from pathlib import Path

    from code4me2_agent.config import AgentConfig


logger = logging.getLogger(__name__)

SCHEMA_VERSION = "code4me.agent.event.v1"

#: Total time the runtime waits, on its way out, for the last telemetry uploads.
#: Well below the plugin proxy's SIGTERM -> SIGKILL grace (5 s,
#: ``telemetry_acp_proxy.lifecycle.DEFAULT_TERMINATE_TIMEOUT_SECONDS``): after the
#: wait the runtime still logs how many events it could not upload, and that count
#: must be written before the kill lands.
EXIT_FLUSH_TIMEOUT_SECONDS = 3.0

#: Runtime context events (``acp_runtime._record_acp_runtime_event``: initialize,
#: session created/resumed, prompt context) carry this run id prefix. They are
#: diagnostics for the local developer trace, never server telemetry: each would
#: arrive as a run of its own, and ``/api/agent/events/ingest`` creates an
#: ``agent_task`` per run, so every such event would show up as a phantom agent
#: run. The upload sink therefore never queues them.
LOCAL_ONLY_RUN_PREFIX = "acp-runtime-"

_CONTENT_PAYLOAD_KEYS = frozenset(
    {
        "arguments",
        "argv",
        "content",
        "edits",
        "entries",
        "error_message",
        "glob",
        "messages",
        "new_text",
        "old_text",
        "pattern",
        "query",
        "raw_arguments",
        "request",
        "response",
        "result",
        "stderr",
        "stdout",
        "text",
    }
)


def _payload_without_content(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in payload.items()
        if key not in _CONTENT_PAYLOAD_KEYS
    }

# TODO this file should be working with the database. and may be moved to another folder.
class TelemetrySink(Protocol):
    def append(self, event: dict[str, Any]) -> None:
        ...


class UploadEventsCallable(Protocol):
    def __call__(
        self,
        run: dict[str, Any],
        events: list[dict[str, Any]],
        auth_headers: dict[str, str],
    ) -> None:
        ...


class JsonlTelemetrySink:
    def __init__(self, trace_path: Path) -> None:
        self._trace_path = trace_path
        self._parent_created = False

    def append(self, event: dict[str, Any]) -> None:
        if not self._parent_created:
            self._trace_path.parent.mkdir(parents=True, exist_ok=True)
            self._parent_created = True
        with self._trace_path.open("a", encoding="utf-8") as trace_file:
            trace_file.write(json.dumps(event, sort_keys=True))
            trace_file.write("\n")


JsonlTraceRecorder = JsonlTelemetrySink


class ServerUploadTelemetrySink:
    """Batches events per run and uploads them, with at most one upload in flight per run.

    ``enqueue`` only touches memory, so the recorder can call it under its own
    lock and the sink sees every run's events in sequence order. ``flush_ready``
    does the HTTP work outside every lock, on the calling thread. While a batch
    of a run is in flight, nobody else uploads that run: an ordinary event stays
    queued and its thread returns at once (tool threads never wait for another
    thread's upload), and the run's ``agent.run.completed`` waits for the batch
    in flight. Batches of a run therefore leave in order, a failed batch is put
    back in front of everything recorded after it, and each run's failure and
    backoff state has a single writer.
    """

    def __init__(
        self,
        upload_events: UploadEventsCallable,
        batch_size: int = 50,
        auth_headers: dict[str, str] | None = None,
        auth_headers_provider: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        self._upload_events = upload_events
        self._batch_size = max(1, int(batch_size))
        self._auth_headers = dict(auth_headers or {})
        self._auth_headers_provider = auth_headers_provider
        self._pending_run_events: dict[str, list[dict[str, Any]]] = {}
        self._lock = Lock()
        # Signalled whenever an upload ends, for a completion waiting on its run.
        self._upload_finished = Condition(self._lock)
        self._uploading_runs: set[str] = set()
        self._in_flight_sizes: dict[str, int] = {}
        # Runs whose agent.run.completed still gets its one flush that ignores backoff.
        self._final_flush_owed: set[str] = set()
        self._retry_after_by_run: dict[str, float] = {}
        self._failures_by_run: dict[str, int] = {}

    def set_auth_headers(self, auth_headers: dict[str, str]) -> None:
        with self._lock:
            self._auth_headers = dict(auth_headers)

    def append(self, event: dict[str, Any]) -> None:
        self.enqueue(event)
        self.flush_ready(event)

    def enqueue(self, event: dict[str, Any]) -> None:
        """Queue ``event`` in memory; never does I/O."""
        run_id = event["run_id"]
        if str(run_id).startswith(LOCAL_ONLY_RUN_PREFIX):
            return
        with self._lock:
            self._pending_run_events.setdefault(run_id, []).append(event)
            if event["event_type"] == "agent.run.completed":
                self._final_flush_owed.add(run_id)

    def flush_ready(self, event: dict[str, Any] | None = None) -> None:
        """Upload every ready batch whose run has no upload in flight, each run at most once.

        ``event`` is the one just enqueued. If it completes its run, wait for
        that run's batch in flight first, so the completion goes out last.

        This runs on the thread that recorded the event (a prompt or tool thread).
        One call tries each run once: while the ingest endpoint fails slowly, the
        backoff of the first run would otherwise expire while the others time out,
        and the call would never return. A run that became ready again meanwhile
        goes out with the next recorded event, or at exit (``drain``).
        """
        if event is not None and event["event_type"] == "agent.run.completed":
            with self._lock:
                while event["run_id"] in self._uploading_runs:
                    self._upload_finished.wait()
        attempted: set[str] = set()
        while True:
            with self._lock:
                taken = self._take_ready_batch_locked(monotonic(), skip=attempted)
                if taken is not None:
                    attempted.add(taken[0])
            if taken is None:
                return
            self._upload_batch(*taken)

    def _take_ready_batch_locked(
        self, now: float, skip: set[str] | frozenset[str] = frozenset()
    ) -> tuple[str, list[dict[str, Any]]] | None:
        for run_id, events in self._pending_run_events.items():
            if run_id in skip or run_id in self._uploading_runs or not self._should_flush(events):
                continue
            # Exponential backoff on transient failures so a backend outage does
            # not trigger a blocking HTTP retry on every single event; a run's
            # agent.run.completed always gets one final attempt.
            if run_id not in self._final_flush_owed and now < self._retry_after_by_run.get(
                run_id, 0.0
            ):
                continue
            return self._take_locked(run_id)
        return None

    def _take_locked(self, run_id: str) -> tuple[str, list[dict[str, Any]]]:
        events = self._pending_run_events.pop(run_id)
        self._final_flush_owed.discard(run_id)
        self._uploading_runs.add(run_id)
        self._in_flight_sizes[run_id] = len(events)
        return run_id, events

    def drain(self) -> None:
        """Give every queued run one more upload, ignoring batch size and backoff.

        For the exit flush: waits for batches in flight (one upload per run at a
        time still holds), then tries each remaining run once, in order. Runs on
        a thread of its own; ``flush_upload_sinks_at_exit`` bounds the wait.
        """
        attempted: set[str] = set()
        while True:
            with self._lock:
                while True:
                    run_id = next(
                        (
                            candidate
                            for candidate in self._pending_run_events
                            if candidate not in attempted and candidate not in self._uploading_runs
                        ),
                        None,
                    )
                    if run_id is not None or not self._uploading_runs:
                        break
                    # A batch in flight may fail and come back; wait for it.
                    self._upload_finished.wait()
                if run_id is None:
                    return
                attempted.add(run_id)
                taken = self._take_locked(run_id)
            self._upload_batch(*taken)

    def undelivered(self) -> tuple[int, int]:
        """``(events, runs)`` queued or still in flight, i.e. not known to be delivered."""
        with self._lock:
            runs = set(self._pending_run_events) | set(self._in_flight_sizes)
            events = sum(len(batch) for batch in self._pending_run_events.values())
            events += sum(self._in_flight_sizes.values())
        return events, len(runs)

    def _upload_batch(self, run_id: str, batch: list[dict[str, Any]]) -> None:
        uploaded = False
        try:
            if callable(self._auth_headers_provider):
                headers = dict(self._auth_headers_provider())
            else:
                with self._lock:
                    headers = dict(self._auth_headers)
            self._upload_events(_build_run_payload(batch), batch, headers)
            uploaded = True
        except Exception:
            pass
        finally:
            with self._lock:
                if uploaded:
                    self._failures_by_run.pop(run_id, None)
                    self._retry_after_by_run.pop(run_id, None)
                else:
                    # Everything queued meanwhile was recorded after this batch.
                    self._pending_run_events[run_id] = batch + self._pending_run_events.get(
                        run_id, []
                    )
                    fails = self._failures_by_run.get(run_id, 0) + 1
                    self._failures_by_run[run_id] = fails
                    self._retry_after_by_run[run_id] = monotonic() + min(
                        30.0, 0.5 * (2 ** (fails - 1))
                    )
                self._uploading_runs.discard(run_id)
                self._in_flight_sizes.pop(run_id, None)
                self._upload_finished.notify_all()

    def _should_flush(self, pending_events: list[dict[str, Any]]) -> bool:
        if len(pending_events) >= self._batch_size:
            return True
        return any(event["event_type"] == "agent.run.completed" for event in pending_events)


def _build_run_payload(events: list[dict[str, Any]]) -> dict[str, Any]:
    first_event = events[0]
    status = "in_progress"
    started_at = None
    completed_at = None

    for event in events:
        if event["event_type"] == "agent.run.started":
            status = str(event.get("payload", {}).get("status", "started"))
            started_at = event["timestamp"]
        elif event["event_type"] == "agent.run.completed":
            status = str(event.get("payload", {}).get("status", "completed"))
            completed_at = event["timestamp"]

    return {
        "run_id": first_event["run_id"],
        "session_id": first_event["session_id"],
        "status": status,
        "source": first_event.get("source", "code4me2_agent"),
        "started_at": started_at,
        "completed_at": completed_at,
    }


def upload_event_batch_http(
    run: dict[str, Any],
    events: list[dict[str, Any]],
    auth_headers: dict[str, str],
    *,
    ingest_url: str,
    timeout_seconds: float,
) -> None:
    payload = {"run": run, "events": events}
    payload_bytes = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    headers.update(auth_headers)
    http_request = request.Request(
        ingest_url,
        data=payload_bytes,
        headers=headers,
        method="POST",
    )
    with request.urlopen(http_request, timeout=timeout_seconds, context=https_context()) as response:
        if response.status >= 400:
            raise RuntimeError(f"Telemetry upload failed with HTTP {response.status}.")


def build_upload_sink(config: AgentConfig) -> ServerUploadTelemetrySink | None:
    if not config.upload.enabled or config.upload.ingest_url is None:
        return None

    def upload_events(
        run: dict[str, Any],
        events: list[dict[str, Any]],
        auth_headers: dict[str, str],
    ) -> None:
        upload_event_batch_http(
            run=run,
            events=events,
            auth_headers=auth_headers,
            ingest_url=config.upload.ingest_url,
            timeout_seconds=config.upload.timeout_seconds,
        )

    sink = ServerUploadTelemetrySink(
        upload_events=upload_events,
        batch_size=config.upload.batch_size,
        auth_headers=config.upload.auth_headers,
        auth_headers_provider=config.upload.auth_headers_provider,
    )
    with _exit_flush_lock:
        _exit_flush_sinks.append(sink)
    return sink


# Every upload sink the runtime builds, for the final flush. Strong references:
# a replaced session's sink may still hold events.
_exit_flush_lock = Lock()
_exit_flush_sinks: list[ServerUploadTelemetrySink] = []


def flush_upload_sinks_at_exit(timeout: float | None = None) -> int:
    """Give every upload sink one last upload; return how many events were not delivered.

    Called on the runtime's way out. The uploads run on daemon threads and the
    total wait is capped (``EXIT_FLUSH_TIMEOUT_SECONDS`` unless ``timeout`` is
    given), so a dead or slow server can never hold the exit up. Never raises.
    What is left is logged as counts only, never content.
    """
    limit = EXIT_FLUSH_TIMEOUT_SECONDS if timeout is None else timeout
    try:
        with _exit_flush_lock:
            sinks = list(_exit_flush_sinks)
            _exit_flush_sinks.clear()
        deadline = monotonic() + max(0.0, limit)
        workers = [
            Thread(target=sink.drain, name="code4me2-telemetry-exit-flush", daemon=True)
            for sink in sinks
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(max(0.0, deadline - monotonic()))
        events = runs = 0
        for sink in sinks:
            sink_events, sink_runs = sink.undelivered()
            events += sink_events
            runs += sink_runs
        if events:
            logger.warning(
                "Telemetry: %d agent telemetry event(s) in %d run(s) not uploaded before exit "
                "(%.1f s limit).",
                events,
                runs,
                limit,
            )
        return events
    except Exception:  # noqa: BLE001 - the exit path must never fail on telemetry
        logger.warning("Telemetry: the final upload before exit failed.")
        return 0


class AgentTelemetryRecorder:
    def __init__(self, config: AgentConfig, sinks: list[TelemetrySink] | None = None) -> None:
        self._config = config
        # Participant mode must not leave study prompts, tool arguments, or a
        # surprise .code4me directory in the participant's project. The
        # authenticated server sink remains the telemetry system of record;
        # local JSONL is retained only for explicit developer configurations.
        self._jsonl = None if config.managed_mode else JsonlTelemetrySink(config.trace_path)
        if sinks is None:
            upload_sink = build_upload_sink(config)
            self._sinks = [upload_sink] if upload_sink is not None else []
        else:
            self._sinks = sinks
        self._run_sequences: dict[str, int] = {}
        # Read-only tool calls run in parallel: sequence numbers and sink
        # writes must stay ordered and whole.
        self._lock = RLock()

    def apply_config(self, config: AgentConfig) -> None:
        """Refresh policy metadata and rotating bearer headers without dropping events."""
        self._config = config
        for sink in self._sinks:
            set_auth_headers = getattr(sink, "set_auth_headers", None)
            if callable(set_auth_headers):
                set_auth_headers(config.upload.auth_headers)

    def record(
        self,
        *,
        event_type: str,
        run_id: str,
        request_id: str,
        parent_event_id: str | None,
        payload: dict[str, Any],
        message_id: str | None = None,
        metrics: dict[str, Any] | None = None,
        contains_user_prompt: bool = False,
        contains_agent_response: bool = False,
        raw_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            event = self._record_locked(
                event_type=event_type,
                run_id=run_id,
                request_id=request_id,
                parent_event_id=parent_event_id,
                payload=payload,
                message_id=message_id,
                metrics=metrics,
                contains_user_prompt=contains_user_prompt,
                contains_agent_response=contains_agent_response,
                raw_payload=raw_payload,
            )
            # Hand the event to every sink while sequence numbers are still
            # ordered: a later event (agent.run.completed) can never reach a sink
            # before an earlier one. Upload sinks only queue it here.
            flushing_sinks: list[ServerUploadTelemetrySink] = []
            for sink in self._sinks:
                if isinstance(sink, ServerUploadTelemetrySink):
                    sink.enqueue(event)
                    flushing_sinks.append(sink)
                else:
                    sink.append(event)
        # Upload outside the recorder lock so parallel read-only tool calls are
        # never blocked behind network I/O.
        for sink in flushing_sinks:
            sink.flush_ready(event)
        return event

    def _record_locked(
        self,
        *,
        event_type: str,
        run_id: str,
        request_id: str,
        parent_event_id: str | None,
        payload: dict[str, Any],
        message_id: str | None,
        metrics: dict[str, Any] | None,
        contains_user_prompt: bool,
        contains_agent_response: bool,
        raw_payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        sequence = self._run_sequences.get(run_id, 0) + 1
        self._run_sequences[run_id] = sequence

        observed_tool = str(payload.get("tool_name", "none"))
        stored_payload = (
            payload
            if self._config.store_agent_content
            else _payload_without_content(payload)
        )
        event = {
            "schema_version": SCHEMA_VERSION,
            "event_id": uuid4().hex,
            "event_type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "sequence": sequence,
            "source": "code4me2_agent",
            "session_id": self._config.session_id,
            "run_id": run_id,
            "request_id": request_id,
            "parent_event_id": parent_event_id,
            "payload": stored_payload,
            "raw_payload": (
                raw_payload
                if self._config.raw_capture_enabled
                and self._config.store_agent_content
                else None
            ),
            "metrics": metrics or {},
            "privacy": {
                "capture_mode": "raw" if self._config.raw_capture_enabled else "redacted",
                "raw_capture_enabled": self._config.raw_capture_enabled,
                "contains_user_prompt": contains_user_prompt,
                "contains_agent_response": contains_agent_response,
                "redaction_applied": not self._config.raw_capture_enabled,
            },
            "observability": {
                "level": "full",
                "adapter": self._config.adapter.name,
                "llm": self._config.adapter.name,
                "tools": observed_tool,
                "missing_internals": [],
            },
        }
        if message_id is not None:
            event["message_id"] = message_id

        if self._jsonl is not None:
            self._jsonl.append(event)
        return event
