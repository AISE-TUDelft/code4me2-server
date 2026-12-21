"""Chain test: the CodeIntegrity event verdict behind ``appcontrol.ps1 report``."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from xml.sax.saxutils import escape

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import ci_events  # noqa: E402

RUNTIME_ROOT = r"C:\Users\runneradmin\AppData\Local\JetBrains\IntelliJIdea2026.2\code4me\runtimes\code4me-agent\0.0.0-chain.7-ab12"
PROXY_ROOT = r"C:\Users\runneradmin\AppData\Local\JetBrains\IntelliJIdea2026.2\code4me\research-proxy\1.2.3"
CONTROLS = r"C:\c4m-appcontrol\controls"
VOLUME = r"\Device\HarddiskVolume3"


def device(path: str) -> str:
    """How CodeIntegrity names a file: the volume device instead of the drive letter."""
    return VOLUME + path[2:]


def message(process: str, file_name: str) -> str:
    return (f"Code Integrity determined that a process ({process}) attempted to load {file_name} that did not "
            "meet the Enterprise signing level requirements or violated code integrity policy "
            "(Policy ID:{2f6b1a2e-0000-4000-8000-000000000001}).")


def event_xml(event_id: int, file_name: str, process: str) -> str:
    """The 3076/3077 EventData layout: %2 File Name and %4 Process Name of the message."""
    fields = [
        ("File Name Length", str(len(file_name))), ("File Name", file_name),
        ("Process Name Length", str(len(process))), ("Process Name", process),
        ("Requested Signing Level", "12"), ("Validated Signing Level", "1"), ("Status", "0xc0e90002"),
        ("SHA256 Hash", "00" * 32), ("PolicyName", "c4m-chain-signed-reputable"),
    ]
    data = "".join(f'<Data Name="{escape(name)}">{escape(value)}</Data>' for name, value in fields)
    return ('<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">'
            '<System><Provider Name="Microsoft-Windows-CodeIntegrity"/>'
            f"<EventID>{event_id}</EventID></System><EventData>{data}</EventData></Event>")


def record(event_id: int, file_name: str, process: str, *, xml: bool = True) -> dict:
    return {
        "id": event_id,
        "time": "2026-12-09T12:00:00.0000000Z",
        "message": message(process, file_name),
        "xml": event_xml(event_id, file_name, process) if xml else "",
    }


RUNTIME_LAUNCHER = device(RUNTIME_ROOT + r"\code4me2-agent.exe")
PWSH = device(r"C:\Program Files\PowerShell\7\pwsh.exe")


class VolumeRelativeTest(unittest.TestCase):
    def test_drive_device_and_extended_prefixes(self):
        expected = r"\users\x\y"
        for path in (r"C:\Users\X\Y", r"C:\Users\X\Y" + "\\", r"\Device\HarddiskVolume12\Users\X\Y",
                     r"\\?\C:\Users\X\Y", r"\??\C:\Users\X\Y", r"\\?\GLOBALROOT\Device\HarddiskVolume3\Users\X\Y",
                     "D:/Users/X/Y", '"C:\\Users\\X\\Y"'):
            self.assertEqual(ci_events.volume_relative(path), expected, path)
        self.assertEqual(ci_events.volume_relative("C:\\"), "")


class ClassifyTest(unittest.TestCase):
    roots = (RUNTIME_ROOT, PROXY_ROOT)

    def classify(self, item: dict) -> dict:
        return ci_events.classify(item, self.roots, CONTROLS)

    def test_pyd_control_loaded_by_the_runtime_launcher_is_not_a_shipped_block(self):
        # The reviewer's case: the message names the runtime root (as the process),
        # but the blocked file is the never-seen .pyd under the controls directory.
        item = record(3077, device(CONTROLS + r"\neg-1a2b3c4d.pyd"), RUNTIME_LAUNCHER)
        self.assertIn(ci_events.volume_relative(RUNTIME_ROOT), ci_events.volume_relative(item["message"]))
        event = self.classify(item)
        self.assertEqual((event["class"], event["file_source"]), (ci_events.CONTROL, "xml"))
        self.assertEqual(event["process"], RUNTIME_LAUNCHER)
        self.assertEqual(ci_events.offending([event]), [])

    def test_exe_control_started_by_pwsh(self):
        event = self.classify(record(3077, device(CONTROLS + r"\neg-9f8e7d6c.exe"), PWSH))
        self.assertEqual(event["class"], ci_events.CONTROL)

    def test_blocked_shipped_files_fail(self):
        runtime_pyd = device(RUNTIME_ROOT + r"\Lib\site-packages\_cffi_backend.cp313-win_amd64.pyd")
        proxy_dll = device(PROXY_ROOT + r"\platforms\windows-x64\python313.dll")
        events = [self.classify(record(3077, runtime_pyd, RUNTIME_LAUNCHER)),
                  self.classify(record(3077, proxy_dll, device(PROXY_ROOT + r"\platforms\windows-x64\telemetry-acp-proxy.exe")))]
        self.assertEqual([event["class"] for event in events], [ci_events.SHIPPED, ci_events.SHIPPED])
        self.assertEqual(len(ci_events.offending(events)), 2)

    def test_the_launcher_itself_blocked_fails(self):
        event = self.classify(record(3077, RUNTIME_LAUNCHER, PWSH))
        self.assertEqual(ci_events.offending([event]), [event])

    def test_audit_events_never_fail(self):
        event = self.classify(record(3076, device(RUNTIME_ROOT + r"\x.pyd"), RUNTIME_LAUNCHER))
        self.assertEqual(event["class"], ci_events.SHIPPED)
        self.assertEqual(ci_events.offending([event]), [])

    def test_sibling_directory_with_a_common_prefix_is_not_under_the_root(self):
        sibling = device(RUNTIME_ROOT + r"cd\x.pyd")  # ...0.0.0-chain.7-ab12cd, another version
        self.assertEqual(self.classify(record(3077, sibling, PWSH))["class"], ci_events.OTHER)

    def test_other_files_are_reported_not_failed(self):
        event = self.classify(record(3077, device(r"C:\Temp\setup.exe"), PWSH))
        self.assertEqual(event["class"], ci_events.OTHER)
        self.assertEqual(ci_events.offending([event]), [])

    def test_message_fallback_takes_the_file_not_the_process(self):
        item = record(3077, device(CONTROLS + r"\neg-1a2b3c4d.pyd"), RUNTIME_LAUNCHER, xml=False)
        event = self.classify(item)
        self.assertEqual((event["class"], event["file_source"]), (ci_events.CONTROL, "message"))
        self.assertEqual(event["process"], RUNTIME_LAUNCHER)
        shipped = self.classify(record(3077, RUNTIME_LAUNCHER, PWSH, xml=False))
        self.assertEqual((shipped["class"], shipped["file_source"]), (ci_events.SHIPPED, "message"))

    def test_unparsed_message_is_judged_whole_but_controls_win(self):
        control = {"id": 3077, "message": f"blocked {device(CONTROLS)}\\neg.pyd via {RUNTIME_LAUNCHER}", "xml": "<bad"}
        shipped = {"id": 3077, "message": f"blocked {RUNTIME_LAUNCHER}", "xml": ""}
        self.assertEqual(self.classify(control)["class"], ci_events.CONTROL)
        self.assertEqual(self.classify(shipped)["class"], ci_events.SHIPPED)
        self.assertEqual(self.classify(shipped)["file_source"], "unparsed")


class MainTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp, True)

    def run_main(self, records, *extra):
        events = self.temp / "events.json"
        # PowerShell may write a BOM; the classifier must not care.
        events.write_text("\ufeff" + json.dumps(records), encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = ci_events.main(["--events", str(events), "--root", RUNTIME_ROOT, "--root", PROXY_ROOT,
                                   "--controls", CONTROLS, *extra])
        return code, output.getvalue()

    def test_controls_only_pass_and_the_verdict_is_written(self):
        out = self.temp / "out" / "codeintegrity-events.json"
        records = [record(3077, device(CONTROLS + r"\neg-1.exe"), PWSH),
                   record(3077, device(CONTROLS + r"\neg-2.pyd"), RUNTIME_LAUNCHER),
                   {"id": 3099, "time": "t", "message": "policy loaded", "xml": ""},
                   {"id": 3089, "time": "t", "message": "signature", "xml": ""}]
        code, printed = self.run_main(records, "--out", str(out))
        self.assertEqual(code, 0, printed)
        self.assertIn("3077 on negative controls (expected blocks): 2", printed)
        self.assertNotIn("::error::", printed)
        written = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual([event["class"] for event in written[:2]], [ci_events.CONTROL, ci_events.CONTROL])

    def test_a_shipped_block_fails_with_an_annotation(self):
        code, printed = self.run_main([record(3077, RUNTIME_LAUNCHER, PWSH)])
        self.assertEqual(code, 1)
        self.assertIn("::error::3077 on a shipped file", printed)

    def test_no_events_and_a_single_object(self):
        self.assertEqual(self.run_main([])[0], 0)
        self.assertEqual(self.run_main(record(3077, RUNTIME_LAUNCHER, PWSH))[0], 1)

    def test_bad_input_and_whole_volume_roots(self):
        events = self.temp / "bad.json"
        events.write_text("not json", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ci_events.main(["--events", str(events)]), 2)
            events.write_text(json.dumps([record(3077, device(r"C:\Temp\a.exe"), PWSH)]), encoding="utf-8")
            # "C:\" must not make every file a shipped file.
            self.assertEqual(ci_events.main(["--events", str(events), "--root", "C:\\"]), 0)


if __name__ == "__main__":
    unittest.main()
