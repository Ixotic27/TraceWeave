import socket
import time
import unittest

from traceweave.engine import Engine
from traceweave.live_ingest import LiveIngestor
from traceweave.syslog_tcp import SyslogFrameParser, SyslogFramingError, TCPIngestServer


class SyslogTCPTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(use_model=False)
        self.ingestor = LiveIngestor(self.engine)
        self.server = None

    def tearDown(self):
        if self.server is not None:
            self.server.close()
        self.engine.close()

    def make_server(self, **options):
        self.server = TCPIngestServer(
            self.ingestor,
            "tcp:local-test",
            "TCP test device",
            port=0,
            read_timeout=3,
            submit_timeout=2,
            **options,
        )
        self.server.start()
        return self.server

    def wait_until(self, predicate, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def test_parser_handles_fragmented_and_back_to_back_framing(self):
        parser = SyslogFrameParser(128, framing="auto")
        parser.feed(b"5 he")
        self.assertIsNone(parser.pop_frame())
        parser.feed(b"llo5 world")
        self.assertEqual(parser.pop_frame(), b"hello")
        self.assertEqual(parser.pop_frame(), b"world")

        padded_count = SyslogFrameParser(128, framing="octet-counted")
        padded_count.feed(b"00000000000000000005 hello")
        self.assertEqual(padded_count.pop_frame(), b"hello")

        newline_parser = SyslogFrameParser(128, framing="newline")
        newline_parser.feed(b"1 numeric message\nsecond\n")
        self.assertEqual(newline_parser.pop_frame(), b"1 numeric message\n")
        self.assertEqual(newline_parser.pop_frame(), b"second\n")

    def test_parser_delivers_valid_frame_before_reporting_bad_following_frame(self):
        parser = SyslogFrameParser(128, framing="octet-counted")
        parser.feed(b"5 hello0 ")
        self.assertEqual(parser.pop_frame(), b"hello")
        with self.assertRaisesRegex(SyslogFramingError, "frame length"):
            parser.pop_frame()

    def test_loopback_listener_queues_newline_records_for_review(self):
        server = self.make_server(host="127.0.0.1", framing="newline")
        connection = socket.create_connection(server.address, timeout=2)
        try:
            connection.sendall(b"src=192.0.2.1 dst=198.51.100.1 action=deny\r")
            connection.sendall(b"\nsrc=192.0.2.2 dst=198.51.100.2 action=allow\n")
            connection.shutdown(socket.SHUT_WR)
            self.assertTrue(self.wait_until(lambda: server.status()["records_queued"] == 2))

            outcomes = server.drain_pending()
            self.assertEqual([row["status"] for row in outcomes], ["retained", "retained"])
            self.assertEqual(len(self.engine.latest()), 2)
            self.assertTrue(all(row["status"] == "needs_mapping" for row in self.engine.latest()))
            self.assertEqual(server.status()["ingestion"]["retained"], 2)
            self.assertEqual(server.status()["host"], "127.0.0.1")
        finally:
            connection.close()

    def test_octet_counted_listener_and_queue_backpressure(self):
        ingestor = LiveIngestor(
            self.engine,
            max_pending_records=1,
            max_pending_bytes=256,
            max_record_bytes=256,
        )
        self.server = TCPIngestServer(
            ingestor,
            "tcp:octet-test",
            "Octet-counted test device",
            host="127.0.0.1",
            port=0,
            framing="octet-counted",
            read_timeout=3,
            submit_timeout=2,
        )
        self.server.start()
        first = b'{"message":"first"}'
        second = b'{"message":"second"}'
        connection = socket.create_connection(self.server.address, timeout=2)
        try:
            connection.sendall(
                str(len(first)).encode() + b" " + first
                + str(len(second)).encode() + b" " + second
            )
            self.assertTrue(
                self.wait_until(
                    lambda: self.server.status()["ingestion"]
                    and self.server.status()["ingestion"]["pending"] == 1
                )
            )
            self.assertEqual(self.server.drain_pending()[0]["status"], "retained")
            self.assertTrue(self.wait_until(lambda: self.server.status()["records_queued"] == 2))
            self.assertEqual(self.server.drain_pending()[0]["status"], "retained")
            self.assertEqual(len(self.engine.latest()), 2)
        finally:
            connection.close()

    def test_active_connection_limit_is_enforced(self):
        server = self.make_server(host="127.0.0.1", max_connections=1)
        first = socket.create_connection(server.address, timeout=2)
        second = socket.create_connection(server.address, timeout=2)
        try:
            self.assertTrue(self.wait_until(lambda: server.status()["connections_rejected"] == 1))
            self.assertEqual(server.status()["active_connections"], 1)
        finally:
            first.close()
            second.close()

    def test_malformed_frame_is_visible_in_listener_status(self):
        server = self.make_server(host="127.0.0.1", framing="octet-counted")
        connection = socket.create_connection(server.address, timeout=2)
        try:
            connection.sendall(b"0 ")
            self.assertTrue(self.wait_until(lambda: server.status()["frame_errors"] == 1))
            self.assertIn("frame length", server.status()["last_error"])
        finally:
            connection.close()
