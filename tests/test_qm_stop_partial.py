"""Operator stop + partial result: SessionStopped semantics, button stop
command, exit code 2, and the service's partial export/LED outcome."""
import contextlib
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cstp24 as c
import quick_mode
import usb_autorun as ua


class WireEnd:
    """Thread-safe loopback endpoint (same pattern as test_cstp24)."""

    def __init__(self):
        self.q = queue.Queue()
        self.peer = None

    def send(self, frame):
        self.peer.q.put(frame)
        return True

    def receive(self, timeout):
        try:
            return self.q.get(timeout=max(0.001, timeout))
        except queue.Empty:
            return None


def wire_pair():
    a, b = WireEnd(), WireEnd()
    a.peer, b.peer = b, a
    return a, b


class StopSessionTests(unittest.TestCase):
    def test_stopped_is_a_session_error(self):
        self.assertTrue(issubclass(c.SessionStopped, c.SessionError))
        self.assertTrue(issubclass(c.SessionStopped, ValueError))

    def test_stop_before_any_session_sends_no_abort(self):
        class SilentRadio:
            def __init__(self):
                self.sent = []

            def send(self, frame):
                self.sent.append(frame)
                return True

            def receive(self, timeout):
                return None

        radio = SilentRadio()
        with self.assertRaises(c.SessionStopped):
            c.receive_session(radio, time.monotonic,
                              lambda s, crc, total: 0,
                              lambda i, raw: None, lambda crc: True,
                              should_stop=lambda: True)
        self.assertEqual(radio.sent, [])

    def test_stop_mid_session_aborts_peer_and_keeps_prefix(self):
        content = b"A" * 4100  # two chunks: 4096 + 4 bytes
        tx_radio, rx_radio = wire_pair()
        committed = {}
        stop = {"flag": False}
        errors = {}

        def commit(index, raw):
            committed[index] = raw
            stop["flag"] = True  # operator stops right after chunk 0 is durable

        def run_tx():
            try:
                c.send_session(
                    lambda i: content[i * c.CHUNK_BYTES:(i + 1) * c.CHUNK_BYTES],
                    2, len(content), c.crc32(content), 9, tx_radio,
                    time.monotonic)
            except Exception as error:
                errors["tx"] = error

        thread = threading.Thread(target=run_tx)
        thread.start()
        try:
            with self.assertRaises(c.SessionStopped):
                c.receive_session(rx_radio, time.monotonic,
                                  lambda s, crc, total: 0, commit,
                                  lambda crc: True,
                                  should_stop=lambda: stop["flag"])
        finally:
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(committed.get(0), content[:c.CHUNK_BYTES])
        # The operator-stop SESSION_ABORT reached the peer: the sender failed
        # fast instead of retrying for its whole chunk budget.
        self.assertIsInstance(errors.get("tx"), c.SessionError)
        self.assertIn("abort", str(errors["tx"]))

    def test_full_session_ignores_should_stop_false(self):
        content = b"short file"
        tx_radio, rx_radio = wire_pair()
        box = {}

        def run_tx():
            c.send_session(lambda i: content[i - i:i + len(content)] if i == 0 else b"",
                           1, len(content), c.crc32(content), 3, tx_radio,
                           time.monotonic)

        thread = threading.Thread(target=run_tx)
        thread.start()
        try:
            stats = c.receive_session(rx_radio, time.monotonic,
                                      lambda s, crc, total: 0,
                                      lambda i, raw: box.setdefault(i, raw),
                                      lambda crc: True,
                                      should_stop=lambda: False)
        finally:
            thread.join(timeout=30)
        self.assertEqual(box.get(0), content)
        self.assertEqual(stats["chunks"], 1)


class StopButtonTests(unittest.TestCase):
    def _led(self, levels):
        led = quick_mode.ButtonLed.__new__(quick_mode.ButtonLed)
        reads = deque(levels)

        class FakePi:
            def read(self, pin):
                return reads.popleft() if reads else 1

        class FakeIo:
            def budget(self, _seconds):
                return contextlib.nullcontext()

            def call(self, action, *args):
                return action(*args)

        led.pi, led.io = FakePi(), FakeIo()
        return led

    def test_stop_requested_on_stable_press(self):
        self.assertTrue(self._led([0, 0]).stop_requested())

    def test_no_stop_when_released(self):
        self.assertFalse(self._led([1]).stop_requested())

    def test_bounce_is_not_a_stop(self):
        self.assertFalse(self._led([0, 1]).stop_requested())

    def test_read_error_never_stops(self):
        led = self._led([])
        led.pi = None  # any read would blow up; must degrade to no-stop
        self.assertFalse(led.stop_requested())


