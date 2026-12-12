"""Chain test: the ACP host client and the process-tree helpers (no artifacts needed)."""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import procs  # noqa: E402
from chain.acp_client import (  # noqa: E402
    CLIENT_CAPABILITIES,
    AcpClosed,
    AcpConnection,
    AcpError,
    choose_allow_option,
)

#: A scripted ACP agent: answers the handshake, asks for a permission and for a
#: client file read (not advertised), and echoes what the host answered.
FAKE_AGENT = textwrap.dedent(r"""
    import json, sys

    def send(payload):
        sys.stdout.write(json.dumps(dict(jsonrpc="2.0", **payload)) + "\n")
        sys.stdout.flush()

    def read():
        line = sys.stdin.readline()
        return json.loads(line) if line else None

    def chunk(session, text):
        send({"method": "session/update", "params": {"sessionId": session, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})

    while True:
        message = read()
        if message is None:
            break
        method, params = message.get("method"), message.get("params") or {}
        if method == "initialize":
            caps = params.get("clientCapabilities") or {}
            send({"id": message["id"], "result": {"protocolVersion": 1, "agentInfo": {"name": "fake"},
                                                   "echo": caps}})
        elif method == "session/new":
            send({"id": message["id"], "result": {"sessionId": "s-1", "cwd": params.get("cwd")}})
        elif method == "session/prompt":
            session = params["sessionId"]
            send({"method": "session/update", "params": {"sessionId": session, "update": {
                "sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Run git", "kind": "execute",
                "status": "pending"}}})
            send({"id": 100, "method": "session/request_permission", "params": {
                "sessionId": session,
                "toolCall": {"toolCallId": "t1", "title": "Run git --version"},
                "options": [
                    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                    {"optionId": "allow_session", "name": "Allow for session", "kind": "allow_always"},
                    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                ]}})
            answer = read()
            chunk(session, "permission=" + json.dumps(answer.get("result")))
            send({"id": 101, "method": "fs/read_text_file", "params": {"sessionId": session, "path": "x"}})
            refused = read()
            chunk(session, " fs_error=" + str(refused.get("error", {}).get("code")))
            send({"method": "session/update", "params": {"sessionId": session, "update": {
                "sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"}}})
            send({"id": message["id"], "result": {"stopReason": "end_turn"}})
        elif method == "fail":
            send({"id": message["id"], "error": {"code": -32603, "message": "boom"}})
""")


class AllowOptionTest(unittest.TestCase):
    def test_prefers_allow_once_then_allow_always(self):
        self.assertEqual(choose_allow_option([
            {"optionId": "r", "kind": "reject_once"}, {"optionId": "s", "kind": "allow_always"},
            {"optionId": "o", "kind": "allow_once"}]), "o")
        self.assertEqual(choose_allow_option([{"option_id": "s", "kind": "allow_always"}]), "s")
        self.assertIsNone(choose_allow_option([{"optionId": "r", "kind": "reject_once"}]))
        self.assertIsNone(choose_allow_option(None))


class AcpConnectionTest(unittest.TestCase):
    def start(self):
        process = subprocess.Popen([sys.executable, "-c", FAKE_AGENT], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        # Cleanups run last-in first-out: kill first, so the reader thread's
        # blocked readline returns before stdout is closed.
        self.addCleanup(process.stdout.close)
        self.addCleanup(lambda: process.stdin.closed or process.stdin.close())
        self.addCleanup(lambda: (process.poll() is None and process.kill(), process.wait()))
        frames = []
        return process, AcpConnection(process.stdin, process.stdout, on_frame=lambda d, f: frames.append((d, f))), frames

    def test_chat_round_trip(self):
        process, conn, frames = self.start()
        result = conn.initialize(30)
        self.assertEqual(result["protocolVersion"], 1)
        self.assertEqual(result["echo"], CLIENT_CAPABILITIES)
        session = conn.new_session("/tmp/w ö", 30)
        self.assertEqual(session, "s-1")
        response = conn.wait_response(conn.start_prompt(session, "hi"), "session/prompt", 30)
        self.assertEqual(response, {"stopReason": "end_turn"})
        text = conn.answer_text(session)
        self.assertIn('"optionId": "allow_once"', text)
        self.assertIn("fs_error=-32601", text)
        self.assertEqual([(p.tool_call_id, p.option_id) for p in conn.permissions], [("t1", "allow_once")])
        self.assertEqual(conn.unexpected_requests, ["fs/read_text_file"])
        self.assertEqual(conn.tool_calls["t1"].statuses, ["pending", "completed"])
        self.assertEqual(conn.methods, ["initialize", "session/new", "session/prompt"])
        self.assertTrue(any(direction == "agent->host" for direction, _ in frames))
        with self.assertRaises(AcpError):
            conn.request("fail", {}, 30)
        conn.close_stdin()
        self.assertEqual(process.wait(timeout=30), 0)
        with self.assertRaises(AcpClosed):
            conn.pump(lambda: False, 30)

    def test_timeout_is_reported(self):
        _, conn, _ = self.start()
        with self.assertRaises(TimeoutError):
            conn.request("unknown/method", {}, 0.5)


class ProcsTest(unittest.TestCase):
    def test_parse_ps(self):
        table = procs.parse_ps("  10   1 Ss   /usr/bin/proxy\n  11  10 S+   agent\n  12  11 Z    sleep\nbad line\n")
        self.assertEqual(sorted(table), [10, 11, 12])
        self.assertEqual(table[10].name, "proxy")
        self.assertTrue(table[12].zombie)
        self.assertEqual([p.pid for p in procs.descendants(table, 10)], [11, 12])
        self.assertEqual([p.pid for p in procs.children(table, 10)], [11])

    def test_snapshot_watch_and_kill_on_this_host(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (child.poll() is None and child.kill(), child.wait()))
        table = procs.snapshot()
        self.assertIn(os.getpid(), table)
        found = [proc for proc in procs.descendants(table, os.getpid()) if proc.pid == child.pid]
        self.assertEqual(len(found), 1)
        watch = procs.Watch(found[0])
        self.addCleanup(watch.close)
        self.assertTrue(watch.alive())
        self.assertEqual(procs.alive_among([watch]), [watch])
        watch.kill()
        child.wait(timeout=30)  # reap on POSIX so the pid is not a zombie
        self.assertTrue(procs.wait_until(lambda: not watch.alive(), 10))
        self.assertIsNone(procs.find_descendant(os.getpid(), lambda proc: proc.pid == child.pid and watch.alive()))

    def test_wait_until(self):
        started = time.monotonic()
        self.assertFalse(procs.wait_until(lambda: False, 0.3, 0.05))
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        self.assertTrue(procs.wait_until(lambda: True, 0))


if __name__ == "__main__":
    unittest.main()
