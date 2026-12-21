"""Agent telemetry upload under concurrent recorders: no event is lost or stranded.

Read-only tool calls record from several threads, and any thread's append may
flush any run's ready batch, so uploads of one run can overlap. Each test pins one
interleaving with events (no sleeps decide the outcome):

* an earlier event that reaches the sink after ``agent.run.completed`` (a);
* an earlier batch that fails after the completion batch went out (b);
* one upload's success wiping a concurrent failure's backoff (c);
* tool threads never wait for another thread's HTTP upload.
"""

from __future__ import annotations

import threading

from code4me2_agent.config import AgentConfig
from code4me2_agent.telemetry import AgentTelemetryRecorder, ServerUploadTelemetrySink

RUN = "run-1"
WAIT = 5.0  # generous upper bound for a step that must happen; never reached when green


def _event(sequence: int, event_type: str = "tool.call.completed", run_id: str = RUN) -> dict:
    return {
        "run_id": run_id,
        "session_id": "session-1",
        "source": "code4me2_agent",
        "timestamp": f"2026-12-18T00:00:{sequence:02d}Z",
        "event_type": event_type,
        "sequence": sequence,
        "payload": {"status": "completed"},
    }


class _ScriptedUpload:
    """An ``upload_events`` fake: per batch, optionally block until released, then pass or fail."""

    def __init__(self) -> None:
        self.attempts: list[list[int]] = []
        self.delivered: list[list[int]] = []
        self._gates: dict[int, tuple[threading.Event, threading.Event, bool]] = {}
        self._lock = threading.Lock()

    def hold(self, first_sequence: int, *, fail: bool) -> tuple[threading.Event, threading.Event]:
        """Block the next upload whose batch starts at ``first_sequence``; returns (entered, release)."""
        entered, release = threading.Event(), threading.Event()
        self._gates[first_sequence] = (entered, release, fail)
        return entered, release

    def __call__(self, run, events, auth_headers) -> None:
        sequences = [event["sequence"] for event in events]
        with self._lock:
            self.attempts.append(sequences)
            gate = self._gates.pop(sequences[0], None)
        if gate is not None:
            entered, release, fail = gate
            entered.set()
            assert release.wait(WAIT), "test never released a held upload"
            if fail:
                raise RuntimeError("HTTP 524")
        with self._lock:
            self.delivered.append(sequences)

    def delivered_sequences(self) -> list[int]:
        return [sequence for batch in self.delivered for sequence in batch]


def _start(target, *args) -> threading.Thread:
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


def test_an_event_that_reaches_the_sink_after_the_completion_is_still_uploaded(tmp_path):
    # (a) Thread T1 gets sequence 2, then is preempted before its event reaches the
    # upload sink (modelled by a sink in front of it that blocks); meanwhile the run
    # completes with sequence 3. Sequence 2 must still be uploaded.
    upload = _ScriptedUpload()
    upload_sink = ServerUploadTelemetrySink(upload, batch_size=50)
    preempted, resume = threading.Event(), threading.Event()

    class PreemptBeforeUploadSink:
        def append(self, event):
            if event["event_type"] == "tool.call.completed":
                preempted.set()
                assert resume.wait(WAIT)

    config = AgentConfig(workspace_root=tmp_path, trace_path=tmp_path / "t.jsonl", session_id="s")
    recorder = AgentTelemetryRecorder(config, sinks=[PreemptBeforeUploadSink(), upload_sink])

    def record(event_type: str) -> None:
        recorder.record(
            event_type=event_type, run_id=RUN, request_id="r", parent_event_id=None, payload={}
        )

    record("agent.run.started")
    tool_thread = _start(record, "tool.call.completed")
    assert preempted.wait(WAIT)
    completion = _start(record, "agent.run.completed")
    completion.join(1.0)  # finishes at once if nothing orders it behind sequence 2
    resume.set()
    tool_thread.join(WAIT)
    completion.join(WAIT)

    assert sorted(upload.delivered_sequences()) == [1, 2, 3]


def test_an_earlier_batch_that_fails_after_the_completion_went_out_is_not_stranded():
    # (b) Batch [1, 2] is in flight on one thread when the completion (3) arrives on
    # another. The earlier batch then fails. Nothing may be left behind, and the
    # completion must not reach the server before the events it closes.
    upload = _ScriptedUpload()
    sink = ServerUploadTelemetrySink(upload, batch_size=2)
    entered, release = upload.hold(1, fail=True)

    sink.append(_event(1))
    first = _start(sink.append, _event(2))
    assert entered.wait(WAIT)
    completion = _start(sink.append, _event(3, "agent.run.completed"))
    completion.join(1.0)
    release.set()
    first.join(WAIT)
    completion.join(WAIT)

    assert upload.delivered_sequences() == [1, 2, 3]
    assert upload.delivered[-1][-1] == 3
    assert sink._pending_run_events == {}


def test_a_success_never_clears_the_backoff_of_a_concurrent_failed_upload():
    # (c) Batch [1, 2] is in flight and will fail; batch [3, 4] of the same run is
    # appended meanwhile. After the failure the run is in backoff, so the next
    # ordinary event must not trigger another upload attempt at once.
    upload = _ScriptedUpload()
    sink = ServerUploadTelemetrySink(upload, batch_size=2)
    first_entered, first_release = upload.hold(1, fail=True)
    second_entered, second_release = upload.hold(3, fail=False)

    sink.append(_event(1))
    first = _start(sink.append, _event(2))
    assert first_entered.wait(WAIT)
    sink.append(_event(3))
    second = _start(sink.append, _event(4))
    # Either the second batch starts its own upload, or the sink keeps it queued
    # behind the one in flight and the append returns.
    while not (second_entered.is_set() or not second.is_alive()):
        second.join(0.01)
    first_release.set()
    first.join(WAIT)
    second_release.set()
    second.join(WAIT)

    attempts_before = len(upload.attempts)
    sink.append(_event(5))
    assert len(upload.attempts) == attempts_before, "the backoff after the failure was lost"
    assert sink._failures_by_run.get(RUN) == 1


def test_a_tool_thread_never_waits_for_another_threads_upload(tmp_path):
    upload = _ScriptedUpload()
    sink = ServerUploadTelemetrySink(upload, batch_size=2)
    config = AgentConfig(workspace_root=tmp_path, trace_path=tmp_path / "t.jsonl", session_id="s")
    recorder = AgentTelemetryRecorder(config, sinks=[sink])
    entered, release = upload.hold(1, fail=False)

    def record(run_id: str) -> None:
        recorder.record(
            event_type="tool.call.completed", run_id=run_id, request_id="r",
            parent_event_id=None, payload={},
        )

    record(RUN)
    uploading = _start(record, RUN)  # sequence 2 fills the batch: this thread uploads
    assert entered.wait(WAIT)
    others = [_start(record, RUN), _start(record, "run-2"), _start(record, "run-2")]
    for thread in others:
        thread.join(WAIT / 2)
        assert not thread.is_alive(), "a tool thread waited for another thread's upload"
    release.set()
    uploading.join(WAIT)
    assert [1, 2] in upload.delivered
