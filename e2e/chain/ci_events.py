#!/usr/bin/env python3
"""Classify CodeIntegrity Operational events for ``appcontrol.ps1 report``.

``report`` dumps the events (``id``, ``time``, ``message``, ``xml``) to JSON and
runs this script, which decides whether App Control blocked a shipped file.

A 3076/3077 event names two paths: the process that loaded something and the
file it loaded ("Code Integrity determined that a process (<process>) attempted
to load <file> that did not meet ..."). Only the *file* says what was blocked:
the ``.pyd`` negative control is loaded by the runtime's own launcher, so its
3077 names the runtime root as the process while the blocked file is under the
controls directory. The file comes from the event's ``File Name`` data field,
or from the message when the XML has no such field.

Exit status: 0 when no 3077 blocks a file under ``--root``, 1 when one does,
2 on bad input. Standard library only (it runs on the runner's own Python).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

BLOCKED = 3077
AUDITED = 3076
SIGNATURE_INFO = 3089
POLICY_LOADED = 3099
SHIPPED, CONTROL, OTHER = "shipped", "control", "other"

FILE_KEYS = ("File Name", "FileName", "File_Name")
PROCESS_KEYS = ("Process Name", "ProcessName", "Process_Name")
_MESSAGE = re.compile(
    r"process\s*\((?P<process>[^)]*)\)\s*attempted to load\s+(?P<file>.+?)\s+that did not meet",
    re.IGNORECASE | re.DOTALL,
)
_DEVICE = re.compile(r"^\\device\\[^\\]+", re.IGNORECASE)
_DRIVE = re.compile(r"^[a-z]:", re.IGNORECASE)


def volume_relative(path: str) -> str:
    """``C:\\x``, ``\\Device\\HarddiskVolume3\\x`` and ``\\\\?\\C:\\x`` all become ``\\x`` (lower case).

    Event paths name the volume device, not the drive letter, so roots and files
    are compared without either.
    """
    text = path.strip().strip('"').replace("/", "\\")
    for prefix in ("\\\\?\\", "\\??\\"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    if text.upper().startswith("GLOBALROOT\\"):
        text = text[len("GLOBALROOT"):]
    text = _DEVICE.sub("", text)
    text = _DRIVE.sub("", text)
    return text.rstrip("\\").lower()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def event_data(xml_text: str) -> Dict[str, str]:
    """``EventData``/``UserData`` leaves: ``<Data Name="k">v</Data>`` as ``k``, other leaves by tag."""
    data: Dict[str, str] = {}
    if not xml_text:
        return data
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return data
    for section in root:
        if _local(section.tag) not in ("EventData", "UserData"):
            continue
        for element in section.iter():
            if element is section or len(element):
                continue
            key = element.get("Name") if _local(element.tag) == "Data" else _local(element.tag)
            if key:
                data[key] = (element.text or "").strip()
    return data


def _first(data: Dict[str, str], keys: Sequence[str]) -> Optional[str]:
    for key in keys:
        if data.get(key):
            return data[key]
    return None


def _contains(path: str, directory: str) -> bool:
    return bool(directory) and (path == directory or (directory + "\\") in path)


def classify(record: Dict[str, Any], roots: Sequence[str], controls: Optional[str]) -> Dict[str, Any]:
    """One event with its blocked file, its loader, and a class (shipped/control/other)."""
    data = event_data(str(record.get("xml") or ""))
    message = str(record.get("message") or "")
    file_name = _first(data, FILE_KEYS)
    process = _first(data, PROCESS_KEYS)
    source = "xml" if file_name else None
    if not file_name:
        match = _MESSAGE.search(message)
        if match:
            file_name, process, source = match.group("file"), process or match.group("process"), "message"
    normalized_roots = [volume_relative(root) for root in roots]
    normalized_controls = volume_relative(controls) if controls else ""
    if file_name:
        blocked = volume_relative(file_name)
        if any(_contains(blocked, root) for root in normalized_roots):
            kind = SHIPPED
        elif _contains(blocked, normalized_controls):
            kind = CONTROL
        else:
            kind = OTHER
    else:
        # Neither field nor message names the file: judge the whole message, but
        # a message naming the controls directory is a negative control's block.
        source = "unparsed"
        text = volume_relative(message)
        if normalized_controls and (normalized_controls + "\\") in text:
            kind = CONTROL
        elif any(root and (root + "\\") in text for root in normalized_roots):
            kind = SHIPPED
        else:
            kind = OTHER
    try:
        event_id = int(record.get("id"))
    except (TypeError, ValueError):
        event_id = -1
    return {
        "id": event_id,
        "time": record.get("time"),
        "class": kind,
        "file": file_name,
        "process": process,
        "file_source": source,
        "message": message,
        "data": data,
    }


def classify_all(records: Iterable[Dict[str, Any]], roots: Sequence[str], controls: Optional[str]) -> List[Dict[str, Any]]:
    return [classify(record, roots, controls) for record in records]


def offending(events: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """3077 (enforced block) on a file under the runtime or proxy root."""
    return [event for event in events if event["id"] == BLOCKED and event["class"] == SHIPPED]


def summary_lines(events: Sequence[Dict[str, Any]], roots: Sequence[str]) -> List[str]:
    counts: Dict[int, int] = {}
    for event in events:
        counts[event["id"]] = counts.get(event["id"], 0) + 1
    lines = [f"CodeIntegrity events: {len(events)} "
             f"({', '.join(f'{key}: {value}' for key, value in sorted(counts.items())) or 'none'})"]
    for event in events:
        if event["id"] in (BLOCKED, AUDITED):
            lines.append(f"  {event['id']} {event['class']:<7} file={event['file']} process={event['process']} "
                         f"[{event['file_source']}] at {event['time']}")
        elif event["id"] == POLICY_LOADED:
            lines.append(f"  {event['id']} policy {event['data'].get('PolicyNameBuffer') or event['data'].get('PolicyName') or ''} "
                         f"at {event['time']}")
    controls = sum(1 for event in events if event["id"] == BLOCKED and event["class"] == CONTROL)
    lines.append(f"3077 on negative controls (expected blocks): {controls}")
    bad = offending(events)
    if bad:
        for event in bad:
            lines.append(f"::error::3077 on a shipped file: {event['file']} (loaded by {event['process']})")
    else:
        lines.append(f"No 3077 event blocks a file under: {', '.join(roots) or '(no roots given)'}")
    return lines


def load_records(path: Path) -> List[Dict[str, Any]]:
    document = json.loads(path.read_text(encoding="utf-8-sig") or "[]")
    if isinstance(document, dict):
        document = [document]
    if not isinstance(document, list) or not all(isinstance(item, dict) for item in document):
        raise ValueError("expected a JSON list of event objects")
    return document


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--events", required=True, type=Path, help="JSON list of {id, time, message, xml}.")
    parser.add_argument("--root", action="append", default=[], help="Runtime or proxy root (repeatable).")
    parser.add_argument("--controls", help="Directory holding the negative controls (expected blocks).")
    parser.add_argument("--out", type=Path, help="Write the classified events here (JSON).")
    args = parser.parse_args(argv)
    roots = [root for root in args.root if root and volume_relative(root)]
    if len(roots) != len([root for root in args.root if root]):
        print("ci_events: ignoring a root that is a whole volume", file=sys.stderr)
    try:
        records = load_records(args.events)
    except (OSError, ValueError) as error:
        print(f"ci_events: cannot read {args.events}: {error}", file=sys.stderr)
        return 2
    events = classify_all(records, roots, args.controls)
    for line in summary_lines(events, roots):
        print(line)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(events, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return 1 if offending(events) else 0


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
