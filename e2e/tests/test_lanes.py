"""Lanes: legs, the evidence record, early stop only at the gate, and the CLI wiring.

Legs are exercised with fakes; the subprocess legs run stub commands. No Docker, IDE,
network or Git write is involved.
"""
import contextlib
import dataclasses
import fcntl
import io
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from code4me_e2e import cli, lanes, prereqs, suite
from code4me_e2e.config import load_scenario

SERVER_COMMIT, PLUGIN_COMMIT = "a" * 40, "b" * 40


def repo(commit, dirty=False, fingerprint=None, error=None):
    state = {"path": "/w", "commit": commit, "branch": "main", "dirty": dirty,
             "fingerprint": fingerprint or (commit[:8] + ("-dirty" if dirty else "-clean"))}
    if error:
        state.update(commit=None, fingerprint=None, dirty=True, error=error)
    return state


def tree(server_dirty=False, plugin_dirty=False, plugin_error=None, server_fingerprint=None):
    return {"code4me2-server": repo(SERVER_COMMIT, server_dirty, server_fingerprint),
            "code4me2": repo(PLUGIN_COMMIT, plugin_dirty, error=plugin_error)}


def fixed_tree(state=None):
    state = state or tree()
    return lambda: json.loads(json.dumps(state))


def passing(leg_id, checks=None):
    def run(ctx):
        return lanes.LegResult(leg_id, lanes.PASS, checks=dict(checks or {}))
    return run


def returning(leg_id, status, reason="", checks=None):
    def run(ctx):
        return lanes.LegResult(leg_id, status, reason, checks=dict(checks or {}))
    return run


def every_check(leg_id, status="PASS"):
    return {name: status for claim in lanes.claims_catalogue.CLAIMS if claim.leg == leg_id for name in claim.checks}


