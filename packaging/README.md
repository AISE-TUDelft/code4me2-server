# Managed runtime packaging

Build on each target operating system and architecture; PyInstaller does not
cross-compile. From the repository root:

```bash
python -m pip install -r packaging/requirements-runtime.lock -r packaging/requirements-build.lock
python -m pip install -r packaging/requirements-test.lock
python -m pip install --no-deps .
PYTHONPATH=src python -m research.study.agents.participant_release native \
  --version 1.2.0 --platform macos-arm64 \
  --server-commit "$(git rev-parse HEAD)" --output dist/release-1.2.0
```

The version is embedded in the executable and must match the immutable runtime
release tag. The workflow performs this stamp automatically;
reset `_build_version.py` to its source-development value after a manual build.

`requirements-runtime.lock` pins the complete participant dependency graph.
Regenerate it with the command recorded in the lock file and review all changes
before publishing a study release.

The one-folder artifact is `dist/code4me2-agent/` (the executable is suffixed
`.exe` on Windows). Archive the directory *contents* as a flat zip: the
executable must sit at the archive root (`code4me2-agent` /
`code4me2-agent.exe`), with `_internal/` beside it. Materialize macOS
framework symlinks as real files under their link paths (the plugin installer
extracts with `ZipInputStream` and does not restore symlinks); the extracted
copy must still pass `--self-check`. The runtime release manifest
(`code4me-managed-runtime-release.json`) supplies each archive's version, target,
SHA-256 digest, size and download URL; the plugin downloads the archive a study
pins and verifies it. The `build-managed-runtime` workflow implements this layout;
do not revert to archiving the parent folder.

Code signing is optional. The plugin downloads the archive itself, verifies the
SHA-256 pinned by the study server and launches the executable directly, so
macOS Gatekeeper (which only assesses quarantined downloads) and Windows
SmartScreen (which only checks Mark-of-the-Web files) never evaluate it. The
pin, not a signature, is the integrity control. Signing mainly helps Windows
hosts with Smart App Control or strict antivirus. To sign, dispatch the
`build-managed-runtime` workflow with `sign: true`: macOS binaries are signed
and the archive notarized, Windows binaries Authenticode-signed, in their native
jobs before the archive is hashed and tested. This needs the `CODE4ME_MACOS_*`,
`CODE4ME_APPLE_*` and `CODE4ME_WINDOWS_*` secrets named in the workflow; a
requested signing run fails when they are missing. Publicly trusted Windows
code-signing keys must live in hardware since June 2023, so the PFX secret only
works for a legacy exportable certificate. Signing changes the archive bytes, so
a signed build is a new runtime version with its own SHA-256.

## Windows: the signed embeddable Python

Smart App Control blocks an unsigned PyInstaller executable, so Windows does not
use PyInstaller. `build_embedded_windows.py` lays out the PSF-signed embeddable
Python (its `python.exe` renamed `code4me2-agent.exe`), the locked wheels
(`requirements-runtime.lock` plus `requirements-runtime-windows.txt`) byte-identical
to PyPI, and `code4me-launch.json`, the arguments the plugin puts first
(`-I -B -X utf8 -m code4me2_agent`). `participant_release native` on Windows runs
this assembler (never PyInstaller), and the workflow runs the same command. The
optional Windows signing step signs only our own unsigned executable, which this
layout does not have: third-party files must stay byte-identical to their wheels.

`--self-check` (run by the plugin before it registers the agent, by
`participant_release self-check --bundle dist/code4me2-agent` and by the release
step) imports every native module the runtime ships: the list in
`src/code4me2_agent/self_check.py`, which a test keeps equal to the extension
modules of the locked distributions, plus pywin32 on Windows. A Windows
Application Control block reports `"code": "application_control_blocked"` with the
module, file and full error text. A version with a pre-release suffix
(`0.0.8-rc.1`) is published as a GitHub pre-release, never as "Latest"; a final
version publishes only from `main`.

Plugins before 0.0.2 do not read `code4me-launch.json`, so publishing a runtime
that has one (`--release-base-url`, the workflow's `publishRelease`) needs
`--min-plugin-version` 0.0.2-rc.1 or later: `0.0.2-rc.1` on release candidates,
`0.0.2` on the real release. The minimum must be a semantic version the study
server can compare; blank means no minimum, not the previous release's.

## Deferred managed runtimes

- TODO: package, register, repair and certify Goose without PATH discovery.
- TODO: package, register, repair and certify Codex without Node/npm or a source checkout.
- TODO: add both runtimes to shared onboarding, policy enforcement and telemetry tests.

Existing Goose and Codex developer integrations remain supported while these
participant distribution tasks are pending.

See [release import and plugin integration](../docs/research-platform/RELEASES.md).
