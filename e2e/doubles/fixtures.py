"""The add-only library of error responses the doubles replay.

Layout::

    e2e/doubles/fixtures/<group>/<id>.json      one descriptor per response
    e2e/doubles/fixtures/<group>/<body file>    raw bodies a descriptor names
    e2e/doubles/fixtures/<group>/MANIFEST.sha256

A descriptor::

    {"id": "<file stem>",
     "status": 429,
     "headers": {"Content-Type": "application/json", "Retry-After": "7"},
     "body": {...} or "text",            # or "body_file": "<file in the group>"
     "provenance": {"kind": "captured" | "documented" | "constructed",
                    "source": "...", "date": "YYYY-MM-DD", "notes": "..."}}

``captured`` is a response copied from a real log (sanitised), ``documented``
follows the provider's published shape, ``constructed`` is written for a case
nobody has seen yet. The kind is part of the evidence: never label a body
``captured`` that was not.

The manifest lists every file of the group with its SHA-256. A file that is not
listed, a listed file that is gone, or a hash that differs makes :func:`load`
refuse the whole group, so a fixture cannot change silently. Fixtures are
add-only: to correct one, add a new id. ``python -m doubles.fixtures manifest
<group>`` appends the entries of new files and never rewrites an existing line.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

ROOT = Path(__file__).resolve().parent / "fixtures"
MANIFEST = "MANIFEST.sha256"
KINDS = ("captured", "documented", "constructed")


class FixtureError(RuntimeError):
    """The group on disk does not match its manifest or a descriptor is invalid."""


@dataclass(frozen=True)
class Fixture:
    id: str
    status: int
    headers: Tuple[Tuple[str, str], ...]
    body: bytes
    provenance: Mapping[str, str]

    def header(self, name: str) -> Optional[str]:
        for key, value in self.headers:
            if key.lower() == name.lower():
                return value
        return None


def _group_dir(group: str, root: Optional[Path] = None) -> Path:
    if not group or "/" in group or "\\" in group or group.startswith("."):
        raise FixtureError(f"invalid fixture group {group!r}")
    return (root or ROOT) / group


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _files(directory: Path) -> List[str]:
    if not directory.is_dir():
        return []
    return sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file() and path.name != MANIFEST and "__pycache__" not in path.parts
    )


def parse_manifest(text: str) -> Dict[str, str]:
    """``{relative file: sha256}`` from manifest text; malformed lines raise."""
    entries: Dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        digest, separator, name = line.partition("  ")
        if not separator or len(digest) != 64 or not name.strip() or name in entries:
            raise FixtureError(f"{MANIFEST} line {number} is malformed or repeats a file")
        entries[name] = digest
    return entries


def read_manifest(group: str, root: Optional[Path] = None) -> Dict[str, str]:
    path = _group_dir(group, root) / MANIFEST
    return parse_manifest(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _descriptor_problems(directory: Path, name: str) -> List[str]:
    try:
        raw = json.loads((directory / name).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return [f"{name}: not readable JSON ({error})"]
    if not isinstance(raw, dict):
        return [f"{name}: the descriptor must be a JSON object"]
    problems: List[str] = []
    if raw.get("id") != Path(name).stem or "/" in name:
        problems.append(f"{name}: id must equal the file stem and descriptors live at the group's top level")
    status = raw.get("status")
    if type(status) is not int or not 100 <= status <= 599:
        problems.append(f"{name}: status must be an HTTP status code")
    headers = raw.get("headers", {})
    if not isinstance(headers, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()):
        problems.append(f"{name}: headers must map strings to strings")
    if ("body" in raw) == ("body_file" in raw):
        problems.append(f"{name}: give exactly one of body and body_file")
    if "body_file" in raw:
        target = raw["body_file"]
        inside = isinstance(target, str) and target and ".." not in Path(target).parts and not Path(target).is_absolute()
        if not inside or not (directory / target).is_file():
            problems.append(f"{name}: body_file must name a file inside the group")
    provenance = raw.get("provenance")
    if (not isinstance(provenance, dict) or provenance.get("kind") not in KINDS
            or not str(provenance.get("source") or "").strip() or not str(provenance.get("date") or "").strip()):
        problems.append(f"{name}: provenance needs kind ({', '.join(KINDS)}), source and date")
    return problems


def verify(group: str, root: Optional[Path] = None) -> List[str]:
    """Everything wrong with the group on disk (empty: it matches its manifest)."""
    directory = _group_dir(group, root)
    try:
        manifest = read_manifest(group, root)
    except FixtureError as error:
        return [str(error)]
    present = _files(directory)
    problems = [f"{name}: not listed in {MANIFEST}" for name in present if name not in manifest]
    problems += [f"{name}: listed in {MANIFEST} but missing" for name in sorted(manifest) if name not in present]
    for name in present:
        if name in manifest and _sha256(directory / name) != manifest[name]:
            problems.append(f"{name}: content differs from {MANIFEST} (fixtures are add-only; add a new id)")
        if name.endswith(".json") and "/" not in name:
            problems += _descriptor_problems(directory, name)
    return problems


def load(group: str, root: Optional[Path] = None) -> Dict[str, Fixture]:
    """Every fixture of the group by id; refuses a group that fails :func:`verify`."""
    problems = verify(group, root)
    if problems:
        raise FixtureError(f"fixture group {group!r} is not usable: " + "; ".join(problems))
    directory = _group_dir(group, root)
    fixtures: Dict[str, Fixture] = {}
    for name in _files(directory):
        if not name.endswith(".json") or "/" in name:
            continue
        raw = json.loads((directory / name).read_text(encoding="utf-8"))
        if "body_file" in raw:
            body = (directory / raw["body_file"]).read_bytes()
        elif isinstance(raw["body"], str):
            body = raw["body"].encode("utf-8")
        else:
            body = json.dumps(raw["body"]).encode("utf-8")
        fixtures[raw["id"]] = Fixture(
            id=raw["id"], status=raw["status"], headers=tuple(sorted(raw.get("headers", {}).items())),
            body=body, provenance={str(k): str(v) for k, v in raw["provenance"].items()},
        )
    return fixtures


def get(ref: str, root: Optional[Path] = None) -> Fixture:
    """One fixture by ``<group>/<id>``."""
    group, separator, identifier = ref.partition("/")
    if not separator or not identifier:
        raise FixtureError(f"a fixture reference is <group>/<id>, got {ref!r}")
    fixtures = load(group, root)
    if identifier not in fixtures:
        raise FixtureError(f"unknown fixture {ref!r}; known: {', '.join(sorted(fixtures)) or 'none'}")
    return fixtures[identifier]


def committed_manifest(group: str, root: Optional[Path] = None) -> Optional[Dict[str, str]]:
    """The group's manifest at ``HEAD``, or None when it cannot be read (no Git, not committed)."""
    path = _group_dir(group, root) / MANIFEST
    try:
        top = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=30)
        if top.returncode != 0:
            return None
        relative = path.resolve().relative_to(Path(top.stdout.strip()).resolve()).as_posix()
        shown = subprocess.run(["git", "-C", str(path.parent), "show", f"HEAD:{relative}"],
                               capture_output=True, text=True, timeout=30)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if shown.returncode != 0:
        return None
    try:
        return parse_manifest(shown.stdout)
    except FixtureError:
        return None


