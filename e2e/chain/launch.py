"""The plugin's launch contracts, mirrored in the standard library.

Each function names the Kotlin (or Gradle) source it mirrors so a reviewer can
check the two side by side. Nothing here imports the plugin, the proxy or the
server: the chain test must run on a bare interpreter.

* agent argv: ``PackagedAgentInstaller.kt`` ``prepare`` and
  ``ManagedRuntimeInstaller.launchArgs``;
* proxy argv: ``ProxyRuntimeResolver.kt`` ``resolveFrom`` / ``verifyBundle``;
* ACP entry: ``AcpHostRegistration.kt`` ``register`` plus the environment
  ``ResearchSessionManager.kt`` passes (``CODE4ME_RESEARCH_PROXY``, the
  enrollment and session ids, ``CODE4ME_BRIDGE_DIR``);
* frozen telemetry policy: ``TelemetryPolicyFile.kt`` and
  ``PrivacyPolicy.computedDigest``.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

LAUNCH_DESCRIPTOR = "code4me-launch.json"
PROXY_MANIFEST = "proxy-manifest.json"
SUPPORTED_MANIFEST_SCHEMA = "1"
MAX_LAUNCH_ARGS = 16

# AcpHostRegistration.kt companion constants.
COMPAT_IDEMPOTENT_INITIALIZE_FLAG = "--compat-idempotent-initialize"
AGENT_CMD_FLAG = "--agent-cmd"
AGENT_DIGEST_FLAG = "--agent-digest"
SPOOL_ENDPOINT_FLAG = "--spool-endpoint"
CAPABILITY_FILE_FLAG = "--capability-file"
TELEMETRY_POLICY_FLAG = "--telemetry-policy"
TELEMETRY_POLICY_DIGEST_FLAG = "--telemetry-policy-digest"
STATUS_FILE_FLAG = "--status-file"
ADAPTER_FLAG = "--adapter"
AGENT_RUN_ID_FLAG = "--agent-run-id"
AGENT_ENV_FLAG = "--agent-env"
INFERENCE_CREDENTIAL_FILE_FLAG = "--inference-credential-file"

CAPABILITY_ENV_VAR = "CODE4ME_RESEARCH_CAPABILITY"
ADAPTER_ID_ENV_VAR = "CODE4ME_AGENT_ADAPTER_ID"
ADAPTER_VERSION_ENV_VAR = "CODE4ME_AGENT_ADAPTER_VERSION"
RUN_ID_ENV_VAR = "CODE4ME_RESEARCH_RUN_ID"
STATUS_FILE_ENV_VAR = "CODE4ME_RESEARCH_STATUS_FILE"
INFERENCE_CREDENTIAL_FILE_ENV_VAR = "CODE4ME_RESEARCH_INFERENCE_CREDENTIAL_FILE"
PROXY_DIGEST_ENV_VAR = "CODE4ME_RESEARCH_PROXY"
ENROLLMENT_ENV_VAR = "CODE4ME_RESEARCH_ENROLLMENT_ID"
SESSION_ENV_VAR = "CODE4ME_RESEARCH_SESSION_ID"
BRIDGE_DIR_ENV_VAR = "CODE4ME_BRIDGE_DIR"

_SHA256 = re.compile(r"[0-9a-f]{64}")


class ChainSetupError(RuntimeError):
    """An input tree does not satisfy the contract the plugin enforces."""


def host_os() -> str:
    """``HostPlatform.os()`` vocabulary: windows, macos or linux."""
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


def host_arch() -> str:
    """``HostPlatform.arch()`` vocabulary: aarch64 or x64.

    On Windows ``platform.machine()`` reports the interpreter's view; an x64
    interpreter under Arm emulation still says AMD64, so the native machine
    from ``PROCESSOR_ARCHITEW6432``/``PROCESSOR_ARCHITECTURE`` wins there.
    """
    machine = platform.machine()
    if host_os() == "windows":
        machine = os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or machine
    machine = machine.lower()
    if machine in ("aarch64", "arm64"):
        return "aarch64"
    if machine in ("amd64", "x86_64", "x64"):
        return "x64"
    return machine


def proxy_platform_candidates(os_name: str, arch: str) -> List[str]:
    """The manifest platforms a host may run, in preference order.

    Decision D5: Windows on Arm runs the ``windows-x64`` runtime and proxy under
    emulation, so it falls back to that entry when no native one exists.
    """
    candidates = [f"{os_name}-{arch}"]
    if os_name == "windows" and arch == "aarch64":
        candidates.append("windows-x64")
    return candidates


def agent_executable_name(os_name: str) -> str:
    return "code4me2-agent.exe" if os_name == "windows" else "code4me2-agent"


def proxy_executable_name(os_name: str) -> str:
    """``proxyExecutableName`` in build.gradle.kts."""
    return "telemetry-acp-proxy.exe" if os_name == "windows" else "telemetry-acp-proxy"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_launch_args(executable: Path) -> List[str]:
    """The arguments ``code4me-launch.json`` beside ``executable`` declares.

    Mirrors ``ManagedRuntimeInstaller.launchArgs`` and Gradle's prebuilt-bundle
    check: absent file means no arguments; a present file must be
    ``{"schema_version": 1, "args": [1..16 non-empty strings]}``.
    """
    descriptor = executable.parent / LAUNCH_DESCRIPTOR
    if not descriptor.is_file():
        return []
    try:
        document = json.loads(descriptor.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ChainSetupError(f"{descriptor} is not readable JSON: {error}") from error
    args = document.get("args") if isinstance(document, dict) else None
    version = document.get("schema_version") if isinstance(document, dict) else None
    if (
        type(version) is not int
        or version != 1
        or not isinstance(args, list)
        or not 0 < len(args) <= MAX_LAUNCH_ARGS
        or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in args)
    ):
        raise ChainSetupError(
            f"{descriptor} must declare schema_version 1 and 1-{MAX_LAUNCH_ARGS} non-empty string args"
        )
    return list(args)


@dataclass(frozen=True)
class AgentLaunch:
    executable: Path
    argv: List[str]
    digest: str
    launch_args: List[str]


def agent_launch(runtime_root: Path, os_name: Optional[str] = None) -> AgentLaunch:
    """``[exe] + descriptor args + ["--managed"]`` and the exe's own SHA-256.

    Mirrors ``ProductionPackagedAgentInstaller.prepare``: the digest the proxy
    pins (``--agent-digest``) is the executable's own SHA-256.
    """
    os_name = os_name or host_os()
    executable = Path(os.path.abspath(runtime_root)) / agent_executable_name(os_name)
    if not executable.is_file():
        raise ChainSetupError(f"the runtime root has no {executable.name}: {runtime_root}")
    launch_args = read_launch_args(executable)
    return AgentLaunch(
        executable=executable,
        argv=[str(executable), *launch_args, "--managed"],
        digest=sha256_file(executable),
        launch_args=launch_args,
    )


@dataclass(frozen=True)
class ProxyLaunch:
    root: Path
    argv: List[str]
    digest: str
    platform_id: str
    source: str
    verified_files: int = 0
    undeclared_files: List[str] = field(default_factory=list)


def _contained(root: Path, relative: str) -> Optional[Path]:
    """``containedPath``: a relative, '..'-free path that stays inside ``root``."""
    pure = PurePosixPath(relative)
    if not relative or pure.is_absolute() or ".." in pure.parts or "\\" in relative or ":" in relative:
        return None
    candidate = root.joinpath(*pure.parts)
    try:
        resolved_root = root.resolve()
        resolved = candidate.resolve()
    except OSError:
        return None
    if resolved != resolved_root and resolved_root not in resolved.parents:
        return None
    return candidate


def resolve_proxy_root(root: Path, os_name: Optional[str] = None, arch: Optional[str] = None) -> ProxyLaunch:
    """Resolve a staged proxy root exactly as ``PackagedProxyRuntimeResolver`` does.

    Every declared file must exist inside the root with its declared size and
    SHA-256; the entrypoint's first element must be a declared file, and the
    argv is ``[root/entrypoint[0]] + entrypoint[1:]``. A bundle that is not
    self-contained is refused (the chain never runs a development proxy).
    """
    os_name = os_name or host_os()
    arch = arch or host_arch()
    root = Path(os.path.abspath(root))
    manifest_path = root / PROXY_MANIFEST
    try:
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ChainSetupError(f"{manifest_path} is not readable JSON: {error}") from error
    if not isinstance(document, dict) or document.get("schema_version") != SUPPORTED_MANIFEST_SCHEMA:
        raise ChainSetupError("unsupported proxy manifest schema_version")
    platforms = document.get("platforms")
    if not isinstance(platforms, list) or not platforms:
        raise ChainSetupError("proxy manifest declares no platforms")
    entries = {}
    for index, item in enumerate(platforms):
        if not isinstance(item, dict):
            raise ChainSetupError(f"platforms[{index}] must be an object")
        entries.setdefault(f"{item.get('os')}-{item.get('arch')}", item)
    candidates = proxy_platform_candidates(os_name, arch)
    platform_id = next((candidate for candidate in candidates if candidate in entries), None)
    if platform_id is None:
        raise ChainSetupError(f"the proxy manifest does not support {candidates[0]} (has {sorted(entries)})")
    entry = entries[platform_id]
    raw_entrypoint = entry.get("entrypoint")
    if not isinstance(raw_entrypoint, list) or not all(isinstance(item, str) for item in raw_entrypoint):
        raise ChainSetupError("entrypoint must be an array of strings")
    entrypoint = [item for item in raw_entrypoint if item]
    if not entrypoint:
        raise ChainSetupError(f"platform '{platform_id}' declares no entrypoint")
    files = entry.get("files")
    if not isinstance(files, list) or not files:
        raise ChainSetupError("files must be a non-empty array")
    declared = set()
    for index, spec in enumerate(files):
        if not isinstance(spec, dict) or not isinstance(spec.get("path"), str) or not isinstance(spec.get("sha256"), str):
            raise ChainSetupError(f"files[{index}] needs path and sha256")
        size = spec.get("size")
        if isinstance(size, bool) or not isinstance(size, int):
            raise ChainSetupError(f"files[{index}].size is required")
        path = _contained(root, spec["path"])
        if path is None:
            raise ChainSetupError(f"declared path escapes the runtime root: {spec['path']}")
        if not path.is_file():
            raise ChainSetupError(f"declared file is missing: {spec['path']}")
        if not _SHA256.fullmatch(spec["sha256"]):
            raise ChainSetupError(f"declared sha256 is not 64 lowercase hex: {spec['path']}")
        if size < 0 or path.stat().st_size != size:
            raise ChainSetupError(f"declared size does not match: {spec['path']}")
        if sha256_file(path) != spec["sha256"]:
            raise ChainSetupError(f"declared sha256 does not match: {spec['path']}")
        declared.add(spec["path"])
    if entry.get("self_contained") is not True:
        raise ChainSetupError(f"the proxy for '{platform_id}' is a development source bundle, not self-contained")
    executable_spec = next((spec for spec in files if spec["path"] == entrypoint[0]), None)
    if executable_spec is None:
        raise ChainSetupError(f"entrypoint '{entrypoint[0]}' is not declared in files")
    executable = _contained(root, entrypoint[0])
    assert executable is not None  # verified above
    undeclared = sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.relative_to(root).as_posix() not in declared | {PROXY_MANIFEST}
    )
    return ProxyLaunch(
        root=root,
        argv=[str(executable), *entrypoint[1:]],
        digest=executable_spec["sha256"],
        platform_id=platform_id,
        source="manifest",
        verified_files=len(declared),
        undeclared_files=undeclared,
    )


def resolve_proxy_platform_dir(directory: Path, os_name: Optional[str] = None) -> ProxyLaunch:
    """A bare ``platforms/<id>`` bundle: its executable plus its own descriptor.

    Mirrors what ``stageResearchProxy`` writes for a prebuilt bundle:
    ``entrypoint = [<exe>] + code4me-launch.json args``.
    """
    os_name = os_name or host_os()
    directory = Path(os.path.abspath(directory))
    executable = directory / proxy_executable_name(os_name)
    if not executable.is_file():
        raise ChainSetupError(f"the proxy bundle has no {executable.name}: {directory}")
    return ProxyLaunch(
        root=directory,
        argv=[str(executable), *read_launch_args(executable)],
        digest=sha256_file(executable),
        platform_id=directory.name,
        source="platform-dir",
    )


@dataclass
class EntryInputs:
    """What ``ResearchSessionManager`` hands ``AcpHostRegistration.register``."""

    agent_argv: Sequence[str]
    agent_digest: Optional[str]
    spool_endpoint: Optional[str] = None
    capability_file: Optional[Path] = None
    capability: Optional[str] = None
    policy_file: Optional[Path] = None
    policy_digest: Optional[str] = None
    status_file: Optional[Path] = None
    adapter_id: Optional[str] = None
    adapter_version: Optional[str] = None
    agent_run_id: Optional[str] = None
    agent_env: Mapping[str, str] = field(default_factory=dict)
    inference_credential_file: Optional[Path] = None
    env: Mapping[str, str] = field(default_factory=dict)


def _absolute(path: Path) -> str:
    """``toAbsolutePath().normalize()``."""
    return os.path.normpath(os.path.abspath(path))


def proxy_entry(proxy_argv: Sequence[str], inputs: EntryInputs) -> Tuple[List[str], Dict[str, str]]:
    """The ACP entry ``(command + args, env)`` exactly as ``register`` writes it.

    Order: the proxy launch arguments, ``--compat-idempotent-initialize``,
    ``--agent-digest``, spool + capability file, policy + digest, status file,
    adapter, run id, sorted ``--agent-env`` pairs, inference credential file,
    and ``--agent-cmd`` with the agent argv last (argparse REMAINDER).
    """
    if not proxy_argv:
        raise ChainSetupError("resolved proxy argv must not be empty")
    if inputs.spool_endpoint is not None and inputs.capability_file is None:
        raise ChainSetupError("a spool endpoint requires a one-time capability file")
    capability = inputs.capability if inputs.spool_endpoint is not None and inputs.capability_file is not None else None
    env: Dict[str, str] = dict(inputs.env)
    if inputs.adapter_id:
        env[ADAPTER_ID_ENV_VAR] = inputs.adapter_id
    if inputs.adapter_version:
        env[ADAPTER_VERSION_ENV_VAR] = inputs.adapter_version
    if inputs.agent_run_id:
        env[RUN_ID_ENV_VAR] = inputs.agent_run_id
    if inputs.status_file is not None:
        env[STATUS_FILE_ENV_VAR] = _absolute(inputs.status_file)
    if inputs.inference_credential_file is not None:
        env[INFERENCE_CREDENTIAL_FILE_ENV_VAR] = _absolute(inputs.inference_credential_file)
    if capability is not None:
        env[CAPABILITY_ENV_VAR] = capability

    args: List[str] = list(proxy_argv[1:])
    args.append(COMPAT_IDEMPOTENT_INITIALIZE_FLAG)
    if inputs.agent_digest is not None:
        args += [AGENT_DIGEST_FLAG, inputs.agent_digest]
    if inputs.spool_endpoint is not None and capability is not None and inputs.capability_file is not None:
        args += [SPOOL_ENDPOINT_FLAG, inputs.spool_endpoint, CAPABILITY_FILE_FLAG, _absolute(inputs.capability_file)]
    if inputs.policy_file is not None:
        args += [TELEMETRY_POLICY_FLAG, _absolute(inputs.policy_file)]
        if inputs.policy_digest:
            args += [TELEMETRY_POLICY_DIGEST_FLAG, inputs.policy_digest]
    if inputs.status_file is not None:
        args += [STATUS_FILE_FLAG, _absolute(inputs.status_file)]
    if inputs.adapter_id:
        args += [ADAPTER_FLAG, inputs.adapter_id]
    if inputs.agent_run_id:
        args += [AGENT_RUN_ID_FLAG, inputs.agent_run_id]
    for key in sorted(inputs.agent_env):
        args += [AGENT_ENV_FLAG, f"{key}={inputs.agent_env[key]}"]
    if inputs.inference_credential_file is not None:
        args += [INFERENCE_CREDENTIAL_FILE_FLAG, _absolute(inputs.inference_credential_file)]
    if inputs.agent_argv:
        args += [AGENT_CMD_FLAG, *inputs.agent_argv]
    return [proxy_argv[0], *args], env


def canonical_json(value: object) -> str:
    """``research.canonical.canonical_json``: sorted keys, compact, UTF-8."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def telemetry_policy_document(
    *,
    allowed: Sequence[str] = ("SYSTEM", "BEHAVIORAL", "CODE_METADATA"),
    blocked: Sequence[str] = (),
    content_allowed: bool = False,
    consent_active: bool = True,
    code_metadata_mode: str = "hash",
) -> Tuple[str, str]:
    """The frozen policy file and its digest (``telemetryPolicyJson``).

    The digest is the proxy's ``computed_policy_digest``: SHA-256 of the
    canonical JSON of the five resolved fields.
    """
    allowed_sorted = sorted(allowed)
    blocked_sorted = sorted(blocked)
    digest = hashlib.sha256(
        canonical_json(
            {
                "allowed": allowed_sorted,
                "blocked": blocked_sorted,
                "content_allowed": content_allowed,
                "consent_active": consent_active,
                "code_metadata_mode": code_metadata_mode,
            }
        ).encode("utf-8")
    ).hexdigest()
    document = canonical_json(
        {
            "allowed_field_classes": allowed_sorted,
            "blocked_field_classes": blocked_sorted,
            "content_allowed": content_allowed,
            "consent_active": consent_active,
            "code_metadata_mode": code_metadata_mode,
            "policy_digest": digest,
        }
    )
    return document, digest
