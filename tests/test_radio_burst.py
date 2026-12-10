"""Host tests for send_burst, the 15-retry profile and receive polling.

No radio, GPIO or daemon is executed; FakePi/FakeDriver model the SPI device.
"""
import unittest
from unittest.mock import patch

import cstp24 as c
import radio_adapter as adapter

from test_radio import FakePi, FAKE_MODULE, Clock


class BurstTests(unittest.TestCase):
    def test_retry_profile_is_5_by_15(self):
        pi = FakePi()
        with patch("radio_adapter.time.sleep"):
            with adapter.NrfRadio(pi, FAKE_MODULE, "tx", "250k"):
                pass
        self.assertEqual(pi.regs[4], [0x5F])  # ARD 1500 us, 15 retransmits

    def test_burst_single_rx_restore_and_no_settling(self):
        pi, clock = FakePi(send_status=0x20), Clock()
        sleeps = []
        def record(seconds):
            sleeps.append(seconds)
            clock.sleep(seconds)
        with patch("radio_adapter.time.monotonic", clock.now), \
                patch("radio_adapter.time.sleep", record):
            with adapter.NrfRadio(pi, FAKE_MODULE, "tx", "250k") as radio:
                sleeps.clear()  # ignore the one-time init settle
                restores = []
                orig = radio.driver.power_up_rx
                def counted():
                    restores.append(1)
                    orig()
                radio.driver.power_up_rx = counted
                results = radio.send_burst([bytes([i]) * 32 for i in range(5)])
                self.assertEqual(restores, [1])  # one RX restore per burst
                self.assertEqual(pi.regs[0], [0x0F])  # listening again
        self.assertEqual(results, [True] * 5)
        self.assertNotIn(0.005, sleeps)  # no per-frame 5 ms settling

    def test_burst_reports_per_frame_failure(self):
        pi, clock = FakePi(send_status=0x10), Clock()  # MAX_RT: link loss
        with patch("radio_adapter.time.monotonic", clock.now), \
                patch("radio_adapter.time.sleep", clock.sleep):
            with adapter.NrfRadio(pi, FAKE_MODULE, "tx", "250k") as radio:
                restores = []
                orig = radio.driver.power_up_rx
                def counted():
                    restores.append(1)
                    orig()
                radio.driver.power_up_rx = counted
                results = radio.send_burst([b"x" * 32, b"y" * 32])
                self.assertEqual(restores, [1])
                self.assertEqual(pi.regs[0], [0x0F])  # back in RX
        self.assertEqual(results, [False, False])

    def test_burst_rejects_wrong_lengths(self):
        pi = FakePi()
        with patch("radio_adapter.time.sleep"):
            with adapter.NrfRadio(pi, FAKE_MODULE, "tx", "250k") as radio:
                with self.assertRaises(ValueError):
                    radio.send_burst([b"short"])

    def test_send_frames_prefers_send_burst(self):
        class BurstRadio:
            def __init__(self):
                self.bursts = []
                self.sends = []
            def send_burst(self, frames):
                frames = list(frames)
                self.bursts.append(frames)
                return [True] * len(frames)
            def send(self, frame):
                self.sends.append(frame)
        radio = BurstRadio()
        result = c._send_frames(radio, [b"a" * 32, b"b" * 32])
        self.assertEqual(len(radio.bursts), 1)
        self.assertEqual(len(radio.bursts[0]), 2)
        self.assertEqual(radio.sends, [])
        self.assertEqual(result, [True, True])

    def test_send_frames_falls_back_to_send(self):
        class PlainRadio:
            def __init__(self):
                self.sends = []
            def send(self, frame):
                self.sends.append(frame)
        radio = PlainRadio()
        result = c._send_frames(radio, [b"a" * 32, b"b" * 32, b"c" * 32])
        self.assertEqual(len(radio.sends), 3)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
