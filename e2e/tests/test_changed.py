"""`changed`: changed paths of both repositories map to the lane they need (fail safe)."""
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from code4me_e2e import changed, lanes, paths, treestate


class FakeGit:
    """Changed-path listings per repository; ``bases`` are the refs that resolve."""

    def __init__(self, listings, bases=("origin/main",)):
        self.listings, self.bases, self.calls = listings, set(bases), []

    def __call__(self, repo, args):
        self.calls.append((Path(repo).name, list(args)))
        name = Path(repo).name
        if args[:2] == ["rev-parse", "--show-toplevel"]:
            return str(repo).encode() + b"\n"
        if args[:2] == ["rev-parse", "--verify"]:
            if args[-1].replace("^{commit}", "") not in self.bases:
                raise treestate.GitError("git rev-parse exited 1: no output")
            return b"0" * 40 + b"\n"
        listing = self.listings.get(name, {})
        if args[0] == "ls-files":
            key = "untracked"
        elif "--cached" in args:
            key = "index"
        elif any("..." in arg for arg in args):
            key = "since_base"
        else:
            key = "worktree"
        return b"".join(path.encode() + b"\0" for path in listing.get(key, ()))


class ChangedTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.locations = {"code4me2-server": root / "code4me2-server", "code4me2": root / "code4me2"}
        for location in self.locations.values():
            location.mkdir()

    def run_main(self, listings, *, base=None, bases=("origin/main",), locations=None):
        out = io.StringIO()
        git = FakeGit(listings, bases)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc = changed.main(Namespace(base=base, as_json=True), git=git,
                              locations=self.locations if locations is None else locations, stream=out)
        return rc, (json.loads(out.getvalue()) if out.getvalue() else None), git, err.getvalue()

    def test_rule_table_examples(self):
        cases = {
            "code4me2-server/e2e/README.md": "fast",
            "code4me2-server/docs/operations/deploy.md": "fast",
            "code4me2/docs/participant/guide.txt": "fast",
            "code4me2-server/.github/workflows/e2e.yml": "fast",
            "code4me2-server/e2e/tests/test_lanes.py": "fast",
            "code4me2-server/tests/backend_tests/test_x.py": "fast",
            "code4me2/src/test/kotlin/FooTest.kt": "fast",
            "code4me2-server/release-train.json": "fast",
            "code4me2-server/e2e/known-findings.json": "fast",
            "code4me2-server/e2e/code4me_e2e/steps.py": "pr",
            "code4me2-server/e2e/chain/driver.py": "pr",
            "code4me2-server/e2e/doubles/model.py": "pr",
            "code4me2-server/src/backend/routers/acp/__init__.py": "pr",
            "code4me2-server/src/code4me2_agent/adapters.py": "pr",
            "code4me2-server/packaging/code4me2-agent.spec": "pr",
            "code4me2-server/Dockerfile.cpu": "pr",
            "code4me2/telemetry-acp-proxy/telemetry_acp_proxy/main.py": "pr",
            "code4me2-server/e2e/code4me_e2e/ui.py": "nightly",
            # Issue 21: the faults layer and the IDE-layer steps run only in the long lanes.
            "code4me2-server/e2e/code4me_e2e/faults.py": "nightly",
            "code4me2-server/e2e/code4me_e2e/spool_replay.py": "nightly",
            "code4me2-server/e2e/code4me_e2e/fault_proxy.py": "nightly",
            "code4me2-server/e2e/code4me_e2e/ide_steps.py": "nightly",
            "code4me2-server/e2e/code4me_e2e/ide_diagnostics.py": "nightly",
            "code4me2-server/e2e/doubles/edge.py": "pr",
            "code4me2-server/e2e/browser/scenarios.py": "nightly",
            "code4me2-server/src/website/src/App.tsx": "nightly",
            "code4me2/src/main/kotlin/me/code4me/Plugin.kt": "nightly",
            "code4me2/integration-tests/src/Live.kt": "nightly",
            "code4me2/build.gradle.kts": "nightly",
            "code4me2/dev/codex-acp-proxy/codex-acp/src/index.ts": "nightly",
            "code4me2-server/.gitignore": "pr",
            "code4me2/some/new/thing.bin": "pr",
        }
        for path, lane in cases.items():
            with self.subTest(path):
                self.assertEqual(lane, changed.rule_for(path).lane)

    def test_unknown_paths_need_the_pr_lane(self):
        self.assertIs(changed.FALLBACK, changed.rule_for("code4me2-server/brand-new-dir/file.py"))
        self.assertEqual("pr", changed.FALLBACK.lane)

    def test_rules_are_plain_data_with_known_lanes(self):
        self.assertEqual(("fast", "pr", "nightly"), changed.LANE_ORDER)
        self.assertTrue(set(changed.LANE_ORDER) <= set(lanes.LANES))
        for rule in changed.RULES:
            with self.subTest(rule.pattern):
                self.assertIn(rule.lane, changed.LANE_ORDER)
                self.assertTrue(rule.reason)
                self.assertTrue(rule.pattern.startswith(("code4me2-server/", "code4me2/", "*.")), rule.pattern)

    def test_the_widest_lane_wins_and_documentation_alone_is_fast(self):
        rc, document, _, _ = self.run_main({"code4me2-server": {"worktree": ["e2e/README.md"]},
                                            "code4me2": {"untracked": ["docs/new.md"]}})
        self.assertEqual((0, "fast"), (rc, document["lane"]))
        self.assertEqual([{"lane": "fast", "reason": "documentation only", "paths": 2}], document["reasons"])
        rc, document, _, _ = self.run_main({"code4me2-server": {"worktree": ["e2e/README.md", "src/x.py"]},
                                            "code4me2": {"index": ["src/main/kotlin/A.kt"]}})
        self.assertEqual("nightly", document["lane"])
        self.assertEqual(["fast", "pr", "nightly"], document["lanes"])
        self.assertEqual(["nightly", "pr", "fast"], [item["lane"] for item in document["reasons"]])
        self.assertTrue(document["commands"][0].endswith("test --lane nightly --json"))
        self.assertIn("readiness --json", document["commands"][1])

    def test_no_changes_need_only_the_fast_lane(self):
        rc, document, _, _ = self.run_main({})
        self.assertEqual("fast", document["lane"])
        self.assertEqual([{"lane": "fast", "reason": "no changed paths", "paths": 0}], document["reasons"])

    def test_worktree_index_untracked_and_commits_since_base_all_count(self):
        listings = {"code4me2-server": {"worktree": ["a.py"], "index": ["b.py"], "untracked": ["c.py"],
                                        "since_base": ["d.py"]}}
        _, document, git, _ = self.run_main(listings, base="origin/main")
        self.assertEqual(["code4me2-server/" + name for name in ("a.py", "b.py", "c.py", "d.py")],
                         [entry["path"] for entry in document["paths"]])
        self.assertEqual("origin/main", document["base"])
        _, without_base, _, _ = self.run_main(listings)
        self.assertNotIn("code4me2-server/d.py", [entry["path"] for entry in without_base["paths"]])
        for _, args in git.calls:
            self.assertIn(args[0], treestate.READ_ONLY_SUBCOMMANDS)
            if args[0] == "diff":
                self.assertIn("--no-renames", args, "a rename counts its old path too")

    def test_a_base_that_does_not_resolve_or_looks_like_an_option_exits_2(self):
        for base in ("no-such-branch", "--output=/tmp/x", "-p", " "):
            with self.subTest(base):
                rc, document, _, err = self.run_main({}, base=base)
                self.assertEqual(2, rc)
                self.assertIsNone(document)
                self.assertIn("--base", err)

    def test_a_repository_that_cannot_be_read_fails_safe_to_pr(self):
        locations = dict(self.locations, code4me2=None)
        rc, document, _, _ = self.run_main({"code4me2-server": {"worktree": ["README.md"]}}, locations=locations)
        self.assertEqual((0, "pr"), (rc, document["lane"]))
        self.assertEqual([{"repository": "code4me2", "error": "repository not found"}], document["errors"])

    def test_unit_suite_hints(self):
        listings = {"code4me2-server": {"worktree": ["src/code4me2_agent/a.py", "src/research/b.py",
                                                     "src/website/c.tsx"]},
                    "code4me2": {"worktree": ["src/main/kotlin/A.kt", "telemetry-acp-proxy/x.py"]}}
        _, document, _, _ = self.run_main(listings)
        commands = [hint["command"] for hint in document["hints"]]
        server, plugin = self.locations["code4me2-server"], self.locations["code4me2"]
        self.assertIn(f"cd {server} && .venv/bin/python -m pytest -q tests/code4me2_agent", commands)
        self.assertIn(f"cd {server} && .venv/bin/python -m pytest -q tests", commands)
        self.assertIn(f"cd {plugin} && ./gradlew :test", commands)
        self.assertTrue(any("telemetry-acp-proxy/tests" in command for command in commands))
        self.assertEqual(4, len(commands), "the website has no unit-suite hint")

    def test_human_summary(self):
        out = io.StringIO()
        changed.main(Namespace(base=None, as_json=False),
                     git=FakeGit({"code4me2-server": {"worktree": ["src/x.py"]}}), locations=self.locations, stream=out)
        text = out.getvalue()
        self.assertTrue(text.startswith("needs lane: pr"))
        self.assertIn("--lane pr --json", text)
        self.assertIn("unit-suite hints", text)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_the_real_repositories_and_the_test_script(self):
        script = paths.E2E_DIR / "test"
        completed = subprocess.run([sys.executable, str(script), "changed", "--json"], capture_output=True,
                                   text=True, timeout=120)
        self.assertEqual(0, completed.returncode, completed.stderr)
        document = json.loads(completed.stdout)
        self.assertIn(document["lane"], changed.LANE_ORDER)
        self.assertEqual(changed.SCHEMA, document["schema"])


if __name__ == "__main__":
    unittest.main()
