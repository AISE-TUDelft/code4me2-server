"""Readiness: the verdict from hand-written evidence records.

Every way to read "ready" out of evidence that does not prove it has its own test (INV2):
no evidence, expired, other tree, dirty, local instead of CI, BLOCKED, NOT_ATTEMPTED and a
tree that changed during the run. The records here are written by hand, not by the lane
runner, so the rules are pinned independently of how records are produced.
"""
import dataclasses
import io
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from code4me_e2e import claims, cli, lanes, readiness

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
SERVER, PLUGIN = "5" * 40, "7" * 40
OTHER_SERVER = "6" * 40
RUN_URL = "https://github.com/org/code4me2-server/actions/runs/1"

#: Every leg a lane runs (the production probe has its own records).
LANE_LEGS = sorted({claim.leg for claim in claims.CLAIMS} - {"probe", "edge_probe"})
LOCAL_CLAIMS = [claim.id for claim in claims.CLAIMS if "local" in claim.levels]
CANDIDATE_CLAIMS = [claim.id for claim in claims.CLAIMS if "candidate" in claim.levels]
#: The production claims the probe proves (the edge claim is pending until the next runtime release).
PRODUCTION_CLAIMS = [claim.id for claim in claims.CLAIMS if "production" in claim.levels and claim.leg == "probe"]


def repository(commit, *, dirty=False, fingerprint=None):
    return {"path": "/workspace/repo", "commit": commit, "branch": "main", "dirty": dirty,
            "fingerprint": fingerprint or f"{commit[:6]}-{'dirty' if dirty else 'clean'}"}


def tree(server=SERVER, plugin=PLUGIN, *, server_dirty=False, server_fingerprint=None):
    return {"code4me2-server": repository(server, dirty=server_dirty, fingerprint=server_fingerprint),
            "code4me2": repository(plugin)}


def leg(leg_id, status="PASS", checks=None, reason=""):
    named = {name for claim in claims.CLAIMS if claim.leg == leg_id for name in claim.checks}
    return {"id": leg_id, "status": status, "reason": reason, "seconds": 1.0, "report": None,
            "checks": dict({name: "PASS" for name in named}, **(checks or {}))}


def stored_claims(legs, status=None):
    """The record's own claim list: PROVEN for a PASS leg unless ``status`` says otherwise."""
    entries = []
    for entry in legs:
        for claim in claims.CLAIMS:
            if claim.leg == entry["id"]:
                entries.append({"id": claim.id, "leg": claim.leg, "checks": {},
                                "status": status or ("PROVEN" if entry["status"] == "PASS" else "NOT_RUN")})
    return entries


def record(*, legs=None, current=None, origin="local", run_url=None, age=timedelta(hours=1), lane="candidate",
           changed=False, claim_status=None, claim_list=None, findings=()):
    legs = [leg(leg_id) for leg_id in LANE_LEGS] if legs is None else legs
    state = tree() if current is None else current
    finished = NOW - age
    return {"schema": lanes.SCHEMA, "run_id": "r", "lane": lane, "origin": origin, "run_url": run_url,
            "started_at": (finished - timedelta(minutes=5)).isoformat(), "finished_at": finished.isoformat(),
            "tree": state, "tree_after": state, "tree_changed_during_run": changed,
            "model": dict(lanes.MODEL), "legs": legs,
            "claims": stored_claims(legs, claim_status) if claim_list is None else claim_list,
            "findings": [dict(item) for item in findings], "decisions_changed_in_tree": False,
            "ok": True, "lane_json": "/x/lane.json"}


def ci_record(**kwargs):
    kwargs.setdefault("origin", "ci")
    kwargs.setdefault("run_url", RUN_URL)
    return record(**kwargs)


#: The production probe's checks (src/agents/provider_probe.py CHECK_IDS) and its stored claims (its CLAIMS).
PROBE_CHECKS = ("key_valid", "model_listed", "model_priced", "quota_headroom", "one_token_call")
PROBE_CLAIMS = (("production.probe", ()), ("production.key_valid", ("key_valid",)),
                ("production.model_listed", ("model_listed",)), ("production.quota_headroom", ("quota_headroom",)),
                ("production.one_token_call", ("one_token_call",)))


def production_record(*, deployed=(SERVER, PLUGIN), age=timedelta(hours=1), probe=None, checks=None,
                      scope=None):
    """The probe's output as issue 07 prints it: its own stored claims, computed from its own checks."""
    probe_leg = probe or dict(leg("probe"), checks=dict({name: "PASS" for name in PROBE_CHECKS}, **(checks or {})))
    finished = NOW - age
    stored = [{"id": claim_id, "leg": "probe", "leg_status": probe_leg["status"], "checks": {},
               "status": lanes.claim_status(claims.Claim(claim_id, "X.", "production", "probe", needed, 12,
                                                         ("production",)), probe_leg)}
              for claim_id, needed in PROBE_CLAIMS]
    return {"schema": lanes.SCHEMA, "run_id": "p", "lane": "production", "origin": "production", "run_url": None,
            "started_at": finished.isoformat(), "finished_at": finished.isoformat(),
            "deployed": {"code4me2-server": deployed[0], "code4me2": deployed[1]},
            "scope": {"connection_labels": None} if scope is None else scope,
            "model": {"mode": "production", "allow_call": True, "one_token_calls": 1},
            "legs": [probe_leg], "claims": stored, "ok": probe_leg["status"] == "PASS"}


