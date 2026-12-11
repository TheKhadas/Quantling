"""New coins get snapshot slots of their own, and a coin is only called pairless after a lookup that answered."""
import asyncio
import time
import unittest
from unittest import mock

from tests.helpers import fresh

from bot import collector, config, sources


class Slots(unittest.TestCase):
    def setUp(self):
        self.c = fresh()
        self.c.execute("DELETE FROM tokens")
        now = time.time()
        for i in range(5):
            self.c.execute("INSERT INTO tokens(mint, symbol, status, tracking, first_seen) VALUES (?, 'P', 'passed', 1, ?)",
                           (f"P{i}", now - 600))
        for i in range(3):
            self.c.execute("INSERT INTO tokens(mint, symbol, status, tracking, first_seen) VALUES (?, 'N', 'new', 1, ?)",
                           (f"N{i}", now - 60 * i))
        self.c.commit()
        self.col = collector.Collector(self.c, mock.Mock())

    def test_new_coins_get_slots_even_when_passed_coins_fill_the_cap(self):
        with mock.patch.object(config, "MAX_TRACKED", 5), mock.patch.object(config, "NEW_TRACK_SLOTS", 2):
            m = self.col.tracked_mints()
        self.assertEqual(sorted(m), ["N0", "N1", "P0", "P1", "P2", "P3", "P4"])

    def test_not_looked_up_is_not_called_pairless(self):
        self.col.latest = {"P0": {"liquidity_usd": 1}}
        self.col.looked_up = set()
        row = {"mint": "N2", "symbol": "N", "first_seen": time.time() - 3600}
        self.assertIsNone(asyncio.run(self.col.check_one(row)))
        self.assertEqual(self.c.execute("SELECT status FROM tokens WHERE mint='N2'").fetchone()[0], "new")

    def test_failed_chunk_is_not_marked_looked_up(self):
        d = sources.DexScreener(mock.Mock())
        calls = []

        async def gj(client, url, lim=None, retries=3, **kw):
            calls.append(url)
            return None if len(calls) == 2 else []
        with mock.patch.object(sources, "get_json", gj):
            asyncio.run(d.pairs_for([f"M{i}" for i in range(60)]))
        self.assertEqual(d.looked_up, {f"M{i}" for i in range(30)})


if __name__ == "__main__":
    unittest.main()
