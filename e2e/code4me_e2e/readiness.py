"""Readiness: what the existing evidence allows for the exact tree, and what it does not prove.

``python3 -m code4me_e2e readiness [--level local|candidate|production] [--evidence PATH ...] [--json]``

It reads every lane record under ``e2e/runs/*/lane.json`` plus the files passed with
``--evidence`` (a file, or a directory searched for ``lane.json``), and decides each claim
of :mod:`claims` per level:

* ``PROVEN``: the newest decisive record that the level accepts proves it, and the proof
  has not expired (``ttl_hours`` against ``finished_at``);
* ``FAILED``: that record failed it (expired failures are UNKNOWN);
* ``UNKNOWN``: anything else (never run, expired, other tree, blocked, not attempted, a
  record whose tree changed during the run, local evidence where CI is required).

A claim's status in a record counts only when the record's stored status AND the status
recomputed from the record's leg agree on PROVEN; any FAILED wins.

Which records a level accepts:

* ``local``: a record without ``tree_changed_during_run`` whose two fingerprints and
  commits equal the current tree's, or a CI record of exactly the current commits when
  both its tree and the current tree are clean;
* ``candidate``: only the candidate lane's CI record (``lane: candidate``, ``origin: ci``
  with a ``run_url``) of exactly the current commits, with clean trees on both sides, read
  from a path given with ``--evidence`` that is not under the runs directory (``e2e/runs/``,
  whatever ``--runs-dir`` says): the candidate workflow's downloaded bundle. A nightly or pr
  record never counts here (they run without the Windows chain and the online release-train
  check, which the candidate record carries as its ``gates`` leg); a record under
  ``e2e/runs/`` never counts here, whatever its ``origin`` says (a local run with GitHub's
  variables set says ``ci``); local evidence never counts here;
* ``production``: only production records (the probe's output: ``lane`` and ``origin``
  ``production``) read from a path given with ``--evidence`` outside ``e2e/runs/``, whose
  ``deployed`` server commit equals the current one (a record with a null server commit is
  ignored) and whose ``deployed`` plugin commit is either the current one or ``null`` (the
  plugin is not deployed with the server). With ``null``, the plugin commit is the one
  ``CANDIDATE_READY`` holds for (the current one), and the output names it under
  ``levels.production.deployed``. A probe run scoped to some connections
  (``scope.connection_labels`` not null), or a record without ``scope``, proves nothing. A
  production record never proves a local or candidate claim, and a lane record never proves
  a production claim.

Verdict: ``RED`` when a local-level claim is FAILED; otherwise the highest level that
holds (``PRODUCTION_VERIFIED`` > ``CANDIDATE_READY`` > ``LOCAL_GREEN``), else ``UNKNOWN``.
Levels are nested: ``CANDIDATE_READY`` also needs ``LOCAL_GREEN``, both repositories
clean and every recorded finding decided; ``PRODUCTION_VERIFIED`` also needs
``CANDIDATE_READY``. Exit 0 only when the requested level (default ``local``) holds.

Findings (wrong behaviour the legs pin as observed and report under ``findings``) are read
from every record the local or candidate level accepts for this tree and printed with every
verdict, each ``open`` or ``decided`` by the owner's registry ``e2e/known-findings.json`` as
committed at ``HEAD`` of the workspace's server repository (``lanes.load_head_registry``; a
decision only in the working tree counts nowhere and is listed under ``decisions.tree_only``).
They never decide ``LOCAL_GREEN``; every open one blocks ``CANDIDATE_READY`` ("needs the
owner's decision or a fix"). A decision no considered evidence reports is listed as stale;
``decisions_changed_in_tree`` says when the registry differs from ``HEAD``.

A claim that cannot be proven in this checkout yet (``lanes.pending_reason``: its leg or
step arrives with a later merge) is required by no level and listed under not proven with
the reason; so are the checks done by hand (``claims.MANUAL``) and what no lane proves.

A production record (issue 07's probe output) is a lane record with ``lane`` and ``origin``
``"production"``, ``deployed: {"code4me2-server": <sha>, "code4me2": <sha or null>}`` instead
of ``tree``, one leg ``probe`` whose ``checks`` carry the probe's check ids, and the
``claims`` of leg ``probe``.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import claims as claims_catalogue
from . import lanes, paths, report, treestate

SCHEMA = "code4me-e2e-readiness/1"

LOCAL, CANDIDATE, PRODUCTION = claims_catalogue.LEVELS
UNKNOWN = "UNKNOWN"
PROVEN, FAILED = lanes.PROVEN, lanes.FAILED

LEVEL_VERDICT = {LOCAL: "LOCAL_GREEN", CANDIDATE: "CANDIDATE_READY", PRODUCTION: "PRODUCTION_VERIFIED"}

MEANING = {
    "PRODUCTION_VERIFIED": "The deployed commit pair is verified in production: participants may start; "
                           "what no lane proves is still listed under not_proven.",
    "CANDIDATE_READY": "Safe to deploy and tag exactly these two commits (proven by CI); production is not "
                       "verified yet, so participants may not start on this result.",
    "LOCAL_GREEN": "Safe to commit this working tree; this says nothing about deploying or tagging.",
    "RED": "Do not commit: a check this working tree needs failed; fix it and run the lane again.",
    "UNKNOWN": "The evidence does not prove this exact tree ready for anything: do not commit, deploy or tag on "
               "this result; run what `next` lists.",
}

#: Records finished further in the future than this are not trusted.
CLOCK_SKEW = timedelta(minutes=5)
#: What a CI record's ``run_url`` must look like to count for a candidate. It cannot prove where a
#: record came from (readiness trusts the bundle the owner downloaded); it stops an invented value.
ACTIONS_RUN_URL = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/actions/runs/[0-9]+(/attempts/[0-9]+)?")

#: What an open finding needs before a candidate (issue 11, G5).
OPEN_FINDING = "needs the owner's decision or a fix"

#: How production evidence is made (src/agents/provider_probe.py; the owner's step, never a lane's).
PROBE_COMMAND = ("after deploying this commit pair, where the backend runs: `docker compose exec backend python -m "
                 "agents.provider_probe --json --allow-call --state-file <path> --plugin-commit <code4me2 sha>` "
                 "with CODE4ME_BUILD_SHA set and no --connection (the owner's step), then `python3 -m code4me_e2e "
                 "readiness --level production --evidence <its output>`")


@dataclass
class Record:
    path: str
    document: Dict[str, Any]
    finished: datetime
    #: Given with ``--evidence`` and not under the runs directory (the only way to a candidate).
    via_evidence: bool = False

    @property
    def origin(self) -> str:
        return self.document.get("origin")

    @property
    def is_production(self) -> bool:
        return self.document.get("lane") == "production"

    @property
    def findings(self) -> List[Dict[str, Any]]:
        return [item for item in self.document.get("findings") or [] if isinstance(item, Mapping)]

    def leg(self, leg_id: str) -> Optional[Mapping[str, Any]]:
        return next((leg for leg in self.document.get("legs") or []
                     if isinstance(leg, Mapping) and leg.get("id") == leg_id), None)

    def stored_claim(self, claim_id: str) -> Optional[Mapping[str, Any]]:
        return next((item for item in self.document.get("claims") or []
                     if isinstance(item, Mapping) and item.get("id") == claim_id), None)

    def mentions(self, claim: claims_catalogue.Claim) -> bool:
        """The record speaks about the claim: it stores it or ran its leg, and, for a claim about one IDE
        version, the record's run launched exactly that version (``ide_version``)."""
        if claim.ide_version is not None and self.document.get("ide_version") != claim.ide_version:
            return False
        return self.stored_claim(claim.id) is not None or self.leg(claim.leg) is not None


