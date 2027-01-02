import tempfile
import unittest
from pathlib import Path

from traceweave.engine import Engine
from traceweave.file_tail import FileTailError, FileTailSource
from traceweave.live_ingest import LiveIngestor


class FileTailTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parents[1] / "data"
        )
        self.root = Path(self.temp.name)
        self.path = self.root / "firewall.log"
        self.engine = Engine(use_model=False)
        self.ingestor = LiveIngestor(self.engine)

    def tearDown(self):
        self.engine.close()
        self.temp.cleanup()

    def source(self, start_at_end=True, ingestor=None):
        return FileTailSource(
            ingestor or self.ingestor,
            "file:firewall",
            "Firewall log",
            self.path,
            start_at_end=start_at_end,
        )

    def test_default_starts_at_end_and_discards_preexisting_partial_line(self):
        self.path.write_bytes(b"historical record\nunfinished")
        source = self.source()
        self.assertTrue(source.status()["discarding_initial_fragment"])

        with self.path.open("ab") as stream:
            stream.write(b" completion\nnew record\r\n\n")

        result = source.poll_once()
        self.assertEqual(result["records_read"], 1)
        self.assertEqual(self.engine.detail(self.engine.latest()[0]["id"])["raw_text"], "new record\r\n")
        self.assertEqual(source.status()["blank_lines_skipped"], 1)
        self.assertFalse(source.status()["discarding_initial_fragment"])

    def test_from_start_buffers_partial_line_and_resumes_after_restart(self):
        database = self.root / "workspace.sqlite3"
        self.path.write_bytes(b"first record\npart")

        engine = Engine(database, use_model=False)
        ingestor = LiveIngestor(engine)
        source = FileTailSource(
            ingestor, "file:firewall", "Firewall log", self.path, start_at_end=False
        )
        self.assertEqual(source.poll_once()["records_read"], 1)
        self.assertEqual(source.status()["partial_bytes"], 4)
        engine.close()

        with self.path.open("ab") as stream:
            stream.write(b"ial record\nnext record\r\n")

        restarted = Engine(database, use_model=False)
        resumed = FileTailSource(
            LiveIngestor(restarted),
            "file:firewall",
            "Firewall log",
            self.path,
            start_at_end=True,
        )
        result = resumed.poll_once()
        self.assertEqual(result["records_read"], 2)
        rows = restarted.latest()
        self.assertEqual(len(rows), 3)
        self.assertEqual(restarted.detail(rows[1]["id"])["raw_text"], "partial record\n")
        self.assertEqual(restarted.detail(rows[2]["id"])["raw_text"], "next record\r\n")
        restarted.close()

    def test_unchanged_file_does_not_reingest_committed_records(self):
        self.path.write_bytes(b"one\n")
        source = self.source(start_at_end=False)
        source.poll_once()
        source = self.source()

        self.assertEqual(source.poll_once()["records_read"], 0)
        self.assertEqual(len(self.engine.latest()), 1)

    def test_changed_content_before_checkpoint_requires_explicit_rebase(self):
        self.path.write_bytes(b"first\n")
        source = self.source(start_at_end=False)
        source.poll_once()
        checkpoint_before = self.engine.live_source_state("file:firewall")["checkpoint"]
        self.path.write_bytes(b"other\n")

        with self.assertRaisesRegex(FileTailError, "content before the checkpoint changed"):
            source.poll_once()
        self.assertEqual(source.status()["state"], "error")
        self.assertEqual(
            self.engine.live_source_state("file:firewall")["checkpoint"],
            checkpoint_before,
        )

        source.rebase(start_at_end=False)
        self.assertEqual(source.poll_once()["records_read"], 1)
        self.assertEqual(
            self.engine.live_source_state("file:firewall")["checkpoint"]["generation"],
            1,
        )
        actions = [
            row["action"]
            for row in self.engine.db.execute("SELECT action FROM audit ORDER BY id")
        ]
        self.assertIn("live_source_rebased", actions)
        self.assertEqual(len(self.engine.latest()), 2)

    def test_shorter_file_is_reported_as_truncation(self):
        self.path.write_bytes(b"first record\n")
        source = self.source(start_at_end=False)
        source.poll_once()
        self.path.write_bytes(b"x\n")

        with self.assertRaisesRegex(FileTailError, "File truncation detected"):
            source.poll_once()
        self.assertEqual(source.status()["state"], "error")
        self.assertEqual(
            self.engine.live_source_state("file:firewall")["checkpoint"]["offset"],
            len(b"first record\n"),
        )

    def test_rotation_is_reported_instead_of_silently_skipping_old_file(self):
        self.path.write_bytes(b"first\n")
        source = self.source(start_at_end=False)
        source.poll_once()
        replacement = self.root / "replacement.log"
        replacement.write_bytes(b"second\n")
        replacement.replace(self.path)

        with self.assertRaisesRegex(FileTailError, "rotation or replacement"):
            source.poll_once()
        self.assertEqual(source.status()["state"], "error")
        source.rebase(start_at_end=False)
        self.assertEqual(source.poll_once()["records_read"], 1)
        self.assertEqual(len(self.engine.latest()), 2)

    def test_oversized_unterminated_line_stays_unread_and_reports_error(self):
        self.path.write_bytes(b"abcdefghijklmnop")
        small_queue = LiveIngestor(
            self.engine,
            max_pending_records=4,
            max_pending_bytes=64,
            max_record_bytes=12,
        )
        source = FileTailSource(
            small_queue,
            "file:firewall",
            "Firewall log",
            self.path,
            start_at_end=False,
            max_read_bytes=8,
        )
        self.assertEqual(source.poll_once()["partial_bytes"], 8)
        self.assertEqual(source.poll_once()["partial_bytes"], 12)
        with self.assertRaisesRegex(FileTailError, "Unterminated record exceeds 12 bytes"):
            source.poll_once()
        self.assertEqual(source.status()["state"], "error")
        self.assertEqual(self.engine.live_source_state("file:firewall")["checkpoint"]["offset"], 0)
