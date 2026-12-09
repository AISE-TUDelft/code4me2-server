"""Chain test: App Control controls, the SAC switch and the event report (e2e/chain/controls.py)."""
from __future__ import annotations

import contextlib
import io
import json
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


class CliTest(unittest.TestCase):
    def test_every_subcommand_parses(self):
        for argv in (["negative", "--runtime-root", "r", "--work", "w", "--out", "o", "--expect", "report",
                      "--github-output", "bites"],
                     ["positive", "--runtime-root", "r", "--proxy-root", "p", "--work", "w", "--out", "o",
                      "--informational"],
                     ["sac", "on", "--out", "o", "--github-env"],
                     ["events", "--since", "2026-12-09T00:00:00Z", "--root", "r", "--out", "o", "--informational"]):
            with self.subTest(argv=argv[0]):
                with self.assertRaises(SystemExit) as raised, contextlib.redirect_stdout(io.StringIO()):
                    controls.main([*argv, "--help"])
                self.assertEqual(raised.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
