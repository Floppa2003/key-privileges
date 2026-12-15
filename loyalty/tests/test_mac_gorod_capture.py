"""Run the standalone Mac acquisition core without a browser or external network."""
from pathlib import Path
import subprocess
import unittest


class GorodMacCaptureTests(unittest.TestCase):
    def test_public_capture_contract(self):
        suite = Path(__file__).with_name('mac_gorod_capture.test.mjs')
        result = subprocess.run(['node', '--test', str(suite)], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
