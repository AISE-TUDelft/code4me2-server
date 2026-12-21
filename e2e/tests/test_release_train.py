"""The release-train lint: every check reads its sources, so a pin changed in one place fails it.

The tests build a small copy of both repositories in a temporary directory (only the files
the lint reads, each with the lines it reads in today's shape) plus a ``release-train.json``,
and edit that copy: changing a pin in one source without the file must fail exactly the
matching check, naming both places (INV2); a source that moved or no longer matches its
pattern must fail, naming the file and the pattern, never pass or skip. They never read the
real checkouts' pins, so a pin change there fails the ``release_train`` leg, not these tests.
No network: the online check gets a fake opener.
"""
import contextlib
import copy
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from code4me_e2e import lanes, release_train

SERVER, PLUGIN = release_train.SERVER, release_train.PLUGIN

TRAIN = {
    "schema": "code4me-release-train/1",
    "runtime_tag": "runtime-v0.0.8-rc.2",
    "min_plugin_version": "0.0.2-rc.1",
    "managed_protocol_version": "1",
    "spool_protocol_version": "1",
    "runtime_repository": "AISE-TUDelft/code4me2-server",
    "ide": {"platform_version": "2026.2.2", "system_name": "IntelliJIdea2026.2"},
    "agents": {"goose": {"version": "1.51.0", "sha256": "ab" * 32}},
    "python": {"runtime": "3.13", "proxy": {"pyinstaller": "3.12", "embedded_windows": "3.13"}},
}

KT = "src/main/kotlin/me/code4me"

#: Each source file the lint reads, with the lines it reads in the shape the real file has them.
FILES = {
    SERVER: {
        "e2e/chain/released-runtime-tag": "# the published runtime the released leg tests\nruntime-v0.0.8-rc.2\n",
        "src/research/study/agents/participant_release.py": (
            'SEMVER = r"^[0-9]+\\.[0-9]+\\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\\+[0-9A-Za-z.-]+)?$"\n\n'
            'DESCRIPTOR_MIN_PLUGIN_VERSION = "0.0.2-rc.1"\n\n'
            'def check(runtime, managed):\n'
            '    if runtime.get("runtime_version") != managed.version or runtime.get("managed_protocol_version") != "1":\n'
            '        raise ValueError("x")\n'
            'ARTIFACT = {\n            "managed_protocol": "1",\n}\n'
            'DOCUMENT = {\n        "managed_protocol_version": "1",\n}\n'
            'COPY = {"managed_protocol_version": document["managed_protocol_version"]}\n'),
        "src/backend/routers/acp/__init__.py": (
            'FALLBACK_MAX_ITERATIONS = 6\nMANAGED_PROTOCOL_VERSION = "1"\n'
            'READY = {"managed_protocol_versions": [MANAGED_PROTOCOL_VERSION]}\n'),
        "src/code4me2_agent/runtime_auth.py": (
            'payload = {\n    "path_format": _path_format(),\n    "managed_protocol_version": "1",\n}\n'),
        "src/backend/acp_authorization.py": (
            'if managed_protocol_version is not None and managed_protocol_version != "1":\n'
            '    raise AcpAuthorizationDenied("Unsupported managed protocol version.")\n'),
        "src/research/telemetry/ingestion/models.py": (
            'class TelemetryBatchRequestV1(BaseModel):\n    batch_id: UUID\n    protocol_version: str = "1"\n'
            '    telemetry_schema_version: str = "1"\n\n\n'
            'class SomethingElseV9(BaseModel):\n    protocol_version: str = "9"\n'),
        "src/research/study/agents/manifest_import.py":
            'PLACEHOLDER_DIGEST = "0" * 64\nRUNTIME_RELEASE_REPOSITORY = ("aise-tudelft", "code4me2-server")\n',
        ".github/workflows/e2e.yml": (
            "name: E2E harness\nenv:\n  GOOSE_VERSION: \"1.51.0\"\n  GOOSE_SHA256: " + "ab" * 32 + "\n"
            "jobs:\n  layer:\n    steps:\n      - run: |\n"
            "          url=\"https://github.com/aaif-goose/goose/releases/download/v${GOOSE_VERSION}/goose.tar.bz2\"\n"
            "          echo \"$GOOSE_SHA256  goose.tar.bz2\" | sha256sum -c -\n"),
        ".github/workflows/windows-chain.yml": (
            "env:\n  PLUGIN_REPOSITORY: AISE-TUDelft/code4me2\n  IDE_SYSTEM_NAME: IntelliJIdea2026.2\n"
            "jobs:\n  chain:\n    steps:\n      - run: stage --system-dir \"$RUNNER_TEMP/ide-system/$IDE_SYSTEM_NAME\"\n"),
        "e2e/code4me_e2e/lanes.py": 'CHAIN_IDE_SYSTEM_NAME = "IntelliJIdea2026.2"\n',
        "e2e/code4me_e2e/ui.py": (
            'SUPPORTED_IDE_VERSIONS = ("2026.2.2", "2026.3.2")\nDEFAULT_IDE_VERSION = SUPPORTED_IDE_VERSIONS[0]\n'),
        ".github/workflows/build-managed-runtime.yml": (
            "jobs:\n  build:\n    steps:\n      - uses: actions/setup-python@v5\n        with:\n"
            "          python-version: \"3.13\"\n  assemble:\n    steps:\n      - uses: actions/setup-python@v5\n"
            "        with:\n          python-version: \"3.13\"\n      - run: |\n"
            "          python -m research.study.agents.participant_release merge \\\n"
            "            --output release-assets/code4me-managed-runtime-release.json\n"),
        "packaging/build_embedded_windows.py": 'EMBED_VERSION = "3.13.15"\n',
    },
    PLUGIN: {
        f"{KT}/services/app/AppService.kt": (
            '            put("managed_protocol_version", "1")\n'
            '            if ("1" !in versions) {\n                throw IOException("no v1")\n            }\n'),
        f"{KT}/services/agent/ManagedAuthBridge.kt":
            '            if (body["managed_protocol_version"]?.jsonPrimitive?.content != "1") {\n',
        f"{KT}/services/agent/ManagedRuntimeInstaller.kt": (
            '        private const val SUPPORTED_MANAGED_PROTOCOL = "1"\n'
            '        private const val RELEASE_OWNER = "AISE-TUDelft"\n'
            '        private const val RELEASE_REPOSITORY = "code4me2-server"\n'),
        f"{KT}/research/spool/SpoolUploader.kt": '        const val PROTOCOL_VERSION: String = "1"\n',
        "gradle.properties": "pluginVersion = 0.0.1\nplatformVersion = 2026.2.2\nplatformDownloadSources = true\n",
        "scripts/research-proxy-platforms.py": 'PYINSTALLER_PYTHON = "3.12"\nEMBEDDED_WINDOWS_PYTHON = "3.13"\n',
        ".github/workflows/build-participant-plugin.yml": (
            "jobs:\n  prepare:\n    steps:\n      - uses: actions/setup-python@v5\n        with:\n"
            "          python-version: \"3.12\"\n  build-research-proxy:\n    steps:\n"
            "      - uses: actions/setup-python@v5\n        with:\n          python-version: ${{ matrix.python }}\n"
            "  test-windows:\n    steps:\n      - uses: actions/setup-python@v5\n        with:\n"
            "          python-version: \"3.13\"\n"),
    },
}

