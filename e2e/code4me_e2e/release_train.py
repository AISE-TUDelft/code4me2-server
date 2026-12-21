"""The release train: one tracked file names the versions that belong together, a lint checks
every source that repeats one of them.

``release-train.json`` (root of code4me2-server) holds the pins both repositories must agree
on: the published runtime tag, the minimum plugin version, the managed and spool protocol
versions, the runtime release repository, the IDE, the pinned Goose and the Python versions
the builds use. It adds no fact of its own: it names the one place to change them.

``python3 -m code4me_e2e.release_train [--json] [--server-only] [--online]``
(from ``code4me2-server/e2e``; also the ``release_train`` leg of the lanes).

Every check reads its sources on every run (regular expressions over the files listed in
:data:`CHECKS`; no pinned value is copied into this module) and compares them with the file:

=========================  ==========================================================================
check                      sources (server = code4me2-server, plugin = code4me2)
=========================  ==========================================================================
runtime_tag                server e2e/chain/released-runtime-tag (exactly one tag, runtime-vX.Y.Z[-pre])
min_plugin_version         server participant_release.py: DESCRIPTOR_MIN_PLUGIN_VERSION is not above the
                           file's value (PEP 440, as the server compares); the value matches its SEMVER
managed_protocol.server    acp router MANAGED_PROTOCOL_VERSION, runtime_auth grant, acp_authorization,
                           participant_release manifest literals
managed_protocol.plugin    AppService (grant, required server version), ManagedAuthBridge, Installer
spool_protocol.server/     ingestion/models.py TelemetryBatchRequestV1 / SpoolUploader.PROTOCOL_VERSION
  .plugin
runtime_repository.server/ manifest_import.RUNTIME_RELEASE_REPOSITORY / ManagedRuntimeInstaller
  .plugin                  RELEASE_OWNER + RELEASE_REPOSITORY (case-insensitive, as GitHub compares)
goose                      server .github/workflows/e2e.yml GOOSE_VERSION (or a literal release URL) and
                           GOOSE_SHA256
ide.names_agree            the file: system_name is IntelliJIdea<year>.<minor> of platform_version
ide.system_name            server windows-chain.yml IDE_SYSTEM_NAME, lanes.CHAIN_IDE_SYSTEM_NAME, ui.py's
                           default IDE version (its configuration directory IntelliJIdea<year>.<minor>)
ide.platform_version       plugin gradle.properties platformVersion
python.runtime             server build-managed-runtime.yml python-version (all), build_embedded_windows
                           EMBED_VERSION (major.minor)
python.proxy               plugin research-proxy-platforms.py PYINSTALLER_PYTHON and
                           EMBEDDED_WINDOWS_PYTHON, EMBED_VERSION, build-participant-plugin.yml (every
                           python-version is one of the two or the platform matrix's)
=========================  ==========================================================================

* ``FAIL``: a source disagrees with the file (the report names both places), or a source is
  missing or no longer matches its pattern (the report names the file and the pattern);
* ``BLOCKED``: a plugin-side check when the plugin checkout is absent, and the online check
  when GitHub cannot answer; never a pass. With ``--server-only`` the plugin-side checks are
  reported BLOCKED and do not count;
* ``PASS``: every source was found and agrees with the file.

Exit 0 only when every counted check passed. Nothing is written and, without ``--online``,
nothing leaves the machine. ``--online`` (the candidate lane only) also asks the public GitHub
API whether ``runtime_tag`` is a release of ``runtime_repository`` that carries the release
manifest asset: with ``GITHUB_TOKEN`` from the environment as the bearer when it is set (the
token is never printed, reported or put in a message), unauthenticated otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, TextIO, Tuple

from . import paths

SCHEMA = "code4me-release-train/1"
REPORT_SCHEMA = "code4me-release-train-lint/1"
TRAIN_FILE = "release-train.json"

PASS, FAIL, BLOCKED = "PASS", "FAIL", "BLOCKED"

SERVER, PLUGIN = "code4me2-server", "code4me2"
#: Where a check's sources live: one repository, or the release-train file alone, or GitHub.
FILE_SIDE, ONLINE_SIDE = "file", "online"

#: The runtime tag shape (the same rule as ``windows-chain.yml``'s ``runtimeTag`` check).
TAG_SHAPE = re.compile(r"runtime-v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?")
REPOSITORY_SHAPE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PROTOCOL_SHAPE = re.compile(r"[0-9]+")
PYTHON_MINOR_SHAPE = re.compile(r"[0-9]+\.[0-9]+")
IDE_VERSION_SHAPE = re.compile(r"([0-9]{4})\.([0-9]+)(?:\.[0-9]+)*")
SHA256_SHAPE = re.compile(r"[0-9a-f]{64}")

GITHUB_API = "https://api.github.com"
#: The environment variable whose value, when set, authenticates the --online read.
TOKEN_VARIABLE = "GITHUB_TOKEN"
USER_AGENT = "code4me-release-train-lint"
ONLINE_TIMEOUT_SECONDS = 20.0

ONE, ALL = "one", "all"


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    """One place in one repository that repeats a pin."""

    repo: str
    path: str
    #: One or more capturing groups; several are joined with "/".
    pattern: str
    label: str
    #: ``ONE``: exactly one match; ``ALL``: one or more, and every match must agree.
    count: str = ONE


@dataclass(frozen=True)
class Found:
    source: str
    value: str


class SourceProblem(Exception):
    """A source is missing, unreadable or no longer matches its pattern."""


class TrainProblem(Exception):
    """``release-train.json`` lacks a value or holds an invalid one."""


def _line(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def extract(roots: Mapping[str, Optional[Path]], source: Source) -> List[Found]:
    """Every value ``source`` names, with ``repository/path:line``; raises :class:`SourceProblem`."""
    where = f"{source.repo}/{source.path}"
    root = roots.get(source.repo)
    if root is None:
        raise SourceProblem(f"{where}: the {source.repo} checkout was not found")
    path = Path(root) / source.path
    if not path.is_file():
        raise SourceProblem(f"{where}: file not found (moved or deleted?); expected {source.label} "
                            f"matching {source.pattern!r}")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        raise SourceProblem(f"{where}: unreadable ({type(error).__name__})") from error
    matches = list(re.finditer(source.pattern, text, re.M))
    if not matches:
        raise SourceProblem(f"{where}: no longer matches {source.pattern!r} ({source.label}); "
                            "update the lint's pattern together with the source")
    if source.count == ONE and len(matches) > 1:
        lines = ", ".join(str(_line(text, match.start())) for match in matches)
        raise SourceProblem(f"{where}: {source.pattern!r} ({source.label}) matches {len(matches)} times "
                            f"(lines {lines}); expected exactly one")
    # The line of the first captured value (a pattern may start at an enclosing class).
    return [Found(f"{where}:{_line(text, match.start(1) if match.re.groups else match.start())}",
                  "/".join(group or "" for group in match.groups()))
            for match in matches]


# ---------------------------------------------------------------------------
# PEP 440 ordering (as the server compares plugin versions with packaging.version.Version)
# ---------------------------------------------------------------------------

_PEP440 = re.compile(r"""
    ^\s*v?
    (?:(?P<epoch>[0-9]+)!)?
    (?P<release>[0-9]+(?:\.[0-9]+)*)
    (?P<pre>[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]+)?)?
    (?P<post>(?:-(?P<post_n1>[0-9]+))|(?:[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?))?
    (?P<dev>[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>[0-9]+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
    \s*$""", re.VERBOSE | re.IGNORECASE)

_PRE_RANK = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}


def pep440_key(text: str) -> Tuple[Any, ...]:
    """A sort key equal to ``packaging.version.Version``'s ordering; ValueError if not PEP 440."""
    match = _PEP440.match(text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"{text!r} is not a PEP 440 version")
    release = [int(part) for part in match["release"].split(".")]
    while release and release[-1] == 0:
        release.pop()
    pre = post = dev = None
    if match["pre"]:
        pre = (_PRE_RANK[match["pre_l"].lower()], int(match["pre_n"] or 0))
    if match["post"]:
        post = int(match["post_n1"] or match["post_n2"] or 0)
    if match["dev"]:
        dev = int(match["dev_n"] or 0)
    if pre is None and post is None and dev is not None:
        pre_key: Tuple[int, ...] = (-1,)
    elif pre is None:
        pre_key = (3,)
    else:
        pre_key = pre
    post_key = (-1,) if post is None else (0, post)
    dev_key = (1,) if dev is None else (0, dev)
    local_key: Tuple[Tuple[int, Any], ...] = ()
    if match["local"]:
        local_key = tuple((1, int(part)) if part.isdigit() else (0, part.lower())
                          for part in re.split(r"[-_.]", match["local"]))
    return (int(match["epoch"] or 0), tuple(release), pre_key, post_key, dev_key, local_key)


# ---------------------------------------------------------------------------
# Check results
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
    id: str
    side: str
    status: str = PASS
    #: Each disagreement names both places; each source problem names the file and the pattern.
    problems: List[str] = field(default_factory=list)
    train: Dict[str, Any] = field(default_factory=dict)
    sources: List[Dict[str, str]] = field(default_factory=list)
    counted: bool = True

    def fail(self, message: str) -> None:
        self.status = FAIL
        self.problems.append(message)

    def block(self, message: str) -> None:
        if self.status != FAIL:
            self.status = BLOCKED
        self.problems.append(message)

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "side": self.side, "status": self.status, "counted": self.counted,
                "problems": list(self.problems), "train": dict(self.train), "sources": list(self.sources)}


@dataclass
class Context:
    train: Optional[Dict[str, Any]]
    train_path: Path
    train_error: Optional[str]
    roots: Dict[str, Optional[Path]]

    def value(self, key: str) -> Any:
        """``release-train.json``'s value at a dotted key; raises :class:`TrainProblem`."""
        if self.train is None:
            raise TrainProblem(f"{TRAIN_FILE} is unusable: {self.train_error}")
        node: Any = self.train
        for part in key.split("."):
            if not isinstance(node, Mapping) or part not in node:
                raise TrainProblem(f"{TRAIN_FILE} has no {key}")
            node = node[part]
        return node

    def string(self, key: str, shape: Optional["re.Pattern[str]"] = None) -> str:
        value = self.value(key)
        if not isinstance(value, str) or not value or (shape is not None and not shape.fullmatch(value)):
            raise TrainProblem(f"{TRAIN_FILE} {key} = {value!r} is not a valid value"
                               + (f" (expected {shape.pattern})" if shape is not None else ""))
        return value


def _train_name(key: str) -> str:
    return f"{TRAIN_FILE} {key}"


def compare(result: CheckResult, ctx: Context, items: Sequence[Tuple[Source, str, str]],
            normalize: Callable[[str], str] = lambda value: value) -> None:
    """Each ``(source, train key, expected value)``: every value the source names must equal it."""
    for source, key, expected in items:
        try:
            found = extract(ctx.roots, source)
        except SourceProblem as problem:
            result.fail(str(problem))
            continue
        for item in found:
            ok = normalize(item.value) == normalize(expected)
            result.sources.append({"source": item.source, "label": source.label, "value": item.value,
                                   "status": PASS if ok else FAIL})
            if not ok:
                result.fail(f"{_train_name(key)} is {expected!r}, but {item.source} ({source.label}) has "
                            f"{item.value!r}")


# ---------------------------------------------------------------------------
# The sources of each check
# ---------------------------------------------------------------------------

_ACP_ROUTER = "src/backend/routers/acp/__init__.py"
_PARTICIPANT_RELEASE = "src/research/study/agents/participant_release.py"
_APP_SERVICE = "src/main/kotlin/me/code4me/services/app/AppService.kt"
_AUTH_BRIDGE = "src/main/kotlin/me/code4me/services/agent/ManagedAuthBridge.kt"
_INSTALLER = "src/main/kotlin/me/code4me/services/agent/ManagedRuntimeInstaller.kt"
_EMBEDDED = "packaging/build_embedded_windows.py"

RELEASED_TAG_FILE = Source(SERVER, "e2e/chain/released-runtime-tag", r"^[ \t]*([^#\s][^#\n]*?)[ \t]*(?:#.*)?$",
                           "the released runtime tag (one non-comment line)", ALL)
DESCRIPTOR_MIN = Source(SERVER, _PARTICIPANT_RELEASE, r'^DESCRIPTOR_MIN_PLUGIN_VERSION = "([^"\n]*)"[ \t]*$',
                        "DESCRIPTOR_MIN_PLUGIN_VERSION")
SERVER_SEMVER = Source(SERVER, _PARTICIPANT_RELEASE, r'^SEMVER = r"([^"\n]+)"[ \t]*$',
                       "SEMVER, the plugin version shape the server accepts")

MANAGED_PROTOCOL_SERVER = (
    Source(SERVER, _ACP_ROUTER, r'^MANAGED_PROTOCOL_VERSION = "([^"\n]*)"[ \t]*$', "MANAGED_PROTOCOL_VERSION"),
    Source(SERVER, "src/code4me2_agent/runtime_auth.py", r'"managed_protocol_version": "([^"\n]*)"',
           "the runtime's grant request", ALL),
    Source(SERVER, "src/backend/acp_authorization.py", r'managed_protocol_version != "([^"\n]*)"',
           "the managed protocol a grant accepts"),
    Source(SERVER, _PARTICIPANT_RELEASE, r'"managed_protocol(?:_version)?": "([^"\n]*)"',
           "the managed protocol a release manifest declares", ALL),
    Source(SERVER, _PARTICIPANT_RELEASE, r'\.get\("managed_protocol_version"\) != "([^"\n]*)"',
           "the managed protocol a native release must declare"),
)
MANAGED_PROTOCOL_PLUGIN = (
    Source(PLUGIN, _APP_SERVICE, r'put\("managed_protocol_version", "([^"\n]*)"\)', "the plugin's grant request", ALL),
    Source(PLUGIN, _APP_SERVICE, r'if \("([^"\n]*)" !in versions\)', "the protocol the plugin needs the server to list"),
    Source(PLUGIN, _AUTH_BRIDGE, r'body\["managed_protocol_version"\]\?\.jsonPrimitive\?\.content != "([^"\n]*)"',
           "the protocol the auth bridge accepts"),
    Source(PLUGIN, _INSTALLER, r'const val SUPPORTED_MANAGED_PROTOCOL = "([^"\n]*)"', "SUPPORTED_MANAGED_PROTOCOL"),
)
SPOOL_PROTOCOL_SERVER = (
    Source(SERVER, "src/research/telemetry/ingestion/models.py",
           r'^class TelemetryBatchRequestV1\b(?:(?!^class )[\s\S])*?^[ \t]+protocol_version: str = "([^"\n]*)"',
           "TelemetryBatchRequestV1.protocol_version"),
)
SPOOL_PROTOCOL_PLUGIN = (
    Source(PLUGIN, "src/main/kotlin/me/code4me/research/spool/SpoolUploader.kt",
           r'const val PROTOCOL_VERSION: String = "([^"\n]*)"', "SpoolUploader.PROTOCOL_VERSION"),
)
RUNTIME_REPOSITORY_SERVER = Source(SERVER, "src/research/study/agents/manifest_import.py",
                                   r'^RUNTIME_RELEASE_REPOSITORY = \("([^"\n]*)", "([^"\n]*)"\)',
                                   "RUNTIME_RELEASE_REPOSITORY")
RUNTIME_OWNER_PLUGIN = Source(PLUGIN, _INSTALLER, r'const val RELEASE_OWNER = "([^"\n]*)"', "RELEASE_OWNER")
RUNTIME_NAME_PLUGIN = Source(PLUGIN, _INSTALLER, r'const val RELEASE_REPOSITORY = "([^"\n]*)"', "RELEASE_REPOSITORY")

E2E_WORKFLOW = ".github/workflows/e2e.yml"
GOOSE_VERSION = Source(SERVER, E2E_WORKFLOW, r'^[ \t]*GOOSE_VERSION:[ \t]*["\']?([^"\'\s#]+)["\']?', "GOOSE_VERSION",
                       ALL)
GOOSE_SHA256 = Source(SERVER, E2E_WORKFLOW, r'^[ \t]*GOOSE_SHA256:[ \t]*["\']?([^"\'\s#]+)["\']?', "GOOSE_SHA256",
                      ALL)
#: Literal release URLs (a URL built from ``GOOSE_VERSION`` has no literal version to compare).
GOOSE_URL = Source(SERVER, E2E_WORKFLOW, r'goose/releases/download/v([0-9][0-9A-Za-z.+-]*)/',
                   "a literal Goose release URL", ALL)

IDE_SYSTEM_NAME = (
    Source(SERVER, ".github/workflows/windows-chain.yml", r'^[ \t]*IDE_SYSTEM_NAME:[ \t]*["\']?([^"\'\s#]+)',
           "IDE_SYSTEM_NAME", ALL),
    Source(SERVER, "e2e/code4me_e2e/lanes.py", r'^CHAIN_IDE_SYSTEM_NAME = "([^"\n]*)"', "CHAIN_IDE_SYSTEM_NAME"),
    # Since the hardening merge (issue 08: --ide-version) the UI layer derives the sandbox's configuration
    # directory from its default IDE version, the first of SUPPORTED_IDE_VERSIONS (ui.ide_config_dir_name).
    Source(SERVER, "e2e/code4me_e2e/ui.py", r'^SUPPORTED_IDE_VERSIONS = \("([0-9]{4}\.[0-9]+)\.[0-9]+"',
           "the UI layer's default IDE version (major.minor), whose configuration directory is "
           "IntelliJIdea<major>.<minor>"),
)
IDE_PLATFORM_VERSION = Source(PLUGIN, "gradle.properties", r'^platformVersion[ \t]*=[ \t]*(\S+)[ \t]*$',
                              "platformVersion")

RUNTIME_BUILD_PYTHON = Source(SERVER, ".github/workflows/build-managed-runtime.yml",
                              r'^[ \t]*python-version:[ \t]*(.*?)[ \t]*$', "setup-python's python-version", ALL)
EMBED_MINOR = Source(SERVER, _EMBEDDED, r'^EMBED_VERSION = "([0-9]+\.[0-9]+)\.[0-9]+"[ \t]*$',
                     "EMBED_VERSION, the embeddable CPython (major.minor)")
PROXY_PYINSTALLER = Source(PLUGIN, "scripts/research-proxy-platforms.py", r'^PYINSTALLER_PYTHON = "([^"\n]*)"',
                           "PYINSTALLER_PYTHON")
PROXY_EMBEDDED = Source(PLUGIN, "scripts/research-proxy-platforms.py", r'^EMBEDDED_WINDOWS_PYTHON = "([^"\n]*)"',
                        "EMBEDDED_WINDOWS_PYTHON")
PLUGIN_BUILD_PYTHON = Source(PLUGIN, ".github/workflows/build-participant-plugin.yml",
                             r'^[ \t]*python-version:[ \t]*(.*?)[ \t]*$', "setup-python's python-version", ALL)
#: The proxy build job takes its Python from the platform matrix (research-proxy-platforms.py).
MATRIX_PYTHON = "${{ matrix.python }}"

#: The release manifest asset name, as the runtime build writes it.
RELEASE_MANIFEST_ASSET = Source(SERVER, ".github/workflows/build-managed-runtime.yml",
                                r'--output release-assets/([A-Za-z0-9._-]+\.json)', "the release manifest asset")


def _unquote(value: str) -> str:
    value = value.split(" #", 1)[0].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

_TRAIN_KEYS: Tuple[Tuple[str, Optional["re.Pattern[str]"]], ...] = (
    ("runtime_tag", TAG_SHAPE),
    ("min_plugin_version", None),
    ("managed_protocol_version", PROTOCOL_SHAPE),
    ("spool_protocol_version", PROTOCOL_SHAPE),
    ("runtime_repository", REPOSITORY_SHAPE),
    ("ide.platform_version", IDE_VERSION_SHAPE),
    ("ide.system_name", None),
    ("agents.goose.version", None),
    ("agents.goose.sha256", SHA256_SHAPE),
    ("python.runtime", PYTHON_MINOR_SHAPE),
    ("python.proxy.pyinstaller", PYTHON_MINOR_SHAPE),
    ("python.proxy.embedded_windows", PYTHON_MINOR_SHAPE),
)


def check_train_file(ctx: Context) -> CheckResult:
    result = CheckResult("train_file", FILE_SIDE, train={"path": str(ctx.train_path)})
    if ctx.train is None:
        result.fail(f"{TRAIN_FILE} is unusable: {ctx.train_error}")
        return result
    if ctx.train.get("schema") != SCHEMA:
        result.fail(f"{TRAIN_FILE} schema is {ctx.train.get('schema')!r}, expected {SCHEMA!r}")
    for key, shape in _TRAIN_KEYS:
        try:
            ctx.string(key, shape)
        except TrainProblem as problem:
            result.fail(str(problem))
    return result


def check_runtime_tag(ctx: Context) -> CheckResult:
    result = CheckResult("runtime_tag", SERVER)
    try:
        expected = ctx.string("runtime_tag", TAG_SHAPE)
    except TrainProblem as problem:
        result.fail(str(problem))
        return result
    result.train = {"key": "runtime_tag", "value": expected}
    try:
        found = extract(ctx.roots, RELEASED_TAG_FILE)
    except SourceProblem as problem:
        result.fail(f"{problem} (an empty or comment-only file names no released runtime)")
        return result
    if len(found) > 1:
        result.fail(f"{SERVER}/{RELEASED_TAG_FILE.path} names {len(found)} tags "
                    f"({', '.join(item.value for item in found)}); it must name exactly one")
    for item in found:
        shaped = bool(TAG_SHAPE.fullmatch(item.value))
        ok = shaped and item.value == expected
        result.sources.append({"source": item.source, "label": RELEASED_TAG_FILE.label, "value": item.value,
                               "status": PASS if ok else FAIL})
        if not shaped:
            result.fail(f"{item.source} names {item.value!r}, which is not a runtime tag ({TAG_SHAPE.pattern})")
        elif item.value != expected:
            result.fail(f"{_train_name('runtime_tag')} is {expected!r}, but {item.source} names {item.value!r}")
    return result


def check_min_plugin_version(ctx: Context) -> CheckResult:
    result = CheckResult("min_plugin_version", SERVER)
    try:
        minimum = ctx.string("min_plugin_version")
    except TrainProblem as problem:
        result.fail(str(problem))
        return result
    result.train = {"key": "min_plugin_version", "value": minimum}
    try:
        [semver] = extract(ctx.roots, SERVER_SEMVER)
        [floor] = extract(ctx.roots, DESCRIPTOR_MIN)
    except SourceProblem as problem:
        result.fail(str(problem))
        return result
    result.sources.append({"source": floor.source, "label": DESCRIPTOR_MIN.label, "value": floor.value,
                           "status": PASS})
    try:
        shape = re.compile(semver.value)
    except re.error as error:
        result.fail(f"{semver.source}: SEMVER does not compile ({error})")
        return result
    if not shape.fullmatch(minimum):
        result.fail(f"{_train_name('min_plugin_version')} {minimum!r} is not a version the server accepts "
                    f"(SEMVER at {semver.source})")
    try:
        minimum_key = pep440_key(minimum)
    except ValueError:
        result.fail(f"{_train_name('min_plugin_version')} {minimum!r} is not a version the server can compare "
                    "(PEP 440, as packaging.version.Version parses it)")
        return result
    try:
        floor_key = pep440_key(floor.value)
    except ValueError:
        result.sources[-1]["status"] = FAIL
        result.fail(f"{floor.source} DESCRIPTOR_MIN_PLUGIN_VERSION {floor.value!r} is not a PEP 440 version")
        return result
    if floor_key > minimum_key:
        result.sources[-1]["status"] = FAIL
        result.fail(f"{floor.source} DESCRIPTOR_MIN_PLUGIN_VERSION {floor.value!r} is above "
                    f"{_train_name('min_plugin_version')} {minimum!r}: a descriptor runtime published for that "
                    "minimum would be refused (PEP 440 ordering)")
    return result


def _compare_check(check_id: str, side: str, key: str, shape: Optional["re.Pattern[str]"],
                   sources: Sequence[Source], ctx: Context,
                   normalize: Callable[[str], str] = lambda value: value) -> CheckResult:
    result = CheckResult(check_id, side)
    try:
        expected = ctx.string(key, shape)
    except TrainProblem as problem:
        result.fail(str(problem))
        return result
    result.train = {"key": key, "value": expected}
    compare(result, ctx, [(source, key, expected) for source in sources], normalize)
    return result


def check_managed_protocol_server(ctx: Context) -> CheckResult:
    return _compare_check("managed_protocol.server", SERVER, "managed_protocol_version", PROTOCOL_SHAPE,
                          MANAGED_PROTOCOL_SERVER, ctx)


def check_managed_protocol_plugin(ctx: Context) -> CheckResult:
    return _compare_check("managed_protocol.plugin", PLUGIN, "managed_protocol_version", PROTOCOL_SHAPE,
                          MANAGED_PROTOCOL_PLUGIN, ctx)


def check_spool_protocol_server(ctx: Context) -> CheckResult:
    return _compare_check("spool_protocol.server", SERVER, "spool_protocol_version", PROTOCOL_SHAPE,
                          SPOOL_PROTOCOL_SERVER, ctx)


def check_spool_protocol_plugin(ctx: Context) -> CheckResult:
    return _compare_check("spool_protocol.plugin", PLUGIN, "spool_protocol_version", PROTOCOL_SHAPE,
                          SPOOL_PROTOCOL_PLUGIN, ctx)


def check_runtime_repository_server(ctx: Context) -> CheckResult:
    # GitHub compares owner and name case-insensitively; the server stores them lowercased.
    return _compare_check("runtime_repository.server", SERVER, "runtime_repository", REPOSITORY_SHAPE,
                          (RUNTIME_REPOSITORY_SERVER,), ctx, normalize=str.lower)


def check_runtime_repository_plugin(ctx: Context) -> CheckResult:
    result = CheckResult("runtime_repository.plugin", PLUGIN)
    try:
        expected = ctx.string("runtime_repository", REPOSITORY_SHAPE)
    except TrainProblem as problem:
        result.fail(str(problem))
        return result
    result.train = {"key": "runtime_repository", "value": expected}
    try:
        [owner] = extract(ctx.roots, RUNTIME_OWNER_PLUGIN)
        [name] = extract(ctx.roots, RUNTIME_NAME_PLUGIN)
    except SourceProblem as problem:
        result.fail(str(problem))
        return result
    value = f"{owner.value}/{name.value}"
    ok = value.lower() == expected.lower()
    where = f"{owner.source} + {name.source}"
    result.sources.append({"source": where, "label": "RELEASE_OWNER/RELEASE_REPOSITORY", "value": value,
                           "status": PASS if ok else FAIL})
    if not ok:
        result.fail(f"{_train_name('runtime_repository')} is {expected!r}, but {where} "
                    f"(RELEASE_OWNER/RELEASE_REPOSITORY) has {value!r}")
    return result


def check_goose(ctx: Context) -> CheckResult:
    result = CheckResult("goose", SERVER)
    try:
        version = ctx.string("agents.goose.version")
        digest = ctx.string("agents.goose.sha256", SHA256_SHAPE)
    except TrainProblem as problem:
        result.fail(str(problem))
        return result
    result.train = {"key": "agents.goose", "value": {"version": version, "sha256": digest}}
    # The version may be a GOOSE_VERSION variable, a literal release URL, or both; at least one must exist.
    versions: List[Tuple[Source, Found]] = []
    missing: List[str] = []
    for source in (GOOSE_VERSION, GOOSE_URL):
        try:
            versions.extend((source, item) for item in extract(ctx.roots, source))
        except SourceProblem as problem:
            missing.append(str(problem))
    if not versions:
        for problem in missing:
            result.fail(problem)
    for source, item in versions:
        ok = item.value.lstrip("v") == version.lstrip("v")
        result.sources.append({"source": item.source, "label": source.label, "value": item.value,
                               "status": PASS if ok else FAIL})
        if not ok:
            result.fail(f"{_train_name('agents.goose.version')} is {version!r}, but {item.source} "
                        f"({source.label}) has {item.value!r}")
    compare(result, ctx, [(GOOSE_SHA256, "agents.goose.sha256", digest)], str.lower)
    return result


def check_ide_names_agree(ctx: Context) -> CheckResult:
    result = CheckResult("ide.names_agree", FILE_SIDE)
    try:
        version = ctx.string("ide.platform_version", IDE_VERSION_SHAPE)
        name = ctx.string("ide.system_name")
    except TrainProblem as problem:
        result.fail(str(problem))
        return result
    year, minor = IDE_VERSION_SHAPE.fullmatch(version).groups()
    derived = f"IntelliJIdea{year}.{minor}"
    result.train = {"key": "ide", "value": {"platform_version": version, "system_name": name}}
    if name != derived:
        result.fail(f"{_train_name('ide.system_name')} is {name!r}, but {_train_name('ide.platform_version')} "
                    f"{version!r} installs into {derived!r}")
    return result


def _ide_system_name(value: str) -> str:
    """``2026.2`` (a version's major.minor) -> ``IntelliJIdea2026.2``; a directory name stays as it is."""
    return f"IntelliJIdea{value}" if re.fullmatch(r"[0-9]{4}\.[0-9]+", value) else value


def check_ide_system_name(ctx: Context) -> CheckResult:
    return _compare_check("ide.system_name", SERVER, "ide.system_name", None, IDE_SYSTEM_NAME, ctx,
                          normalize=_ide_system_name)


def check_ide_platform_version(ctx: Context) -> CheckResult:
    return _compare_check("ide.platform_version", PLUGIN, "ide.platform_version", IDE_VERSION_SHAPE,
                          (IDE_PLATFORM_VERSION,), ctx)


def check_python_runtime(ctx: Context) -> CheckResult:
    result = CheckResult("python.runtime", SERVER)
    try:
        runtime = ctx.string("python.runtime", PYTHON_MINOR_SHAPE)
    except TrainProblem as problem:
        result.fail(str(problem))
        return result
    result.train = {"key": "python.runtime", "value": runtime}
    compare(result, ctx, [(RUNTIME_BUILD_PYTHON, "python.runtime", runtime),
                          (EMBED_MINOR, "python.runtime", runtime)], _unquote)
    return result


def check_python_proxy(ctx: Context) -> CheckResult:
    result = CheckResult("python.proxy", PLUGIN)
    try:
        pyinstaller = ctx.string("python.proxy.pyinstaller", PYTHON_MINOR_SHAPE)
        embedded = ctx.string("python.proxy.embedded_windows", PYTHON_MINOR_SHAPE)
    except TrainProblem as problem:
        result.fail(str(problem))
        return result
    result.train = {"key": "python.proxy", "value": {"pyinstaller": pyinstaller, "embedded_windows": embedded}}
    compare(result, ctx, [(PROXY_PYINSTALLER, "python.proxy.pyinstaller", pyinstaller),
                          (PROXY_EMBEDDED, "python.proxy.embedded_windows", embedded),
                          (EMBED_MINOR, "python.proxy.embedded_windows", embedded)])
    try:
        found = extract(ctx.roots, PLUGIN_BUILD_PYTHON)
    except SourceProblem as problem:
        result.fail(str(problem))
        return result
    allowed = {MATRIX_PYTHON, pyinstaller, embedded}
    for item in found:
        value = _unquote(item.value)
        ok = value in allowed
        result.sources.append({"source": item.source, "label": PLUGIN_BUILD_PYTHON.label, "value": value,
                               "status": PASS if ok else FAIL})
        if not ok:
            result.fail(f"{_train_name('python.proxy')} allows {pyinstaller!r} (PyInstaller) and {embedded!r} "
                        f"(embedded Windows), but {item.source} sets up Python {value!r}")
    if not any(_unquote(item.value) == MATRIX_PYTHON for item in found):
        result.fail(f"{PLUGIN}/{PLUGIN_BUILD_PYTHON.path}: no proxy build takes `python-version: {MATRIX_PYTHON}` "
                    "(the platform matrix of scripts/research-proxy-platforms.py)")
    return result


#: Offline checks in report order: (id, check, whose checkout it reads).
CHECKS: Tuple[Tuple[str, Callable[[Context], CheckResult], str], ...] = (
    ("train_file", check_train_file, FILE_SIDE),
    ("runtime_tag", check_runtime_tag, SERVER),
    ("min_plugin_version", check_min_plugin_version, SERVER),
    ("managed_protocol.server", check_managed_protocol_server, SERVER),
    ("managed_protocol.plugin", check_managed_protocol_plugin, PLUGIN),
    ("spool_protocol.server", check_spool_protocol_server, SERVER),
    ("spool_protocol.plugin", check_spool_protocol_plugin, PLUGIN),
    ("runtime_repository.server", check_runtime_repository_server, SERVER),
    ("runtime_repository.plugin", check_runtime_repository_plugin, PLUGIN),
    ("goose", check_goose, SERVER),
    ("ide.names_agree", check_ide_names_agree, FILE_SIDE),
    ("ide.system_name", check_ide_system_name, SERVER),
    ("ide.platform_version", check_ide_platform_version, PLUGIN),
    ("python.runtime", check_python_runtime, SERVER),
    ("python.proxy", check_python_proxy, PLUGIN),
)
ONLINE_CHECK_ID = "runtime_release.online"


# ---------------------------------------------------------------------------
# The online check (candidate lane only)
# ---------------------------------------------------------------------------

#: ``(url, headers, timeout) -> (status, response headers, body)``; raises OSError when unreachable.
Opener = Callable[[str, Mapping[str, str], float], Tuple[int, Mapping[str, str], bytes]]


def urllib_opener(url: str, headers: Mapping[str, str], timeout: float) -> Tuple[int, Mapping[str, str], bytes]:
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https host
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()) if error.headers else {}, error.read() or b""


def check_runtime_release_online(ctx: Context, opener: Optional[Opener] = None,
                                 environ: Optional[Mapping[str, str]] = None) -> CheckResult:
    """``runtime_tag`` is a release of ``runtime_repository`` with the release manifest asset.

    ``GITHUB_TOKEN`` (when set) is sent as the bearer and appears nowhere else: not in the
    result, and every message is scrubbed of it in case an error echoes a header.
    """
    token = ((os.environ if environ is None else environ).get(TOKEN_VARIABLE) or "").strip()
    try:
        result = _check_runtime_release_online(ctx, opener, token)
    except Exception as error:  # noqa: BLE001 - a crashing check is a failed check, never a pass
        result = CheckResult(ONLINE_CHECK_ID, ONLINE_SIDE)
        result.fail(f"the check crashed: {type(error).__name__}: {error}")
    result.train["authenticated"] = bool(token)
    if token:
        result.problems = [problem.replace(token, "***") for problem in result.problems]
        result.sources = [{key: str(value).replace(token, "***") for key, value in item.items()}
                          for item in result.sources]
    return result


def _check_runtime_release_online(ctx: Context, opener: Optional[Opener], token: str) -> CheckResult:
    result = CheckResult("runtime_release.online", ONLINE_SIDE)
    try:
        tag = ctx.string("runtime_tag", TAG_SHAPE)
        repository = ctx.string("runtime_repository", REPOSITORY_SHAPE)
    except TrainProblem as problem:
        result.fail(str(problem))
        return result
    result.train = {"key": "runtime_tag", "value": tag, "runtime_repository": repository,
                    "authenticated": bool(token)}
    try:
        [asset] = extract(ctx.roots, RELEASE_MANIFEST_ASSET)
    except SourceProblem as problem:
        result.fail(str(problem))
        return result
    url = f"{GITHUB_API}/repos/{repository}/releases/tags/{urllib.parse.quote(tag, safe='')}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT,
               "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        status, response_headers, body = (opener or urllib_opener)(url, headers, ONLINE_TIMEOUT_SECONDS)
    except (OSError, ValueError) as error:
        result.block(f"GET {url} failed: {type(error).__name__}: {error}")
        return result
    lowered = {str(name).lower(): str(value) for name, value in (response_headers or {}).items()}
    if status == 404:
        result.sources.append({"source": url, "label": "the GitHub release", "value": "HTTP 404", "status": FAIL})
        result.fail(f"{_train_name('runtime_tag')} is {tag!r}, but {repository} has no release with that tag "
                    f"(GET {url} answered 404)")
        return result
    if status != 200:
        result.sources.append({"source": url, "label": "the GitHub release", "value": f"HTTP {status}",
                               "status": BLOCKED})
        if status == 429 or (status == 403 and lowered.get("x-ratelimit-remaining") == "0"):
            result.block(f"GET {url}: GitHub's {'' if token else 'unauthenticated '}rate limit is exhausted "
                         f"(HTTP {status}); run it again later")
        else:
            result.block(f"GET {url} answered HTTP {status}; the release could not be read")
        return result
    result.sources.append({"source": url, "label": "the GitHub release", "value": "HTTP 200", "status": PASS})
    try:
        release = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        result.block(f"GET {url} answered HTTP 200 without JSON")
        return result
    if not isinstance(release, Mapping) or release.get("tag_name") != tag:
        result.fail(f"GET {url} answered a release whose tag_name is "
                    f"{release.get('tag_name') if isinstance(release, Mapping) else None!r}, not {tag!r}")
        return result
    if release.get("draft"):
        result.fail(f"{repository} release {tag} is still a draft")
    names = [item.get("name") for item in release.get("assets") or [] if isinstance(item, Mapping)]
    result.sources.append({"source": f"{repository} release {tag}", "label": "release assets",
                           "value": ", ".join(str(name) for name in names) or "(none)",
                           "status": PASS if asset.value in names else FAIL})
    if asset.value not in names:
        result.fail(f"{repository} release {tag} carries no {asset.value} (the release manifest {asset.source} "
                    "writes); participants' plugins could not verify it")
    return result


# ---------------------------------------------------------------------------
# Running the lint
# ---------------------------------------------------------------------------

_DEFAULT = object()


def default_plugin_root() -> Optional[Path]:
    root = paths.WORKSPACE_ROOT
    return root / PLUGIN if root is not None and (root / PLUGIN).is_dir() else None


def load_train(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not path.is_file():
        return None, f"{path} not found"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return None, f"{path} is not readable JSON ({type(error).__name__}: {error})"
    if not isinstance(document, dict):
        return None, f"{path} is not a JSON object"
    return document, None


def lint(*, train_path: Optional[Path] = None, server_root: Optional[Path] = None, plugin_root: Any = _DEFAULT,
         server_only: bool = False, online: bool = False, opener: Optional[Opener] = None) -> Dict[str, Any]:
    """Run every check and return the report document (see :data:`REPORT_SCHEMA`)."""
    server_root = Path(server_root) if server_root is not None else paths.E2E_DIR.parent
    plugin_root = default_plugin_root() if plugin_root is _DEFAULT else plugin_root
    plugin_root = Path(plugin_root) if plugin_root is not None else None
    if plugin_root is not None and not plugin_root.is_dir():
        plugin_missing = f"the plugin checkout {plugin_root} does not exist"
        plugin_root = None
    else:
        plugin_missing = ("the plugin checkout (code4me2 next to code4me2-server) was not found; set "
                          "CODE4ME_E2E_WORKSPACE or --plugin-root, or pass --server-only")
    train_path = Path(train_path) if train_path is not None else server_root / TRAIN_FILE
    train, error = load_train(train_path)
    ctx = Context(train, train_path, error, {SERVER: server_root, PLUGIN: plugin_root})
    results: List[CheckResult] = []
    for check_id, check, side in CHECKS:
        if side == PLUGIN and (server_only or plugin_root is None):
            result = CheckResult(check_id, PLUGIN, counted=not server_only)
            result.block("not checked: --server-only" if server_only else plugin_missing)
            results.append(result)
            continue
        try:
            result = check(ctx)
        except Exception as error:  # noqa: BLE001 - a crashing check is a failed check, never a pass
            result = CheckResult(check_id, side)
            result.fail(f"the check crashed: {type(error).__name__}: {error}")
        result.id = check_id
        results.append(result)
    if online:
        results.append(check_runtime_release_online(ctx, opener))
    counted = [result for result in results if result.counted]
    if any(result.status == FAIL for result in counted):
        overall = FAIL
    elif any(result.status == BLOCKED for result in counted):
        overall = BLOCKED
    else:
        overall = PASS
    return {
        "schema": REPORT_SCHEMA,
        "train_file": str(train_path),
        "roots": {SERVER: str(server_root), PLUGIN: str(plugin_root) if plugin_root is not None else None},
        "server_only": server_only,
        "online": online,
        "result": overall,
        "ok": overall == PASS,
        "counts": {status: sum(1 for result in counted if result.status == status) for status in (PASS, FAIL, BLOCKED)},
        "checks": [result.to_dict() for result in results],
    }


def print_summary(document: Mapping[str, Any], stream: TextIO) -> None:
    print(f"release train: {document['train_file']}", file=stream)
    width = max(len(check["id"]) for check in document["checks"])
    for check in document["checks"]:
        status = check["status"] + ("" if check["counted"] else " (not counted)")
        if check["problems"]:
            for index, problem in enumerate(check["problems"]):
                label = f"{status:<8}" if index == 0 else " " * 8
                name = check["id"] if index == 0 else ""
                print(f"  {label} {name:<{width}}  {problem}", file=stream)
        else:
            sources = ", ".join(f"{item['source']}" for item in check["sources"][:3])
            more = len(check["sources"]) - 3
            print(f"  {status:<8} {check['id']:<{width}}  {sources}{f' (+{more} more)' if more > 0 else ''}",
                  file=stream)
    counts = document["counts"]
    print(f"result: {document['result']} ({counts[PASS]} passed, {counts[FAIL]} failed, {counts[BLOCKED]} blocked)",
          file=stream)


# ---------------------------------------------------------------------------
# The lane leg
# ---------------------------------------------------------------------------


def run_leg(ctx: Any) -> Any:
    """The ``release_train`` leg: the offline lint over both checkouts, report in the leg directory."""
    from . import lanes
    document = lint()
    report_path = Path(ctx.leg_dir) / lanes.LEGS["release_train"].report
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    checks = {check["id"]: check["status"] for check in document["checks"]}
    status = document["result"]
    problems = [f"{check['id']}: {check['problems'][0]}" for check in document["checks"]
                if check["counted"] and check["status"] != PASS and check["problems"]]
    reason = "; ".join(problems)
    return lanes.LegResult("release_train", status, reason, report=str(report_path), checks=checks)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m code4me_e2e.release_train",
        description="Check every source that repeats a pin of release-train.json against that file "
                    "(offline; file reads only unless --online).")
    parser.add_argument("--json", action="store_true", dest="as_json", help="print the report as JSON")
    parser.add_argument("--server-only", action="store_true",
                        help="check the server side only; the plugin-side checks are reported BLOCKED and not counted")
    parser.add_argument("--online", action="store_true",
                        help="also ask the public GitHub API whether runtime_tag is a release of runtime_repository "
                             "with the release manifest asset (candidate lane only; GITHUB_TOKEN, when set, is the "
                             "bearer)")
    parser.add_argument("--train", default=None, help=f"the release-train file (default: <server>/{TRAIN_FILE})")
    parser.add_argument("--server-root", default=None, help="the code4me2-server checkout (default: this one)")
    parser.add_argument("--plugin-root", default=None,
                        help="the code4me2 checkout (default: code4me2 next to code4me2-server)")
    return parser


def main(argv: Optional[Sequence[str]] = None, *, opener: Optional[Opener] = None,
         stream: Optional[TextIO] = None) -> int:
    args = build_parser().parse_args(argv)
    document = lint(train_path=Path(args.train) if args.train else None,
                    server_root=Path(args.server_root) if args.server_root else None,
                    plugin_root=Path(args.plugin_root) if args.plugin_root else _DEFAULT,
                    server_only=args.server_only, online=args.online, opener=opener)
    stream = stream or sys.stdout
    if args.as_json:
        print(json.dumps(document, indent=2), file=stream)
    else:
        print_summary(document, stream)
    return 0 if document["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