# ---------------------------------------------------------------------------
# Loading evidence
# ---------------------------------------------------------------------------


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _tree_shape_ok(tree: Any) -> bool:
    return isinstance(tree, Mapping) and all(isinstance(tree.get(name), Mapping) for name in treestate.REPOSITORIES)


def record_problem(document: Any, now: datetime) -> Optional[str]:
    """Why a document is not a usable lane record (``None`` when it is)."""
    if not isinstance(document, Mapping):
        return "not a JSON object"
    if document.get("schema") != lanes.SCHEMA:
        return f"schema is not {lanes.SCHEMA}"
    if document.get("origin") not in ("local", "ci", "production"):
        return "origin is neither local, ci nor production"
    if not isinstance(document.get("lane"), str):
        return "no lane"
    if (document.get("lane") == "production") != (document.get("origin") == "production"):
        return "lane production and origin production go together (the production probe's record)"
    finished = _parse_time(document.get("finished_at"))
    if finished is None:
        return "finished_at is missing or has no timezone"
    if finished - now > CLOCK_SKEW:
        return "finished_at lies in the future"
    if not isinstance(document.get("legs"), list) or not isinstance(document.get("claims"), list):
        return "legs or claims missing"
    for key in ("legs", "claims"):
        ids = [item.get("id") for item in document[key] if isinstance(item, Mapping)]
        if len(ids) != len(set(ids)):
            return f"{key} repeat an id (a record states each leg and each claim once)"
    if document.get("lane") == "production":
        deployed = document.get("deployed")
        server, plugin = treestate.REPOSITORIES
        if not isinstance(deployed, Mapping) or not (isinstance(deployed.get(server), str) and deployed.get(server)):
            return "a production record must name the deployed server commit"
        if plugin not in deployed or not (deployed[plugin] is None
                                          or (isinstance(deployed[plugin], str) and deployed[plugin])):
            return ("a production record must name the deployed plugin commit, or null when the plugin is not "
                    "deployed with the server")
        return None
    if not _tree_shape_ok(document.get("tree")):
        return "tree of both repositories missing"
    if not isinstance(document.get("tree_changed_during_run"), bool):
        return "tree_changed_during_run missing"
    if not isinstance(document.get("findings"), list):
        return "findings missing (a record that cannot say which findings it saw proves nothing)"
    model = document.get("model")
    if not isinstance(model, Mapping) or model.get("mode") != "double":
        return "the model mode is not double (a lane proves nothing about a real model)"
    return None