class LaneBase(unittest.TestCase):
    """Helpers: run a lane with fake legs and read its record."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs = 0
        self.run_dir = Path(self.temp.name) / "run-0"
        self.calls = []

    def runners(self, **overrides):
        runners = {leg_id: self._tracking(passing(leg_id, every_check(leg_id))) for leg_id in lanes.LEGS}
        runners.update({leg_id: self._tracking(runner) for leg_id, runner in overrides.items()})
        return runners

    def _tracking(self, runner):
        def run(ctx):
            self.calls.append(ctx.leg_dir.name)
            return runner(ctx)
        return run

    def lane(self, name, *, runners=None, read_tree=None, environ=None, as_json=True, decisions_changed=False,
             **options):
        self.runs += 1
        self.run_dir = Path(self.temp.name) / f"run-{self.runs}"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = lanes.run_lane(name, None, run_dir=str(self.run_dir), as_json=as_json,
                                runners=runners if runners is not None else self.runners(),
                                read_tree=read_tree or fixed_tree(), environ=environ or {}, stdout=out,
                                decisions_changed=lambda: decisions_changed, **options)
        return rc, out.getvalue(), err.getvalue()

    def record(self):
        return json.loads((self.run_dir / "lane.json").read_text())


class LaneRunTest(LaneBase):
    # -- lane and leg declarations ------------------------------------------------------

    def test_lanes_are_the_declared_leg_lists(self):
        self.assertEqual(("harness_tests", "release_train"), lanes.LANES["fast"])
        self.assertEqual(("harness_tests", "release_train", "chain", "backend"), lanes.LANES["pr"])
        self.assertEqual(lanes.LANES["pr"] + ("ui", "plugin", "agents", "browser", "faults", "ide_steps"),
                         lanes.LANES["nightly"])
        self.assertEqual(("gates",) + lanes.LANES["nightly"], lanes.LANES["candidate"],
                         "the candidate lane also records the candidate workflow's gates")
        self.assertEqual({"candidate"}, set(lanes.CLEAN_TREE_LANES))
        self.assertEqual({"nightly", "candidate"}, set(lanes.FULL_GATE_LANES))
        # Issue 21: the hardening merge brought the faults layer and the IDE-layer steps; both run in the long lanes
        # only (no Docker or IDE moves into pr: R3), the IDE steps last.
        self.assertEqual(lanes.LANES["pr"], lanes.lane_legs("pr"))
        self.assertEqual(lanes.LANES["nightly"], lanes.lane_legs("nightly"))
        self.assertEqual("ide_steps", lanes.lane_legs("nightly")[-1])
        self.assertFalse(set(lanes.lane_legs("pr")) & {"ui", "plugin", "agents", "faults", "ide_steps"})
        self.assertEqual(("gates",) + lanes.lane_legs("nightly"), lanes.lane_legs("candidate"))
        for name, legs in lanes.LANES.items():
            self.assertTrue(set(legs) <= set(lanes.LEGS), name)
        self.assertEqual("fast", lanes.smallest_lane("harness_tests"))
        self.assertEqual("fast", lanes.smallest_lane("release_train"))
        self.assertEqual("pr", lanes.smallest_lane("chain"))
        self.assertEqual("nightly", lanes.smallest_lane("ui"))
        self.assertEqual("nightly", lanes.smallest_lane("faults"))
        self.assertEqual("nightly", lanes.smallest_lane("ide_steps"))

    def test_legs_no_lane_runs_are_declared_unavailable(self):
        # The production probe is the owner's step (A8: no stale "lands with issue 07" text); the edge probe
        # arrives with the next runtime release (A10) and is part of no lane until then.
        self.assertFalse(lanes.LEGS["probe"].available)
        self.assertIn("owner", lanes.unavailable_reason(lanes.LEGS["probe"]))
        self.assertNotIn("issue 07", lanes.unavailable_reason(lanes.LEGS["probe"]))
        self.assertEqual("", lanes.leg_pending(lanes.LEGS["probe"]))
        self.assertIn("next runtime release", lanes.leg_pending(lanes.LEGS["edge_probe"]))
        self.assertFalse(any("edge_probe" in lanes.lane_legs(lane) or "probe" in lanes.lane_legs(lane)
                             for lane in lanes.LANES))
        # Issue 06 landed: the release-train lint is a leg behind the gate like the others.
        self.assertEqual("", lanes.unavailable_reason(lanes.LEGS["release_train"]))
        self.assertEqual(lanes.GATE, lanes.LEGS["release_train"].depends_on)
        self.assertIs(lanes.run_release_train, lanes.RUNNERS["release_train"])

    def test_a_layer_leg_is_available_only_when_suite_knows_the_layer(self):
        self.assertEqual("", lanes.unavailable_reason(lanes.LEGS["backend"]))
        self.assertEqual("", lanes.unavailable_reason(lanes.LEGS["ui"]), "the full gate runs the IDE layer")
        def plan(layer):
            if layer in ("ui", "agents"):
                raise ValueError(f"unknown layer {layer!r}")
            return (layer,)
        with patch.object(suite, "plan_layers", side_effect=plan), \
                patch.object(suite, "ALL_LAYERS", ("ui", "plugin", "backend", "browser")):
            self.assertEqual("", lanes.unavailable_reason(lanes.LEGS["ui"]))
            self.assertIn("'agents'", lanes.unavailable_reason(lanes.LEGS["agents"]))
            rc, _, _ = self.lane("nightly")
        legs = {leg["id"]: leg for leg in self.record()["legs"]}
        self.assertEqual("NOT_ATTEMPTED", legs["agents"]["status"])
        self.assertIn("not available", legs["agents"]["reason"])
        self.assertNotIn("agents", self.calls, "an unavailable leg never runs")
        self.assertEqual(1, rc, "a leg that cannot run (and does not arrive later) is never a pass")

    def test_a_leg_that_arrives_with_a_later_merge_is_in_no_lane_until_suite_knows_it(self):
        # The mechanism, on the faults leg as the platform declared it before the hardening merge: a layer leg
        # whose module suite.plan_layers does not know is pending and in no lane; it joins once suite knows it.
        before_merge = dataclasses.replace(lanes.LEGS["faults"],
                                           arrives_with="arrives with the hardening merge (issue 10)")

        def without_faults(layer):
            if layer == "faults":
                raise ValueError("unknown layer 'faults'")
            return (layer,)

        with patch.dict(lanes.LEGS, {"faults": before_merge}), \
                patch.object(suite, "plan_layers", side_effect=without_faults):
            self.assertIn("issue 10", lanes.leg_pending(lanes.LEGS["faults"]))
            rc, _, _ = self.lane("nightly")
        self.assertEqual(0, rc)
        self.assertNotIn("faults", [leg["id"] for leg in self.record()["legs"]])
        self.assertNotIn("faults.telemetry", [claim["id"] for claim in self.record()["claims"]])
        with patch.dict(lanes.LEGS, {"faults": before_merge}):
            self.assertEqual("", lanes.leg_pending(lanes.LEGS["faults"]), "this checkout's suite knows the layer")
            self.assertIn("faults", lanes.lane_legs("nightly"))
            rc, _, _ = self.lane("nightly")
        self.assertIn("faults", self.calls, "it joins the lane by itself")
        self.assertEqual(0, rc)

    def test_the_faults_layer_is_switched_on_in_the_long_lanes(self):
        # Issue 21: the hardening branch's faults layer is in this checkout. It is its own leg (suite.run layer
        # faults; `all` does not include it), nothing pending, and its exactly-once claims are in the record.
        self.assertEqual(("faults",), suite.plan_layers("faults"))
        self.assertNotIn("faults", suite.ALL_LAYERS)
        self.assertEqual("", lanes.leg_pending(lanes.LEGS["faults"]))
        self.assertEqual("", lanes.unavailable_reason(lanes.LEGS["faults"]))
        self.assertEqual("", lanes.LEGS["faults"].arrives_with)
        for lane in ("nightly", "candidate"):
            self.assertIn("faults", lanes.lane_legs(lane))
        self.assertEqual("run_faults_layer", lanes.lane_runners("nightly")["faults"].__name__)
        rc, _, _ = self.lane("nightly")
        self.assertEqual(0, rc)
        self.assertIn("faults", self.calls)
        claims_by_id = {claim["id"]: claim for claim in self.record()["claims"]}
        for claim_id, check in (("faults.lost_response", "fault_lost_ack"),
                                ("faults.gateway_errors", "fault_gateway_errors"),
                                ("faults.offline_then_online", "fault_offline_then_online")):
            with self.subTest(claim_id):
                entry = claims_by_id[claim_id]
                self.assertEqual(("PROVEN", "faults", {check: "PASS"}), (entry["status"], entry["leg"], entry["checks"]))
                self.assertNotIn("pending", entry)
        self.assertEqual("PROVEN", claims_by_id["faults.telemetry"]["status"])

    def test_a_failed_fault_step_fails_its_claim_and_the_lane(self):
        failing = returning("faults", lanes.FAIL, "fault_gateway_errors: a batch id has more than one receipt",
                            checks=dict(every_check("faults"), fault_gateway_errors="FAIL"))
        rc, _, _ = self.lane("nightly", runners=self.runners(faults=failing))
        self.assertEqual(1, rc)
        claims_by_id = {claim["id"]: claim["status"] for claim in self.record()["claims"]}
        self.assertEqual(("FAILED", "FAILED", "PROVEN", "PROVEN"),
                         (claims_by_id["faults.gateway_errors"], claims_by_id["faults.telemetry"],
                          claims_by_id["faults.lost_response"], claims_by_id["faults.offline_then_online"]))

    def test_the_ide_layer_steps_are_a_leg_of_the_long_lanes_after_the_ui_layer(self):
        # Issue 21: the plugin's UI-test switches exist; the lanes run the steps themselves (run_ide_steps).
        from code4me_e2e import ide_steps
        leg = lanes.LEGS["ide_steps"]
        self.assertTrue(leg.available)
        self.assertEqual("", lanes.leg_pending(leg))
        self.assertEqual(lanes.GATE + ("ui",), leg.depends_on, "no IDE steps without a passing UI layer")
        self.assertIs(lanes.run_ide_steps, lanes.RUNNERS["ide_steps"])
        ide_claims = [claim for claim in lanes.claims_catalogue.CLAIMS if claim.leg == "ide_steps"]
        self.assertEqual({f"ide:{name}" for name in ide_steps.IDE_STEP_ORDER} | {lanes.PARALLEL_MANAGED_CHECK},
                         {check for claim in ide_claims for check in claim.checks}, "one claim per IDE step")
        for claim in ide_claims:
            with self.subTest(claim.id):
                self.assertEqual(("nightly", lanes.claims_catalogue.CANDIDATE), (claim.lane, claim.levels))
                self.assertEqual("", lanes.pending_reason(claim))
        rc, _, _ = self.lane("nightly")
        self.assertEqual(0, rc)
        self.assertEqual("ide_steps", self.calls[-1])
        self.assertTrue([claim for claim in self.record()["claims"] if claim["leg"] == "ide_steps"])
        failed_ui = self.runners(ui=returning("ui", lanes.FAIL, "sign-in failed"))
        self.calls.clear()
        rc, _, _ = self.lane("nightly", runners=failed_ui)
        legs = {leg["id"]: leg for leg in self.record()["legs"]}
        self.assertEqual(("NOT_ATTEMPTED", 1), (legs["ide_steps"]["status"], rc))
        self.assertNotIn("ide_steps", self.calls)

    def test_a_blocked_ide_step_proves_nothing(self):
        checks = dict(every_check("ide_steps"), **{"ide:parallel_chats": "BLOCKED"})
        blocked = returning("ide_steps", lanes.BLOCKED, "blocked: parallel_chats", checks=checks)
        rc, _, _ = self.lane("nightly", runners=self.runners(ide_steps=blocked))
        self.assertEqual(1, rc)
        statuses = {claim["id"]: claim["status"] for claim in self.record()["claims"]}
        self.assertEqual("BLOCKED", statuses["ide_steps.parallel_chats@2026.2.2"])
        self.assertEqual("BLOCKED", statuses["ide_steps.all@2026.2.2"])
        self.assertEqual("PROVEN", statuses["ide_steps.parallel_chats_managed@2026.2.2"])
        self.assertEqual("PROVEN", statuses["ide_steps.sigkill_upload@2026.2.2"])
        # Any other leg stays all-or-nothing: a BLOCKED leg's passed checks prove nothing.
        claim = next(item for item in lanes.claims_catalogue.CLAIMS if item.leg == "release_train" and item.checks)
        leg = {"status": "BLOCKED", "checks": {name: "PASS" for name in claim.checks}}
        self.assertEqual("BLOCKED", lanes.claim_status(claim, leg))
        missing = {"status": "BLOCKED", "checks": {}}
        upload = next(item for item in lanes.claims_catalogue.CLAIMS if item.id == "ide_steps.sigkill_upload@2026.2.2")
        self.assertEqual("NOT_RUN", lanes.claim_status(upload, missing), "a missing check never proves")
        # Issue 21, final8: one group's IDE never started (its steps NOT_ATTEMPTED, so the leg is NOT_ATTEMPTED);
        # the other groups' passed steps still prove their own claims, the unattempted ones prove nothing.
        partly = {"status": "NOT_ATTEMPTED", "checks": {"ide:fault_sigkill_upload": "NOT_ATTEMPTED",
                                                         "ide:fault_spool_quota": "PASS"}}
        quota = next(item for item in lanes.claims_catalogue.CLAIMS if item.id == "ide_steps.spool_quota@2026.2.2")
        self.assertEqual("PROVEN", lanes.claim_status(quota, partly))
        self.assertEqual("NOT_RUN", lanes.claim_status(upload, partly))
        release = next(item for item in lanes.claims_catalogue.CLAIMS if item.leg == "release_train" and item.checks)
        self.assertEqual("NOT_RUN", lanes.claim_status(release, {"status": "NOT_ATTEMPTED",
                                                                 "checks": {name: "PASS" for name in release.checks}}),
                         "any other leg that did not run proves nothing")

    # -- the record ---------------------------------------------------------------------

    def test_fast_lane_writes_the_documented_record(self):
        rc, out, err = self.lane("fast", environ={"GITHUB_ACTIONS": "false"})
        self.assertEqual(0, rc)
        record = json.loads(out)
        self.assertEqual(record, self.record(), "--json prints exactly the record")
        self.assertEqual(
            {"schema", "run_id", "lane", "origin", "run_url", "started_at", "finished_at", "tree", "tree_after",
             "tree_changed_during_run", "model", "legs", "claims", "findings", "decisions_changed_in_tree", "ok",
             "lane_json"}, set(record))
        self.assertEqual([], record["findings"])
        self.assertIs(False, record["decisions_changed_in_tree"])
        self.assertEqual(lanes.SCHEMA, record["schema"])
        self.assertEqual(("fast", "local", None), (record["lane"], record["origin"], record["run_url"]))
        # A2: the model field says only what is checked, and by which claim; nothing is counted.
        self.assertEqual({"mode": "double", "checked_by": "backend.model_mode"}, record["model"])
        self.assertIn(record["model"]["checked_by"], [claim.id for claim in lanes.claims_catalogue.CLAIMS])
        self.assertNotIn("gates", record, "only the candidate lane records gates")
        self.assertEqual(str(self.run_dir.resolve() / "lane.json"), record["lane_json"])
        self.assertIs(False, record["tree_changed_during_run"])
        self.assertTrue(record["ok"])
        self.assertEqual(tree(), record["tree"])
        harness, lint = record["legs"]
        for leg in (harness, lint):
            self.assertEqual({"id", "status", "reason", "seconds", "report", "checks"}, set(leg))
        self.assertEqual(("harness_tests", "PASS"), (harness["id"], harness["status"]))
        self.assertEqual(("release_train", "PASS"), (lint["id"], lint["status"]))
        by_id = {claim["id"]: claim for claim in record["claims"]}
        self.assertEqual(["harness_tests", "release_train"], sorted({claim["leg"] for claim in record["claims"]}))
        self.assertEqual({"id": "harness.unit_tests", "status": "PROVEN", "leg": "harness_tests",
                          "leg_status": "PASS", "checks": {}}, by_id["harness.unit_tests"])
        self.assertEqual({"id": "release_train.pins", "status": "PROVEN", "leg": "release_train",
                          "leg_status": "PASS", "checks": {}}, by_id["release_train.pins"])
        self.assertEqual({"PROVEN"}, {claim["status"] for claim in record["claims"]})
        self.assertIn("leg harness_tests PASS", err)
        self.assertIn("leg release_train PASS", err)

    def test_stdout_carries_only_the_record_and_leg_output_goes_to_stderr(self):
        def noisy(ctx):
            print("leg chatter on stdout")
            return lanes.LegResult("harness_tests", lanes.PASS)
        rc, out, err = self.lane("fast", runners=self.runners(harness_tests=noisy))
        self.assertEqual(0, rc)
        json.loads(out)
        self.assertIn("leg chatter on stdout", err)

    def test_ci_origin_carries_the_run_url(self):
        environ = {"GITHUB_ACTIONS": "true", "GITHUB_SERVER_URL": "https://github.com",
                   "GITHUB_REPOSITORY": "org/code4me2-server", "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "2"}
        self.lane("fast", environ=environ)
        record = self.record()
        self.assertEqual("ci", record["origin"])
        self.assertEqual("https://github.com/org/code4me2-server/actions/runs/42/attempts/2", record["run_url"])
        self.assertEqual(("ci", None), lanes.detect_origin({"GITHUB_ACTIONS": "true"}))
        self.assertEqual(("local", None), lanes.detect_origin({"CI": "true"}))

    def test_exit_zero_only_when_every_leg_passed(self):
        rc, _, _ = self.lane("pr")
        self.assertEqual((0, True), (rc, self.record()["ok"]), "every leg of the lane passed")
        missing = dataclasses.replace(lanes.LEGS["release_train"], available=False,
                                      unavailable_reason="not in this checkout")
        with patch.object(lanes, "LEGS", dict(lanes.LEGS, release_train=missing)):
            rc, _, _ = self.lane("pr")
        record = self.record()
        legs = {leg["id"]: leg for leg in record["legs"]}
        self.assertEqual("NOT_ATTEMPTED", legs["release_train"]["status"], "a missing leg is never PASS")
        self.assertIn("not in this checkout", legs["release_train"]["reason"])
        self.assertEqual(1, rc)
        self.assertFalse(record["ok"])
        claims_by_id = {claim["id"]: claim for claim in record["claims"]}
        self.assertEqual("NOT_RUN", claims_by_id["release_train.pins"]["status"])
        self.assertEqual("PROVEN", claims_by_id["chain.passes"]["status"])

    def test_a_failing_gate_stops_the_legs_that_depend_on_it(self):
        rc, _, _ = self.lane("pr", runners=self.runners(
            harness_tests=returning("harness_tests", lanes.FAIL, "2 failing: tests.test_x")))
        self.assertEqual(1, rc)
        legs = {leg["id"]: leg for leg in self.record()["legs"]}
        self.assertEqual(["harness_tests"], self.calls)
        for leg_id in ("chain", "backend"):
            self.assertEqual("NOT_ATTEMPTED", legs[leg_id]["status"])
            self.assertEqual("not attempted: harness_tests did not pass", legs[leg_id]["reason"])
        claims_by_id = {claim["id"]: claim["status"] for claim in self.record()["claims"]}
        self.assertEqual("FAILED", claims_by_id["harness.unit_tests"])
        self.assertEqual("NOT_RUN", claims_by_id["backend.workflow"])

    def test_any_other_failing_leg_lets_the_rest_of_the_lane_run(self):
        rc, _, _ = self.lane("pr", runners=self.runners(
            chain=returning("chain", lanes.FAIL, "1 failed: tool.edit_file",
                            dict(every_check("chain"), **{"tool.edit_file": "FAIL"}))))
        self.assertEqual(1, rc)
        self.assertEqual(["harness_tests", "release_train", "chain", "backend"], self.calls)
        claims_by_id = {claim["id"]: claim["status"] for claim in self.record()["claims"]}
        self.assertEqual("FAILED", claims_by_id["chain.passes"])
        self.assertEqual("FAILED", claims_by_id["chain.tools"])
        self.assertEqual("PROVEN", claims_by_id["chain.telemetry"], "checks that passed stay proven")
        self.assertEqual("PROVEN", claims_by_id["backend.workflow"])

    def test_a_crashing_leg_is_a_failed_leg_and_the_lane_goes_on(self):
        def crash(ctx):
            raise RuntimeError("boom")
        rc, _, _ = self.lane("pr", runners=self.runners(chain=crash))
        legs = {leg["id"]: leg for leg in self.record()["legs"]}
        self.assertEqual("FAIL", legs["chain"]["status"])
        self.assertIn("RuntimeError: boom", legs["chain"]["reason"])
        self.assertEqual("PASS", legs["backend"]["status"])
        self.assertEqual(1, rc)

    def test_a_blocked_leg_proves_nothing(self):
        self.lane("pr", runners=self.runners(backend=returning(
            "backend", lanes.BLOCKED, "backend: docker: start Docker", {"prerequisites": "BLOCKED"})))
        claims_by_id = {claim["id"]: claim["status"] for claim in self.record()["claims"]}
        for claim_id in ("backend.workflow", "backend.relay", "backend.revocation"):
            self.assertEqual("BLOCKED", claims_by_id[claim_id])

    def test_the_tree_changing_during_the_run_is_recorded_and_fails_the_lane(self):
        reads = iter([tree(), tree(server_dirty=True, server_fingerprint="edited")])
        rc, _, _ = self.lane("fast", read_tree=lambda: next(reads))
        record = self.record()
        self.assertIs(True, record["tree_changed_during_run"])
        self.assertEqual("edited", record["tree_after"]["code4me2-server"]["fingerprint"])
        self.assertEqual("PASS", record["legs"][0]["status"])
        self.assertFalse(record["ok"])
        self.assertEqual(1, rc, "a run whose tree changed proves nothing, even when every leg passed")

    def test_candidate_refuses_a_dirty_or_unreadable_tree(self):
        for label, state, typed in (("dirty", tree(plugin_dirty=True), "dirty_tree"),
                                    ("unreadable", tree(plugin_error="repository not found"), "tree_unreadable")):
            with self.subTest(label):
                self.calls.clear()
                rc, out, _ = self.lane("candidate", read_tree=fixed_tree(state))
                self.assertEqual(2, rc)
                refusal = json.loads(out)
                self.assertEqual((True, typed), (refusal["refused"], refusal["reason"]))
                self.assertIn("code4me2", refusal["repositories"])
                self.assertEqual([], self.calls, "nothing runs")
                self.assertFalse((self.run_dir / "lane.json").exists())

    def test_a_reused_run_directory_is_refused(self):
        # Reports of an earlier run there could otherwise be read as this run's results.
        stale = Path(self.temp.name) / "stale"
        (stale / "chain" / "chain-report").mkdir(parents=True)
        (stale / "chain" / "chain-report" / "report.json").write_text('{"result": "PASS"}')
        out = io.StringIO()
        with contextlib.redirect_stderr(io.StringIO()):
            rc = lanes.run_lane("pr", None, run_dir=str(stale), as_json=True, runners=self.runners(),
                                read_tree=fixed_tree(), environ={}, stdout=out)
        self.assertEqual(2, rc)
        self.assertEqual("run_dir_not_empty", json.loads(out.getvalue())["reason"])
        self.assertEqual([], self.calls)
        self.assertFalse((stale / "lane.json").exists())

    def test_candidate_runs_on_a_clean_tree(self):
        with patch.object(suite, "plan_layers", side_effect=lambda layer: (layer,)):
            rc, _, _ = self.lane("candidate")
        self.assertEqual("candidate", self.record()["lane"])
        self.assertIn("ui", self.calls)
        self.assertEqual(0, rc, "every leg of the candidate lane passed (all fakes)")

    # -- findings (G4) ----------------------------------------------------------------------

    def test_findings_are_recorded_with_their_leg_and_never_change_a_status_or_the_exit_code(self):
        finding = {"id": "relay.x", "title": "T.", "severity": "high", "where": {"leg": "backend"},
                   "code": ["src/a.py:1"], "cases": ["c"]}
        chain_finding = dict(finding, id="runtime.y", where={"leg": "chain"})

        def with_findings(leg_id, found):
            def run(ctx):
                return lanes.LegResult(leg_id, lanes.PASS, checks=every_check(leg_id), findings=[found])
            return run

        rc, out, _ = self.lane("pr", runners=self.runners(backend=with_findings("backend", finding),
                                                         chain=with_findings("chain", chain_finding)),
                               decisions_changed=True)
        record = self.record()
        self.assertEqual((0, True), (rc, record["ok"]))
        self.assertEqual({"PASS"}, {leg["status"] for leg in record["legs"]})
        self.assertEqual([dict(chain_finding, leg="chain"), dict(finding, leg="backend")], record["findings"])
        self.assertIs(True, record["decisions_changed_in_tree"])
        rc, out, _ = self.lane("pr", runners=self.runners(backend=with_findings("backend", finding)), as_json=False)
        self.assertIn("finding (backend, high): relay.x", out)
        self.assertIn("they do not fail the lane", out)

    def test_a_pending_claim_says_why_in_the_record(self):
        from code4me_e2e import steps
        with patch.object(steps, "STEP_ORDER", [step for step in steps.STEP_ORDER if step != "provider_probe"]):
            self.lane("pr")
        claim = next(item for item in self.record()["claims"] if item["id"] == "backend.provider_probe")
        self.assertIn("issue 07", claim["pending"])
        self.lane("pr")
        self.assertNotIn("pending", next(item for item in self.record()["claims"] if item["id"] == "backend.provider_probe"))

    def test_the_record_holds_no_credentials_or_emails(self):
        scenario = load_scenario()
        secrets = [scenario.participant.password, scenario.participant.email, scenario.admin.password]

        def fake_suite_run(scenario_, *, run_dir, keep_stack, as_json, layer, provision):
            path = Path(run_dir) / "report.json"
            path.write_text(json.dumps({
                "steps": [{"id": "create_accounts", "status": "PASS", "duration_ms": 1,
                           "details": {"email": secrets[1], "password": secrets[0]}}],
                "layers": [{"layer": layer, "status": "PASS", "attempted": True, "reason": ""}],
                "scenario": {"admin": {"password": secrets[2]}}}))
            return 0

        runners = self.runners(backend=lanes.layer_runner("backend"))
        with patch.object(suite, "run", side_effect=fake_suite_run):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err):
                lanes.run_lane("pr", scenario, run_dir=str(self.run_dir), as_json=True, runners=runners,
                               read_tree=fixed_tree(), environ={}, stdout=out)
        text = (self.run_dir / "lane.json").read_text()
        for secret in secrets:
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, out.getvalue())
        legs = {leg["id"]: leg for leg in self.record()["legs"]}
        self.assertEqual({"create_accounts": "PASS", "layer.backend": "PASS"}, legs["backend"]["checks"])

    # -- interrupts -----------------------------------------------------------------------

    def _interrupt_lane(self, signum, *, swallow):
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signals need the main thread")

        def interrupted(ctx):
            try:
                os.kill(os.getpid(), signum)
                time.sleep(2)
            except KeyboardInterrupt:
                if not swallow:
                    raise
            return lanes.LegResult("chain", lanes.FAIL, "suite-style: the interrupt became a failure")

        return self.lane("pr", runners=self.runners(chain=interrupted))

    def test_an_interrupt_stops_the_lane_and_proves_nothing(self):
        before = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)}
        for signum, code in ((signal.SIGINT, 130), (signal.SIGTERM, 143)):
            for swallow in (False, True):
                with self.subTest(signal=signum, swallowed_by_the_leg=swallow):
                    self.calls.clear()
                    rc, _, _ = self._interrupt_lane(signum, swallow=swallow)
                    self.assertEqual(code, rc)
                    legs = {leg["id"]: leg for leg in self.record()["legs"]}
                    self.assertEqual("NOT_ATTEMPTED", legs["chain"]["status"])
                    self.assertEqual("NOT_ATTEMPTED", legs["backend"]["status"])
                    self.assertIn("interrupted", legs["backend"]["reason"])
                    self.assertNotIn("backend", self.calls)
                    statuses = {claim["status"] for claim in self.record()["claims"] if claim["leg"] == "chain"}
                    self.assertEqual({"NOT_RUN"}, statuses, "an interrupt is neither proof nor a regression")
        self.assertEqual(before, {signum: signal.getsignal(signum) for signum in before}, "handlers are restored")


class GatesLegTest(LaneBase):
    """A1: the candidate lane records the candidate workflow's gates; a gate not given or failed is no pass."""

    def candidate(self, gates):
        runners = self.runners(gates=lanes.run_gates)
        with patch.object(suite, "plan_layers", side_effect=lambda layer: (layer,)):
            self.runs += 1
            self.run_dir = Path(self.temp.name) / f"run-{self.runs}"
            with contextlib.redirect_stderr(io.StringIO()):
                rc = lanes.run_lane("candidate", None, run_dir=str(self.run_dir), as_json=True, runners=runners,
                                    read_tree=fixed_tree(), environ={}, stdout=io.StringIO(),
                                    decisions_changed=lambda: False, gates=gates)
        record = self.record()
        return rc, record, {leg["id"]: leg for leg in record["legs"]}["gates"]

    def test_both_gates_passed(self):
        rc, record, gates = self.candidate({"windows_chain": "PASS", "release_train_online": "PASS"})
        self.assertEqual(0, rc)
        self.assertEqual(("PASS", {"windows_chain": "PASS", "release_train_online": "PASS"}),
                         (gates["status"], gates["checks"]))
        self.assertEqual({"windows_chain": "PASS", "release_train_online": "PASS"}, record["gates"])
        claims_by_id = {claim["id"]: claim["status"] for claim in record["claims"]}
        self.assertEqual({"PROVEN"}, {claims_by_id[claim_id] for claim_id in
                                      ("candidate.gates", "candidate.windows_chain", "candidate.release_train_online")})

    def test_a_failed_gate_fails_the_leg_and_the_lane(self):
        rc, record, gates = self.candidate({"windows_chain": "FAIL", "release_train_online": "PASS"})
        self.assertEqual((1, "FAIL", "failed: windows_chain"), (rc, gates["status"], gates["reason"]))
        claims_by_id = {claim["id"]: claim["status"] for claim in record["claims"]}
        self.assertEqual("FAILED", claims_by_id["candidate.windows_chain"])
        self.assertEqual("PROVEN", claims_by_id["candidate.release_train_online"])

    def test_a_gate_not_given_is_not_attempted(self):
        rc, record, gates = self.candidate({"windows_chain": "PASS"})
        self.assertEqual((1, "NOT_ATTEMPTED"), (rc, gates["status"]))
        self.assertEqual("NOT_ATTEMPTED", gates["checks"]["release_train_online"])
        self.assertIn("not given: release_train_online", gates["reason"])
        self.assertEqual("NOT_RUN", {claim["id"]: claim["status"] for claim in record["claims"]}[
            "candidate.release_train_online"])

    def test_gates_belong_to_the_candidate_lane_only(self):
        with self.assertRaisesRegex(ValueError, "candidate lane"):
            lanes.run_lane("pr", None, runners=self.runners(), read_tree=fixed_tree(), environ={},
                           stdout=io.StringIO(), decisions_changed=lambda: False, gates={"windows_chain": "PASS"})
        self.assertEqual({"windows_chain": "PASS"}, lanes.parse_gates(["windows_chain=PASS"]))
        for bad in (["x=PASS"], ["windows_chain=SKIP"], ["windows_chain"], ["windows_chain=PASS", "windows_chain=PASS"]):
            with self.subTest(bad), self.assertRaises(ValueError):
                lanes.parse_gates(bad)


