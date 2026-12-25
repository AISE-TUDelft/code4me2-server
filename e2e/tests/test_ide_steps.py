"""Issues 10 and 11, IDE-layer steps: selection, evaluation rules and fail-closed preconditions.

The steps themselves need a live sandbox IDE and are not run here.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from code4me_e2e import ide_steps
from code4me_e2e.config import load_scenario
from code4me_e2e.fault_proxy import PluginHop
from code4me_e2e.steps import StepFailure


def _ctx(tmp: Path, env=None, hop=None):
    scenario = load_scenario()
    return ide_steps.IdeContext(
        scenario=scenario, run_path=tmp, state={"enrollment_id": "00000000-0000-0000-0000-000000000001"},
        stub=None, hop=hop or PluginHop(scenario), home=tmp / "ide-home", plugin=tmp / "code4me2",
        gradle_args=[], env=env or {}, robot_port=1,
    )


class ProxyDropTests(unittest.TestCase):
    """The quota step's drop count reads the per-proxy status documents the plugin reads (issue 21)."""

    def test_per_proxy_documents_count_and_an_unreadable_one_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            ctx = _ctx(Path(directory))
            research = ctx.home / "system" / "code4me" / "research" / "key"
            research.mkdir(parents=True)
            (research / "telemetry-status-a.json").write_text(json.dumps({"dropped": 0, "healthy": True}))
            sidecars = research / "telemetry-status-a.json.d"
            sidecars.mkdir()
            (sidecars / "p1.json").write_text(json.dumps({"dropped": 2, "dropped_full": 2, "pid": 1}))
            (sidecars / "folded.json").write_text(json.dumps({"dropped": 1, "dropped_shutdown": 1}))
            (research / "telemetry-status-b.json").write_text(json.dumps({"dropped": 4, "healthy": False}))
            losses = ide_steps._proxy_losses(ctx)
            self.assertEqual(7, losses["dropped"], "a's per-proxy documents (3) + b's shared one (4)")
            self.assertEqual((2, 0, 1), tuple(losses[key] for key in ("dropped_full", "dropped_error", "dropped_shutdown")))
            (sidecars / "p2.json").write_text("{torn")
            with self.assertRaises(StepFailure):
                ide_steps._proxy_losses(ctx)


class SpoolQuotaStepTests(unittest.TestCase):
    """The quota step passes only on a real outage with journalled events (review of the nightly fix)."""

    def run_step(self, *, refused_after=3.0, emitter="chat", dropped=0, stored=True):
        clock = [0.0]
        rule = SimpleNamespace(applied=0)
        cleared = []

        def sleep(seconds):
            clock[0] += seconds
            rule.applied = int(clock[0] >= refused_after)

        with tempfile.TemporaryDirectory() as directory:
            hop = SimpleNamespace(proxy=SimpleNamespace(add=lambda _rule: rule, clear=lambda: cleared.append(clock[0])))
            journal = Path(directory) / "journal"
            ctx = _ctx(Path(directory), hop=hop, env={ide_steps.SPOOL_JOURNAL_ENV: str(journal),
                                                      ide_steps.SPOOL_MAX_BYTES_ENV: "8192"})
            spool = ctx.spool_root() / "spool-a"
            spool.mkdir(parents=True)
            event = "00000000-0000-0000-0000-0000000000aa"

            def chat(*_args):
                (spool / "spool_quota_exceeded").write_text("{}")
                if emitter:
                    (spool / "spool.log").write_text(json.dumps({"event_id": event, "emitter_id": emitter}) + "\n")
                    journal.write_text(event + "\n")
                return {"emitter": "chat"}

            fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
            with mock.patch.multiple(ide_steps, _chat=chat, _research_entries=lambda _ctx: [{}], time=fake_time,
                                     _proxy_losses=lambda _ctx: {"dropped": dropped, "dropped_shutdown": dropped},
                                     _stored=lambda _ctx, _where: [event] if stored else []), \
                    mock.patch.object(ide_steps.acp, "entry_identity", return_value={}):
                [result] = ide_steps.run_steps(ctx, ["fault_spool_quota"])
        return result, cleared

    def test_the_outage_ends_only_after_an_upload_was_refused(self):
        result, cleared = self.run_step()
        self.assertEqual("PASS", result.status, result.details)
        self.assertGreaterEqual(cleared[0], 3.0)

    def test_without_a_refused_upload_it_fails(self):
        result, cleared = self.run_step(refused_after=1e9)
        self.assertEqual(("FAIL", []), (result.status, cleared))
        self.assertIn("no telemetry upload was refused", result.details["message"])

    def test_without_a_journalled_event_of_its_own_chats_it_fails(self):
        for emitter in (None, "ide:x"):
            with self.subTest(emitter=emitter):
                result, _ = self.run_step(emitter=emitter)
                self.assertEqual("FAIL", result.status)
                self.assertIn("spool journal", result.details["message"])

    def test_a_dropped_event_fails_and_says_how_it_was_lost(self):
        result, _ = self.run_step(dropped=7)
        self.assertEqual("FAIL", result.status)
        self.assertEqual({"dropped": 7, "dropped_shutdown": 7}, result.details["proxy_losses"])

    def test_a_drop_count_never_excuses_an_event_that_was_not_uploaded(self):
        for dropped in (0, 1):
            with self.subTest(dropped=dropped):
                self.assertEqual("FAIL", self.run_step(dropped=dropped, stored=False)[0].status)


