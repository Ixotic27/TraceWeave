"""Lifecycle manager for explicitly started local live sources."""
import sqlite3
import time

from .file_tail import FileTailSource
from .live_ingest import LiveIngestRejected, LiveIngestor
from .syslog_tcp import TCPIngestServer


class LiveSourceManager:
    def __init__(self, engine):
        self.engine = engine
        self.ingestor = LiveIngestor(engine)
        self._active = {}
        self._errors = {}
        self._last_listener_status = {}

    @staticmethod
    def _source_id(value):
        if not isinstance(value, str) or not value.strip() or len(value) > 128:
            raise ValueError("Live source ID must be 1..128 characters")
        return value

    @staticmethod
    def _source_name(value):
        if (
            not isinstance(value, str)
            or not value.strip()
            or value != value.strip()
            or len(value) > 100
        ):
            raise ValueError("Source name must be 1..100 characters")
        return value

    def _config(self, source_id):
        source_id = self._source_id(source_id)
        row = next(
            (item for item in self.engine.live_source_configs() if item["source_id"] == source_id),
            None,
        )
        if row is None:
            raise ValueError("Live source configuration was not found")
        return row

    def _check_registration(self, source_id, kind, source_name):
        existing = next(
            (item for item in self.engine.live_source_configs() if item["source_id"] == source_id),
            None,
        )
        if existing and existing["kind"] != kind:
            raise ValueError("Live source ID is already configured for a different source kind")
        if existing and existing["config"]["source_name"] != source_name:
            raise ValueError("Live source ID is already configured with a different source name")
        state = self.engine.live_source_state(source_id)
        if state and state["source_name"] != source_name:
            raise ValueError("Live source ID is already registered with a different source name")

    def start_file(self, source_id, source_name, path, start_at_end=True):
        source_id = self._source_id(source_id)
        source_name = self._source_name(source_name)
        if not isinstance(path, str) or not path.strip() or len(path) > 2048:
            raise ValueError("File path must be 1..2048 characters")
        if type(start_at_end) is not bool:
            raise ValueError("start_at_end must be true or false")
        if source_id in self._active:
            raise RuntimeError("Live source is already started")
        self._check_registration(source_id, "file", source_name)

        source = FileTailSource(
            self.ingestor,
            source_id,
            source_name,
            path,
            start_at_end=start_at_end,
            max_records_per_poll=64,
        )
        config = {
            "source_name": source_name,
            "path": str(source.path),
            "start_at_end": start_at_end,
        }
        self.engine.save_live_source_config(source_id, "file", config)
        self._active[source_id] = source
        self._errors.pop(source_id, None)
        return self._status_for(source_id, "file", config, source)

    def start_tcp(self, source_id, source_name, host="127.0.0.1", port=1514, framing="auto"):
        source_id = self._source_id(source_id)
        source_name = self._source_name(source_name)
        if not isinstance(host, str) or not host.strip() or len(host) > 255:
            raise ValueError("TCP bind address must be 1..255 characters")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("TCP syslog port must be between 0 and 65535")
        if framing not in ("auto", "newline", "octet-counted"):
            raise ValueError("framing must be auto, newline, or octet-counted")
        if source_id in self._active:
            raise RuntimeError("Live source is already started")
        self._check_registration(source_id, "tcp", source_name)

        listener = TCPIngestServer(
            self.ingestor,
            source_id,
            source_name,
            host=host,
            port=port,
            framing=framing,
        )
        listener.start()
        actual_host, actual_port = listener.address[:2]
        config = {
            "source_name": source_name,
            "host": host,
            "port": actual_port,
            "framing": framing,
        }
        try:
            self.engine.save_live_source_config(source_id, "tcp", config)
        except (ValueError, sqlite3.Error):
            listener.close()
            raise
        self._active[source_id] = listener
        self._errors.pop(source_id, None)
        self._last_listener_status[source_id] = listener.status()
        result = self._status_for(source_id, "tcp", config, listener)
        result["bound_address"] = {"host": actual_host, "port": actual_port}
        return result

    def start_saved(self, source_id):
        row = self._config(source_id)
        config = row["config"]
        if row["kind"] == "file":
            return self.start_file(
                source_id,
                config["source_name"],
                config["path"],
                config.get("start_at_end", True),
            )
        return self.start_tcp(
            source_id,
            config["source_name"],
            config["host"],
            config["port"],
            config["framing"],
        )

    def stop(self, source_id):
        source_id = self._source_id(source_id)
        runtime = self._active.get(source_id)
        if runtime is None:
            raise RuntimeError("Live source is already stopped")

        if isinstance(runtime, TCPIngestServer):
            runtime.close()
            deadline = time.monotonic() + 5
            while True:
                runtime.drain_pending()
                status = runtime.status()
                if status["active_connections"] == 0 and not (
                    status.get("ingestion") or {}
                ).get("pending", 0):
                    self._last_listener_status[source_id] = status
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("TCP source stopped accepting data but did not drain within 5 seconds")
                time.sleep(0.01)

        del self._active[source_id]
        self._errors.pop(source_id, None)
        return self.sources()

    def rebase_file(self, source_id, start_at_end=True):
        source_id = self._source_id(source_id)
        if type(start_at_end) is not bool:
            raise ValueError("start_at_end must be true or false")
        row = self._config(source_id)
        if row["kind"] != "file":
            raise ValueError("Only file-tail sources can be rebased")
        runtime = self._active.get(source_id)
        if runtime is None:
            config = row["config"]
            runtime = FileTailSource(
                self.ingestor,
                source_id,
                config["source_name"],
                config["path"],
                start_at_end=config.get("start_at_end", True),
                max_records_per_poll=64,
            )
            self._active[source_id] = runtime
        if not isinstance(runtime, FileTailSource):
            raise ValueError("Only file-tail sources can be rebased")
        result = runtime.rebase(start_at_end=start_at_end)
        self._errors.pop(source_id, None)
        return result

    def tick(self):
        for source_id, runtime in list(self._active.items()):
            if isinstance(runtime, FileTailSource):
                if runtime.status()["state"] == "error":
                    continue
                try:
                    runtime.poll_once()
                except (LiveIngestRejected, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError) as exc:
                    self._errors[source_id] = str(exc)
            else:
                try:
                    runtime.drain_pending()
                    self._last_listener_status[source_id] = runtime.status()
                    self._errors.pop(source_id, None)
                except (LiveIngestRejected, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError) as exc:
                    self._errors[source_id] = str(exc)

    def _status_for(self, source_id, kind, config, runtime=None):
        metrics = next(
            (item for item in self.ingestor.status() if item["source_id"] == source_id),
            {
                "received": 0,
                "retained": 0,
                "rejected": 0,
                "duplicates": 0,
                "quarantined": 0,
                "pending": 0,
                "pending_bytes": 0,
                "last_error": None,
            },
        )
        result = {
            "source_id": source_id,
            "kind": kind,
            "source_name": config["source_name"],
            "config": config,
            "status": "stopped",
            "counters": metrics,
            "last_error": self._errors.get(source_id),
            "details": None,
        }
        if isinstance(runtime, FileTailSource):
            result["details"] = runtime.status()
            result["status"] = "error" if runtime.status()["state"] == "error" else "running"
            result["last_error"] = result["last_error"] or runtime.status()["last_error"]
        elif isinstance(runtime, TCPIngestServer):
            result["details"] = runtime.status()
            result["status"] = "running" if runtime.status()["running"] else "error"
            result["last_error"] = result["last_error"] or runtime.status()["last_error"]
        elif kind == "tcp":
            result["details"] = self._last_listener_status.get(source_id)
            result["last_error"] = result["last_error"] or (
                result["details"] or {}
            ).get("last_error")
        return result

    def sources(self):
        active = self._active
        return [
            self._status_for(
                row["source_id"],
                row["kind"],
                row["config"],
                active.get(row["source_id"]),
            )
            for row in self.engine.live_source_configs()
        ]

    def stop_all(self):
        errors = []
        for source_id in list(self._active):
            try:
                self.stop(source_id)
            except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
                errors.append(f"{source_id}: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))

    def clear(self):
        self.stop_all()
        self._errors.clear()
        self._last_listener_status.clear()
