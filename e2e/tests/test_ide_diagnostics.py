"""Issue 21: what an IDE-layer failure leaves behind (thread dump, idea.log tail, window dump); never raises."""
from __future__ import annotations

import json
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from code4me_e2e import ide_diagnostics


class ThreadDumpTests(unittest.TestCase):
    def test_jstack_output_is_kept_per_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "threads.txt"

            def run(argv, **_):
                return SimpleNamespace(returncode=0, stdout=f"Full thread dump for {argv[-1]}\n\"AWT-EventQueue-0\"\n",
                                       stderr="")

            with mock.patch.object(ide_diagnostics, "jstack_command", return_value="/jdk/bin/jstack"):
                summary = ide_diagnostics.thread_dump([11, 12], target, None, run=run)
            self.assertEqual({"method": "jstack", "pids": [11, 12], "tool": "/jdk/bin/jstack"}, summary)
            text = target.read_text()
            self.assertIn("jstack -l 11", text)
            self.assertIn("Full thread dump for 12", text)

    def test_without_a_working_jstack_sigquit_and_the_lines_the_ide_printed(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "ui-ide.log"
            log.write_text("before the signal\n")
            target = Path(tmp) / "threads.txt"
            sent = []

            def kill(pid, signum):
                sent.append((pid, signum))
                with log.open("a") as handle:
                    handle.write('Full thread dump OpenJDK\n"main" waiting\n')

            failing = lambda argv, **_: SimpleNamespace(returncode=1, stdout="", stderr="attach failed")  # noqa: E731
            with mock.patch.object(ide_diagnostics, "jstack_command", return_value="/jdk/bin/jstack"):
                summary = ide_diagnostics.thread_dump([7], target, log, run=failing, kill=kill, settle_seconds=0)
            self.assertEqual([(7, signal.SIGQUIT)], sent)
            self.assertEqual("sigquit", summary["method"])
            text = target.read_text()
            self.assertIn("Full thread dump OpenJDK", text)
            self.assertNotIn("before the signal", text, "only what the signal produced")

            with mock.patch.object(ide_diagnostics, "jstack_command", return_value=None):
                gone = ide_diagnostics.thread_dump([8], target, log, kill=mock.Mock(side_effect=ProcessLookupError()),
                                                   settle_seconds=0)
            self.assertEqual([], gone["pids"])

    def test_no_process_is_said_plainly(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "threads.txt"
            self.assertEqual({"method": None, "pids": []}, ide_diagnostics.thread_dump([], target, None))
            self.assertIn("no IDE process", target.read_text())

    def test_a_jstack_timeout_falls_back_to_sigquit(self):
        with tempfile.TemporaryDirectory() as tmp:
            def slow(argv, **_):
                raise subprocess.TimeoutExpired(argv, 60)

            with mock.patch.object(ide_diagnostics, "jstack_command", return_value="/jdk/bin/jstack"):
                summary = ide_diagnostics.thread_dump([9], Path(tmp) / "t.txt", None, run=slow, kill=lambda *_: None,
                                                      settle_seconds=0)
            self.assertEqual("sigquit", summary["method"])


class LogAndWindowTests(unittest.TestCase):
    def test_the_log_tail_keeps_the_last_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "idea.log"
            log.write_text("".join(f"line {index}\n" for index in range(1000)))
            summary = ide_diagnostics.log_tail(log, Path(tmp) / "tail.txt", lines=3)
            self.assertEqual(3, summary["lines"])
            self.assertEqual("line 997\nline 998\nline 999\n", (Path(tmp) / "tail.txt").read_text())
            self.assertEqual(0, ide_diagnostics.log_tail(Path(tmp) / "none.log", Path(tmp) / "t2.txt")["lines"])

    def test_the_robot_runs_one_script_that_writes_its_own_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "dump"
            seen = {}

            class Response:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def read(self):
                    return b""

            def opener(request, timeout):
                seen.update(url=request.full_url, body=json.loads(request.data), timeout=timeout)
                target.mkdir(parents=True, exist_ok=True)
                (target / "ui-dump.txt").write_text("WINDOW 1")
                return Response()

            summary = ide_diagnostics.robot_dump("http://127.0.0.1:8082/", target, opener=opener)
            self.assertEqual("http://127.0.0.1:8082/js/execute", seen["url"])
            self.assertTrue(seen["body"]["runInEdt"])
            self.assertIn(json.dumps(str(target)), seen["body"]["script"])
            self.assertNotIn("const ", seen["body"]["script"], "Rhino binds a loop const once")
            self.assertEqual({"robot": "answered", "http_status": 200, "files": ["ui-dump.txt"]}, summary)

    def test_the_status_bar_texts_come_back_from_the_robots_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "status-bar.json"

            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def read(self):
                    return b""

            def opener(request, timeout):
                self.assertIn(json.dumps(str(target)), json.loads(request.data)["script"])
                target.write_text(json.dumps(["Code4Me: Sign in again to continue the study", "UTF-8"]))
                return Response()

            self.assertEqual(["Code4Me: Sign in again to continue the study", "UTF-8"],
                             ide_diagnostics.status_bar_texts("http://127.0.0.1:1", target, opener=opener))
            self.assertIsNone(ide_diagnostics.status_bar_texts("http://127.0.0.1:1", target,
                                                               opener=mock.Mock(side_effect=OSError("down"))),
                              "an unanswered robot is unknown, never an empty status bar")

    def test_a_script_gets_its_variables_and_its_answer_is_read_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "answer.json"

            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def read(self):
                    return b""

            def opener(request, timeout):
                body = json.loads(request.data)
                self.assertFalse(body["runInEdt"], "the script moves to the EDT itself")
                self.assertIn('var FILE = "/p/Activity.kt";', body["script"])
                target.write_text(json.dumps({"opened": True}))
                return Response()

            self.assertEqual({"opened": True}, ide_diagnostics.run_script("http://127.0.0.1:1", "x", target,
                                                                          opener=opener, FILE="/p/Activity.kt"))
            self.assertIsNone(ide_diagnostics.run_script("http://127.0.0.1:1", "x", target,
                                                         opener=mock.Mock(side_effect=OSError("down"))))
            self.assertNotIn("const ", ide_diagnostics.OPEN_CLOSE_SCRIPT)

    def test_an_unanswering_robot_is_recorded_not_raised(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = ide_diagnostics.robot_dump("http://127.0.0.1:1", Path(tmp),
                                                 opener=mock.Mock(side_effect=TimeoutError("timed out")))
            self.assertEqual("unanswered", summary["robot"])

    def test_capture_writes_everything_into_one_directory_and_never_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "idea.log"
            log.write_text("x\n")
            with mock.patch.object(ide_diagnostics, "thread_dump", side_effect=OSError("boom")), \
                    mock.patch.object(ide_diagnostics, "robot_dump", return_value={"robot": "unanswered"}) as robot:
                summary = ide_diagnostics.capture("sign-in failed", Path(tmp) / "diagnostics" / "a", pids=[1],
                                                  ide_log=log, stdout_log=None, robot_url="http://127.0.0.1:1")
            self.assertIn("boom", summary["threads"]["error"])
            self.assertEqual(1, summary["idea_log"]["lines"])
            self.assertEqual({"robot": "unanswered"}, summary["ui"])
            robot.assert_called_once()
            self.assertTrue((Path(tmp) / "diagnostics" / "a" / "idea-log-tail.txt").is_file())
            without_robot = ide_diagnostics.capture("start-up", Path(tmp) / "b", pids=[], ide_log=None, stdout_log=None,
                                                    robot_url=None)
            self.assertNotIn("ui", without_robot)


if __name__ == "__main__":
    unittest.main()
