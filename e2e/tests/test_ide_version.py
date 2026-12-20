"""Issue 08, gate side: choosing the IDE version of the UI layer."""
from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from code4me_e2e import cli, suite, ui
from code4me_e2e.config import ScenarioError, load_scenario


class IdeVersionTests(unittest.TestCase):
    def test_flag_wins_over_env_which_wins_over_the_default(self):
        env = {ui.IDE_VERSION_ENV: "2026.3.2"}
        self.assertEqual("2026.2.2", ui.resolve_ide_version(None, {}))
        self.assertEqual("2026.3.2", ui.resolve_ide_version(None, env))
        self.assertEqual("2026.2.2", ui.resolve_ide_version("2026.2.2", env))

    def test_an_unsupported_version_is_refused(self):
        for value in ("2026.3", "2025.3.1", "latest"):
            with self.assertRaises(ScenarioError):
                ui.resolve_ide_version(value, {})
        with self.assertRaises(ScenarioError):
            ui.resolve_ide_version(None, {ui.IDE_VERSION_ENV: "2026.4.0"})

    def test_the_choice_reaches_gradle_and_the_ui_test(self):
        self.assertEqual(["-Pcode4me.uiIdeVersion=2026.3.2"], ui.ide_version_gradle_args("2026.3.2"))
        self.assertEqual("CODE4ME_UI_IDE_VERSION", ui.IDE_VERSION_TEST_ENV)
        self.assertEqual("IntelliJIdea2026.3", ui.ide_config_dir_name("2026.3.2"))
        self.assertEqual("IntelliJIdea2026.2", ui.ide_config_dir_name("2026.2.2"))
        self.assertEqual(("263", "262"), (ui.ide_build_branch("2026.3.2"), ui.ide_build_branch("2026.2.2")))

    def _home_with_log(self, text: str) -> Path:
        home = Path(tempfile.mkdtemp())
        (home / "log").mkdir()
        (home / "log/idea.log").write_text(text)
        return home

    def test_the_launched_build_is_read_from_the_sandbox_log(self):
        line = "2026-12-19 10:00:00,000 [ 1] INFO - #c.i.i.StartupUtil - IDE: IntelliJ IDEA (build #IU-263.9005.84, 10 Dec 2026 10:00)"
        home = self._home_with_log(line + "\n")
        self.assertEqual("IU-263.9005.84", ui.launched_ide_build(home / "log/idea.log"))
        self.assertEqual({"ide_version": "2026.3.2", "ide_build": "IU-263.9005.84"},
                         ui.check_launched_ide("2026.3.2", home))

    def test_the_sandbox_log_under_the_system_directory_is_read_first(self):
        # A real 2026.3.2 run (issue 21) wrote <home>/system/log/idea.log; <home>/log stayed absent, so the gate
        # could not confirm the build and failed a correct IDE.
        home = Path(tempfile.mkdtemp())
        (home / "system" / "log").mkdir(parents=True)
        (home / "system" / "log" / "idea.log").write_text(
            "2026-12-19 11:19:23,317 [     12]   INFO - #c.i.p.i.b.AppStarter - IDE: IntelliJ IDEA "
            "(build #IU-263.9005.84, Wed, 16 Dec 2026 14:39:00 GMT)\n")
        self.assertEqual(home / "system" / "log" / "idea.log", ui.ide_log_path(home))
        self.assertEqual({"ide_version": "2026.3.2", "ide_build": "IU-263.9005.84"}, ui.check_launched_ide("2026.3.2", home))
        with self.assertRaisesRegex(RuntimeError, "not 2026.2.2"):
            ui.check_launched_ide("2026.2.2", home)

    def test_a_plugin_build_that_ignored_the_choice_fails_the_layer(self):
        home = self._home_with_log("IDE: IntelliJ IDEA (build #IU-262.10315.125, 1 Dec 2026)\n")
        with self.assertRaisesRegex(RuntimeError, "not 2026.3.2"):
            ui.check_launched_ide("2026.3.2", home)

    def test_only_the_default_may_go_unconfirmed(self):
        home = self._home_with_log("no build line here\n")
        self.assertEqual({"ide_version": "2026.2.2", "ide_build": None}, ui.check_launched_ide("2026.2.2", home))
        with self.assertRaisesRegex(RuntimeError, "cannot confirm"):
            ui.check_launched_ide("2026.3.2", home)

    def test_cli_option_and_env_are_parsed_and_validated(self):
        parser = cli.build_parser()
        args = parser.parse_args(["test", "--ide-version", "2026.3.2"])
        self.assertEqual(("2026.3.2", []), cli._ui_options(args))
        with patch.dict("os.environ", {ui.IDE_VERSION_ENV: ""}, clear=False):
            self.assertEqual((None, []), cli._ui_options(parser.parse_args(["test"])))
        with patch.dict("os.environ", {ui.IDE_VERSION_ENV: "2026.3.2"}):
            self.assertEqual(("2026.3.2", []), cli._ui_options(parser.parse_args(["ui-test"])))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["test", "--ide-version", "2027.1.0"])

    def test_ide_repeat_needs_the_steps_and_reaches_the_ui_layer(self):
        parser = cli.build_parser()
        args = parser.parse_args(["ui-test", "--ide-steps", "parallel_chats", "--ide-repeat", "20"])
        self.assertEqual({"parallel_chats": 20}, cli._ide_repeat(args, ["parallel_chats"]))
        self.assertIsNone(cli._ide_repeat(parser.parse_args(["ui-test", "--ide-steps", "parallel_chats"]),
                                          ["parallel_chats"]), "one run: the layer is called as before")
        from code4me_e2e.config import ScenarioError
        with self.assertRaisesRegex(ScenarioError, "needs --ide-steps"):
            cli._ide_repeat(parser.parse_args(["ui-test", "--ide-repeat", "3"]), [])
        with self.assertRaisesRegex(ScenarioError, "at least 1"):
            cli._ide_repeat(parser.parse_args(["ui-test", "--ide-steps", "all", "--ide-repeat", "0"]), ["x"])
        with patch.object(ui, "run_ui_test", return_value=0) as run_ui_test:
            self.assertEqual(0, cli._main(["ui-test", "--ide-steps", "parallel_chats", "--ide-repeat", "20"]))
        self.assertEqual({"parallel_chats": 20}, run_ui_test.call_args.kwargs["ide_repeat"])
        with patch.object(ui, "run_ui_test", return_value=0) as run_ui_test:
            cli._main(["ui-test", "--ide-steps", "parallel_chats"])
        self.assertNotIn("ide_repeat", run_ui_test.call_args.kwargs)

    def test_the_default_gate_calls_the_ui_layer_exactly_as_before(self):
        calls = []

        def fake_layer(name, scenario, run_path, executables=None, **kwargs):
            calls.append((name, kwargs))
            return 1

        for options, expected in (({}, {}), ({"ide_version": "2026.3.2"}, {"ide_version": "2026.3.2", "ide_steps": ()})):
            calls.clear()
            with tempfile.TemporaryDirectory() as tmp, patch.object(suite, "_run_layer", side_effect=fake_layer), \
                 patch.object(suite.prereqs, "prepare") as prepare, \
                 patch.object(suite.report, "capture_backend_logs"), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                prepare.return_value.blocked_reason.return_value = ""
                prepare.return_value.executables = {}
                prepare.return_value.to_dict.return_value = {}
                prepare.return_value.checks = {}
                suite.run(load_scenario(), run_dir=tmp, keep_stack=True, **options)
            self.assertEqual(("ui", expected), calls[0])
            self.assertTrue(all(kwargs == {} for name, kwargs in calls[1:]))


if __name__ == "__main__":
    unittest.main()
