"""WAL tuning and the periodic passive checkpoint."""
import unittest

from tests.helpers import fresh

from bot import db


class Wal(unittest.TestCase):
    def test_settings_and_checkpoint(self):
        c = fresh()
        self.assertEqual(c.execute("PRAGMA synchronous").fetchone()[0], 1)  # NORMAL
        self.assertEqual(c.execute("PRAGMA journal_size_limit").fetchone()[0], int(db.WAL_LIMIT_MB * 1024 * 1024))
        c.execute("INSERT INTO heartbeat(stage, ts, status, detail) VALUES ('x', 1, 'ok', '')")
        c.commit()
        self.assertIsNotNone(db.checkpoint(c, force=True))
        self.assertIsNone(db.checkpoint(c))  # rate-limited

    def test_no_checkpoint_inside_a_transaction(self):
        c = fresh()
        c.execute("INSERT INTO heartbeat(stage, ts, status, detail) VALUES ('y', 1, 'ok', '')")
        self.assertIsNone(db.checkpoint(c, force=True))
        c.rollback()


if __name__ == "__main__":
    unittest.main()
