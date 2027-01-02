"""Bounded handoff from live record sources to the SQLite-backed engine."""
import json
import math
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass


DEFAULT_MAX_PENDING_RECORDS = 256
DEFAULT_MAX_PENDING_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_RECORD_BYTES = 256 * 1024
MAX_ENGINE_RECORD_BYTES = 256 * 1024


class LiveIngestRejected(ValueError):
    """A source record cannot be accepted under the configured limits."""


@dataclass(frozen=True)
class PendingRecord:
    source_id: str
    source_name: str
    record_key: str
    raw: bytes
    checkpoint_json: str


class LiveIngestor:
    def __init__(
        self,
        engine,
        max_pending_records=DEFAULT_MAX_PENDING_RECORDS,
        max_pending_bytes=DEFAULT_MAX_PENDING_BYTES,
        max_record_bytes=DEFAULT_MAX_RECORD_BYTES,
    ):
        for name, value in (
            ("max_pending_records", max_pending_records),
            ("max_pending_bytes", max_pending_bytes),
            ("max_record_bytes", max_record_bytes),
        ):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if max_record_bytes > max_pending_bytes or max_record_bytes > MAX_ENGINE_RECORD_BYTES:
            raise ValueError("max_record_bytes exceeds the queue or engine storage limit")
        self.engine = engine
        self.max_pending_records = max_pending_records
        self.max_pending_bytes = max_pending_bytes
        self.max_record_bytes = max_record_bytes
        self._pending = deque()
        self._pending_bytes = 0
        self._lock = threading.Condition()
        self._sources = {}
        self._source_names = {}
        self._draining = False

    def _metrics(self, source_id):
        return self._sources.setdefault(source_id, {
            "received": 0,
            "retained": 0,
            "rejected": 0,
            "duplicates": 0,
            "quarantined": 0,
            "pending": 0,
            "pending_bytes": 0,
            "last_error": None,
        })

    def submit(self, source_id, source_name, record_key, raw, checkpoint, wait_timeout=None):
        if wait_timeout is not None and (
            type(wait_timeout) not in (int, float)
            or not math.isfinite(wait_timeout)
            or wait_timeout <= 0
        ):
            raise ValueError("wait_timeout must be a positive finite number")
        deadline = time.monotonic() + wait_timeout if wait_timeout is not None else None
        with self._lock:
            if isinstance(source_id, str) and source_id.strip() and len(source_id) <= 128:
                metrics = self._metrics(source_id)
                metrics["received"] += 1
            else:
                metrics = None

            try:
                if metrics is None:
                    raise LiveIngestRejected("Live source ID must be 1..128 characters")
                if (
                    not isinstance(source_name, str)
                    or not source_name.strip()
                    or source_name != source_name.strip()
                    or len(source_name) > 100
                ):
                    raise LiveIngestRejected("Source name must be 1..100 characters")
                if not isinstance(record_key, str) or not record_key.strip() or len(record_key) > 256:
                    raise LiveIngestRejected("Live record key must be 1..256 characters")
                if not isinstance(raw, (bytes, bytearray, memoryview)):
                    raise LiveIngestRejected("Records must be bytes-like")
                raw = bytes(raw)
                if not raw or len(raw) > self.max_record_bytes:
                    raise LiveIngestRejected(
                        f"Live record must be 1 byte to {self.max_record_bytes} bytes"
                    )
                checkpoint_json = json.dumps(
                    checkpoint, separators=(",", ":"), allow_nan=False
                )
                if len(checkpoint_json.encode("utf-8")) > 8192:
                    raise LiveIngestRejected("Live source checkpoint exceeds 8 KiB")
                registered_name = self._source_names.get(source_id)
                if registered_name is not None and registered_name != source_name:
                    raise LiveIngestRejected(
                        "Live source ID is already registered with a different source name"
                    )
                while (
                    len(self._pending) >= self.max_pending_records
                    or self._pending_bytes + len(raw) > self.max_pending_bytes
                ):
                    if deadline is None:
                        raise LiveIngestRejected("Live ingestion queue is full")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise LiveIngestRejected("Timed out waiting for live-ingestion queue capacity")
                    self._lock.wait(remaining)
                    registered_name = self._source_names.get(source_id)
                    if registered_name is not None and registered_name != source_name:
                        raise LiveIngestRejected(
                            "Live source ID is already registered with a different source name"
                        )
                registered_name = self._source_names.get(source_id)
                if registered_name is not None and registered_name != source_name:
                    raise LiveIngestRejected(
                        "Live source ID is already registered with a different source name"
                    )
            except LiveIngestRejected as exc:
                if metrics is not None:
                    metrics["rejected"] += 1
                    metrics["last_error"] = str(exc)
                raise
            except (TypeError, ValueError) as exc:
                message = f"Invalid live source checkpoint: {exc}"
                if metrics is not None:
                    metrics["rejected"] += 1
                    metrics["last_error"] = message
                raise LiveIngestRejected(message) from exc

            self._source_names[source_id] = source_name
            self._pending.append(PendingRecord(
                source_id, source_name, record_key, raw, checkpoint_json
            ))
            self._pending_bytes += len(raw)
            metrics["pending"] += 1
            metrics["pending_bytes"] += len(raw)
            metrics["last_error"] = None
            return {
                "accepted": True,
                "pending": metrics["pending"],
                "pending_bytes": metrics["pending_bytes"],
            }

    def drain(self, limit=None, source_id=None):
        if limit is None:
            limit = self.max_pending_records
        if type(limit) is not int or limit < 1:
            raise ValueError("Drain limit must be a positive integer")
        if source_id is not None and (
            not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 128
        ):
            raise ValueError("Live source ID must be 1..128 characters")

        outcomes = []
        with self._lock:
            if self._draining:
                raise RuntimeError("Live-ingestion queue is already being drained")
            self._draining = True

        try:
            while len(outcomes) < limit:
                with self._lock:
                    index = next(
                        (
                            index for index, pending in enumerate(self._pending)
                            if source_id is None or pending.source_id == source_id
                        ),
                        None,
                    )
                    if index is None:
                        break
                    item = self._pending[index]
                    metrics = self._metrics(item.source_id)
                try:
                    state = self.engine.live_source_state(item.source_id)
                    if state is not None and state["source_name"] != item.source_name:
                        with self._lock:
                            del self._pending[index]
                            self._pending_bytes -= len(item.raw)
                            metrics["pending"] -= 1
                            metrics["pending_bytes"] -= len(item.raw)
                            self._lock.notify_all()
                            metrics["rejected"] += 1
                            metrics["last_error"] = (
                                "Live source ID is already registered with a different source name"
                            )
                            error = metrics["last_error"]
                        outcomes.append({
                            "source_id": item.source_id,
                            "record_key": item.record_key,
                            "status": "rejected",
                            "error": error,
                        })
                        continue
                    result, duplicate = self.engine.ingest_live(
                        item.source_id,
                        item.source_name,
                        item.record_key,
                        item.raw,
                        json.loads(item.checkpoint_json),
                    )
                except (OSError, RuntimeError, sqlite3.Error, TypeError, ValueError) as exc:
                    with self._lock:
                        metrics["last_error"] = str(exc)
                    raise

                with self._lock:
                    if index >= len(self._pending) or self._pending[index] is not item:
                        raise RuntimeError("Live-ingestion queue order changed during drain")
                    del self._pending[index]
                    self._pending_bytes -= len(item.raw)
                    metrics["pending"] -= 1
                    metrics["pending_bytes"] -= len(item.raw)
                    self._lock.notify_all()
                    metrics["last_error"] = None
                    if duplicate:
                        metrics["duplicates"] += 1
                        status = "duplicate"
                    else:
                        metrics["retained"] += 1
                        if result["status"] == "quarantined":
                            metrics["quarantined"] += 1
                        status = "retained"
                outcomes.append({
                    "source_id": item.source_id,
                    "record_key": item.record_key,
                    "status": status,
                    "result": result,
                })
        finally:
            with self._lock:
                self._draining = False
        return outcomes

    def status(self):
        with self._lock:
            return [
                {"source_id": source_id, **metrics}
                for source_id, metrics in sorted(self._sources.items())
            ]