class MainExitCodeTests(unittest.TestCase):
    def test_operator_stop_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "rx.txt"
            argv = ["rx", str(target), "--rate", "250k", "--hardware-checked"]
            with mock.patch.object(quick_mode, "exclusive_radio",
                                   return_value=contextlib.nullcontext()), \
                    mock.patch.object(quick_mode, "hardware_deadline",
                                      return_value=contextlib.nullcontext()), \
                    mock.patch.object(quick_mode, "perform_transfer_cstp24",
                                      side_effect=c.SessionStopped("stopped by operator")):
                rc = quick_mode.main(argv)
        self.assertEqual(rc, 2)


class ServicePartialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _cycle(self, usb_files, radio_code):
        usb = self.root / "usb"
        usb.mkdir(exist_ok=True)
        for name, data in usb_files.items():
            (usb / name).write_bytes(data)
        dev = {"path": "/dev/sda1", "fstype": "vfat", "mountpoint": None}
        env = {"PT_RATE": "250k", "PT_HARDWARE_CHECKED": "yes"}
        patches = [mock.patch.dict(os.environ, env), mock.patch.object(ua, "MOUNT", usb),
                   mock.patch.object(ua, "STATE", self.root / "state"),
                   mock.patch.object(ua, "mount_usb"), mock.patch.object(ua, "unmount_usb"),
                   mock.patch.object(ua, "remount_rw"),
                   mock.patch.object(ua, "find_usb", return_value=dev),
                   mock.patch.object(ua, "run_radio", return_value=radio_code)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return ua.cycle(dev), usb

    def _write_partial(self, chunks):
        state_rx = self.root / "state" / "rx"
        state_rx.mkdir(parents=True, exist_ok=True)
        payload = b"0123456789abcdef" * 512  # 8192 bytes
        (state_rx / "rx_0001.txt.cstp-part").write_bytes(payload[:chunks * 4096 + 100])
        record = c.state_record(10 * 4096, 1234, chunks)
        (state_rx / "rx_0001.txt.cstp-state").write_bytes(record)

    def test_operator_stop_exports_prefix_and_reports_partial(self):
        self._write_partial(chunks=2)
        outcome, usb = self._cycle({}, radio_code=2)
        self.assertEqual(outcome, "partial")
        exported = usb / "received" / "rx_0001.partial.txt"
        self.assertEqual(exported.read_bytes(), b"0123456789abcdef" * 512)
        # The checkpoint stays so a later resume is still possible.
        self.assertTrue((self.root / "state" / "rx" / "rx_0001.txt.cstp-part").exists())

    def test_operator_stop_without_data_reports_stopped_empty(self):
        outcome, usb = self._cycle({}, radio_code=2)
        self.assertEqual(outcome, "stopped-empty")
        self.assertFalse((usb / "received").exists())

    def test_step_partial_shows_magenta(self):
        dev = {"path": "/dev/sda1", "fstype": "vfat", "mountpoint": None}
        env = {"PT_RATE": "250k", "PT_HARDWARE_CHECKED": "yes"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(ua, "find_usb", return_value=dev), \
                mock.patch.object(ua, "cycle", return_value="partial"), \
                mock.patch.object(ua, "show") as show, \
                mock.patch.object(ua, "wait_removed"), \
                mock.patch.object(ua.time, "sleep"):
            ua.step()
        show.assert_called_once_with(ua.MAGENTA)

    def test_step_stopped_empty_flashes_red(self):
        dev = {"path": "/dev/sda1", "fstype": "vfat", "mountpoint": None}
        env = {"PT_RATE": "250k", "PT_HARDWARE_CHECKED": "yes"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(ua, "find_usb", return_value=dev), \
                mock.patch.object(ua, "cycle", return_value="stopped-empty"), \
                mock.patch.object(ua, "show") as show, \
                mock.patch.object(ua, "wait_removed"), \
                mock.patch.object(ua.time, "sleep"):
            ua.step()
        show.assert_called_once_with(ua.RED, 3)


if __name__ == "__main__":
    unittest.main()