class FullGateTest(LaneBase):
    """G9: the long lanes run suite.run(layer="all") once and read each layer as its own leg."""

    GATE_STEPS = [{"id": "prerequisites", "status": "PASS"}, {"id": "ui_test", "status": "PASS"},
                  {"id": "plugin_test", "status": "PASS"}, {"id": "doctor", "status": "PASS"},
                  {"id": "relay_provider_errors", "status": "PASS", "details": {"findings": [
                      {"id": "relay.x", "title": "T.", "severity": "low", "where": {}, "code": [], "cases": ["a"],
                       "body": "never copied"}]}},
                  {"id": "revoke", "status": "PASS"}, {"id": "agents_test", "status": "PASS"},
                  {"id": suite.browser.BROWSER_STEP_ID, "status": "PASS"}]

    def gate_lane(self, layers, rc=0):
        calls = []

        def fake_suite_run(scenario, *, run_dir, keep_stack, as_json, layer, provision):
            calls.append((layer, Path(run_dir).name))
            (Path(run_dir) / "report.json").write_text(json.dumps({"steps": self.GATE_STEPS, "layers": layers}))
            return rc

        base = {leg_id: self._tracking(passing(leg_id, every_check(leg_id))) for leg_id in lanes.LEGS}
        with patch.object(suite, "run", side_effect=fake_suite_run):
            result = self.lane("nightly", runners=lanes.lane_runners("nightly", base))
        return result, calls

    def test_one_full_gate_feeds_every_layer_leg(self):
        layers = [{"layer": name, "status": "PASS", "reason": ""} for name in suite.ALL_LAYERS]
        (rc, _, _), calls = self.gate_lane(layers)
        self.assertEqual([("all", "gate")], calls, "one suite.run for the whole lane")
        self.assertEqual(["harness_tests", "release_train", "chain", "faults", "ide_steps"], self.calls,
                         "the other legs run as before; the faults layer and the IDE steps are their own legs")
        self.assertEqual(0, rc)
        legs = {leg["id"]: leg for leg in self.record()["legs"]}
        self.assertEqual({"PASS"}, {legs[name]["status"] for name in suite.ALL_LAYERS})
        self.assertEqual({"ui_test": "PASS", "layer.ui": "PASS"}, legs["ui"]["checks"])
        self.assertEqual({"doctor": "PASS", "relay_provider_errors": "PASS", "revoke": "PASS", "layer.backend": "PASS"},
                         legs["backend"]["checks"])
        self.assertEqual([{"id": "relay.x", "title": "T.", "severity": "low", "where": {}, "code": [], "cases": ["a"],
                           "leg": "backend"}], self.record()["findings"])
        self.assertTrue(legs["browser"]["report"].endswith("gate/report.json"))

    def test_the_chosen_ide_version_reaches_the_full_gate_and_the_record(self):
        layers = [{"layer": name, "status": "PASS", "reason": ""} for name in suite.ALL_LAYERS]
        seen = []

        def fake_suite_run(scenario, *, run_dir, keep_stack, as_json, layer, provision, **options):
            seen.append((layer, options))
            (Path(run_dir) / "report.json").write_text(json.dumps({"steps": self.GATE_STEPS, "layers": layers}))
            return 0

        base = {leg_id: self._tracking(passing(leg_id, every_check(leg_id))) for leg_id in lanes.LEGS}
        with patch.dict(os.environ, {}, clear=False), patch.object(suite, "run", side_effect=fake_suite_run):
            os.environ.pop(suite.ui.IDE_VERSION_ENV, None)
            rc, _, _ = self.lane("nightly", runners=lanes.lane_runners("nightly", base), ide_version="2026.3.2")
            self.assertEqual((0, [("all", {"ide_version": "2026.3.2"})]), (rc, seen))
            self.assertEqual("2026.3.2", self.record()["ide_version"])
            seen.clear()
            rc, _, _ = self.lane("nightly", runners=lanes.lane_runners("nightly", base))
            self.assertEqual((0, [("all", {})]), (rc, seen), "not chosen: the gate is called exactly as before")
            self.assertEqual(suite.ui.DEFAULT_IDE_VERSION, self.record()["ide_version"])
            os.environ[suite.ui.IDE_VERSION_ENV] = "2026.3.2"
            seen.clear()
            self.lane("nightly", runners=lanes.lane_runners("nightly", base))
            self.assertEqual([("all", {})], seen, "the UI layer reads the environment itself")
            self.assertEqual("2026.3.2", self.record()["ide_version"], "the record names what the UI layer launches")
            claims_of = {claim["id"] for claim in self.record()["claims"]}
            self.assertIn("ui.ide@2026.3.2", claims_of)
            self.assertNotIn("ui.ide@2026.2.2", claims_of, "a run on one IDE version states no claim of the other")
        with self.assertRaisesRegex(ValueError, "IDE layer"):
            self.lane("pr", ide_version="2026.3.2")
        rc, _, _ = self.lane("pr")
        self.assertNotIn("ide_version", self.record(), "a lane without the IDE layer names no IDE version")

    def test_each_layer_keeps_the_gates_own_status(self):
        layers = [{"layer": "ui", "status": "FAIL", "reason": "sign-in failed"},
                  {"layer": "plugin", "status": "NOT_ATTEMPTED", "reason": "not attempted: an earlier dependent layer"},
                  {"layer": "backend", "status": "NOT_ATTEMPTED", "reason": "not attempted: an earlier dependent layer"},
                  {"layer": "agents", "status": "BLOCKED", "reason": "codex: missing"},
                  {"layer": "browser", "status": "PASS", "reason": ""}]
        (rc, _, _), _ = self.gate_lane(layers, rc=1)
        legs = {leg["id"]: (leg["status"], leg["reason"]) for leg in self.record()["legs"]}
        self.assertEqual(("FAIL", "sign-in failed"), legs["ui"])
        self.assertEqual("NOT_ATTEMPTED", legs["backend"][0])
        self.assertEqual(("BLOCKED", "codex: missing"), legs["agents"])
        self.assertEqual(("PASS", ""), legs["browser"])
        self.assertEqual(1, rc)

    def test_a_gate_that_fails_after_every_layer_passed_or_misses_a_layer_fails_its_legs(self):
        layers = [{"layer": name, "status": "PASS", "reason": ""} for name in suite.ALL_LAYERS]
        self.gate_lane(layers, rc=1)
        self.assertEqual({"FAIL"}, {leg["status"] for leg in self.record()["legs"] if leg["id"] in suite.ALL_LAYERS})
        self.gate_lane([item for item in layers if item["layer"] != "agents"])
        legs = {leg["id"]: leg for leg in self.record()["legs"]}
        self.assertEqual("FAIL", legs["agents"]["status"])
        self.assertIn("without a 'agents' layer result", legs["agents"]["reason"])

    def test_the_pr_lane_still_runs_the_backend_layer_alone(self):
        runners = lanes.lane_runners("pr")
        self.assertIs(lanes.RUNNERS["backend"], runners["backend"])
        self.assertEqual("run_backend_layer", runners["backend"].__name__)
        self.assertEqual("run_backend_from_the_full_gate", lanes.lane_runners("nightly")["backend"].__name__)


