"""Chain test: report logic, evidence helpers and the driver's failure path."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import driver, report  # noqa: E402


class ReportTest(unittest.TestCase):
    def test_result_needs_a_pass_and_no_failure(self):
        empty = report.Report()
        self.assertFalse(empty.ok)
        self.assertEqual(empty.exit_code(), 1)
        result = report.Report()
        result.check("a", True, "fine")
        result.skip("b", "not here")
        result.info("c", "note", value=1)
        self.assertTrue(result.ok)
        self.assertEqual(result.exit_code(), 0)
        result.check("d", False, "broken")
        self.assertFalse(result.ok)
        self.assertEqual([a.name for a in result.failed], ["d"])
        self.assertEqual(result.status("d"), report.FAIL)
        with self.assertRaises(ValueError):
            result.record("e", "MAYBE")

    def test_written_report_names_every_assertion(self):
        result = report.Report()
        result.check("initialize.ok", True, "protocolVersion=1")
        result.check("tool.read_file", False, "missing marker", issued=["x"])
        result.sections["telemetry"] = {"counts": {"a": 1}}
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp, True)
        path = temp / "nested" / "report.json"
        result.write(path)
        document = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(document["result"], report.FAIL)
        self.assertEqual(document["schema_version"], report.REPORT_SCHEMA)
        self.assertEqual([a["name"] for a in document["assertions"]], ["initialize.ok", "tool.read_file"])
        self.assertEqual(document["assertions"][1]["data"], {"issued": ["x"]})
        self.assertEqual(document["telemetry"], {"counts": {"a": 1}})
        self.assertIn("python", document["host"])
        lines = result.summary_lines()
        self.assertTrue(lines[0].startswith("PASS"))
        self.assertIn("1 passed, 1 failed", lines[-1])


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_tree_changes_detect_added_removed_changed_and_directories(self):
        (self.root / "lib").mkdir()
        (self.root / "lib" / "a.pyd").write_bytes(b"a")
        (self.root / "b.txt").write_bytes(b"b")
        before = report.tree_digest(self.root)
        self.assertEqual(report.tree_changes(before, report.tree_digest(self.root)),
                         {"added": [], "removed": [], "changed": []})
        (self.root / "lib" / "a.pyd").write_bytes(b"A")
        (self.root / "b.txt").unlink()
        (self.root / "lib" / "__pycache__").mkdir()
        (self.root / "lib" / "__pycache__" / "x.pyc").write_bytes(b"x")
        changes = report.tree_changes(before, report.tree_digest(self.root))
        self.assertEqual(changes, {"added": ["lib/__pycache__/", "lib/__pycache__/x.pyc"],
                                   "removed": ["b.txt"], "changed": ["lib/a.pyd"]})

    def test_longest_path(self):
        (self.root / "deeper" / "still").mkdir(parents=True)
        (self.root / "deeper" / "still" / "file.dll").write_bytes(b"")
        (self.root / "x").write_bytes(b"")
        longest = report.longest_path(self.root)
        self.assertTrue(longest["path"].endswith("file.dll"))
        self.assertEqual((longest["files"], longest["length"]), (2, len(longest["path"])))

    def test_required_counts_are_read_from_the_harness_source(self):
        counts = report.required_acp_event_counts()
        self.assertEqual(counts, {"interaction.started": 2, "agent.message.started": 2,
                                  "agent.message.completed": 1})
        try:
            from code4me_e2e.acp import REQUIRED_ACP_EVENT_COUNTS
        except Exception:  # noqa: BLE001 - importing is optional; reading is the contract
            return
        self.assertEqual(counts, REQUIRED_ACP_EVENT_COUNTS)

    def test_required_counts_parser(self):
        source = self.root / "acp.py"
        source.write_text(textwrap.dedent("""
            from typing import Dict
            OTHER = {"x": 1}
            REQUIRED_ACP_EVENT_COUNTS: Dict[str, int] = {"a": 2, "b": 1}
        """), encoding="utf-8")
        self.assertEqual(report.required_acp_event_counts(source), {"a": 2, "b": 1})
        source.write_text("REQUIRED_ACP_EVENT_COUNTS = {'a': 3}\n", encoding="utf-8")
        self.assertEqual(report.required_acp_event_counts(source), {"a": 3})
        source.write_text("OTHER = 1\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            report.required_acp_event_counts(source)

    def test_event_counts_and_missing(self):
        counts = report.event_counts([{"event_type": "a"}, {"event_type": "a"}, {"event_type": "b"}])
        self.assertEqual(counts, {"a": 2, "b": 1})
        self.assertEqual(report.missing_events(counts, {"a": 2, "b": 2, "c": 1}),
                         {"b": {"required": 2, "observed": 1}, "c": {"required": 1, "observed": 0}})
        self.assertEqual(report.excerpt("a  b\n c"), "a b c")
        self.assertTrue(report.excerpt("x" * 500, 10).endswith("..."))


class DriverFailurePathTest(unittest.TestCase):
    def test_missing_runtime_still_writes_a_failing_report(self):
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp, True)
        (temp / "runtime").mkdir()
        (temp / "proxy").mkdir()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = driver.main(["--runtime-root", str(temp / "runtime"), "--proxy-platform-dir", str(temp / "proxy"),
                                "--report", str(temp / "out" / "report.json")])
        self.assertEqual(code, 1)
        document = json.loads((temp / "out" / "report.json").read_text(encoding="utf-8"))
        statuses = {a["name"]: a["status"] for a in document["assertions"]}
        self.assertEqual(statuses["setup.agent_launch"], report.FAIL)
        self.assertIn("chain result: FAIL", output.getvalue())

    def test_summary_survives_a_strict_ansi_code_page_stdout(self):
        # Windows pipes (GitHub Actions) get the ANSI code page with errors="strict";
        # assertion details can hold any text, here a path outside cp1252.
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp, True)
        runtime = temp / "runtime ✓ 中文"
        runtime.mkdir()
        (temp / "proxy").mkdir()
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", newline="\n")
        original = sys.stdout
        sys.stdout = stream
        try:
            code = driver.main(["--runtime-root", str(runtime), "--proxy-platform-dir", str(temp / "proxy"),
                                "--report", str(temp / "out" / "report.json")])
            stream.flush()
        finally:
            sys.stdout = original
        self.assertEqual(code, 1)
        printed = raw.getvalue().decode("cp1252")
        self.assertIn("chain result: FAIL", printed)
        self.assertIn("\\u2713", printed)
        document = json.loads((temp / "out" / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(any("✓" in a["detail"] for a in document["assertions"]))

    def judged(self, third_party: str, git_ok: bool):
        from types import SimpleNamespace

        args = driver.build_parser().parse_args(["--runtime-root", "r", "--proxy-root", "p",
                                                 "--third-party-tools", third_party])
        chain = driver.Chain.__new__(driver.Chain)
        chain.args, chain.report = args, report.Report()
        chain.scenario = SimpleNamespace(tool_steps=lambda: [SimpleNamespace(name="git_version"),
                                                             SimpleNamespace(name="system_command")],
                                         answer_token="T")
        chain.script = SimpleNamespace(results={"git_version": {"ok": git_ok, "detail": "exit_code=3236495362"},
                                                "system_command": {"ok": True, "detail": "where.exe"}}, issued=[])
        chain.backend = SimpleNamespace(runs=[], violations=[])
        chain.bridge = SimpleNamespace(grants_issued=1)
        chain.enrollment_id = chain.research_session_id = "x"
        conn = SimpleNamespace(answer_text=lambda _: "T", permissions=[], unexpected_requests=[])
        from unittest import mock

        with mock.patch.object(driver, "IS_WINDOWS", True):  # the Windows scenario's steps
            chain.judge_tools(conn, "s")
        return {a.name: (a.status, a.detail) for a in chain.report.assertions}

    def test_third_party_tools_gate_by_default_and_are_only_reported_on_request(self):
        self.assertEqual(self.judged("gate", False)["tool.git_version"][0], report.FAIL)
        reported = self.judged("report", False)
        self.assertEqual(reported["tool.git_version"][0], report.INFO)
        self.assertIn("did NOT work", reported["tool.git_version"][1])
        self.assertEqual(reported["tool.system_command"][0], report.PASS)  # still gates
        self.assertEqual(driver.build_parser().parse_args(["--runtime-root", "r", "--proxy-root", "p"])
                         .third_party_tools, "gate")

    def test_hard_kill_bound_must_stay_below_the_command_timeout(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            driver.main(["--runtime-root", "x", "--proxy-root", "y", "--hard-kill-timeout", "40"])


class PathGuardTest(unittest.TestCase):
    """On Windows the longest shipped path gates on the plugin's own 248-character guard."""

    def judge(self, length, windows):
        result = report.Report()
        driver.judge_path_length(result, "runtime", {"length": length, "path": "C:\\x", "files": 3}, windows=windows)
        return result.assertions[0]

    def test_the_guard_is_the_plugins(self):
        self.assertEqual(driver.WINDOWS_PATH_GUARD, 248)
        safety = (E2E.parent.parent / "code4me2" / "src" / "main" / "kotlin" / "me" / "code4me" / "services" / "agent"
                  / "RuntimeHostSafety.kt")
        if not safety.is_file():
            self.skipTest("the plugin repository is not checked out beside this one")
        text = safety.read_text(encoding="utf-8")
        self.assertIn("const val MAX_PATH_LENGTH: Int = 248", text)
        self.assertIn("if (longest.length < limit) return null", text)  # refused at 248 and above

    def test_windows_gates_below_248_and_reports_the_headroom(self):
        passed = self.judge(247, windows=True)
        self.assertEqual((passed.name, passed.status), ("paths.runtime_longest", report.PASS))
        self.assertIn("headroom 0", passed.detail)
        self.assertEqual(self.judge(248, windows=True).status, report.FAIL)
        self.assertIn("headroom 39", self.judge(208, windows=True).detail)

    def test_other_platforms_only_record_it(self):
        self.assertEqual(self.judge(400, windows=False).status, report.INFO)