CHECK_IDS = [check_id for check_id, _, _ in release_train.CHECKS]
PLUGIN_CHECKS = [check_id for check_id, _, side in release_train.CHECKS if side == PLUGIN]


class Tree:
    """A temporary copy of the two repositories, as far as the lint reads them."""

    def __init__(self, base: Path, train=None):
        self.roots = {SERVER: base / SERVER, PLUGIN: base / PLUGIN}
        for repo, files in FILES.items():
            for relative, text in files.items():
                path = self.roots[repo] / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        self.write_train(TRAIN if train is None else train)

    @property
    def train_path(self) -> Path:
        return self.roots[SERVER] / release_train.TRAIN_FILE

    def write_train(self, document) -> None:
        self.train_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")

    def path(self, repo: str, relative: str) -> Path:
        return self.roots[repo] / relative

    def edit(self, repo: str, relative: str, old: str, new: str, count: int = 1) -> None:
        path = self.path(repo, relative)
        text = path.read_text(encoding="utf-8")
        self_count = text.count(old)
        if self_count < count:
            raise AssertionError(f"{old!r} occurs {self_count} times in {repo}/{relative}")
        path.write_text(text.replace(old, new, count), encoding="utf-8")

    def lint(self, **kwargs):
        kwargs.setdefault("server_root", self.roots[SERVER])
        kwargs.setdefault("plugin_root", self.roots[PLUGIN])
        return release_train.lint(**kwargs)


def by_id(document):
    return {check["id"]: check for check in document["checks"]}


class LintTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.count = 0

    def tree(self, train=None) -> Tree:
        self.count += 1
        return Tree(Path(self.temp.name) / f"tree-{self.count}", train)

    def assertOnlyFailing(self, document, failing, message=""):
        statuses = {check["id"]: check["status"] for check in document["checks"]}
        self.assertEqual({check_id: "FAIL" for check_id in failing},
                         {check_id: status for check_id, status in statuses.items() if status != "PASS"}, message)
        self.assertEqual(("FAIL", False), (document["result"], document["ok"]))


class BaselineTest(LintTestCase):
    def test_the_copy_agrees_with_its_file(self):
        document = self.tree().lint()
        self.assertEqual(release_train.REPORT_SCHEMA, document["schema"])
        self.assertEqual(CHECK_IDS, [check["id"] for check in document["checks"]])
        self.assertEqual({"PASS"}, {check["status"] for check in document["checks"]}, json.dumps(document, indent=1))
        self.assertEqual(("PASS", True), (document["result"], document["ok"]))
        self.assertEqual({"PASS": len(CHECK_IDS), "FAIL": 0, "BLOCKED": 0}, document["counts"])
        sources = by_id(document)["managed_protocol.server"]["sources"]
        self.assertIn(f"{SERVER}/src/backend/routers/acp/__init__.py:2", [item["source"] for item in sources])
        self.assertEqual(6, len(sources), "every managed-protocol literal the server repeats")

    def test_the_lint_writes_nothing_and_needs_no_network(self):
        tree = self.tree()
        before = {path: path.stat().st_mtime_ns for root in tree.roots.values() for path in root.rglob("*")}
        with patch.object(release_train.urllib.request, "urlopen", side_effect=AssertionError("network")):
            document = tree.lint()
        self.assertTrue(document["ok"])
        after = {path: path.stat().st_mtime_ns for root in tree.roots.values() for path in root.rglob("*")}
        self.assertEqual(before, after)

    def test_the_line_named_is_the_value_s_line(self):
        document = self.tree().lint()
        [source] = by_id(document)["spool_protocol.server"]["sources"]
        self.assertEqual(f"{SERVER}/src/research/telemetry/ingestion/models.py:3", source["source"])


