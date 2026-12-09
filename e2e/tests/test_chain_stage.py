"""Chain test: staging CI inputs at the plugin's install locations (e2e/chain/stage.py)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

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

    def test_asset_verification(self):
        self.assertEqual(stage.verify_asset(self.manifest, self.archive)["sha256"], self.digest)
        self.archive.write_bytes(self.archive.read_bytes() + b"x")
        with self.assertRaises(SystemExit):
            stage.verify_asset(self.manifest, self.archive)
        other = self.temp / "other.zip"
        other.write_bytes(b"")
        with self.assertRaises(SystemExit):
            stage.verify_asset(self.manifest, other)

    def test_zip_slip_is_refused(self):
        evil = self.temp / "evil.zip"
        with zipfile.ZipFile(evil, "w") as bundle:
            bundle.writestr("../escape.txt", b"x")
        with self.assertRaises(SystemExit):
            stage.safe_extract(evil, self.temp / "out")
        self.assertFalse((self.temp / "escape.txt").exists())


if __name__ == "__main__":
    unittest.main()
