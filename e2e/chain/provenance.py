#!/usr/bin/env python3
"""Where every shipped PE file comes from: Authenticode-signed, or a byte-identical PyPI wheel file.

Standard library only; runs before any App Control policy is enforced.

``list-pe --root <label>=<dir> ... --out <file>``
    Every PE file (``MZ`` header with a ``PE\\0\\0`` signature, whatever its
    extension) under the roots, one absolute path per line (UTF-8). PowerShell
    (``appcontrol.ps1 signatures``) reads the list and records each file's
    Authenticode status, because only Windows can verify a signature.

``check --root <label>=<dir> ... --signatures <json> --wheels <dir> --out <json>
[--embeddable <zip> --embeddable-sha256 <hex>] [--pin-dir <dir>]``
    Joins every PE file with its signature record and with the PE members of
    the wheels in ``--wheels`` (downloaded by pip from the exact pins of the lock
    files) and of the python.org embeddable package (checked against the
    SHA-256 the runtime build pins). Verdicts:

    * ``signed``: status ``Valid`` and the signer certificate has not expired;
    * ``wheel``: unsigned, byte-identical (SHA-256) to a file in one of the wheels
      (or in the embeddable package);
    * ``signed-expired``: ``Valid``, but the signer certificate has expired, so an
      App Control policy with "Revoked Expired As Unsigned" (the Smart App Control
      template) treats it as unsigned; it must be byte-identical to a file in the
      embeddable package or a wheel.

    Anything else fails: an unsigned (or expired-signed) PE that matches no
    archive file, or a PE with no signature record. ``--pin-dir`` receives one
    copy of each distinct ``wheel``/``signed-expired`` file (renamed to
    ``.dll``/``.exe`` so ConfigCI's scanner sees it) for the pinned hash rules,
    plus ``pins.json`` naming the archive each one came from.

Exit status: 0 when every PE file is accounted for, 1 when one is not, 2 on bad input.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import shutil
import struct
import sys
import zipfile
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Sequence, Tuple

SIGNED, WHEEL, EXPIRED, UNMATCHED, NO_RECORD = "signed", "wheel", "signed-expired", "unmatched", "no-signature-record"
PINNED_VERDICTS = (WHEEL, EXPIRED)
VALID = "Valid"
PIN_MANIFEST = "pins.json"
#: Extensions ConfigCI's file scanner recognises; other PE files are pinned as .dll.
SCANNABLE = (".dll", ".exe")


def is_pe_header(head: bytes, read_at: Optional[Any] = None) -> bool:
    """``MZ`` plus ``PE\\0\\0`` at ``e_lfanew``. ``read_at(offset, n)`` reads beyond ``head``."""
    if len(head) < 0x40 or head[:2] != b"MZ":
        return False
    offset = struct.unpack_from("<I", head, 0x3C)[0]
    if offset + 4 <= len(head):
        return head[offset:offset + 4] == b"PE\0\0"
    if read_at is None or offset > 64 * 1024 * 1024:
        return False
    return read_at(offset, 4) == b"PE\0\0"


def is_pe_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            head = stream.read(4096)

            def read_at(offset: int, size: int) -> bytes:
                stream.seek(offset)
                return stream.read(size)

            return is_pe_header(head, read_at)
    except OSError:
        return False


def sha256_stream(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return sha256_stream(stream)


def parse_roots(values: Sequence[str]) -> List[Tuple[str, Path]]:
    roots = []
    for value in values:
        label, separator, directory = value.partition("=")
        if not separator or not label or not directory:
            raise ValueError(f"--root needs <label>=<dir>, got {value!r}")
        roots.append((label, Path(os.path.abspath(directory))))
    return roots


def pe_files(roots: Sequence[Tuple[str, Path]]) -> List[Tuple[str, Path]]:
    found = []
    for label, root in roots:
        for current, directories, files in os.walk(root):
            directories.sort()
            for name in sorted(files):
                path = Path(current) / name
                if is_pe_file(path):
                    found.append((label, path))
    return found


def path_key(path: str) -> str:
    """Windows paths compare case-insensitively and with either separator."""
    return os.path.normpath(path).replace("/", "\\").lower()


def load_signatures(path: Path) -> Dict[str, Dict[str, Any]]:
    document = json.loads(path.read_text(encoding="utf-8-sig") or "[]")
    if isinstance(document, dict):
        document = [document]
    if not isinstance(document, list):
        raise ValueError("expected a JSON list of signature records")
    records = {}
    for item in document:
        if isinstance(item, dict) and item.get("path"):
            records[path_key(str(item["path"]))] = item
    return records


def archive_index(archives: Sequence[Path]) -> Tuple[Dict[str, List[Dict[str, str]]], List[Dict[str, Any]]]:
    """``sha256 -> [{wheel, member}]`` for every PE member of each archive, and the archives."""
    index: Dict[str, List[Dict[str, str]]] = {}
    inventory: List[Dict[str, Any]] = []
    for archive_path in archives:
        members = 0
        with zipfile.ZipFile(archive_path) as archive:
            for info in archive.infolist():
                if info.is_dir() or info.file_size < 0x40:
                    continue
                with archive.open(info) as stream:
                    head = stream.read(4096)
                if not head.startswith(b"MZ"):
                    continue
                data = archive.read(info)
                if not is_pe_header(data):
                    continue
                digest = hashlib.sha256(data).hexdigest()
                index.setdefault(digest, []).append({"wheel": archive_path.name, "member": info.filename})
                members += 1
        inventory.append({"wheel": archive_path.name, "sha256": sha256_file(archive_path), "pe_members": members})
    return index, inventory


def wheel_index(wheels: Path) -> Tuple[Dict[str, List[Dict[str, str]]], List[Dict[str, Any]]]:
    return archive_index(sorted(wheels.glob("*.whl")))


def certificate_expired(record: Optional[Dict[str, Any]], now: Optional[_dt.datetime] = None) -> bool:
    """Whether the signer certificate's NotAfter (ISO-8601, from ``signatures``) lies in the past."""
    raw = str((record or {}).get("not_after") or "")
    if not raw:
        return False
    text = raw.strip().replace("Z", "+00:00")
    if "." in text:
        head, _, tail = text.partition(".")
        digits = "".join(ch for ch in tail if ch.isdigit())
        zone = tail[len(digits):]
        text = f"{head}.{digits[:6].ljust(6, '0')}{zone}"
    try:
        moment = _dt.datetime.fromisoformat(text)
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_dt.timezone.utc)
    return moment < (now or _dt.datetime.now(_dt.timezone.utc))


