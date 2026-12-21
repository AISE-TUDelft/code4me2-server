"""The single producer recipe: build inputs in, one verified recipe out (no DB).

The producer is the ``scripts/participant-release.py`` CLI plus the agent
self-check. :func:`prepare` folds the runtime build manifest, the exact archive
``sha256``/``size`` per platform, the BYOA agent declarations and the self-check
verdict into **one** recipe document. There is no extracted-file inventory and no
separate catalog/manifest copy to keep in sync, and a self-check that did not
pass produces no recipe.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from research.study.agents.participant_release import (
    PLATFORMS,
    ParticipantRecipe,
    canonical_platform,
    file_sha256,
    load_prepared,
    prepare,
    runtime_launch_command,
    write_json,
)

PASSING_TESTS = {"self_check": "PASS", "acp_initialize": "PASS", "ran_at": "2026-09-21T00:00:00Z"}

# A Goose release is gateway-bound: the recipe must declare how the plugin
# points it at the research inference gateway.
GOOSE_GATEWAY_BINDINGS = [
    {"field": "model", "transport": "env", "key": "GOOSE_MODEL"},
    {"field": "max_steps", "transport": "env", "key": "GOOSE_MAX_TURNS"},
    {"field": "approval_policy", "transport": "env", "key": "GOOSE_MODE"},
    {"field": "inference_gateway_host", "transport": "env", "key": "OPENAI_HOST"},
    {"field": "inference_gateway_base_path", "transport": "env", "key": "OPENAI_BASE_PATH"},
    {"field": "inference_gateway_credential", "transport": "env", "key": "OPENAI_API_KEY"},
    {"field": "provider_kind", "transport": "env", "key": "GOOSE_PROVIDER", "value_map": {"openai_compatible": "openai"}},
    {"field": "state_dir", "transport": "env", "key": "GOOSE_PATH_ROOT"},
]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows CI does not create symlinks")
def test_runtime_archive_materializes_external_framework_links(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "code4me2-agent").write_bytes(b"agent")
    framework = tmp_path / "Python.framework"
    (framework / "Versions" / "A").mkdir(parents=True)
    (framework / "Versions" / "A" / "Python").write_bytes(b"framework binary")
    (bundle / "Python.framework").symlink_to(framework, target_is_directory=True)
    archive = tmp_path / "agent.zip"

    subprocess.run(
        [sys.executable, "packaging/archive_runtime.py", "--root", str(bundle),
         "--platform", "macos-x64", "--output", str(archive)],
        check=True,
    )

    with zipfile.ZipFile(archive) as zipped:
        assert zipped.read("Python.framework/Versions/A/Python") == b"framework binary"


def _make_archive(path: Path, platform: str, *, executable: str) -> None:
    magic = {
        "windows": b"MZ00",
        "linux": b"\x7fELF",
    }.get(platform.split("-")[0], b"\xcf\xfa\xed\xfe")
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr(executable, magic + platform.encode())
        bundle.writestr("_internal/library", b"dependent runtime bytes")


def make_inputs(root: Path) -> ParticipantRecipe:
    """Build a portable input directory and the recipe that describes it."""
    root.mkdir()
    artifacts = []
    for platform in PLATFORMS:
        name = f"code4me-agent-{platform}.zip"
        executable = (
            "code4me2-agent.exe" if platform.startswith("windows") else "code4me2-agent"
        )
        archive = root / name
        _make_archive(archive, platform, executable=executable)
        os_name, arch = platform.split("-")
        artifacts.append(
            {
                "runtime_id": "code4me-agent",
                "version": "1.2.3",
                "platform": os_name,
                "architecture": arch,
                "archive": name,
                "sha256": file_sha256(archive),
                "size": archive.stat().st_size,
                "executable": executable,
                "managed_protocol": "1",
                "tests": PASSING_TESTS,
            }
        )
    write_json(
        root / "runtime.json",
        {
            "manifest_version": 1,
            "runtime_version": "1.2.3",
            "server_commit": "a" * 40,
            "managed_protocol_version": "1",
            "artifacts": artifacts,
        },
    )
    return ParticipantRecipe.model_validate(
        {
            "plugin_version": "2.0.0",
            "plugin_commit": "b" * 40,
            "server_commit": "a" * 40,
            "runtime": {
                "manifest": "runtime.json",
                "sha256": file_sha256(root / "runtime.json"),
            },
            "agents": [
                {
                    "framework": framework,
                    "version": "1.2.3",
                    "tests": [dict(PASSING_TESTS, os="macos", arch="arm64")],
                    "adapter": {
                        "adapter_id": framework,
                        "version": "1",
                        "digest": "sha256:" + "c" * 64,
                    },
                    **({"agent_command": framework} if framework != "code4me2-agent" else {}),
                    **({"byoa_config": GOOSE_GATEWAY_BINDINGS} if framework == "goose" else {}),
                }
                for framework in ("code4me2-agent", "goose", "codex")
            ],
        }
    )


def test_native_ci_manifests_merge_into_one_admin_import(tmp_path):
    inputs = tmp_path / "inputs"
    make_inputs(inputs)
    expected = json.loads((inputs / "runtime.json").read_text())
    for artifact in expected["artifacts"]:
        platform = f"{artifact['platform']}-{artifact['architecture']}"
        write_json(inputs / f"native-{platform}.json", dict(expected, artifacts=[artifact]))

    output = inputs / "code4me-managed-runtime-release.json"
    subprocess.run(
        [sys.executable, "-m", "research.study.agents.participant_release", "merge",
         "--directory", str(inputs), "--output", str(output)],
        check=True,
    )
    actual = json.loads(output.read_text())["artifacts"]
    assert sorted(actual, key=lambda item: item["archive"]) == sorted(
        expected["artifacts"], key=lambda item: item["archive"]
    )


def test_managed_only_recipe_rejects_profile_for_missing_agent(tmp_path):
    recipe = make_inputs(tmp_path / "inputs").model_dump()
    recipe["agents"] = recipe["agents"][:1]
    recipe["profiles"] = [{
        "name": "unavailable-agent",
        "model": "example",
        "framework_version": "goose",
        "connection_id": "00000000-0000-0000-0000-000000000000",
        "approval_policy": "auto",
        "max_steps": 1,
    }]
    with pytest.raises(ValueError, match="profile frameworks must match the recipe"):
        ParticipantRecipe.model_validate(recipe)


def test_prepare_emits_one_recipe_with_verified_archives(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    document = prepare(recipe, inputs, tmp_path / "prepared")

    assert document["manifest_version"] == 1
    assert document["runtime_version"] == "1.2.3"
    assert document["managed_protocol_version"] == "1"
    assert all(a["tests"]["self_check"] == "PASS" for a in document["artifacts"])
    assert len(document["artifacts"]) == len(PLATFORMS)
    for artifact in document["artifacts"]:
        assert artifact["platform"] in {"macos", "linux", "windows"}
        # The single canonical architecture spelling: never ``aarch64``.
        assert artifact["architecture"] in {"arm64", "x64"}
        assert len(artifact["sha256"]) == 64
        assert artifact["size"] > 0

    frameworks = sorted(agent["framework"] for agent in document["agents"])
    assert frameworks == ["codex", "goose"]

    written = json.loads((tmp_path / "prepared" / "recipe.json").read_text())
    assert written == document
    # The adapter pin travels per artifact: the plugin checks it there.
    assert all(a["adapter"]["digest"] == "sha256:" + "c" * 64 for a in document["artifacts"])
    # The plugin build reads the same recipe from the resource overlay, with
    # archive paths relative to the resource root.
    runtime_manifest = json.loads(
        (tmp_path / "prepared" / "resources" / "code4me-runtime" / "manifest.json").read_text()
    )
    assert runtime_manifest["runtime_version"] == document["runtime_version"]
    assert runtime_manifest["adapter"] == document["adapter"]
    assert [a["archive"] for a in runtime_manifest["artifacts"]] == [
        f"code4me-runtime/{a['archive']}" for a in document["artifacts"]
    ]
    assert all(a["adapter"] == document["adapter"] for a in runtime_manifest["artifacts"])
    assert all("download_url" not in a for a in document["artifacts"])
    assert written["recipe_digest"].startswith("sha256:")
    # The prepared inputs are re-checkable and the recipe is the single document.
    assert load_prepared(tmp_path / "prepared") == document
    for artifact in document["artifacts"]:
        staged = tmp_path / "prepared" / "resources" / "code4me-runtime" / artifact["archive"]
        assert file_sha256(staged) == artifact["sha256"]


def test_prepare_preserves_public_agent_urls_for_study_downloads(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    manifest_path = inputs / "runtime.json"
    runtime = json.loads(manifest_path.read_text())
    for artifact in runtime["artifacts"]:
        artifact["download_url"] = (
            "https://github.com/AISE-TUDelft/code4me2-server/releases/download/"
            f"runtime-v1.2.3/{artifact['archive']}"
        )
    write_json(manifest_path, runtime)
    recipe.runtime.sha256 = file_sha256(manifest_path)

    document = prepare(recipe, inputs, tmp_path / "prepared")
    plugin_manifest = json.loads(
        (tmp_path / "prepared/resources/code4me-runtime/manifest.json").read_text()
    )
    expected_urls = {artifact["archive"]: artifact["download_url"] for artifact in runtime["artifacts"]}
    assert {artifact["archive"]: artifact["download_url"] for artifact in document["artifacts"]} == expected_urls
    assert {
        artifact["archive"].removeprefix("code4me-runtime/"): artifact["download_url"]
        for artifact in plugin_manifest["artifacts"]
    } == expected_urls


def test_prepare_accepts_one_managed_release_without_external_agents(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs).model_dump(mode="json")
    recipe["agents"] = [agent for agent in recipe["agents"] if agent["framework"] == "code4me2-agent"]

    prepared = prepare(ParticipantRecipe.model_validate(recipe), inputs, tmp_path / "prepared")

    assert len(prepared["artifacts"]) == 4
    assert prepared["agents"] == []


def test_prepare_does_not_invent_a_managed_adapter(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs).model_dump(mode="json")
    recipe["agents"] = [agent for agent in recipe["agents"] if agent["framework"] == "code4me2-agent"]
    recipe["agents"][0].pop("adapter")

    prepared = prepare(ParticipantRecipe.model_validate(recipe), inputs, tmp_path / "prepared")

    assert "adapter" not in prepared
    plugin_manifest = json.loads(
        (tmp_path / "prepared" / "resources" / "code4me-runtime" / "manifest.json").read_text()
    )
    assert "adapter" not in plugin_manifest
    assert all("adapter" not in artifact for artifact in plugin_manifest["artifacts"])


def test_prepare_requires_passing_platform_tests(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    path = inputs / "runtime.json"
    document = json.loads(path.read_text())
    document["artifacts"][0]["tests"]["self_check"] = "FAIL"
    write_json(path, document)
    recipe.runtime.sha256 = file_sha256(path)
    with pytest.raises(ValueError, match="passing self_check"):
        prepare(recipe, inputs, tmp_path / "failed-tests")
    assert not (tmp_path / "failed-tests" / "recipe.json").exists()


def test_prepare_rejects_a_tampered_archive(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    (inputs / f"code4me-agent-{PLATFORMS[0]}.zip").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="checksum"):
        prepare(recipe, inputs, tmp_path / "out")


def test_prepare_rejects_a_declared_size_mismatch(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    manifest_path = inputs / "runtime.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifacts"][0]["size"] = manifest["artifacts"][0]["size"] + 1
    write_json(manifest_path, manifest)
    recipe.runtime.sha256 = file_sha256(manifest_path)
    with pytest.raises(ValueError, match="size"):
        prepare(recipe, inputs, tmp_path / "out")


def test_local_subset_declares_exactly_its_platforms(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    manifest_path = inputs / "runtime.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifacts"] = [
        artifact
        for artifact in manifest["artifacts"]
        if artifact["archive"] == "code4me-agent-macos-arm64.zip"
    ]
    write_json(manifest_path, manifest)
    recipe.runtime.sha256 = file_sha256(manifest_path)

    # ``aarch64`` is normalised to the single canonical ``arm64`` at the boundary.
    assert canonical_platform("macos-aarch64") == "macos-arm64"
    document = prepare(
        recipe,
        inputs,
        tmp_path / "prepared",
        platforms=("macos-aarch64",),
    )
    assert [
        f"{artifact['platform']}-{artifact['architecture']}"
        for artifact in document["artifacts"]
    ] == ["macos-arm64"]

    with pytest.raises(ValueError, match="requested native platforms"):
        prepare(
            recipe,
            inputs,
            tmp_path / "other",
            platforms=("macos-arm64", "linux-x64"),
            )
    with pytest.raises(ValueError, match="supported native platform"):
        prepare(
            recipe,
            inputs,
            tmp_path / "bad",
            platforms=("solaris-sparc",),
            )


def test_prepare_rejects_a_missing_platform(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    manifest_path = inputs / "runtime.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifacts"].pop()
    write_json(manifest_path, manifest)
    recipe.runtime.sha256 = file_sha256(manifest_path)
    with pytest.raises(ValueError, match="four"):
        prepare(recipe, inputs, tmp_path / "out")


def test_changed_prepared_input_cannot_be_loaded(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    prepare(recipe, inputs, tmp_path / "prepared")
    staged = next((tmp_path / "prepared" / "resources" / "code4me-runtime").iterdir())
    staged.write_bytes(b"changed after preparation")
    with pytest.raises(ValueError, match="prepared input changed"):
        load_prepared(tmp_path / "prepared")


def test_installed_agent_requires_explicit_adapter(tmp_path):
    recipe = make_inputs(tmp_path / "inputs").model_dump(mode="json")
    goose = next(agent for agent in recipe["agents"] if agent["framework"] == "goose")
    goose.pop("adapter")

    with pytest.raises(ValueError, match="installed agents need an explicit adapter"):
        ParticipantRecipe.model_validate(recipe)


def test_recipe_requires_goose_gateway_bindings(tmp_path):
    """A Goose agent without the gateway runtime bindings is refused at recipe time."""
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    document = recipe.model_dump(mode="json")
    for agent in document["agents"]:
        if agent["framework"] == "goose":
            agent["byoa_config"] = [b for b in agent["byoa_config"] if b["field"] != "inference_gateway_credential"]
    with pytest.raises(ValueError) as error:
        ParticipantRecipe.model_validate(document)
    assert "inference gateway" in str(error.value)
    for agent in document["agents"]:
        if agent["framework"] == "goose":
            agent["byoa_config"] = GOOSE_GATEWAY_BINDINGS
    ParticipantRecipe.model_validate(document)


def test_recipe_rejects_a_credential_binding_on_argv(tmp_path):
    inputs = tmp_path / "inputs"
    recipe = make_inputs(inputs)
    document = recipe.model_dump(mode="json")
    for agent in document["agents"]:
        if agent["framework"] == "goose":
            agent["byoa_config"] = [
                dict(b, transport="arg") if b["field"] == "inference_gateway_credential" else b
                for b in agent["byoa_config"]
            ]
    with pytest.raises(ValueError) as error:
        ParticipantRecipe.model_validate(document)
    assert "world-readable" in str(error.value) or "env transport" in str(error.value)


def _embedded_windows_builder():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "packaging" / "build_embedded_windows.py"
    spec = importlib.util.spec_from_file_location("build_embedded_windows", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_runtime_launch_command_uses_the_embedded_runtime_descriptor(tmp_path):
    builder = _embedded_windows_builder()
    executable = tmp_path / "code4me2-agent.exe"
    executable.write_bytes(b"")
    assert runtime_launch_command(executable) == [str(executable)]

    (tmp_path / builder.LAUNCH_DESCRIPTOR).write_text(json.dumps(builder.launch_descriptor("code4me2_agent")))

    assert runtime_launch_command(executable) == [str(executable), "-I", "-B", "-X", "utf8", "-m", "code4me2_agent"]


@pytest.mark.parametrize(
    "document",
    [[], {"schema_version": 2, "args": ["-I"]}, {"schema_version": 1, "args": []},
     {"schema_version": 1, "args": [""]}, {"schema_version": 1, "args": "-I"},
     # The JSON integer 1 only, as the plugin reads it.
     {"schema_version": True, "args": ["-I"]}, {"schema_version": 1.0, "args": ["-I"]},
     {"schema_version": "1", "args": ["-I"]}, {"args": ["-I"]}],
)
def test_runtime_launch_command_rejects_a_malformed_descriptor(tmp_path, document):
    executable = tmp_path / "code4me2-agent.exe"
    executable.write_bytes(b"")
    (tmp_path / "code4me-launch.json").write_text(json.dumps(document))

    with pytest.raises(ValueError):
        runtime_launch_command(executable)


def test_embedded_runtime_import_path_lists_the_zip_the_lib_dir_and_pth_paths():
    builder = _embedded_windows_builder()

    assert builder.pth_text("python313", ["lib\\win32"]).splitlines() == [
        "python313.zip", ".", "lib", "lib.zip", "lib\\win32", "import site",
    ]
    assert builder.EMBED_URL.endswith(f"python-{builder.EMBED_VERSION}-embed-amd64.zip")


def test_embedded_layout_zips_pure_packages_and_keeps_the_rest_sourceless_on_disk(tmp_path):
    builder = _embedded_windows_builder()
    site = tmp_path / "work" / "site"
    files = {
        "pure_pkg/__init__.py": "VALUE = 1\n",
        "pure_pkg/deep/__init__.py": "from pure_pkg import VALUE\n",
        "pure_pkg-1.0.dist-info/METADATA": "Name: pure-pkg\n",
        "single.py": "NAME = 'single'\n",
        "native_pkg/__init__.py": "",
        "native_pkg/_ext.pyd": "not really a module",
        "ns_pkg/mod.py": "X = 2\n",
        "own_pkg/__init__.py": "import json, pathlib\nDATA = json.loads((pathlib.Path(__file__).parent / 'data.json').read_text())\n",
        "own_pkg/data.json": '{"ok": true}',
        "win32/win32api.pyd": "stub",
        "win32/lib/pywintypes.py": "",
        "pywin32_system32/pywintypes313.dll": "stub",
        "pywin32.pth": "# comment\nwin32\nwin32/lib\nimport pywin32_bootstrap\n",
        "bin/tool.exe": "launcher",
    }
    for name, text in files.items():
        (site / name).parent.mkdir(parents=True, exist_ok=True)
        (site / name).write_text(text)
    output = tmp_path / "out"
    output.mkdir()

    extra_paths = builder.layout_site(site, output, {"own_pkg"})

    assert extra_paths == ["lib\\win32", "lib\\win32\\lib"]
    names = set(zipfile.ZipFile(output / "lib.zip").namelist())
    assert {"pure_pkg/__init__.pyc", "pure_pkg/deep/__init__.pyc", "single.pyc", "pure_pkg-1.0.dist-info/METADATA"} <= names
    assert not any(name.endswith(".py") for name in names)
    lib = output / "lib"
    assert sorted(p.name for p in lib.iterdir()) == ["native_pkg", "ns_pkg", "own_pkg", "pywin32_system32", "win32"]
    assert not list(lib.rglob("*.py")) and not list(lib.rglob("__pycache__"))
    assert (lib / "native_pkg" / "_ext.pyd").is_file() and (output / "pywintypes313.dll").is_file()
    imported = subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path[:0] = sys.argv[1:]; import pure_pkg.deep, single, ns_pkg.mod, own_pkg; "
         "print(pure_pkg.deep.VALUE, single.NAME, ns_pkg.mod.X, own_pkg.DATA['ok'])",
         str(lib), str(output / "lib.zip")],
        capture_output=True, text=True, timeout=60,
    )
    assert imported.stdout.split() == ["1", "single", "2", "True"], imported.stderr


# ------------------------------------------- embedded Windows build (W-A, 2026-12)


class _Download:
    def __init__(self, payload: bytes):
        import io

        self._stream = io.BytesIO(payload)

    def __enter__(self):
        return self._stream

    def __exit__(self, *exc):
        return False


def _serve(builder, monkeypatch, payload: bytes) -> list[str]:
    requested: list[str] = []

    def urlopen(url, timeout):
        requested.append(url)
        return _Download(payload)

    monkeypatch.setattr(builder.urllib.request, "urlopen", urlopen)
    return requested


def test_a_download_with_the_wrong_sha256_is_deleted(tmp_path, monkeypatch):
    builder = _embedded_windows_builder()
    _serve(builder, monkeypatch, b"tampered embeddable package")
    cache = tmp_path / "cache"

    with pytest.raises(SystemExit, match="SHA-256"):
        builder.embeddable_zip(None, cache)

    assert list(cache.iterdir()) == []


def test_a_cached_zip_that_no_longer_matches_is_replaced(tmp_path, monkeypatch):
    import hashlib

    builder = _embedded_windows_builder()
    good = b"the pinned embeddable package"
    monkeypatch.setattr(builder, "EMBED_SHA256", hashlib.sha256(good).hexdigest())
    requested = _serve(builder, monkeypatch, good)
    cache = tmp_path / "cache"
    cache.mkdir()
    cached = cache / f"python-{builder.EMBED_VERSION}-embed-amd64.zip"
    cached.write_bytes(b"truncated download from an earlier run")

    assert builder.embeddable_zip(None, cache) == cached
    assert cached.read_bytes() == good and requested == [builder.EMBED_URL]
    # A good cached file is reused without downloading.
    assert builder.embeddable_zip(None, cache) == cached and len(requested) == 1
    assert sorted(p.name for p in cache.iterdir()) == [cached.name]


def test_an_explicit_zip_is_checked_but_never_deleted(tmp_path, monkeypatch):
    builder = _embedded_windows_builder()
    _serve(builder, monkeypatch, b"unused")
    explicit = tmp_path / "python-embed.zip"
    explicit.write_bytes(b"someone else's file")

    with pytest.raises(SystemExit, match="SHA-256"):
        builder.embeddable_zip(explicit, tmp_path / "cache")

    assert explicit.read_bytes() == b"someone else's file"


def test_certifi_stays_on_disk_so_where_needs_no_temporary_copy(tmp_path):
    """From lib.zip, certifi.where() would copy cacert.pem to the temp dir at every launch."""
    import certifi

    builder = _embedded_windows_builder()
    assert "certifi" in builder.ALWAYS_ON_DISK
    real = Path(certifi.__file__).parent
    site = tmp_path / "work" / "site"
    site.mkdir(parents=True)
    shutil.copytree(real, site / "certifi", ignore=shutil.ignore_patterns("__pycache__"))
    (site / "pure_pkg").mkdir()
    (site / "pure_pkg" / "__init__.py").write_text("")
    output = tmp_path / "out"
    output.mkdir()

    builder.layout_site(site, output, set())

    lib = output / "lib"
    assert (lib / "certifi" / "cacert.pem").is_file()
    assert not any(
        name.startswith("certifi/") for name in zipfile.ZipFile(output / "lib.zip").namelist()
    )
    where = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; sys.path[:0] = sys.argv[1:]; import certifi; print(certifi.where())",
            str(lib),
            str(output / "lib.zip"),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert where.returncode == 0, where.stderr
    assert Path(where.stdout.strip()) == (lib / "certifi" / "cacert.pem").resolve()


def test_the_windows_build_is_the_assembler_never_pyinstaller():
    from research.study.agents.participant_release import windows_assembler_command

    command = windows_assembler_command("python.exe", Path("dist/code4me2-agent"))

    assert command[:2] == ["python.exe", "packaging/build_embedded_windows.py"]
    assert not any("PyInstaller" in part or part.endswith(".spec") for part in command)
    # The workflow assembles with exactly these arguments.
    workflow = (
        Path(__file__).resolve().parents[1] / ".github/workflows/build-managed-runtime.yml"
    ).read_text()
    after = workflow.split("- name: Assemble embedded-Python bundle", 1)[1]
    assemble = after.split("- name:", 1)[0]
    folded = [
        line
        for line in assemble.split("run: >-", 1)[1].splitlines()
        if not line.strip().startswith("#")
    ]
    assert " ".join(folded).split() == [
        "python",
        *[part.replace("\\", "/") for part in command[1:]],
    ]


def _run_native(
    monkeypatch,
    tmp_path,
    *,
    system: str,
    machine: str,
    target: str,
    extra: tuple[str, ...] = (),
    calls: list[list[str]] | None = None,
) -> list[list[str]]:
    """``participant_release native`` up to the archive step, with every command recorded."""
    import platform as platform_module

    from research.study.agents import participant_release

    calls = [] if calls is None else calls

    class Stop(Exception):
        pass

    def run(command, *args, **kwargs):
        calls.append([str(part) for part in command])
        if "packaging/archive_runtime.py" in calls[-1]:
            raise Stop
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(platform_module, "system", lambda: system)
    monkeypatch.setattr(platform_module, "machine", lambda: machine)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "participant_release",
            "native",
            "--version",
            "0.0.8-rc.1",
            "--platform",
            target,
            "--server-commit",
            "a" * 40,
            "--output",
            str(tmp_path / "native"),
            *extra,
        ],
    )
    with pytest.raises(Stop):
        participant_release.main()
    return calls


def test_native_without_skip_build_assembles_on_windows(monkeypatch, tmp_path):
    from research.study.agents.participant_release import windows_assembler_command

    calls = _run_native(
        monkeypatch, tmp_path, system="Windows", machine="AMD64", target="windows-x64"
    )

    assert windows_assembler_command(sys.executable, Path("dist/code4me2-agent")) in calls
    assert not any("PyInstaller" in call for call in calls)


def test_native_without_skip_build_keeps_pyinstaller_on_macos_and_linux(monkeypatch, tmp_path):
    calls = _run_native(
        monkeypatch, tmp_path, system="Darwin", machine="arm64", target="macos-arm64"
    )

    assert [
        sys.executable,
        "-m",
        "PyInstaller",
        "--clean",
        "--noconfirm",
        "packaging/code4me2-agent.spec",
    ] in calls
    assert not any("packaging/build_embedded_windows.py" in call for call in calls)


PUBLISHED = ("--release-base-url", "https://github.com/o/r/releases/download/runtime-v0.0.8-rc.1")


def _bundle(tmp_path: Path, *, descriptor: bool) -> Path:
    bundle = tmp_path / "bundle"
    bundle.mkdir(parents=True)
    (bundle / ("code4me2-agent.exe" if descriptor else "code4me2-agent")).write_bytes(b"")
    if descriptor:
        descriptor_document = {"schema_version": 1, "args": ["-I"]}
        (bundle / "code4me-launch.json").write_text(json.dumps(descriptor_document))
    return bundle


def _archives(calls: list[list[str]]) -> bool:
    return any("packaging/archive_runtime.py" in call for call in calls)


WINDOWS = dict(system="Windows", machine="AMD64", target="windows-x64")
MACOS = dict(system="Darwin", machine="arm64", target="macos-arm64")


@pytest.mark.parametrize("minimum", [None, "0.0.1", "0.0.2-beta", "0.0.2-rc.0"])
def test_publishing_a_descriptor_runtime_needs_a_plugin_that_reads_the_descriptor(
    monkeypatch, tmp_path, minimum
):
    bundle = _bundle(tmp_path, descriptor=True)
    extra = ("--skip-build", "--bundle", str(bundle), *PUBLISHED)
    if minimum is not None:
        extra += ("--min-plugin-version", minimum)
    calls: list[list[str]] = []

    with pytest.raises(ValueError, match=r"needs --min-plugin-version 0\.0\.2-rc\.1 or later"):
        _run_native(monkeypatch, tmp_path, **WINDOWS, extra=extra, calls=calls)
    assert not _archives(calls)


@pytest.mark.parametrize("minimum", ["0.0.2-rc.1", "0.0.2-rc.2", "0.0.2", "0.1.0"])
def test_a_published_descriptor_runtime_with_a_new_enough_minimum_is_built(
    monkeypatch, tmp_path, minimum
):
    bundle = _bundle(tmp_path, descriptor=True)
    extra = ("--skip-build", "--bundle", str(bundle), *PUBLISHED, "--min-plugin-version", minimum)

    assert _archives(_run_native(monkeypatch, tmp_path, **WINDOWS, extra=extra))


def test_unpublished_and_descriptor_free_builds_need_no_minimum(monkeypatch, tmp_path):
    # CI and chain builds of the Windows bundle publish nothing.
    windows = _bundle(tmp_path / "w", descriptor=True)
    extra = ("--skip-build", "--bundle", str(windows))
    assert _archives(_run_native(monkeypatch, tmp_path / "w", **WINDOWS, extra=extra))
    # A published macOS runtime has no descriptor: unchanged.
    macos = _bundle(tmp_path / "m", descriptor=False)
    extra = ("--skip-build", "--bundle", str(macos), *PUBLISHED)
    assert _archives(_run_native(monkeypatch, tmp_path / "m", **MACOS, extra=extra))


@pytest.mark.parametrize(
    "minimum", [">=0.0.2", "v0.0.2", "0.0.2 ", "0.0.2-branch.gabc123", "latest"]
)
def test_a_minimum_plugin_version_the_server_cannot_compare_is_refused_before_building(
    monkeypatch, tmp_path, minimum
):
    calls: list[list[str]] = []

    with pytest.raises(ValueError, match=r"--min-plugin-version"):
        _run_native(
            monkeypatch, tmp_path, **MACOS, extra=("--min-plugin-version", minimum), calls=calls
        )
    assert calls == []  # not even the version stamp ran


def _fake_runtime(tmp_path: Path, script: str) -> list[str]:
    program = tmp_path / "fake_runtime.py"
    program.write_text(script, encoding="utf-8")
    return [sys.executable, str(program)]


def test_the_release_self_check_tolerates_warnings_before_the_verdict(tmp_path):
    from research.study.agents.participant_release import run_runtime_self_check

    command = _fake_runtime(
        tmp_path,
        (
            "import json, sys\n"
            "assert sys.argv[1:] == ['--self-check']\n"
            "print('DeprecationWarning: something noisy')\n"
            "print(json.dumps({'status': 'ok', 'code': 'ok'}))\n"
        ),
    )

    assert run_runtime_self_check(command) == {"status": "ok", "code": "ok"}


def test_a_failed_release_self_check_shows_the_whole_verdict(tmp_path):
    from research.study.agents.participant_release import run_runtime_self_check

    command = _fake_runtime(
        tmp_path,
        (
            "import json, sys\n"
            "print(json.dumps({'status': 'failed', 'code': 'application_control_blocked',\n"
            "                  'module': 'jiter.jiter', 'error': 'ImportError: DLL load failed'}))\n"
            "print('traceback detail', file=sys.stderr)\n"
            "sys.exit(1)\n"
        ),
    )

    with pytest.raises(ValueError) as error:
        run_runtime_self_check(command)

    message = str(error.value)
    assert "exit 1" in message and "application_control_blocked" in message
    assert "jiter.jiter" in message and "traceback detail" in message


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX script stands in for the runtime")
def test_the_self_check_subcommand_runs_the_bundle_through_its_descriptor(tmp_path):
    import os
    import stat

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    runtime = bundle / "code4me2-agent"
    runtime.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "print(json.dumps({'status': 'ok', 'argv': sys.argv[1:]}))\n"
    )
    runtime.chmod(runtime.stat().st_mode | stat.S_IEXEC)
    (bundle / "code4me-launch.json").write_text(
        json.dumps({"schema_version": 1, "args": ["-X", "utf8"]})
    )
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "research.study.agents.participant_release",
            "self-check",
            "--bundle",
            str(bundle),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"argv": ["-X", "utf8", "--self-check"], "status": "ok"}


def _publish_prerelease_flags(version: str) -> list[str]:
    """Run the publish step's pre-release decision exactly as the workflow writes it."""
    workflow = (
        Path(__file__).resolve().parents[1] / ".github/workflows/build-managed-runtime.yml"
    ).read_text()
    lines = workflow.split("release_flags=()", 1)[1].split("gh release create", 1)[0]
    script = "release_flags=()" + lines + 'printf "%s\\n" "${release_flags[@]}"\n'
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={"RELEASE_VERSION": version, "PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    return [line for line in result.stdout.splitlines() if line]


@pytest.mark.skipif(sys.platform == "win32", reason="the publish job runs bash on Ubuntu")
@pytest.mark.parametrize(
    ("version", "prerelease"),
    [
        ("0.0.8-rc.1", True),
        ("1.0.0-beta", True),
        ("0.0.8-rc.1+build.5", True),
        ("0.0.8", False),
        ("0.0.8+build-1", False),
        ("1.2.3", False),
    ],
)
def test_release_candidates_are_published_as_prereleases(version, prerelease):
    assert _publish_prerelease_flags(version) == (["--prerelease"] if prerelease else [])


def _workflow() -> str:
    return (
        Path(__file__).resolve().parents[1] / ".github/workflows/build-managed-runtime.yml"
    ).read_text()


def _workflow_step(name: str) -> str:
    return _workflow().split(f"- name: {name}\n", 1)[1].split("\n      - ", 1)[0]


def _publish_from(version: str, ref: str) -> subprocess.CompletedProcess:
    """Run the publish step up to its first ``gh`` call, as the workflow writes it."""
    step = _workflow_step("Publish immutable runtime release")
    script = step.split("run: |", 1)[1].split("if gh release view", 1)[0]
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={"RELEASE_VERSION": version, "GITHUB_REF": ref, "PATH": "/usr/bin:/bin"},
    )


