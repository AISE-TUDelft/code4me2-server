"""Agent telemetry still queued when the runtime exits gets one bounded last upload.

A run's events go out at 50 or at ``agent.run.completed``; at exit, whatever is
left (an interrupted run, a run whose last upload failed) is uploaded once more,
within a fixed total time, on every exit path the runtime controls: the end of
the ACP stream, an unhandled error and SIGTERM. A dead server cannot hold the
exit up; what is lost is counted in the log (counts only). Runtime context events
(``acp-runtime-*``) are local diagnostics and never queued for upload.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

import code4me2_agent
from code4me2_agent import acp_runtime, telemetry
from code4me2_agent.config import AgentConfig
from code4me2_agent.telemetry import AgentTelemetryRecorder

INGEST_URL = "https://backend.example/api/agent/events/ingest"
SRC = Path(code4me2_agent.__file__).resolve().parents[1]


def _config(tmp_path: Path) -> AgentConfig:
    config = AgentConfig(workspace_root=tmp_path, trace_path=tmp_path / "trace.jsonl", session_id="acp-1")
    return replace(config, upload=replace(config.upload, enabled=True, ingest_url=INGEST_URL))


def _record(recorder: AgentTelemetryRecorder, event_type: str, run_id: str = "run-1") -> None:
    recorder.record(event_type=event_type, run_id=run_id, request_id="r", parent_event_id=None, payload={})


@pytest.fixture
def uploads(monkeypatch):
    """Capture every upload; isolate the process-wide list of sinks flushed at exit."""
    captured: list[list[str]] = []
    monkeypatch.setattr(
        telemetry,
        "upload_event_batch_http",
        lambda run, events, auth_headers, **_: captured.append([e["event_type"] for e in events]),
    )
    registry = getattr(telemetry, "_exit_flush_sinks", None)
    if registry is not None:
        monkeypatch.setattr(telemetry, "_exit_flush_sinks", [])
    monkeypatch.setattr(acp_runtime, "create_acp_agent", lambda config: object())
    return captured


def _run_stdio(monkeypatch, config, behaviour) -> None:
    import acp

    async def fake_run_agent(agent, **kwargs):
        await behaviour()

    monkeypatch.setattr(acp, "run_agent", fake_run_agent)
    asyncio.run(acp_runtime.run_acp_stdio(config))


def test_runtime_context_events_are_local_only(tmp_path, uploads):
    recorder = AgentTelemetryRecorder(_config(tmp_path))
    acp_runtime._record_acp_runtime_event(
        recorder, event_type="agent.acp.initialize", session_id="acp-1", request_id="abc", payload={}
    )

    [sink] = recorder._sinks
    assert sink._pending_run_events == {}
    trace = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text().splitlines()]
    assert [event["run_id"] for event in trace] == ["acp-runtime-abc"]  # still in the local trace


def test_an_interrupted_run_is_uploaded_when_the_acp_stream_ends(tmp_path, monkeypatch, uploads):
    config = _config(tmp_path)

    async def interrupted_run():
        recorder = AgentTelemetryRecorder(config)
        _record(recorder, "agent.run.started")
        _record(recorder, "agent.tool.completed")  # no agent.run.completed: the stream ended

    _run_stdio(monkeypatch, config, interrupted_run)

    assert uploads == [["agent.run.started", "agent.tool.completed"]]


def test_an_unhandled_error_still_uploads_what_is_queued(tmp_path, monkeypatch, uploads):
    config = _config(tmp_path)

    async def failing_run():
        _record(AgentTelemetryRecorder(config), "agent.run.started")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _run_stdio(monkeypatch, config, failing_run)

    assert uploads == [["agent.run.started"]]


def test_a_failed_final_upload_is_retried_once_at_exit(tmp_path, monkeypatch, uploads):
    config = _config(tmp_path)
    attempts = []

    def flaky(run, events, auth_headers, **_):
        attempts.append(len(events))
        if len(attempts) == 1:
            raise OSError("HTTP 524")
        uploads.append([e["event_type"] for e in events])

    monkeypatch.setattr(telemetry, "upload_event_batch_http", flaky)

    async def run_whose_last_upload_failed():
        recorder = AgentTelemetryRecorder(config)
        _record(recorder, "agent.run.started")
        _record(recorder, "agent.run.completed")  # this upload fails, then nothing more arrives

    _run_stdio(monkeypatch, config, run_whose_last_upload_failed)

    assert attempts == [2, 2]
    assert uploads == [["agent.run.started", "agent.run.completed"]]


def test_a_dead_server_cannot_hold_up_the_exit_and_the_loss_is_counted(
    tmp_path, monkeypatch, uploads, caplog
):
    config = _config(tmp_path)
    never = threading.Event()
    monkeypatch.setattr(
        telemetry, "upload_event_batch_http", lambda run, events, auth_headers, **_: never.wait()
    )
    monkeypatch.setattr(telemetry, "EXIT_FLUSH_TIMEOUT_SECONDS", 0.5, raising=False)

    async def interrupted_run():
        recorder = AgentTelemetryRecorder(config)
        _record(recorder, "agent.run.started")
        _record(recorder, "agent.tool.completed")
        _record(recorder, "agent.tool.completed", run_id="run-2")

    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="code4me2_agent.telemetry"):
        _run_stdio(monkeypatch, config, interrupted_run)
    elapsed = time.monotonic() - started
    never.set()

    assert elapsed < 0.5 + 2.0
    [message] = [record.getMessage() for record in caplog.records if "not uploaded" in record.getMessage()]
    assert "3 agent telemetry event(s) in 2 run(s)" in message


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM is a POSIX signal")
def test_sigterm_uploads_what_is_queued_before_the_process_exits(tmp_path):
    uploaded = tmp_path / "uploaded.jsonl"
    script = textwrap.dedent(
        f"""
        import asyncio, json, sys
        from dataclasses import replace
        from pathlib import Path
        import acp
        from code4me2_agent import acp_runtime, telemetry
        from code4me2_agent.config import AgentConfig
        from code4me2_agent.telemetry import AgentTelemetryRecorder

        def upload(run, events, auth_headers, **_):
            with open({str(uploaded)!r}, "a") as out:
                out.write(json.dumps([e["event_type"] for e in events]) + "\\n")

        telemetry.upload_event_batch_http = upload
        acp_runtime.create_acp_agent = lambda config: object()
        tmp = Path({str(tmp_path)!r})
        config = AgentConfig(workspace_root=tmp, trace_path=tmp / "trace.jsonl", session_id="acp-1")
        config = replace(config, upload=replace(config.upload, enabled=True, ingest_url={INGEST_URL!r}))

        async def run_agent(agent, **kwargs):
            recorder = AgentTelemetryRecorder(config)
            recorder.record(event_type="agent.run.started", run_id="run-1", request_id="r",
                            parent_event_id=None, payload={{}})
            print("ready", flush=True)
            await asyncio.Event().wait()

        acp.run_agent = run_agent
        asyncio.run(acp_runtime.run_acp_stdio(config))
        """
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": str(SRC)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "ready"
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=15)
    finally:
        if process.poll() is None:
            process.kill()

    assert uploaded.exists(), process.stderr.read()
    assert [json.loads(line) for line in uploaded.read_text().splitlines()] == [["agent.run.started"]]


#: ``telemetry_acp_proxy.lifecycle.DEFAULT_TERMINATE_TIMEOUT_SECONDS`` in the plugin's proxy:
#: SIGTERM, then SIGKILL after this many seconds.
PROXY_TERMINATE_GRACE_SECONDS = 5.0


def test_the_exit_flush_ends_well_inside_the_proxys_terminate_grace():
    # Review L2: with a 5 s cap the SIGKILL lands as the flush gives up, so the
    # "N events not uploaded" line may never be written. The count needs headroom.
    assert telemetry.EXIT_FLUSH_TIMEOUT_SECONDS <= PROXY_TERMINATE_GRACE_SECONDS - 2.0