class PinChangedInOneSourceTest(LintTestCase):
    """INV2: a pin changed in one source without release-train.json fails the matching check."""

    EDITS = [
        # (check, repository, path, old, new, also failing)
        ("runtime_tag", SERVER, "e2e/chain/released-runtime-tag", "runtime-v0.0.8-rc.2", "runtime-v0.0.9", ()),
        ("min_plugin_version", SERVER, "src/research/study/agents/participant_release.py",
         'DESCRIPTOR_MIN_PLUGIN_VERSION = "0.0.2-rc.1"', 'DESCRIPTOR_MIN_PLUGIN_VERSION = "0.0.2"', ()),
        ("managed_protocol.server", SERVER, "src/backend/routers/acp/__init__.py",
         'MANAGED_PROTOCOL_VERSION = "1"', 'MANAGED_PROTOCOL_VERSION = "2"', ()),
        ("managed_protocol.server", SERVER, "src/code4me2_agent/runtime_auth.py",
         '"managed_protocol_version": "1"', '"managed_protocol_version": "2"', ()),
        ("managed_protocol.server", SERVER, "src/backend/acp_authorization.py",
         'managed_protocol_version != "1"', 'managed_protocol_version != "2"', ()),
        ("managed_protocol.server", SERVER, "src/research/study/agents/participant_release.py",
         '"managed_protocol": "1"', '"managed_protocol": "2"', ()),
        ("managed_protocol.server", SERVER, "src/research/study/agents/participant_release.py",
         '.get("managed_protocol_version") != "1"', '.get("managed_protocol_version") != "2"', ()),
        ("managed_protocol.plugin", PLUGIN, f"{KT}/services/app/AppService.kt",
         'put("managed_protocol_version", "1")', 'put("managed_protocol_version", "2")', ()),
        ("managed_protocol.plugin", PLUGIN, f"{KT}/services/app/AppService.kt",
         'if ("1" !in versions)', 'if ("2" !in versions)', ()),
        ("managed_protocol.plugin", PLUGIN, f"{KT}/services/agent/ManagedAuthBridge.kt",
         'content != "1"', 'content != "2"', ()),
        ("managed_protocol.plugin", PLUGIN, f"{KT}/services/agent/ManagedRuntimeInstaller.kt",
         'SUPPORTED_MANAGED_PROTOCOL = "1"', 'SUPPORTED_MANAGED_PROTOCOL = "2"', ()),
        ("spool_protocol.server", SERVER, "src/research/telemetry/ingestion/models.py",
         '    protocol_version: str = "1"', '    protocol_version: str = "2"', ()),
        ("spool_protocol.plugin", PLUGIN, f"{KT}/research/spool/SpoolUploader.kt",
         'PROTOCOL_VERSION: String = "1"', 'PROTOCOL_VERSION: String = "2"', ()),
        ("runtime_repository.server", SERVER, "src/research/study/agents/manifest_import.py",
         '("aise-tudelft", "code4me2-server")', '("someone-else", "code4me2-server")', ()),
        ("runtime_repository.plugin", PLUGIN, f"{KT}/services/agent/ManagedRuntimeInstaller.kt",
         'RELEASE_REPOSITORY = "code4me2-server"', 'RELEASE_REPOSITORY = "code4me2-fork"', ()),
        ("goose", SERVER, ".github/workflows/e2e.yml", 'GOOSE_VERSION: "1.51.0"', 'GOOSE_VERSION: "1.52.0"', ()),
        ("goose", SERVER, ".github/workflows/e2e.yml", "GOOSE_SHA256: " + "ab" * 32, "GOOSE_SHA256: " + "cd" * 32, ()),
        ("goose", SERVER, ".github/workflows/e2e.yml", "download/v${GOOSE_VERSION}/", "download/v1.50.0/", ()),
        ("ide.system_name", SERVER, ".github/workflows/windows-chain.yml",
         "IDE_SYSTEM_NAME: IntelliJIdea2026.2", "IDE_SYSTEM_NAME: IntelliJIdea2026.3", ()),
        ("ide.system_name", SERVER, "e2e/code4me_e2e/lanes.py", "IntelliJIdea2026.2", "IntelliJIdea2026.3", ()),
        ("ide.system_name", SERVER, "e2e/code4me_e2e/ui.py", 'SUPPORTED_IDE_VERSIONS = ("2026.2.2"',
         'SUPPORTED_IDE_VERSIONS = ("2026.3.2"', ()),
        ("ide.platform_version", PLUGIN, "gradle.properties", "platformVersion = 2026.2.2",
         "platformVersion = 2026.3.1", ()),
        ("python.runtime", SERVER, ".github/workflows/build-managed-runtime.yml", 'python-version: "3.13"',
         'python-version: "3.14"', ()),
        ("python.runtime", SERVER, "packaging/build_embedded_windows.py", '"3.13.15"', '"3.14.2"',
         ("python.proxy",)),
        ("python.proxy", PLUGIN, "scripts/research-proxy-platforms.py", 'PYINSTALLER_PYTHON = "3.12"',
         'PYINSTALLER_PYTHON = "3.11"', ()),
        ("python.proxy", PLUGIN, "scripts/research-proxy-platforms.py", 'EMBEDDED_WINDOWS_PYTHON = "3.13"',
         'EMBEDDED_WINDOWS_PYTHON = "3.14"', ()),
        ("python.proxy", PLUGIN, ".github/workflows/build-participant-plugin.yml", 'python-version: "3.12"',
         'python-version: "3.11"', ()),
        ("python.proxy", PLUGIN, ".github/workflows/build-participant-plugin.yml",
         "python-version: ${{ matrix.python }}", 'python-version: "3.12"', ()),
    ]

    def test_each_check_fails_when_one_of_its_sources_changes(self):
        covered = set()
        for check_id, repo, relative, old, new, also in self.EDITS:
            with self.subTest(check=check_id, source=f"{repo}/{relative}", new=new):
                tree = self.tree()
                tree.edit(repo, relative, old, new)
                document = tree.lint()
                self.assertOnlyFailing(document, {check_id, *also})
                problems = " | ".join(by_id(document)[check_id]["problems"])
                self.assertIn(f"{repo}/{relative}", problems, "the source is named")
                if check_id not in ("python.proxy",) or "matrix" not in old:
                    self.assertIn(release_train.TRAIN_FILE, problems, "the file's value is named")
                covered.add(check_id)
        source_checks = {check_id for check_id, _, side in release_train.CHECKS if side != release_train.FILE_SIDE}
        self.assertEqual(source_checks, covered, "every source-reading check has an edit")

    def test_a_disagreement_names_both_places_with_their_values(self):
        tree = self.tree()
        tree.edit(PLUGIN, f"{KT}/services/app/AppService.kt", 'if ("1" !in versions)', 'if ("2" !in versions)')
        [problem] = by_id(tree.lint())["managed_protocol.plugin"]["problems"]
        self.assertEqual(f"release-train.json managed_protocol_version is '1', but {PLUGIN}/{KT}/services/app/"
                         "AppService.kt:2 (the protocol the plugin needs the server to list) has '2'", problem)

    def test_changing_the_file_alone_fails_every_check_that_repeats_the_pin(self):
        cases = {
            "managed protocol": (("managed_protocol_version",), "2", {"managed_protocol.server",
                                                                       "managed_protocol.plugin"}),
            "spool protocol": (("spool_protocol_version",), "2", {"spool_protocol.server", "spool_protocol.plugin"}),
            "runtime repository": (("runtime_repository",), "AISE-TUDelft/elsewhere",
                                   {"runtime_repository.server", "runtime_repository.plugin"}),
            "runtime tag": (("runtime_tag",), "runtime-v0.0.8-rc.3", {"runtime_tag"}),
            "goose digest": (("agents", "goose", "sha256"), "ef" * 32, {"goose"}),
            "ide system name": (("ide", "system_name"), "IntelliJIdea2026.3", {"ide.system_name", "ide.names_agree"}),
            "ide platform": (("ide", "platform_version"), "2026.2.3", {"ide.platform_version"}),
            "runtime python": (("python", "runtime"), "3.12", {"python.runtime"}),
            "proxy python": (("python", "proxy", "pyinstaller"), "3.11", {"python.proxy"}),
        }
        for label, (key, value, failing) in cases.items():
            with self.subTest(label):
                train = copy.deepcopy(TRAIN)
                node = train
                for part in key[:-1]:
                    node = node[part]
                node[key[-1]] = value
                self.assertOnlyFailing(self.tree(train).lint(), failing)

    def test_the_server_s_version_shape_is_read_from_its_source(self):
        tree = self.tree()
        tree.edit(SERVER, "src/research/study/agents/participant_release.py",
                  '(?:-[0-9A-Za-z.-]+)?(?:\\+[0-9A-Za-z.-]+)?$"', '$"')
        document = tree.lint()
        self.assertOnlyFailing(document, {"min_plugin_version"})
        self.assertIn("is not a version the server accepts", by_id(document)["min_plugin_version"]["problems"][0])

    def test_the_minimum_plugin_version_rule(self):
        cases = {
            "equal": ("0.0.2-rc.1", "0.0.2-rc.1", "PASS"),
            "file above the descriptor floor": ("0.0.2-rc.1", "0.0.2", "PASS"),
            "file above, numeric rc order": ("0.0.2-rc.2", "0.0.2-rc.10", "PASS"),
            "file below the descriptor floor": ("0.0.2", "0.0.2-rc.1", "FAIL"),
            "file below, numeric rc order": ("0.0.2-rc.10", "0.0.2-rc.9", "FAIL"),
            "file not a semantic version": ("0.0.2-rc.1", "0.1", "FAIL"),
            "file semantic but not PEP 440": ("0.0.2-rc.1", "1.0.0-alpha.beta", "FAIL"),
            "descriptor floor not PEP 440": ("0.0.2-x.y", "0.0.3", "FAIL"),
        }
        for label, (floor, minimum, expected) in cases.items():
            with self.subTest(label):
                train = dict(TRAIN, min_plugin_version=minimum)
                tree = self.tree(train)
                tree.edit(SERVER, "src/research/study/agents/participant_release.py",
                          'DESCRIPTOR_MIN_PLUGIN_VERSION = "0.0.2-rc.1"', f'DESCRIPTOR_MIN_PLUGIN_VERSION = "{floor}"')
                self.assertEqual(expected, by_id(tree.lint())["min_plugin_version"]["status"])

    def test_the_spool_pattern_stays_inside_its_class(self):
        tree = self.tree()
        tree.edit(SERVER, "src/research/telemetry/ingestion/models.py", '    protocol_version: str = "1"\n', "")
        document = tree.lint()
        self.assertOnlyFailing(document, {"spool_protocol.server"}, "another class's field is never read instead")
        self.assertIn("no longer matches", by_id(document)["spool_protocol.server"]["problems"][0])