class ReadinessBase(unittest.TestCase):
    """Helpers: a runs directory, CI bundles, the owner's registry, and the verdict."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs = Path(self.temp.name) / "runs"
        self.runs.mkdir()
        self.count = 0
        #: ``--evidence`` arguments: the CI bundles written with :meth:`bundle`.
        self.evidence = []
        #: The owner's registry of the tree under test (e2e/known-findings.json), empty unless a test decides.
        self.registry = Path(self.temp.name) / "known-findings.json"
        self.decide()
        self.changed_in_tree = False

    def decide(self, *entries):
        self.registry.write_text(json.dumps({"schema": 1, "decisions": list(entries)}))

    @staticmethod
    def per_ide(document):
        """A record that ran the IDE layer and names no IDE version stands for one run per version (issue 21: the
        IDE claims are per version, and one lane run launches one IDE); every other record is written as given."""
        legs = document.get("legs") if isinstance(document, dict) else None
        if not isinstance(legs, list) or "ide_version" in document or document.get("lane") == "production" \
                or not any(isinstance(item, dict) and item.get("id") in claims.IDE_LEGS for item in legs):
            return [("", document)]
        return [(f"-{version}", dict(document, ide_version=version)) for version in claims.IDE_VERSIONS]

    def write(self, *documents):
        for document in documents:
            self.count += 1
            for suffix, copy in self.per_ide(document):
                path = self.runs / f"run-{self.count:02d}{suffix}" / "lane.json"
                path.parent.mkdir()
                path.write_text(json.dumps(copy))

    def bundle(self, *documents):
        """Write records as a downloaded CI bundle outside the runs directory, passed with --evidence."""
        for document in documents:
            self.count += 1
            directory = Path(self.temp.name) / "downloads" / f"bundle-{self.count:02d}"
            for suffix, copy in self.per_ide(document):
                (directory / (suffix.lstrip("-") or ".")).mkdir(parents=True, exist_ok=True)
                (directory / (suffix.lstrip("-") or ".") / "lane.json").write_text(json.dumps(copy))
            self.evidence.append(str(directory))

    def evaluate(self, current=None, *, level="local", evidence=None, catalogue=claims.CLAIMS):
        current = tree() if current is None else current
        evidence = self.evidence if evidence is None else evidence
        records, ignored = readiness.load_evidence(self.runs, list(evidence), NOW)
        return readiness.evaluate(current, records, now=NOW, requested=level, catalogue=catalogue, ignored=ignored,
                                  registry=lanes.load_registry(self.registry),
                                  decisions_changed_in_tree=self.changed_in_tree, registry_file=str(self.registry))

    def run_main(self, current=None, *, level="local", evidence=None, as_json=True):
        out = io.StringIO()
        evidence = self.evidence if evidence is None else evidence
        args = Namespace(level=level, evidence=list(evidence), runs_dir=str(self.runs), as_json=as_json)
        rc = readiness.main(args, read_tree=lambda: tree() if current is None else current, now=NOW, stream=out,
                            registry_path=self.registry, decisions_changed=lambda: self.changed_in_tree,
                            head_registry=lambda: lanes.load_registry(self.registry))
        return rc, out.getvalue()

    @staticmethod
    def status(document, claim_id, level="local"):
        return next(item for item in document["claims"] if item["id"] == claim_id)["status"][level]

    def statuses(self, document, claim_ids, level):
        return {self.status(document, claim_id, level) for claim_id in claim_ids}


class ReadinessTest(ReadinessBase):
    # -- no evidence -------------------------------------------------------------------

    def test_no_evidence_is_unknown_and_lists_every_claim_as_not_proven(self):
        rc, out = self.run_main()
        document = json.loads(out)
        self.assertEqual((1, "UNKNOWN"), (rc, document["verdict"]))
        listed = [item["id"] for item in document["not_proven"] if item["kind"] == "claim"]
        self.assertEqual([claim.id for claim in claims.CLAIMS], listed)
        outside = [item["statement"] for item in document["not_proven"] if item["kind"] == "no_lane_proves"]
        self.assertEqual([text for _, text in claims.NO_LANE_PROVES], outside)
        for item in document["not_proven"]:
            if item["kind"] == "claim":
                self.assertEqual(set(item["status"]), set(item["why"]))
                self.assertEqual(set(item["status"]), set(item["prove_with"]))
        self.assertFalse(any(state["holds"] for state in document["levels"].values()))
        self.assertTrue(document["next"])

    # -- the positive levels (so the negative tests below mean something) ----------------

    def test_local_evidence_for_this_exact_tree_is_local_green_and_nothing_more(self):
        self.write(record())
        document = self.evaluate()
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        self.assertIn("says nothing about deploying", document["meaning"])
        self.assertEqual({"PROVEN"}, self.statuses(document, LOCAL_CLAIMS, "local"))
        self.assertEqual((0, 1, 1), tuple(self.run_main(level=level)[0] for level in ("local", "candidate",
                                                                                       "production")))

    def test_ci_evidence_for_the_exact_clean_commits_is_candidate_ready(self):
        self.bundle(ci_record())
        document = self.evaluate(level="candidate")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        self.assertTrue(document["requested_level_holds"])
        self.assertEqual({"PROVEN"}, self.statuses(document, CANDIDATE_CLAIMS, "candidate"))
        self.assertFalse(document["levels"]["production"]["holds"])
        self.assertEqual((0, 0, 1), tuple(self.run_main(level=level)[0] for level in ("local", "candidate",
                                                                                       "production")))

    def test_production_verified_needs_candidate_ready_for_the_deployed_pair_and_a_fresh_probe(self):
        self.bundle(ci_record())
        self.bundle(production_record())
        document = self.evaluate(level="production")
        self.assertEqual("PRODUCTION_VERIFIED", document["verdict"])
        self.assertEqual(0, self.run_main(level="production")[0])
        outside = [item for item in document["not_proven"] if item["kind"] == "no_lane_proves"]
        self.assertEqual(len(claims.NO_LANE_PROVES), len(outside), "even the top verdict says what it did not prove")

    # -- INV2: local instead of CI ------------------------------------------------------

    def test_local_evidence_never_yields_candidate_ready(self):
        self.write(record(lane="candidate"), production_record())
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        self.assertEqual({"UNKNOWN"}, self.statuses(document, CANDIDATE_CLAIMS, "candidate"))
        whys = {item["why"] for item in document["levels"]["candidate"]["blocking_claims"]}
        self.assertEqual({"local evidence never counts for a candidate"}, whys)
        self.assertEqual(1, self.run_main(level="candidate")[0])
        self.assertEqual(1, self.run_main(level="production")[0])

    def test_ci_evidence_without_a_run_url_never_makes_a_candidate(self):
        self.bundle(ci_record(run_url=None))
        document = self.evaluate()
        self.assertEqual("LOCAL_GREEN", document["verdict"], "it still counts as evidence of the commits")
        self.assertEqual({"UNKNOWN"}, self.statuses(document, CANDIDATE_CLAIMS, "candidate"))
        whys = {item["why"] for item in document["levels"]["candidate"]["blocking_claims"]}
        self.assertEqual({"CI evidence without a run_url"}, whys)

    # -- INV2: dirty -------------------------------------------------------------------

    def test_a_dirty_tree_is_never_candidate_ready(self):
        dirty = tree(server_dirty=True)
        self.bundle(ci_record())
        self.write(record(current=dirty), production_record())
        document = self.evaluate(dirty, level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        self.assertFalse(document["levels"]["candidate"]["holds"])
        self.assertEqual([{"condition": "clean_tree", "why": "code4me2-server is dirty"}],
                         document["levels"]["candidate"]["conditions"])
        self.assertEqual(1, self.run_main(dirty, level="candidate")[0])
        self.assertIn("commit the changes in code4me2-server", json.dumps(document["next"]))

    def test_ci_evidence_proves_commits_so_it_never_proves_a_dirty_working_tree(self):
        dirty = tree(server_dirty=True)
        self.write(ci_record())
        document = self.evaluate(dirty)
        self.assertEqual("UNKNOWN", document["verdict"])
        self.assertEqual({"UNKNOWN"}, self.statuses(document, LOCAL_CLAIMS, "local"))
        self.assertIn("current tree is not clean", document["levels"]["local"]["blocking_claims"][0]["why"])

    def test_a_ci_run_on_a_dirty_tree_never_counts(self):
        self.bundle(ci_record(current=tree(server_dirty=True)))
        document = self.evaluate(level="candidate")
        self.assertEqual("UNKNOWN", document["verdict"])
        self.assertIn("was not clean", document["levels"]["candidate"]["blocking_claims"][0]["why"])

    def test_an_unreadable_repository_is_never_clean(self):
        unreadable = tree()
        unreadable["code4me2"] = {"path": None, "commit": None, "branch": None, "dirty": True, "fingerprint": None,
                                  "error": "repository not found"}
        self.bundle(ci_record())
        self.write(record(current=unreadable))
        document = self.evaluate(unreadable, level="candidate")
        self.assertEqual("UNKNOWN", document["verdict"], "an unreadable tree matches no evidence, not even itself")
        self.assertIn("unreadable", document["levels"]["candidate"]["conditions"][0]["why"])

    # -- INV2: other tree --------------------------------------------------------------

    def test_evidence_of_another_tree_is_unknown(self):
        cases = {
            "other fingerprint, same commit": (record(current=tree(server_dirty=True, server_fingerprint="before")),
                                               tree(server_dirty=True, server_fingerprint="after")),
            "other commit (local)": (record(current=tree(server=OTHER_SERVER)), tree()),
            "other commit (CI)": (ci_record(current=tree(server=OTHER_SERVER)), tree()),
        }
        for label, (evidence, current) in cases.items():
            with self.subTest(label):
                for path in self.runs.glob("*/lane.json"):
                    path.unlink()
                    path.parent.rmdir()
                self.evidence = []
                (self.bundle if evidence["origin"] == "ci" else self.write)(evidence)
                document = self.evaluate(current, level="candidate")
                self.assertEqual("UNKNOWN", document["verdict"])
                self.assertEqual({"UNKNOWN"}, self.statuses(document, LOCAL_CLAIMS, "local"))
                self.assertEqual({"UNKNOWN"}, self.statuses(document, CANDIDATE_CLAIMS, "candidate"))

    # -- INV2: tree changed during the run ---------------------------------------------

    def test_a_run_whose_tree_changed_counts_for_nothing(self):
        self.write(record(changed=True), ci_record(changed=True))
        document = self.evaluate(level="candidate")
        self.assertEqual("UNKNOWN", document["verdict"])
        why = document["levels"]["local"]["blocking_claims"][0]["why"]
        self.assertEqual("the tree changed during that run", why)

    def test_a_failure_from_a_run_whose_tree_changed_is_not_red_either(self):
        self.write(record(legs=[leg(leg_id, "FAIL" if leg_id == "chain" else "PASS") for leg_id in LANE_LEGS],
                          changed=True))
        self.assertEqual("UNKNOWN", self.evaluate()["verdict"])

    # -- INV2: BLOCKED and NOT_ATTEMPTED -----------------------------------------------

    def test_blocked_is_never_proof(self):
        legs = [leg(leg_id, "BLOCKED" if leg_id == "backend" else "PASS", reason="backend: docker: start Docker")
                for leg_id in LANE_LEGS]
        # The stored claims even claim PROVEN: the leg's own status still decides.
        self.write(record(legs=legs, claim_status="PROVEN"))
        document = self.evaluate()
        self.assertEqual("UNKNOWN", document["verdict"], "blocked is neither green nor red")
        backend = [claim.id for claim in claims.CLAIMS if claim.leg == "backend"]
        self.assertEqual({"UNKNOWN"}, self.statuses(document, backend, "local"))
        self.assertEqual("PROVEN", self.status(document, "chain.passes"))
        why = next(item["why"] for item in document["levels"]["local"]["blocking_claims"]
                   if item["claim"] == "backend.workflow")
        self.assertIn("blocked", why)
        self.assertIn("start Docker", why)

    def test_not_attempted_is_never_proof(self):
        legs = [leg(leg_id, "NOT_ATTEMPTED" if leg_id == "chain" else "PASS") for leg_id in LANE_LEGS]
        self.write(record(legs=legs, claim_status="PROVEN"))
        document = self.evaluate()
        self.assertEqual("UNKNOWN", document["verdict"])
        chain = [claim.id for claim in claims.CLAIMS if claim.leg == "chain"]
        self.assertEqual({"UNKNOWN"}, self.statuses(document, chain, "local"))

    def test_skipped_informational_or_missing_checks_are_never_proof(self):
        for label, value in (("skipped", "SKIP"), ("informational", "INFO"), ("missing", None)):
            with self.subTest(label):
                checks = {"tool.git_version": value} if value else {}
                chain = leg("chain", checks=checks)
                if value is None:
                    del chain["checks"]["tool.git_version"]
                legs = [chain if leg_id == "chain" else leg(leg_id) for leg_id in LANE_LEGS]
                self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
                self.write(record(legs=legs, claim_status="PROVEN"))
                document = self.evaluate()
                self.assertEqual("UNKNOWN", self.status(document, "chain.tools"))
                self.assertEqual("UNKNOWN", document["verdict"])

    # -- INV2: expired -----------------------------------------------------------------

    def test_expired_production_evidence_is_unknown(self):
        self.bundle(ci_record())
        self.bundle(production_record(age=timedelta(hours=13)))
        document = self.evaluate(level="production")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        self.assertEqual({"UNKNOWN"}, self.statuses(document, PRODUCTION_CLAIMS, "production"))
        why = document["levels"]["production"]["blocking_claims"][0]["why"]
        self.assertTrue(why.startswith("expired"), why)
        self.assertEqual(1, self.run_main(level="production")[0])

    def test_expiry_applies_to_any_claim_with_a_ttl_and_to_failures_too(self):
        catalogue = [dataclasses.replace(claim, ttl_hours=2) if claim.id == "harness.unit_tests" else claim
                     for claim in claims.CLAIMS]
        self.write(record(age=timedelta(hours=3)))
        document = self.evaluate(catalogue=catalogue)
        self.assertEqual("UNKNOWN", document["verdict"])
        self.assertEqual("UNKNOWN", self.status(document, "harness.unit_tests"))
        self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
        self.write(record(legs=[leg(leg_id, "FAIL" if leg_id == "harness_tests" else "PASS")
                                for leg_id in LANE_LEGS], age=timedelta(hours=3)))
        self.assertEqual("UNKNOWN", self.evaluate(catalogue=catalogue)["verdict"], "an expired failure is not RED")

    def test_a_record_from_the_future_is_ignored(self):
        self.write(record(age=-timedelta(hours=1)))
        document = self.evaluate()
        self.assertEqual("UNKNOWN", document["verdict"])
        self.assertEqual("finished_at lies in the future", document["evidence"]["ignored"][0]["why"])

    # -- production evidence -----------------------------------------------------------

    def test_production_evidence_of_another_deployed_pair_proves_nothing(self):
        self.bundle(ci_record())
        self.bundle(production_record(deployed=(OTHER_SERVER, PLUGIN)))
        document = self.evaluate(level="production")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        self.assertEqual("deployed_pair", document["levels"]["production"]["conditions"][0]["condition"])

    def test_production_evidence_alone_is_not_production_verified(self):
        self.write(record())
        self.bundle(production_record())
        document = self.evaluate(level="production")
        self.assertEqual("LOCAL_GREEN", document["verdict"], "PRODUCTION_VERIFIED needs CANDIDATE_READY first")
        self.assertEqual({"PROVEN"}, self.statuses(document, PRODUCTION_CLAIMS, "production"))
        self.assertFalse(document["levels"]["production"]["holds"])

    def test_lane_records_never_prove_production_claims(self):
        forged = record(legs=[leg(leg_id) for leg_id in LANE_LEGS] + [leg("probe")])
        self.bundle(ci_record())
        self.write(forged)
        document = self.evaluate(level="production")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        self.assertEqual({"UNKNOWN"}, self.statuses(document, PRODUCTION_CLAIMS, "production"))

    # -- RED and how records combine ---------------------------------------------------

    def test_a_failed_commit_gate_claim_is_red_whatever_else_holds(self):
        self.bundle(ci_record(age=timedelta(hours=2)))
        self.write(record(legs=[leg(leg_id, "FAIL" if leg_id == "chain" else "PASS",
                                    checks={"tool.edit_file": "FAIL"} if leg_id == "chain" else None)
                                for leg_id in LANE_LEGS]))
        document = self.evaluate(level="candidate")
        self.assertEqual("RED", document["verdict"])
        self.assertTrue(document["meaning"].startswith("Do not commit"))
        self.assertFalse(document["requested_level_holds"])
        for level in ("local", "candidate", "production"):
            self.assertEqual(1, self.run_main(level=level)[0])
        self.assertEqual("FAILED", self.status(document, "chain.tools"))
        self.assertEqual("PROVEN", self.status(document, "chain.telemetry"), "checks that passed stay proven")
        self.assertIn("tool.edit_file", next(item["why"]["local"] for item in document["not_proven"]
                                             if item["id"] == "chain.tools"))

    def test_a_failed_candidate_only_claim_is_not_red(self):
        self.write(record(legs=[leg(leg_id, "FAIL" if leg_id == "browser" else "PASS") for leg_id in LANE_LEGS]))
        document = self.evaluate()
        self.assertEqual("LOCAL_GREEN", document["verdict"])

    def test_the_newest_decisive_record_decides(self):
        failing = [leg(leg_id, "FAIL" if leg_id == "chain" else "PASS") for leg_id in LANE_LEGS]
        self.write(record(legs=failing, age=timedelta(hours=2)), record(age=timedelta(hours=1)))
        self.assertEqual("LOCAL_GREEN", self.evaluate()["verdict"])
        self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
        self.write(record(age=timedelta(hours=2)), record(legs=failing, age=timedelta(hours=1)))
        self.assertEqual("RED", self.evaluate()["verdict"])

    def test_a_newer_blocked_run_does_not_erase_proof_of_the_same_tree(self):
        blocked = [leg(leg_id, "BLOCKED" if leg_id == "backend" else "PASS") for leg_id in LANE_LEGS]
        self.write(record(age=timedelta(hours=2)), record(legs=blocked, age=timedelta(hours=1)))
        self.assertEqual("LOCAL_GREEN", self.evaluate()["verdict"])

    def test_the_stored_status_and_the_leg_must_agree(self):
        cases = (
            ("stored PROVEN, leg FAIL", record(legs=[leg(leg_id, "FAIL" if leg_id == "backend" else "PASS")
                                                     for leg_id in LANE_LEGS], claim_status="PROVEN"), "RED"),
            ("stored FAILED, leg PASS", record(claim_status="FAILED"), "RED"),
            ("stored claims missing, leg PASS", record(claim_list=[]), "UNKNOWN"),
            ("stored PROVEN, leg missing", record(legs=[], claim_list=stored_claims(
                [leg(leg_id) for leg_id in LANE_LEGS], "PROVEN")), "UNKNOWN"),
        )
        for label, evidence, verdict in cases:
            with self.subTest(label):
                self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
                self.write(evidence)
                self.assertEqual(verdict, self.evaluate()["verdict"])

    # -- candidate evidence only through --evidence (issue 06, T7) ------------------------

    def test_a_ci_record_under_the_runs_directory_never_makes_a_candidate(self):
        # For example a local run with GitHub's environment variables set: it says origin ci.
        self.write(ci_record(), production_record())
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"], "it still proves the clean commits locally")
        self.assertEqual({"UNKNOWN"}, self.statuses(document, CANDIDATE_CLAIMS, "candidate"))
        whys = {item["why"] for item in document["levels"]["candidate"]["blocking_claims"]}
        self.assertEqual(1, len(whys))
        self.assertIn("--evidence", whys.pop())
        self.assertFalse(document["levels"]["production"]["holds"])
        self.assertEqual((1, 1), (self.run_main(level="candidate")[0], self.run_main(level="production")[0]))

    def test_evidence_arguments_inside_the_runs_directory_never_make_a_candidate(self):
        self.write(ci_record())
        inside = self.runs / "run-01"
        for label, evidence in (("its directory", [str(inside)]), ("its file", [str(inside / "lane.json")]),
                                ("the runs directory", [str(self.runs)])):
            with self.subTest(label):
                document = self.evaluate(level="candidate", evidence=evidence)
                self.assertEqual("LOCAL_GREEN", document["verdict"])
                self.assertEqual({"UNKNOWN"}, self.statuses(document, CANDIDATE_CLAIMS, "candidate"))
                self.assertEqual(1, self.run_main(level="candidate", evidence=evidence)[0])

    def test_local_evidence_passed_with_evidence_is_still_never_a_candidate(self):
        self.bundle(record())
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        whys = {item["why"] for item in document["levels"]["candidate"]["blocking_claims"]}
        self.assertEqual({"local evidence never counts for a candidate"}, whys)

    def test_a_bundle_file_or_directory_passed_with_evidence_is_a_candidate(self):
        self.bundle(ci_record())
        directory = Path(self.evidence[0])
        files = [str(directory / version / "lane.json") for version in claims.IDE_VERSIONS]  # one run per IDE
        for label, evidence in (("directory", [str(directory)]), ("file", files),
                                ("parent directory", [str(directory.parent)])):
            with self.subTest(label):
                self.assertEqual("CANDIDATE_READY", self.evaluate(level="candidate", evidence=evidence)["verdict"])

    # -- production pairs through the candidate when the plugin commit is null (issue 06, T7)

    def test_a_null_plugin_commit_pairs_with_the_candidate_tested_plugin(self):
        self.bundle(ci_record())
        self.bundle(production_record(deployed=(SERVER, None)))
        document = self.evaluate(level="production")
        self.assertEqual("PRODUCTION_VERIFIED", document["verdict"])
        deployed = document["levels"]["production"]["deployed"]
        self.assertEqual((SERVER, PLUGIN, "candidate evidence"),
                         (deployed["code4me2-server"], deployed["code4me2"], deployed["plugin_from"]))
        self.assertEqual(f"production runs server {SERVER}, which was candidate-tested with plugin {PLUGIN}",
                         deployed["statement"])
        self.assertEqual(sorted(str(Path(self.evidence[0]) / version / "lane.json") for version in claims.IDE_VERSIONS),
                         sorted(deployed["candidate_evidence"]), "the candidate's run on each IDE version")
        rc, out = self.run_main(level="production", as_json=False)
        self.assertEqual(0, rc)
        self.assertIn(f"which was candidate-tested with plugin {PLUGIN}", out)

    def test_a_null_plugin_commit_stays_below_production_without_candidate_proof(self):
        dirty = tree(server_dirty=True)
        cases = {
            "local evidence only": (lambda: self.write(record()), tree(), "LOCAL_GREEN"),
            "CI evidence only under e2e/runs": (lambda: self.write(ci_record()), tree(), "LOCAL_GREEN"),
            "CI evidence of another plugin commit": (lambda: self.bundle(ci_record(current=tree(plugin="8" * 40))),
                                                     tree(), "UNKNOWN"),
            "candidate of this pair, current plugin moved on": (lambda: self.bundle(ci_record()),
                                                                tree(plugin="8" * 40), "UNKNOWN"),
            "dirty tree": (lambda: (self.bundle(ci_record()), self.write(record(current=dirty))), dirty, "LOCAL_GREEN"),
        }
        for label, (arrange, current, verdict) in cases.items():
            with self.subTest(label):
                self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
                self.evidence = []
                arrange()
                self.bundle(production_record(deployed=(SERVER, None)))
                document = self.evaluate(current, level="production")
                self.assertEqual(verdict, document["verdict"])
                self.assertFalse(document["levels"]["production"]["holds"])
                deployed = document["levels"]["production"]["deployed"]
                self.assertEqual((None, None), (deployed["code4me2"], deployed["plugin_from"]),
                                 "no plugin commit is named without candidate proof")
                self.assertIn("CANDIDATE_READY does not hold", deployed["statement"])
                self.assertEqual(1, self.run_main(current, level="production")[0])

    def test_a_null_plugin_commit_still_needs_the_deployed_server_commit_and_a_fresh_passing_probe(self):
        failing_probe = leg("probe", "FAIL", checks={"one_token_call": "FAIL"})
        cases = {
            "another server commit": (production_record(deployed=(OTHER_SERVER, None)), "deployed_pair"),
            "expired probe": (production_record(deployed=(SERVER, None), age=timedelta(hours=13)), None),
            "failed probe": (production_record(deployed=(SERVER, None), probe=failing_probe), None),
        }
        for label, (production, condition) in cases.items():
            with self.subTest(label):
                self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
                self.evidence = []
                self.bundle(ci_record())
                self.bundle(production)
                document = self.evaluate(level="production")
                self.assertEqual("CANDIDATE_READY", document["verdict"])
                self.assertFalse(document["levels"]["production"]["holds"])
                conditions = [item["condition"] for item in document["levels"]["production"]["conditions"]]
                self.assertEqual([condition] if condition else [], conditions)
                self.assertEqual(1, self.run_main(level="production")[0])

    def test_a_named_plugin_commit_must_match_exactly_as_before(self):
        self.bundle(ci_record())
        self.bundle(production_record(deployed=(SERVER, "8" * 40)))
        document = self.evaluate(level="production")
        self.assertEqual("CANDIDATE_READY", document["verdict"], "the candidate-tested plugin does not stand in")
        self.assertEqual("deployed_pair", document["levels"]["production"]["conditions"][0]["condition"])
        self.assertIsNone(document["levels"]["production"]["deployed"])
        self.assertEqual({"UNKNOWN"}, self.statuses(document, PRODUCTION_CLAIMS, "production"))
        self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
        self.evidence = []
        self.bundle(ci_record(), production_record())
        deployed = self.evaluate(level="production")["levels"]["production"]["deployed"]
        self.assertEqual((PLUGIN, "production evidence"), (deployed["code4me2"], deployed["plugin_from"]))

    def test_a_production_record_must_name_the_server_commit_and_the_plugin_commit_or_null(self):
        def deployed_as(value):
            document = production_record()
            document["deployed"] = value
            return document
        bad = {
            "plugin key missing": deployed_as({"code4me2-server": SERVER}),
            "plugin empty": deployed_as({"code4me2-server": SERVER, "code4me2": ""}),
            "plugin not a string": deployed_as({"code4me2-server": SERVER, "code4me2": 7}),
            "server null": deployed_as({"code4me2-server": None, "code4me2": None}),
            "server missing": deployed_as({"code4me2": PLUGIN}),
            "not a mapping": deployed_as([SERVER, PLUGIN]),
        }
        self.bundle(ci_record())
        for label, document in bad.items():
            with self.subTest(label):
                self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
                self.write(document)
                result = self.evaluate(level="production")
                self.assertEqual("CANDIDATE_READY", result["verdict"])
                self.assertEqual(1, len(result["evidence"]["ignored"]))
                self.assertIn("production record must name", result["evidence"]["ignored"][0]["why"])

    # -- loading -----------------------------------------------------------------------

    def test_malformed_or_foreign_records_are_ignored(self):
        bad = {
            "not json": "{",
            "wrong schema": json.dumps(dict(record(), schema="something-else/1")),
            "no timezone": json.dumps(dict(record(), finished_at="2026-12-19T11:00:00")),
            "no tree": json.dumps({key: value for key, value in record().items() if key != "tree"}),
            "no changed flag": json.dumps({key: value for key, value in record().items()
                                           if key != "tree_changed_during_run"}),
            "unknown origin": json.dumps(dict(record(), origin="laptop")),
            "production without deployed": json.dumps({key: value for key, value in production_record().items()
                                                       if key != "deployed"}),
        }
        for index, text in enumerate(bad.values()):
            path = self.runs / f"bad-{index}" / "lane.json"
            path.parent.mkdir()
            path.write_text(text)
        document = self.evaluate()
        self.assertEqual("UNKNOWN", document["verdict"])
        self.assertEqual(len(bad), len(document["evidence"]["ignored"]))
        self.assertEqual([], document["evidence"]["records"])

    def test_evidence_arguments_take_files_and_directories(self):
        artifacts = Path(self.temp.name) / "artifacts" / "chain-ci" / "nested"
        for suffix, copy in self.per_ide(ci_record()):  # the candidate workflow's run on each IDE version
            (artifacts / suffix.lstrip("-")).mkdir(parents=True)
            (artifacts / suffix.lstrip("-") / "lane.json").write_text(json.dumps(copy))
        probe = Path(self.temp.name) / "probe-output.json"
        probe.write_text(json.dumps(production_record()))
        rc, out = self.run_main(level="production", evidence=[str(artifacts.parent.parent), str(probe),
                                                              str(Path(self.temp.name) / "absent")])
        document = json.loads(out)
        self.assertEqual((0, "PRODUCTION_VERIFIED"), (rc, document["verdict"]))
        self.assertEqual("no such file or directory", document["evidence"]["ignored"][0]["why"])

    # -- output --------------------------------------------------------------------------

    def test_output_shape(self):
        self.write(record())
        document = self.evaluate()
        self.assertEqual({"schema", "verdict", "meaning", "requested_level", "requested_level_holds", "evaluated_at",
                          "tree", "levels", "claims", "findings", "decisions", "decisions_changed_in_tree",
                          "not_proven", "next", "evidence"}, set(document))
        self.assertEqual(["local", "candidate", "production"], list(document["levels"]))
        self.assertEqual({"holds", "verdict", "conditions", "blocking_claims"}, set(document["levels"]["local"]))
        for step in document["next"]:
            self.assertEqual({"command", "why"}, set(step))
        candidate_next = " ".join(str(step["command"] or step["why"]) for step in document["next"])
        self.assertIn("local evidence never counts", candidate_next)
        self.assertIn("--level candidate --evidence", candidate_next)

    def test_next_names_the_lane_to_run_and_what_cannot_run_yet(self):
        missing = dataclasses.replace(lanes.LEGS["release_train"], available=False,
                                      unavailable_reason="the release-train file and its lint land with issue 06")
        with patch.object(lanes, "LEGS", dict(lanes.LEGS, release_train=missing)):
            document = self.evaluate()
        commands = [step["command"] for step in document["next"] if step["command"]]
        self.assertTrue(commands[0].endswith("test --lane pr --json"), commands)
        notes = " ".join(step["why"] for step in document["next"] if not step["command"])
        self.assertIn("release_train", notes)
        self.assertIn("issue 06", notes)
        # With every commit-gate leg available, nothing is listed as unable to run.
        document = self.evaluate()
        self.assertEqual([], [step["why"] for step in document["next"] if not step["command"]])
        release_train = next(item for item in document["not_proven"] if item["id"] == "release_train.pins")
        self.assertTrue(release_train["prove_with"]["local"].endswith("test --lane fast --json"))

    def test_human_summary(self):
        rc, out = self.run_main(as_json=False)
        self.assertEqual(1, rc)
        self.assertTrue(out.startswith("verdict: UNKNOWN"))
        for text in ("code4me2-server: 555555555555 on main (clean)", "local ", "candidate ", "production ",
                     "not proven:", "next:"):
            self.assertIn(text, out)

    def test_the_test_script_dispatches_readiness_and_changed_and_nothing_else(self):
        script = Path(readiness.paths.E2E_DIR) / "test"
        # Readiness takes no workspace lock, so this also works while a lane runs these tests.
        completed = subprocess.run([sys.executable, str(script), "readiness", "--json", "--runs-dir", str(self.runs)],
                                   capture_output=True, text=True, timeout=120)
        self.assertEqual(1, completed.returncode, completed.stderr)
        self.assertEqual("UNKNOWN", json.loads(completed.stdout)["verdict"])
        cases = {
            (): ["test"],
            ("--json",): ["test", "--json"],
            ("--layer", "backend", "--no-setup"): ["test", "--layer", "backend", "--no-setup"],
            ("--lane", "pr"): ["test", "--lane", "pr"],
            ("changedx",): ["test", "changedx"],
            ("--json", "readiness"): ["test", "--json", "readiness"],
            ("changed", "--json"): ["changed", "--json"],
            ("readiness", "--level", "candidate"): ["readiness", "--level", "candidate"],
        }
        for argv, expected in cases.items():
            with self.subTest(argv=argv):
                seen = []
                with patch.object(cli, "main", side_effect=lambda tokens: seen.append(tokens) or 0), \
                        patch.object(sys, "argv", [str(script), *argv]), self.assertRaises(SystemExit) as raised:
                    runpy.run_path(str(script), run_name="__main__")
                self.assertEqual((0, [expected]), (raised.exception.code, seen))



#: Hand-written findings in the shape the legs report (issue 11, G1), with the leg the lane adds.
RELAY_FINDING = {"id": "relay.failed_200_charged", "title": "A failed call costs the full hold.", "severity": "high",
                 "where": {"leg": "backend", "step": "relay_provider_errors", "check": "failed_call_not_charged"},
                 "code": ["src/agents/inference.py:819-823"], "cases": ["malformed-html"], "leg": "backend"}
CHAIN_FINDING = {"id": "runtime.model_gone_advises_resend", "title": "A gone model asks for a resend.",
                 "severity": "medium", "where": {"leg": "chain", "scenario": "provider-404-model-gone",
                                                 "check": "no_futile_resend_advice"},
                 "code": ["src/code4me2_agent/adapters.py:5173-5197"], "cases": ["provider-404-model-gone"],
                 "leg": "chain"}


def decision(finding_id, verdict="accepted"):
    return {"id": finding_id, "decision": verdict, "by": "owner", "date": "2026-12-19", "reason": "known, accepted"}


class FindingsTest(ReadinessBase):
    """G5 and INV1: findings are printed always, never decide LOCAL_GREEN, and block a candidate until decided."""

    def finding_conditions(self, document):
        return [item for item in document["levels"]["candidate"]["conditions"] if item["condition"] == "finding_open"]

    def test_findings_are_listed_open_and_do_not_touch_local_green(self):
        self.write(record(findings=[RELAY_FINDING, CHAIN_FINDING]))
        document = self.evaluate()
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        self.assertEqual(["relay.failed_200_charged", "runtime.model_gone_advises_resend"],
                         [item["id"] for item in document["findings"]])
        for item in document["findings"]:
            self.assertEqual(("open", None, ["local"]), (item["status"], item["decision"], item["levels"]))
        self.assertEqual(["backend"], document["findings"][0]["legs"])
        # The candidate level names each open finding with the sentence, beside the dirty-tree-free CI rule.
        self.assertEqual([{"condition": "finding_open", "finding": "relay.failed_200_charged",
                           "why": "relay.failed_200_charged needs the owner's decision or a fix"},
                          {"condition": "finding_open", "finding": "runtime.model_gone_advises_resend",
                           "why": "runtime.model_gone_advises_resend needs the owner's decision or a fix"}],
                         self.finding_conditions(document))
        rc, out = self.run_main(as_json=False)
        self.assertEqual(0, rc)
        self.assertIn("finding:   relay.failed_200_charged (high; open, needs the owner's decision or a fix)", out)

    def test_an_open_finding_in_candidate_evidence_blocks_candidate_ready(self):
        self.bundle(ci_record(findings=[RELAY_FINDING]))
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        self.assertFalse(document["levels"]["candidate"]["holds"])
        self.assertEqual([], document["levels"]["candidate"]["blocking_claims"], "every claim is proven")
        self.assertEqual(["relay.failed_200_charged"], [item["finding"] for item in self.finding_conditions(document)])
        self.assertEqual(["candidate", "local"], sorted(document["findings"][0]["levels"]))
        self.assertIn("relay.failed_200_charged", " ".join(step["why"] for step in document["next"]))
        self.assertEqual(1, self.run_main(level="candidate")[0])
        self.assertEqual(1, self.run_main(level="production")[0])

    def test_a_decided_finding_does_not_block(self):
        self.decide(decision("relay.failed_200_charged"), decision("runtime.model_gone_advises_resend", "wont_fix"))
        self.bundle(ci_record(findings=[RELAY_FINDING, CHAIN_FINDING]))
        document = self.evaluate(level="candidate")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        self.assertEqual([("decided", "accepted"), ("decided", "wont_fix")],
                         [(item["status"], item["decision"]["decision"]) for item in document["findings"]])
        self.assertEqual([], self.finding_conditions(document))
        self.assertEqual([], document["decisions"]["stale"])
        self.assertEqual(0, self.run_main(level="candidate")[0])

    def test_no_decision_is_borrowed_from_other_evidence_or_another_finding(self):
        # The candidate evidence reports the finding; a newer CI run of another commit without it, a
        # decision for another id, and the local evidence of this tree change nothing.
        self.decide(decision("relay.some_other_finding"))
        self.bundle(ci_record(findings=[RELAY_FINDING], age=timedelta(hours=2)),
                    ci_record(current=tree(server=OTHER_SERVER), age=timedelta(minutes=10)))
        self.write(record(age=timedelta(minutes=5)))
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        self.assertEqual(["relay.failed_200_charged"], [item["finding"] for item in self.finding_conditions(document)])
        self.assertEqual(["relay.some_other_finding"], [item["id"] for item in document["decisions"]["stale"]])
        self.assertEqual(1, self.run_main(level="candidate")[0])

    def test_findings_of_evidence_for_another_tree_are_not_this_trees(self):
        self.write(record(current=tree(server=OTHER_SERVER), findings=[RELAY_FINDING]), record())
        document = self.evaluate()
        self.assertEqual([], document["findings"])
        self.decide(decision("relay.failed_200_charged"))
        self.assertEqual(["relay.failed_200_charged"], [item["id"] for item in self.evaluate()["decisions"]["stale"]])

    def test_an_invalid_decision_never_counts(self):
        bad = [dict(decision("relay.failed_200_charged"), decision="maybe"),
               {key: value for key, value in decision("relay.failed_200_charged").items() if key != "by"},
               dict(decision("relay.failed_200_charged"), by="  "),
               dict(decision("relay.failed_200_charged"), date="19 Dec 2026"),
               dict(decision("relay.failed_200_charged"), note="extra key")]
        self.decide(*bad)
        self.bundle(ci_record(findings=[RELAY_FINDING]))
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        self.assertEqual("open", document["findings"][0]["status"])
        self.assertEqual(len(bad), len(document["decisions"]["problems"]))
        self.decide(decision("relay.failed_200_charged"), decision("relay.failed_200_charged", "wont_fix"))
        self.assertEqual(["decisions[1] ignored: a second decision for relay.failed_200_charged"],
                         lanes.load_registry(self.registry)[1])
        self.registry.write_text('{"schema": 2, "decisions": []}')
        self.assertEqual({}, lanes.load_registry(self.registry)[0])
        self.registry.unlink()
        decided, problems = lanes.load_registry(self.registry)
        self.assertEqual(({}, 1), (decided, len(problems)))

    def test_every_output_lists_its_findings_whatever_the_verdict(self):
        failing = [leg(leg_id, "FAIL" if leg_id == "chain" else "PASS") for leg_id in LANE_LEGS]
        self.write(record(legs=failing, findings=[CHAIN_FINDING]))
        document = self.evaluate()
        self.assertEqual("RED", document["verdict"])
        self.assertEqual(["runtime.model_gone_advises_resend"], [item["id"] for item in document["findings"]])
        self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
        self.assertEqual([], self.evaluate()["findings"], "no evidence: nothing to list, and UNKNOWN")

    def test_decisions_changed_in_the_tree_are_visible(self):
        self.changed_in_tree = True
        self.write(record())
        document = self.evaluate()
        self.assertIs(True, document["decisions_changed_in_tree"])
        rc, out = self.run_main(as_json=False)
        self.assertIn("decisions_changed_in_tree", out)

    def test_a_record_that_cannot_say_which_findings_it_saw_proves_nothing(self):
        document = record()
        del document["findings"]
        self.write(document)
        result = self.evaluate()
        self.assertEqual("UNKNOWN", result["verdict"])
        self.assertIn("findings missing", result["evidence"]["ignored"][0]["why"])

    def test_the_registry_shipped_with_the_harness_is_valid(self):
        # Only the owner adds decisions (README "Lanes and readiness"); every entry must be a valid one.
        decided, problems = lanes.load_registry()
        self.assertEqual([], problems)
        self.assertTrue(all(lanes.decision_problem(entry) is None for entry in decided.values()))


class CandidateLaneTest(ReadinessBase):
    """A1 (blocker of both reviews): only the candidate workflow's record makes a candidate."""

    def test_the_reviewers_nightly_record_never_makes_a_candidate(self):
        # The fresh reviewer's reproduction: a nightly CI record, every leg PASS, every claim stored PROVEN,
        # a run_url, clean trees of exactly the current commits, passed with --evidence from outside e2e/runs/.
        nightly = ci_record(lane="nightly")
        self.bundle(nightly)
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"], "it still proves the clean commits for the commit gate")
        self.assertFalse(document["levels"]["candidate"]["holds"])
        whys = {item["why"] for item in document["levels"]["candidate"]["blocking_claims"]}
        self.assertEqual(1, len(whys), whys)
        self.assertIn("candidate workflow", whys.pop())
        self.assertEqual(1, self.run_main(level="candidate")[0])
        self.bundle(production_record())
        self.assertEqual(1, self.run_main(level="production")[0], "and never production either")

    def test_a_pr_ci_record_never_makes_a_candidate(self):
        self.bundle(ci_record(lane="pr"))
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        self.assertEqual({"UNKNOWN"}, self.statuses(document, CANDIDATE_CLAIMS, "candidate"))
        self.assertEqual(1, self.run_main(level="candidate")[0])

    def gated(self, gates_leg):
        legs = [leg(leg_id) for leg_id in LANE_LEGS if leg_id != "gates"] + ([gates_leg] if gates_leg else [])
        return ci_record(legs=legs)

    def test_a_candidate_record_without_its_gates_is_not_candidate_ready(self):
        for label, gates_leg in (("no gates leg", None),
                                 ("gates not given", leg("gates", "NOT_ATTEMPTED", checks={
                                     "windows_chain": "NOT_ATTEMPTED", "release_train_online": "NOT_ATTEMPTED"})),
                                 ("one gate not given", leg("gates", "NOT_ATTEMPTED", checks={
                                     "windows_chain": "PASS", "release_train_online": "NOT_ATTEMPTED"}))):
            with self.subTest(label):
                self.evidence = []
                self.bundle(self.gated(gates_leg))
                document = self.evaluate(level="candidate")
                self.assertEqual("LOCAL_GREEN", document["verdict"])
                self.assertEqual("UNKNOWN", self.status(document, "candidate.release_train_online", "candidate"))
                self.assertIn("candidate.release_train_online",
                              [item["claim"] for item in document["levels"]["candidate"]["blocking_claims"]])
                self.assertEqual(1, self.run_main(level="candidate")[0])

    def test_a_candidate_record_with_a_failed_gate_is_not_candidate_ready(self):
        for name in ("windows_chain", "release_train_online"):
            with self.subTest(name):
                self.evidence = []
                failed = leg("gates", "FAIL", checks={name: "FAIL"}, reason=f"failed: {name}")
                self.bundle(self.gated(failed))
                document = self.evaluate(level="candidate")
                self.assertEqual("LOCAL_GREEN", document["verdict"], "a candidate-only failure is not RED")
                self.assertEqual("FAILED", self.status(document, f"candidate.{name}", "candidate"))
                self.assertEqual("FAILED", self.status(document, "candidate.gates", "candidate"))
                self.assertEqual(1, self.run_main(level="candidate")[0])

    def test_a_candidate_record_with_both_gates_passed_is_candidate_ready(self):
        self.bundle(self.gated(leg("gates")))
        document = self.evaluate(level="candidate")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        for claim_id in ("candidate.gates", "candidate.windows_chain", "candidate.release_train_online"):
            self.assertEqual("PROVEN", self.status(document, claim_id, "candidate"))
        self.assertEqual(0, self.run_main(level="candidate")[0])

    def test_next_and_prove_with_name_the_candidate_workflows_bundle(self):
        self.write(record(current=tree(), lane="pr"))
        document = self.evaluate(level="candidate")
        text = json.dumps(document["next"]) + json.dumps(document["not_proven"])
        self.assertIn("the candidate workflow's bundle", text)
        self.assertNotIn("CI lane.json", text)


