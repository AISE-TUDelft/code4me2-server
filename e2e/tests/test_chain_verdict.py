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


def with_outputs(document: Dict[str, Dict[str, object]], step: str, **outputs: str) -> Dict[str, Dict[str, object]]:
    entry = document.setdefault(step, {"outcome": "success", "conclusion": "success", "outputs": {}})
    entry["outputs"] = {**entry.get("outputs", {}), **outputs}
    return document


def real_sac(**outcomes: str) -> Dict[str, Dict[str, object]]:
    """A sac leg where all three conditions hold: clean baseline, switch seen active, post-switch bites."""
    document = steps(**{"sac_baseline": "success", "sac_on": "success", "sac_negative": "bites:true", **outcomes})
    with_outputs(document, "sac-baseline", bites="false", blocked_any="false")
    return with_outputs(document, "sac-on", activation_seen="true", active_after="true")


ALL_CUSTOM = dict(plain="success", provenance="success", rep_enable="success", rep_negative="success",
                  rep_positive="failure", pin="success", pin_prepare="success", pin_negative="success",
                  pin_positive="success", pin_chain="success", pin_events="success")
SAC_STAGES = dict(plain="success", provenance="success", sac_prepare="success", sac_positive="success",
                  sac_chain="success", sac_events="success", sac_confirm="success")
REP_CLOUD = dict(rep_prepare="success", rep_positive="success", rep_chain="success", rep_events="success")


