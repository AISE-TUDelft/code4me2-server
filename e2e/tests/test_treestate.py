"""Tree state: fingerprints, read-only Git, and unreadable repositories that are never clean."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from code4me_e2e import paths, treestate

COMMIT = "1" * 40


class FakeGit:
    """Canned answers for the read-only commands ``read_repository`` issues."""

    def __init__(self, top, *, commit=COMMIT, branch="main", diff_head=b"", diff_cached=b"",
                 untracked=(), status=b"", fail_on=None):
        self.top = Path(top)
        self.commit, self.branch = commit, branch
        self.diff_head, self.diff_cached = diff_head, diff_cached
        self.untracked, self.status, self.fail_on = list(untracked), status, fail_on
        self.calls = []

    def __call__(self, repo, args):
        self.calls.append(list(args))
        if self.fail_on and args[0] == self.fail_on:
            raise treestate.GitError(f"git {args[0]} exited 128: fatal")
        if args[:2] == ["rev-parse", "--show-toplevel"]:
            return str(self.top).encode() + b"\n"
        if args[:2] == ["rev-parse", "--verify"]:
            return self.commit.encode() + b"\n"
        if args[:2] == ["rev-parse", "--abbrev-ref"]:
            return self.branch.encode() + b"\n"
        if args[:2] == ["diff", "HEAD"]:
            return self.diff_head
        if args[:2] == ["diff", "--cached"]:
            return self.diff_cached
        if args[0] == "ls-files":
            return b"".join(name.encode() + b"\0" for name in self.untracked)
        if args[0] == "status":
            return self.status
        raise AssertionError(f"unexpected git call {args}")


class TreeStateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.top = Path(self.temp.name)

    def read(self, **kwargs):
        return treestate.read_repository(self.top, FakeGit(self.top, **kwargs))

    def test_clean_repository_has_commit_branch_and_fingerprint(self):
        state = self.read()
        self.assertEqual(COMMIT, state["commit"])
        self.assertEqual("main", state["branch"])
        self.assertIs(False, state["dirty"])
        self.assertRegex(state["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertNotIn("error", state)
        self.assertEqual(state, self.read(), "equal inputs give an equal state")

    def test_fingerprint_changes_with_commit_tracked_content_index_and_untracked_files(self):
        base = self.read()["fingerprint"]
        (self.top / "new.txt").write_text("one")
        with_untracked = self.read(untracked=["new.txt"])["fingerprint"]
        (self.top / "new.txt").write_text("two")
        changed_untracked = self.read(untracked=["new.txt"])["fingerprint"]
        (self.top / "other.txt").write_text("two")
        renamed_untracked = self.read(untracked=["other.txt"])["fingerprint"]
        variants = {
            "base": base,
            "commit": self.read(commit="2" * 40)["fingerprint"],
            "worktree": self.read(diff_head=b"diff --git a/x b/x\n+1\n")["fingerprint"],
            "worktree2": self.read(diff_head=b"diff --git a/x b/x\n+2\n")["fingerprint"],
            "index": self.read(diff_cached=b"diff --git a/x b/x\n+1\n")["fingerprint"],
            "untracked": with_untracked,
            "untracked_content": changed_untracked,
            "untracked_name": renamed_untracked,
        }
        self.assertEqual(len(variants), len(set(variants.values())), variants)

    def test_fingerprint_ignores_the_order_of_untracked_files(self):
        first = treestate.fingerprint(COMMIT, b"", b"", [("a", "1"), ("b", "2")])
        self.assertEqual(first, treestate.fingerprint(COMMIT, b"", b"", [("b", "2"), ("a", "1")]))
        self.assertNotEqual(first, treestate.fingerprint(COMMIT, b"", b"", [("a", "2"), ("b", "1")]))

    def test_each_kind_of_change_makes_the_repository_dirty(self):
        (self.top / "u.txt").write_text("x")
        for label, kwargs in (("worktree", {"diff_head": b"+x"}), ("index", {"diff_cached": b"+x"}),
                              ("untracked", {"untracked": ["u.txt"]}), ("status", {"status": b" M x\0"})):
            with self.subTest(label):
                self.assertIs(True, self.read(**kwargs)["dirty"])

    def test_unreadable_repositories_are_dirty_and_never_match(self):
        missing = treestate.read_repository(self.top / "absent", FakeGit(self.top))
        failing = treestate.read_repository(self.top, FakeGit(self.top, fail_on="diff"))
        nowhere = treestate.read_repository(None, FakeGit(self.top))
        for state in (missing, failing, nowhere):
            with self.subTest(state=state.get("error")):
                self.assertTrue(state["error"])
                self.assertIs(True, state["dirty"])
                self.assertIsNone(state["fingerprint"])
        tree = {"code4me2-server": self.read(), "code4me2": failing}
        self.assertEqual({"code4me2"}, set(treestate.unclean_repositories(tree)))
        self.assertTrue(treestate.unclean_repositories(tree)["code4me2"].startswith("unreadable"))
        self.assertFalse(treestate.all_clean(tree))
        self.assertFalse(treestate.same_working_tree(tree, tree), "an unreadable repository never matches")
        self.assertFalse(treestate.same_commits(tree, tree))
        self.assertTrue(treestate.identical(tree, tree), "the same failure twice is no change during a run")

    def test_only_read_only_git_commands_run(self):
        fake = FakeGit(self.top, untracked=[])
        treestate.read_repository(self.top, fake)
        self.assertTrue(fake.calls)
        self.assertTrue(all(call[0] in treestate.READ_ONLY_SUBCOMMANDS for call in fake.calls), fake.calls)
        for forbidden in ("add", "commit", "stash", "checkout", "reset", "restore", "clean", "switch", "fetch"):
            with self.subTest(forbidden), self.assertRaises(treestate.GitError):
                treestate.git_command(self.top, [forbidden])
        command = treestate.git_command(self.top, ["status", "--porcelain=v1"])
        self.assertEqual(["git", "-C", str(self.top), "--no-optional-locks"], command[:4])

    def test_git_environment_cannot_redirect_to_another_repository(self):
        env = treestate.git_environment({"GIT_DIR": "/elsewhere/.git", "GIT_WORK_TREE": "/elsewhere",
                                         "GIT_INDEX_FILE": "/tmp/index", "PATH": "/bin"})
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            self.assertNotIn(name, env)
        self.assertEqual("0", env["GIT_OPTIONAL_LOCKS"])
        self.assertEqual("/bin", env["PATH"])

    def test_same_commits_is_weaker_than_same_working_tree(self):
        clean = {"code4me2-server": self.read(), "code4me2": self.read()}
        (self.top / "u.txt").write_text("x")
        dirty_server = dict(clean, **{"code4me2-server": self.read(untracked=["u.txt"])})
        self.assertTrue(treestate.same_commits(clean, dirty_server))
        self.assertFalse(treestate.same_working_tree(clean, dirty_server))
        self.assertFalse(treestate.identical(clean, dirty_server))
        self.assertTrue(treestate.same_working_tree(clean, clean))
        self.assertTrue(treestate.all_clean(clean))
        self.assertEqual({"code4me2-server": "dirty"}, treestate.unclean_repositories(dirty_server))

    def test_repository_locations_follow_the_workspace(self):
        with patch.object(paths, "WORKSPACE_ROOT", self.top):
            self.assertEqual({"code4me2-server": self.top / "code4me2-server", "code4me2": self.top / "code4me2"},
                             treestate.repository_paths())
        with patch.object(paths, "WORKSPACE_ROOT", None):
            located = treestate.repository_paths()
        self.assertEqual(paths.E2E_DIR.parent, located["code4me2-server"])
        self.assertIsNone(located["code4me2"], "no workspace: the plugin is unknown, never assumed clean")

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_reads_this_repository_with_real_git_read_only(self):
        server = paths.E2E_DIR.parent
        expected = subprocess.run(["git", "-C", str(server), "rev-parse", "HEAD"], capture_output=True, text=True)
        if expected.returncode != 0:
            self.skipTest("the harness is not inside a Git checkout")
        state = treestate.read_repository(server)
        self.assertNotIn("error", state)
        self.assertEqual(expected.stdout.strip(), state["commit"])
        self.assertIsInstance(state["dirty"], bool)
        self.assertTrue(re.fullmatch(r"[0-9a-f]{64}", state["fingerprint"]))


if __name__ == "__main__":
    unittest.main()