class IdeStepsLegTest(unittest.TestCase):
    """lanes.run_ide_steps: one sandbox IDE per group, its switches set and restored, checks from the reports."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.scenario = load_scenario()
        self.calls, self.downs = [], []

    def fake_ui(self, outcome):
        """A ui.run_ui_test stand-in: records what it was given and writes the group's report."""
        from code4me_e2e import ide_steps

        def run(scenario, *, run_dir, keep_stack, ide_version, ide_steps, **options):
            env = {name: os.environ.get(name) for name in (ide_steps_module.SPOOL_JOURNAL_ENV,
                                                            ide_steps_module.SPOOL_MAX_BYTES_ENV,
                                                            ide_steps_module.COMPACTION_PAUSE_ENV)}
            self.calls.append({"steps": list(ide_steps), "hop": scenario.stack.fault_proxy_port,
                               "login": scenario.stack.auth_token_seconds, "env": env, "keep_stack": keep_stack,
                               "ide_version": ide_version, "repeat": options.get("ide_repeat")})
            steps = [{"id": "ui_test", "status": outcome.get("ui_test", "PASS")}]
            for name in ide_steps:
                if name in outcome.get("skip", ()):
                    continue
                status = outcome.get(name, "PASS")
                details = outcome.get(f"{name}.details", {})
                steps.append({"id": f"ide:{name}", "status": status, "details": details})
            Path(run_dir).mkdir(parents=True, exist_ok=True)
            (Path(run_dir) / "report.json").write_text(json.dumps({"steps": steps}))
            if outcome.get("raise") in ide_steps:
                raise RuntimeError("the gate crashed")
            return 0
        ide_steps_module = ide_steps
        return run

    def run_leg(self, outcome=None, keep_stack=False, ide_version="2026.3.2"):
        ctx = lanes.LegContext(scenario=self.scenario, leg_dir=Path(self.temp.name) / "ide_steps",
                               keep_stack=keep_stack, ide_version=ide_version)
        ports = iter(range(40001, 40010))
        return lanes.run_ide_steps(ctx, run_ui=self.fake_ui(outcome or {}), stack_down=self.downs.append,
                                   free_port=lambda: next(ports))

    def test_the_groups_cover_every_step_once_destructive_ones_last(self):
        from code4me_e2e import ide_steps
        order = [name for group in lanes.IDE_STEP_GROUPS for name in group.steps]
        self.assertEqual(sorted(ide_steps.IDE_STEP_ORDER), sorted(order))
        self.assertEqual(["fault_login_expiry", "fault_capability_expiry"], order[-2:])
        for group in lanes.IDE_STEP_GROUPS:
            kills = [name for name in group.steps if "sigkill" in name]
            if kills:
                self.assertEqual(kills[-1], group.steps[-1], "a group's kill comes after its other steps")
        self.assertEqual({"parallel_chats": 20}, dict(lanes.IDE_STEP_GROUPS[0].repeat))

    def test_each_group_gets_its_switches_hop_and_login_and_they_are_restored(self):
        from code4me_e2e import ide_steps
        before = {name: os.environ.get(name) for name in (ide_steps.SPOOL_JOURNAL_ENV, ide_steps.SPOOL_MAX_BYTES_ENV)}
        result = self.run_leg()
        self.assertEqual(("PASS", ""), (result.status, result.reason))
        self.assertEqual([["parallel_chats", "fault_sigkill_upload"], ["fault_spool_quota"], ["fault_sigkill_compaction"],
                          ["fault_login_expiry"], ["fault_capability_expiry"]], [call["steps"] for call in self.calls])
        self.assertEqual([40001, 40002, 40003, 0, 0], [call["hop"] for call in self.calls])
        self.assertEqual([86400, 86400, 86400, 600, 86400], [call["login"] for call in self.calls])
        self.assertEqual({"2026.3.2"}, {call["ide_version"] for call in self.calls})
        self.assertTrue(all(call["keep_stack"] for call in self.calls))
        self.assertEqual({"parallel_chats": 20}, self.calls[0]["repeat"])
        for call in self.calls:
            self.assertTrue(call["env"][ide_steps.SPOOL_JOURNAL_ENV].endswith("spool-journal.txt"))
        self.assertEqual([(lanes.IDE_SPOOL_MAX_BYTES, None), (lanes.IDE_SPOOL_MAX_BYTES, lanes.IDE_COMPACTION_PAUSE_MS)],
                         [(call["env"][ide_steps.SPOOL_MAX_BYTES_ENV], call["env"][ide_steps.COMPACTION_PAUSE_ENV])
                          for call in self.calls[1:3]], "the quota step's spool is never held by the compaction pause")
        self.assertIsNone(self.calls[0]["env"][ide_steps.SPOOL_MAX_BYTES_ENV], "no quota where no step needs it")
        self.assertEqual(before, {name: os.environ.get(name) for name in before}, "the switches are restored")
        self.assertEqual([86400, 86400, 86400, 600, 86400, 86400], [scenario.stack.auth_token_seconds for scenario in self.downs],
                         "a fresh stack before each group (one active enrollment per account), then the leg's own down")
        self.assertEqual(86400, self.scenario.stack.auth_token_seconds, "the lane's scenario is never changed")
        report = json.loads(Path(result.report).read_text())
        self.assertEqual("2026.3.2", report["ide_version"])
        self.assertEqual(lanes.PASS, result.checks[lanes.PARALLEL_MANAGED_CHECK])

    def test_a_blocked_or_missing_step_is_never_a_pass(self):
        from code4me_e2e import ide_steps
        result = self.run_leg({"parallel_chats": "BLOCKED",
                               "parallel_chats.details": {"repeat": 20, "managed_passes": 20,
                                                          "evaluation": {"ok": True}},
                               "skip": ("fault_capability_expiry",)})
        self.assertEqual("BLOCKED", result.status)
        self.assertEqual("BLOCKED", result.checks["ide:parallel_chats"])
        self.assertEqual("PASS", result.checks[lanes.PARALLEL_MANAGED_CHECK], "the managed part passed 20 of 20")
        self.assertEqual("NOT_ATTEMPTED", result.checks["ide:fault_capability_expiry"])
        partial = self.run_leg({"parallel_chats": "BLOCKED",
                                "parallel_chats.details": {"repeat": 20, "managed_passes": 7}})
        self.assertEqual("BLOCKED", partial.checks[lanes.PARALLEL_MANAGED_CHECK])
        failed = self.run_leg({"fault_spool_quota": "FAIL"})
        self.assertEqual(("FAIL", "fail: fault_spool_quota"), (failed.status, failed.reason))
        self.assertEqual({f"ide:{name}" for name in ide_steps.IDE_STEP_ORDER} | {lanes.PARALLEL_MANAGED_CHECK},
                         set(failed.checks))

    def test_a_crashed_group_leaves_its_steps_not_attempted_and_the_next_group_runs(self):
        result = self.run_leg({"raise": "fault_login_expiry", "skip": ("fault_login_expiry",)})
        self.assertEqual("NOT_ATTEMPTED", result.checks["ide:fault_login_expiry"])
        self.assertEqual("PASS", result.checks["ide:fault_capability_expiry"])
        self.assertEqual(5, len(self.calls))
        self.assertEqual(86400, self.downs[4].stack.auth_token_seconds, "the next group's stack has the day again")

    def test_keep_stack_leaves_the_last_stack_up(self):
        self.run_leg(keep_stack=True)
        self.assertEqual(5, len(self.downs), "only the fresh stack before each group")


