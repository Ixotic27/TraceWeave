import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from traceweave.engine import Engine
from traceweave.live_ingest import LiveIngestRejected, LiveIngestor


class LiveIngestTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine(use_model=False)
        self.ingestor = LiveIngestor(self.engine)

    def tearDown(self):
        self.engine.close()

    def test_bounded_queue_reports_backpressure_and_review_status(self):
        ingestor = LiveIngestor(
            self.engine,
            max_pending_records=1,
            max_pending_bytes=128,
            max_record_bytes=128,
        )
        raw = b'src=192.0.2.1 dst=198.51.100.1 action=deny'
        ingestor.submit("sensor-a", "Firewall", "line:1", raw, {"offset": 44})

        with self.assertRaisesRegex(LiveIngestRejected, "queue is full"):
            ingestor.submit("sensor-a", "Firewall", "line:2", raw, {"offset": 88})

        before_drain = ingestor.status()[0]
        self.assertEqual(before_drain["received"], 2)
        self.assertEqual(before_drain["rejected"], 1)
        self.assertEqual(before_drain["pending"], 1)

        outcome = ingestor.drain()[0]
        self.assertEqual(outcome["status"], "retained")
        self.assertEqual(outcome["result"]["status"], "needs_mapping")
        self.assertEqual(self.engine.export()[0]["status"], "needs_mapping")
        after_drain = ingestor.status()[0]
        self.assertEqual(after_drain["retained"], 1)
        self.assertEqual(after_drain["pending"], 0)

    def test_checkpoint_and_receipt_survive_restart_and_deduplicate(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / "data") as temp:
            database = Path(temp) / "live.sqlite3"
            raw = b'{"message":"service started"}'
            checkpoint = {"offset": 29}

            engine = Engine(database, use_model=False)
            ingestor = LiveIngestor(engine)
            ingestor.submit("file:system", "system-log", "offset:0-29", raw, checkpoint)
            first = ingestor.drain()[0]
            event_id = first["result"]["id"]
            engine.close()

            restarted = Engine(database, use_model=False)
            self.assertEqual(
                restarted.live_source_state("file:system")["checkpoint"],
                checkpoint,
            )
            resumed_ingestor = LiveIngestor(restarted)
            resumed_ingestor.submit("file:system", "system-log", "offset:0-29", raw, checkpoint)
            duplicate = resumed_ingestor.drain()[0]
            self.assertEqual(duplicate["status"], "duplicate")
            self.assertEqual(resumed_ingestor.status()[0]["duplicates"], 1)
            self.assertEqual(len(restarted.latest()), 1)
            self.assertEqual(restarted.latest()[0]["id"], event_id)
            restarted.close()

    def test_processing_failure_keeps_record_pending_and_checkpoint_unchanged(self):
        raw = b'{"message":"service started"}'
        self.ingestor.submit("sensor-a", "Application log", "record:1", raw, {"seq": 1})

        with patch.object(self.engine, "process", side_effect=RuntimeError("database busy")):
            with self.assertRaisesRegex(RuntimeError, "database busy"):
                self.ingestor.drain()

        status = self.ingestor.status()[0]
        self.assertEqual(status["pending"], 1)
        self.assertEqual(status["last_error"], "database busy")
        self.assertIsNone(self.engine.live_source_state("sensor-a"))
        self.assertEqual(self.engine.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

        outcome = self.ingestor.drain()[0]
        self.assertEqual(outcome["status"], "retained")
        self.assertEqual(self.engine.live_source_state("sensor-a")["checkpoint"], {"seq": 1})

    def test_invalid_and_oversized_records_are_rejected_before_queueing(self):
        with self.assertRaisesRegex(LiveIngestRejected, "bytes-like"):
            self.ingestor.submit("sensor-a", "Firewall", "record:1", "not bytes", {"seq": 1})
        with self.assertRaisesRegex(LiveIngestRejected, "262144 bytes"):
            self.ingestor.submit(
                "sensor-a",
                "Firewall",
                "record:2",
                b"x" * (256 * 1024 + 1),
                {"seq": 2},
            )
        self.assertEqual(self.ingestor.status()[0]["rejected"], 2)
        self.assertEqual(self.ingestor.status()[0]["pending"], 0)

    def test_record_key_cannot_be_reused_for_different_bytes(self):
        raw = b'{"message":"first"}'
        self.engine.ingest_live("sensor-a", "Application log", "record:1", raw, {"seq": 1})

        with self.assertRaisesRegex(ValueError, "different record bytes"):
            self.engine.ingest_live(
                "sensor-a",
                "Application log",
                "record:1",
                b'{"message":"changed"}',
                {"seq": 1},
            )
        self.assertEqual(len(self.engine.latest()), 1)

    def test_clear_removes_live_source_checkpoints_and_receipts(self):
        self.engine.save_live_source_config(
            "sensor-a",
            "file",
            {"source_name": "Application log", "path": "C:\\logs\\app.log", "start_at_end": True},
        )
        self.ingestor.submit(
            "sensor-a", "Application log", "record:1",
            b'{"message":"service started"}', {"seq": 1},
        )
        self.ingestor.drain()

        self.engine.clear()

        self.assertIsNone(self.engine.live_source_state("sensor-a"))
        self.assertEqual(
            self.engine.db.execute("SELECT COUNT(*) FROM live_ingest_receipts").fetchone()[0],
            0,
        )
        self.assertEqual(self.engine.live_source_configs(), [])
