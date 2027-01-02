"""Bounded TCP syslog listener for LF-delimited and RFC 6587 frames."""
import math
import socket
import socketserver
import threading
import uuid
from collections import deque

from .live_ingest import LiveIngestRejected, LiveIngestor

MAX_OCTET_COUNT_DIGITS = 20


class SyslogFramingError(ValueError):
    """A TCP syslog stream contains an invalid or incomplete frame."""


class SyslogFrameParser:
    def __init__(self, max_record_bytes, framing="auto"):
        if type(max_record_bytes) is not int or max_record_bytes < 1:
            raise ValueError("max_record_bytes must be a positive integer")
        if framing not in ("auto", "newline", "octet-counted"):
            raise ValueError("framing must be auto, newline, or octet-counted")
        self.max_record_bytes = max_record_bytes
        self.framing = framing
        self._buffer = bytearray()
        self._ready = deque()
        self._error = None

    @property
    def pending_bytes(self):
        return len(self._buffer)

    def feed(self, data):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("TCP syslog data must be bytes-like")
        data = bytes(data)
        max_buffer = self.max_record_bytes + MAX_OCTET_COUNT_DIGITS + 1
        if self._error is not None:
            raise self._error
        cursor = 0
        while cursor < len(data):
            capacity = max_buffer - len(self._buffer)
            if capacity == 0:
                try:
                    frame = self._extract_frame()
                except SyslogFramingError as exc:
                    self._error = exc
                    return
                if frame is None:
                    self._error = SyslogFramingError(
                        "TCP syslog frame exceeds the configured size limit"
                    )
                    return
                self._ready.append(frame)
                continue
            end = min(len(data), cursor + capacity)
            self._buffer.extend(data[cursor:end])
            cursor = end
            try:
                while True:
                    frame = self._extract_frame()
                    if frame is None:
                        break
                    self._ready.append(frame)
            except SyslogFramingError as exc:
                self._error = exc
                return

    def pop_frame(self):
        if self._ready:
            return self._ready.popleft()
        if self._error is not None:
            error = self._error
            self._error = None
            raise error
        return self._extract_frame()

    def _extract_frame(self):
        if not self._buffer:
            return None
        space = self._buffer.find(b" ")
        newline = self._buffer.find(b"\n")
        has_octet_header = (
            space > 0
            and (newline < 0 or space < newline)
            and all(48 <= byte <= 57 for byte in self._buffer[:space])
        )

        if self.framing == "octet-counted" or (
            self.framing == "auto" and has_octet_header
        ):
            if not has_octet_header:
                if newline >= 0 or (self._buffer and not all(48 <= byte <= 57 for byte in self._buffer)):
                    raise SyslogFramingError("Expected an RFC 6587 octet-counted frame")
                if len(self._buffer) > MAX_OCTET_COUNT_DIGITS:
                    raise SyslogFramingError("RFC 6587 octet-count header is too long")
                return None
            prefix = self._buffer[:space]
            if len(prefix) > MAX_OCTET_COUNT_DIGITS:
                raise SyslogFramingError("RFC 6587 octet-count header is too long")
            size = int(prefix)
            if size < 1 or size > self.max_record_bytes:
                raise SyslogFramingError("RFC 6587 frame length is outside the supported limit")
            end = space + 1 + size
            if len(self._buffer) < end:
                return None
            frame = bytes(self._buffer[space + 1:end])
            del self._buffer[:end]
            return frame

        if newline >= 0:
            end = newline + 1
            if end > self.max_record_bytes:
                raise SyslogFramingError("TCP syslog frame exceeds the configured size limit")
            frame = bytes(self._buffer[:end])
            del self._buffer[:end]
            return frame
        if len(self._buffer) > self.max_record_bytes:
            raise SyslogFramingError("TCP syslog frame exceeds the configured size limit")
        return None


class _SyslogTCPHandler(socketserver.BaseRequestHandler):
    def handle(self):
        owner = self.server.owner
        connection_id = uuid.uuid4().hex
        sequence = 0
        parser = SyslogFrameParser(owner.max_record_bytes, owner.framing)
        owner._connection_opened(self.request)
        try:
            self.request.settimeout(owner.read_timeout)
            while True:
                data = self.request.recv(8192)
                if not data:
                    if parser.pending_bytes:
                        owner._connection_error(
                            "TCP connection closed with an incomplete syslog frame"
                        )
                    break
                parser.feed(data)
                while True:
                    frame = parser.pop_frame()
                    if frame is None:
                        break
                    owner._frame_received()
                    if not frame.strip():
                        owner._frame_error("Empty syslog frame rejected")
                        sequence += 1
                        continue
                    record_key = f"tcp:{connection_id}:{sequence}"
                    checkpoint = {
                        "kind": "tcp-syslog/1",
                        "connection_id": connection_id,
                        "sequence": sequence,
                    }
                    owner.ingestor.submit(
                        owner.source_id,
                        owner.source_name,
                        record_key,
                        frame,
                        checkpoint,
                        wait_timeout=owner.submit_timeout,
                    )
                    owner._record_queued()
                    sequence += 1
        except socket.timeout:
            if parser.pending_bytes:
                owner._connection_error(
                    "TCP connection timed out with an incomplete syslog frame"
                )
            else:
                owner._idle_timeout()
        except (OSError, SyslogFramingError, LiveIngestRejected) as exc:
            owner._connection_error(str(exc))
        finally:
            owner._connection_closed(self.request)


