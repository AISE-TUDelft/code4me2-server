"""The claims catalogue: plain, valid data that cannot hide a failing leg, naming only checks legs emit.

``tests/fixtures/reports/`` holds real reports of the legs that have checks, reduced to check
or step ids and statuses (:func:`reduce_report`; no workspace content): the chain report, the
backend layer's report and the release-train lint's report of one real pr-lane run, and the
faults layer's report of one real ``--layer faults`` run. A claim that names a check none of
them contains could never be proven; the test below fails on it. The production probe's ids
are read from issue 07's module, and the IDE-layer steps' ids (no lane has run them yet) from
``ide_steps.IDE_STEP_ORDER``. To refresh a fixture after a leg gains or renames a check:
``python3 -c "from tests.test_claims import write_fixture; write_fixture('chain', '<report.json>',
'<label>')"`` from ``e2e/`` (likewise ``backend``, ``release_train``, ``faults``).
"""
import ast
import dataclasses
import json
import unittest
from pathlib import Path

from code4me_e2e import claims, faults, ide_steps, lanes, steps

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "reports"
PROBE_MODULE = Path(__file__).resolve().parents[2] / "src" / "agents" / "provider_probe.py"


def reduce_report(leg, document, source):
    """A leg's report reduced to what claims read: ids and statuses only."""
    if leg == "chain":
        body = {"assertions": [{"name": item["name"], "status": item["status"]} for item in document["assertions"]]}
    elif leg in ("backend", "faults"):
        body = {"steps": [{"id": item["id"], "status": item["status"]} for item in document["steps"]],
                "layers": [{"layer": item["layer"], "status": item["status"]} for item in document.get("layers") or []]}
    elif leg in ("release_train", "ide_steps"):
        body = {"checks": [{"id": item["id"], "status": item["status"]} for item in document["checks"]]}
    else:
        raise ValueError(f"no fixture shape for leg {leg!r}")
    return {"leg": leg, "source": source, **body}


def write_fixture(leg, report_path, source):
    document = json.loads(Path(report_path).read_text(encoding="utf-8"))
    FIXTURES.mkdir(parents=True, exist_ok=True)
    (FIXTURES / f"{leg}.json").write_text(json.dumps(reduce_report(leg, document, source), indent=1) + "\n",
                                         encoding="utf-8")


def fixture_checks():
    """``leg -> the check ids its real report carries``, computed the way the lanes compute them."""
    loaded = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in sorted(FIXTURES.glob("*.json"))}
    computed = {}
    for leg, document in loaded.items():
        if leg == "chain":
            computed[leg] = set(lanes.chain_checks(document["assertions"]))
        elif leg in ("backend", "faults"):
            computed[leg] = set(lanes.layer_checks(document))
        else:
            computed[leg] = {item["id"] for item in document["checks"]}
    return loaded, computed