class SourceMovedTest(LintTestCase):
    """A source that moved or no longer matches is a FAIL naming the file and the pattern."""

    def sources(self):
        """Every Source the offline checks read, with the check that reads it."""
        owners = {
            release_train.RELEASED_TAG_FILE: "runtime_tag", release_train.DESCRIPTOR_MIN: "min_plugin_version",
            release_train.SERVER_SEMVER: "min_plugin_version",
            **{source: "managed_protocol.server" for source in release_train.MANAGED_PROTOCOL_SERVER},
            **{source: "managed_protocol.plugin" for source in release_train.MANAGED_PROTOCOL_PLUGIN},
            **{source: "spool_protocol.server" for source in release_train.SPOOL_PROTOCOL_SERVER},
            **{source: "spool_protocol.plugin" for source in release_train.SPOOL_PROTOCOL_PLUGIN},
            release_train.RUNTIME_REPOSITORY_SERVER: "runtime_repository.server",
            release_train.RUNTIME_OWNER_PLUGIN: "runtime_repository.plugin",
            release_train.RUNTIME_NAME_PLUGIN: "runtime_repository.plugin",
            release_train.GOOSE_VERSION: "goose", release_train.GOOSE_SHA256: "goose",
            **{source: "ide.system_name" for source in release_train.IDE_SYSTEM_NAME},
            release_train.IDE_PLATFORM_VERSION: "ide.platform_version",
            release_train.RUNTIME_BUILD_PYTHON: "python.runtime", release_train.EMBED_MINOR: "python.runtime",
            release_train.PROXY_PYINSTALLER: "python.proxy", release_train.PROXY_EMBEDDED: "python.proxy",
            release_train.PLUGIN_BUILD_PYTHON: "python.proxy",
        }
        declared = {value for value in vars(release_train).values() if isinstance(value, release_train.Source)}
        declared |= {source for group in (release_train.MANAGED_PROTOCOL_SERVER, release_train.MANAGED_PROTOCOL_PLUGIN,
                                          release_train.SPOOL_PROTOCOL_SERVER, release_train.SPOOL_PROTOCOL_PLUGIN,
                                          release_train.IDE_SYSTEM_NAME) for source in group}
        # GOOSE_URL is optional (a URL built from GOOSE_VERSION); the manifest asset is the online check's.
        self.assertEqual(declared - {release_train.GOOSE_URL, release_train.RELEASE_MANIFEST_ASSET}, set(owners))
        return owners

    def test_a_pattern_that_no_longer_matches_fails_naming_file_and_pattern(self):
        for source, check_id in self.sources().items():
            with self.subTest(source=f"{source.repo}/{source.path}", label=source.label):
                tree = self.tree()
                path = tree.path(source.repo, source.path)
                text = path.read_text(encoding="utf-8")
                # The tag file's pattern is any non-comment line: only a comment-only file stops matching.
                moved = "# refactored elsewhere" if source is release_train.RELEASED_TAG_FILE else "refactored = elsewhere()"
                path.write_text(re.sub(source.pattern, moved, text, flags=re.M), encoding="utf-8")
                document = tree.lint()
                failing = {check["id"] for check in document["checks"] if check["status"] != "PASS"}
                self.assertIn(check_id, failing)
                self.assertEqual("FAIL", by_id(document)[check_id]["status"], "never PASS, never skipped")
                problems = " | ".join(by_id(document)[check_id]["problems"])
                self.assertIn(f"{source.repo}/{source.path}", problems)
                self.assertIn(repr(source.pattern), problems)

    def test_a_missing_file_fails_naming_it(self):
        for source, check_id in self.sources().items():
            with self.subTest(source=f"{source.repo}/{source.path}"):
                tree = self.tree()
                tree.path(source.repo, source.path).unlink()
                document = tree.lint()
                self.assertEqual("FAIL", by_id(document)[check_id]["status"])
                problems = " | ".join(by_id(document)[check_id]["problems"])
                self.assertIn(f"{source.repo}/{source.path}: file not found", problems)
                self.assertFalse(document["ok"])

    def test_a_value_expected_once_that_appears_twice_fails(self):
        tree = self.tree()
        tree.edit(SERVER, "src/backend/routers/acp/__init__.py", 'MANAGED_PROTOCOL_VERSION = "1"\n',
                  'MANAGED_PROTOCOL_VERSION = "1"\nMANAGED_PROTOCOL_VERSION = "1"\n')
        document = tree.lint()
        self.assertOnlyFailing(document, {"managed_protocol.server"})
        self.assertIn("matches 2 times", by_id(document)["managed_protocol.server"]["problems"][0])

    def test_the_tag_file_must_name_exactly_one_valid_tag(self):
        cases = {
            "empty": ("", "no longer matches"),
            "only a comment": ("# nothing released yet\n", "no longer matches"),
            "two tags": ("runtime-v0.0.8-rc.2\nruntime-v0.0.7\n", "must name exactly one"),
            "not a tag": ("v0.0.8\n", "is not a runtime tag"),
        }
        for label, (text, message) in cases.items():
            with self.subTest(label):
                tree = self.tree()
                tree.path(SERVER, "e2e/chain/released-runtime-tag").write_text(text, encoding="utf-8")
                document = tree.lint()
                self.assertOnlyFailing(document, {"runtime_tag"})
                self.assertIn(message, " | ".join(by_id(document)["runtime_tag"]["problems"]))

    def test_goose_needs_a_version_and_a_digest_somewhere(self):
        tree = self.tree()
        tree.edit(SERVER, ".github/workflows/e2e.yml", '  GOOSE_VERSION: "1.51.0"\n', "")
        document = tree.lint()
        self.assertOnlyFailing(document, {"goose"})
        problems = " | ".join(by_id(document)["goose"]["problems"])
        self.assertIn("GOOSE_VERSION", problems)
        self.assertIn("a literal Goose release URL", problems)
        # A literal release URL alone is enough (the workflow's older shape).
        tree.edit(SERVER, ".github/workflows/e2e.yml", "download/v${GOOSE_VERSION}/", "download/v1.51.0/")
        self.assertTrue(tree.lint()["ok"])