class StatusDocumentTest(unittest.TestCase):
    """The proxy's delivery status file must report nothing dropped after each chat."""

    def judge(self, document):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "telemetry-status.json"
            if document is not None:
                path.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
            result = report.Report()
            driver.judge_status_document(result, "telemetry.nothing_dropped_session1", path)
            return result.assertions[0]

    def test_nothing_dropped_and_healthy_passes(self):
        verdict = self.judge({"enqueued": 9, "delivered": 9, "dropped": 0, "dropped_full": 0, "dropped_error": 0,
                              "dropped_shutdown": 0, "pending": 0, "healthy": True})
        self.assertEqual(verdict.status, report.PASS)
        self.assertIn("delivered=9", verdict.detail)

    def test_a_drop_a_missing_or_unreadable_document_fails(self):
        self.assertEqual(self.judge({"dropped": 2, "dropped_error": 2, "healthy": False}).status, report.FAIL)
        self.assertEqual(self.judge({"dropped": 0, "healthy": False}).status, report.FAIL)
        self.assertEqual(self.judge({"dropped": "0", "healthy": True}).status, report.FAIL)
        self.assertEqual(self.judge({"dropped": False, "healthy": True}).status, report.FAIL)
        self.assertEqual(self.judge(None).status, report.FAIL)
        self.assertEqual(self.judge("{not json").status, report.FAIL)
        self.assertEqual(self.judge("[]").status, report.FAIL)