def _under(path: Path, directory: Path) -> bool:
    """True when ``path`` lies inside ``directory``, also under another spelling of it.

    A case-insensitive file system reaches ``e2e/runs`` as ``e2e/RUNS`` too, and a
    comparison of path strings would let a local record through as outside
    evidence, so the parents are compared by file identity as well.
    """
    try:
        resolved, target = path.resolve(), directory.resolve()
    except OSError:
        return False
    try:
        resolved.relative_to(target)
        return True
    except ValueError:
        pass
    for parent in resolved.parents:
        try:
            if os.path.samefile(parent, target):
                return True
        except OSError:
            continue
    return False


def evidence_files(runs_dir: Path, extra: Sequence[str]) -> Tuple[List[Path], List[Dict[str, str]]]:
    files: List[Path] = sorted(runs_dir.glob("*/lane.json")) if runs_dir.is_dir() else []
    missing: List[Dict[str, str]] = []
    for item in extra:
        path = Path(item).expanduser()
        if path.is_dir():
            files.extend(sorted(path.rglob("lane.json")))
        elif path.is_file():
            files.append(path)
        else:
            missing.append({"path": str(path), "why": "no such file or directory"})
    unique: Dict[str, Path] = {}
    for path in files:
        unique.setdefault(str(path.resolve()), path)
    return list(unique.values()), missing


def default_runs_dir() -> Path:
    """Where local lane records live (``e2e/runs``), whatever ``--runs-dir`` says."""
    return report.runs_root(paths.E2E_DIR)


def given_with_evidence(path: Path, runs_dir: Path, extra: Sequence[str]) -> bool:
    """True when ``path`` came from an ``--evidence`` argument and lies neither under ``runs_dir`` nor under
    the default runs directory (``--runs-dir`` cannot turn a local record into candidate or production evidence)."""
    if _under(path, runs_dir) or _under(path, default_runs_dir()):
        return False
    for item in extra:
        given = Path(item).expanduser()
        if given.is_dir() and _under(path, given):
            return True
        if given.is_file() and given.resolve() == path.resolve():
            return True
    return False


def load_evidence(runs_dir: Path, extra: Sequence[str], now: datetime) -> Tuple[List[Record], List[Dict[str, str]]]:
    files, ignored = evidence_files(runs_dir, extra)
    records: List[Record] = []
    for path in files:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            ignored.append({"path": str(path), "why": f"unreadable: {type(error).__name__}"})
            continue
        problem = record_problem(document, now)
        if problem:
            ignored.append({"path": str(path), "why": problem})
            continue
        records.append(Record(str(path), document, _parse_time(document["finished_at"]),
                              via_evidence=given_with_evidence(path, runs_dir, extra)))
    records.sort(key=lambda record: record.finished, reverse=True)
    return records, ignored


# ---------------------------------------------------------------------------
# Deciding claims
# ---------------------------------------------------------------------------


def record_claim_status(record: Record, claim: claims_catalogue.Claim) -> str:
    """The record's status for ``claim``: PROVEN only when stored AND recomputed say so."""
    stored = (record.stored_claim(claim.id) or {}).get("status")
    stored = stored if stored in lanes.CLAIM_STATUSES else lanes.NOT_RUN
    recomputed = lanes.claim_status(claim, record.leg(claim.leg))
    if FAILED in (stored, recomputed):
        return FAILED
    if stored == PROVEN and recomputed == PROVEN:
        return PROVEN
    if lanes.BLOCKED in (stored, recomputed):
        return lanes.BLOCKED
    return lanes.NOT_RUN