def classify(label: str, root: Path, path: Path, signatures: Dict[str, Dict[str, Any]],
             index: Dict[str, List[Dict[str, str]]]) -> Dict[str, Any]:
    digest = sha256_file(path)
    record = signatures.get(path_key(str(path)))
    status = str(record.get("status")) if record else None
    matches = index.get(digest, [])
    entry: Dict[str, Any] = {
        "root": label,
        "relative": path.relative_to(root).as_posix(),
        "path": str(path),
        "sha256": digest,
        "size": path.stat().st_size,
        "signature_status": status,
        "signer": (record or {}).get("signer"),
        "wheel": matches[0]["wheel"] if matches else None,
        "wheel_member": matches[0]["member"] if matches else None,
    }
    entry["certificate_not_after"] = (record or {}).get("not_after")
    if record is None:
        entry["verdict"] = NO_RECORD
    elif status == VALID and not certificate_expired(record):
        entry["verdict"] = SIGNED
    elif matches:
        entry["verdict"] = EXPIRED if status == VALID else WHEEL
    else:
        entry["verdict"] = UNMATCHED
    return entry


def check(roots: Sequence[Tuple[str, Path]], signatures: Dict[str, Dict[str, Any]], wheels: Path,
          extra_archives: Sequence[Path] = ()) -> Dict[str, Any]:
    index, inventory = archive_index(sorted(wheels.glob("*.whl")) + list(extra_archives))
    root_paths = dict(roots)
    files = [classify(label, root_paths[label], path, signatures, index) for label, path in pe_files(roots)]
    counts: Dict[str, int] = {}
    for entry in files:
        counts[entry["verdict"]] = counts.get(entry["verdict"], 0) + 1
    return {
        "roots": {label: str(root) for label, root in roots},
        "wheels": inventory,
        "counts": counts,
        "files": files,
        "ok": bool(files) and not any(entry["verdict"] in (UNMATCHED, NO_RECORD) for entry in files),
    }


def pin_name(index: int, entry: Dict[str, Any]) -> str:
    name = Path(entry["relative"]).name
    if Path(name).suffix.lower() not in SCANNABLE:
        name += ".dll"
    return f"{index:03d}-{name}"


def write_pins(result: Dict[str, Any], pin_dir: Path) -> List[Dict[str, Any]]:
    """One copy per distinct wheel-identical file, and ``pins.json`` describing them."""
    if pin_dir.exists():
        shutil.rmtree(pin_dir)
    pin_dir.mkdir(parents=True)
    pins: Dict[str, Dict[str, Any]] = {}
    for entry in result["files"]:
        if entry["verdict"] not in PINNED_VERDICTS:
            continue
        pin = pins.get(entry["sha256"])
        if pin is None:
            pin = {
                "file": pin_name(len(pins), entry),
                "sha256": entry["sha256"],
                "wheel": entry["wheel"],
                "wheel_member": entry["wheel_member"],
                "verdict": entry["verdict"],
                "shipped": [],
            }
            shutil.copyfile(entry["path"], pin_dir / pin["file"])
            pins[entry["sha256"]] = pin
        pin["shipped"].append(f"{entry['root']}:{entry['relative']}")
    listing = list(pins.values())
    (pin_dir / PIN_MANIFEST).write_text(json.dumps(listing, indent=1) + "\n", encoding="utf-8")
    return listing