class RegistryTest(unittest.TestCase):
    def test_decisions_changed_in_tree_asks_git_for_the_registry_only(self):
        seen = []

        def git(repo, args):
            seen.append((repo, list(args)))
            return b"?? e2e/known-findings.json\0"

        self.assertTrue(lanes.registry_changed_in_tree(git))
        repo, args = seen[0]
        self.assertEqual(lanes.paths.E2E_DIR.parent, repo)
        self.assertEqual(["status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "e2e/known-findings.json"],
                         args)
        self.assertFalse(lanes.registry_changed_in_tree(lambda repo, args: b""))

        def broken(repo, args):
            raise lanes.treestate.GitError("no git")
        self.assertTrue(lanes.registry_changed_in_tree(broken), "unknown is said, never hidden")

    def test_findings_keep_only_their_metadata(self):
        self.assertEqual([{"id": "a", "title": None, "severity": None, "where": None, "code": None, "cases": None}],
                         lanes.clean_findings([{"id": "a", "prompt": "never"}, "junk"]))
        self.assertEqual([], lanes.clean_findings(None))
        steps_ = [{"id": "s1", "details": {"findings": [{"id": "x"}]}}, {"id": "s2", "details": None},
                  {"id": "s3", "details": {"findings": [{"id": "y"}]}}]
        self.assertEqual(["x", "y"], [item["id"] for item in lanes.step_findings(steps_)])
        self.assertEqual(["y"], [item["id"] for item in lanes.step_findings(steps_, ("s3",))])


class ClaimStatusTest(unittest.TestCase):
    def claim(self, checks):
        return lanes.claims_catalogue.Claim("x", "X.", "pr", "chain", tuple(checks), None, ("local",))

    def test_whole_leg_claims_follow_the_leg_status(self):
        claim = self.claim(())
        for status, expected in (("PASS", "PROVEN"), ("FAIL", "FAILED"), ("BLOCKED", "BLOCKED"),
                                 ("NOT_ATTEMPTED", "NOT_RUN"), ("SKIP", "NOT_RUN"), (None, "NOT_RUN")):
            with self.subTest(status):
                self.assertEqual(expected, lanes.claim_status(claim, {"status": status, "checks": {}}))
        self.assertEqual("NOT_RUN", lanes.claim_status(claim, None))

    def test_only_pass_checks_prove(self):
        claim = self.claim(("a", "b"))
        cases = (
            ("PASS", {"a": "PASS", "b": "PASS"}, "PROVEN"),
            ("FAIL", {"a": "PASS", "b": "PASS"}, "PROVEN"),
            ("PASS", {"a": "PASS"}, "NOT_RUN"),
            ("PASS", {"a": "PASS", "b": "SKIP"}, "NOT_RUN"),
            ("PASS", {"a": "PASS", "b": "INFO"}, "NOT_RUN"),
            ("FAIL", {"a": "FAIL", "b": "PASS"}, "FAILED"),
            ("BLOCKED", {"a": "PASS"}, "BLOCKED"),
            ("BLOCKED", {"a": "PASS", "b": "PASS"}, "BLOCKED"),
            ("BLOCKED", {"a": "FAIL", "b": "PASS"}, "FAILED"),
            ("PASS", {"a": "BLOCKED", "b": "PASS"}, "BLOCKED"),
            ("NOT_ATTEMPTED", {"a": "PASS", "b": "PASS"}, "NOT_RUN"),
            ("PASS", "not a mapping", "NOT_RUN"),
        )
        for leg_status, checks, expected in cases:
            with self.subTest(leg=leg_status, checks=checks):
                self.assertEqual(expected, lanes.claim_status(claim, {"status": leg_status, "checks": checks}))


class HarnessLegTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = lanes.LegContext(scenario=None, leg_dir=Path(self.temp.name))

    def run_stub(self, output, code):
        command = [sys.executable, "-c", f"import sys; sys.stderr.write({output!r}); sys.exit({code})"]
        with patch.object(lanes, "harness_command", return_value=command):
            return lanes.run_harness_tests(self.ctx)

    def test_passing_suite(self):
        result = self.run_stub("....\n------\nRan 4 tests in 0.1s\n\nOK (skipped=1)\n", 0)
        self.assertEqual((lanes.PASS, "4 tests, 1 skipped"), (result.status, result.reason))
        self.assertEqual({"unittest": "PASS"}, result.checks)
        written = json.loads(Path(result.report).read_text())
        self.assertEqual((0, 4, 1), (written["exit_code"], written["tests_run"], written["skipped"]))

    def test_failing_suite_names_the_failing_tests(self):
        output = ("FAIL: test_a (tests.test_mod.Case.test_a)\n----\nERROR: test_b (tests.test_mod.Case.test_b)\n"
                  "Ran 4 tests in 0.1s\n\nFAILED (failures=1, errors=1)\n")
        result = self.run_stub(output, 1)
        self.assertEqual(lanes.FAIL, result.status)
        self.assertIn("tests.test_mod.Case.test_a", result.reason)
        self.assertIn("tests.test_mod.Case.test_b", result.reason)
        self.assertEqual({"unittest": "FAIL"}, result.checks)

    def test_every_test_skipped_is_never_a_pass(self):
        # A5: tests run must exceed tests skipped.
        result = self.run_stub("Ran 10 tests in 0.001s\n\nOK (skipped=10)\n", 0)
        self.assertEqual((lanes.FAIL, "all 10 tests were skipped"), (result.status, result.reason))
        self.assertEqual(lanes.PASS, self.run_stub("Ran 10 tests in 0.001s\n\nOK (skipped=9)\n", 0).status)

    def test_no_tests_or_a_contradicting_exit_code_is_never_a_pass(self):
        for label, output, code in (("zero tests", "\nRan 0 tests in 0.000s\n\nOK\n", 0),
                                    ("exit 1 after OK", "Ran 3 tests in 0.1s\n\nOK\n", 1),
                                    ("FAILED with exit 0", "Ran 3 tests in 0.1s\n\nFAILED (failures=1)\n", 0),
                                    ("no summary", "Traceback: import error\n", 0)):
            with self.subTest(label):
                self.assertEqual(lanes.FAIL, self.run_stub(output, code).status)

    def test_the_real_command_is_the_ci_command(self):
        self.assertEqual([sys.executable, "-m", "unittest", "discover", "-s", "tests"], lanes.harness_command())


class ChainLegTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ctx = lanes.LegContext(scenario=None, leg_dir=self.root / "chain")
        self.ctx.leg_dir.mkdir()
        for name in ("runtime", "proxy"):
            (self.root / name).mkdir()
        self.ready = [prereqs.Check("native_python", prereqs.READY, "fake"), prereqs.Check("java", prereqs.READY, "fake")]

    def stub(self, document, code):
        script = ("import json, sys\n"
                  "path = sys.argv[sys.argv.index('--report') + 1]\n"
                  f"document = {document!r}\n"
                  "if document is not None:\n"
                  "    import os; os.makedirs(os.path.dirname(path), exist_ok=True)\n"
                  "    open(path, 'w').write(json.dumps(document))\n"
                  f"sys.exit({code})\n")
        return lambda runtime_root, proxy_root, report: [sys.executable, "-c", script, "--report", str(report)]

    def run_chain(self, document, code, *, prerequisites=None, inputs=None):
        inputs = inputs or (lambda leg_dir: (self.root / "runtime", self.root / "proxy"))
        with patch.object(lanes.paths, "WORKSPACE_ROOT", self.root), \
             patch.object(lanes, "chain_prerequisites", return_value=prerequisites or self.ready), \
             patch.object(lanes, "chain_inputs", side_effect=inputs) as built, \
             patch.object(lanes, "chain_command", side_effect=self.stub(document, code)):
            result = lanes.run_chain(self.ctx)
        return result, built

    def test_a_passing_chain_report(self):
        document = {"result": "PASS", "assertions": [{"name": "initialize.ok", "status": "PASS"},
                                                     {"name": "tool.cmd_shim", "status": "SKIP"}],
                    "findings": [{"id": "runtime.x", "title": "T.", "severity": "low", "where": {"leg": "chain"},
                                  "code": [], "cases": ["s"]}]}
        result, _ = self.run_chain(document, 0)
        self.assertEqual(lanes.PASS, result.status)
        self.assertEqual({"initialize.ok": "PASS", "tool.cmd_shim": "SKIP"}, result.checks)
        self.assertTrue(result.report.endswith("chain-report/report.json"))
        self.assertEqual(["runtime.x"], [item["id"] for item in result.findings])

    def test_a_failing_or_missing_report_fails(self):
        failing = {"result": "FAIL", "assertions": [{"name": "answer.token", "status": "FAIL"}]}
        cases = (("failed assertion", failing, 1, "answer.token"),
                 ("exit 1 despite a PASS report", {"result": "PASS", "assertions": [
                     {"name": "initialize.ok", "status": "PASS"}]}, 1, "exited 1"),
                 ("no report", None, 0, "without a readable report"),
                 ("no passing assertion", {"result": "PASS", "assertions": []}, 0, "exited 0"))
        for label, document, code, reason in cases:
            with self.subTest(label):
                result, _ = self.run_chain(document, code)
                self.assertEqual(lanes.FAIL, result.status)
                self.assertIn(reason, result.reason)

    def test_missing_prerequisites_block_with_their_remediation(self):
        missing = [prereqs.Check("native_python", prereqs.BLOCKED, "cannot import PyInstaller", "run setup"),
                   prereqs.Check("java", prereqs.READY, "fake")]
        result, built = self.run_chain({"result": "PASS"}, 0, prerequisites=missing)
        self.assertEqual((lanes.BLOCKED, "native_python: run setup"), (result.status, result.reason))
        built.assert_not_called()
        with patch.object(lanes.paths, "WORKSPACE_ROOT", None):
            self.assertEqual(lanes.BLOCKED, lanes.run_chain(self.ctx).status)

    def test_a_failing_build_fails_the_leg(self):
        def broken(leg_dir):
            raise RuntimeError("Agent build failed; see runtime-build.log")
        result, _ = self.run_chain({"result": "PASS"}, 0, inputs=broken)
        self.assertEqual(lanes.FAIL, result.status)
        self.assertIn("Agent build failed", result.reason)

    def test_repeated_assertion_names_pass_only_when_every_record_passes(self):
        self.assertEqual({"a": "FAIL", "b": "SKIP", "c": "SKIP", "d": "PASS"}, lanes.chain_checks([
            {"name": "a", "status": "PASS"}, {"name": "a", "status": "FAIL"}, {"name": "a", "status": "PASS"},
            {"name": "b", "status": "PASS"}, {"name": "b", "status": "SKIP"},
            {"name": "c", "status": "SKIP"}, {"name": "c", "status": "PASS"},
            {"name": "d", "status": "PASS"}, {"status": "PASS"}, "junk"]))

    def test_proxy_platform_uses_the_gradle_names(self):
        with patch("code4me_e2e.runtime._platform_tag", return_value=("macos", "arm64")):
            self.assertEqual("macos-aarch64", lanes.proxy_platform())
        with patch("code4me_e2e.runtime._platform_tag", return_value=("linux", "x64")):
            self.assertEqual("linux-x64", lanes.proxy_platform())


class LayerLegTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = lanes.LegContext(scenario=object(), leg_dir=Path(self.temp.name), provision=False, keep_stack=True)

    def run_layer(self, layer, layers, rc, steps=(), write=True):
        seen = {}

        def fake(scenario, *, run_dir, keep_stack, as_json, layer, provision):
            seen.update(layer=layer, keep_stack=keep_stack, provision=provision, run_dir=run_dir)
            if write:
                (Path(run_dir) / "report.json").write_text(json.dumps({"steps": list(steps), "layers": layers}))
            return rc

        with patch.object(suite, "run", side_effect=fake):
            result = lanes.layer_runner(layer)(self.ctx)
        return result, seen

    def test_a_passing_layer(self):
        found = {"id": "relay.x", "title": "T.", "severity": "high", "where": {}, "code": [], "cases": ["a"]}
        result, seen = self.run_layer("backend", [{"layer": "backend", "status": "PASS", "reason": ""}], 0,
                                      steps=[{"id": "doctor", "status": "PASS"},
                                             {"id": "relay_provider_errors", "status": "PASS",
                                              "details": {"findings": [found]}},
                                             {"id": "revoke", "status": "PASS"}])
        self.assertEqual(lanes.PASS, result.status)
        self.assertEqual({"doctor": "PASS", "relay_provider_errors": "PASS", "revoke": "PASS", "layer.backend": "PASS"},
                         result.checks)
        self.assertEqual([found], result.findings)
        self.assertEqual({"layer": "backend", "keep_stack": True, "provision": False,
                          "run_dir": str(self.ctx.leg_dir)}, seen)

    def test_layer_outcomes_map_like_the_gate(self):
        cases = (
            ("blocked prerequisite", [{"layer": "backend", "status": "BLOCKED", "reason": "docker: start Docker"}], 1,
             lanes.BLOCKED, "backend: docker: start Docker"),
            ("plugin failed, backend not attempted", [{"layer": "plugin", "status": "FAIL", "reason": ""},
                                                      {"layer": "backend", "status": "NOT_ATTEMPTED", "reason": "x"}],
             1, lanes.FAIL, "plugin: fail"),
            ("cleanup failed after passing layers", [{"layer": "backend", "status": "PASS", "reason": ""}], 1,
             lanes.FAIL, "suite.run exited 1"),
            ("only not attempted", [{"layer": "plugin", "status": "NOT_ATTEMPTED", "reason": ""}], 1,
             lanes.FAIL, "suite.run exited 1"),
            ("exit 0 without layers", [], 0, lanes.FAIL, "without layer results"),
        )
        for label, layers, rc, status, reason in cases:
            with self.subTest(label):
                result, _ = self.run_layer("plugin", layers, rc)
                self.assertEqual(status, result.status)
                self.assertIn(reason, result.reason)

    def test_a_missing_report_fails(self):
        result, _ = self.run_layer("browser", None, 0, write=False)
        self.assertEqual(lanes.FAIL, result.status)
        self.assertIsNone(result.report)

    def test_a_stale_report_is_removed_before_the_layer_runs(self):
        # A7: a report.json an earlier run left in the directory is never read as this run's.
        (self.ctx.leg_dir / "report.json").write_text(json.dumps({
            "steps": [{"id": "doctor", "status": "PASS"}], "layers": [{"layer": "browser", "status": "PASS"}]}))
        result, _ = self.run_layer("browser", None, 0, write=False)
        self.assertEqual(lanes.FAIL, result.status)
        self.assertIsNone(result.report)
        self.assertEqual({}, result.checks)

    def test_the_full_gate_removes_a_stale_report_too(self):
        gate_dir = self.ctx.leg_dir / "gate"
        gate_dir.mkdir()
        (gate_dir / "report.json").write_text(json.dumps({"layers": [{"layer": "ui", "status": "PASS"}]}))
        leg_dir = self.ctx.leg_dir / "ui"
        leg_dir.mkdir()
        with patch.object(suite, "run", return_value=0):
            result = lanes.FullGate().runner("ui")(lanes.LegContext(scenario=None, leg_dir=leg_dir))
        self.assertEqual(lanes.FAIL, result.status)
        self.assertIn("without a 'ui' layer result", result.reason)


class LaneCliTest(unittest.TestCase):
    def test_lane_and_layer_are_mutually_exclusive(self):
        for argv in (["test", "--lane", "fast", "--layer", "backend"], ["test", "--layer=all", "--lane=pr"],
                     ["test", "--lane", "pr", "--lay", "browser"]):
            with self.subTest(argv), patch.object(lanes, "run_lane") as run_lane, \
                    contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as raised:
                cli._main(argv)
            self.assertEqual(2, raised.exception.code)
            self.assertIn("not allowed with argument --layer", err.getvalue())
            run_lane.assert_not_called()

    def test_test_lane_dispatches_to_the_lane_runner(self):
        with patch.object(lanes, "run_lane", return_value=0) as run_lane, patch.object(suite, "run") as gate:
            self.assertEqual(0, cli._main(["test", "--lane", "pr", "--json", "--no-setup", "--keep-stack",
                                           "--run-dir", "/tmp/x"]))
        gate.assert_not_called()
        args, kwargs = run_lane.call_args
        self.assertEqual("pr", args[0])
        self.assertEqual({"run_dir": "/tmp/x", "keep_stack": True, "as_json": True, "provision": False,
                          "gates": {}}, kwargs)

    def test_gates_reach_the_candidate_lane_and_nothing_else(self):
        with patch.object(lanes, "run_lane", return_value=0) as run_lane:
            self.assertEqual(0, cli._main(["test", "--lane", "candidate", "--gate", "windows_chain=PASS",
                                           "--gate", "release_train_online=FAIL"]))
        self.assertEqual({"windows_chain": "PASS", "release_train_online": "FAIL"}, run_lane.call_args.kwargs["gates"])
        refused = (["test", "--lane", "pr", "--gate", "windows_chain=PASS"],
                   ["test", "--gate", "windows_chain=PASS"],
                   ["test", "--lane", "candidate", "--gate", "windows=PASS"],
                   ["test", "--lane", "candidate", "--gate", "windows_chain=pass"],
                   ["test", "--lane", "candidate", "--gate", "windows_chain"],
                   ["test", "--lane", "candidate", "--gate", "windows_chain=PASS", "--gate", "windows_chain=FAIL"])
        for argv in refused:
            with self.subTest(argv), patch.object(lanes, "run_lane") as run_lane, \
                    contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as raised:
                cli._main(argv)
            self.assertEqual(2, raised.exception.code)
            self.assertIn("--gate", err.getvalue())
            run_lane.assert_not_called()

    def test_the_ide_options_with_a_lane(self):
        with patch.object(lanes, "run_lane", return_value=0) as run_lane:
            self.assertEqual(0, cli._main(["test", "--lane", "nightly", "--ide-version", "2026.3.2"]))
        self.assertEqual("2026.3.2", run_lane.call_args.kwargs["ide_version"])
        with patch.object(lanes, "run_lane", return_value=0) as run_lane:
            self.assertEqual(0, cli._main(["test", "--lane", "nightly"]))
        self.assertNotIn("ide_version", run_lane.call_args.kwargs, "not chosen: the lane is called as before")
        refused = {("test", "--lane", "pr", "--ide-version", "2026.3.2"): "--ide-version",
                   ("test", "--lane", "fast", "--ide-version", "2026.2.2"): "--ide-version",
                   ("test", "--lane", "nightly", "--ide-steps", "all"): "--ide-steps",
                   ("test", "--lane", "nightly", "--ide-repeat", "20"): "--ide-repeat",
                   ("test", "--lane", "nightly", "--ide-version", "2026.1.1"): "--ide-version"}
        for argv, named in refused.items():
            with self.subTest(argv), patch.object(lanes, "run_lane") as run_lane, \
                    contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as raised:
                cli._main(list(argv))
            self.assertEqual(2, raised.exception.code)
            self.assertIn(named, err.getvalue())
            run_lane.assert_not_called()

    def test_test_without_lane_still_runs_the_gate(self):
        with patch.object(lanes, "run_lane") as run_lane, patch.object(suite, "run", return_value=0) as gate:
            self.assertEqual(0, cli._main(["test", "--layer", "backend", "--json"]))
        run_lane.assert_not_called()
        self.assertEqual("backend", gate.call_args.kwargs["layer"])

    def test_a_lane_takes_the_workspace_lock_and_readiness_does_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".cache").mkdir()
            with (root / ".cache" / "run.lock").open("w") as held, patch.object(cli.stack, "E2E_DIR", root):
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(lanes, "run_lane", return_value=0) as run_lane, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(2, cli.main(["test", "--lane", "fast"]))
                self.assertIn("Another e2e command is running", err.getvalue())
                run_lane.assert_not_called()
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    rc = cli.main(["readiness", "--runs-dir", str(root / "runs"), "--json"])
                self.assertEqual(1, rc)
                self.assertEqual("UNKNOWN", json.loads(out.getvalue())["verdict"])


if __name__ == "__main__":
    unittest.main()