class EvidenceRulesTest(ReadinessBase):
    """A2, A3, A4, A8-A10 of the reviews' repairs."""

    def test_a_record_whose_model_is_not_the_double_proves_nothing(self):
        for label, model in (("live", {"mode": "live", "checked_by": "nothing"}), ("missing", None)):
            with self.subTest(label):
                self.runs = Path(tempfile.mkdtemp(dir=self.temp.name))
                document = record()
                if model is None:
                    del document["model"]
                else:
                    document["model"] = model
                self.write(document)
                result = self.evaluate()
                self.assertEqual("UNKNOWN", result["verdict"])
                self.assertIn("model mode is not double", result["evidence"]["ignored"][0]["why"])

    def test_the_default_runs_directory_never_counts_whatever_runs_dir_says(self):
        default = Path(self.temp.name) / "default-runs"
        inside = default / "fake"
        inside.mkdir(parents=True)
        (inside / "lane.json").write_text(json.dumps(ci_record()))
        probe = default / "probe" / "lane.json"
        probe.parent.mkdir()
        probe.write_text(json.dumps(production_record()))
        with patch.object(readiness, "default_runs_dir", return_value=default):
            document = self.evaluate(level="production", evidence=[str(inside / "lane.json"), str(probe)])
        self.assertEqual("LOCAL_GREEN", document["verdict"], "the CI record still proves the clean commits")
        self.assertEqual({"UNKNOWN"}, self.statuses(document, CANDIDATE_CLAIMS, "candidate"))
        self.assertEqual({"UNKNOWN"}, self.statuses(document, PRODUCTION_CLAIMS, "production"))
        self.assertEqual(readiness.paths.E2E_DIR / "runs", readiness.default_runs_dir())

    def test_a_decision_only_in_the_working_tree_counts_nowhere(self):
        self.bundle(ci_record(findings=[RELAY_FINDING]))
        records, ignored = readiness.load_evidence(self.runs, self.evidence, NOW)
        in_tree = ({"relay.failed_200_charged": decision("relay.failed_200_charged")}, [])
        document = readiness.evaluate(tree(), records, now=NOW, requested="candidate", registry=({}, []),
                                      tree_registry=in_tree, decisions_changed_in_tree=True)
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        self.assertEqual("open", document["findings"][0]["status"])
        self.assertEqual("HEAD", document["decisions"]["read_from"])
        self.assertEqual(["relay.failed_200_charged"], [item["id"] for item in document["decisions"]["tree_only"]])
        committed = readiness.evaluate(tree(), records, now=NOW, requested="candidate", registry=in_tree,
                                       tree_registry=in_tree, decisions_changed_in_tree=False)
        self.assertEqual("CANDIDATE_READY", committed["verdict"], "committed at HEAD, the same decision counts")
        self.assertEqual([], committed["decisions"]["tree_only"])

    def test_the_registry_is_read_from_head_of_the_workspaces_server_repository(self):
        seen = []

        def show(repo, relative):
            seen.append((repo, relative))
            return json.dumps({"schema": 1, "decisions": [decision("relay.failed_200_charged")]}).encode()

        server = Path(self.temp.name) / "workspace" / "code4me2-server"
        with patch.object(lanes.treestate, "repository_paths", return_value={"code4me2-server": server}):
            decided, problems = lanes.load_head_registry(show)
            self.assertEqual(server / "e2e" / "known-findings.json", lanes.registry_path())
        self.assertEqual([(server, "e2e/known-findings.json")], seen)
        self.assertEqual((["relay.failed_200_charged"], []), (list(decided), problems))

        def missing(repo, relative):
            raise lanes.treestate.GitError("git show exited 128: path does not exist in HEAD")

        decided, problems = lanes.load_head_registry(missing)
        self.assertEqual({}, decided)
        self.assertIn("not readable at HEAD", problems[0])

    def test_production_claims_name_the_probe_command(self):
        document = self.evaluate(level="production")
        for item in document["not_proven"]:
            if item["kind"] == "claim" and item["id"] in PRODUCTION_CLAIMS:
                with self.subTest(item["id"]):
                    self.assertIn("agents.provider_probe", item["prove_with"]["production"])
                    self.assertIn("--allow-call", item["prove_with"]["production"])
                    self.assertNotIn("issue 07", json.dumps(item))

    def test_a_probe_scoped_to_some_connections_or_without_a_scope_proves_nothing(self):
        cases = {"scoped": ({"connection_labels": ["openrouter-study"]}, "openrouter-study"),
                 "empty scope": ({}, "without a scope"),
                 "not a mapping": ("all", "without a scope")}
        for label, (scope, why) in cases.items():
            with self.subTest(label):
                self.evidence = []
                self.bundle(ci_record(), production_record(scope=scope))
                document = self.evaluate(level="production")
                self.assertEqual("CANDIDATE_READY", document["verdict"])
                self.assertEqual({"UNKNOWN"}, self.statuses(document, PRODUCTION_CLAIMS, "production"))
                self.assertIn(why, document["levels"]["production"]["blocking_claims"][0]["why"])
                self.assertIsNone(document["levels"]["production"]["deployed"])
        self.evidence = []
        unscoped = production_record()
        del unscoped["scope"]
        self.bundle(ci_record(), unscoped)
        self.assertEqual("CANDIDATE_READY", self.evaluate(level="production")["verdict"])
        self.evidence = []
        self.bundle(ci_record(), production_record(scope={"connection_labels": None}))
        self.assertEqual("PRODUCTION_VERIFIED", self.evaluate(level="production")["verdict"])

    def test_the_edge_claim_waits_for_the_next_runtime_release(self):
        self.bundle(ci_record(), production_record())
        document = self.evaluate(level="production")
        self.assertEqual("PRODUCTION_VERIFIED", document["verdict"], "a pending claim is required by no level")
        entry = next(item for item in document["not_proven"] if item["id"] == "production.runtime_through_edge")
        self.assertFalse(entry["required"])
        self.assertIn("next runtime release (`--probe-backend`)", entry["why"]["production"])
        self.assertEqual("The released runtime gets through the production edge.", entry["statement"])