class TrainFileTest(LintTestCase):
    def test_a_missing_or_unreadable_file_fails_every_check(self):
        for label, text in (("missing", None), ("not JSON", "{"), ("not an object", "[]")):
            with self.subTest(label):
                tree = self.tree()
                if text is None:
                    tree.train_path.unlink()
                else:
                    tree.train_path.write_text(text, encoding="utf-8")
                document = tree.lint()
                self.assertEqual({"FAIL"}, {check["status"] for check in document["checks"]})
                self.assertIn("release-train.json is unusable", by_id(document)["goose"]["problems"][0])

    def test_wrong_schema_or_invalid_values_fail_the_file_check(self):
        cases = {
            "schema": (dict(TRAIN, schema="code4me-release-train/2"), {"train_file"}),
            "tag shape": (dict(TRAIN, runtime_tag="v0.0.8"), {"train_file", "runtime_tag"}),
            "digest shape": (dict(TRAIN, agents={"goose": {"version": "1.51.0", "sha256": "xyz"}}),
                             {"train_file", "goose"}),
            "missing key": ({key: value for key, value in TRAIN.items() if key != "spool_protocol_version"},
                            {"train_file", "spool_protocol.server", "spool_protocol.plugin"}),
            "names disagree": (dict(TRAIN, ide={"platform_version": "2026.3.1", "system_name": "IntelliJIdea2026.2"}),
                               {"ide.names_agree", "ide.platform_version"}),
        }
        for label, (train, failing) in cases.items():
            with self.subTest(label):
                self.assertOnlyFailing(self.tree(train).lint(), failing)


