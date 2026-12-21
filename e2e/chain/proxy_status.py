"""The research proxies' delivery status for one ``--status-file``, read the way the plugin reads it.

Since the plugin's repair of issue 15 (study-hardening run) every chat runs its own proxy, and
each proxy writes its own counters to ``<status file>.d/<random>.json`` (with its ``pid``); the
shared ``--status-file`` is their sum, rewritten at a proxy's start and end only, and its loss
counters never go down. The IDE folds the documents of proxies that ended into
``<status file>.d/folded.json``; ``legacy.json`` keeps the loss of a shared document written
before this scheme. ``write_intents_count`` / ``write_intents_failed_count`` appear once a chat
wrote a file (decision 09: ``POST /write-intent`` on the spool's loopback server).

Sources (read-only): ``telemetry_acp_proxy/main.py`` ``StatusReporter`` (``_SUMMED_STATUS_COUNTERS``,
``STATUS_SIDECAR_SUFFIX``), ``ResearchSessionManager.droppedTelemetryCount`` (the per-proxy
documents count when there are any, else the shared one) and ``ProxyDeliveryStatus.kt``
(``folded.json``, ``legacy.json``).

Since the final-review repairs (study-hardening evidence 22): after a proxy's first loss, later counts reach its own
document within :data:`PUBLISH_WINDOW_SECONDS` (one coalesced write per window), not on every event; the shutdown
write is final. A judge that reads a count right after an event waits :func:`settle` first. The publish lock
``<status file>.lock`` is an OS byte-range lock (byte 0) on a file that stays, possibly empty: it is never read,
judged or deleted here (it matches neither ``telemetry-status-*.json`` nor a ``.d/*.json`` document).

Standard library only: the chain and the harness both import it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SIDECAR_SUFFIX = ".d"
#: The proxy's coalesced status-write window (``main.py`` ``proxy-status-write`` timer, 0.25 s).
PUBLISH_WINDOW_SECONDS = 0.25


def settle(sleep=None) -> None:
    """Wait out one publish window and a margin, so a count of an event just past is in the documents."""
    import time
    (sleep or time.sleep)(PUBLISH_WINDOW_SECONDS * 3)
FOLDED = "folded.json"
LEGACY = "legacy.json"
LOSS = ("dropped_full", "dropped_error", "dropped_shutdown")
#: The counters the shared document sums over every proxy's document.
SUMMED = ("enqueued", "delivered", "dropped_full", "dropped_error", "dropped_shutdown", "spilled",
          "write_intents_count", "write_intents_failed_count")
#: Present only once a proxy reports them (``--spill-dir``; a chat that wrote a file).
OPTIONAL = ("spilled", "write_intents_count", "write_intents_failed_count")


def sidecar_directory(status_file: Path) -> Path:
    return Path(str(status_file) + SIDECAR_SUFFIX)


def sidecars(status_file: Path) -> List[Path]:
    """The per-proxy documents of ``status_file`` (``folded.json`` and ``legacy.json`` included), sorted."""
    directory = sidecar_directory(status_file)
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if path.name.endswith(".json") and path.is_file())


def _count(value: Any) -> Optional[int]:
    return value if type(value) is int and value >= 0 else None


def _read(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None  # a proxy removed its loss-free document, or the IDE folded it, meanwhile
    except (OSError, ValueError) as error:
        return None, f"{path.name} is unreadable: {type(error).__name__}: {error}"
    if not isinstance(document, dict):
        return None, f"{path.name} is not a JSON object"
    if _count(document.get("dropped")) is None:
        return None, f"{path.name} has no integer 'dropped'"
    return document, None


def read_status(status_file: Path) -> Dict[str, Any]:
    """The shared document, the per-proxy documents and their totals; ``problems`` lists what is unreadable.

    ``dropped`` is what the plugin shows: the sum over the per-proxy documents when there are any, else the
    shared document's. Counters are summed the same way; an optional counter is None when no document has it.
    """
    status_file = Path(status_file)
    problems: List[str] = []
    shared, problem = _read(status_file) if status_file.exists() else (None, f"no status document at {status_file.name}")
    if problem:
        problems.append(problem)
    documents: List[Dict[str, Any]] = []
    for path in sidecars(status_file):
        document, problem = _read(path)
        if problem:
            problems.append(problem)
        elif document is not None:
            documents.append(document)
    counted = documents if documents else ([shared] if shared is not None else [])
    totals: Dict[str, Optional[int]] = {}
    for key in ("dropped", *SUMMED):
        values = [_count(document.get(key)) for document in counted if key in document]
        totals[key] = sum(value or 0 for value in values) if values else (None if key in OPTIONAL else 0)
    return {"shared": shared, "documents": len(documents), "problems": problems, **totals,
            "shared_dropped": _count((shared or {}).get("dropped")), "shared_healthy": (shared or {}).get("healthy"),
            "pending": _count((shared or {}).get("pending"))}


def nothing_dropped(status_file: Path) -> Tuple[bool, str, Dict[str, Any]]:
    """``(ok, detail, counters)``: no proxy of this status file lost an event or failed a write-intent notice.

    The shared document must be readable (every proxy writes it at start) and healthy; every per-proxy document
    must be readable; ``dropped`` must be 0 in the shared document and summed over the per-proxy documents, and
    ``write_intents_failed_count`` 0 wherever it is reported (a write forwarded without an acknowledged notice).
    """
    status = read_status(status_file)
    counters = {key: status[key] for key in ("enqueued", "delivered", "dropped", *LOSS, "spilled", "pending",
                                             "write_intents_count", "write_intents_failed_count")}
    counters.update(documents=status["documents"], shared_dropped=status["shared_dropped"],
                    healthy=status["shared_healthy"])
    reasons = list(status["problems"])
    if status["shared"] is not None:
        if status["shared_dropped"] != 0:
            reasons.append(f"the shared document says dropped={status['shared_dropped']}")
        if status["shared_healthy"] is not True:
            reasons.append("the shared document is not healthy")
    if status["dropped"]:
        reasons.append(f"the proxies' documents say dropped={status['dropped']}")
    if status["write_intents_failed_count"]:
        reasons.append(f"write_intents_failed_count={status['write_intents_failed_count']}")
    detail = ", ".join(f"{key}={value}" for key, value in counters.items() if value is not None)
    if reasons:
        detail = "; ".join(reasons) + f" ({detail})"
    return not reasons, detail, counters


def status_files(root: Path) -> List[Path]:
    """Every shared status document (``telemetry-status-*.json``) under ``root``, never a per-proxy one."""
    return sorted(path for path in Path(root).rglob("telemetry-status-*.json")
                  if path.is_file() and not path.parent.name.endswith(".json" + SIDECAR_SUFFIX))