class ReReviewRulesTest(ReadinessBase):
    """Three rules from the re-review of the candidate repairs (2026-12-19)."""

    def test_a_record_under_another_spelling_of_a_directory_is_still_under_it(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            real = root / "runs" / "x"
            real.mkdir(parents=True)
            (real / "lane.json").write_text("{}", encoding="utf-8")
            alias = root / "alias"
            alias.symlink_to(root / "runs", target_is_directory=True)
            self.assertTrue(readiness._under(alias / "x" / "lane.json", root / "runs"))
            shouted = root / "RUNS" / "x" / "lane.json"
            if shouted.exists():  # a case-insensitive file system: the same file under another spelling
                self.assertTrue(readiness._under(shouted, root / "runs"))
                self.assertFalse(readiness.given_with_evidence(shouted, root / "elsewhere", [str(shouted)])
                                 if readiness.default_runs_dir() == root / "runs" else False)
            self.assertFalse(readiness._under(root / "other" / "lane.json", root / "runs"))

    def test_a_record_that_repeats_a_leg_or_a_claim_is_not_evidence(self):
        document = ci_record()
        self.assertIsNone(readiness.record_problem(document, NOW))
        twice = {**document, "legs": list(document["legs"]) + [dict(document["legs"][0])]}
        self.assertIn("repeat an id", readiness.record_problem(twice, NOW))
        claimed = {**document, "claims": list(document["claims"]) + [dict(document["claims"][0])]}
        self.assertIn("repeat an id", readiness.record_problem(claimed, NOW))

    def test_an_invented_run_url_never_makes_a_candidate(self):
        for url in ("https://example.invalid/anything", "http://github.com/org/repo/actions/runs/1",
                    "https://github.com/org/repo/actions/runs/", "https://github.com/org/repo/pull/1"):
            with self.subTest(url=url):
                self.bundle(ci_record(run_url=url))
                document = self.evaluate()
                self.assertNotIn(document["verdict"], ("CANDIDATE_READY", "PRODUCTION_VERIFIED"))
                whys = {item["why"] for item in document["levels"]["candidate"]["blocking_claims"]}
                self.assertEqual({"the run_url is not a GitHub Actions run"}, whys)
        self.assertIsNotNone(readiness.ACTIONS_RUN_URL.fullmatch(RUN_URL))
        self.assertIsNotNone(readiness.ACTIONS_RUN_URL.fullmatch(RUN_URL + "/attempts/2"))


class ProductionEvidenceTest(ReadinessBase):
    """The probe's records (origin production) prove production claims only, and only through --evidence."""

    def test_a_production_record_under_the_runs_directory_never_counts(self):
        self.bundle(ci_record())
        self.write(production_record())
        document = self.evaluate(level="production")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        self.assertEqual({"UNKNOWN"}, self.statuses(document, PRODUCTION_CLAIMS, "production"))
        self.assertIn("--evidence", document["levels"]["production"]["blocking_claims"][0]["why"])
        self.assertIsNone(document["levels"]["production"]["deployed"])
        self.assertEqual(1, self.run_main(level="production")[0])

    def test_a_production_record_never_proves_a_local_or_candidate_claim(self):
        forged = production_record()
        forged["legs"] += [leg(leg_id) for leg_id in LANE_LEGS]
        forged["claims"] += stored_claims([leg(leg_id) for leg_id in LANE_LEGS], "PROVEN")
        self.bundle(forged)
        document = self.evaluate(level="candidate")
        self.assertEqual("UNKNOWN", document["verdict"])
        self.assertEqual({"UNKNOWN"}, self.statuses(document, LOCAL_CLAIMS, "local"))
        self.assertEqual({"UNKNOWN"}, self.statuses(document, CANDIDATE_CLAIMS, "candidate"))
        self.assertEqual({"PROVEN"}, self.statuses(document, PRODUCTION_CLAIMS, "production"))

    def test_a_null_deployed_server_commit_proves_nothing(self):
        self.bundle(ci_record(), production_record(deployed=(None, None)))
        document = self.evaluate(level="production")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        self.assertIn("deployed server commit", document["evidence"]["ignored"][0]["why"])
        self.assertEqual(1, self.run_main(level="production")[0])

    def test_a_probe_without_its_one_token_call_is_not_production_verified(self):
        self.bundle(ci_record(), production_record(checks={"one_token_call": "NOT_ATTEMPTED"}))
        document = self.evaluate(level="production")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        self.assertEqual("UNKNOWN", self.status(document, "production.one_token_call", "production"))
        self.assertEqual("PROVEN", self.status(document, "production.probe", "production"))
        self.assertEqual(["production.one_token_call"],
                         [item["claim"] for item in document["levels"]["production"]["blocking_claims"]])
        self.assertEqual(1, self.run_main(level="production")[0])

    def test_an_unpriced_model_is_never_production_verified(self):
        # The probe stores production.model_listed from model_listed alone; the catalogue also needs model_priced.
        self.bundle(ci_record(), production_record(checks={"model_priced": "NOT_ATTEMPTED"}))
        self.assertEqual("UNKNOWN", self.status(self.evaluate(level="production"), "production.model_listed",
                                                "production"))
        self.evidence = []
        self.bundle(ci_record(), production_record(probe=leg("probe", "FAIL", checks={
            **{name: "PASS" for name in PROBE_CHECKS}, "model_priced": "FAIL"})))
        document = self.evaluate(level="production")
        self.assertEqual("FAILED", self.status(document, "production.model_listed", "production"))
        self.assertEqual("CANDIDATE_READY", document["verdict"])

    def test_origin_and_lane_production_go_together(self):
        mismatched = {"lane production, origin local": dict(production_record(), origin="local"),
                      "origin production, lane candidate": dict(record(), origin="production",
                                                                ide_version=claims.IDE_VERSIONS[0])}
        for label, document in mismatched.items():
            with self.subTest(label):
                self.evidence = []
                self.bundle(document)
                result = self.evaluate(level="production")
                self.assertEqual(1, len(result["evidence"]["ignored"]))
                self.assertIn("go together", result["evidence"]["ignored"][0]["why"])


class IdeVersionTest(ReadinessBase):
    """Issue 21: the IDE claims are per IDE version; a run on one version never speaks for the other."""

    def versioned(self, version, **kwargs):
        return dict(ci_record(**kwargs), ide_version=version)

    def test_a_candidate_needs_a_run_on_each_ide_version(self):
        old, new = claims.IDE_VERSIONS
        self.bundle(self.versioned(old))
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        blocking = {item["claim"] for item in document["levels"]["candidate"]["blocking_claims"]}
        self.assertEqual({claim.id for claim in claims.CLAIMS if claim.ide_version == new}, blocking,
                         "the run on the other version proves nothing for it (its UI layer and its IDE steps)")
        self.assertIn(f"ui.ide@{new}", blocking)
        self.assertEqual("PROVEN", self.status(document, f"ui.ide@{old}", "candidate"))
        self.bundle(self.versioned(new))
        self.assertEqual("CANDIDATE_READY", self.evaluate(level="candidate")["verdict"])

    def test_a_failure_on_one_version_is_that_versions_alone(self):
        old, new = claims.IDE_VERSIONS
        failed = [leg(leg_id) if leg_id != "ui" else leg("ui", "FAIL", reason="sign-in failed") for leg_id in LANE_LEGS]
        self.bundle(self.versioned(old), self.versioned(new, legs=failed, claim_status=None))
        document = self.evaluate(level="candidate")
        self.assertEqual("FAILED", self.status(document, f"ui.ide@{new}", "candidate"))
        self.assertEqual("PROVEN", self.status(document, f"ui.ide@{old}", "candidate"))
        self.assertNotEqual("CANDIDATE_READY", document["verdict"])

    def test_a_record_that_names_no_ide_version_proves_no_ide_claim(self):
        unversioned = ci_record()
        unversioned["ide_version"] = None
        self.bundle(unversioned)
        document = self.evaluate(level="candidate")
        for version in claims.IDE_VERSIONS:
            self.assertEqual("UNKNOWN", self.status(document, f"ui.ide@{version}", "candidate"))
        entry = next(item for item in document["not_proven"] if item["id"] == f"ui.ide@{claims.IDE_VERSIONS[1]}")
        self.assertIn("never run", entry["why"]["candidate"])

    def test_the_local_command_names_the_ide_version(self):
        document = self.evaluate()
        entry = next(item for item in document["not_proven"] if item["id"] == f"ui.ide@{claims.IDE_VERSIONS[1]}")
        self.assertNotIn("local", entry["prove_with"], "the IDE claims are candidate-level")
        claim = next(item for item in claims.CLAIMS if item.id == f"ui.ide@{claims.IDE_VERSIONS[1]}")
        self.assertIn(f"--lane nightly --ide-version {claims.IDE_VERSIONS[1]} --json",
                      readiness.prove_with(claim, readiness.LOCAL, tree()))


class PendingAndManualTest(ReadinessBase):
    def test_a_claim_on_a_step_this_checkout_lacks_is_pending_and_required_by_no_level(self):
        from code4me_e2e import steps
        without = [step for step in steps.STEP_ORDER if step != "provider_probe"]
        backend = leg("backend")
        del backend["checks"]["provider_probe"]
        self.write(record(legs=[backend if leg_id == "backend" else leg(leg_id) for leg_id in LANE_LEGS]))
        with patch.object(steps, "STEP_ORDER", without):
            document = self.evaluate()
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        entry = next(item for item in document["not_proven"] if item["id"] == "backend.provider_probe")
        self.assertFalse(entry["required"])
        self.assertIn("issue 07", entry["why"]["local"])
        self.assertIn("issue 07", entry["prove_with"]["local"])
        # Registered (as in this checkout): the same evidence no longer makes LOCAL_GREEN.
        self.assertIn("provider_probe", steps.STEP_ORDER)
        self.assertEqual("UNKNOWN", self.evaluate()["verdict"])

    def test_the_faults_leg_is_pending_until_the_hardening_merge(self):
        # Before the merge (as on the platform's branch: suite.plan_layers does not know the faults layer and the
        # leg declares what it arrives with) its claims are pending and required by no level.
        from code4me_e2e import suite
        before_merge = dataclasses.replace(lanes.LEGS["faults"],
                                           arrives_with="arrives with the hardening merge (issue 10)")

        def without_faults(layer):
            if layer == "faults":
                raise ValueError("unknown layer 'faults'")
            return (layer,)

        legs = [leg(leg_id) for leg_id in LANE_LEGS if leg_id != "faults"]
        self.bundle(ci_record(legs=legs))
        with patch.dict(lanes.LEGS, {"faults": before_merge}), \
                patch.object(suite, "plan_layers", side_effect=without_faults):
            document = self.evaluate(level="candidate")
        self.assertEqual("CANDIDATE_READY", document["verdict"])
        entry = next(item for item in document["not_proven"] if item["id"] == "faults.telemetry")
        self.assertEqual({"candidate": "UNKNOWN"}, entry["status"])
        self.assertIn("arrives with the hardening merge (issue 10)", entry["why"]["candidate"])
        self.assertFalse(entry["required"])
        # Issue 21: merged in this checkout, the faults layer's claims are required for a candidate: the same
        # evidence without the faults leg no longer makes one.
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"])
        faults_claims = {claim.id for claim in claims.CLAIMS if claim.leg == "faults"}
        self.assertEqual({"faults.telemetry", "faults.lost_response", "faults.gateway_errors",
                          "faults.offline_then_online"}, faults_claims)
        self.assertEqual(faults_claims, {item["claim"] for item in document["levels"]["candidate"]["blocking_claims"]})
        for claim_id in faults_claims:
            entry = next(item for item in document["not_proven"] if item["id"] == claim_id)
            self.assertTrue(entry["required"], claim_id)
            self.assertIn("readiness-candidate.yml", entry["prove_with"]["candidate"])
        self.bundle(ci_record())
        self.assertEqual("CANDIDATE_READY", self.evaluate(level="candidate")["verdict"])

    def test_the_ide_layer_steps_are_required_by_the_candidate_level_only(self):
        # Issue 21: the lanes run the IDE-layer steps (lanes.run_ide_steps), one claim per step and IDE version.
        ide_claims = [claim for claim in claims.CLAIMS if claim.leg == "ide_steps"]
        self.assertEqual(8 * len(claims.IDE_VERSIONS), len(ide_claims),
                         "seven steps and the managed part of parallel_chats, each per IDE version")
        for claim in ide_claims:
            self.assertEqual(("nightly", claims.CANDIDATE), (claim.lane, claim.levels), claim.id)
        legs = [leg(leg_id) for leg_id in LANE_LEGS if leg_id != "ide_steps"]
        self.bundle(ci_record(legs=legs))
        document = self.evaluate(level="candidate")
        self.assertEqual("LOCAL_GREEN", document["verdict"], "without the IDE steps a candidate is not ready")
        blocking = {item["claim"] for item in document["levels"]["candidate"]["blocking_claims"]}
        self.assertTrue({claim.id for claim in ide_claims if claim.ide_version == claims.IDE_VERSIONS[1]} <= blocking)

    def test_a_blocked_ide_step_blocks_the_candidate_but_not_the_other_steps(self):
        version = claims.IDE_VERSIONS[1]
        steps = leg("ide_steps", "BLOCKED", checks={"ide:parallel_chats": "BLOCKED"}, reason="blocked: parallel_chats")
        legs = [leg(leg_id) if leg_id != "ide_steps" else steps for leg_id in LANE_LEGS]
        record_ = dict(ci_record(legs=legs), ide_version=version)
        by_id = {claim.id: claim for claim in claims.CLAIMS}
        for entry in record_["claims"]:
            if entry["leg"] == "ide_steps":  # stored as the lane stores them (lanes.claims_for)
                entry["status"] = lanes.claim_status(by_id[entry["id"]], steps)
        self.bundle(record_)
        document = self.evaluate(level="candidate")
        self.assertNotEqual("CANDIDATE_READY", document["verdict"])
        for blocked in (f"ide_steps.parallel_chats@{version}", f"ide_steps.all@{version}"):
            self.assertEqual("UNKNOWN", self.status(document, blocked, "candidate"))
            entry = next(item for item in document["not_proven"] if item["id"] == blocked)
            self.assertIn("blocked in the newest matching run", entry["why"]["candidate"])
        self.assertEqual("PROVEN", self.status(document, f"ide_steps.sigkill_upload@{version}", "candidate"))
        self.assertEqual("PROVEN", self.status(document, f"ide_steps.parallel_chats_managed@{version}", "candidate"))

    def test_the_ai_assistant_chat_is_listed_by_hand_and_required_by_no_level(self):
        self.bundle(ci_record())
        self.bundle(production_record())
        for document in (self.evaluate(), self.evaluate(level="production")):
            manual = [item for item in document["not_proven"] if item["kind"] == "manual"]
            self.assertEqual(["A chat started by the real AI Assistant works."], [item["statement"] for item in manual])
            self.assertIn("required only before a plugin release", manual[0]["why"])
        self.assertEqual("PRODUCTION_VERIFIED", self.evaluate(level="production")["verdict"])
        self.assertNotIn("chain.ai_assistant_frames", [claim.id for claim in claims.CLAIMS])
        rc, out = self.run_main(as_json=False)
        self.assertIn("manual:    A chat started by the real AI Assistant works.", out)


if __name__ == "__main__":
    unittest.main()
