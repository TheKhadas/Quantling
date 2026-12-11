import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class CryptoResearch(unittest.TestCase):
    def test_crypto_features_candles_and_families(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tests", "crypto_checks.py")], cwd=ROOT,
                           env=dict(os.environ, PYTHONPATH=ROOT), capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)


if __name__ == "__main__":
    unittest.main()