def acceptance(record: Record, level: str, current: Mapping[str, Mapping[str, Any]]) -> Optional[str]:
    """Why ``level`` does not accept ``record`` for the current tree (``None`` when it does)."""
    document = record.document
    if level == PRODUCTION:
        if not record.is_production:
            return "not production evidence"
        if not record.via_evidence:
            return ("production evidence counts only when passed with --evidence from outside e2e/runs/ (the "
                    "probe's output)")
        scope = document.get("scope")
        if not isinstance(scope, Mapping) or "connection_labels" not in scope:
            return "production evidence without a scope proves nothing (the probe states which connections it probed)"
        if scope["connection_labels"] is not None:
            return ("the probe ran on connection(s) " + ", ".join(map(str, scope["connection_labels"] or []))
                    + " only (--connection); a production claim needs every connection")
        deployed = document["deployed"]
        current_commits = treestate.commits(current)
        server, plugin = treestate.REPOSITORIES
        if deployed.get(server) != current_commits.get(server):
            return "production evidence names another deployed server commit"
        # A null plugin commit pairs through CANDIDATE_READY (nested below this level).
        if deployed.get(plugin) is not None and deployed.get(plugin) != current_commits.get(plugin):
            return "production evidence names another deployed plugin commit"
        return None
    if record.is_production:
        return "production evidence proves production claims only"
    if document["tree_changed_during_run"]:
        return "the tree changed during that run"
    tree = document["tree"]
    if record.origin == "local":
        if level == CANDIDATE:
            return "local evidence never counts for a candidate"
        if treestate.same_working_tree(tree, current):
            return None
        return "evidence of another tree (commit or fingerprint differs)"
    # CI evidence: tied to commits, so it proves only clean trees.
    if level == CANDIDATE and document.get("lane") != "candidate":
        return (f"a {document.get('lane')} record never counts for a candidate: only the candidate workflow's bundle "
                "does (its candidate lane runs after the Windows chain and the online release-train check)")
    if level == CANDIDATE and not record.via_evidence:
        return ("a candidate counts only CI evidence passed with --evidence from outside e2e/runs/ "
                "(the candidate workflow's bundle); a record under e2e/runs/ never does")
    if level == CANDIDATE and not document.get("run_url"):
        return "CI evidence without a run_url"
    if level == CANDIDATE and not ACTIONS_RUN_URL.fullmatch(str(document.get("run_url"))):
        return "the run_url is not a GitHub Actions run"
    unclean_ci = treestate.unclean_repositories(tree)
    if unclean_ci:
        return ("the CI run's tree was not clean ("
                + ", ".join(f"{name} {why}" for name, why in unclean_ci.items()) + ")")
    if not treestate.all_clean(current):
        return "CI evidence proves commits, and the current tree is not clean"
    if not treestate.same_commits(tree, current):
        return "CI evidence of other commits"
    return None


def _expired(record: Record, claim: claims_catalogue.Claim, now: datetime) -> bool:
    return claim.ttl_hours is not None and now - record.finished > timedelta(hours=claim.ttl_hours)


@dataclass
class Decision:
    status: str
    why: str = ""
    source: Optional[str] = None


def decide(claim: claims_catalogue.Claim, level: str, records: Sequence[Record],
           current: Mapping[str, Mapping[str, Any]], now: datetime) -> Decision:
    """The claim at one level: the newest decisive record the level accepts decides."""
    rejected: Optional[str] = None
    pending: Optional[Decision] = None
    for record in records:  # newest first
        if not record.mentions(claim):
            continue
        refused = acceptance(record, level, current)
        if refused:
            rejected = rejected or refused
            continue
        status = record_claim_status(record, claim)
        if status in (PROVEN, FAILED):
            if _expired(record, claim, now):
                return Decision(UNKNOWN, f"expired: the newest decisive run finished {record.document['finished_at']}"
                                         f" and the claim is valid for {claim.ttl_hours:g} h", record.path)
            why = "" if status == PROVEN else _failed_why(record, claim)
            return Decision(status, why, record.path)
        if pending is None:
            leg = record.leg(claim.leg) or {}
            pending = Decision(UNKNOWN, f"{status.lower().replace('_', ' ')} in the newest matching run"
                                        + (f": {leg.get('reason')}" if leg.get("reason") else ""), record.path)
    if pending is not None:
        return pending
    if rejected:
        return Decision(UNKNOWN, rejected)
    return Decision(UNKNOWN, "never run" if level != CANDIDATE else "never run by CI")


def _failed_why(record: Record, claim: claims_catalogue.Claim) -> str:
    leg = record.leg(claim.leg) or {}
    checks = leg.get("checks") if isinstance(leg.get("checks"), Mapping) else {}
    failing = [name for name in claim.checks if checks.get(name) == lanes.FAIL]
    detail = ("checks failed: " + ", ".join(failing)) if failing else f"leg {claim.leg} {leg.get('status', 'FAIL')}"
    return detail + (f" ({leg.get('reason')})" if leg.get("reason") else "")


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------


