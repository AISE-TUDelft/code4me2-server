"""Which lane a diff needs: the changed paths of both repositories through one rule table.

``python3 -m code4me_e2e changed [--base <ref>] [--json]``

Paths are the working tree, the index and untracked non-ignored files of both repositories,
plus the commits since ``--base`` (``<base>...HEAD``) when given. Each path, written as
``<repository>/<path>``, takes the lane of the FIRST matching rule of :data:`RULES`
(``fnmatch``: ``*`` also matches ``/``). Unknown paths fall through to ``pr`` (fail safe);
documentation alone needs ``fast``. Lanes are nested (``fast`` < ``pr`` < ``nightly``), so the
widest lane any path needs is the one to run. The repositories' own unit suites are printed
as hints (:data:`HINTS`, also first match per path): no lane runs them.
"""
from __future__ import annotations

import fnmatch
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import paths, treestate

SCHEMA = "code4me-e2e-changed/1"

#: Lanes a diff can need, narrowest first (``candidate`` is ``nightly`` on a clean tree in CI).
LANE_ORDER = ("fast", "pr", "nightly")


@dataclass(frozen=True)
class Rule:
    pattern: str
    lane: str
    reason: str


SERVER, PLUGIN = "code4me2-server/", "code4me2/"

RULES = (
    # Documentation only (both repositories track Markdown only as READMEs and docs/).
    Rule("*.md", "fast", "documentation only"),
    Rule(SERVER + "docs/*", "fast", "documentation only"),
    Rule(PLUGIN + "docs/*", "fast", "documentation only"),
    # CI configuration: the harness unit tests check the workflow wiring; CI runs the workflows.
    Rule(SERVER + ".github/*", "fast", "CI configuration (wiring checked by the harness unit tests)"),
    Rule(PLUGIN + ".github/*", "fast", "CI configuration"),
    # The release train: the fast lane runs its lint (and the harness unit tests).
    Rule(SERVER + "release-train.json", "fast", "the release-train file (the fast lane's lint)"),
    # The owner's decisions on findings: readiness reads them; no leg runs differently.
    Rule(SERVER + "e2e/known-findings.json", "fast", "the owner's decisions on recorded findings"),
    # The harness: unit tests alone, the layers only the nightly lane runs, everything else.
    Rule(SERVER + "e2e/tests/*", "fast", "harness unit tests"),
    Rule(SERVER + "e2e/browser/*", "nightly", "the browser layer's suite"),
    Rule(SERVER + "e2e/code4me_e2e/browser.py", "nightly", "the browser layer"),
    Rule(SERVER + "e2e/code4me_e2e/ui.py", "nightly", "the IDE layer"),
    Rule(SERVER + "e2e/code4me_e2e/native_agents.py", "nightly", "the agents layer"),
    Rule(SERVER + "e2e/code4me_e2e/real_agents.py", "nightly", "the agents layer"),
    Rule(SERVER + "e2e/code4me_e2e/acp_probe.py", "nightly", "the agents layer"),
    Rule(SERVER + "e2e/code4me_e2e/agent_provider.py", "nightly", "the agents layer's provider"),
    Rule(SERVER + "e2e/code4me_e2e/faults.py", "nightly", "the faults layer"),
    Rule(SERVER + "e2e/code4me_e2e/spool_replay.py", "nightly", "the faults layer's uploader replay"),
    Rule(SERVER + "e2e/code4me_e2e/fault_proxy.py", "nightly", "the faults layer and the IDE layer's fault hop"),
    Rule(SERVER + "e2e/code4me_e2e/ide_steps.py", "nightly", "the IDE layer's steps"),
    Rule(SERVER + "e2e/code4me_e2e/ide_diagnostics.py", "nightly", "the IDE layer's failure captures"),
    Rule(SERVER + "e2e/*", "pr", "the harness: chain and backend legs"),
    # The server.
    Rule(SERVER + "src/website/*", "nightly", "the website: browser layer"),
    Rule(SERVER + "src/*", "pr", "server code: the backend workflow and the chain's runtime"),
    Rule(SERVER + "packaging/*", "pr", "runtime packaging: the chain and the release import"),
    Rule(SERVER + "tests/*", "fast", "the server's own unit tests (no lane runs them; see hints)"),
    Rule(SERVER + "Dockerfile.cpu", "pr", "the backend image"),
    Rule(SERVER + "requirements.txt", "pr", "the backend image"),
    Rule(SERVER + "pyproject.toml", "pr", "the server package and the runtime build"),
    Rule(SERVER + "alembic.ini", "pr", "database migrations"),
    # The plugin.
    Rule(PLUGIN + "telemetry-acp-proxy/*", "pr", "the research proxy: the chain runs the packaged proxy"),
    Rule(PLUGIN + "src/test/*", "fast", "the plugin's own unit tests (no lane runs them; see hints)"),
    Rule(PLUGIN + "src/*", "nightly", "plugin code: the Kotlin fixture and the IDE layer"),
    Rule(PLUGIN + "integration-tests/*", "nightly", "the live Kotlin fixture"),
    Rule(PLUGIN + "dev/codex-acp-proxy/*", "nightly", "the vendored Codex ACP adapter: agents layer"),
    Rule(PLUGIN + "build.gradle.kts", "nightly", "the plugin build (the chain stages the proxy with it)"),
    Rule(PLUGIN + "settings.gradle.kts", "nightly", "the plugin build"),
    Rule(PLUGIN + "gradle.properties", "nightly", "the plugin build"),
    Rule(PLUGIN + "gradle/*", "nightly", "the plugin build"),
)