class SelectionTests(unittest.TestCase):
    def test_no_step_runs_unless_named(self):
        self.assertEqual([], ide_steps.resolve_ide_steps(None))
        self.assertEqual([], ide_steps.resolve_ide_steps(""))
        self.assertEqual(ide_steps.IDE_STEP_ORDER, ide_steps.resolve_ide_steps("all"))
        self.assertEqual(["parallel_chats", "fault_spool_quota"],
                         ide_steps.resolve_ide_steps("fault_spool_quota, parallel_chats"))
        with self.assertRaises(ValueError):
            ide_steps.resolve_ide_steps("parallel_chats,fault_everything")
        self.assertEqual(set(ide_steps.IDE_STEP_ORDER), set(ide_steps.IDE_STEPS))
        self.assertEqual(set(ide_steps.IDE_STEP_ORDER), set(ide_steps.IDE_STEP_DESCRIPTIONS))


class EvaluationTests(unittest.TestCase):
    def test_spool_records_and_journal_are_read_and_a_torn_line_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            spool = Path(tmp) / "abc"
            spool.mkdir()
            (spool / "spool.log").write_text(
                json.dumps({"event_id": "e1", "emitter_id": "ide:x", "emitter_sequence": 1}) + "\n"
                + json.dumps({"event_id": "e2", "emitter_id": "ide:x", "emitter_sequence": 2}) + "\n"
                + '{"event_id": "e3", "emit')
            self.assertEqual({"e1": ("ide:x", 1), "e2": ("ide:x", 2)}, ide_steps.spool_record_ids(Path(tmp)))
            journal = Path(tmp) / "journal"
            journal.write_text("e1\ne2\n\ne3\n")
            self.assertEqual(["e1", "e2", "e3"], ide_steps.journal_ids(journal))
            self.assertEqual([], ide_steps.journal_ids(Path(tmp) / "missing"))

    def test_exactly_once_accounts_for_every_dropped_event_exactly(self):
        self.assertTrue(ide_steps.evaluate_exactly_once(["a", "b"], ["a", "b"])["ok"])
        self.assertFalse(ide_steps.evaluate_exactly_once(["a", "b"], ["a"])["ok"])  # silent loss
        self.assertTrue(ide_steps.evaluate_exactly_once(["a", "b"], ["a"], dropped=1)["ok"])  # counted loss
        self.assertFalse(ide_steps.evaluate_exactly_once(["a", "b"], ["a"], dropped=2)["ok"])  # miscounted
        self.assertFalse(ide_steps.evaluate_exactly_once(["a"], ["a", "a"])["ok"])
        self.assertFalse(ide_steps.evaluate_exactly_once(["a"], ["a", "z"])["ok"])

    def test_parallel_chats_need_complete_separate_runs(self):
        complete = [("event_type_placeholder", "", "", 0)]
        rows = []
        for emitter, session in (("p1", "chat-1"), ("p2", "chat-2")):
            rows += [(emitter, "interaction.started", session, 2), (emitter, "agent.message.started", session, 2),
                     (emitter, "agent.message.completed", session, 1)]
        chats = {"p1": "chat-1", "p2": "chat-2"}
        self.assertTrue(ide_steps.evaluate_parallel(rows + complete, chats, [])["ok"])
        mixed = rows + [("p1", "agent.message.started", "chat-2", 1)]
        self.assertIn("events of another chat", ide_steps.evaluate_parallel(mixed, chats, [])["problems"][0])
        missing = [row for row in rows if not (row[0] == "p2" and row[1] == "agent.message.completed")]
        self.assertFalse(ide_steps.evaluate_parallel(missing, chats, [])["ok"])
        self.assertFalse(ide_steps.evaluate_parallel(rows, chats, ["p1:7"])["ok"])

    def test_only_this_runs_sandbox_ide_is_signalled(self):
        home = Path("/tmp/run/ide-home")
        listing = "\n".join([
            f" 101 java -Duser.home={home} -Drobot-server.port=8123 com.intellij.idea.Main",
            f" 102 java -Duser.home={home} -Drobot-server.port=9999 com.intellij.idea.Main",
            " 103 java -Duser.home=/Users/dev -Drobot-server.port=8123 com.intellij.idea.Main",
        ])
        self.assertEqual([101], ide_steps.ide_pids(listing, home, 8123))