class PerProxyStatusTest(unittest.TestCase):
    """The plugin's issue-15 scheme: per-proxy documents in <status>.d/ (folded.json too), the shared sum."""

    HEALTHY = {"enqueued": 4, "delivered": 4, "dropped": 0, "dropped_full": 0, "dropped_error": 0,
               "dropped_shutdown": 0, "pending": 0, "healthy": True}

    def judge(self, shared, sidecars=None):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "telemetry-status.json"
            path.write_text(json.dumps(shared), encoding="utf-8")
            if sidecars is not None:
                directory = Path(str(path) + ".d")
                directory.mkdir()
                for name, document in sidecars.items():
                    (directory / name).write_text(document if isinstance(document, str) else json.dumps(document),
                                                  encoding="utf-8")
            result = report.Report()
            driver.judge_status_document(result, "telemetry.nothing_dropped_session1", path)
            return result.assertions[0]

    def test_the_publish_lock_file_is_never_read_judged_or_deleted(self):
        # Evidence 22, item 1: <status>.lock is an OS lock on byte 0 of a file that stays, possibly empty.
        from chain import proxy_status
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "telemetry-status-a.json"
            path.write_text(json.dumps(self.HEALTHY), encoding="utf-8")
            lock = Path(str(path) + ".lock")
            lock.write_bytes(b"")
            stray = Path(str(path) + ".d")
            stray.mkdir()
            (stray / "p1.json").write_text(json.dumps(dict(self.HEALTHY, pid=1)), encoding="utf-8")
            self.assertEqual([path], proxy_status.status_files(root))
            self.assertEqual([stray / "p1.json"], proxy_status.sidecars(path))
            self.assertTrue(proxy_status.nothing_dropped(path)[0])
            lock.write_text('{"pid": 1, "token": "left by the earlier protocol"}', encoding="utf-8")
            self.assertTrue(proxy_status.nothing_dropped(path)[0], "whatever it holds, the lock file is not a document")
            self.assertTrue(lock.is_file(), "never deleted")

    def test_a_judge_right_after_an_event_waits_out_one_publish_window(self):
        from chain import proxy_status
        waited = []
        proxy_status.settle(sleep=waited.append)
        self.assertEqual(1, len(waited))
        self.assertGreater(waited[0], proxy_status.PUBLISH_WINDOW_SECONDS)

    def test_loss_in_any_per_proxy_document_fails_although_the_shared_sum_lags(self):
        self.assertEqual(report.PASS, self.judge(self.HEALTHY, {"a1.json": dict(self.HEALTHY, pid=1)}).status)
        lost = dict(self.HEALTHY, dropped=1, dropped_error=1, healthy=False, pid=2)
        verdict = self.judge(self.HEALTHY, {"a1.json": dict(self.HEALTHY, pid=1), "b2.json": lost})
        self.assertEqual(report.FAIL, verdict.status)
        self.assertIn("dropped=1", verdict.detail)
        folded = {"dropped": 2, "dropped_shutdown": 2, "healthy": False}
        self.assertEqual(report.FAIL, self.judge(self.HEALTHY, {"folded.json": folded}).status,
                         "an ended proxy's loss, folded by the IDE, still counts")
        self.assertEqual(report.FAIL, self.judge(dict(self.HEALTHY, dropped=3, healthy=False), {}).status)

    def test_a_failed_write_intent_notice_fails_and_an_acknowledged_one_passes(self):
        wrote = dict(self.HEALTHY, write_intents_count=2, write_intents_failed_count=0, pid=1)
        verdict = self.judge(dict(self.HEALTHY, write_intents_count=2, write_intents_failed_count=0), {"a.json": wrote})
        self.assertEqual(report.PASS, verdict.status)
        self.assertIn("write_intents_count=2", verdict.detail)
        failed = dict(wrote, write_intents_failed_count=1)
        verdict = self.judge(self.HEALTHY, {"a.json": failed})
        self.assertEqual(report.FAIL, verdict.status)
        self.assertIn("write_intents_failed_count=1", verdict.detail)

    def test_an_unreadable_per_proxy_document_is_never_read_as_zero(self):
        self.assertEqual(report.FAIL, self.judge(self.HEALTHY, {"a.json": "{torn"}).status)
        self.assertEqual(report.FAIL, self.judge(self.HEALTHY, {"a.json": {"dropped": "0"}}).status)
        self.assertEqual(report.PASS, self.judge(self.HEALTHY, {"notes.txt": "ignored"}).status)

    def test_the_quota_step_reads_the_same_documents(self):
        from chain import proxy_status

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "system" / "code4me" / "research"
            root.mkdir(parents=True)
            shared = root / "telemetry-status-k1.json"
            shared.write_text(json.dumps(self.HEALTHY), encoding="utf-8")
            directory = root / "telemetry-status-k1.json.d"
            directory.mkdir()
            (directory / "p1.json").write_text(json.dumps(dict(self.HEALTHY, dropped=2, dropped_full=2)))
            (directory / "folded.json").write_text(json.dumps({"dropped": 1, "dropped_error": 1}))
            self.assertEqual([shared], proxy_status.status_files(Path(temporary)))
            self.assertEqual(3, proxy_status.read_status(shared)["dropped"], "per-proxy documents, not the stale sum")
            (directory / "p1.json").unlink()
            (directory / "folded.json").unlink()
            self.assertEqual(0, proxy_status.read_status(shared)["dropped"], "the shared document when none remain")


