"""End-to-end test of the integrated NMP-1 CLI over its local UDP radio: real
network_mode/main.py processes, no mocks. Catches wiring the stub-based unit
tests cannot (e.g. the spurious received.bin a TX node wrote on STOP)."""
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import nm_mode

MAIN = nm_mode.SOURCE / "main.py"


class UDPIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _start(self, args):
        return subprocess.Popen([sys.executable, str(MAIN), *args],
                                cwd=self.root,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_tx_rx_round_trip_and_no_spurious_output(self):
        payload = b"MTP network mode integration test payload, 60 bytes ok!!!"[:60]
        (self.root / "tx.txt").write_bytes(payload)
        rx_out = self.root / "rx.bin"
        tx = self._start(["--radio", "udp", "--port", "19300", "--peer", "19301",
                          "--input", str(self.root / "tx.txt"), "--output", "/dev/null",
                          "--go"])
        rx = self._start(["--radio", "udp", "--port", "19301", "--peer", "19300",
                          "--output", str(rx_out), "--go"])
        try:
            time.sleep(8)  # NMP-1 paces chunks with 150-450 ms ASK waits
            rx.send_signal(signal.SIGINT)  # STOP saves the file when complete
            self.assertEqual(rx.wait(timeout=10), 0)
            tx.send_signal(signal.SIGINT)
            self.assertEqual(tx.wait(timeout=10), 0)
        finally:
            for proc in (tx, rx):
                if proc.poll() is None:
                    proc.kill()
        self.assertEqual(rx_out.read_bytes(), payload)
        # Fix check: a TX STOP must not write the default received.bin.
        self.assertFalse((self.root / "received.bin").exists())


if __name__ == "__main__":
    unittest.main()