class PreconditionTests(unittest.TestCase):
    """Missing plugin switches make a step BLOCKED by name, never a pass."""

    def test_each_fault_step_names_what_it_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            results = {item.id: item for item in ide_steps.run_steps(ctx, [
                "fault_sigkill_upload", "fault_sigkill_compaction", "fault_spool_quota",
                "fault_capability_expiry", "fault_login_expiry"])}
        for name in ("fault_sigkill_upload", "fault_sigkill_compaction", "fault_spool_quota"):
            self.assertEqual("BLOCKED", results[f"ide:{name}"].status)
            self.assertIn("stack.fault_proxy_port", results[f"ide:{name}"].details["message"])
        for name in ("fault_capability_expiry", "fault_login_expiry"):
            self.assertEqual("BLOCKED", results[f"ide:{name}"].status)
            self.assertIn(ide_steps.SPOOL_JOURNAL_ENV, results[f"ide:{name}"].details["message"])

    def test_with_the_hop_on_the_journal_and_quota_switches_are_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            hop = SimpleNamespace(proxy=object())
            ctx = _ctx(Path(tmp), hop=hop)
            [result] = ide_steps.run_steps(ctx, ["fault_spool_quota"])
            self.assertEqual("BLOCKED", result.status)
            self.assertIn(ide_steps.SPOOL_JOURNAL_ENV, result.details["message"])
            ctx.env[ide_steps.SPOOL_JOURNAL_ENV] = str(Path(tmp) / "journal")
            [result] = ide_steps.run_steps(ctx, ["fault_spool_quota"])
            self.assertIn(ide_steps.SPOOL_MAX_BYTES_ENV, result.details["message"])

    def test_the_compaction_step_also_needs_a_small_quota(self):
        # Without it DurableSpool compacts only past 500 acknowledged records or 4 MiB: one chat never compacts.
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp), hop=SimpleNamespace(proxy=object()))
            ctx.env[ide_steps.SPOOL_JOURNAL_ENV] = str(Path(tmp) / "journal")
            ctx.env[ide_steps.COMPACTION_PAUSE_ENV] = "20000"
            [result] = ide_steps.run_steps(ctx, ["fault_sigkill_compaction"])
            self.assertEqual("BLOCKED", result.status)
            self.assertIn(ide_steps.SPOOL_MAX_BYTES_ENV, result.details["message"])

    def test_a_crashing_step_is_a_failure_and_the_next_still_runs(self):
        def boom(_ctx):
            raise KeyError("x")

        def fail(_ctx):
            raise StepFailure("nope", details={"k": 1})

        original = dict(ide_steps.IDE_STEPS)
        try:
            ide_steps.IDE_STEPS.update({"parallel_chats": boom, "fault_sigkill_upload": fail})
            with tempfile.TemporaryDirectory() as tmp:
                results = ide_steps.run_steps(_ctx(Path(tmp)), ["parallel_chats", "fault_sigkill_upload"])
        finally:
            ide_steps.IDE_STEPS.clear()
            ide_steps.IDE_STEPS.update(original)
        self.assertEqual([("ide:parallel_chats", "FAIL"), ("ide:fault_sigkill_upload", "FAIL")],
                         [(item.id, item.status) for item in results])
        self.assertEqual(1, results[1].details["k"])