def _e2e(path: str) -> str:
    return str(paths.E2E_DIR / path)


def prove_with(claim: claims_catalogue.Claim, level: str, current: Mapping[str, Mapping[str, Any]]) -> str:
    pending = lanes.pending_reason(claim)
    if pending:
        return f"nothing yet: {pending}"
    if level == PRODUCTION:
        return PROBE_COMMAND
    leg = lanes.LEGS.get(claim.leg)
    unavailable = lanes.unavailable_reason(leg) if leg else "unknown leg"
    if unavailable:
        return f"nothing yet: leg {claim.leg} is not available ({unavailable})"
    if level == LOCAL:
        version = f" --ide-version {claim.ide_version}" if claim.ide_version else ""
        return f"{_e2e('test')} --lane {lanes.smallest_lane(claim.leg)}{version} --json"
    if level == CANDIDATE:
        pair = treestate.commits(current)
        return (f"the candidate workflow (readiness-candidate.yml) on exactly code4me2-server "
                f"{str(pair['code4me2-server'])[:12]} + code4me2 {str(pair['code4me2'])[:12]}, then `python3 -m "
                f"code4me_e2e readiness --level candidate --evidence <the candidate workflow's bundle>`")
    return PROBE_COMMAND


def considered_findings(records: Sequence[Record], current: Mapping[str, Mapping[str, Any]],
                        registry: Mapping[str, Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Every finding of the records the local or candidate level accepts for ``current``, one entry per id.

    Each is ``decided`` (with the registry entry) or ``open``; ``evidence`` names the records
    that reported it and ``levels`` the levels whose evidence did.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    for record in records:  # newest first: the newest record's wording wins
        levels = [level for level in (LOCAL, CANDIDATE) if acceptance(record, level, current) is None]
        if not levels:
            continue
        for finding in record.findings:
            finding_id = finding.get("id")
            key = finding_id if isinstance(finding_id, str) and finding_id else f"<finding without an id in {record.path}>"
            entry = merged.setdefault(key, {
                "id": finding_id, "title": finding.get("title"), "severity": finding.get("severity"),
                "where": finding.get("where"), "code": finding.get("code"), "cases": [], "legs": [],
                "evidence": [], "levels": []})
            for case in finding.get("cases") or []:
                if case not in entry["cases"]:
                    entry["cases"].append(case)
            for name, value in (("legs", finding.get("leg")), ("evidence", record.path)):
                if value and value not in entry[name]:
                    entry[name].append(value)
            entry["levels"] = [level for level in (LOCAL, CANDIDATE) if level in entry["levels"] or level in levels]
    findings = []
    for entry in merged.values():
        decision = registry.get(entry["id"]) if isinstance(entry["id"], str) else None
        findings.append(dict(entry, status="decided" if decision else "open",
                             decision=dict(decision) if decision else None))
    return findings


def evaluate(current: Mapping[str, Mapping[str, Any]], records: Sequence[Record], *, now: datetime,
             requested: str = LOCAL, catalogue: Sequence[claims_catalogue.Claim] = claims_catalogue.CLAIMS,
             ignored: Sequence[Mapping[str, str]] = (),
             registry: Tuple[Mapping[str, Mapping[str, Any]], Sequence[str]] = ({}, ()),
             decisions_changed_in_tree: Optional[bool] = None,
             registry_file: Optional[str] = None,
             tree_registry: Optional[Tuple[Mapping[str, Mapping[str, Any]], Sequence[str]]] = None
             ) -> Dict[str, Any]:
    """The readiness document for ``current`` from ``records`` (newest first).

    ``registry`` is the registry committed at HEAD (``lanes.load_head_registry()``): the only decisions that
    count. ``tree_registry`` (the working-tree file) is only reported: a decision found there and not at
    HEAD is listed under ``decisions.tree_only`` and decides nothing.
    """
    decisions: Dict[str, Dict[str, Decision]] = {
        claim.id: {level: decide(claim, level, records, current, now) for level in claim.levels}
        for claim in catalogue
    }
    pending = {claim.id: lanes.pending_reason(claim) for claim in catalogue}
    for claim in catalogue:
        if pending[claim.id]:
            for level, decision in decisions[claim.id].items():
                if decision.status == UNKNOWN:  # a proof or a failure of it is still shown as it is
                    decisions[claim.id][level] = Decision(UNKNOWN, f"pending: {pending[claim.id]} (required by no "
                                                                   "level until then)", decision.source)
    known, registry_problems = registry
    in_tree = dict((tree_registry or ({}, ()))[0])
    tree_only = [{"id": finding_id, "decision": entry.get("decision"),
                  "why": "only in the working tree: decisions count only as committed at HEAD"}
                 for finding_id, entry in in_tree.items() if known.get(finding_id) != entry]
    findings = considered_findings(records, current, known)
    reported = {finding["id"] for finding in findings}
    stale = [{"id": finding_id, "decision": entry.get("decision"),
              "why": "no evidence considered for this tree reports this finding (fixed, or not run yet): remove the "
                     "decision once it is fixed"}
             for finding_id, entry in known.items() if finding_id not in reported]

    def level_claims(level: str) -> List[claims_catalogue.Claim]:
        return [claim for claim in catalogue if level in claim.levels and not pending[claim.id]]

    def blockers(level: str) -> List[Dict[str, str]]:
        return [{"claim": claim.id, "status": decisions[claim.id][level].status, "why": decisions[claim.id][level].why}
                for claim in level_claims(level) if decisions[claim.id][level].status != PROVEN]

    unclean = treestate.unclean_repositories(current)
    deployed_record = next((record for record in records  # newest first
                            if record.is_production and acceptance(record, PRODUCTION, current) is None), None)
    conditions = {
        LOCAL: [],
        CANDIDATE: [{"condition": "clean_tree", "why": f"{name} is {why}"} for name, why in unclean.items()]
        + [{"condition": "finding_open", "finding": finding["id"], "why": f"{finding['id']} {OPEN_FINDING}"}
           for finding in findings if finding["status"] == "open"],
        PRODUCTION: [] if deployed_record is not None else [{
            "condition": "deployed_pair",
            "why": "no production evidence names the current server commit as deployed (with the current plugin "
                   "commit, or with null)"}],
    }
    holds: Dict[str, bool] = {}
    below = True
    for level in claims_catalogue.LEVELS:
        holds[level] = below and not conditions[level] and not blockers(level)
        below = holds[level]

    red = any(decisions[claim.id][LOCAL].status == FAILED for claim in catalogue
              if LOCAL in claim.levels and not pending[claim.id])
    if red:
        verdict = "RED"
    else:
        verdict = next((LEVEL_VERDICT[level] for level in reversed(claims_catalogue.LEVELS) if holds[level]),
                       UNKNOWN)

    not_proven: List[Dict[str, Any]] = []
    claim_entries: List[Dict[str, Any]] = []
    for claim in catalogue:
        per_level = decisions[claim.id]
        claim_entries.append({
            "id": claim.id, "leg": claim.leg, "levels": list(claim.levels),
            "status": {level: decision.status for level, decision in per_level.items()},
            "evidence": {level: decision.source for level, decision in per_level.items() if decision.source},
            "pending": pending[claim.id] or None,
        })
        unproven = {level: decision for level, decision in per_level.items() if decision.status != PROVEN}
        if unproven:
            not_proven.append({
                "kind": "claim", "id": claim.id, "statement": claim.statement,
                "status": {level: decision.status for level, decision in unproven.items()},
                "why": {level: decision.why for level, decision in unproven.items()},
                "prove_with": {level: prove_with(claim, level, current) for level in unproven},
                "required": not pending[claim.id],
            })
    for slug, statement, why in claims_catalogue.MANUAL:
        not_proven.append({"kind": "manual", "id": f"manual.{slug}", "statement": statement, "why": why,
                           "prove_with": "by hand, dated, before a plugin release (required by no level)"})
    for slug, statement in claims_catalogue.NO_LANE_PROVES:
        not_proven.append({"kind": "no_lane_proves", "id": f"outside.{slug}", "statement": statement,
                           "why": "no lane proves this", "prove_with": None})

    levels = {level: {"holds": holds[level], "verdict": LEVEL_VERDICT[level], "conditions": conditions[level],
                      "blocking_claims": blockers(level)}
              for level in claims_catalogue.LEVELS}
    levels[PRODUCTION]["deployed"] = deployed_pairing(deployed_record, holds[CANDIDATE], current, decisions)
    return {
        "schema": SCHEMA,
        "verdict": verdict,
        "meaning": MEANING[verdict],
        "requested_level": requested,
        "requested_level_holds": holds[requested] and not red,
        "evaluated_at": now.isoformat(),
        "tree": current,
        "levels": levels,
        "claims": claim_entries,
        "findings": findings,
        "decisions": {"registry": registry_file, "read_from": "HEAD", "stale": stale, "tree_only": tree_only,
                      "problems": list(registry_problems)},
        "decisions_changed_in_tree": decisions_changed_in_tree,
        "not_proven": not_proven,
        "next": next_steps(verdict, holds, decisions, [claim for claim in catalogue if not pending[claim.id]],
                           current, unclean, [finding for finding in findings if finding["status"] == "open"]),
        "evidence": {"records": [{"path": record.path, "lane": record.document.get("lane"),
                                  "origin": record.origin, "finished_at": record.document.get("finished_at")}
                                 for record in records],
                     "ignored": list(ignored)},
    }


def deployed_pairing(record: Optional[Record], candidate_holds: bool, current: Mapping[str, Mapping[str, Any]],
                     decisions: Mapping[str, Mapping[str, Decision]]) -> Optional[Dict[str, Any]]:
    """The deployed pair the newest matching production record names, and where its plugin commit comes from.

    The plugin is not deployed with the server, so a production record may name the server
    commit alone; the plugin commit is then the one ``CANDIDATE_READY`` holds for (the current
    one), and only while it holds.
    """
    if record is None:
        return None
    server, plugin = treestate.REPOSITORIES
    deployed = record.document["deployed"]
    entry: Dict[str, Any] = {server: deployed[server], plugin: deployed.get(plugin), "plugin_from": None,
                             "production_evidence": record.path, "candidate_evidence": []}
    if deployed.get(plugin) is not None:
        entry["plugin_from"] = "production evidence"
        entry["statement"] = (f"production runs server {deployed[server]} with plugin {deployed[plugin]} "
                              "(both named by the production evidence)")
        return entry
    if not candidate_holds:
        entry["statement"] = (f"production runs server {deployed[server]}; the production evidence names no plugin "
                              "commit and no candidate evidence pairs this server commit with the current plugin "
                              "commit (CANDIDATE_READY does not hold)")
        return entry
    paired = treestate.commits(current)[plugin]
    entry[plugin] = paired
    entry["plugin_from"] = "candidate evidence"
    entry["candidate_evidence"] = sorted({per_level[CANDIDATE].source for per_level in decisions.values()
                                          if CANDIDATE in per_level and per_level[CANDIDATE].source})
    entry["statement"] = f"production runs server {deployed[server]}, which was candidate-tested with plugin {paired}"
    return entry


def next_steps(verdict: str, holds: Mapping[str, bool], decisions: Mapping[str, Mapping[str, Decision]],
               catalogue: Sequence[claims_catalogue.Claim], current: Mapping[str, Mapping[str, Any]],
               unclean: Mapping[str, str], open_findings: Sequence[Mapping[str, Any]] = ()
               ) -> List[Dict[str, Optional[str]]]:
    """The commands to run, in order (``command`` is None for a step that is not a command)."""
    readiness = "cd " + str(paths.E2E_DIR) + " && python3 -m code4me_e2e readiness"
    steps: List[Dict[str, Optional[str]]] = []
    if not holds[LOCAL]:
        open_claims = [claim for claim in catalogue
                       if LOCAL in claim.levels and decisions[claim.id][LOCAL].status != PROVEN]
        runnable = [claim for claim in open_claims if not lanes.unavailable_reason(lanes.LEGS[claim.leg])]
        if verdict == "RED":
            failed = [claim.id for claim in open_claims if decisions[claim.id][LOCAL].status == FAILED]
            steps.append({"command": None, "why": "fix what failed: " + ", ".join(failed)})
        order = list(lanes.LANES)
        if runnable:
            lane = max((lanes.smallest_lane(claim.leg) for claim in runnable), key=order.index)
            steps.append({"command": f"{_e2e('test')} --lane {lane} --json",
                          "why": f"prove the {len(runnable)} local-level claim(s) that a lane can run"})
        for leg_id in sorted({claim.leg for claim in open_claims} - {claim.leg for claim in runnable}):
            steps.append({"command": None, "why": f"leg {leg_id} is not available "
                                                  f"({lanes.unavailable_reason(lanes.LEGS[leg_id])}); "
                                                  "LOCAL_GREEN cannot hold until it is"})
        steps.append({"command": readiness + " --json", "why": "read the verdict again"})
        return steps
    if not holds[CANDIDATE]:
        if open_findings:
            steps.append({"command": None, "why": f"{len(open_findings)} open finding(s) block a candidate: fix "
                                                  "each, or the owner records a decision in e2e/known-findings.json: "
                                                  + ", ".join(str(item["id"]) for item in open_findings)})
        if unclean:
            steps.append({"command": None, "why": "commit the changes in " + ", ".join(unclean)
                                                  + ": a dirty tree is never a candidate"})
        else:
            pair = treestate.commits(current)
            steps.append({"command": None,
                          "why": f"run the candidate workflow (readiness-candidate.yml: the Windows chain, the online "
                                 f"release-train check, then the candidate lane) on exactly code4me2-server "
                                 f"{pair['code4me2-server']}"
                                 f" + code4me2 {pair['code4me2']} (local evidence never counts here)"})
            steps.append({"command": readiness + " --level candidate --evidence <the candidate workflow's bundle> "
                                                 "--json",
                          "why": "read the candidate verdict from that bundle (gh run download, outside e2e/runs/)"})
        return steps
    if not holds[PRODUCTION]:
        steps.append({"command": None, "why": "deploy and tag exactly these commits (the owner's step), then run "
                                              "the production probe against production"})
        steps.append({"command": readiness + " --level production --evidence <the probe output> --json",
                      "why": "read the production verdict"})
        return steps
    steps.append({"command": None, "why": "nothing: every level holds; not_proven still lists what no lane proves"})
    return steps


def print_summary(document: Mapping[str, Any], stream=None) -> None:
    stream = stream or sys.stdout
    print(f"verdict: {document['verdict']}  {document['meaning']}", file=stream)
    for name, state in document["tree"].items():
        if state.get("error"):
            print(f"  {name}: unreadable ({state['error']})", file=stream)
        else:
            print(f"  {name}: {str(state.get('commit'))[:12]} on {state.get('branch')} "
                  f"({'dirty' if state.get('dirty') else 'clean'})", file=stream)
    for level, state in document["levels"].items():
        if state["holds"]:
            print(f"{level:<10} holds ({state['verdict']})", file=stream)
            continue
        reasons = [item["why"] for item in state["conditions"]]
        reasons += [f"{item['claim']} {item['status']}" + (f" ({item['why']})" if item["why"] else "")
                    for item in state["blocking_claims"][:4]]
        more = len(state["blocking_claims"]) - 4
        print(f"{level:<10} does not hold: " + "; ".join(reasons) + (f"; … {more} more" if more > 0 else ""),
              file=stream)
    deployed = document["levels"]["production"].get("deployed")
    if deployed:
        print(f"deployed:  {deployed['statement']}", file=stream)
    for finding in document["findings"]:
        decided = finding.get("decision") or {}
        state = (f"decided: {decided.get('decision')} by {decided.get('by')} on {decided.get('date')}"
                 if finding["status"] == "decided" else f"open, {OPEN_FINDING}")
        print(f"finding:   {finding['id']} ({finding.get('severity')}; {state}) {finding.get('title')}", file=stream)
    for item in document["decisions"]["stale"]:
        print(f"stale decision: {item['id']}: {item['why']}", file=stream)
    for item in document["decisions"]["tree_only"]:
        print(f"decision not counted: {item['id']}: {item['why']}", file=stream)
    for problem in document["decisions"]["problems"]:
        print(f"registry: {problem}", file=stream)
    if document.get("decisions_changed_in_tree"):
        print("decisions_changed_in_tree: e2e/known-findings.json differs from HEAD in this working tree", file=stream)
    for item in document["not_proven"]:
        if item["kind"] == "manual":
            print(f"manual:    {item['statement']} ({item['why']})", file=stream)
    claims_open = sum(1 for item in document["not_proven"] if item["kind"] == "claim")
    outside = sum(1 for item in document["not_proven"] if item["kind"] == "no_lane_proves")
    print(f"not proven: {claims_open} claim(s) + {outside} thing(s) no lane proves (--json lists them)", file=stream)
    print("next:", file=stream)
    for step in document["next"]:
        print(f"  -> {step['command'] or step['why']}", file=stream)


def main(args: Any, *, read_tree: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
         now: Optional[datetime] = None, stream=None, registry_path: Optional[Path] = None,
         decisions_changed: Optional[Callable[[], bool]] = None,
         head_registry: Optional[Callable[[], Tuple[Dict[str, Dict[str, Any]], List[str]]]] = None) -> int:
    now = now or datetime.now(timezone.utc)
    read_tree = treestate.read if read_tree is None else read_tree
    runs_dir = Path(args.runs_dir).expanduser() if getattr(args, "runs_dir", None) else report.runs_root(paths.E2E_DIR)
    records, ignored = load_evidence(runs_dir, list(getattr(args, "evidence", None) or []), now)
    path = Path(registry_path) if registry_path is not None else lanes.registry_path()
    changed = decisions_changed() if decisions_changed is not None else lanes.registry_changed_in_tree()
    committed = head_registry() if head_registry is not None else lanes.load_head_registry()
    document = evaluate(read_tree(), records, now=now, requested=args.level, ignored=ignored,
                        registry=committed, decisions_changed_in_tree=changed, registry_file=str(path),
                        tree_registry=lanes.load_registry(path))
    if args.as_json:
        print(json.dumps(document, indent=2), file=stream or sys.stdout)
    else:
        print_summary(document, stream)
    return 0 if document["requested_level_holds"] else 1