class TelemetryJudgementTest(unittest.TestCase):
    """Spool refusals and the activation's run id are judged after the first chat."""

    def judged(self, events, rejections=()):
        from types import SimpleNamespace

        chain = driver.Chain.__new__(driver.Chain)
        chain.report = report.Report()
        chain.agent_run_id = "run-1"
        chain.spool = SimpleNamespace(unauthorized=0, rejections=lambda: list(rejections))
        with mock.patch.object(driver, "required_acp_event_counts", return_value={}):
            chain.judge_telemetry(events, chat_started=False)
        return {a.name: a for a in chain.report.assertions}

    def test_run_ids_and_refusals(self):
        events = [{"event_type": "x", "source": "acp", "agent_run_id": "run-1"},
                  {"event_type": "y", "source": "acp", "agent_run_id": None},
                  {"event_type": "z", "source": "ide", "agent_run_id": "other"}]
        verdicts = self.judged(events)
        self.assertEqual(verdicts["telemetry.agent_run_id"].status, report.PASS)
        self.assertIn("1/2 ACP events", verdicts["telemetry.agent_run_id"].detail)
        self.assertEqual(verdicts["telemetry.spool_accepts_every_event"].status, report.PASS)
        foreign = self.judged(events + [{"event_type": "w", "source": "ACP", "agent_run_id": "run-2"}])
        self.assertEqual(foreign["telemetry.agent_run_id"].status, report.FAIL)
        self.assertEqual(self.judged([])["telemetry.agent_run_id"].status, report.FAIL)
        refused = self.judged(events, [{"event_id": "e", "reason": "invalid_event", "detail": "provenance missing"}])
        self.assertEqual(refused["telemetry.spool_accepts_every_event"].status, report.FAIL)
        self.assertIn("provenance missing", refused["telemetry.spool_accepts_every_event"].detail)


if __name__ == "__main__":
    unittest.main()
