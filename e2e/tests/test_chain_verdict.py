"""Chain test: the Windows chain job's verdict (e2e/chain/verdict.py) and its workflow wiring."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List
from unittest import mock

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import verdict  # noqa: E402

WORKFLOW = E2E.parent / ".github" / "workflows" / "windows-chain.yml"


def steps(**outcomes: str) -> Dict[str, Dict[str, object]]:
    document: Dict[str, Dict[str, object]] = {}
    for key, value in outcomes.items():
        name = key.replace("_", "-")
        outputs = {}
        if value.startswith("bites:"):
            value, outputs = "success", {"bites": value.split(":", 1)[1]}
        elif value.startswith("cloud:"):
            value, outputs = "success", {"cloud": value.split(":", 1)[1]}
        document[name] = {"outcome": value, "conclusion": "success", "outputs": outputs}
    return document


ALL_CUSTOM = dict(plain="success", provenance="success", rep_enable="success", rep_negative="success",
                  rep_positive="failure", pin="success", pin_negative="success", pin_positive="success",
                  pin_chain="success", pin_events="success")


class GateTest(unittest.TestCase):
    def test_custom_gates_and_informational_reputation(self):
        required, bites = verdict.gates("custom", steps(**ALL_CUSTOM))
        self.assertIsNone(bites)
        self.assertNotIn("rep-positive", required)  # pure ISG on this image is informational
        self.assertEqual(verdict.failed_gates("custom", steps(**ALL_CUSTOM)), [])
        self.assertEqual(verdict.failed_gates("custom", steps(**{**ALL_CUSTOM, "pin_chain": "failure"})), ["pin-chain"])
        self.assertEqual(verdict.failed_gates("custom", steps(**{**ALL_CUSTOM, "plain": "failure"})), ["plain"])

    def test_reputation_gates_only_with_cloud_protection_on(self):
        cloud = steps(**{**ALL_CUSTOM, "defender": "cloud:true", "rep_chain": "success", "rep_events": "success"})
        required, _ = verdict.gates("custom", cloud)
        self.assertEqual([step for step in required if step.startswith("rep-")],
                         ["rep-enable", "rep-negative", "rep-positive", "rep-chain", "rep-events"])
        self.assertEqual(verdict.failed_gates("custom", cloud), ["rep-positive"])
        cloud["rep-positive"]["outcome"] = "success"
        self.assertEqual(verdict.failed_gates("custom", cloud), [])
        off = steps(**{**ALL_CUSTOM, "defender": "cloud:false"})
        self.assertNotIn("rep-chain", verdict.gates("custom", off)[0])
        self.assertEqual(verdict.failed_gates("custom", off), [])

    def test_a_skipped_gate_fails(self):
        self.assertIn("pin-events", verdict.failed_gates("custom", steps(**{**ALL_CUSTOM, "pin_events": "skipped"})))
        self.assertIn("pin-events", verdict.failed_gates("custom", {k: v for k, v in steps(**ALL_CUSTOM).items()
                                                                    if k != "pin-events"}))

    def test_sac_that_bites_gates_on_the_sac_stages(self):
        document = steps(plain="success", provenance="success", sac_on="success", sac_negative="bites:true",
                         sac_positive="success", sac_chain="success", sac_events="success", sac_confirm="success")
        required, bites = verdict.gates("sac", document)
        self.assertTrue(bites)
        self.assertIn("sac-chain", required)
        self.assertNotIn("pin-chain", required)
        self.assertEqual(verdict.failed_gates("sac", document), [])
        document["sac-positive"]["outcome"] = "failure"
        self.assertEqual(verdict.failed_gates("sac", document), ["sac-positive"])
        document["sac-positive"]["outcome"] = "success"
        document["sac-confirm"]["outcome"] = "failure"  # enforcement must hold until after the chat
        self.assertEqual(verdict.failed_gates("sac", document), ["sac-confirm"])

    def test_sac_that_does_not_bite_falls_back_to_the_custom_gates(self):
        document = steps(sac_on="success", sac_negative="bites:false", **ALL_CUSTOM)
        required, bites = verdict.gates("sac", document)
        self.assertFalse(bites)
        self.assertIn("pin-chain", required)
        self.assertNotIn("sac-chain", required)
        self.assertEqual(verdict.failed_gates("sac", document), [])

    def test_a_crashed_switch_fails_even_with_a_green_fallback(self):
        document = steps(sac_on="failure", **ALL_CUSTOM)
        self.assertIn("sac-on", verdict.failed_gates("sac", document))
        self.assertIn("sac-negative", verdict.failed_gates("sac", document))


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp, True)
        (self.temp / "plain").mkdir()
        (self.temp / "plain" / "report.json").write_text(json.dumps({"result": "PASS", "assertions": [
            {"name": "initialize.ok", "status": "PASS"}, {"name": "tool.cmd_shim", "status": "PASS"},
            {"name": "end.hard_kill", "status": "FAIL"}, {"name": "setup.workspace", "status": "INFO"}]}),
            encoding="utf-8")
        (self.temp / "pinned").mkdir()
        (self.temp / "pinned" / "negative.json").write_text(json.dumps({"bites": True, "controls": [
            {"name": "unsigned exe", "outcome": "blocked", "winerror": 4551}]}), encoding="utf-8")
        (self.temp / "reputation").mkdir()
        (self.temp / "reputation" / "controls.json").write_text(json.dumps({
            "ok": False, "self_check": {"document": {"code": "application_control_blocked", "status": "failed"}},
            "trees": {"runtime": {"imports": [{"ok": False}], "must_load": []}},
            "blocked_shipped": [{"tree": "runtime", "via": "import jiter.jiter", "relative": "lib/jiter/jiter.pyd",
                                 "sha256": "ab" * 32, "wheel": "jiter-0.13.0-cp313-cp313-win_amd64.whl"}]}),
            encoding="utf-8")

    def test_summary_names_claims_counts_and_blocked_files(self):
        ok, lines = verdict.summary("custom", "windows-x64-custom", steps(**ALL_CUSTOM), self.temp)
        text = "\n".join(lines)
        self.assertTrue(ok)
        self.assertIn("2 passed, 1 failed, 0 skipped, 1 info", text)
        self.assertIn("failed: end.hard_kill", text)
        self.assertIn("unsigned exe: blocked (Win32 error 4551)", text)
        self.assertNotIn("exit exit", text)
        self.assertIn("jiter-0.13.0-cp313-cp313-win_amd64.whl", text)
        self.assertIn("does NOT prove the cloud reputation", text)
        self.assertIn("**Result: PASS**", text)

    def test_main_writes_the_step_summary_and_fails_on_a_gate(self):
        summary_file = self.temp / "summary.md"
        environment = {"STEPS_JSON": json.dumps(steps(**{**ALL_CUSTOM, "pin_events": "failure"})),
                       "GITHUB_STEP_SUMMARY": str(summary_file)}
        with mock.patch.dict(os.environ, environment), contextlib.redirect_stdout(io.StringIO()):
            code = verdict.main(["--mode", "custom", "--variant", "windows-x64-custom", "--report-dir", str(self.temp)])
        self.assertEqual(code, 1)
        self.assertIn("failed gates: pin-events", summary_file.read_text(encoding="utf-8"))
        self.assertTrue((self.temp / "verdict.md").is_file())


def workflow_steps(job: str) -> List[Dict[str, str]]:
    """The steps of one job: name, id, if, shell, continue-on-error, uses (a line-based reader, no YAML library)."""
    # Windows checkouts may convert line endings (core.autocrlf).
    text = WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
    start = text.index(f"\n  {job}:\n")
    following = re.search(r"\n  [a-z][\w-]*:\n", text[start + 1:])
    body = text[start:start + 1 + following.start()] if following else text[start:]
    found: List[Dict[str, str]] = []
    for chunk in re.split(r"\n      - ", body.split("\n    steps:\n", 1)[1]):
        chunk = chunk.strip("\n").lstrip()
        chunk = chunk[2:] if chunk.startswith("- ") else chunk
        step: Dict[str, str] = {}
        for line in ("- " + chunk).splitlines():
            match = re.match(r"^(?:- |\s{8})(name|id|if|shell|continue-on-error|uses|timeout-minutes):\s*(.*)$", line)
            if match:
                step.setdefault(match.group(1), match.group(2).strip().strip('"'))
        if step:
            found.append(step)
    return found


class WorkflowWiringTest(unittest.TestCase):
    def setUp(self):
        self.steps = workflow_steps("chain-windows")
        self.ids = [step.get("id") for step in self.steps]

    def index(self, step_id: str) -> int:
        return self.ids.index(step_id)

    def test_every_stage_the_verdict_knows_is_a_continue_on_error_step(self):
        for step_id in list(verdict.CLAIMS) + list(verdict.INFORMATIONAL):
            with self.subTest(step=step_id):
                self.assertIn(step_id, self.ids)
                self.assertEqual(self.steps[self.index(step_id)].get("continue-on-error"), "true")

    def test_no_enforcement_before_the_plain_chain_and_the_provenance(self):
        for enforcing in ("sac-on", "rep-enable", "pin"):
            self.assertLess(self.index("plain"), self.index(enforcing))
            self.assertLess(self.index("provenance"), self.index(enforcing))
        self.assertLess(self.index("rep-enable"), self.index("pin"))

    def test_nothing_that_can_run_under_real_sac_needs_full_powershell(self):
        after_switch = self.steps[self.index("sac-on") + 1:]
        for step in after_switch:
            if "uses" in step or step.get("shell") in ("cmd", "python"):
                continue
            condition = step.get("if", "")
            # pwsh only in the custom-policy stages (SAC is off there) or as an informational probe.
            custom_only = "env.CHAIN_CUSTOM == 'true'" in condition
            informational = step.get("continue-on-error") == "true" and step.get("id") not in verdict.CLAIMS
            with self.subTest(step=step.get("name")):
                self.assertTrue(custom_only or informational, step)

    def test_the_verdict_always_runs_with_the_step_outcomes(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        verdict_step = next(step for step in self.steps if step.get("name", "").startswith("Verdict"))
        self.assertEqual(verdict_step.get("if"), "${{ always() }}")
        self.assertIn("STEPS_JSON: ${{ toJSON(steps) }}", text)
        self.assertNotIn("probe-sac", text)

    def test_build_windows_only_builds(self):
        names = " ".join(step.get("name", "") + step.get("uses", "") for step in workflow_steps("build-windows"))
        for forbidden in ("appcontrol", "controls.py", "run_chain", "Enforce"):
            self.assertNotIn(forbidden, names)


if __name__ == "__main__":
    unittest.main()