class GateTest(unittest.TestCase):
    def test_custom_gates_and_informational_reputation(self):
        required, bites = verdict.gates("custom", steps(**ALL_CUSTOM))
        self.assertIsNone(bites)
        self.assertNotIn("rep-positive", required)  # pure ISG on this image is informational
        self.assertEqual(verdict.failed_gates("custom", steps(**ALL_CUSTOM)), [])
        self.assertEqual(verdict.failed_gates("custom", steps(**{**ALL_CUSTOM, "pin_chain": "failure"})), ["pin-chain"])
        self.assertEqual(verdict.failed_gates("custom", steps(**{**ALL_CUSTOM, "plain": "failure"})), ["plain"])

    def test_reputation_gates_only_with_cloud_protection_on(self):
        cloud = steps(**{**ALL_CUSTOM, "defender": "cloud:true", "rep_prepare": "success", "rep_chain": "success",
                         "rep_events": "success"})
        required, _ = verdict.gates("custom", cloud)
        self.assertEqual([step for step in required if step.startswith("rep-")],
                         ["rep-enable", "rep-negative", "rep-prepare", "rep-positive", "rep-chain", "rep-events"])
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
        document = real_sac(**SAC_STAGES)
        required, bites = verdict.gates("sac", document)
        self.assertTrue(bites)
        self.assertIn("sac-chain", required)
        self.assertIn("sac-prepare", required)
        self.assertNotIn("pin-chain", required)
        self.assertEqual(verdict.failed_gates("sac", document), [])
        document["sac-positive"]["outcome"] = "failure"
        self.assertEqual(verdict.failed_gates("sac", document), ["sac-positive"])
        document["sac-positive"]["outcome"] = "success"
        document["sac-confirm"]["outcome"] = "failure"  # enforcement must hold until after the chat
        self.assertEqual(verdict.failed_gates("sac", document), ["sac-confirm"])
        document["sac-confirm"]["outcome"] = "success"
        document["sac-prepare"]["outcome"] = "failure"  # slower than the plugin's 60 s, cold
        self.assertEqual(verdict.failed_gates("sac", document), ["sac-prepare"])

    def test_sac_that_does_not_bite_falls_back_to_the_custom_gates(self):
        document = steps(sac_on="success", sac_negative="bites:false", **ALL_CUSTOM)
        required, bites = verdict.gates("sac", document)
        self.assertFalse(bites)
        self.assertIn("pin-chain", required)
        self.assertNotIn("sac-chain", required)
        self.assertEqual(verdict.failed_gates("sac", document), [])

    def test_real_sac_needs_a_clean_baseline_an_active_switch_and_a_biting_round(self):
        self.assertTrue(verdict.sac_bites(real_sac()))
        self.assertEqual(verdict.sac_conditions(real_sac()),
                         {"baseline_clean": True, "switch_active": True, "post_switch_bites": True})
        # Either activation signal suffices: the 3099 event arrives unevenly.
        self.assertTrue(verdict.sac_bites(with_outputs(real_sac(), "sac-on", activation_seen="false")))
        self.assertTrue(verdict.sac_bites(with_outputs(real_sac(), "sac-on", active_after="false")))
        broken = {
            "baseline blocked before the switch": with_outputs(real_sac(), "sac-baseline", blocked_any="true"),
            "no baseline output (it crashed)": {k: v for k, v in real_sac().items() if k != "sac-baseline"},
            "switch never seen active": with_outputs(real_sac(), "sac-on", activation_seen="false",
                                                     active_after="false"),
            "post-switch round did not bite": with_outputs(real_sac(), "sac-negative", bites="false"),
        }
        for label, document in broken.items():
            with self.subTest(label):
                required, bites = verdict.gates("sac", {**document, **steps(**ALL_CUSTOM)})
                self.assertFalse(bites)
                self.assertIn("pin-chain", required)  # the leg falls back to the custom policy
                self.assertNotIn("sac-chain", required)
                self.assertFalse(verdict.decide("sac", document)[0])
        self.assertTrue(verdict.decide("sac", real_sac())[0])
        self.assertFalse(verdict.decide("custom", real_sac())[0])

    def test_the_claim_each_leg_proved(self):
        self.assertEqual(verdict.claim("sac", real_sac(**SAC_STAGES)), verdict.REAL_SAC)
        self.assertEqual(verdict.claim("sac", real_sac(**{**SAC_STAGES, "sac_chain": "failure"})), verdict.NO_CLAIM)
        cloud = steps(**{**ALL_CUSTOM, **REP_CLOUD, "defender": "cloud:true"})
        self.assertEqual(verdict.claim("custom", cloud), verdict.SIGNERS_ISG_CLOUD)
        self.assertEqual(verdict.claim("sac", {**cloud, **steps(sac_on="success", sac_negative="bites:false")}),
                         verdict.SIGNERS_ISG_CLOUD)  # a fallback leg can still prove cloud reputation
        self.assertEqual(verdict.claim("custom", steps(**{**ALL_CUSTOM, **REP_CLOUD, "defender": "cloud:false"})),
                         verdict.NO_CLAIM)  # green on pinned wheels alone proves no reputation
        self.assertEqual(verdict.claim("custom", steps(**{**ALL_CUSTOM, **REP_CLOUD, "rep_prepare": "failure",
                                                          "defender": "cloud:true"})), verdict.NO_CLAIM)

    def test_a_green_leg_warns_what_it_did_not_prove(self):
        fallback = steps(sac_on="success", sac_negative="bites:false", defender="cloud:false", **ALL_CUSTOM)
        self.assertEqual(verdict.failed_gates("sac", fallback), [])  # green ...
        warnings = verdict.notices("sac", fallback)
        self.assertEqual(len(warnings), 2)  # ... but it says so twice
        self.assertTrue(warnings[0].startswith("::warning title=Real Smart App Control not proven::"))
        self.assertIn("baseline_clean, switch_active, post_switch_bites", warnings[0])
        self.assertTrue(warnings[1].startswith("::warning title=Cloud reputation not proven::"))
        self.assertEqual(verdict.notices("sac", real_sac(**SAC_STAGES)), [])
        self.assertEqual(verdict.notices("custom", steps(**{**ALL_CUSTOM, "defender": "cloud:true"})), [])
        self.assertEqual(len(verdict.notices("custom", steps(**ALL_CUSTOM))), 1)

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

    def run_gate(self, mode, document, runtime_tag=""):
        output = self.temp / f"output-{mode}"
        environment = {"STEPS_JSON": json.dumps(document), "GITHUB_OUTPUT": str(output),
                       "GITHUB_STEP_SUMMARY": str(self.temp / "summary.md"), "CHAIN_RUNTIME_TAG": runtime_tag}
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, environment), contextlib.redirect_stdout(stdout):
            code = verdict.main(["gate", "--mode", mode, "--variant", f"windows-{mode}", "--report-dir", str(self.temp)])
        values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
        return code, values, stdout.getvalue()

    def test_the_gate_exposes_real_sac_cloud_and_the_claim(self):
        code, values, printed = self.run_gate("sac", real_sac(**SAC_STAGES), "runtime-v0.0.8-rc.1")
        self.assertEqual(code, 0)
        self.assertEqual(values, {"real_sac": "true", "cloud": "false", "claim": "real-sac", "passed": "true"})
        self.assertNotIn("::warning", printed)
        self.assertIn("published release `runtime-v0.0.8-rc.1`", printed)
        self.assertIn("**Reputation claim proven: `real-sac`**", printed)
        # A green fallback leg: no claim, and the annotations say why.
        fallback = steps(sac_on="success", sac_negative="bites:false", defender="cloud:false", **ALL_CUSTOM)
        code, values, printed = self.run_gate("sac", fallback)
        self.assertEqual(code, 0)
        self.assertEqual(values, {"real_sac": "false", "cloud": "false", "claim": "none", "passed": "true"})
        self.assertIn("::warning title=Real Smart App Control not proven::", printed)
        self.assertIn("::warning title=Cloud reputation not proven::", printed)
        self.assertIn("built from this commit", printed)
        code, values, _ = self.run_gate("custom", steps(**{**ALL_CUSTOM, **REP_CLOUD, "defender": "cloud:true"}))
        self.assertEqual((code, values["claim"], values["real_sac"], values["cloud"]),
                         (0, "signers-isg-cloud", "false", "true"))

    def test_the_summary_reports_the_prepare_durations_versions_and_the_stripped_control(self):
        (self.temp / "sac").mkdir()
        (self.temp / "sac" / "prepare.json").write_text(json.dumps({
            "self_check": {"ok": False, "seconds": 75.2, "bound_seconds": 60.0, "outcome": "exit", "exit": 0,
                           "expected_version": "0.0.8-rc.1", "runtime_version": "0.0.8-rc.1",
                           "failure": "The bundled Code4Me runtime self-check timed out."},
            "proxy_preflight": {"ok": True, "seconds": 4.0, "bound_seconds": 60.0, "outcome": "exit", "exit": 0}}),
            encoding="utf-8")
        (self.temp / "pinned").mkdir(exist_ok=True)
        (self.temp / "pinned" / "prepare.json").write_text(json.dumps({
            "self_check": {"ok": True, "seconds": 2.0, "bound_seconds": 60.0, "outcome": "exit", "exit": 0},
            "proxy_preflight": {"ok": True, "seconds": 1.0, "bound_seconds": 60.0, "outcome": "exit", "exit": 0}}),
            encoding="utf-8")
        (self.temp / "sac" / "negative.json").write_text(json.dumps({"bites": True, "blocked_any": True, "controls": [
            {"name": "stripped", "outcome": "blocked", "winerror": 4551, "shows": "it does NOT show X"}]}),
            encoding="utf-8")
        _, lines = verdict.summary("sac", "windows-arm64-sac", real_sac(**SAC_STAGES), self.temp)
        text = "\n".join(lines)
        self.assertIn("  - self-check: FAILED in 75.2 s wall-clock (plugin bound 60.0 s", text)
        self.assertIn("runtime_version `0.0.8-rc.1`, the release's `0.0.8-rc.1`; The bundled Code4Me runtime "
                      "self-check timed out.", text)
        self.assertIn("_Stripped launcher: it does NOT show X_", text)
        self.assertIn("blocked_any=true", text)
        # No stage claims a cold start: each says what ran before it, and pinned wheels says it is warm.
        self.assertNotIn(" cold", text.lower().replace("not cold", ""))
        self.assertIn(f"- **real SAC** ({verdict.PREPARE_WARMTH['real SAC']}):", text)
        self.assertIn("- **pinned wheels** (first run under the pinned policy, NOT cold: the reputation stage ran", text)

    def test_no_prepare_claim_overstates_how_cold_it_is(self):
        for step in ("sac-prepare", "rep-prepare", "pin-prepare"):
            with self.subTest(step=step):
                self.assertNotIn("cold (", verdict.CLAIMS[step])
                self.assertNotIn("cold right after", verdict.CLAIMS[step])
                self.assertIn("runtime_version", verdict.CLAIMS[step])  # the study's version check
        self.assertIn("no shipped third-party wheel native had loaded", verdict.CLAIMS["sac-prepare"])
        self.assertIn("python313.dll, _ctypes and libffi", verdict.CLAIMS["sac-prepare"])
        self.assertIn("not cold", verdict.CLAIMS["pin-prepare"])
        for text in verdict.CLAIM_TEXT.values():
            self.assertNotIn("checks cold", text)