#: Applies when no rule matches.
FALLBACK = Rule("*", "pr", "unknown path: the pr lane (fail safe)")


@dataclass(frozen=True)
class Hint:
    pattern: str
    #: ``{server}`` and ``{plugin}`` are the repositories' paths; None: no unit-suite hint.
    command: Optional[str]
    reason: str


HINTS = (
    Hint(SERVER + "src/website/*", None, "the website has no Python unit suite"),
    Hint(SERVER + "src/code4me2_agent/*", "cd {server} && .venv/bin/python -m pytest -q tests/code4me2_agent",
         "the packaged agent's runner suite"),
    Hint(SERVER + "src/*", "cd {server} && .venv/bin/python -m pytest -q tests",
         "the server's own unit suite (database tests need TEST_DATABASE_URL)"),
    Hint(SERVER + "tests/*", "cd {server} && .venv/bin/python -m pytest -q tests",
         "the server's own unit suite (database tests need TEST_DATABASE_URL)"),
    Hint(PLUGIN + "telemetry-acp-proxy/*",
         "cd {plugin} && PYTHONPATH=telemetry-acp-proxy {server}/.venv/bin/python -m pytest -q telemetry-acp-proxy/tests",
         "the research proxy's own suite"),
    Hint(PLUGIN + "src/*", "cd {plugin} && ./gradlew :test", "the plugin's Kotlin unit tests"),
)


def rule_for(path: str) -> Rule:
    return next((rule for rule in RULES if fnmatch.fnmatchcase(path, rule.pattern)), FALLBACK)


def hint_for(path: str) -> Optional[Hint]:
    return next((hint for hint in HINTS if fnmatch.fnmatchcase(path, hint.pattern)), None)


class BaseRefError(ValueError):
    pass


def repository_changes(repo: Path, base: Optional[str], git: treestate.GitRunner) -> List[str]:
    """Changed paths of one repository (working tree, index, untracked, and since ``base``)."""
    names = set()
    names.update(treestate.split_nul(git(repo, ["diff", "--name-only", "-z", "--no-renames", "HEAD"])))
    names.update(treestate.split_nul(git(repo, ["diff", "--name-only", "-z", "--no-renames", "--cached", "HEAD"])))
    names.update(treestate.split_nul(git(repo, ["ls-files", "--others", "--exclude-standard", "-z"])))
    if base:
        try:
            git(repo, ["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"])
        except treestate.GitError as error:
            raise BaseRefError(f"--base {base!r} is not a commit in {repo}") from error
        names.update(treestate.split_nul(git(repo, ["diff", "--name-only", "-z", "--no-renames", f"{base}...HEAD"])))
    return sorted(names)