class PluginAbsentTest(LintTestCase):
    def test_plugin_checks_are_blocked_and_fail_the_exit_code(self):
        tree = self.tree()
        shutil.rmtree(tree.roots[PLUGIN])
        for label, plugin_root in (("not found", None), ("given but missing", tree.roots[PLUGIN])):
            with self.subTest(label):
                document = tree.lint(plugin_root=plugin_root)
                statuses = by_id(document)
                self.assertEqual({"BLOCKED"}, {statuses[check_id]["status"] for check_id in PLUGIN_CHECKS})
                self.assertTrue(all(statuses[check_id]["counted"] for check_id in PLUGIN_CHECKS))
                self.assertEqual(("BLOCKED", False), (document["result"], document["ok"]), "BLOCKED is never a pass")
                rest = {check["status"] for check in document["checks"] if check["id"] not in PLUGIN_CHECKS}
                self.assertEqual({"PASS"}, rest)
        self.assertEqual(1, self.main(tree, ["--plugin-root", str(tree.roots[PLUGIN])]))

    def test_server_only_reports_the_plugin_side_blocked_and_uncounted(self):
        tree = self.tree()
        shutil.rmtree(tree.roots[PLUGIN])
        out = io.StringIO()
        rc = self.main(tree, ["--server-only", "--json"], out)
        self.assertEqual(0, rc)
        document = json.loads(out.getvalue())
        statuses = by_id(document)
        for check_id in PLUGIN_CHECKS:
            self.assertEqual(("BLOCKED", False), (statuses[check_id]["status"], statuses[check_id]["counted"]))
        self.assertEqual({"PASS": len(CHECK_IDS) - len(PLUGIN_CHECKS), "FAIL": 0, "BLOCKED": 0}, document["counts"])
        # --server-only never hides a server-side failure.
        tree.edit(SERVER, "src/backend/routers/acp/__init__.py", '= "1"', '= "2"')
        self.assertEqual(1, self.main(tree, ["--server-only"]))

    @staticmethod
    def main(tree, extra, out=None):
        argv = ["--server-root", str(tree.roots[SERVER]), *extra]
        if "--plugin-root" not in extra and tree.roots[PLUGIN].is_dir():
            argv += ["--plugin-root", str(tree.roots[PLUGIN])]
        with contextlib.redirect_stdout(io.StringIO()):
            return release_train.main(argv, stream=out or io.StringIO())