class RepeatTests(unittest.TestCase):
    """Issue 10: a step run N times in a row is recorded once, with the first failure named."""

    def run_with(self, outcomes, name="fault_spool_quota", times=5):
        sequence = iter(outcomes)

        def step(_ctx):
            outcome, details = next(sequence)
            if outcome == "FAIL":
                raise StepFailure("lost an event", details=details)
            if outcome == "BLOCKED":
                raise ide_steps.StepBlocked("no second agent", details=details)
            return details

        original = dict(ide_steps.IDE_STEPS)
        try:
            ide_steps.IDE_STEPS[name] = step
            with tempfile.TemporaryDirectory() as tmp:
                [result] = ide_steps.run_steps(_ctx(Path(tmp)), [name], repeat={name: times})
        finally:
            ide_steps.IDE_STEPS.clear()
            ide_steps.IDE_STEPS.update(original)
        return result

    def test_every_iteration_must_pass(self):
        result = self.run_with([("PASS", {"n": index}) for index in range(5)])
        self.assertEqual("PASS", result.status)
        self.assertEqual((5, None), (result.details["repeat"], result.details["first_failure"]))
        self.assertEqual([1, 2, 3, 4, 5], [item["iteration"] for item in result.details["iterations"]])

    def test_the_first_failure_stops_the_loop_and_is_named(self):
        result = self.run_with([("PASS", {}), ("PASS", {}), ("FAIL", {"k": 1}), ("PASS", {}), ("PASS", {})])
        self.assertEqual("FAIL", result.status)
        self.assertEqual({"iteration": 3, "status": "FAIL", "message": "lost an event"}, result.details["first_failure"])
        self.assertEqual(3, len(result.details["iterations"]))

    def test_parallel_chats_blocked_only_on_the_second_agent_keeps_counting_the_managed_part(self):
        managed_ok = {"evaluation": {"ok": True}}
        result = self.run_with([("BLOCKED", managed_ok)] * 4, name="parallel_chats", times=4)
        self.assertEqual("BLOCKED", result.status, "never a pass without the second agent")
        self.assertEqual((4, None), (result.details["managed_passes"], result.details["first_failure"]))
        stopped = self.run_with([("BLOCKED", managed_ok), ("BLOCKED", {"evaluation": {"ok": False}})] + [("PASS", {})] * 2,
                                name="parallel_chats", times=4)
        self.assertEqual(("BLOCKED", 1), (stopped.status, stopped.details["managed_passes"]))
        self.assertEqual(2, stopped.details["first_failure"]["iteration"])
        other = self.run_with([("BLOCKED", managed_ok)] * 3, times=3)
        self.assertEqual(1, len(other.details["iterations"]), "another step's BLOCKED stops at once")