def probe_constants():
    """Issue 07's probe: its check ids and its stored claims ``(id, checks)``, read from its source."""
    tree = ast.parse(PROBE_MODULE.read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        targets = [node.target] if isinstance(node, ast.AnnAssign) else getattr(node, "targets", [])
        for target in targets:
            if isinstance(target, ast.Name) and target.id in ("CHECK_IDS", "CLAIMS") and node.value is not None:
                found[target.id] = ast.literal_eval(node.value)
    return tuple(found["CHECK_IDS"]), {claim_id: tuple(needed) for claim_id, needed in found["CLAIMS"]}


def catalogue_problems(catalogue, legs=None, lane_names=claims.CLAIM_LANES, levels=claims.LEVELS):
    """Duplicate ids and unknown lanes, legs or levels (the catalogue's validity rule)."""
    legs = lanes.LEGS if legs is None else legs
    problems, seen = [], set()
    for claim in catalogue:
        if claim.id in seen:
            problems.append(f"duplicate id {claim.id}")
        seen.add(claim.id)
        if claim.lane not in lane_names:
            problems.append(f"{claim.id}: unknown lane {claim.lane}")
        if claim.leg not in legs:
            problems.append(f"{claim.id}: unknown leg {claim.leg}")
        if not claim.levels:
            problems.append(f"{claim.id}: no level")
        for level in claim.levels:
            if level not in levels:
                problems.append(f"{claim.id}: unknown level {level}")
    return problems


class ClaimsCatalogueTest(unittest.TestCase):
    def test_catalogue_is_valid(self):
        self.assertEqual([], catalogue_problems(claims.CLAIMS))

    def test_the_validity_rule_catches_every_kind_of_mistake(self):
        good = claims.CLAIMS[0]
        bad = (good, dataclasses.replace(good),
               dataclasses.replace(good, id="x.lane", lane="weekly"),
               dataclasses.replace(good, id="x.leg", leg="smoke"),
               dataclasses.replace(good, id="x.level", levels=("staging",)))
        problems = catalogue_problems(bad)
        self.assertIn(f"duplicate id {good.id}", problems)
        self.assertIn("x.lane: unknown lane weekly", problems)
        self.assertIn("x.leg: unknown leg smoke", problems)
        self.assertIn("x.level: unknown level staging", problems)

    def test_catalogue_is_plain_frozen_data(self):
        self.assertIsInstance(claims.CLAIMS, tuple)
        for claim in claims.CLAIMS:
            with self.subTest(claim.id):
                self.assertTrue(dataclasses.is_dataclass(claim))
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    claim.id = "changed"  # type: ignore[misc]
                self.assertIsInstance(claim.checks, tuple)
                self.assertTrue(all(isinstance(check, str) and check for check in claim.checks))
                self.assertIsInstance(claim.levels, tuple)

    def test_every_statement_is_one_plain_sentence(self):
        for claim in claims.CLAIMS:
            with self.subTest(claim.id):
                self.assertTrue(claim.statement.endswith("."), claim.statement)
                self.assertNotIn("\n", claim.statement)
                self.assertEqual(1, claim.statement.rstrip(".").count(". ") + 1, claim.statement)

    def test_every_leg_a_lane_runs_has_a_whole_leg_claim(self):
        # A failing check that no specific claim names must still fail its level.
        legs = set(lanes.LANES["candidate"]) | {"probe"}
        whole = {claim.leg for claim in claims.CLAIMS if claim.checks == claims.WHOLE_LEG}
        self.assertEqual(set(), legs - whole)

    def test_each_claim_belongs_to_a_lane_that_runs_its_leg(self):
        for claim in claims.CLAIMS:
            with self.subTest(claim.id):
                if claim.lane == "production":
                    self.assertIn(claim.leg, ("probe", "edge_probe"))
                else:
                    self.assertIn(claim.leg, lanes.LANES[claim.lane])

    def test_commit_gate_claims_must_also_be_proven_by_ci_for_a_candidate(self):
        for claim in claims.CLAIMS:
            with self.subTest(claim.id):
                if "local" in claim.levels:
                    self.assertIn("candidate", claim.levels)
                if claim.lane == "pr":
                    self.assertEqual(claims.COMMIT_GATE, claim.levels)
                if claim.lane == "nightly":
                    self.assertEqual(claims.CANDIDATE, claim.levels)

    def test_only_production_claims_expire(self):
        for claim in claims.CLAIMS:
            with self.subTest(claim.id):
                if "production" in claim.levels:
                    self.assertGreater(claim.ttl_hours, 0)
                    self.assertEqual(claims.PRODUCTION, claim.levels)
                else:
                    self.assertIsNone(claim.ttl_hours, "valid only for the exact tree")

    def test_the_ids_the_legs_really_emit_are_claimed(self):
        legs = {claim.leg for claim in claims.CLAIMS}
        checks = {check for claim in claims.CLAIMS for check in claim.checks}
        self.assertTrue({"release_train", "probe", "faults", "ui"} <= legs)  # issues 06, 07, hardening, IDE
        for check in ("edge.ua_block_armed", "edge.runtime_not_blocked",  # issue 03 (chain)
                      "scenario.provider-404-model-gone.outcome", "scenario.edge-524-timeout.origin_completed",
                      "relay_tool_loop", "relay_provider_errors", "provider_probe",  # issues 04 and 07 (backend)
                      "train_file", "runtime_tag", "python.proxy",  # issue 06 (release-train lint)
                      "key_valid", "model_listed", "model_priced", "quota_headroom", "one_token_call",  # issue 07
                      *faults.FAULT_STEP_ORDER,  # the hardening merge (issue 21): the faults layer
                      *(f"ide:{name}" for name in ide_steps.IDE_STEP_ORDER)):  # and its IDE-layer steps
            self.assertIn(check, checks)
        for placeholder in ("double.tool_loop", "double.provider_errors", "edge.faults", "frames.ai_assistant_replay",
                            "model_mode"):
            self.assertNotIn(placeholder, checks, "issue 05's assumed ids are replaced by the real ones")

    def test_every_claim_names_only_checks_its_legs_real_report_contains(self):
        # G6: a claim whose check no leg emits can never be proven.
        loaded, computed = fixture_checks()
        self.assertEqual({"chain", "backend", "release_train", "faults", "ide_steps"}, set(loaded))
        probe_checks, _ = probe_constants() if PROBE_MODULE.is_file() else ((), {})
        for claim in claims.CLAIMS:
            if not claim.checks:
                continue
            with self.subTest(claim.id):
                if claim.leg == "probe":
                    if not PROBE_MODULE.is_file():
                        self.skipTest("issue 07's probe module is not beside the harness")
                    known = set(probe_checks)
                elif claim.leg == "gates":
                    # The gates leg is lanes.run_gates itself: its checks are exactly the gate names.
                    known = set(lanes.GATE_NAMES)
                else:
                    self.assertIn(claim.leg, computed, "a claim with checks needs a real report of its leg")
                    known = computed[claim.leg]
                self.assertEqual([], [check for check in claim.checks if check not in known])

    def test_every_leg_check_fixture_is_a_real_reduced_report(self):
        loaded, computed = fixture_checks()
        allowed = {"chain": {"leg", "source", "assertions"}, "backend": {"leg", "source", "steps", "layers"},
                   "release_train": {"leg", "source", "checks"}, "faults": {"leg", "source", "steps", "layers"},
                   "ide_steps": {"leg", "source", "checks"}}
        for leg, document in loaded.items():
            with self.subTest(leg):
                self.assertEqual(allowed[leg], set(document))
                self.assertEqual(leg, document["leg"])
                self.assertTrue(document["source"])
                self.assertEqual(document, reduce_report(leg, document, document["source"]), "ids and statuses only")
                self.assertTrue(computed[leg])
        # The backend report is of this checkout's workflow: every registered step is in it.
        self.assertTrue(set(steps.STEP_ORDER) <= computed["backend"])
        # The faults report is of this checkout's faults layer: the bootstrap prefix and every fault step.
        self.assertTrue(set(faults.FAULT_LAYER_STEPS) | {"layer.faults"} <= computed["faults"])
        # The ide_steps report names every IDE step of this checkout and the derived managed check.
        self.assertEqual({f"ide:{name}" for name in ide_steps.IDE_STEP_ORDER} | {lanes.PARALLEL_MANAGED_CHECK},
                         computed["ide_steps"])

    def test_production_claims_are_the_ones_the_probe_stores(self):
        if not PROBE_MODULE.is_file():
            self.skipTest("issue 07's probe module is not beside the harness")
        check_ids, stored = probe_constants()
        for claim in claims.CLAIMS:
            if claim.leg != "probe":
                continue
            with self.subTest(claim.id):
                # readiness needs the record's stored status AND the recomputation to say PROVEN.
                self.assertIn(claim.id, stored, "the probe stores no claim of this id: it could never be proven")
                self.assertEqual(set(stored[claim.id]), set(claim.checks), "the probe and the catalogue agree")
        claimed = {check for claim in claims.CLAIMS if claim.leg == "probe" for check in claim.checks}
        self.assertEqual(set(check_ids), claimed, "every check the probe reports is required by a claim")

    def test_the_recorded_findings_pinned_checks_belong_to_their_claims(self):
        # A6: a finding that stops reproducing fails its own claim too, not only chain.passes. Since issue 20 the
        # chain has no recorded finding (F4-F6 closed): no claim may name a pinned_finding check the chain no longer
        # emits, and the rows that showed them are claimed by their outcome checks, which pin the fixed behaviour.
        from chain import scenarios
        by_id = {claim.id: claim for claim in claims.CLAIMS}
        pinned = {check for claim in claims.CLAIMS for check in claim.checks if check.endswith(".pinned_finding")}
        expected = {f"scenario.{row.id}.pinned_finding" for row in scenarios.EXPECTATIONS.values() if row.finding}
        self.assertEqual(expected, pinned)
        self.assertIn("scenario.provider-404-model-gone.outcome", by_id["chain.provider_errors"].checks)
        self.assertIn("scenario.provider-malformed-body.outcome", by_id["chain.provider_errors"].checks)
        self.assertIn("scenario.edge-drop-response.outcome", by_id["chain.edge_faults"].checks)
        self.assertIn("scenario.edge-drop-response.model_requests", by_id["chain.edge_faults"].checks)
        # And the closed findings' own checks, hard again, by the claims they belong to.
        self.assertIn("scenario.provider-404-model-gone.no_futile_resend_advice", by_id["chain.provider_errors"].checks)
        self.assertIn("scenario.provider-malformed-body.no_rejected_wording", by_id["chain.provider_errors"].checks)
        self.assertIn("scenario.edge-drop-response.lost_response_handled", by_id["chain.edge_faults"].checks)

    def test_the_candidate_gates_are_candidate_level_claims(self):
        by_id = {claim.id: claim for claim in claims.CLAIMS}
        for claim_id, check in (("candidate.windows_chain", "windows_chain"),
                                ("candidate.release_train_online", "release_train_online")):
            self.assertEqual(("gates", (check,), claims.CANDIDATE, "candidate"),
                             (by_id[claim_id].leg, by_id[claim_id].checks, by_id[claim_id].levels, by_id[claim_id].lane))
        self.assertEqual(set(lanes.GATE_NAMES), {check for claim in claims.CLAIMS if claim.leg == "gates"
                                                 for check in claim.checks})

    def test_the_edge_claim_waits_for_the_next_runtime_release(self):
        edge = next(claim for claim in claims.CLAIMS if claim.id == "production.runtime_through_edge")
        self.assertEqual(("edge_probe", claims.PRODUCTION), (edge.leg, edge.levels))
        self.assertEqual("arrives with the next runtime release (`--probe-backend`)", lanes.pending_reason(edge))

    def test_pending_claims_name_what_they_wait_for(self):
        probe = next(claim for claim in claims.CLAIMS if claim.id == "backend.provider_probe")
        self.assertEqual(("provider_probe", ("provider_probe",)), (probe.requires_step, probe.checks))
        self.assertIn("issue 07", probe.arrives_with)
        for claim in claims.CLAIMS:
            with self.subTest(claim.id):
                self.assertEqual(bool(claim.requires_step), bool(claim.arrives_with))
                if claim.requires_step:
                    self.assertEqual((claim.requires_step,), claim.checks)

    def test_the_ai_assistant_chat_is_checked_by_hand_only(self):
        self.assertEqual([("ai_assistant_chat", "A chat started by the real AI Assistant works.")],
                         [(slug, statement) for slug, statement, _ in claims.MANUAL])
        self.assertIn("required only before a plugin release", claims.MANUAL[0][2])

    def test_ide_claims_exist_once_per_ide_version(self):
        # Issue 21: 2026.2.2 and 2026.3.2 are proven separately; a run on one version never satisfies the other.
        from code4me_e2e import ui
        self.assertEqual(tuple(ui.SUPPORTED_IDE_VERSIONS), claims.IDE_VERSIONS)
        versioned = [claim for claim in claims.CLAIMS if claim.ide_version is not None]
        self.assertEqual(set(claims.IDE_LEGS), {claim.leg for claim in versioned})
        self.assertFalse([claim.id for claim in claims.CLAIMS if claim.leg in claims.IDE_LEGS and not claim.ide_version])
        bases = {}
        for claim in versioned:
            base, _, version = claim.id.partition("@")
            self.assertEqual(claim.ide_version, version)
            self.assertTrue(claim.statement.endswith(f" on IntelliJ IDEA {version}."), claim.statement)
            bases.setdefault(base, set()).add(version)
        self.assertEqual({base: set(claims.IDE_VERSIONS) for base in bases}, bases)
        self.assertIn("ui.ide", bases)

    def test_what_no_lane_proves_is_the_fixed_list(self):
        self.assertEqual(
            ["production_model_behaviour", "study_scale_load", "cloudflare_residential_networks",
             "real_laptop_sleep", "participant_machines"],
            [slug for slug, _ in claims.NO_LANE_PROVES])
        self.assertTrue(all(text.endswith(".") for _, text in claims.NO_LANE_PROVES))


if __name__ == "__main__":
    unittest.main()