class CliTest(LintTestCase):
    def run_main(self, tree, *extra):
        out = io.StringIO()
        rc = release_train.main(["--server-root", str(tree.roots[SERVER]), "--plugin-root", str(tree.roots[PLUGIN]),
                                 *extra], stream=out)
        return rc, out.getvalue()

    def test_json_and_text_output_and_exit_codes(self):
        tree = self.tree()
        rc, out = self.run_main(tree, "--json")
        self.assertEqual(0, rc)
        document = json.loads(out)
        self.assertEqual({"schema", "train_file", "roots", "server_only", "online", "result", "ok", "counts", "checks"},
                         set(document))
        self.assertEqual({"id", "side", "status", "counted", "problems", "train", "sources"},
                         set(document["checks"][0]))
        rc, out = self.run_main(tree)
        self.assertEqual(0, rc)
        self.assertTrue(out.rstrip().endswith(f"result: PASS ({len(CHECK_IDS)} passed, 0 failed, 0 blocked)"))
        tree.edit(PLUGIN, "gradle.properties", "2026.2.2", "2026.3.1")
        rc, out = self.run_main(tree)
        self.assertEqual(1, rc)
        self.assertIn("FAIL     ide.platform_version", out)
        self.assertIn("code4me2/gradle.properties:2", out)

    def test_a_crashing_check_fails(self):
        tree = self.tree()
        def boom(ctx):
            raise RuntimeError("boom")
        checks = tuple((check_id, boom if check_id == "goose" else check, side)
                       for check_id, check, side in release_train.CHECKS)
        with patch.object(release_train, "CHECKS", checks):
            document = tree.lint()
        self.assertOnlyFailing(document, {"goose"})
        self.assertIn("RuntimeError: boom", by_id(document)["goose"]["problems"][0])


class OnlineTest(LintTestCase):
    URL = "https://api.github.com/repos/AISE-TUDelft/code4me2-server/releases/tags/runtime-v0.0.8-rc.2"
    TOKEN = "ghs_fakeTokenValue0123456789abcdef"

    def setUp(self):
        super().setUp()
        # Unauthenticated unless a test sets the token (CI or a developer shell may have one).
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(release_train.TOKEN_VARIABLE, None)

    def opener(self, status=200, body=None, headers=None, error=None):
        calls = []

        def opener(url, request_headers, timeout):
            calls.append((url, dict(request_headers)))
            if error is not None:
                raise error
            payload = body if body is not None else {
                "tag_name": "runtime-v0.0.8-rc.2", "draft": False, "prerelease": True,
                "assets": [{"name": "code4me-agent-linux-x64.zip"}, {"name": "code4me-managed-runtime-release.json"}]}
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            return status, headers or {}, raw

        opener.calls = calls
        return opener

    def online(self, tree, opener):
        return by_id(tree.lint(online=True, opener=opener))["runtime_release.online"]

    def test_a_published_release_with_its_manifest_passes(self):
        tree = self.tree()
        opener = self.opener()
        document = tree.lint(online=True, opener=opener)
        self.assertEqual(("PASS", True), (by_id(document)["runtime_release.online"]["status"], document["ok"]))
        [(url, headers)] = opener.calls
        self.assertEqual(self.URL, url)
        self.assertNotIn("Authorization", headers, "an unauthenticated read")
        self.assertEqual(release_train.USER_AGENT, headers["User-Agent"])

    def test_github_token_is_the_bearer_and_never_shown(self):
        os.environ[release_train.TOKEN_VARIABLE] = self.TOKEN
        cases = {
            "pass": (self.opener(), "PASS"),
            "404": (self.opener(status=404, body={"message": "Not Found"}), "FAIL"),
            "rate limited": (self.opener(status=403, headers={"X-RateLimit-Remaining": "0"}, body=b""), "BLOCKED"),
            # An error that echoes the header must not carry the token into the report.
            "error echoing it": (self.opener(error=OSError(f"refused Authorization: Bearer {self.TOKEN}")), "BLOCKED"),
            "crash echoing it": (self.opener(error=RuntimeError(f"bad header {self.TOKEN}")), "FAIL"),
        }
        for label, (opener, status) in cases.items():
            with self.subTest(label):
                tree = self.tree()
                document = tree.lint(online=True, opener=opener)
                result = by_id(document)["runtime_release.online"]
                self.assertEqual(status, result["status"])
                [(url, headers)] = opener.calls
                self.assertEqual(f"Bearer {self.TOKEN}", headers["Authorization"])
                self.assertIs(True, result["train"]["authenticated"])
                self.assertNotIn(self.TOKEN, json.dumps(document))
                for extra in (["--json"], []):
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        release_train.main(["--online", "--server-root", str(tree.roots[SERVER]), "--plugin-root",
                                            str(tree.roots[PLUGIN]), *extra], opener=opener)
                    self.assertNotIn(self.TOKEN, out.getvalue() + err.getvalue())
        self.assertIn("***", " ".join(result["problems"]))

    def test_without_a_token_the_read_is_unauthenticated(self):
        for value in (None, "", "  "):
            with self.subTest(value=value):
                if value is None:
                    os.environ.pop(release_train.TOKEN_VARIABLE, None)
                else:
                    os.environ[release_train.TOKEN_VARIABLE] = value
                opener = self.opener()
                result = self.online(self.tree(), opener)
                self.assertEqual("PASS", result["status"])
                self.assertNotIn("Authorization", opener.calls[0][1])
                self.assertIs(False, result["train"]["authenticated"])

    def test_offline_never_calls_the_opener(self):
        opener = self.opener()
        document = self.tree().lint(opener=opener)
        self.assertEqual([], opener.calls)
        self.assertNotIn("runtime_release.online", by_id(document))

    def test_a_missing_release_or_asset_fails_and_an_unreachable_api_blocks(self):
        release = {"tag_name": "runtime-v0.0.8-rc.2", "draft": False, "assets": [{"name": "other.zip"}]}
        cases = {
            "no such release": (self.opener(status=404, body={"message": "Not Found"}), "FAIL", "no release"),
            "no manifest asset": (self.opener(body=release), "FAIL", "carries no code4me-managed-runtime-release.json"),
            "another tag": (self.opener(body=dict(release, tag_name="runtime-v0.0.7")), "FAIL", "tag_name"),
            "a draft": (self.opener(body={**release, "draft": True,
                                          "assets": [{"name": "code4me-managed-runtime-release.json"}]}),
                        "FAIL", "draft"),
            "rate limited": (self.opener(status=403, headers={"X-RateLimit-Remaining": "0"}, body=b""), "BLOCKED",
                             "rate limit"),
            "server error": (self.opener(status=502, body=b"<html>"), "BLOCKED", "HTTP 502"),
            "unreachable": (self.opener(error=OSError("no route")), "BLOCKED", "no route"),
            "not JSON": (self.opener(body=b"<html>"), "BLOCKED", "without JSON"),
        }
        for label, (opener, status, message) in cases.items():
            with self.subTest(label):
                tree = self.tree()
                result = self.online(tree, opener)
                self.assertEqual(status, result["status"])
                self.assertIn(message, " | ".join(result["problems"]))
                self.assertEqual(1, release_train.main(["--online", "--server-root", str(tree.roots[SERVER]),
                                                        "--plugin-root", str(tree.roots[PLUGIN])],
                                                       opener=opener, stream=io.StringIO()))

    def test_the_manifest_asset_name_is_read_from_the_runtime_build(self):
        tree = self.tree()
        tree.edit(SERVER, ".github/workflows/build-managed-runtime.yml", "code4me-managed-runtime-release.json",
                  "code4me-runtime-release-v2.json")
        result = self.online(tree, self.opener())
        self.assertEqual("FAIL", result["status"])
        self.assertIn("carries no code4me-runtime-release-v2.json", result["problems"][0])


