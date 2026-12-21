"""One ``flush_ready`` call is bounded while the ingest endpoint fails slowly (review M2).

``flush_ready`` runs on whatever thread recorded the event: the prompt thread or a
tool thread. During an outage every failed prompt leaves a run with its
``agent.run.completed`` queued. If each upload waits out its socket timeout, the
backoff of the first run expires while the others are tried, so a call that keeps
taking ready batches never ends while the server stays down. A clock that moves
5 s per upload stands in for the timeouts (no real waiting).
"""

from __future__ import annotations

import pytest

from code4me2_agent import telemetry
from code4me2_agent.telemetry import ServerUploadTelemetrySink

RUNS = [f"run-{index}" for index in range(8)]


class _Runaway(BaseException):
    """Raised by the fake upload once a call has clearly lost its bound (not an Exception,
    so the sink's own error handling does not swallow it)."""


def _completed(run_id: str) -> dict:
    return {
        "run_id": run_id,
        "session_id": "session-1",
        "source": "code4me2_agent",
        "timestamp": "2026-12-19T00:00:00Z",
        "event_type": "agent.run.completed",
        "sequence": 1,
        "payload": {"status": "failed"},
    }


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(telemetry, "monotonic", lambda: now[0])
    return now


def _timing_out_upload(clock, attempts: list[str]):
    def upload(run, events, auth_headers):
        attempts.append(run["run_id"])
        if len(attempts) > 3 * len(RUNS):
            raise _Runaway()
        clock[0] += 5.0  # the 5 s socket timeout of a hung backend
        raise TimeoutError("timed out")

    return upload


def test_one_call_tries_each_ready_run_once_while_every_upload_times_out(clock):
    attempts: list[str] = []
    sink = ServerUploadTelemetrySink(_timing_out_upload(clock, attempts), batch_size=50)
    for run_id in RUNS:
        sink.enqueue(_completed(run_id))

    sink.flush_ready()  # on the current code: never returns (stopped by _Runaway)

    assert attempts == RUNS  # one pass, no run visited twice
    assert sink.undelivered() == (len(RUNS), len(RUNS))  # nothing lost: all still queued
    assert clock[0] == 1000.0 + 5.0 * len(RUNS)


def test_the_next_call_tries_them_again_once_each(clock):
    attempts: list[str] = []
    sink = ServerUploadTelemetrySink(_timing_out_upload(clock, attempts), batch_size=50)
    for run_id in RUNS:
        sink.enqueue(_completed(run_id))
    sink.flush_ready()
    attempts.clear()
    clock[0] += 60.0  # every backoff has expired

    sink.flush_ready()

    assert attempts == RUNS


def test_a_completion_still_goes_out_in_the_call_that_records_it(clock):
    delivered: list[str] = []
    sink = ServerUploadTelemetrySink(lambda run, events, headers: delivered.append(run["run_id"]), batch_size=50)

    event = _completed("run-a")
    sink.enqueue(event)
    sink.flush_ready(event)

    assert delivered == ["run-a"] and sink.undelivered() == (0, 0)