def changed_since_commit(group: str, root: Optional[Path] = None) -> Optional[List[str]]:
    """Committed entries that were removed or changed (add-only rule); None when unknown."""
    committed = committed_manifest(group, root)
    if committed is None:
        return None
    current = read_manifest(group, root)
    return [name for name in sorted(committed) if current.get(name) != committed[name]]


def append_to_manifest(group: str, root: Optional[Path] = None) -> List[str]:
    """List the group's new files in the manifest; never touches an existing line."""
    directory = _group_dir(group, root)
    manifest = read_manifest(group, root)
    for name, digest in manifest.items():
        if not (directory / name).is_file() or _sha256(directory / name) != digest:
            raise FixtureError(f"{name}: differs from {MANIFEST}; fixtures are add-only, add a new id instead")
    added = [name for name in _files(directory) if name not in manifest]
    if added:
        with (directory / MANIFEST).open("a", encoding="utf-8", newline="\n") as handle:
            for name in added:
                handle.write(f"{_sha256(directory / name)}  {name}\n")
    return added


def main(argv: Optional[List[str]] = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 2 or arguments[0] not in ("manifest", "verify"):
        print("usage: python -m doubles.fixtures manifest|verify <group>", file=sys.stderr)
        return 2
    try:
        if arguments[0] == "manifest":
            for name in append_to_manifest(arguments[1]):
                print(f"added {name}")
        problems = verify(arguments[1])
    except FixtureError as error:
        print(str(error), file=sys.stderr)
        return 1
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