class Pep440Test(unittest.TestCase):
    def test_ordering_as_packaging_version_orders(self):
        ascending = ["0.0.1", "0.0.2.dev1", "0.0.2a1", "0.0.2-alpha.2", "0.0.2b1", "0.0.2-rc.1", "0.0.2rc2",
                     "0.0.2-rc.10", "0.0.2", "0.0.2+local.1", "0.0.2.post1", "0.0.10", "0.1.0", "1!0.0.1"]
        keys = [release_train.pep440_key(version) for version in ascending]
        for (low, low_key), (high, high_key) in zip(zip(ascending, keys), zip(ascending[1:], keys[1:])):
            with self.subTest(low=low, high=high):
                self.assertLess(low_key, high_key)

    def test_equal_spellings(self):
        for left, right in (("1.0", "1.0.0"), ("0.0.2-rc.1", "0.0.2rc1"), ("0.0.2-RC1", "0.0.2c1"), ("v1.2", "1.2")):
            with self.subTest(left=left, right=right):
                self.assertEqual(release_train.pep440_key(left), release_train.pep440_key(right))

    def test_invalid_versions(self):
        for text in ("1.0.0-alpha.beta", "latest", "", "1..0", None):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    release_train.pep440_key(text)


class LegTest(LintTestCase):
    def leg(self, tree):
        real = release_train.lint
        ctx = SimpleNamespace(leg_dir=Path(self.temp.name) / f"leg-{self.count}")
        with patch.object(release_train, "lint", lambda: real(server_root=tree.roots[SERVER],
                                                              plugin_root=tree.roots[PLUGIN])):
            return lanes.RUNNERS["release_train"](ctx)

    def test_the_leg_runs_the_lint_and_writes_its_report(self):
        tree = self.tree()
        result = self.leg(tree)
        self.assertEqual(("release_train", "PASS", ""), (result.id, result.status, result.reason))
        self.assertEqual({check_id: "PASS" for check_id in CHECK_IDS}, result.checks)
        written = json.loads(Path(result.report).read_text())
        self.assertEqual((release_train.REPORT_SCHEMA, False), (written["schema"], written["online"]))

    def test_a_failing_or_blocked_lint_is_a_failing_or_blocked_leg(self):
        tree = self.tree()
        tree.edit(SERVER, "e2e/chain/released-runtime-tag", "rc.2", "rc.3")
        result = self.leg(tree)
        self.assertEqual("FAIL", result.status)
        self.assertIn("runtime_tag: release-train.json runtime_tag is 'runtime-v0.0.8-rc.2'", result.reason)
        tree = self.tree()
        shutil.rmtree(tree.roots[PLUGIN])
        result = self.leg(tree)
        self.assertEqual("BLOCKED", result.status, "a missing plugin checkout never passes the leg")
        self.assertIn("plugin checkout", result.reason)


if __name__ == "__main__":
    unittest.main()
