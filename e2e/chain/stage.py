#!/usr/bin/env python3
"""Place CI-built (or released) inputs where the plugin would install them.

Standard library only. Sub-commands:

``verify-asset --manifest <code4me-managed-runtime-release.json> --archive <zip>``
    The archive's SHA-256 and size must equal its entry in the release manifest
    (what a study pins; ``ManagedRuntimeInstaller`` checks the same). This is a
    consistency check against that release's own manifest, not against a pin
    stored elsewhere.

``plan --tag-file e2e/chain/released-runtime-tag [--dispatch-tag <tag>]``
    The Windows chain legs as a GitHub matrix (``matrix=<json>``) plus
    ``released_tag`` (written to ``GITHUB_OUTPUT``, else printed). A
    ``runtimeTag`` dispatch tests that published runtime on every leg (nothing
    is built); otherwise the tracked tag file, when it names a tag, adds a
    ``windows-11-arm`` real-SAC leg for that published runtime. Every tag is
    validated (``runtime-v1.2.3`` or ``runtime-v1.2.3-rc.1``) before any use.
    The tag file must exist (empty or only a comment: no released leg).

``fetch-release --tag <tag> --repo <owner/name> --platform <id> --dest <dir>``
    The one code path that tests a published runtime: ``gh release download``
    of ``code4me-agent-<platform>.zip`` and ``code4me-managed-runtime-release.json``,
    then ``verify-asset``. With ``--requirements-dir`` the lock files the
    release was built from (at the manifest's ``server_commit``) are added as
    ``released-*`` files for provenance, and ``--assembler-out`` receives that
    commit's ``build_embedded_windows.py`` (its embeddable pin). ``--github-env``
    exports ``CHAIN_RUNTIME_ZIP``/``CHAIN_RUNTIME_MANIFEST`` (and
    ``CHAIN_RELEASED_ASSEMBLER``).

``stage --runtime-zip <zip> --proxy-root <staged root> --system-dir <IDE system dir>``
    Extracts the runtime to ``<system>/code4me/runtimes/code4me-agent/<version>-<sha12>``
    (``ManagedRuntimeInstaller.ensureInstalled``) and copies the staged proxy root to
    ``<system>/code4me/research-runtime/<manifest digest>`` (``PackagedProxyRuntimeResolver``
    cache; 16 hex characters on Windows). The realistic depth matters on Windows, where
    the DLL/.pyd loader keeps the 260-character limit. With ``--github-env`` the two
    roots are exported as CHAIN_RUNTIME_ROOT and CHAIN_PROXY_ROOT, and the manifest's
    ``runtime_version`` as CHAIN_RUNTIME_VERSION (``controls.py prepare --expected-version``).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

RUNTIME_ID = "code4me-agent"
PROXY_MANIFEST = "proxy-manifest.json"
#: ``ProxyRuntimeResolver.WINDOWS_CACHE_NAME_LENGTH`` (plugin work package W-B).
WINDOWS_CACHE_NAME_LENGTH = 16
RELEASE_MANIFEST = "code4me-managed-runtime-release.json"
#: The same rule as the workflow's ``runtimeTag`` input check.
TAG_PATTERN = re.compile(r"runtime-v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?")
REPO_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
PLATFORMS = ("windows-x64", "macos-arm64", "macos-x64", "linux-x64")
#: The runtime build's pins: provenance must judge a released runtime by the locks it was built from.
RUNTIME_REQUIREMENTS = ("packaging/requirements-runtime.lock", "packaging/requirements-runtime-windows.txt")
ASSEMBLER = "packaging/build_embedded_windows.py"

#: The Windows chain legs (decision D1/D5: the x64 runtime and proxy, emulated on Arm).
BASE_LEGS = (
    {"key": "custom", "variant": "windows-x64-custom", "os": "windows-2025", "mode": "custom"},
    {"key": "sac", "variant": "windows-arm64-sac", "os": "windows-11-arm", "mode": "sac"},
)
RELEASED_LEG = {"key": "released", "variant": "windows-arm64-sac-released", "os": "windows-11-arm", "mode": "sac"}

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]


def validate_tag(tag: str) -> str:
    """``tag`` when it is a runtime release tag, else SystemExit (never pass it to a command first)."""
    if not isinstance(tag, str) or not TAG_PATTERN.fullmatch(tag):
        raise SystemExit(f"not a runtime release tag (runtime-v1.2.3 or runtime-v1.2.3-rc.1): {tag!r}")
    return tag


def read_released_tag(path: Path) -> str:
    """The tag the tracked file names, or '' (missing file, empty, or only comments: skip the leg)."""
    if not path.is_file():
        return ""
    values = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        value = line.split("#", 1)[0].strip()
        if value:
            values.append(value)
    if not values:
        return ""
    if len(values) > 1:
        raise SystemExit(f"{path.name} must name at most one tag, found {values!r}")
    return validate_tag(values[0])


def plan(file_tag: str, dispatch_tag: str = "") -> Dict[str, Any]:
    """The chain-windows matrix and the released tag it tests ('' when none)."""
    if dispatch_tag:
        validate_tag(dispatch_tag)
        legs = [{**leg, "runtime_tag": dispatch_tag} for leg in BASE_LEGS]
        return {"matrix": {"include": legs}, "released_tag": dispatch_tag}
    legs = [{**leg, "runtime_tag": ""} for leg in BASE_LEGS]
    if file_tag:
        validate_tag(file_tag)
        legs.append({**RELEASED_LEG, "runtime_tag": file_tag})
    return {"matrix": {"include": legs}, "released_tag": file_tag}


def run_gh(arguments: Sequence[str], runner: Runner = subprocess.run) -> bytes:
    """``gh <arguments>`` as an argument list (no shell); its stdout, or SystemExit."""
    command = ["gh", *arguments]
    result = runner(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", errors="replace").strip()[-400:]
        raise SystemExit(f"{' '.join(command[:3])} ... failed (exit {result.returncode}): {detail}")
    return result.stdout or b""


def fetch_release(tag: str, repo: str, platform: str, dest: Path, *, requirements_dir: Optional[Path] = None,
                  assembler_out: Optional[Path] = None, runner: Runner = subprocess.run) -> Dict[str, Any]:
    """Download a published runtime with gh, verify it, and fetch the pins it was built from."""
    validate_tag(tag)
    if not REPO_PATTERN.fullmatch(repo or ""):
        raise SystemExit(f"not an owner/name repository: {repo!r}")
    if platform not in PLATFORMS:
        raise SystemExit(f"unknown platform {platform!r} (one of {', '.join(PLATFORMS)})")
    archive_name = f"code4me-agent-{platform}.zip"
    dest.mkdir(parents=True, exist_ok=True)
    run_gh(["release", "download", tag, "--repo", repo, "--dir", str(dest), "--clobber",
            "--pattern", archive_name, "--pattern", RELEASE_MANIFEST], runner)
    manifest, archive = dest / RELEASE_MANIFEST, dest / archive_name
    if not manifest.is_file() or not archive.is_file():
        raise SystemExit(f"{tag} has no {archive_name} and {RELEASE_MANIFEST}")
    entry = verify_asset(manifest, archive)
    result: Dict[str, Any] = {"tag": tag, "archive": str(archive), "manifest": str(manifest), "entry": entry,
                              "fetched": []}
    if requirements_dir is None and assembler_out is None:
        return result
    commit = json.loads(manifest.read_text(encoding="utf-8")).get("server_commit")
    if not isinstance(commit, str) or not COMMIT_PATTERN.fullmatch(commit):
        raise SystemExit(f"{RELEASE_MANIFEST} of {tag} names no server_commit (40 lowercase hex): {commit!r}")
    result["server_commit"] = commit
    wanted = []
    if requirements_dir is not None:
        requirements_dir.mkdir(parents=True, exist_ok=True)
        wanted += [(source, requirements_dir / f"released-{Path(source).name}") for source in RUNTIME_REQUIREMENTS]
    if assembler_out is not None:
        wanted.append((ASSEMBLER, assembler_out))
    for source, target in wanted:
        content = run_gh(["api", "-H", "Accept: application/vnd.github.raw",
                          f"repos/{repo}/contents/{source}?ref={commit}"], runner)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        result["fetched"].append({"source": f"{source}@{commit}", "path": str(target),
                                  "sha256": hashlib.sha256(content).hexdigest()})
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_asset(manifest: Path, archive: Path) -> Dict[str, object]:
    document = json.loads(manifest.read_text(encoding="utf-8"))
    artifacts = document.get("artifacts") if isinstance(document, dict) else None
    entry = next((item for item in artifacts or [] if isinstance(item, dict) and item.get("archive") == archive.name), None)
    if entry is None:
        raise SystemExit(f"{archive.name} is not declared in {manifest.name}")
    actual = sha256_file(archive)
    if str(entry.get("sha256", "")).lower() != actual:
        raise SystemExit(f"{archive.name}: sha256 {actual} does not match the manifest's {entry.get('sha256')}")
    if entry.get("size") != archive.stat().st_size:
        raise SystemExit(f"{archive.name}: size {archive.stat().st_size} does not match the manifest's {entry.get('size')}")
    return entry


def safe_extract(archive: Path, destination: Path) -> List[str]:
    """Extract with zip-slip protection, restoring POSIX modes the archive records."""
    names: List[str] = []
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            target = (destination / info.filename).resolve()
            if target != root and root not in target.parents:
                raise SystemExit(f"archive entry escapes the destination: {info.filename}")
            bundle.extract(info, destination)
            mode = (info.external_attr >> 16) & 0o777
            if mode and os.name != "nt" and not info.is_dir():
                os.chmod(target, mode)
            names.append(info.filename)
    return names


def manifest_runtime_version(manifest: Optional[Path]) -> Optional[str]:
    """The manifest's ``runtime_version``: the version a study pins (``participant_release`` makes it
    every artifact's ``version``, which ``PackagedAgentInstaller.validate`` passes to the self-check)."""
    if manifest is not None and manifest.is_file():
        document = json.loads(manifest.read_text(encoding="utf-8"))
        if isinstance(document, dict) and isinstance(document.get("runtime_version"), str) \
                and document["runtime_version"].strip():
            return document["runtime_version"].strip()
    return None