class _BoundedThreadingTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, owner):
        self.owner = owner
        self.connection_slots = threading.BoundedSemaphore(owner.max_connections)
        super().__init__(address, _SyslogTCPHandler)

    def process_request(self, request, client_address):
        if not self.connection_slots.acquire(blocking=False):
            self.owner._connection_rejected()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except (OSError, RuntimeError):
            self.connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connection_slots.release()


class TCPIngestServer:
    def __init__(
        self,
        ingestor,
        source_id,
        source_name,
        host="127.0.0.1",
        port=514,
        framing="auto",
        max_connections=32,
        read_timeout=60,
        submit_timeout=30,
        max_record_bytes=None,
    ):
        if not isinstance(ingestor, LiveIngestor):
            raise TypeError("ingestor must be a LiveIngestor")
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 128:
            raise ValueError("Live source ID must be 1..128 characters")
        if not isinstance(source_name, str) or not source_name.strip() or source_name != source_name.strip() or len(source_name) > 100:
            raise ValueError("Source name must be 1..100 characters")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("TCP syslog port must be between 0 and 65535")
        if type(max_connections) is not int or max_connections < 1:
            raise ValueError("max_connections must be a positive integer")
        for name, value in (("read_timeout", read_timeout), ("submit_timeout", submit_timeout)):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        if max_record_bytes is None:
            max_record_bytes = ingestor.max_record_bytes
        if (
            type(max_record_bytes) is not int
            or max_record_bytes < 1
            or max_record_bytes > ingestor.max_record_bytes
        ):
            raise ValueError("max_record_bytes must fit the configured live-ingestion limit")
        if framing not in ("auto", "newline", "octet-counted"):
            raise ValueError("framing must be auto, newline, or octet-counted")

        self.ingestor = ingestor
        self.source_id = source_id
        self.source_name = source_name
        self.host = host
        self.requested_port = port
        self.framing = framing
        self.max_connections = max_connections
        self.read_timeout = read_timeout
        self.submit_timeout = submit_timeout
        self.max_record_bytes = max_record_bytes
        self._lock = threading.Lock()
        self._connections = set()
        self._thread = None
        self._stop = threading.Event()
        self._closed = False
        self._metrics = {
            "connections_accepted": 0,
            "connections_rejected": 0,
            "active_connections": 0,
            "frames_received": 0,
            "records_queued": 0,
            "frame_errors": 0,
            "idle_timeouts": 0,
            "last_error": None,
        }
        self._server = _BoundedThreadingTCPServer((host, port), self)
        self._server.timeout = 0.2

    @property
    def address(self):
        return self._server.server_address

    def start(self):
        if self._closed:
            raise RuntimeError("TCP syslog server is closed")
        if self._thread is not None:
            raise RuntimeError("TCP syslog server has already been started")
        self._thread = threading.Thread(
            target=self._serve,
            name="traceweave-syslog-tcp",
            daemon=True,
        )
        self._thread.start()
        return self.status()

    def _serve(self):
        try:
            while not self._stop.is_set():
                self._server.handle_request()
        except (OSError, ValueError) as exc:
            if not self._stop.is_set():
                self._connection_error(str(exc))
        finally:
            with self._lock:
                self._metrics["running"] = False

    def drain_pending(self, limit=None):
        return self.ingestor.drain(limit=limit, source_id=self.source_id)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                self._server.server_close()
                raise RuntimeError("TCP syslog listener did not stop within 5 seconds")
        with self._lock:
            connections = list(self._connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        self._server.server_close()

    def _connection_opened(self, connection):
        with self._lock:
            self._connections.add(connection)
            self._metrics["connections_accepted"] += 1
            self._metrics["active_connections"] = len(self._connections)

    def _connection_closed(self, connection):
        with self._lock:
            self._connections.discard(connection)
            self._metrics["active_connections"] = len(self._connections)

    def _connection_rejected(self):
        with self._lock:
            self._metrics["connections_rejected"] += 1
            self._metrics["last_error"] = "Maximum active TCP syslog connections reached"

    def _frame_received(self):
        with self._lock:
            self._metrics["frames_received"] += 1

    def _record_queued(self):
        with self._lock:
            self._metrics["records_queued"] += 1
            self._metrics["last_error"] = None

    def _frame_error(self, error):
        with self._lock:
            self._metrics["frame_errors"] += 1
            self._metrics["last_error"] = error

    def _connection_error(self, error):
        self._frame_error(error)

    def _idle_timeout(self):
        with self._lock:
            self._metrics["idle_timeouts"] += 1

    def status(self):
        with self._lock:
            status = dict(self._metrics)
            status.update(
                host=self.address[0],
                port=self.address[1],
                source_id=self.source_id,
                source_name=self.source_name,
                framing=self.framing,
                running=bool(self._thread and self._thread.is_alive() and not self._closed),
            )
            status["ingestion"] = next(
                (
                    row for row in self.ingestor.status()
                    if row["source_id"] == self.source_id
                ),
                None,
            )
            return status

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
