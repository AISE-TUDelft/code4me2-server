"""Named assertions, the JSON report, and the evidence helpers they need."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import platform
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

PASS, FAIL, SKIP, INFO = "PASS", "FAIL", "SKIP", "INFO"
STATUSES = (PASS, FAIL, SKIP, INFO)
REPORT_SCHEMA = 1
#: The report's list of scenario chats (``Report.add_scenario``).
SCENARIOS_SECTION = "scenarios"
#: The report's recorded findings (``Report.add_finding``): wrong behaviour pinned as observed, not failed.
FINDINGS_SECTION = "findings"
#: The keys a finding record may carry (metadata only: never a prompt, a body or a credential).
FINDING_KEYS = ("id", "title", "severity", "where", "code", "cases")

ACP_SOURCE = Path(__file__).resolve().parents[1] / "code4me_e2e" / "acp.py"


@dataclass
class Assertion:
    name: str
    status: str
    detail: str = ""
    data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"name": self.name, "status": self.status, "detail": self.detail}
        if self.data:
            result["data"] = self.data
        return result


class Report:
    """Ordered named assertions plus free-form evidence sections."""

    def __init__(self) -> None:
        self.assertions: List[Assertion] = []
        self.sections: Dict[str, Any] = {}
        self.findings: List[Dict[str, Any]] = []
        self.started = time.time()

    def record(self, name: str, status: str, detail: str = "", **data: Any) -> Assertion:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        assertion = Assertion(name, status, detail, data)
        self.assertions.append(assertion)
        return assertion

    def check(self, name: str, ok: bool, detail: str = "", **data: Any) -> bool:
        self.record(name, PASS if ok else FAIL, detail, **data)
        return ok

    def skip(self, name: str, detail: str) -> None:
        self.record(name, SKIP, detail)

    def info(self, name: str, detail: str = "", **data: Any) -> None:
        self.record(name, INFO, detail, **data)

    def add_scenario(self, scenario_id: str, checks: Iterable[Tuple[str, bool, str, Mapping[str, Any]]], *,
                     model_requests: int, seconds: float, **extra: Any) -> Dict[str, Any]:
        """Record a scenario chat: each check as ``scenario.<id>.<check>`` and one ``scenarios`` entry."""
        rows = []
        for name, ok, detail, data in checks:
            full = f"scenario.{scenario_id}.{name}"
            self.check(full, ok, detail, **dict(data))
            rows.append({"name": full, "status": PASS if ok else FAIL, "detail": detail})
        entry = {"id": scenario_id, "status": FAIL if any(row["status"] == FAIL for row in rows) or not rows else PASS,
                 "checks": rows, "model_requests": model_requests, "seconds": round(seconds, 2), **extra}
        self.sections.setdefault(SCENARIOS_SECTION, []).append(entry)
        return entry

    def add_finding(self, finding: Mapping[str, Any]) -> Dict[str, Any]:
        """Record a finding (one per id; a second record of the same id adds its cases)."""
        record = {key: finding.get(key) for key in FINDING_KEYS}
        if not record["id"]:
            raise ValueError("a finding needs an id")
        known = next((item for item in self.findings if item["id"] == record["id"]), None)
        if known is None:
            record["cases"] = list(record["cases"] or [])
            self.findings.append(record)
            return record
        known["cases"] += [case for case in record["cases"] or [] if case not in known["cases"]]
        return known

    def status(self, name: str) -> Optional[str]:
        for assertion in reversed(self.assertions):
            if assertion.name == name:
                return assertion.status
        return None

    @property
    def failed(self) -> List[Assertion]:
        return [assertion for assertion in self.assertions if assertion.status == FAIL]

    @property
    def ok(self) -> bool:
        return not self.failed and any(assertion.status == PASS for assertion in self.assertions)

    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": REPORT_SCHEMA,
            "result": PASS if self.ok else FAIL,
            "host": host_facts(),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.started)),
            "duration_seconds": round(time.time() - self.started, 1),
            "assertions": [assertion.to_dict() for assertion in self.assertions],
            FINDINGS_SECTION: [dict(finding) for finding in self.findings],
            **self.sections,
        }

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temporary, path)

    def summary_lines(self) -> List[str]:
        width = max((len(assertion.name) for assertion in self.assertions), default=10)
        lines = [f"{assertion.status:<4}  {assertion.name:<{width}}  {assertion.detail}" for assertion in self.assertions]
        lines.append(f"chain result: {PASS if self.ok else FAIL} "
                     f"({sum(a.status == PASS for a in self.assertions)} passed, {len(self.failed)} failed, "
                     f"{sum(a.status == SKIP for a in self.assertions)} skipped)")
        return lines


def scenario_summary(document: Mapping[str, Any]) -> List[str]:
    """One line per scenario chat of a written report (empty when it ran none)."""
    entries = document.get(SCENARIOS_SECTION) or []
    if not entries:
        return []
    width = max(len(str(entry.get("id"))) for entry in entries)
    lines = []
    for entry in entries:
        failed = [str(check.get("name", "")).rsplit(".", 1)[-1] for check in entry.get("checks") or []
                  if check.get("status") == FAIL]
        lines.append(f"{entry.get('status', FAIL):<4}  {str(entry.get('id')):<{width}}  "
                     f"{entry.get('model_requests', 0):>2} model request(s)  {float(entry.get('seconds') or 0):6.2f}s"
                     + (f"  failed: {', '.join(failed)}" if failed else ""))
    passed = sum(entry.get("status") == PASS for entry in entries)
    lines.append(f"scenarios: {passed}/{len(entries)} passed, "
                 f"{sum(float(entry.get('seconds') or 0) for entry in entries):.2f}s in scenario turns")
    return lines


def findings_summary(document: Mapping[str, Any]) -> List[str]:
    """The recorded findings of a written report (empty when it has none): they pass, they are not fixed."""
    entries = document.get(FINDINGS_SECTION) or []
    if not entries:
        return []
    lines = [f"recorded findings ({len(entries)}; they do not fail the chain and stay open until the owner decides "
             "or they are fixed):"]
    for entry in entries:
        lines.append(f"  {entry.get('severity', '?'):<6} {entry.get('id')}: {entry.get('title')} "
                     f"[{', '.join(str(case) for case in entry.get('cases') or [])}]")
    return lines


def host_facts() -> Dict[str, Any]:
    facts: Dict[str, Any] = {
        "python": platform.python_version(),
        "python_machine": platform.machine(),
        "platform": sys.platform,
        "os": platform.platform(),
    }
    if os.name == "nt":  # pragma: no cover - Windows only
        facts["processor_architecture"] = os.environ.get("PROCESSOR_ARCHITECTURE")
        facts["long_paths_enabled"] = long_paths_enabled()
    return facts


def long_paths_enabled() -> Optional[int]:  # pragma: no cover - Windows only
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            value, _ = winreg.QueryValueEx(key, "LongPathsEnabled")
            return int(value)
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Evidence helpers
# ---------------------------------------------------------------------------


def tree_digest(root: Path) -> Dict[str, str]:
    """``relative path -> sha256`` for files, ``relative/ -> "dir"`` for directories."""
    entries: Dict[str, str] = {}
    for current, directories, files in os.walk(root):
        base = Path(current)
        for name in directories:
            entries[(base / name).relative_to(root).as_posix() + "/"] = "dir"
        for name in files:
            path = base / name
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            entries[path.relative_to(root).as_posix()] = digest.hexdigest()
    return entries


def tree_changes(before: Mapping[str, str], after: Mapping[str, str]) -> Dict[str, List[str]]:
    return {
        "added": sorted(set(after) - set(before)),
        "removed": sorted(set(before) - set(after)),
        "changed": sorted(name for name in set(before) & set(after) if before[name] != after[name]),
    }


def longest_path(root: Path) -> Dict[str, Any]:
    longest = ""
    count = 0
    for current, _, files in os.walk(root):
        for name in files:
            count += 1
            candidate = os.path.join(os.path.abspath(current), name)
            if len(candidate) > len(longest):
                longest = candidate
    return {"length": len(longest), "path": longest, "files": count}


def required_acp_event_counts(source: Path = ACP_SOURCE) -> Dict[str, int]:
    """``REQUIRED_ACP_EVENT_COUNTS`` read (not imported) from the harness."""
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    for node in tree.body:
        target = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target, value = node.target.id, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
        if target == "REQUIRED_ACP_EVENT_COUNTS" and value is not None:
            counts = ast.literal_eval(value)
            if isinstance(counts, dict) and all(isinstance(k, str) and isinstance(v, int) for k, v in counts.items()):
                return dict(counts)
    raise ValueError(f"REQUIRED_ACP_EVENT_COUNTS not found in {source}")


def event_counts(events: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for event in events:
        name = str(event.get("event_type"))
        counts[name] = counts.get(name, 0) + 1
    return dict(sorted(counts.items()))


def missing_events(counts: Mapping[str, int], required: Mapping[str, int]) -> Dict[str, Dict[str, int]]:
    return {
        name: {"required": minimum, "observed": counts.get(name, 0)}
        for name, minimum in required.items()
        if counts.get(name, 0) < minimum
    }


def excerpt(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def bounded_tail(path: Path, lines: int = 40) -> List[str]:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return content[-lines:]