def runtime_version(archive: Path, manifest: Optional[Path]) -> str:
    return manifest_runtime_version(manifest) or "0.0.0-chain"


def stage(runtime_zip: Path, proxy_root: Path, system_dir: Path, *, manifest: Optional[Path] = None,
          windows: Optional[bool] = None) -> Dict[str, str]:
    """The staged roots, plus ``CHAIN_RUNTIME_VERSION`` (what the Prepare self-check must report)
    when the manifest names one."""
    windows = os.name == "nt" if windows is None else windows
    digest = sha256_file(runtime_zip)
    version = runtime_version(runtime_zip, manifest)
    runtime_root = system_dir / "code4me" / "runtimes" / RUNTIME_ID / f"{version}-{digest[:12]}"
    if runtime_root.exists():
        shutil.rmtree(runtime_root)
    safe_extract(runtime_zip, runtime_root)
    manifest_digest = sha256_file(proxy_root / PROXY_MANIFEST)
    cache_name = manifest_digest[:WINDOWS_CACHE_NAME_LENGTH] if windows else manifest_digest
    staged_proxy = system_dir / "code4me" / "research-runtime" / cache_name
    if staged_proxy.exists():
        shutil.rmtree(staged_proxy)
    shutil.copytree(proxy_root, staged_proxy)
    roots = {"CHAIN_RUNTIME_ROOT": str(runtime_root), "CHAIN_PROXY_ROOT": str(staged_proxy)}
    declared = manifest_runtime_version(manifest)
    if declared:
        roots["CHAIN_RUNTIME_VERSION"] = declared
    return roots


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="stage.py", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("verify-asset")
    verify.add_argument("--manifest", type=Path, required=True)
    verify.add_argument("--archive", type=Path, required=True)
    staging = commands.add_parser("stage")
    staging.add_argument("--runtime-zip", type=Path, required=True)
    staging.add_argument("--runtime-manifest", type=Path, help="native-<platform>.json or the release manifest (version)")
    staging.add_argument("--proxy-root", type=Path, required=True)
    staging.add_argument("--system-dir", type=Path, required=True)
    staging.add_argument("--github-env", action="store_true", help="append the roots to $GITHUB_ENV")
    planning = commands.add_parser("plan")
    planning.add_argument("--tag-file", type=Path, required=True, help="the tracked e2e/chain/released-runtime-tag")
    planning.add_argument("--dispatch-tag", default="", help="the workflow_dispatch runtimeTag input (wins)")
    fetching = commands.add_parser("fetch-release")
    fetching.add_argument("--tag", required=True)
    fetching.add_argument("--repo", required=True, help="owner/name of the repository holding the release")
    fetching.add_argument("--platform", required=True, choices=PLATFORMS)
    fetching.add_argument("--dest", type=Path, required=True)
    fetching.add_argument("--requirements-dir", type=Path, help="add the release's own lock files (released-*)")
    fetching.add_argument("--assembler-out", type=Path, help="the release commit's build_embedded_windows.py")
    fetching.add_argument("--github-env", action="store_true",
                          help="export CHAIN_RUNTIME_ZIP, CHAIN_RUNTIME_MANIFEST (and CHAIN_RELEASED_ASSEMBLER)")
    args = parser.parse_args(argv)
    if args.command == "verify-asset":
        entry = verify_asset(args.manifest, args.archive)
        print(f"verified {args.archive.name}: sha256 {entry['sha256']} size {entry['size']}")
        return 0
    if args.command == "plan":
        if not args.tag_file.is_file():
            # The file is tracked: a missing one is a broken checkout or a forgotten `git add`,
            # never a silent "no released leg".
            raise SystemExit(f"{args.tag_file} is missing (it is tracked; empty or only a comment skips the leg)")
        planned = plan(read_released_tag(args.tag_file), args.dispatch_tag.strip())
        lines = {"matrix": json.dumps(planned["matrix"], separators=(",", ":")), "released_tag": planned["released_tag"]}
        print(f"released runtime tested: {planned['released_tag'] or '(none)'}; legs: "
              + ", ".join(f"{leg['variant']}[{leg['runtime_tag'] or 'built'}]" for leg in planned["matrix"]["include"]))
        _export("GITHUB_OUTPUT", lines, required=False)
        return 0
    if args.command == "fetch-release":
        fetched = fetch_release(args.tag, args.repo, args.platform, args.dest, requirements_dir=args.requirements_dir,
                                assembler_out=args.assembler_out)
        entry = fetched["entry"]
        print(f"{args.tag}: verified {Path(fetched['archive']).name} against its release manifest: "
              f"sha256 {entry['sha256']} size {entry['size']}")
        for item in fetched["fetched"]:
            print(f"  fetched {item['source']} -> {item['path']} (sha256 {item['sha256']})")
        if args.github_env:
            exported = {"CHAIN_RUNTIME_ZIP": fetched["archive"], "CHAIN_RUNTIME_MANIFEST": fetched["manifest"]}
            if args.assembler_out is not None:
                exported["CHAIN_RELEASED_ASSEMBLER"] = str(args.assembler_out)
            _export("GITHUB_ENV", exported, required=True)
        return 0
    if args.runtime_manifest is not None and not manifest_runtime_version(args.runtime_manifest):
        # The Prepare self-check is judged against it (CHAIN_RUNTIME_VERSION): never stage without one.
        raise SystemExit(f"{args.runtime_manifest} is missing or declares no runtime_version")
    roots = stage(args.runtime_zip, args.proxy_root, args.system_dir, manifest=args.runtime_manifest)
    for key, value in roots.items():
        print(f"{key}={value}")
    if args.github_env:
        _export("GITHUB_ENV", roots, required=True)
    return 0


def _export(variable: str, values: Dict[str, str], *, required: bool) -> None:
    """Append ``key=value`` lines to the GitHub file ``variable`` names (printed when it is unset)."""
    target = os.environ.get(variable)
    if not target:
        if required:
            raise SystemExit(f"--github-env needs {variable}")
        for key, value in values.items():
            print(f"{key}={value}")
        return
    with open(target, "a", encoding="utf-8") as stream:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                raise SystemExit(f"refusing a multi-line value for {key}")
            stream.write(f"{key}={value}\n")


if __name__ == "__main__":
    sys.exit(main())