def summary_lines(result: Dict[str, Any]) -> List[str]:
    counts = result["counts"]
    lines = [f"PE files: {sum(counts.values())} ({', '.join(f'{k}: {v}' for k, v in sorted(counts.items()))}); "
             f"wheels indexed: {len(result['wheels'])}"]
    per_wheel: Dict[str, int] = {}
    for entry in result["files"]:
        if entry["verdict"] == WHEEL:
            per_wheel[entry["wheel"]] = per_wheel.get(entry["wheel"], 0) + 1
        elif entry["verdict"] == EXPIRED:
            lines.append(f"  signed, but the signer certificate expired {entry['certificate_not_after']}; byte-identical "
                         f"to {entry['wheel']}: {entry['root']}:{entry['relative']}")
    for wheel, count in sorted(per_wheel.items()):
        lines.append(f"  unsigned, byte-identical to {wheel}: {count} file(s)")
    for entry in result["files"]:
        if entry["verdict"] in (UNMATCHED, NO_RECORD):
            lines.append(f"::error::{entry['verdict']}: {entry['root']}:{entry['relative']} sha256 {entry['sha256']} "
                         f"(signature {entry['signature_status']})")
    lines.append("provenance: OK - every shipped PE file is signed with a current certificate or an unmodified "
                 "file of a locked wheel or the pinned embeddable package"
                 if result["ok"] else "provenance: FAILED")
    return lines


def embed_pin(assembler_source: str) -> Tuple[str, str]:
    """``(EMBED_VERSION, EMBED_SHA256)`` as packaging/build_embedded_windows.py pins them."""
    import re

    version = re.search(r'^EMBED_VERSION = "([0-9][0-9A-Za-z.]*)"', assembler_source, re.M)
    digest = re.search(r'^EMBED_SHA256 = "([0-9a-f]{64})"', assembler_source, re.M)
    if not version or not digest:
        raise ValueError("EMBED_VERSION / EMBED_SHA256 not found")
    return version.group(1), digest.group(1)


def lookup(provenance: Optional[Dict[str, Any]], path: str) -> Optional[Dict[str, Any]]:
    """The provenance entry of ``path`` (any case, either separator), or None."""
    if not provenance:
        return None
    wanted = path_key(path)
    for entry in provenance.get("files", []):
        if path_key(entry["path"]) == wanted:
            return entry
    return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="provenance.py", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    pin = commands.add_parser("embed-pin", help="print the embeddable version and SHA-256 the assembler pins")
    pin.add_argument("--assembler", type=Path, required=True)
    listing = commands.add_parser("list-pe")
    listing.add_argument("--root", action="append", required=True)
    listing.add_argument("--out", type=Path, required=True)
    checking = commands.add_parser("check")
    checking.add_argument("--root", action="append", required=True)
    checking.add_argument("--signatures", type=Path, required=True)
    checking.add_argument("--wheels", type=Path, required=True)
    checking.add_argument("--out", type=Path, required=True)
    checking.add_argument("--pin-dir", type=Path)
    checking.add_argument("--embeddable", type=Path, help="python.org embeddable package the runtime was built from")
    checking.add_argument("--embeddable-sha256", help="its pinned SHA-256 (required with --embeddable)")
    args = parser.parse_args(argv)
    if args.command == "embed-pin":
        try:
            print(*embed_pin(args.assembler.read_text(encoding="utf-8")))
        except (OSError, ValueError) as error:
            print(f"provenance: {error}", file=sys.stderr)
            return 2
        return 0
    try:
        roots = parse_roots(args.root)
    except ValueError as error:
        print(f"provenance: {error}", file=sys.stderr)
        return 2
    if args.command == "list-pe":
        found = pe_files(roots)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text("".join(f"{path}\n" for _, path in found), encoding="utf-8")
        print(f"{len(found)} PE files under {', '.join(f'{label}={root}' for label, root in roots)}")
        return 0 if found else 2
    try:
        signatures = load_signatures(args.signatures)
    except (OSError, ValueError) as error:
        print(f"provenance: cannot read {args.signatures}: {error}", file=sys.stderr)
        return 2
    if not args.wheels.is_dir() or not any(args.wheels.glob("*.whl")):
        print(f"provenance: no wheels in {args.wheels}", file=sys.stderr)
        return 2
    extra: List[Path] = []
    if args.embeddable is not None:
        expected = (args.embeddable_sha256 or "").strip().lower()
        actual = sha256_file(args.embeddable) if args.embeddable.is_file() else None
        if not expected or actual != expected:
            print(f"provenance: {args.embeddable} has SHA-256 {actual}, expected the pin {expected or '(none given)'}",
                  file=sys.stderr)
            return 2
        extra.append(args.embeddable)
    result = check(roots, signatures, args.wheels, extra)
    if args.pin_dir is not None:
        result["pins"] = write_pins(result, args.pin_dir)
        result["pin_dir"] = str(args.pin_dir)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    for line in summary_lines(result):
        print(line)
    if args.pin_dir is not None:
        print(f"pinned {len(result['pins'])} distinct archive-identical file(s) in {args.pin_dir}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
