"""Replay of the IDE spool uploader's wire protocol (issue 11, layers without an IDE).

Mirrors ``code4me2/src/main/kotlin/me/code4me/research/spool/SpoolUploader.kt``
(read, never imported):

* one ``POST /api/research/telemetry/batches`` per pass with
  ``{batch_id, protocol_version "1", telemetry_schema_version "1",
  session_capability, client_instance_id, events}`` in canonical JSON (sorted
  keys, compact separators), ``Accept: application/json``, no cookies: the
  route authenticates by the capability alone;
* at most ``DEFAULT_MAX_EVENTS_PER_BATCH`` (100) pending events per pass, in
  append order, one research session per batch;
* ``batch_id`` is ``UUID.nameUUIDFromBytes("code4me.batch.v1:" + sorted ids
  joined by "\\n")``: a retry of the same pending set reuses the batch id, so the
  server answers from its original receipt instead of storing twice;
* the response decides: ``accepted`` and ``duplicate`` ids are acknowledged
  (removed), permanently ``rejected`` ids are dropped and counted, ``retryable``
  ids stay; HTTP 401/403 stops the uploader (revoked); any other non-2xx, an
  unparseable acknowledgement or a transport error keeps everything and retries
  with capped exponential backoff and jitter (``RetryBackoff``: base 1 s, cap
  60 s; the replay takes compressed values so a scenario finishes in seconds).
"""
from __future__ import annotations

import hashlib
import http.client
import json
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import urlsplit

BATCHES_PATH = "/api/research/telemetry/batches"
DEFAULT_MAX_EVENTS_PER_BATCH = 100
PROTOCOL_VERSION = "1"
TELEMETRY_SCHEMA_VERSION = "1"
_BATCH_ID_DOMAIN = "code4me.batch.v1:"


def deterministic_batch_id(event_ids: Iterable[str]) -> str:
    """Java's ``UUID.nameUUIDFromBytes`` (MD5, version 3, no namespace) over the sorted ids."""
    seed = _BATCH_ID_DOMAIN + "\n".join(sorted(event_ids))
    return str(uuid.UUID(bytes=hashlib.md5(seed.encode("utf-8")).digest(), version=3))


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass
class UploadResult:
    """One pass, as ``SpoolUploadResult`` reports it."""

    attempted: bool
    batch_id: Optional[str] = None
    events: int = 0
    acknowledged: int = 0
    rejected: int = 0
    retryable: int = 0
    revoked: bool = False
    http_status: Optional[int] = None
    error: Optional[str] = None
    #: Permanent rejection reasons and their counts (never ids or payloads).
    rejected_reasons: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class ReplayUploader:
    """A pending queue drained exactly the way the IDE's uploader drains its spool."""

    base_url: str
    capability: Dict[str, Any]
    client_instance_id: str
    max_events_per_batch: int = DEFAULT_MAX_EVENTS_PER_BATCH
    timeout_seconds: float = 30.0
    pending: List[Dict[str, Any]] = field(default_factory=list)
    acknowledged_ids: List[str] = field(default_factory=list)
    rejected_ids: List[str] = field(default_factory=list)
    passes: List[UploadResult] = field(default_factory=list)
    revoked: bool = False

    def append(self, event: Dict[str, Any]) -> None:
        self.pending.append(event)

    def _window(self) -> List[Dict[str, Any]]:
        window = self.pending[: self.max_events_per_batch]
        if not window:
            return window
        # One research session per batch: the oldest session group goes first.
        first = window[0].get("research_session_id")
        return [event for event in window if event.get("research_session_id") == first]

    def upload_once(self) -> UploadResult:
        if self.revoked:
            return UploadResult(attempted=False, revoked=True)
        records = self._window()
        if not records:
            return UploadResult(attempted=False)
        ids = [str(event["event_id"]) for event in records]
        batch_id = deterministic_batch_id(ids)
        body = canonical_json({
            "batch_id": batch_id,
            "protocol_version": PROTOCOL_VERSION,
            "telemetry_schema_version": TELEMETRY_SCHEMA_VERSION,
            "session_capability": self.capability,
            "client_instance_id": self.client_instance_id,
            "events": records,
        })
        result = UploadResult(attempted=True, batch_id=batch_id, events=len(records))
        try:
            status, text = self._post(body)
        except (OSError, http.client.HTTPException) as error:
            result.retryable, result.error = len(records), f"transport: {type(error).__name__}"
            self.passes.append(result)
            return result
        result.http_status = status
        if status in (401, 403):
            self.revoked = result.revoked = True
            result.error = f"server refused the session capability (HTTP {status})"
        elif 200 <= status < 300:
            try:
                ack = json.loads(text)
                acknowledged = {str(item["event_id"]) for group in ("accepted", "duplicate")
                                for item in ack.get(group) or []}
                rejected = {str(item["event_id"]) for item in ack.get("rejected") or []}
                for item in ack.get("rejected") or []:
                    reason = str(item.get("reason") or "UNSPECIFIED")
                    result.rejected_reasons[reason] = result.rejected_reasons.get(reason, 0) + 1
                retryable = {str(item["event_id"]) for item in ack.get("retryable") or []}
            except (ValueError, TypeError, KeyError, AttributeError):
                result.retryable, result.error = len(records), f"unparseable acknowledgement (HTTP {status})"
            else:
                self.pending = [event for event in self.pending
                                if str(event["event_id"]) not in acknowledged | rejected]
                self.acknowledged_ids.extend(sorted(acknowledged))
                self.rejected_ids.extend(sorted(rejected))
                result.acknowledged, result.rejected, result.retryable = (
                    len(acknowledged), len(rejected), len(retryable))
        else:
            result.retryable, result.error = len(records), f"telemetry upload failed with HTTP {status}"
        self.passes.append(result)
        return result

    def drain(self, *, max_passes: int = 50, base_delay: float = 0.05, max_delay: float = 0.4,
              sleep: Callable[[float], None] = time.sleep, between: Optional[Callable[[], None]] = None,
              ) -> List[UploadResult]:
        """Upload until nothing is pending, retrying failed passes with backoff."""
        results: List[UploadResult] = []
        failures = 0
        for _ in range(max_passes):
            if not self.pending or self.revoked:
                break
            result = self.upload_once()
            results.append(result)
            if between is not None:
                between()
            if result.retryable and not result.acknowledged:
                failures += 1
                full = min(max_delay, base_delay * (2 ** (failures - 1)))
                sleep(full / 2 + random.random() * full / 2)
            else:
                failures = 0
        return results

    def _post(self, body: str):
        parts = urlsplit(self.base_url)
        connection = http.client.HTTPConnection(parts.hostname, parts.port or 80,
                                                timeout=self.timeout_seconds)
        try:
            connection.request("POST", BATCHES_PATH, body=body.encode("utf-8"), headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            })
            response = connection.getresponse()
            return response.status, response.read().decode("utf-8", errors="replace")
        finally:
            connection.close()