class DerivedCodexEntryTests(unittest.TestCase):
    """Issue 10: the second chat runs on the registered entry with the vendored Codex adapter as its agent."""

    MANAGED = {"name": "Code4Me Research Proxy · ui-project (69adae)", "command": "/rt/telemetry-acp-proxy",
               "env": {"CODE4ME_RESEARCH_CAPABILITY": "cap"},
               "args": ["--compat-idempotent-initialize", "--agent-digest", "a" * 64, "--spool-endpoint",
                        "http://127.0.0.1:1/spool", "--capability-file", "/c", "--workspace", "/w",
                        "--agent-cmd", "/rt/code4me2-agent", "--managed"]}

    def test_only_the_agent_and_its_bindings_change(self):
        derived = ide_steps.derive_codex_entry(self.MANAGED, "/cache/codex-acp", "b" * 64,
                                               "http://127.0.0.1:2/v1", "/run/codex-home")
        args = derived["args"]
        self.assertEqual(["--agent-cmd", "/cache/codex-acp"], args[-2:], "--agent-cmd stays last; --managed is gone")
        self.assertEqual("b" * 64, args[args.index("--agent-digest") + 1])
        self.assertEqual(ide_steps.CODEX_PROXY_ADAPTER, args[args.index("--adapter") + 1])
        bindings = [args[index + 1] for index, item in enumerate(args) if item == "--agent-env"]
        self.assertEqual(["CODEX_PROXY_URL=http://127.0.0.1:2/v1", f"CODEX_MODEL={ide_steps.CODEX_DOUBLE_MODEL}",
                          "OPENAI_API_KEY=e2e-placeholder", "CODEX_HOME=/run/codex-home"], bindings)
        for kept in ("--spool-endpoint", "--capability-file", "--workspace", "--compat-idempotent-initialize"):
            self.assertIn(kept, args)
        self.assertEqual((self.MANAGED["command"], self.MANAGED["env"]), (derived["command"], derived["env"]))
        self.assertEqual("codex", ide_steps._byoa_framework(derived))
        self.assertIsNone(ide_steps._byoa_framework(self.MANAGED))
        self.assertIn("--managed", self.MANAGED["args"], "the registered entry itself is never changed")

    def test_an_entry_without_an_agent_to_swap_fails(self):
        with self.assertRaises(StepFailure):
            ide_steps.derive_codex_entry({"command": "/x", "args": ["--workspace", "/w"]}, "/a", "b", "u", "h")

    def test_without_the_adapter_the_step_is_blocked_and_names_the_setup(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            registry = ctx.home / ".jetbrains" / "acp.json"
            registry.parent.mkdir(parents=True)
            registry.write_text(json.dumps({"agent_servers": {self.MANAGED["name"]: self.MANAGED}}))
            with mock.patch.object(ide_steps, "_codex_launcher", return_value=(None, "MISSING: needs npm ci")), \
                    mock.patch.object(ide_steps.acp, "entry_identity", return_value={"command": "/x", "args": []}), \
                    mock.patch.object(ide_steps, "_chat", side_effect=RuntimeError("no IDE here")):
                [result] = ide_steps.run_steps(ctx, ["parallel_chats"])
        self.assertEqual("FAIL", result.status, "the managed chats still had to run (here they cannot)")
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            registry = ctx.home / ".jetbrains" / "acp.json"
            registry.parent.mkdir(parents=True)
            registry.write_text(json.dumps({"agent_servers": {self.MANAGED["name"]: self.MANAGED}}))
            chats = iter(range(10))

            def chat(_ctx, identity, registered, prompt, barrier=None):
                if barrier is not None:
                    barrier.wait(timeout=5)
                index = next(chats)
                return {"emitter": f"e{index}", "session_id": f"s{index}", "stop_reason": "end_turn", "answer": ""}

            evaluation = {"ok": True, "problems": [], "chats": {}}
            with mock.patch.object(ide_steps, "_codex_launcher", return_value=(None, "MISSING: needs npm ci")), \
                    mock.patch.object(ide_steps.acp, "entry_identity", return_value={"command": "/x", "args": []}), \
                    mock.patch.object(ide_steps, "_chat", side_effect=chat), \
                    mock.patch.object(ide_steps.stack, "psql", return_value=""), \
                    mock.patch.object(ide_steps, "evaluate_parallel", return_value=evaluation), \
                    mock.patch.object(ide_steps.time, "sleep"):
                [result] = ide_steps.run_steps(ctx, ["parallel_chats"])
        self.assertEqual("BLOCKED", result.status)
        self.assertIn("setup --layer agents", result.details["message"])
        self.assertTrue(ide_steps.managed_part_ok(result.details))


class SignInAgainDiagnosticsTests(unittest.TestCase):
    """Issue 21: a failed signInAgain leaves the IDE's threads, log tail and windows behind before anything else."""

    def test_a_failed_sign_in_captures_the_ide_state_and_blocks(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            seen = {}

            def capture(ctx_, label, reason):
                seen.update(label=label, reason=reason)
                return {"directory": str(ctx_.run_path / "diagnostics" / label)}

            with mock.patch.object(ide_steps.process, "run", return_value=1) as run, \
                    mock.patch.object(ide_steps, "capture_ide_state", side_effect=capture):
                with self.assertRaises(ide_steps.StepBlocked) as blocked:
                    ide_steps._sign_in_again(ctx)
            self.assertEqual("sign-in-again-1", seen["label"])
            self.assertIn("exit 1", seen["reason"])
            self.assertIn("diagnostics", blocked.exception.details)
            self.assertEqual(Path(tmp) / "ui-sign-in-again.log", run.call_args.kwargs["log_path"])
            (Path(tmp) / "ui-sign-in-again.log").write_text("")
            with mock.patch.object(ide_steps.process, "run", return_value=0) as run, \
                    mock.patch.object(ide_steps, "capture_ide_state") as not_called:
                ide_steps._sign_in_again(ctx)
            not_called.assert_not_called()
            self.assertEqual(Path(tmp) / "ui-sign-in-again-2.log", run.call_args.kwargs["log_path"],
                             "a second sign-in keeps the first one's log")


class LoginExpiryPreconditionTests(unittest.TestCase):
    """Issue 21: the step runs only when the running backend really has the short login."""

    def run_step(self, stdout, returncode=0, lifetime=600):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp), env={ide_steps.SPOOL_JOURNAL_ENV: str(Path(tmp) / "journal")})
            ctx.scenario.stack.auth_token_seconds = lifetime
            completed = SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")
            with mock.patch.object(ide_steps.stack, "compose", return_value=completed) as compose, \
                    mock.patch.object(ide_steps.time, "sleep", side_effect=AssertionError("would wait")):
                [result] = ide_steps.run_steps(ctx, ["fault_login_expiry"])
        return result, compose

    def test_a_backend_with_the_day_long_login_blocks_the_step(self):
        result, compose = self.run_step("86400\n")
        self.assertEqual("BLOCKED", result.status)
        self.assertEqual(86400, result.details["backend_login_seconds"])
        self.assertEqual(["exec", "-T", "backend", "printenv", "AUTHENTICATION_TOKEN_EXPIRES_IN_SECONDS"],
                         compose.call_args.args[1])
        unreadable, _ = self.run_step("", returncode=1)
        self.assertEqual(("BLOCKED", None), (unreadable.status, unreadable.details["backend_login_seconds"]))

    def test_the_scenario_value_is_checked_first(self):
        result, compose = self.run_step("600\n", lifetime=86400)
        self.assertEqual("BLOCKED", result.status)
        self.assertIn("stack.auth_token_seconds", result.details["message"])
        compose.assert_not_called()

    EXPIRED = {"chat": "refused: ACP session/new failed: ...",
               "chat_refusal": {"code": -32603, "message": "Your Code4Me login has expired. Sign in again in Settings > "
                                                           "Tools > Code4Me V2, then start a new chat.",
                                "reason": "login_expired"},
               "ide_activity": {"opened": True}, "spooled_after_expiry": 3}

    def test_the_round_six_contract_is_what_the_step_requires(self):
        # Evidence 25/26: the new chat is refused with login_expired, the status bar asks to sign in again, and a new
        # chat is answered after the new sign-in.
        shown, answered = {"shown": True, "texts": ["Research: sign in again"]}, {"answered": True, "attempts": 2}
        self.assertEqual([], ide_steps.login_expiry_problems(self.EXPIRED, shown, answered))
        bare = dict(self.EXPIRED, chat_refusal={"code": -32000, "message": "Authentication required",
                                                "reason": "authorization_rejected"})
        problems = ide_steps.login_expiry_problems(bare, {"shown": False}, {"answered": False})
        self.assertEqual(3, len(problems))
        self.assertIn("'authorization_rejected'", problems[0])
        self.assertIn("status bar", problems[1])
        self.assertIn("after signing in again", problems[2])
        self.assertEqual(["a new chat after the login expired was answered"],
                         ide_steps.login_expiry_problems({"chat": "answered"}, shown, answered))

    def test_the_status_bar_is_watched_past_the_first_match_until_the_headline_settles(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            tooltip_only = ["Research: active", "tooltip: … waiting for you to sign in again …"]
            clock = iter(range(0, 10000, 2))
            with mock.patch("code4me_e2e.ide_diagnostics.status_bar_texts", return_value=tooltip_only), \
                    mock.patch.object(ide_steps.time, "monotonic", side_effect=lambda: next(clock)), \
                    mock.patch.object(ide_steps.time, "sleep"):
                bar = ide_steps._wait_status_bar(ctx, "sign in again", timeout=180, settle=20)
            self.assertTrue(bar["shown"])
            self.assertIsNone(bar["headline_seconds"], "the headline never said it within the settle window")
            self.assertEqual(["Research: active"], bar["headlines"])
            clock = iter(range(0, 10000, 5))
            with mock.patch("code4me_e2e.ide_diagnostics.status_bar_texts", return_value=["Research: active"]), \
                    mock.patch.object(ide_steps.time, "monotonic", side_effect=lambda: next(clock)), \
                    mock.patch.object(ide_steps.time, "sleep"):
                never = ide_steps._wait_status_bar(ctx, "sign in again", timeout=30)
            self.assertEqual((False, None), (never["shown"], never["first_seconds"]))
        self.assertEqual(["Research: x"], ide_steps.status_headlines(["tooltip: Research: y", "Research: x", "UTF-8"]))

    def test_the_settings_notice_keeps_label_texts_only(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            answer = {"texts": ["<html>Your Code4Me login has <b>expired</b>. Sign in again.</html>", "Login"], "closed": True}
            with mock.patch("code4me_e2e.ide_diagnostics.run_script", return_value=answer) as script:
                notice = ide_steps._settings_notice(ctx)
            self.assertEqual(["Your Code4Me login has expired . Sign in again."], notice["expired_notice"])
            self.assertTrue(notice["closed"])
            self.assertEqual("Code4Me V2", script.call_args.kwargs["PAGE"])
            self.assertNotIn("const ", ide_steps.SETTINGS_NOTICE_SCRIPT)
            with mock.patch("code4me_e2e.ide_diagnostics.run_script", return_value=None):
                self.assertEqual({"error": "robot-server did not answer"}, ide_steps._settings_notice(ctx))

    def test_refusals_are_read_from_the_acp_error_text(self):
        text = ("ACP session/new failed: " + str({"code": -32603, "message": "Your Code4Me login has expired. It's kept.",
                                                  "data": {"reason": "login_expired"}}))
        self.assertEqual({"code": -32603, "message": "Your Code4Me login has expired. It's kept.", "reason": "login_expired"},
                         ide_steps.acp_refusal(text))
        self.assertEqual({"code": None, "message": None, "reason": None}, ide_steps.acp_refusal("connection reset"))

    def run_full_step(self, tmp, *, signed_in=True, drained=None, chats=None):
        from unittest import mock
        ctx = _ctx(Path(tmp), env={ide_steps.SPOOL_JOURNAL_ENV: str(Path(tmp) / "journal")})
        ctx.scenario.stack.auth_token_seconds = 600
        quarantine = ctx.spool_root() / "spool-e1-quarantine-123"
        quarantine.mkdir(parents=True)
        drain = mock.Mock(return_value={"ok": True, "recorded": 9, "stored": 9}) if drained is None else drained
        chat = mock.Mock(side_effect=chats or [{}])
        with mock.patch.object(ide_steps.stack, "compose", return_value=SimpleNamespace(returncode=0, stdout="600\n")), \
                mock.patch.object(ide_steps.time, "sleep"), \
                mock.patch.object(ide_steps, "_activity_after_expiry", return_value=self.EXPIRED), \
                mock.patch.object(ide_steps, "_wait_status_bar", return_value={"shown": True, "texts": ["Research: sign in again"]}), \
                mock.patch.object(ide_steps, "_settings_notice", return_value={"expired_notice": []}), \
                mock.patch.object(ide_steps, "_sign_in_again"), \
                mock.patch.object(ide_steps.acp, "entry_identity", return_value={"command": "/x", "args": []}), \
                mock.patch.object(ide_steps, "_research_entries", return_value=[{}]), \
                mock.patch.object(ide_steps, "_chat", chat), \
                mock.patch.object(ide_steps, "_wait_drained", drain):
            [result] = ide_steps.run_steps(ctx, ["fault_login_expiry"])
        return result, quarantine

    def test_after_signing_in_again_a_new_chat_is_answered_and_everything_drains(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, _ = self.run_full_step(tmp, chats=[RuntimeError("re-activating"), {}])
        self.assertEqual("PASS", result.status, result.details)
        self.assertEqual({"answered": True, "attempts": 2}, {k: result.details["chat_after_sign_in"][k]
                                                             for k in ("answered", "attempts")})
        self.assertEqual(9, result.details["stored"])

    def test_missing_events_name_the_quarantine_directories(self):
        from unittest import mock
        failing = StepFailure("the spool did not drain exactly once", details={"missing": 4})
        with tempfile.TemporaryDirectory() as tmp:
            result, quarantine = self.run_full_step(tmp, drained=mock.Mock(side_effect=failing))
        self.assertEqual("FAIL", result.status)
        self.assertEqual(4, result.details["missing"])
        self.assertEqual([str(quarantine)], result.details["quarantine_dirs"])

    def test_what_the_status_bar_showed_is_kept_when_signing_in_again_is_impossible(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp), env={ide_steps.SPOOL_JOURNAL_ENV: str(Path(tmp) / "journal")})
            ctx.scenario.stack.auth_token_seconds = 600
            bars = iter([["UTF-8", "Research: active"],
                         ["Research: active", "tooltip: Code4Me research is waiting for you to sign in again."],
                         ["Research: sign in again", "tooltip: Code4Me research is waiting for you to sign in again."]])
            clock = iter(range(0, 1000, 3))
            blocked = ide_steps.StepBlocked("the plugin still holds a sign-in", details={"diagnostics": {"d": 1}})
            with mock.patch.object(ide_steps.stack, "compose", return_value=SimpleNamespace(returncode=0, stdout="600\n")), \
                    mock.patch.object(ide_steps.time, "sleep"), \
                    mock.patch.object(ide_steps.time, "monotonic", side_effect=lambda: next(clock)), \
                    mock.patch.object(ide_steps, "_settings_notice", return_value={"expired_notice": ["Your login has expired."]}), \
                    mock.patch.object(ide_steps.acp, "entry_identity", return_value={"command": "/x", "args": []}), \
                    mock.patch.object(ide_steps, "_research_entries", return_value=[{}]), \
                    mock.patch.object(ide_steps, "_chat", return_value={}), \
                    mock.patch("code4me_e2e.ide_diagnostics.status_bar_texts", side_effect=lambda *a, **k: next(bars)), \
                    mock.patch.object(ide_steps, "_activity_after_expiry", return_value={"chat": "answered"}), \
                    mock.patch.object(ide_steps, "_sign_in_again", side_effect=blocked):
                [result] = ide_steps.run_steps(ctx, ["fault_login_expiry"])
        self.assertEqual("BLOCKED", result.status)
        bar = result.details["status_bar"]
        self.assertTrue(bar["shown"])
        self.assertEqual(["Research: active", "Research: sign in again"], bar["headlines"])
        self.assertLess(bar["first_seconds"], bar["headline_seconds"], "the tooltip first, the headline one poll later")
        self.assertEqual({"expired_notice": ["Your login has expired."]}, result.details["settings"])
        self.assertEqual({"d": 1}, result.details["diagnostics"])
        self.assertEqual({"chat": "answered"}, result.details["after_expiry"])

    def test_after_the_expiry_a_refused_chat_is_recorded_and_ide_activity_must_be_spooled(self):
        # Issue 21, 2026.2.2 nightly: the managed agent refuses session/new once the login expired.
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "journal"
            ctx = _ctx(Path(tmp), env={ide_steps.SPOOL_JOURNAL_ENV: str(journal)})
            refused = RuntimeError("ACP session/new failed: {'code': -32000, 'message': 'Authentication required'}")

            def open_close(*args, **kwargs):
                journal.write_text("11111111-1111-1111-1111-111111111111\n22222222-2222-2222-2222-222222222222\n")
                return {"opened": True}

            with mock.patch.object(ide_steps.acp, "entry_identity", return_value={"command": "/x", "args": []}), \
                    mock.patch.object(ide_steps, "_research_entries", return_value=[{}]), \
                    mock.patch.object(ide_steps, "_chat", side_effect=refused), \
                    mock.patch("code4me_e2e.ide_diagnostics.run_script", side_effect=open_close) as script:
                outcome = ide_steps._activity_after_expiry(ctx)
            self.assertTrue(outcome["chat"].startswith("refused: ACP session/new failed"))
            self.assertEqual({"opened": True}, outcome["ide_activity"])
            self.assertEqual(2, outcome["spooled_after_expiry"])
            self.assertEqual(str(Path(tmp) / "ui-project" / "Activity.kt"), script.call_args.kwargs["FILE"])
            clock = iter(range(0, 1000, 30))
            with mock.patch.object(ide_steps.acp, "entry_identity", return_value={"command": "/x", "args": []}), \
                    mock.patch.object(ide_steps, "_research_entries", return_value=[{}]), \
                    mock.patch.object(ide_steps, "_chat", side_effect=refused), \
                    mock.patch("code4me_e2e.ide_diagnostics.run_script", return_value=None), \
                    mock.patch.object(ide_steps.time, "monotonic", side_effect=lambda: next(clock)), \
                    mock.patch.object(ide_steps.time, "sleep"):
                with self.assertRaises(StepFailure) as failed:
                    ide_steps._activity_after_expiry(ctx)
            self.assertEqual(0, failed.exception.details["after_expiry"]["spooled_after_expiry"])

    def test_a_short_backend_login_is_waited_out(self):
        result, _ = self.run_step("600\n")
        self.assertEqual("FAIL", result.status)
        self.assertIn("would wait", result.details["error"])


class StartupStallTests(unittest.TestCase):
    """Issue 21: an IDE that does not come back has its threads dumped while slow and again at the timeout."""

    def test_a_restart_that_never_answers_is_dumped_twice_and_fails(self):
        from unittest import mock
        from code4me_e2e import ui
        clock = iter(range(0, 100000, 10))
        labels = []
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            with mock.patch.object(ide_steps.time, "monotonic", side_effect=lambda: next(clock)), \
                    mock.patch.object(ide_steps.time, "sleep"), \
                    mock.patch.object(ide_steps.urllib.request, "urlopen", side_effect=OSError("refused")), \
                    mock.patch.object(ui, "capture_startup_state",
                                      side_effect=lambda *args, label, stdout_log=None: labels.append(label) or {"l": label}):
                with self.assertRaises(StepFailure) as failed:
                    ide_steps._wait_robot(ctx, timeout=600, stdout_log=Path(tmp) / "ui-ide-restart-1.log")
        self.assertEqual(["ide-restart-0-stall", "ide-restart-0"], labels)
        self.assertEqual({"l": "ide-restart-0"}, failed.exception.details["diagnostics"])


if __name__ == "__main__":
    unittest.main()


class ProcessStopTests(unittest.TestCase):
    """Issue 21's real IDE-step run: after a step killed the IDE, macOS answered EPERM for the launcher's group."""

    def test_an_exited_launcher_whose_group_answers_eperm_is_stopped(self):
        import subprocess
        import sys
        from unittest import mock

        from code4me_e2e import process

        child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        child.wait()
        with mock.patch.object(process.os, "killpg", side_effect=PermissionError(1, "Operation not permitted")):
            process.stop(child, timeout=5)  # no error: nothing is left to signal

    def test_a_live_launcher_that_cannot_be_signalled_still_raises(self):
        import subprocess
        import sys
        from unittest import mock

        from code4me_e2e import process

        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(lambda: (child.kill(), child.wait()))
        with mock.patch.object(process.os, "killpg", side_effect=PermissionError(1, "Operation not permitted")):
            with self.assertRaises(PermissionError):
                process.stop(child, timeout=1)