def needs(legs, outputs, result="success"):
    return {"resolve": {"result": "success", "outputs": {"matrix": json.dumps({"include": legs})}},
            "chain-windows": {"result": result, "outputs": outputs}}


CUSTOM_LEG = {"key": "custom", "variant": "windows-x64-custom", "os": "windows-2025", "mode": "custom", "runtime_tag": ""}
SAC_LEG = {"key": "sac", "variant": "windows-arm64-sac", "os": "windows-11-arm", "mode": "sac", "runtime_tag": ""}
RELEASED_LEG = {"key": "released", "variant": "windows-arm64-sac-released", "os": "windows-11-arm", "mode": "sac",
                "runtime_tag": "runtime-v0.0.8-rc.1"}


class RecoveredRefusalLinesTest(unittest.TestCase):
    def test_a_recovered_refusal_is_named_in_prepare_and_event_lines(self):
        with tempfile.TemporaryDirectory() as temporary:
            prepare = Path(temporary) / "prepare.json"
            prepare.write_text(json.dumps({"self_check": {"ok": True, "seconds": 15.1, "bound_seconds": 60.0,
                                                          "document": {"retried": [
                                                              {"module": "win32job", "file": r"C:\rt\win32job.pyd",
                                                               "waited_seconds": 2.0}]}},
                                           "proxy_preflight": {"ok": True}}), encoding="utf-8")
            events = Path(temporary) / "events.json"
            events.write_text(json.dumps({"since": "t", "events": [{"id": 3077}], "offending": [], "recovered": [
                {"file": "x", "shipped": {"relative": "lib/win32/win32job.pyd", "sha256": "4e5b", "wheel": "pywin32-312"},
                 "recovered": {"waited_seconds": 2.0}}]}), encoding="utf-8")
            text = "\n".join(verdict.prepare_lines("real SAC", prepare) + verdict.event_lines("real SAC", events))
        self.assertIn("refused once at the first evaluation, loaded on the self-check's retry after 2.0 s: `win32job`",
                      text)
        self.assertIn("3077 on shipped `lib/win32/win32job.pyd` sha256 `4e5b` wheel `pywin32-312`, refused at its first "
                      "evaluation and loaded on the self-check's retry 2.0 s later (not a lasting block)", text)


