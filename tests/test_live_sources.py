import tempfile
import unittest
from pathlib import Path

from traceweave.engine import Engine
from traceweave.live_sources import LiveSourceManager


class LiveSourceManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parents[1] / "data"
        )
        self.root = Path(self.temp.name)
        self.database = self.root / "workspace.sqlite3"
        self.path = self.root / "firewall.log"
        self.engine = Engine(self.database, use_model=False)
        self.manager = LiveSourceManager(self.engine)

    def tearDown(self):
        self.manager.stop_all()
        self.engine.close()
        self.temp.cleanup()

    def test_saved_source_is_not_restarted_automatically_and_resumes_explicitly(self):
        self.path.write_bytes(b"first\n")
        self.manager.start_file(
            "file:restart-test",
            "Restart test",
            str(self.path),
            start_at_end=False,
        )
        self.manager.tick()
        self.assertEqual(len(self.engine.latest()), 1)
        self.manager.stop("file:restart-test")
        self.engine.close()

        self.engine = Engine(self.database, use_model=False)
        self.manager = LiveSourceManager(self.engine)
        configured = self.manager.sources()
        self.assertEqual(len(configured), 1)
        self.assertEqual(configured[0]["status"], "stopped")
        self.assertEqual(len(self.engine.latest()), 1)

        self.manager.start_saved("file:restart-test")
        self.manager.tick()
        self.assertEqual(len(self.engine.latest()), 1)
        self.manager.stop("file:restart-test")

    def test_file_failure_requires_explicit_rebase_and_reports_error(self):
        self.path.write_bytes(b"first\n")
        self.manager.start_file(
            "file:rebase-test",
            "Rebase test",
            str(self.path),
            start_at_end=False,
        )
        self.manager.tick()
        self.path.write_bytes(b"new contents\n")
        self.manager.tick()

        paused = self.manager.sources()[0]
        self.assertEqual(paused["status"], "error")
        self.assertIn("content before the checkpoint changed", paused["last_error"])
        self.assertEqual(len(self.engine.latest()), 1)

        self.manager.rebase_file("file:rebase-test", start_at_end=False)
        self.manager.tick()
        self.assertEqual(len(self.engine.latest()), 2)
        self.assertEqual(self.manager.sources()[0]["status"], "running")
