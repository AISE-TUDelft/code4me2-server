"""Chain test: App Control controls, the SAC switch and the event report (e2e/chain/controls.py)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from xml.sax.saxutils import escape

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import controls, provenance  # noqa: E402


def pe_bytes(tag: bytes, *, certificate: bytes = b"") -> bytes:
    """A minimal PE32+ image (as in test_chain_provenance; test modules do not import each other)."""
    header = bytearray(0x200)
    header[0:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, 0x80)
    header[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", header, 0x98, 0x20B)
    if certificate:
        struct.pack_into("<II", header, 0x98 + 112 + 32, len(header) + len(tag), len(certificate))
    return bytes(header) + tag + certificate

RUNTIME = r"C:\Users\runneradmin\AppData\Local\JetBrains\IntelliJIdea2026.2\code4me\runtimes\code4me-agent\0.0.0-chain.2-ab12"
PROXY = r"C:\Users\runneradmin\AppData\Local\JetBrains\IntelliJIdea2026.2\code4me\research-runtime\f45fadcd0d70d064"

# CiTool -lp -json on windows-11-arm after VerifiedAndReputablePolicyState=1 (run 48373003162, trimmed).
CITOOL_AFTER_SWITCH = (
    '{"Policies":[{"PolicyID":"0283ac0f-fff1-49ae-ada1-8a933130cad6","FriendlyName":"VerifiedAndReputableDesktop",'
    '"IsSystemPolicy":true,"IsOnDisk":true,"IsEnforced":true,"IsAuthorized":true},'
    '{"PolicyID":"1283ac0f-fff1-49ae-ada1-8a933130cad6","FriendlyName":"VerifiedAndReputableDesktopEvaluation",'
    '"IsOnDisk":true,"IsEnforced":false,"IsAuthorized":false},'
    '{"PolicyID":"a072029f-588b-4b5e-b7f9-05aad67df687","FriendlyName":"Microsoft Windows Virtualization Based '
    'Security Policy","IsEnforced":true,"IsAuthorized":true}],"OperationResult":0}'
)


def rendered_event(event_id: int, time: str, file_name: str, process: str, policy: str = "") -> str:
    data = [("File Name", file_name), ("Process Name", process)]
    if policy:
        data.append(("PolicyName", policy))
    fields = "".join(f'<Data Name="{escape(k)}">{escape(v)}</Data>' for k, v in data)
    message = f"Code Integrity determined that a process ({process}) attempted to load {file_name} that did not meet"
    return ('<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">'
            f'<System><Provider Name="Microsoft-Windows-CodeIntegrity"/><EventID>{event_id}</EventID>'
            f'<TimeCreated SystemTime="{time}"/></System><EventData>{fields}</EventData>'
            f'<RenderingInfo Culture="en-US"><Message>{escape(message)}</Message></RenderingInfo></Event>')


def device(path: str) -> str:
    return r"\Device\HarddiskVolume3" + path[2:]


class HelperTest(unittest.TestCase):
    def test_times_with_seven_fraction_digits_and_offsets(self):
        windows = controls.parse_time("2026-12-09T18:26:42.4783716Z")
        self.assertEqual((windows.second, windows.microsecond), (42, 478371))
        self.assertEqual(controls.parse_time("2026-12-09T19:26:42+01:00"), controls.parse_time("2026-12-09T18:26:42Z"))
        self.assertLess(controls.parse_time("2026-12-09T18:26:42Z"), controls.parse_time(controls.utc_now()))
        with self.assertRaises(ValueError):
            controls.parse_time("yesterday")

    def test_strip_signature_drops_the_certificate_table(self):
        signed = pe_bytes(b"code", certificate=b"C" * 32)
        stripped = controls.strip_signature(signed)
        self.assertEqual(len(stripped), len(signed) - 32)
        self.assertEqual(struct.unpack_from("<II", stripped, 0x98 + 112 + 32), (0, 0))
        self.assertTrue(provenance.is_pe_header(stripped))
        unsigned = pe_bytes(b"code")
        self.assertEqual(controls.strip_signature(unsigned), unsigned)
        with self.assertRaises(ValueError):
            controls.strip_signature(b"not a pe" * 20)

    def test_unique_copies_never_repeat_a_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "a.pyd"
            source.write_bytes(pe_bytes(b"x"))
            first = controls.unique_copy(source, Path(temporary) / "1.pyd")
            second = controls.unique_copy(source, Path(temporary) / "2.pyd")
            self.assertEqual(first.stat().st_size, source.stat().st_size + 64)
            self.assertNotEqual(provenance.sha256_file(first), provenance.sha256_file(second))
            self.assertTrue(first.read_bytes().startswith(source.read_bytes()))

    def test_pyd_outcomes(self):
        blocked = controls.pyd_outcome(1, "", "OSError: [WinError 4551] An Application Control policy has blocked this file")
        self.assertEqual((blocked["outcome"], blocked["winerror"]), ("blocked", 4551))
        self.assertTrue(controls.is_4551(blocked))
        reputation = controls.pyd_outcome(1, "", "OSError: [WinError 4556] ...")
        self.assertEqual(reputation["outcome"], "blocked")
        self.assertFalse(controls.is_4551(reputation))  # blocked, but not the 4551 the control requires
        self.assertEqual(controls.pyd_outcome(0, "LOADED\n", "")["outcome"], "loaded")
        missing = controls.pyd_outcome(1, "", "OSError: [WinError 126] The specified module could not be found")
        self.assertEqual((missing["outcome"], missing["winerror"]), ("error", 126))
        self.assertEqual(controls.pyd_outcome(1, "", "Traceback")["outcome"], "error")
        self.assertFalse(controls.is_4551({"outcome": "exit", "exit": 0}))

    def test_bites_needs_every_runnable_control_blocked_with_4551(self):
        blocked = {"outcome": "blocked", "winerror": 4551}
        self.assertTrue(controls.bites([blocked, blocked]))
        self.assertTrue(controls.bites([blocked, blocked, {"outcome": "unavailable", "required": False}]))
        self.assertFalse(controls.bites([blocked, {"outcome": "exit", "exit": 0}]))
        self.assertFalse(controls.bites([blocked]))
        self.assertFalse(controls.bites([blocked, {"outcome": "blocked", "winerror": 4556}]))
        self.assertFalse(controls.bites([blocked, {"outcome": "launcher-blocked", "winerror": 4551}]))

    def test_self_check_json_is_found_in_the_output(self):
        self.assertEqual(controls.last_json_object('noise\n{"status": "ok", "code": "ok"}\n'), {"status": "ok", "code": "ok"})
        self.assertIsNone(controls.last_json_object("no json"))
        self.assertIsNone(controls.last_json_object("{broken"))

    def test_sac_is_active_only_when_enforced_and_authorized(self):
        policies = controls.citool_policies("CiTool output\n" + CITOOL_AFTER_SWITCH)
        self.assertEqual(len(policies), 3)
        listed = controls.sac_policies(policies)
        self.assertEqual([policy["FriendlyName"] for policy in listed],
                         ["VerifiedAndReputableDesktop", "VerifiedAndReputableDesktopEvaluation"])
        self.assertTrue(controls.sac_active(listed))
        listed[0]["IsAuthorized"] = False
        self.assertFalse(controls.sac_active(listed))
        self.assertEqual(controls.citool_policies("garbage"), [])

    def test_wevtutil_rendered_xml_becomes_ci_events_records(self):
        text = ("\ufeff<Events>"
                + rendered_event(3077, "2026-12-09T18:00:00.1234567Z", device(RUNTIME + r"\lib\jiter\jiter.pyd"),
                                 device(RUNTIME + r"\code4me2-agent.exe"), "VerifiedAndReputableDesktop")
                + rendered_event(3089, "2026-12-09T19:00:00.0000001Z", "x", "y")
                + "</Events>")
        records = controls.parse_wevtutil(text)
        self.assertEqual([record["id"] for record in records], [3077, 3089])
        self.assertIn("attempted to load", records[0]["message"])
        self.assertEqual(len(controls.since_filter(records, "2026-12-09T18:30:00Z")), 1)
        self.assertEqual(len(controls.since_filter(records, None)), 2)
        self.assertEqual(controls.parse_wevtutil("  "), [])
        single = controls.parse_wevtutil(rendered_event(3076, "2026-12-09T18:00:00Z", "a", "b"))
        self.assertEqual(single[0]["id"], 3076)

    def test_tool_output_decoding(self):
        self.assertEqual(controls.decode_tool_output("<Events/>".encode("utf-16")), "<Events/>")
        self.assertEqual(controls.decode_tool_output("<Events/>".encode("utf-16-le")), "<Events/>")
        self.assertEqual(controls.decode_tool_output(b"plain"), "plain")


class EngagementTest(unittest.TestCase):
    """The uncounted probes after the in-place switch (controls.engage)."""

    def run_engage(self, outcomes, **bounds):
        clock = {"now": 0.0}
        probes = iter(outcomes)
        calls = []

        def probe():
            return next(probes)

        def sleep(seconds):
            clock["now"] += seconds

        result = controls.engage(probe, reapply=lambda: calls.append("reapply") or {"refresh_on": 0},
                                 refresh=lambda: calls.append("refresh") or {"exit": 0},
                                 sleep=sleep, clock=lambda: clock["now"], **bounds)
        return result, calls

    def test_the_first_blocked_probe_ends_the_wait(self):
        ran = {"outcome": "exit", "exit": 3221225595}
        blocked = {"outcome": "blocked", "winerror": 4551}
        result, calls = self.run_engage([ran, ran, blocked], interval=10)
        self.assertTrue(result["engaged"])
        self.assertEqual(result["seconds"], 20.0)
        self.assertEqual(len(result["probes"]), 3)
        self.assertEqual(calls, [])

    def test_it_reapplies_once_refreshes_once_and_gives_up_at_the_bound(self):
        ran = {"outcome": "exit", "exit": 3221225595}
        result, calls = self.run_engage([ran] * 30, timeout=180, interval=10, reapply_after=60, refresh_after=120)
        self.assertFalse(result["engaged"])
        self.assertEqual(calls, ["reapply", "refresh"])
        self.assertEqual([action["t"] for action in result["actions"]], [60.0, 120.0])
        self.assertEqual(result["probes"][-1]["t"], 180.0)

    def test_another_win32_error_is_not_engagement(self):
        other = {"outcome": "blocked", "winerror": 4556}  # blocked, but not the 4551 a control requires
        result, _ = self.run_engage([other, {"outcome": "blocked", "winerror": 4551}], interval=10)
        self.assertEqual(result["seconds"], 10.0)

    def test_the_switch_lines_show_probes_and_diagnostics(self):
        lines = controls.sac_lines({
            "action": "on", "at": "2026-12-10T00:00:00Z", "state_before": 0, "state_after": 1,
            "engagement": {"engaged": True, "seconds": 20.0, "actions": [],
                           "probes": [{"t": 0.0, "outcome": "exit"}, {"t": 10.0, "outcome": "blocked", "winerror": 4551}]},
            "diagnostics_before": {"uptime_seconds": 300.0, "os": {"UBR": 7171}, "services": {"AppIDSvc": "STOPPED"}},
            "events": {"counts": {3099: 3}}})
        text = "\n".join(lines)
        self.assertIn("engaged=True after 20.0 s; probes 0.0s:exit, 10.0s:BLOCKED", text)
        self.assertIn("'AppIDSvc': 'STOPPED'", text)
        self.assertIn("{3099: 3}", text)


class ActivationTest(unittest.TestCase):
    """3099 as run 48385635762 logged it when real Smart App Control came into force."""

    @staticmethod
    def activated(time: str, name: str) -> str:
        fields = "".join(f'<Data Name="{k}">{v}</Data>' for k, v in (
            ("PolicyNameLength", str(len(name))), ("PolicyNameBuffer", name),
            ("PolicyGUID", "{0283ac0f-fff1-49ae-ada1-8a933130cad6}"), ("Status", "0x0")))
        return ('<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><System>'
                f'<EventID>3099</EventID><TimeCreated SystemTime="{time}"/></System><EventData>{fields}</EventData>'
                f'<RenderingInfo Culture="en-US"><Message>Refreshed and activated Code Integrity policy {name}</Message>'
                '</RenderingInfo></Event>')

    def test_only_a_later_activation_of_the_desktop_policy_counts(self):
        records = controls.parse_wevtutil("<Events>"
                                          + self.activated("2026-12-09T19:00:00.0000000Z", "VerifiedAndReputableDesktop")
                                          + self.activated("2026-12-09T19:29:59.3264145Z",
                                                           "VerifiedAndReputableDesktopTestSupplemental")
                                          + self.activated("2026-12-09T19:29:59.3264065Z", "VerifiedAndReputableDesktop")
                                          + "</Events>")
        found = controls.activation_event(records, "2026-12-09T19:29:58.648620Z")
        self.assertEqual(found, {"time": "2026-12-09T19:29:59.3264065Z", "policy": "VerifiedAndReputableDesktop"})
        self.assertIsNone(controls.activation_event(records, "2026-12-09T19:30:00Z"))


class RoundsAndTreesTest(unittest.TestCase):
    def test_rounds_stop_at_the_first_that_bites_and_keep_the_history(self):
        from unittest import mock

        blocked = {"outcome": "blocked", "winerror": 4551}
        outcomes = iter([
            {"controls": [{"outcome": "exit", "exit": 0}, blocked, {"outcome": "loaded"}], "bites": False},
            {"controls": [blocked, blocked, blocked], "bites": True},
            {"controls": [], "bites": False},
        ])
        with mock.patch.object(controls, "negative_controls", side_effect=lambda *a, **k: next(outcomes)), \
                mock.patch("time.sleep") as slept:
            result = controls.negative_rounds(Path("rt"), Path("w"), [], rounds=4, interval=15)
        self.assertTrue(result["bites"])
        self.assertEqual(len(result["rounds"]), 2)
        self.assertFalse(result["rounds"][0]["bites"])
        self.assertEqual(slept.call_count, 1)

    def test_a_tree_without_an_image_list_or_required_images_fails(self):
        good = {"imports": [{"ok": True}], "must_load": [{"result": "loaded"}]}
        self.assertTrue(controls.tree_ok(good, 1))
        self.assertFalse(controls.tree_ok({**good, "images_error": "OSError: ctypes blocked"}, 1))
        self.assertFalse(controls.tree_ok({"imports": [{"ok": True}], "must_load": []}, 0))
        self.assertFalse(controls.tree_ok({**good, "must_load": [{"result": "blocked"}]}, 1))
        self.assertFalse(controls.tree_ok({**good, "imports": [{"ok": False}]}, 1))
        self.assertFalse(controls.tree_ok(good, 2))


class MustLoadTest(unittest.TestCase):
    def test_must_load_is_probe_plus_observed_under_the_root_without_exes(self):
        probe = [RUNTIME + r"\code4me2-agent.exe", RUNTIME + r"\python313.dll", RUNTIME + r"\lib\rpds\rpds.pyd",
                 r"C:\Windows\System32\kernel32.dll", RUNTIME + "-other\\x.dll"]
        observed = [RUNTIME.upper() + r"\LIB\JITER\JITER.PYD", PROXY + r"\platforms\windows-x64\python313.dll"]
        required = controls.must_load(RUNTIME, probe, observed)
        self.assertEqual(len(required), 3)
        self.assertNotIn(RUNTIME + r"\code4me2-agent.exe", required)
        self.assertNotIn(r"C:\Windows\System32\kernel32.dll", required)
        self.assertTrue(all("-other" not in path for path in required))

    def test_observed_modules_come_from_the_plain_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.json"
            report.write_text(json.dumps({"loaded_modules": {"proxy": ["a"], "agent": ["b", "c"], "errors": {}}}),
                              encoding="utf-8")
            self.assertEqual(controls.observed_modules(report), {"proxy": ["a"], "agent": ["b", "c"]})
            self.assertEqual(controls.observed_modules(Path(temporary) / "missing.json"), {})
            self.assertEqual(controls.observed_modules(None), {})


class EventJudgementTest(unittest.TestCase):
    def setUp(self):
        self.provenance = {"files": [{
            "root": "runtime", "relative": "lib/jiter/jiter.cp313-win_amd64.pyd",
            "path": RUNTIME + r"\lib\jiter\jiter.cp313-win_amd64.pyd", "sha256": "ab" * 32,
            "wheel": "jiter-0.13.0-cp313-cp313-win_amd64.whl", "signature_status": "NotSigned"}]}

    def records(self, *events):
        return controls.parse_wevtutil("<Events>" + "".join(events) + "</Events>")

    def test_a_shipped_block_names_its_wheel_and_hash(self):
        records = self.records(
            rendered_event(3077, "2026-12-09T18:00:00Z", device(RUNTIME + r"\lib\jiter\jiter.cp313-win_amd64.pyd"),
                           device(RUNTIME + r"\code4me2-agent.exe"), "VerifiedAndReputableDesktop"),
            rendered_event(3077, "2026-12-09T18:00:01Z", device(r"C:\c4m-appcontrol\sac\neg-1.pyd"),
                           device(RUNTIME + r"\code4me2-agent.exe"), "VerifiedAndReputableDesktop"))
        events, lines = controls.judge_events(records, [RUNTIME, PROXY], r"C:\c4m-appcontrol", self.provenance)
        self.assertEqual([event["class"] for event in events], ["shipped", "control"])
        text = "\n".join(lines)
        self.assertIn("wheel=jiter-0.13.0-cp313-cp313-win_amd64.whl", text)
        self.assertIn("sha256=" + "ab" * 32, text)
        self.assertIn("blocked by policy VerifiedAndReputableDesktop", text)
        self.assertEqual(events[0]["shipped"]["wheel"], "jiter-0.13.0-cp313-cp313-win_amd64.whl")

    def test_a_block_the_self_check_retry_recovered_is_listed_but_not_offending(self):
        # Run 48436407464: real SAC refused pywintypes313.dll at the first self-check; the next
        # process loaded it. The runtime's self-check now retries and lists it under ``retried``.
        dll = RUNTIME + r"\pywintypes313.dll"
        prepare = {"self_check": {"document": {"status": "ok", "retried": [
            {"module": "pywintypes", "file": dll, "winerror": 4551, "loaded_on_retry": True, "waited_seconds": 2.0}]}}}
        records = self.records(
            rendered_event(3077, "2026-12-10T00:10:57Z", device(dll), device(RUNTIME + r"\code4me2-agent.exe"),
                           "VerifiedAndReputableDesktop"),
            rendered_event(3077, "2026-12-10T00:10:58Z", device(RUNTIME + r"\lib\jiter\jiter.cp313-win_amd64.pyd"),
                           device(RUNTIME + r"\code4me2-agent.exe"), "VerifiedAndReputableDesktop"))
        recovered = controls.recovered_files([prepare])
        events, lines = controls.judge_events(records, [RUNTIME, PROXY], r"C:\c4m-appcontrol", self.provenance,
                                              recovered)
        self.assertEqual([event["class"] for event in events], [controls.RECOVERED, "shipped"])
        self.assertEqual([event["file"] for event in controls.ci_events.offending(events)], [device(
            RUNTIME + r"\lib\jiter\jiter.cp313-win_amd64.pyd")])  # a lasting block still offends
        text = "\n".join(lines)
        self.assertIn("the self-check's retry then loaded (2.0 s later, module pywintypes)", text)
        # Only a retry that loaded counts; a lasting refusal under ``failures`` does not.
        lasting = {"self_check": {"document": {"retried": [{"file": dll, "loaded_on_retry": False}]}}}
        self.assertEqual(controls.recovered_files([lasting, {}, None]), {})

    def test_controls_only_is_clean(self):
        records = self.records(rendered_event(3077, "2026-12-09T18:00:01Z", device(r"C:\c4m-appcontrol\sac\neg.exe"),
                                              device(r"C:\Windows\System32\cmd.exe")))
        events, lines = controls.judge_events(records, [RUNTIME, PROXY], r"C:\c4m-appcontrol", None)
        self.assertFalse(any(line.startswith("::error::") for line in lines))
        self.assertEqual(events[0]["class"], "control")

    def test_describe_file_falls_back_to_hashing(self):
        described = controls.describe_file(RUNTIME + r"\lib\jiter\jiter.cp313-win_amd64.pyd", self.provenance)
        self.assertEqual(described["wheel"], "jiter-0.13.0-cp313-cp313-win_amd64.whl")
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp, True)
        (temp / "x.dll").write_bytes(b"abc")
        fallback = controls.describe_file(str(temp / "x.dll"), None)
        self.assertEqual(fallback["sha256"], provenance.sha256_file(temp / "x.dll"))
        self.assertIsNone(fallback["wheel"])


class ProbeTest(unittest.TestCase):
    """probe_natives.py runs inside the shipped launchers with -I: run it the same way here."""

    def run_probe(self, *arguments):
        import subprocess

        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "nested" / "probe.json"
            result = subprocess.run([sys.executable, "-I", "-B", str(controls.PROBE), *arguments, "--out", str(out)],
                                    capture_output=True, text=True, timeout=120)
            document = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else None
        return result, document

    def test_imports_are_recorded_one_by_one(self):
        result, document = self.run_probe("import", "--modules", "json,c4m_not_a_module")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([(item["module"], item["ok"]) for item in document["imports"]],
                         [("json", True), ("c4m_not_a_module", False)])
        self.assertFalse(document["imports"][1]["blocked"])

    def test_a_flag_before_out_keeps_out(self):
        # --self-check-modules takes no value: --out after it must still be honoured.
        result, document = self.run_probe("import", "--self-check-modules")
        self.assertIsNotNone(document, result.stderr)
        self.assertEqual(document["mode"], "import")


GITHUB_HOSTED = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}


class EphemeralRunnerGuardTest(unittest.TestCase):
    """`sac on|off` must never switch Smart App Control on somebody's own PC."""

    def run_sac(self, action, environ, *extra):
        from unittest import mock

        clean = {key: value for key, value in os.environ.items() if key not in ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT")}
        document = {"action": action, "at": controls.utc_now(), "state_before": 0, "state_after": 1, "ok": True,
                    "policies_before": [], "policies_after": [], "active_before": False, "active_after": True,
                    "activation": {"seen": True, "time": "t"}}
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.dict(os.environ, {**clean, **environ}, clear=True), \
                mock.patch.object(controls, "sac_switch", return_value=document) as switch, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = controls.main(["sac", action, "--out", str(Path(temporary) / "switch.json"), *extra])
        return code, switch, stderr.getvalue()

    def test_only_an_ephemeral_github_hosted_runner_counts(self):
        self.assertTrue(controls.ephemeral_runner(GITHUB_HOSTED))
        for environ in ({}, {"GITHUB_ACTIONS": "true"}, {"RUNNER_ENVIRONMENT": "github-hosted"},
                        {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"},
                        {"GITHUB_ACTIONS": "false", "RUNNER_ENVIRONMENT": "github-hosted"}):
            with self.subTest(environ=environ):
                self.assertFalse(controls.ephemeral_runner(environ))
                self.assertIn("REFUSED", controls.refusal("sac on", False, environ))
                self.assertIsNone(controls.refusal("sac on", True, environ))
        self.assertIsNone(controls.refusal("sac off", False, GITHUB_HOSTED))

    def test_the_switch_refuses_outside_a_runner_and_never_touches_the_machine(self):
        for action in ("on", "off"):
            for environ in ({}, {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"}):
                with self.subTest(action=action, environ=environ):
                    code, switch, stderr = self.run_sac(action, environ)
                    self.assertEqual(code, 3)
                    switch.assert_not_called()
                    self.assertIn(controls.THROWAWAY_VM_FLAG, stderr)

    def test_the_switch_runs_on_a_runner_or_with_the_loud_override(self):
        code, switch, _ = self.run_sac("on", GITHUB_HOSTED)
        self.assertEqual(code, 0)
        switch.assert_called_once_with("on", None, None, 180.0)
        code, switch, stderr = self.run_sac("off", {}, controls.THROWAWAY_VM_FLAG)
        self.assertEqual(code, 0)
        switch.assert_called_once_with("off", None, None, 180.0)
        self.assertIn("WARNING", stderr)

    def test_status_only_reads_and_is_never_refused(self):
        code, switch, _ = self.run_sac("status", {})
        self.assertEqual(code, 0)
        switch.assert_called_once_with("status", None, None, 180.0)

    def test_the_switch_exports_what_it_saw(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            code, _, _ = self.run_sac("on", {**GITHUB_HOSTED, "GITHUB_OUTPUT": str(output)}, "--github-output")
            self.assertEqual(code, 0)
            self.assertEqual(output.read_text(encoding="utf-8").splitlines(),
                             ["active_after=true", "activation_seen=true", "engaged=false"])


VERSION = "0.0.8-rc.1"
OK_SELF_CHECK = f"print('{{\"status\": \"ok\", \"code\": \"ok\", \"runtime_version\": \"{VERSION}\"}}')\n"


class PrepareTest(unittest.TestCase):
    """The study's Prepare path: argv, stdin closed, the plugin's bounds and verdict, wall-clock durations."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp, True)

    def script(self, name, body):
        path = self.temp / name
        path.write_text("import json, sys, time\n" + body, encoding="utf-8")
        return [sys.executable, "-I", str(path)]

    def check(self, runtime, proxy=None, *, windows=False, ceiling=30, expected_version=VERSION):
        proxy = proxy or self.script("proxy.py", "pass\n")
        return controls.prepare_checks(runtime, proxy, windows=windows, expected_version=expected_version,
                                       ceiling=ceiling)

    def test_the_bounds_are_the_plugins(self):
        # ManagedRuntimeInstaller.selfCheckTimeoutMs / ProcessProxyPreflight.defaultTimeoutMs.
        self.assertEqual(controls.SELF_CHECK_BOUND_SECONDS, {True: 60.0, False: 20.0})
        self.assertEqual(controls.PREFLIGHT_BOUND_SECONDS, {True: 60.0, False: 30.0})
        plugin = E2E.parent.parent / "code4me2" / "src" / "main" / "kotlin" / "me" / "code4me"
        installer = plugin / "services" / "agent" / "ManagedRuntimeInstaller.kt"
        preflight = plugin / "research" / "proxy" / "ProxyPreflight.kt"
        if not installer.is_file() or not preflight.is_file():
            self.skipTest("the plugin repository is not checked out beside this one")
        self.assertIn("fun selfCheckTimeoutMs(windows: Boolean): Long = if (windows) 60_000L else 20_000L",
                      installer.read_text(encoding="utf-8"))
        text = preflight.read_text(encoding="utf-8")
        self.assertIn("fun defaultTimeoutMs(windows: Boolean): Long = if (windows) 60_000L else 30_000L", text)
        self.assertIn('const val HELP_FLAG: String = "--help"', text)

    def test_both_commands_run_with_stdin_closed_and_their_flags(self):
        # A child that waits for stdin would hang here if stdin were inherited or left open.
        runtime = self.script("runtime.py", "data = sys.stdin.read()\n"
                                            "print('warning first')\n"
                                            "print(json.dumps({'status': 'ok', 'code': 'ok', 'argv': sys.argv[1:], "
                                            f"'stdin': len(data), 'runtime_version': '{VERSION}'}}))\n")
        proxy = self.script("proxy.py", "data = sys.stdin.read()\n"
                                        "sys.stderr.write('stderr is merged %d %s\\n' % (len(data), sys.argv[1:]))\n")
        result = self.check([*runtime, "--from-descriptor"], proxy, windows=True, ceiling=60)
        check, preflight = result["self_check"], result["proxy_preflight"]
        self.assertTrue(result["ok"], result)
        self.assertEqual(check["document"]["argv"], ["--from-descriptor", "--self-check"])
        self.assertEqual(check["document"]["stdin"], 0)
        self.assertEqual(check["argv"][-1], "--self-check")
        self.assertEqual((check["runtime_version"], check["expected_version"], check["failure"]), (VERSION, VERSION, None))
        self.assertEqual(preflight["argv"][-1], "--help")
        self.assertIn("stderr is merged 0 ['--help']", preflight["output_tail"])
        self.assertEqual((check["bound_seconds"], preflight["bound_seconds"]), (60.0, 60.0))
        self.assertIsInstance(check["seconds"], float)
        self.assertLess(check["seconds"], 60)
        posix = self.check(runtime, proxy, windows=False, ceiling=60)
        self.assertEqual((posix["self_check"]["bound_seconds"], posix["proxy_preflight"]["bound_seconds"]),
                         (20.0, 30.0))

    def test_slower_than_the_plugins_bound_fails_with_its_real_duration(self):
        from unittest import mock

        runtime = self.script("runtime.py", OK_SELF_CHECK)
        bounds = {True: 0.0, False: 0.0}
        with mock.patch.dict(controls.SELF_CHECK_BOUND_SECONDS, bounds):
            result = self.check(runtime, windows=True, ceiling=60)
        check = result["self_check"]
        self.assertFalse(result["ok"])
        self.assertFalse(check["ok"])
        self.assertEqual((check["outcome"], check["exit"]), ("exit", 0))  # it finished, only too late
        self.assertTrue(check["over_bound"])
        self.assertEqual(check["failure"], controls.SELF_CHECK_TIMED_OUT)  # the plugin would have killed it
        self.assertTrue(result["proxy_preflight"]["ok"])
        lines = controls.prepare_lines(result)
        self.assertTrue(any(line.startswith("::error::runtime self-check") and "Prepare would have killed it" in line
                            for line in lines), lines)
        self.assertTrue(any(line.startswith("(informational) ") for line in controls.prepare_lines(result, True)))

    def test_a_hang_is_cut_at_the_ceiling_and_fails(self):
        from unittest import mock

        runtime = self.script("runtime.py", "time.sleep(30)\n")
        with mock.patch.dict(controls.SELF_CHECK_BOUND_SECONDS, {False: 1.5}):
            result = self.check(runtime, ceiling=0.5)
        check = result["self_check"]
        self.assertEqual(check["ceiling_seconds"], 1.5)  # never below the plugin's own bound
        self.assertEqual(check["outcome"], "timeout")
        self.assertTrue(check["over_bound"] or check["seconds"] >= 1.5)
        self.assertEqual(check["failure"], controls.SELF_CHECK_TIMED_OUT)
        self.assertFalse(result["ok"])

    def test_failures_the_plugin_refuses(self):
        blocked = self.script("blocked.py", "print('{\"status\": \"failed\", \"code\": \"application_control_blocked\"}')\n")
        failing = self.script("failing.py", "sys.exit(3)\n")
        ok_runtime = self.script("runtime.py", OK_SELF_CHECK)
        ok_proxy = self.script("proxy.py", "pass\n")
        result = self.check(blocked, ok_proxy)
        self.assertTrue(result["self_check"]["application_control"])
        self.assertEqual(result["self_check"]["failure"], controls.SELF_CHECK_BLOCKED)
        self.assertFalse(result["ok"])
        result = self.check(ok_runtime, failing)
        self.assertTrue(result["self_check"]["ok"], result)
        self.assertEqual(result["proxy_preflight"]["exit"], 3)
        self.assertFalse(result["proxy_preflight"]["ok"])
        missing = self.check([str(self.temp / "missing.exe")], ok_proxy)
        self.assertEqual(missing["self_check"]["outcome"], "error")
        self.assertIn("could not start", missing["self_check"]["failure"])
        self.assertFalse(missing["ok"])

    def test_a_self_check_of_another_version_or_without_a_result_fails_as_in_the_plugin(self):
        # PackagedAgentInstaller.validate passes the release's version: selfCheckVerdict then needs a
        # result whose runtime_version equals it, or every participant's Prepare fails.
        other = self.script("other.py", "print(json.dumps({'status': 'ok', 'code': 'ok', 'runtime_version': '0.0.7'}))\n")
        result = self.check(other)
        self.assertEqual((result["self_check"]["exit"], result["self_check"]["runtime_version"]), (0, "0.0.7"))
        self.assertEqual(result["self_check"]["failure"], controls.SELF_CHECK_VERSION_MISMATCH)
        self.assertFalse(result["self_check"]["ok"])
        self.assertFalse(result["ok"])
        self.assertTrue(any("does not match the study release" in line and line.startswith("::error::")
                            for line in controls.prepare_lines(result)))
        for name, body in (("silent.py", "pass\n"), ("prose.py", "print('all good, no JSON here')\n"),
                           ("unversioned.py", "print(json.dumps({'status': 'ok', 'code': 'ok'}))\n")):
            with self.subTest(name=name):
                result = self.check(self.script(name, body))
                self.assertEqual(result["self_check"]["exit"], 0)
                expected = controls.SELF_CHECK_VERSION_MISMATCH if name == "unversioned.py" else controls.SELF_CHECK_NO_RESULT
                self.assertEqual(result["self_check"]["failure"], expected)
                self.assertFalse(result["ok"])
        with self.assertRaises(ValueError):
            self.check(self.script("runtime.py", OK_SELF_CHECK), expected_version="")

    def test_the_verdict_mirrors_self_check_verdict(self):
        verdict = controls.self_check_verdict
        ok = json.dumps({"code": "ok", "runtime_version": VERSION})
        self.assertIsNone(verdict(0, ok, "", VERSION))
        self.assertIsNone(verdict(0, "warning\n" + ok + "\n", "noise", VERSION))
        self.assertIsNone(verdict(0, "no json", "", None))  # the non-study path checks no version
        self.assertEqual(verdict(0, json.dumps({"code": "application_control_blocked"}), "", VERSION),
                         controls.SELF_CHECK_BLOCKED)
        for text in ("DLL load failed while importing _rust: An Application Control policy has blocked this file.",
                     "OSError: [WinError 4551] x", "DLL load failed with error code 4556 while importing jiter"):
            with self.subTest(text=text):
                self.assertEqual(verdict(1, "", text, VERSION), controls.SELF_CHECK_BLOCKED)
                self.assertEqual(verdict(0, ok, text, VERSION), None)  # text only counts on a failed exit
        self.assertTrue(verdict(2, "", "Traceback: boom", VERSION).startswith(
            "The bundled Code4Me runtime self-check failed: Traceback: boom"))
        self.assertEqual(verdict(0, json.dumps({"runtime_version": 8}), "", "8"), controls.SELF_CHECK_VERSION_MISMATCH)

    def test_the_self_check_result_is_found_as_the_plugin_finds_it(self):
        self.assertEqual(controls.self_check_result('{"code": "ok"}'), {"code": "ok"})
        self.assertEqual(controls.self_check_result('warn\n{"code": "a"}\n{"code": "b"}\ntrailing'), {"code": "b"})
        self.assertIsNone(controls.self_check_result("no json at all"))

    def test_the_plugin_verdict_texts_are_the_plugins(self):
        installer = (E2E.parent.parent / "code4me2" / "src" / "main" / "kotlin" / "me" / "code4me" / "services" / "agent"
                     / "ManagedRuntimeInstaller.kt")
        if not installer.is_file():
            self.skipTest("the plugin repository is not checked out beside this one")
        text = installer.read_text(encoding="utf-8")
        for message in (controls.SELF_CHECK_TIMED_OUT, controls.SELF_CHECK_NO_RESULT,
                        controls.SELF_CHECK_VERSION_MISMATCH):
            self.assertIn(f'"{message}"', text)
        self.assertIn('if (version != expectedVersion) "The installed agent version does not match', text)

    def test_prepare_resolves_the_commands_on_any_os(self):
        from chain import launch

        os_name, arch = launch.host_os(), launch.host_arch()
        runtime = self.temp / "runtime"
        runtime.mkdir()
        executable = runtime / launch.agent_executable_name(os_name)
        executable.write_bytes(b"agent")
        (runtime / launch.LAUNCH_DESCRIPTOR).write_text(json.dumps({"schema_version": 1, "args": ["-I", "main.py"]}),
                                                         encoding="utf-8")
        proxy = self.temp / "proxy"
        platform_id = launch.proxy_platform_candidates(os_name, arch)[0]
        entry = f"platforms/{platform_id}/{launch.proxy_executable_name(os_name)}"
        (proxy / entry).parent.mkdir(parents=True)
        (proxy / entry).write_bytes(b"proxy")
        p_os, p_arch = platform_id.split("-", 1)
        (proxy / launch.PROXY_MANIFEST).write_text(json.dumps({
            "schema_version": launch.SUPPORTED_MANIFEST_SCHEMA,
            "platforms": [{"os": p_os, "arch": p_arch, "entrypoint": [entry, "--flag"], "self_contained": True,
                           "files": [{"path": entry, "size": 5, "sha256": launch.sha256_file(proxy / entry)}]}]}),
            encoding="utf-8")
        runtime_argv, proxy_argv = controls.prepare_argvs(runtime, proxy)
        self.assertEqual(runtime_argv, [str(executable), "-I", "main.py"])
        self.assertEqual(proxy_argv, [str(proxy / entry), "--flag"])
        with self.assertRaises(SystemExit):
            controls.prepare_argvs(self.temp / "empty", proxy)

    def test_the_cli_writes_the_report_and_gates(self):
        from unittest import mock

        verdict = {"at": "t", "windows": True, "ok": False,
                   "self_check": {"ok": False, "seconds": 75.2, "bound_seconds": 60.0, "over_bound": True,
                                  "outcome": "exit", "exit": 0, "expected_version": VERSION,
                                  "runtime_version": VERSION},
                   "proxy_preflight": {"ok": True, "seconds": 3.1, "bound_seconds": 60.0, "outcome": "exit", "exit": 0}}
        out = self.temp / "prepare.json"
        argv = ["prepare", "--runtime-root", "r", "--proxy-root", "p", "--expected-version", VERSION, "--out", str(out)]
        with mock.patch.object(controls, "prepare_argvs", return_value=(["rt"], ["px"])), \
                mock.patch.object(controls, "prepare_checks", return_value=verdict) as checks, \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(controls.main(argv), 1)
            self.assertEqual(checks.call_args.kwargs["expected_version"], VERSION)
            self.assertEqual(controls.main(argv + ["--informational"]), 0)
            # An unset CHAIN_RUNTIME_VERSION reaches it as "": refused, never "check no version".
            checks.reset_mock()
            unset = ["prepare", "--runtime-root", "r", "--proxy-root", "p", "--expected-version", "", "--out", str(out)]
            self.assertEqual(controls.main(unset), 2)
            self.assertEqual(controls.main(unset + ["--informational"]), 2)
            checks.assert_not_called()
        self.assertIn("75.2 s wall-clock (plugin bound 60 s", stdout.getvalue())
        self.assertIn(f"runtime_version '{VERSION}', the release's '{VERSION}'", stdout.getvalue())
        self.assertTrue(json.loads(out.read_text(encoding="utf-8"))["informational"])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            controls.main(["prepare", "--runtime-root", "r", "--proxy-root", "p", "--out", str(out)])


class NegativeOutputTest(unittest.TestCase):
    def test_blocked_any_and_its_github_output(self):
        from unittest import mock

        blocked = {"outcome": "blocked", "winerror": 4551}
        self.assertTrue(controls.blocked_any([{"outcome": "exit", "exit": 0}, blocked]))
        self.assertFalse(controls.blocked_any([{"outcome": "exit"}, {"outcome": "blocked", "winerror": 4556}]))
        round_one = {"controls": [{"name": "a", **blocked}, {"name": "b", "outcome": "exit", "exit": 0}], "bites": False}
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.object(controls, "negative_controls", return_value=round_one), \
                mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(temporary) / "output")}), \
                contextlib.redirect_stdout(io.StringIO()):
            code = controls.main(["negative", "--runtime-root", "r", "--work", temporary, "--out",
                                  str(Path(temporary) / "n.json"), "--expect", "report", "--github-output", "bites",
                                  "--github-output-any", "blocked_any"])
            lines = (Path(temporary) / "output").read_text(encoding="utf-8").splitlines()
            document = json.loads((Path(temporary) / "n.json").read_text(encoding="utf-8"))
        self.assertEqual(code, 0)
        self.assertEqual(lines, ["bites=false", "blocked_any=true"])
        self.assertTrue(document["blocked_any"])

    def test_the_stripped_launcher_control_says_what_it_does_not_show(self):
        self.assertIn("does NOT show the real launcher is trusted by its signature", controls.STRIPPED_LAUNCHER_SCOPE)
        source = (E2E / "chain" / "controls.py").read_text(encoding="utf-8")
        self.assertIn('"shows": STRIPPED_LAUNCHER_SCOPE', source)


class CliTest(unittest.TestCase):
    def test_every_subcommand_parses(self):
        for argv in (["negative", "--runtime-root", "r", "--work", "w", "--out", "o", "--expect", "report",
                      "--github-output", "bites", "--github-output-any", "blocked_any"],
                     ["positive", "--runtime-root", "r", "--proxy-root", "p", "--work", "w", "--out", "o",
                      "--informational"],
                     ["prepare", "--runtime-root", "r", "--proxy-root", "p", "--expected-version", "1.0.0",
                      "--out", "o", "--informational"],
                     ["sac", "on", "--out", "o", "--github-env", "--github-output", controls.THROWAWAY_VM_FLAG],
                     ["events", "--since", "2026-12-09T00:00:00Z", "--root", "r", "--out", "o", "--informational"]):
            with self.subTest(argv=argv[0]):
                with self.assertRaises(SystemExit) as raised, contextlib.redirect_stdout(io.StringIO()):
                    controls.main([*argv, "--help"])
                self.assertEqual(raised.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