def analyse(changes: Mapping[str, Sequence[str]], errors: Sequence[Mapping[str, str]] = (),
            locations: Optional[Mapping[str, Optional[Path]]] = None, base: Optional[str] = None) -> Dict[str, Any]:
    """The lane, reasons, commands and hints for ``{repository: [paths]}``."""
    locations = treestate.repository_paths() if locations is None else locations
    entries = []
    for repository in treestate.REPOSITORIES:
        for path in changes.get(repository, ()):
            full = f"{repository}/{path}"
            rule = rule_for(full)
            entries.append({"path": full, "lane": rule.lane, "reason": rule.reason})
    needed = [entry["lane"] for entry in entries]
    if errors:
        needed.append(FALLBACK.lane)  # unreadable changes are unknown changes
    lane = max(needed, key=LANE_ORDER.index) if needed else "fast"
    reasons: Dict[tuple, int] = {}
    for entry in entries:
        key = (entry["lane"], entry["reason"])
        reasons[key] = reasons.get(key, 0) + 1
    for error in errors:
        reasons[(FALLBACK.lane, f"{error['repository']}: changes could not be listed")] = 0
    if not needed:
        reasons[("fast", "no changed paths")] = 0
    ordered = sorted(reasons.items(), key=lambda item: (-LANE_ORDER.index(item[0][0]), item[0][1]))
    server = locations.get("code4me2-server") or paths.E2E_DIR.parent
    plugin = locations.get("code4me2") or "<workspace>/code4me2"
    hints: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        hint = hint_for(entry["path"])
        if hint is None or hint.command is None:
            continue
        command = hint.command.format(server=server, plugin=plugin)
        hints.setdefault(command, {"command": command, "reason": hint.reason, "paths": 0})["paths"] += 1
    readiness = f"cd {paths.E2E_DIR} && python3 -m code4me_e2e readiness --json"
    return {
        "schema": SCHEMA,
        "base": base,
        "lane": lane,
        "lanes": sorted({lane_name for (lane_name, _), _ in ordered}, key=LANE_ORDER.index),
        "reasons": [{"lane": lane_name, "reason": reason, "paths": count} for (lane_name, reason), count in ordered],
        "paths": entries,
        "errors": list(errors),
        "commands": [f"{paths.E2E_DIR / 'test'} --lane {lane} --json", readiness],
        "hints": list(hints.values()),
    }


def collect(base: Optional[str], git: treestate.GitRunner = treestate.run_git,
            locations: Optional[Mapping[str, Optional[Path]]] = None):
    locations = treestate.repository_paths() if locations is None else locations
    changes: Dict[str, List[str]] = {}
    errors: List[Dict[str, str]] = []
    for repository in treestate.REPOSITORIES:
        location = locations.get(repository)
        if location is None or not Path(location).is_dir():
            errors.append({"repository": repository, "error": "repository not found"})
            continue
        try:
            top = Path(git(Path(location), ["rev-parse", "--show-toplevel"]).decode().strip())
            changes[repository] = repository_changes(top, base, git)
        except treestate.GitError as error:
            errors.append({"repository": repository, "error": str(error)})
    return changes, errors, locations


def print_summary(document: Mapping[str, Any], stream=None) -> None:
    stream = stream or sys.stdout
    print(f"needs lane: {document['lane']}" + (f"  (since {document['base']})" if document["base"] else ""),
          file=stream)
    for item in document["reasons"]:
        count = f" ({item['paths']} path{'s' if item['paths'] != 1 else ''})" if item["paths"] else ""
        print(f"  {item['lane']:<8} {item['reason']}{count}", file=stream)
    for error in document["errors"]:
        print(f"  error: {error['repository']}: {error['error']}", file=stream)
    print("run:", file=stream)
    for command in document["commands"]:
        print(f"  {command}", file=stream)
    if document["hints"]:
        print("unit-suite hints (no lane runs these):", file=stream)
        for hint in document["hints"]:
            print(f"  {hint['command']}   # {hint['reason']}", file=stream)


def main(args: Any, *, git: treestate.GitRunner = treestate.run_git,
         locations: Optional[Mapping[str, Optional[Path]]] = None, stream=None) -> int:
    base = getattr(args, "base", None)
    if base is not None and (not base.strip() or base.startswith("-")):
        print(f"changed: --base {base!r} is not a usable ref", file=sys.stderr)
        return 2
    try:
        changes, errors, locations = collect(base, git, locations)
    except BaseRefError as error:
        print(f"changed: {error}", file=sys.stderr)
        return 2
    document = analyse(changes, errors, locations, base)
    if args.as_json:
        print(json.dumps(document, indent=2), file=stream or sys.stdout)
    else:
        print_summary(document, stream)
    return 0
