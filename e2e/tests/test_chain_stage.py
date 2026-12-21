"""Chain test: staging CI inputs at the plugin's install locations (e2e/chain/stage.py)."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import stage  # noqa: E402


class StageTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.archive = self.temp / "code4me-agent-macos-arm64.zip"
        with zipfile.ZipFile(self.archive, "w") as bundle:
            for name, mode, data in (("code4me2-agent", 0o755, b"exe"), ("_internal/lib.so", 0o644, b"so")):
                info = zipfile.ZipInfo(name)
                info.external_attr = (stat.S_IFREG | mode) << 16
                info.create_system = 3
                bundle.writestr(info, data)
        self.digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.proxy = self.temp / "staging"
        (self.proxy / "platforms" / "macos-aarch64").mkdir(parents=True)
        (self.proxy / "platforms" / "macos-aarch64" / "telemetry-acp-proxy").write_bytes(b"proxy")
        (self.proxy / stage.PROXY_MANIFEST).write_text('{"schema_version":"1"}', encoding="utf-8")
        self.manifest = self.temp / "native-macos-arm64.json"
        self.manifest.write_text(json.dumps({"runtime_version": "0.0.8-rc.1", "artifacts": [{
            "archive": self.archive.name, "sha256": self.digest, "size": self.archive.stat().st_size}]}),
            encoding="utf-8")

    def test_layout_mirrors_the_plugin_installers(self):
        system = self.temp / "sys dir ö" / "IntelliJIdea2026.2"
        roots = stage.stage(self.archive, self.proxy, system, manifest=self.manifest, windows=False)
        runtime = Path(roots["CHAIN_RUNTIME_ROOT"])
        self.assertEqual(runtime, system / "code4me" / "runtimes" / "code4me-agent" / f"0.0.8-rc.1-{self.digest[:12]}")
        self.assertEqual((runtime / "_internal" / "lib.so").read_bytes(), b"so")
        manifest_digest = hashlib.sha256((self.proxy / stage.PROXY_MANIFEST).read_bytes()).hexdigest()
        self.assertEqual(Path(roots["CHAIN_PROXY_ROOT"]), system / "code4me" / "research-runtime" / manifest_digest)
        if os.name != "nt":
            self.assertTrue(os.access(runtime / "code4me2-agent", os.X_OK))
            self.assertFalse(os.access(runtime / "_internal" / "lib.so", os.X_OK))
        windows = stage.stage(self.archive, self.proxy, system, windows=True)
        self.assertEqual(Path(windows["CHAIN_PROXY_ROOT"]).name, manifest_digest[:16])
        self.assertTrue(Path(windows["CHAIN_RUNTIME_ROOT"]).name.startswith("0.0.0-chain-"))
        # The version the Prepare self-check must report comes only from a manifest, never the fallback.
        self.assertEqual(roots["CHAIN_RUNTIME_VERSION"], "0.0.8-rc.1")
        self.assertNotIn("CHAIN_RUNTIME_VERSION", windows)

    def test_the_stage_cli_exports_the_expected_version_and_needs_one(self):
        env = self.temp / "github-env"
        argv = ["stage", "--runtime-zip", str(self.archive), "--proxy-root", str(self.proxy),
                "--system-dir", str(self.temp / "system"), "--github-env"]
        with mock.patch.dict(os.environ, {"GITHUB_ENV": str(env)}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(stage.main([*argv, "--runtime-manifest", str(self.manifest)]), 0)
            exported = dict(line.split("=", 1) for line in env.read_text(encoding="utf-8").splitlines())
            self.assertEqual(exported["CHAIN_RUNTIME_VERSION"], "0.0.8-rc.1")
            unversioned = self.temp / "unversioned.json"
            unversioned.write_text(json.dumps({"artifacts": []}), encoding="utf-8")
            for manifest in (unversioned, self.temp / "absent.json"):
                with self.subTest(manifest=manifest.name), self.assertRaises(SystemExit):
                    stage.main([*argv, "--runtime-manifest", str(manifest)])

    def test_asset_verification(self):
        self.assertEqual(stage.verify_asset(self.manifest, self.archive)["sha256"], self.digest)
        self.archive.write_bytes(self.archive.read_bytes() + b"x")
        with self.assertRaises(SystemExit):
            stage.verify_asset(self.manifest, self.archive)
        other = self.temp / "other.zip"
        other.write_bytes(b"")
        with self.assertRaises(SystemExit):
            stage.verify_asset(self.manifest, other)

    def test_release_tags_are_validated_before_any_use(self):
        for good in ("runtime-v0.0.8", "runtime-v0.0.8-rc.1", "runtime-v12.3.45-beta-2"):
            self.assertEqual(stage.validate_tag(good), good)
        for bad in ("", "v0.0.8", "runtime-v0.0", "runtime-v0.0.8 ", "runtime-v0.0.8;rm -rf /", "runtime-v0.0.8\n",
                    "--clobber", "runtime-v0.0.8-rc.1$(id)", "runtime-v0.0.8/../x", None):
            with self.subTest(tag=bad), self.assertRaises(SystemExit):
                stage.validate_tag(bad)

    def test_the_released_tag_file(self):
        path = self.temp / "released-runtime-tag"
        self.assertEqual(stage.read_released_tag(path), "")  # missing: skip
        for text, expected in (("", ""), ("# none yet\n", ""), ("\n  \n", ""), ("runtime-v0.0.8-rc.1\n", "runtime-v0.0.8-rc.1"),
                               ("﻿runtime-v0.0.9  # the rc under test\n", "runtime-v0.0.9")):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                self.assertEqual(stage.read_released_tag(path), expected)
        for text in ("runtime-v0.0.8;id\n", "runtime-v0.0.8\nruntime-v0.0.9\n", "latest\n"):
            with self.subTest(text=text), self.assertRaises(SystemExit):
                path.write_text(text, encoding="utf-8")
                stage.read_released_tag(path)

    def test_the_tracked_file_exists_and_parses(self):
        # Its content is configuration (a tag, empty or a comment): only its shape is checked, so
        # changing or clearing the tag never turns these unit tests red.
        tracked = E2E / "chain" / "released-runtime-tag"
        self.assertTrue(tracked.is_file(), "e2e/chain/released-runtime-tag must be tracked")
        tag = stage.read_released_tag(tracked)
        self.assertTrue(tag == "" or stage.validate_tag(tag) == tag)
        values = [line.split("#", 1)[0].strip() for line in tracked.read_text(encoding="utf-8-sig").splitlines()]
        self.assertLessEqual(len([value for value in values if value]), 1)

    def test_plan_refuses_a_missing_tag_file(self):
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stdout(io.StringIO()):
            stage.main(["plan", "--tag-file", str(self.temp / "absent"), "--dispatch-tag", ""])
        self.assertIn("missing", str(raised.exception.code))

    def test_plan_adds_a_released_real_sac_leg_or_follows_a_dispatch(self):
        built = stage.plan("")
        self.assertEqual([(leg["key"], leg["os"], leg["mode"], leg["runtime_tag"]) for leg in built["matrix"]["include"]],
                         [("custom", "windows-2025", "custom", ""), ("sac", "windows-11-arm", "sac", "")])
        self.assertEqual(built["released_tag"], "")
        released = stage.plan("runtime-v0.0.8-rc.1")
        legs = released["matrix"]["include"]
        self.assertEqual([leg["runtime_tag"] for leg in legs], ["", "", "runtime-v0.0.8-rc.1"])
        self.assertEqual((legs[2]["key"], legs[2]["os"], legs[2]["mode"], legs[2]["variant"]),
                         ("released", "windows-11-arm", "sac", "windows-arm64-sac-released"))
        self.assertEqual(released["released_tag"], "runtime-v0.0.8-rc.1")
        # A runtimeTag dispatch tests its tag on every leg (nothing built), as it always did.
        dispatched = stage.plan("runtime-v0.0.8-rc.1", "runtime-v0.0.8-rc.2")
        self.assertEqual([(leg["key"], leg["runtime_tag"]) for leg in dispatched["matrix"]["include"]],
                         [("custom", "runtime-v0.0.8-rc.2"), ("sac", "runtime-v0.0.8-rc.2")])
        with self.assertRaises(SystemExit):
            stage.plan("", "runtime-v1;id")
        self.assertEqual(len({leg["variant"] for leg in legs}), len(legs))  # artifact names stay unique

    def test_plan_cli_writes_the_matrix_output(self):
        tag_file = self.temp / "released-runtime-tag"
        tag_file.write_text("runtime-v0.0.8-rc.1\n", encoding="utf-8")
        output = self.temp / "github-output"
        with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(stage.main(["plan", "--tag-file", str(tag_file), "--dispatch-tag", ""]), 0)
        lines = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
        self.assertEqual(lines["released_tag"], "runtime-v0.0.8-rc.1")
        self.assertEqual(len(json.loads(lines["matrix"])["include"]), 3)

    def fake_gh(self, archive_bytes=None, commit="a" * 40, files=None):
        """A recording stand-in for gh: release download writes the assets, api returns file content."""
        calls = []
        files = files or {}

        def runner(command, **_):
            calls.append(command)
            self.assertIsInstance(command, list)
            if command[1:3] == ["release", "download"]:
                dest = Path(command[command.index("--dir") + 1])
                (dest / "code4me-agent-windows-x64.zip").write_bytes(archive_bytes if archive_bytes is not None
                                                                    else self.archive.read_bytes())
                data = self.archive.read_bytes()
                (dest / stage.RELEASE_MANIFEST).write_text(json.dumps({
                    "runtime_version": "0.0.8-rc.1", "server_commit": commit, "artifacts": [{
                        "archive": "code4me-agent-windows-x64.zip", "sha256": hashlib.sha256(data).hexdigest(),
                        "size": len(data)}]}), encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, b"", b"")
            if command[1] == "api":
                path = command[-1].split("/contents/", 1)[1].split("?", 1)[0]
                return subprocess.CompletedProcess(command, 0, files.get(path, f"content of {path}".encode()), b"")
            return subprocess.CompletedProcess(command, 1, b"", b"unexpected")

        return runner, calls

    def test_fetch_release_downloads_verifies_and_adds_the_releases_own_pins(self):
        runner, calls = self.fake_gh()
        dest = self.temp / "released"
        requirements = self.temp / "requirements"
        fetched = stage.fetch_release("runtime-v0.0.8-rc.1", "AISE-TUDelft/code4me2-server", "windows-x64", dest,
                                      requirements_dir=requirements, assembler_out=dest / "build_embedded_windows.py",
                                      runner=runner)
        download = calls[0]
        self.assertEqual(download[:4], ["gh", "release", "download", "runtime-v0.0.8-rc.1"])
        self.assertIn("code4me-agent-windows-x64.zip", download)
        self.assertEqual(fetched["server_commit"], "a" * 40)
        self.assertEqual(sorted(path.name for path in requirements.iterdir()),
                         ["released-requirements-runtime-windows.txt", "released-requirements-runtime.lock"])
        self.assertEqual((dest / "build_embedded_windows.py").read_bytes(),
                         b"content of packaging/build_embedded_windows.py")
        self.assertTrue(all(call[-1].endswith("?ref=" + "a" * 40) for call in calls[1:]))
        # Without the extras it only downloads and verifies (the macOS/Linux dispatch path).
        runner, calls = self.fake_gh()
        stage.fetch_release("runtime-v0.0.8-rc.1", "o/r", "windows-x64", self.temp / "plain", runner=runner)
        self.assertEqual(len(calls), 1)

    def test_fetch_release_refuses_a_mismatch_a_bad_commit_or_bad_inputs(self):
        runner, _ = self.fake_gh(archive_bytes=b"tampered")
        with self.assertRaises(SystemExit):
            stage.fetch_release("runtime-v0.0.8-rc.1", "o/r", "windows-x64", self.temp / "a", runner=runner)
        runner, calls = self.fake_gh(commit="main; id")
        with self.assertRaises(SystemExit):
            stage.fetch_release("runtime-v0.0.8-rc.1", "o/r", "windows-x64", self.temp / "b",
                                requirements_dir=self.temp / "req", runner=runner)
        self.assertEqual(len(calls), 1)  # nothing fetched at an unvalidated ref
        runner, calls = self.fake_gh()
        for tag, repo, platform in (("runtime-v0.0.8;id", "o/r", "windows-x64"), ("runtime-v0.0.8", "o r", "windows-x64"),
                                    ("runtime-v0.0.8", "o/r", "windows-arm64")):
            with self.subTest(tag=tag, repo=repo, platform=platform), self.assertRaises(SystemExit):
                stage.fetch_release(tag, repo, platform, self.temp / "c", runner=runner)
        self.assertEqual(calls, [])
        failing = lambda command, **_: subprocess.CompletedProcess(command, 1, b"", b"release not found")  # noqa: E731
        with self.assertRaises(SystemExit):
            stage.fetch_release("runtime-v0.0.8", "o/r", "windows-x64", self.temp / "d", runner=failing)

    def test_zip_slip_is_refused(self):
        evil = self.temp / "evil.zip"
        with zipfile.ZipFile(evil, "w") as bundle:
            bundle.writestr("../escape.txt", b"x")
        with self.assertRaises(SystemExit):
            stage.safe_extract(evil, self.temp / "out")
        self.assertFalse((self.temp / "escape.txt").exists())


if __name__ == "__main__":
    unittest.main()
