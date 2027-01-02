"""Conservative file-tail source with durable byte checkpoints."""
import hashlib
import os
import sqlite3
import stat
from pathlib import Path

from .live_ingest import LiveIngestRejected, LiveIngestor


class FileTailError(RuntimeError):
    """The file source cannot continue without an explicit operator decision."""


class FileTailSource:
    """Tail an LF-delimited file; call poll_once on the engine-owning thread."""

    def __init__(
        self,
        ingestor,
        source_id,
        source_name,
        path,
        start_at_end=True,
        max_read_bytes=256 * 1024,
        max_records_per_poll=256,
    ):
        if not isinstance(ingestor, LiveIngestor):
            raise TypeError("ingestor must be a LiveIngestor")
        if type(start_at_end) is not bool:
            raise ValueError("start_at_end must be true or false")
        if type(max_read_bytes) is not int or max_read_bytes < 1:
            raise ValueError("max_read_bytes must be a positive integer")
        if max_read_bytes > ingestor.max_pending_bytes:
            raise ValueError("max_read_bytes cannot exceed the ingestion queue byte limit")
        if type(max_records_per_poll) is not int or max_records_per_poll < 1:
            raise ValueError("max_records_per_poll must be a positive integer")
        self.ingestor = ingestor
        self.engine = ingestor.engine
        self.source_id = source_id
        self.source_name = source_name
        self.path = Path(path).expanduser().resolve()
        self.max_read_bytes = max_read_bytes
        self.max_records_per_poll = max_records_per_poll
        self._buffer = b""
        self._buffer_start = 0
        self._read_offset = 0
        self._discard_until_newline = False
        self._pending_line = None
        self._records_read = 0
        self._blank_lines_skipped = 0
        self._bytes_read = 0
        self._status = {
            "state": "ready",
            "source_id": source_id,
            "source_name": source_name,
            "path": str(self.path),
            "checkpoint_offset": 0,
            "partial_bytes": 0,
            "discarding_initial_fragment": False,
            "records_read": 0,
            "blank_lines_skipped": 0,
            "bytes_read": 0,
            "last_error": None,
            "last_warning": None,
        }

        state = self.engine.live_source_state(source_id)
        if state is None:
            file_stat = self._stat_file()
            offset = file_stat.st_size if start_at_end else 0
            discard = self._has_partial_tail(offset) if start_at_end else False
            checkpoint = self._checkpoint(file_stat, offset, 0, discard)
            state = self.engine.initialize_live_source(source_id, source_name, checkpoint)
            if start_at_end and offset:
                self._status["last_warning"] = (
                    "Started at end of file; existing bytes were intentionally skipped."
                )
                if discard:
                    self._status["last_warning"] += (
                        " The pre-existing incomplete final line will be discarded through its next newline."
                    )
        elif state["source_name"] != source_name:
            raise ValueError("Live source ID is already registered with a different source name")

        self._checkpoint_state = self._validate_checkpoint(state["checkpoint"])
        self._read_offset = self._checkpoint_state["offset"]
        self._buffer_start = self._read_offset
        self._discard_until_newline = self._checkpoint_state["discard_until_newline"]
        self._status["checkpoint_offset"] = self._read_offset
        self._status["discarding_initial_fragment"] = self._discard_until_newline

    def _stat_file(self):
        try:
            file_stat = self.path.stat()
        except OSError as exc:
            raise FileTailError(f"Cannot access file-tail source {self.path}: {exc}") from exc
        if not stat.S_ISREG(file_stat.st_mode):
            raise FileTailError(f"File-tail source is not a regular file: {self.path}")
        if not file_stat.st_ino:
            raise FileTailError("This filesystem does not provide a stable file identity")
        return file_stat

    @staticmethod
    def _identity(file_stat):
        return file_stat.st_dev, file_stat.st_ino

    def _checkpoint(self, file_stat, offset, generation, discard_until_newline):
        device, inode = self._identity(file_stat)
        return {
            "kind": "file-tail/1",
            "path": str(self.path),
            "device": device,
            "inode": inode,
            "offset": offset,
            "generation": generation,
            "discard_until_newline": discard_until_newline,
            "anchor": self._anchor_at(offset, (device, inode)),
        }

    @staticmethod
    def _validate_checkpoint(checkpoint):
        if not isinstance(checkpoint, dict) or checkpoint.get("kind") != "file-tail/1":
            raise FileTailError("Unsupported file-tail checkpoint")
        if (
            not isinstance(checkpoint.get("path"), str)
            or type(checkpoint.get("device")) is not int
            or type(checkpoint.get("inode")) is not int
            or type(checkpoint.get("offset")) is not int
            or checkpoint["offset"] < 0
            or type(checkpoint.get("generation")) is not int
            or checkpoint["generation"] < 0
            or type(checkpoint.get("discard_until_newline")) is not bool
            or not isinstance(checkpoint.get("anchor"), str)
            or len(checkpoint["anchor"]) != 64
        ):
            raise FileTailError("Invalid file-tail checkpoint")
        return dict(checkpoint)

    def _anchor_at(self, offset, expected_identity=None):
        start = max(0, offset - 4096)
        with self.path.open("rb") as stream:
            if expected_identity is not None and self._identity(os.fstat(stream.fileno())) != expected_identity:
                raise FileTailError("File was replaced while checkpointing")
            stream.seek(start)
            return hashlib.sha256(stream.read(offset - start)).hexdigest()

    def _has_partial_tail(self, offset):
        if offset == 0:
            return False
        with self.path.open("rb") as stream:
            stream.seek(offset - 1)
            return stream.read(1) != b"\n"

    def _check_current_file(self):
        file_stat = self._stat_file()
        checkpoint = self._checkpoint_state
        if checkpoint["path"] != str(self.path):
            raise FileTailError(
                "Configured path differs from its checkpoint; explicitly rebase the source"
            )
        if self._identity(file_stat) != (checkpoint["device"], checkpoint["inode"]):
            raise FileTailError(
                "File rotation or replacement detected; explicitly rebase the source"
            )
        if file_stat.st_size < max(checkpoint["offset"], self._read_offset):
            raise FileTailError(
                "File truncation detected; explicitly rebase the source before continuing"
            )
        if self._anchor_at(
            checkpoint["offset"],
            (checkpoint["device"], checkpoint["inode"]),
        ) != checkpoint["anchor"]:
            raise FileTailError(
                "File content before the checkpoint changed; explicitly rebase the source"
            )
        return file_stat

    def poll_once(self, max_records=None):
        if max_records is None:
            max_records = self.max_records_per_poll
        if type(max_records) is not int or max_records < 1:
            raise ValueError("max_records must be a positive integer")
        try:
            return self._poll_once(max_records)
        except (FileTailError, LiveIngestRejected, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError) as exc:
            self._status["state"] = "error"
            self._status["last_error"] = str(exc)
            raise

    def _poll_once(self, max_records):
        file_stat = self._check_current_file()
        before = self._records_read

        processed = 0
        if self._pending_line is not None:
            self._finish_pending_line()
            processed += 1
        processed += self._consume_complete_lines(max_records - processed)

        if processed < max_records and self._read_offset < file_stat.st_size:
            requested = min(self.max_read_bytes, file_stat.st_size - self._read_offset)
            if not self._discard_until_newline and b"\n" not in self._buffer:
                remaining = self.ingestor.max_record_bytes - len(self._buffer)
                if remaining <= 0:
                    raise FileTailError(
                        f"Unterminated record exceeds {self.ingestor.max_record_bytes} bytes"
                    )
                requested = min(requested, remaining)
            with self.path.open("rb") as stream:
                opened_stat = os.fstat(stream.fileno())
                if self._identity(opened_stat) != (
                    self._checkpoint_state["device"],
                    self._checkpoint_state["inode"],
                ):
                    raise FileTailError("File was replaced while it was being read")
                if opened_stat.st_size < self._read_offset:
                    raise FileTailError("File truncation detected while it was being read")
                stream.seek(self._read_offset)
                chunk = stream.read(requested)
            self._buffer += chunk
            self._read_offset += len(chunk)
            self._bytes_read += len(chunk)
            self._consume_complete_lines(max_records - processed)

        self._status.update(
            state="ready",
            checkpoint_offset=self._checkpoint_state["offset"],
            partial_bytes=len(self._buffer),
            discarding_initial_fragment=self._discard_until_newline,
            records_read=self._records_read,
            blank_lines_skipped=self._blank_lines_skipped,
            bytes_read=self._bytes_read,
            last_error=None,
        )
        return {
            "records_read": self._records_read - before,
            "checkpoint_offset": self._checkpoint_state["offset"],
            "partial_bytes": len(self._buffer),
        }

    def _consume_complete_lines(self, limit):
        processed = 0
        while True:
            if processed >= limit:
                return processed
            if self._discard_until_newline:
                delimiter = self._buffer.find(b"\n")
                if delimiter < 0:
                    self._buffer_start += len(self._buffer)
                    self._buffer = b""
                    return processed
                consumed = delimiter + 1
                self._buffer = self._buffer[consumed:]
                self._buffer_start += consumed
                self._discard_until_newline = False
                continue

            delimiter = self._buffer.find(b"\n")
            if delimiter < 0:
                if len(self._buffer) > self.ingestor.max_record_bytes:
                    raise FileTailError(
                        f"Unterminated record exceeds {self.ingestor.max_record_bytes} bytes"
                    )
                return processed

            end_in_buffer = delimiter + 1
            raw = self._buffer[:end_in_buffer]
            end_offset = self._buffer_start + end_in_buffer
            if not raw.strip():
                self._buffer = self._buffer[end_in_buffer:]
                self._buffer_start = end_offset
                self._blank_lines_skipped += 1
                continue

            file_stat = self._check_current_file()
            if file_stat.st_size < end_offset:
                raise FileTailError("File changed before the record could be checkpointed")
            checkpoint = self._checkpoint(
                file_stat,
                end_offset,
                self._checkpoint_state["generation"],
                False,
            )
            record_key = (
                f"file:{checkpoint['device']}:{checkpoint['inode']}:"
                f"{checkpoint['generation']}:{self._buffer_start}:{end_offset}"
            )
            self.ingestor.submit(
                self.source_id,
                self.source_name,
                record_key,
                raw,
                checkpoint,
            )
            self._pending_line = (record_key, checkpoint)
            self._buffer = self._buffer[end_in_buffer:]
            self._buffer_start = end_offset
            self._finish_pending_line()
            processed += 1

    def _finish_pending_line(self):
        record_key, checkpoint = self._pending_line
        outcomes = self.ingestor.drain(source_id=self.source_id)
        outcome = next(
            (item for item in outcomes if item["record_key"] == record_key),
            None,
        )
        if outcome is None:
            raise FileTailError("Queued file record was not drained")
        if outcome["status"] == "rejected":
            raise FileTailError(outcome["error"])
        self._checkpoint_state = checkpoint
        self._pending_line = None
        self._records_read += 1

    def rebase(self, start_at_end=True):
        if type(start_at_end) is not bool:
            raise ValueError("start_at_end must be true or false")
        if self._pending_line is not None:
            self._finish_pending_line()
        source_status = next(
            (
                row for row in self.ingestor.status()
                if row["source_id"] == self.source_id
            ),
            None,
        )
        if source_status and source_status["pending"]:
            raise FileTailError("Drain pending source records before rebasing")

        file_stat = self._stat_file()
        offset = file_stat.st_size if start_at_end else 0
        generation = self._checkpoint_state["generation"] + 1
        discard = self._has_partial_tail(offset) if start_at_end else False
        checkpoint = self._checkpoint(file_stat, offset, generation, discard)
        state = self.engine.rebase_live_source(
            self.source_id,
            self.source_name,
            self._checkpoint_state,
            checkpoint,
        )
        self._checkpoint_state = self._validate_checkpoint(state["checkpoint"])
        self._read_offset = offset
        self._buffer_start = offset
        self._buffer = b""
        self._discard_until_newline = discard
        self._status.update(
            state="ready",
            path=str(self.path),
            checkpoint_offset=offset,
            partial_bytes=0,
            discarding_initial_fragment=discard,
            last_error=None,
            last_warning=(
                "Rebased at end of file; existing bytes were intentionally skipped."
                if start_at_end
                else "Rebased at the beginning of the current file."
            ),
        )
        return self.status()

    def status(self):
        return dict(self._status)