@pytest.mark.skipif(sys.platform == "win32", reason="the publish job runs bash on Ubuntu")
@pytest.mark.parametrize(
    ("version", "ref", "allowed"),
    [
        ("0.0.8-rc.1", "refs/heads/feat/windows-signed-python", True),
        ("0.0.8-rc.1+build.5", "refs/heads/feat/x", True),
        ("0.0.8-rc.1", "refs/heads/main", True),
        ("0.0.8", "refs/heads/main", True),
        ("0.0.8", "refs/heads/feat/windows-signed-python", False),
        ("0.0.8+build-1", "refs/heads/feat/x", False),
        ("0.0.8", "refs/tags/runtime-v0.0.8", False),
        ("0.0.8", "refs/heads/main-backup", False),
    ],
)
def test_a_final_runtime_version_publishes_only_from_main(version, ref, allowed):
    result = _publish_from(version, ref)

    assert (result.returncode == 0) is allowed, result.stderr
    if not allowed:
        assert "publishes only from main" in result.stderr


def test_windows_signing_needs_secrets_only_for_a_file_of_ours_and_the_launcher_signer_is_exact():
    signing = _workflow_step("Sign Windows runtime")
    # Nothing of ours to sign (the PSF-signed launcher): done before any secret is read.
    assert signing.index("exit 0") < signing.index("Windows signing secrets are required")
    assert signing.index("exit 0") < signing.index("CERTIFICATE_PFX)")
    check = _workflow_step("Check the Windows launcher signature")
    # The certificate's common name and organizations are compared whole, case and all.
    assert "-notmatch" not in check and "-match" not in check
    assert "'2.5.4.3'" in check and "'2.5.4.10'" in check
    assert "$commonNames.Count -eq 1 -and $commonNames[0] -ceq $signer" in check
    assert "$_ -cne $signer" in check and "$signer = 'Python Software Foundation'" in check
