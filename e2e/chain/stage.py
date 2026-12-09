#!/usr/bin/env python3
"""Place CI-built (or released) inputs where the plugin would install them.

Standard library only. Two sub-commands:

``verify-asset --manifest <code4me-managed-runtime-release.json> --archive <zip>``
    The archive's SHA-256 and size must equal its entry in the release manifest
    (what a study pins; ``ManagedRuntimeInstaller`` checks the same).

``stage --runtime-zip <zip> --proxy-root <staged root> --system-dir <IDE system dir>``
    Extracts the runtime to ``<system>/code4me/runtimes/code4me-agent/<version>-<sha12>``
    (``ManagedRuntimeInstaller.ensureInstalled``) and copies the staged proxy root to
    ``<system>/code4me/research-runtime/<manifest digest>`` (``PackagedProxyRuntimeResolver``
    cache; 16 hex characters on Windows). The realistic depth matters on Windows, where
    the DLL/.pyd loader keeps the 260-character limit. With ``--github-env`` the two
    roots are exported as CHAIN_RUNTIME_ROOT and CHAIN_PROXY_ROOT.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

RUNTIME_ID = "code4me-agent"
PROXY_MANIFEST = "proxy-manifest.json"
#: ``ProxyRuntimeResolver.WINDOWS_CACHE_NAME_LENGTH`` (plugin work package W-B).
WINDOWS_CACHE_NAME_LENGTH = 16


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


def runtime_version(archive: Path, manifest: Optional[Path]) -> str:
    if manifest is not None and manifest.is_file():
        document = json.loads(manifest.read_text(encoding="utf-8"))
        if isinstance(document, dict) and document.get("runtime_version"):
            return str(document["runtime_version"])
    return "0.0.0-chain"


def stage(runtime_zip: Path, proxy_root: Path, system_dir: Path, *, manifest: Optional[Path] = None,
          windows: Optional[bool] = None) -> Dict[str, str]:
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
    return {"CHAIN_RUNTIME_ROOT": str(runtime_root), "CHAIN_PROXY_ROOT": str(staged_proxy)}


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
    args = parser.parse_args(argv)
    if args.command == "verify-asset":
        entry = verify_asset(args.manifest, args.archive)
        print(f"verified {args.archive.name}: sha256 {entry['sha256']} size {entry['size']}")
        return 0
    roots = stage(args.runtime_zip, args.proxy_root, args.system_dir, manifest=args.runtime_manifest)
    for key, value in roots.items():
        print(f"{key}={value}")
    if args.github_env:
        target = os.environ.get("GITHUB_ENV")
        if not target:
            raise SystemExit("--github-env needs GITHUB_ENV")
        with open(target, "a", encoding="utf-8") as stream:
            for key, value in roots.items():
                stream.write(f"{key}={value}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
