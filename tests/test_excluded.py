"""Wrapped SOL, stablecoins, LSTs and impostors using their tickers are never discovered or traded."""
import unittest

from tests.helpers import fresh  # noqa: F401  (sets up the test database first)

from bot import config


class Excluded(unittest.TestCase):
    def test_mints_and_tickers(self):
        self.assertTrue(config.excluded("So11111111111111111111111111111111111111112"))
        self.assertTrue(config.excluded("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "USDC"))
        self.assertTrue(config.excluded("3Ey6aVhJ7UdzyBeah5z8Cw4yQG5zucwN3PQiQVmiyWsz", "WSOL"))  # impostor lab-4 bought
        self.assertTrue(config.excluded("x", "$jitoSOL"))
        self.assertFalse(config.excluded("x", "BONK"))
        self.assertFalse(config.excluded("x", "SOLANA CAT"))

    def test_trader_refuses_to_open(self):
        from bot import trader
        t = trader.PaperTrader.__new__(trader.PaperTrader)
        with self.assertRaises(ValueError):
            t.open("lab-4", "So11111111111111111111111111111111111111112", "WSOL", {})

    def test_collector_skips(self):
        import asyncio
        from bot import collector
        c = collector.Collector.__new__(collector.Collector)
        self.assertFalse(asyncio.run(c.add_token("4TcnABRnWFsx77MPb446gKxQazVGbWEqR5R6kFLHpGto", "gecko", {"symbol": "WSOL"})))


if __name__ == "__main__":
    unittest.main()
