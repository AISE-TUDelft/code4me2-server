"""Chain test: the plugin launch contracts mirrored in e2e/chain/launch.py."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import launch  # noqa: E402

WINDOWS_LAUNCH = ["-I", "-B", "-X", "utf8", "-m", "code4me2_agent"]
PROXY_LAUNCH = ["-I", "-B", "-X", "utf8", "-m", "telemetry_acp_proxy"]


def _write(path: Path, content: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    return path


def _descriptor(directory: Path, document) -> None:
    _write(directory / launch.LAUNCH_DESCRIPTOR, json.dumps(document))


def _file_spec(root: Path, relative: str, executable: bool = False) -> dict:
    data = (root / relative).read_bytes()
    return {"path": relative, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "executable": executable}


def _staged_proxy(root: Path, *, platform_id: str = "windows-x64", self_contained: bool = True) -> dict:
    """A staged root like stageResearchProxy writes for a prebuilt embedded bundle."""
    prefix = f"platforms/{platform_id}/"
    executable = prefix + launch.proxy_executable_name(platform_id.split("-")[0])
    _write(root / executable, b"MZ fake launcher")
    _write(root / prefix / "python313._pth", "python313.zip\n.\nlib\nimport site\n")
    _write(root / prefix / "lib" / "telemetry_acp_proxy" / "__main__.pyc", b"\x00pyc")
    _write(root / prefix / launch.LAUNCH_DESCRIPTOR, json.dumps({"schema_version": 1, "args": PROXY_LAUNCH}))
    files = [_file_spec(root, path.relative_to(root).as_posix(), path.relative_to(root).as_posix() == executable)
             for path in sorted((root / prefix).rglob("*")) if path.is_file()]
    os_name, arch = platform_id.split("-")
    manifest = {"schema_version": "1", "platforms": [{
        "os": os_name, "arch": arch, "self_contained": self_contained,
        "entrypoint": [executable, *PROXY_LAUNCH], "files": files,
    }]}
    _write(root / launch.PROXY_MANIFEST, json.dumps(manifest))
    return manifest


class LaunchDescriptorTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.exe = _write(self.root / "code4me2-agent.exe", b"MZ")

    def test_absent_descriptor_means_no_arguments(self):
        self.assertEqual(launch.read_launch_args(self.exe), [])

    def test_valid_descriptor(self):
        _descriptor(self.root, {"schema_version": 1, "args": WINDOWS_LAUNCH})
        self.assertEqual(launch.read_launch_args(self.exe), WINDOWS_LAUNCH)

    def test_invalid_descriptors_are_refused_like_the_plugin(self):
        cases = [
            {"schema_version": "1", "args": ["-I"]},
            {"schema_version": True, "args": ["-I"]},
            {"schema_version": 2, "args": ["-I"]},
            {"schema_version": 1, "args": []},
            {"schema_version": 1, "args": ["-I"] * 17},
            {"schema_version": 1, "args": [""]},
            {"schema_version": 1, "args": [1]},
            {"schema_version": 1, "args": ["a\0b"]},
            {"schema_version": 1},
            ["-I"],
        ]
        for document in cases:
            with self.subTest(document=document):
                _descriptor(self.root, document)
                with self.assertRaises(launch.ChainSetupError):
                    launch.read_launch_args(self.exe)
        _write(self.root / launch.LAUNCH_DESCRIPTOR, "{not json")
        with self.assertRaises(launch.ChainSetupError):
            launch.read_launch_args(self.exe)


class AgentLaunchTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))

    def test_posix_pyinstaller_runtime(self):
        exe = _write(self.root / "code4me2-agent", b"\x7fELF")
        agent = launch.agent_launch(self.root, os_name="linux")
        self.assertEqual(agent.argv, [str(exe), "--managed"])
        self.assertEqual(agent.digest, hashlib.sha256(b"\x7fELF").hexdigest())

    def test_windows_embedded_runtime_uses_the_descriptor(self):
        exe = _write(self.root / "code4me2-agent.exe", b"MZ python")
        _descriptor(self.root, {"schema_version": 1, "args": WINDOWS_LAUNCH})
        agent = launch.agent_launch(self.root, os_name="windows")
        # PackagedAgentInstaller.kt: [exe] + launchArgs + "--managed".
        self.assertEqual(agent.argv, [str(exe), *WINDOWS_LAUNCH, "--managed"])
        self.assertEqual(agent.digest, hashlib.sha256(b"MZ python").hexdigest())

    def test_missing_executable(self):
        with self.assertRaises(launch.ChainSetupError):
            launch.agent_launch(self.root, os_name="windows")


class ProxyResolutionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))

    def test_list_entrypoint_becomes_argv(self):
        _staged_proxy(self.root)
        proxy = launch.resolve_proxy_root(self.root, "windows", "x64")
        executable = self.root / "platforms" / "windows-x64" / "telemetry-acp-proxy.exe"
        self.assertEqual(proxy.argv, [str(executable), *PROXY_LAUNCH])
        self.assertEqual(proxy.digest, hashlib.sha256(b"MZ fake launcher").hexdigest())
        self.assertEqual(proxy.platform_id, "windows-x64")
        self.assertEqual(proxy.verified_files, 4)
        self.assertEqual(proxy.undeclared_files, [])

    def test_windows_on_arm_falls_back_to_x64(self):
        _staged_proxy(self.root)
        self.assertEqual(launch.resolve_proxy_root(self.root, "windows", "aarch64").platform_id, "windows-x64")
        with self.assertRaises(launch.ChainSetupError):
            launch.resolve_proxy_root(self.root, "linux", "x64")

    def test_tampering_is_refused(self):
        def tamper(mutate):
            _staged_proxy(self.root)
            manifest = json.loads((self.root / launch.PROXY_MANIFEST).read_text())
            mutate(manifest["platforms"][0])
            (self.root / launch.PROXY_MANIFEST).write_text(json.dumps(manifest))

        mutations = {
            "digest": lambda p: p["files"][0].update(sha256="0" * 64),
            "size": lambda p: p["files"][0].update(size=p["files"][0]["size"] + 1),
            "escape": lambda p: p["files"][0].update(path="../outside"),
            "absolute": lambda p: p["files"][0].update(path="/etc/passwd"),
            "uppercase digest": lambda p: p["files"][0].update(sha256=p["files"][0]["sha256"].upper()),
            "undeclared entrypoint": lambda p: p.update(entrypoint=["platforms/windows-x64/other.exe"]),
            "empty entrypoint": lambda p: p.update(entrypoint=[""]),
            "source bundle": lambda p: p.update(self_contained=False),
            "missing file": lambda p: p["files"].append({"path": "platforms/windows-x64/gone.pyd", "sha256": "0" * 64, "size": 1}),
        }
        for name, mutate in mutations.items():
            with self.subTest(name):
                tamper(mutate)
                with self.assertRaises(launch.ChainSetupError):
                    launch.resolve_proxy_root(self.root, "windows", "x64")

    def test_wrong_schema_and_unreadable_manifest(self):
        _write(self.root / launch.PROXY_MANIFEST, json.dumps({"schema_version": "2", "platforms": []}))
        with self.assertRaises(launch.ChainSetupError):
            launch.resolve_proxy_root(self.root, "windows", "x64")
        _write(self.root / launch.PROXY_MANIFEST, "nope")
        with self.assertRaises(launch.ChainSetupError):
            launch.resolve_proxy_root(self.root, "windows", "x64")

    def test_undeclared_files_are_reported(self):
        _staged_proxy(self.root)
        _write(self.root / "platforms" / "windows-x64" / "telemetry-acp-proxy._pth", "planted")
        proxy = launch.resolve_proxy_root(self.root, "windows", "x64")
        self.assertEqual(proxy.undeclared_files, ["platforms/windows-x64/telemetry-acp-proxy._pth"])

    def test_bare_platform_directory(self):
        directory = self.root / "windows-x64"
        exe = _write(directory / "telemetry-acp-proxy.exe", b"MZ")
        _descriptor(directory, {"schema_version": 1, "args": PROXY_LAUNCH})
        proxy = launch.resolve_proxy_platform_dir(directory, "windows")
        self.assertEqual(proxy.argv, [str(exe), *PROXY_LAUNCH])
        posix = self.root / "macos-aarch64"
        single = _write(posix / "telemetry-acp-proxy", b"\xcf\xfa\xed\xfe")
        self.assertEqual(launch.resolve_proxy_platform_dir(posix, "macos").argv, [str(single)])
        with self.assertRaises(launch.ChainSetupError):
            launch.resolve_proxy_platform_dir(self.root / "missing", "linux")


class HostPlatformTest(unittest.TestCase):
    def test_arch_vocabulary(self):
        for machine, expected in (("arm64", "aarch64"), ("aarch64", "aarch64"), ("AMD64", "x64"), ("x86_64", "x64")):
            with self.subTest(machine=machine), patch.object(launch.platform, "machine", return_value=machine), \
                    patch.object(launch, "host_os", return_value="linux"):
                self.assertEqual(launch.host_arch(), expected)

    def test_windows_reports_the_native_machine_under_emulation(self):
        environment = {"PROCESSOR_ARCHITECTURE": "AMD64", "PROCESSOR_ARCHITEW6432": "ARM64"}
        with patch.object(launch, "host_os", return_value="windows"), \
                patch.object(launch.platform, "machine", return_value="AMD64"), \
                patch.dict(os.environ, environment):
            self.assertEqual(launch.host_arch(), "aarch64")
        self.assertEqual(launch.proxy_platform_candidates("windows", "aarch64"), ["windows-aarch64", "windows-x64"])
        self.assertEqual(launch.proxy_platform_candidates("macos", "aarch64"), ["macos-aarch64"])


class ProxyEntryTest(unittest.TestCase):
    def test_argument_order_matches_acp_host_registration(self):
        temp = Path(tempfile.gettempdir())
        inputs = launch.EntryInputs(
            agent_argv=["C:/rt/code4me2-agent.exe", *WINDOWS_LAUNCH, "--managed"],
            agent_digest="ab" * 32,
            spool_endpoint="http://127.0.0.1:5/spool",
            capability_file=temp / "cap",
            capability="secret",
            policy_file=temp / "policy.json",
            policy_digest="cd" * 32,
            status_file=temp / "status.json",
            adapter_id="generic-acp",
            adapter_version="1",
            agent_run_id="run-1",
            agent_env={"Z": "1", "A": "2"},
            inference_credential_file=temp / "cred.json",
            env={"CODE4ME_RESEARCH_PROXY": "ef" * 32},
        )
        argv, env = launch.proxy_entry(["proxy.exe", *PROXY_LAUNCH], inputs)
        absolute = lambda path: os.path.normpath(os.path.abspath(path))  # noqa: E731
        self.assertEqual(argv, [
            "proxy.exe", *PROXY_LAUNCH,
            "--compat-idempotent-initialize",
            "--agent-digest", "ab" * 32,
            "--spool-endpoint", "http://127.0.0.1:5/spool",
            "--capability-file", absolute(temp / "cap"),
            "--telemetry-policy", absolute(temp / "policy.json"),
            "--telemetry-policy-digest", "cd" * 32,
            "--status-file", absolute(temp / "status.json"),
            "--adapter", "generic-acp",
            "--agent-run-id", "run-1",
            "--agent-env", "A=2",
            "--agent-env", "Z=1",
            "--inference-credential-file", absolute(temp / "cred.json"),
            "--agent-cmd", "C:/rt/code4me2-agent.exe", *WINDOWS_LAUNCH, "--managed",
        ])
        self.assertEqual(env, {
            "CODE4ME_RESEARCH_PROXY": "ef" * 32,
            "CODE4ME_AGENT_ADAPTER_ID": "generic-acp",
            "CODE4ME_AGENT_ADAPTER_VERSION": "1",
            "CODE4ME_RESEARCH_RUN_ID": "run-1",
            "CODE4ME_RESEARCH_STATUS_FILE": absolute(temp / "status.json"),
            "CODE4ME_RESEARCH_INFERENCE_CREDENTIAL_FILE": absolute(temp / "cred.json"),
            "CODE4ME_RESEARCH_CAPABILITY": "secret",
        })

    def test_minimal_entry_and_guards(self):
        argv, env = launch.proxy_entry(["proxy"], launch.EntryInputs(agent_argv=["agent", "--managed"], agent_digest="d"))
        self.assertEqual(argv, ["proxy", "--compat-idempotent-initialize", "--agent-digest", "d",
                                "--agent-cmd", "agent", "--managed"])
        self.assertEqual(env, {})
        with self.assertRaises(launch.ChainSetupError):
            launch.proxy_entry([], launch.EntryInputs(agent_argv=["a"], agent_digest="d"))
        with self.assertRaises(launch.ChainSetupError):
            launch.proxy_entry(["proxy"], launch.EntryInputs(agent_argv=["a"], agent_digest="d",
                                                             spool_endpoint="http://127.0.0.1:1/spool"))


class TelemetryPolicyTest(unittest.TestCase):
    def test_document_pins_its_computed_digest(self):
        document, digest = launch.telemetry_policy_document()
        parsed = json.loads(document)
        self.assertEqual(parsed["policy_digest"], digest)
        self.assertEqual(parsed["allowed_field_classes"], ["BEHAVIORAL", "CODE_METADATA", "SYSTEM"])
        expected = hashlib.sha256(json.dumps({
            "allowed": ["BEHAVIORAL", "CODE_METADATA", "SYSTEM"], "blocked": [], "code_metadata_mode": "hash",
            "consent_active": True, "content_allowed": False,
        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(digest, expected)

    def test_digest_matches_the_server_privacy_model(self):
        sys.path.append(str(E2E.parent / "src"))
        try:
            from research.canonical import canonical_hash
            from research.telemetry.privacy.engine import PrivacyPolicy
        except Exception as error:  # noqa: BLE001 - optional cross-check
            self.skipTest(f"server research package not importable here: {error}")
        document, digest = launch.telemetry_policy_document()
        policy = PrivacyPolicy.model_validate(json.loads(document))  # extra="forbid": field names must match
        recomputed = canonical_hash({
            "allowed": sorted(item.value for item in policy.allowed_field_classes),
            "blocked": sorted(item.value for item in policy.blocked_field_classes),
            "content_allowed": policy.content_allowed,
            "consent_active": policy.consent_active,
            "code_metadata_mode": policy.code_metadata_mode,
        })
        self.assertEqual(recomputed, digest)


if __name__ == "__main__":
    unittest.main()