class SwitchLinesTest(unittest.TestCase):
    def test_the_switch_summary_shows_engagement_and_diagnostics(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "switch.json"
            path.write_text(json.dumps({
                "state_before": 0, "state_after": 1, "active_before": False, "active_after": True,
                "activation": {"seen": True, "time": "2026-12-10T00:00:01Z"},
                "engagement": {"engaged": False, "seconds": 180.0,
                               "probes": [{"t": 0.0, "outcome": "exit"}, {"t": 180.0, "outcome": "exit"}],
                               "actions": [{"t": 60.0, "action": "reapply"}, {"t": 120.0, "action": "refresh"}]},
                "diagnostics_before": {"uptime_seconds": 420.5, "os": {"CurrentBuild": "26200", "UBR": 7171},
                                       "services": {"AppIDSvc": "RUNNING"}},
                "events": {"counts": {"3099": 6}}}), encoding="utf-8")
            text = "\n".join(verdict.sac_switch_lines(path))
        self.assertIn("took hold (uncounted probes): false after 180.0 s, 2 probe(s), first blocked at never s; "
                      "reapply at 60.0 s, refresh at 120.0 s", text)
        self.assertIn("before: uptime 420.5 s, build 26200.7171", text)
        self.assertIn("last 10 min: {'3099': 6}", text)


class ClaimsTest(unittest.TestCase):
    def test_one_proven_claim_is_enough(self):
        ok, lines = verdict.claims_report(needs([CUSTOM_LEG, SAC_LEG], {
            "custom_claim": "none", "custom_real_sac": "false", "custom_cloud": "false",
            "sac_claim": "real-sac", "sac_real_sac": "true", "sac_cloud": "true"}))
        self.assertTrue(ok)
        text = "\n".join(lines)
        self.assertIn("| windows-arm64-sac | windows-11-arm | built from this commit | true | true | `real-sac` |", text)
        self.assertNotIn("::error", text)
        self.assertIn("Job results: chain-windows=success", text)
        ok, _ = verdict.claims_report(needs([CUSTOM_LEG, SAC_LEG], {"custom_claim": "signers-isg-cloud",
                                                                     "sac_claim": "none"}))
        self.assertTrue(ok)

    def test_no_proven_claim_fails_even_when_every_leg_is_green(self):
        ok, lines = verdict.claims_report(needs([CUSTOM_LEG, SAC_LEG], {"custom_claim": "none", "sac_claim": "none"}))
        self.assertFalse(ok)
        self.assertTrue(any(line.startswith("::error title=Windows chain claims::no Windows leg proved") for line in lines))
        ok, lines = verdict.claims_report(needs([CUSTOM_LEG, SAC_LEG], {}, result="failure"))  # nothing reported
        self.assertFalse(ok)
        self.assertIn("unreported", "\n".join(lines))
        self.assertFalse(verdict.claims_report({})[0])  # the resolve job failed: no legs at all

    def test_a_published_runtime_without_real_sac_warns_on_push_and_fails_a_release_validation(self):
        built_proven = {"custom_claim": "signers-isg-cloud", "sac_claim": "real-sac", "sac_real_sac": "true"}
        fallback = {**built_proven, "released_claim": "signers-isg-cloud", "released_real_sac": "false"}
        # Push / pull request with the tracked tag file: the in-place switch may not take hold.
        for event in ("push", "pull_request", ""):
            with self.subTest(event=event):
                ok, lines = verdict.claims_report(needs([CUSTOM_LEG, SAC_LEG, RELEASED_LEG], fallback), event)
                self.assertTrue(ok)
                text = "\n".join(lines)
                self.assertIn("::warning title=Windows chain claims::the published runtime runtime-v0.0.8-rc.1 was "
                              "tested, but real Smart App Control did not prove it", text)
                self.assertIn("Real Smart App Control did not take hold on windows-arm64-sac-released", text)
                self.assertNotIn("::error", text)
        ok, _ = verdict.claims_report(needs([CUSTOM_LEG, SAC_LEG, RELEASED_LEG],
                                            {**built_proven, "released_claim": "real-sac", "released_real_sac": "true"}),
                                      "push")
        self.assertTrue(ok)
        # A runtimeTag dispatch is a release validation: every leg runs the tag; real SAC must prove it.
        dispatched = [{**CUSTOM_LEG, "runtime_tag": "runtime-v0.0.8-rc.2"}, {**SAC_LEG, "runtime_tag": "runtime-v0.0.8-rc.2"}]
        ok, lines = verdict.claims_report(needs(dispatched, {"custom_claim": "signers-isg-cloud", "sac_claim": "none"}),
                                          "workflow_dispatch", "runtime-v0.0.8-rc.2")
        self.assertFalse(ok)
        self.assertTrue(any(line.startswith("::error") and "release validation" in line for line in lines))
        self.assertTrue(verdict.claims_report(needs(dispatched, {"custom_claim": "none", "sac_claim": "real-sac"}),
                                              "workflow_dispatch", "runtime-v0.0.8-rc.2")[0])
        # A dispatch without runtimeTag validates nothing in particular: the fallback only warns.
        self.assertTrue(verdict.claims_report(needs([CUSTOM_LEG, SAC_LEG, RELEASED_LEG], fallback),
                                              "workflow_dispatch", "")[0])

    def test_a_failed_released_leg_warns_outside_a_release_validation(self):
        took_hold = {"custom_claim": "signers-isg-cloud", "custom_passed": "true", "sac_claim": "real-sac",
                     "sac_real_sac": "true", "sac_passed": "true", "released_claim": "none",
                     "released_real_sac": "true", "released_passed": "false"}
        ok, lines = verdict.claims_report(needs([CUSTOM_LEG, SAC_LEG, RELEASED_LEG], took_hold), "push")
        text = "\n".join(lines)
        self.assertTrue(ok)
        self.assertIn("| windows-arm64-sac-released | windows-11-arm | published `runtime-v0.0.8-rc.1` | true | unreported | "
                      "`none` | false |", text)
        self.assertIn("(the switch took hold, but a gate of the leg failed: see its summary)", text)
        self.assertIn("::warning title=Windows chain claims::the published runtime runtime-v0.0.8-rc.1 failed its own "
                      "gates on windows-arm64-sac-released", text)
        self.assertNotIn("did not take hold on windows-arm64-sac-released", text)

    def test_no_real_sac_on_a_push_is_still_green_with_cloud_reputation(self):
        ok, lines = verdict.claims_report(needs([CUSTOM_LEG, SAC_LEG], {
            "custom_claim": "signers-isg-cloud", "sac_claim": "signers-isg-cloud", "sac_real_sac": "false"}), "push")
        self.assertTrue(ok)
        self.assertIn("Real Smart App Control did not take hold on windows-arm64-sac", "\n".join(lines))

    def test_main_reads_the_needs_and_writes_the_summary(self):
        with tempfile.TemporaryDirectory() as temporary:
            summary_file = Path(temporary) / "summary.md"
            environment = {"NEEDS_JSON": json.dumps(needs([SAC_LEG], {"sac_claim": "none"})),
                           "GITHUB_STEP_SUMMARY": str(summary_file)}
            with mock.patch.dict(os.environ, environment), contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(verdict.main(["claims"]), 1)
            self.assertIn("**Result: FAIL**", summary_file.read_text(encoding="utf-8"))
            self.assertNotIn("::error", summary_file.read_text(encoding="utf-8"))
            self.assertIn("::error title=Windows chain claims::", stdout.getvalue())


def workflow_steps(job: str) -> List[Dict[str, str]]:
    """The steps of one job: name, id, if, shell, continue-on-error, uses, timeout-minutes and a one-line run
    (a line-based reader, no YAML library)."""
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
            match = re.match(r"^(?:- |\s{8})(name|id|if|shell|continue-on-error|uses|timeout-minutes|run):\s*(.*)$",
                             line)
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

    def test_prepare_runs_first_in_every_enforced_stage_with_the_releases_version(self):
        # Custom policies: the very next step after the policy change.
        self.assertEqual(self.index("rep-prepare"), self.index("rep-enable") + 1)
        self.assertEqual(self.index("pin-prepare"), self.index("pin") + 1)
        # Real SAC: after the round that proves it bites (which loads only fresh copies and ctypes),
        # with only the decision in between, and before every other probe of the shipped files.
        between = self.steps[self.index("sac-negative") + 1:self.index("sac-prepare")]
        self.assertEqual([step.get("name", "").split(" (")[0] for step in between], ["Decide the enforced variant"])
        for later in ("sac-positive", "sac-chain", "sac-events", "sac-unused"):
            self.assertLess(self.index("sac-prepare"), self.index(later))
        for step_id in ("sac-prepare", "rep-prepare", "pin-prepare"):
            step = self.steps[self.index(step_id)]
            self.assertEqual(step.get("shell"), "cmd")
            # PackagedAgentInstaller.validate checks the release's version: so must every Prepare stage.
            self.assertIn('--expected-version "%CHAIN_RUNTIME_VERSION%"', step.get("run", ""))
            self.assertNotIn("cold", step.get("name", ""))
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn(r'controls.py prepare %REP_STRICTNESS% --runtime-root', text)
        self.assertEqual(len(re.findall(r"controls\.py prepare ", text)), 3)
        # stage.py exports CHAIN_RUNTIME_VERSION from the staged manifest (and refuses one without it).
        stage_step = next(step for step in self.steps if step.get("name", "").startswith("Stage like the plugin"))
        self.assertLess(self.steps.index(stage_step), self.index("sac-prepare"))

    def test_the_sac_decision_uses_the_verdicts_three_conditions(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        decide = next(step for step in self.steps if step.get("name", "").startswith("Decide the enforced variant"))
        self.assertEqual(decide.get("if"), "${{ always() }}")
        self.assertIn(r"verdict.py decide --mode ${{ matrix.mode }}", text)
        self.assertIn("--github-output-any blocked_any", text)  # the baseline's A/B output
        self.assertIn(r'controls.py sac on --out "%CHAIN_REPORT%\sac\switch.json" --github-env --github-output', text)
        self.assertNotIn("BITES: ${{ steps.sac-negative.outputs.bites }}", text)

    def test_the_verdict_is_exposed_per_leg_and_summarised_by_chain_claims(self):
        from chain import stage

        text = WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
        self.assertEqual(self.steps[self.index("verdict")].get("if"), "${{ always() }}")
        for leg in list(stage.BASE_LEGS) + [stage.RELEASED_LEG]:
            for output in ("claim", "real_sac", "cloud", "passed"):
                with self.subTest(leg=leg["key"], output=output):
                    self.assertIn(f"      {leg['key']}_{output}: ${{{{ matrix.key == '{leg['key']}' && "
                                  f"steps.verdict.outputs.{output} || '' }}}}", text)
        # Only the tracked released-runtime leg (a published artifact) may fail without failing the run.
        self.assertIn("    continue-on-error: ${{ matrix.key == 'released' }}", text)
        claims = text[text.index("\n  chain-claims:\n"):]
        self.assertIn("needs: [resolve, chain-windows, chain-posix]", claims)
        # Runs after failed legs too, but not on a cancelled (superseded) run, where it would only
        # annotate "no Windows leg proved..." errors.
        self.assertIn("if: ${{ !cancelled() }}", claims)
        self.assertNotIn("always()", claims)
        self.assertIn("NEEDS_JSON: ${{ toJSON(needs) }}", claims)
        # Real SAC is required only on a release validation: the claims job must see the dispatch tag.
        self.assertIn("CHAIN_DISPATCH_TAG: ${{ inputs.runtimeTag }}", claims)
        self.assertIn("verdict.py claims", claims)
        self.assertIn("matrix: ${{ fromJSON(needs.resolve.outputs.matrix) }}", text)
        self.assertIn("stage.py plan --tag-file code4me2-server/e2e/chain/released-runtime-tag", text)

    def test_a_published_runtime_goes_through_one_checked_download(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        released = next(step for step in self.steps if step.get("name", "").startswith("Released runtime:"))
        self.assertEqual(released.get("if"), "${{ matrix.runtime_tag != '' }}")
        self.assertLess(self.steps.index(released),
                        next(i for i, step in enumerate(self.steps) if step.get("name", "").startswith("Stage like")))
        self.assertEqual(len(re.findall(r"python3? code4me2-server/e2e/chain/stage\.py fetch-release", text)),
                         2)  # the Windows legs and chain-posix
        self.assertNotIn("gh release download $env:RUNTIME_TAG", text)
        self.assertNotIn('gh release download "$RUNTIME_TAG"', text)
        self.assertIn("--requirements-dir \"$env:CHAIN_INPUTS\\requirements\"", text)
        self.assertIn("$env:CHAIN_RELEASED_ASSEMBLER", text)

    def test_plugin_checkouts_never_persist_the_token(self):
        text = WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
        blocks = re.findall(r"- uses: actions/checkout@v4\n((?:        .*\n)+)", text)
        plugin = [block for block in blocks if "repository: ${{ env.PLUGIN_REPOSITORY }}" in block]
        self.assertEqual(len(plugin), 2)
        for block in plugin:
            self.assertIn("persist-credentials: false", block)

    def test_the_push_filter_covers_what_the_windows_bundles_are_built_from(self):
        text = WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
        paths = text[text.index("    paths:\n"):text.index("  pull_request:")]
        for path in ("e2e/chain/**", "e2e/tests/test_chain_*.py", "src/code4me2_agent/**", "src/research/**",
                     "packaging/**", "pyproject.toml", ".github/workflows/windows-chain.yml"):
            self.assertIn(f"      - {path}\n", paths)


if __name__ == "__main__":
    unittest.main()
