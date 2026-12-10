"""Host tests for send_burst, the 15-retry profile and receive polling.

No radio, GPIO or daemon is executed; FakePi/FakeDriver model the SPI device.
"""
import random
import threading
import time
import unittest
from unittest.mock import patch

import cstp24 as c
import quick_mode
import radio_adapter as adapter

from test_cstp24 import FakeClock, ScriptedRadio, init_frame, wire_pair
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


class QuickModeBurstTests(unittest.TestCase):
    """The real TX path wraps the radio: CstpTxRadio(PadRadio(NrfRadio))."""

    class BurstFake:
        def __init__(self):
            self.bursts = []
        def send_burst(self, frames):
            frames = list(frames)
            self.bursts.append(frames)
            return [True] * len(frames)

    class SendOnlyFake:
        def __init__(self):
            self.sends = []
        def send(self, frame):
            self.sends.append(frame)
            return True

    class Ui:
        def __init__(self):
            self.pulses = 0
        def pulse_activity(self):
            self.pulses += 1

    def test_quick_mode_tx_chain_uses_one_padded_burst(self):
        inner = self.BurstFake()
        ui = self.Ui()
        radio = quick_mode.CstpTxRadio(quick_mode.PadRadio(inner), ui=ui)
        # 25-byte control frame plus two short data frames, as cstp24 sends.
        acks = c._send_frames(radio, [b"s" * 25, b"d" * 27, b"e" * 27])
        self.assertEqual(len(inner.bursts), 1)  # a single burst, not 3 sends
        self.assertEqual([len(f) for f in inner.bursts[0]], [32, 32, 32])
        self.assertEqual(acks, [True, True, True])
        self.assertEqual(ui.pulses, 3)

    def test_quick_mode_tx_chain_falls_back_per_frame(self):
        inner = self.SendOnlyFake()
        radio = quick_mode.CstpTxRadio(quick_mode.PadRadio(inner))
        acks = c._send_frames(radio, [b"s" * 25, b"d" * 27])
        self.assertEqual([len(f) for f in inner.sends], [32, 32])
        self.assertEqual(acks, [True, True])

    def test_pad_radio_burst_rejects_oversized_frames(self):
        radio = quick_mode.PadRadio(self.BurstFake())
        with self.assertRaises(ValueError):
            radio.send_burst([b"x" * 33])


class GapNackResendTests(unittest.TestCase):
    """A gap NACK sent while the sender is still in TX can be lost on the
    air; the receiver re-sends it after each idle window and the transfer
    completes with a normal verdict (scripted receiver-side clock)."""

    def test_repeated_gap_nacks_until_burst_completes(self):
        clock = FakeClock()
        content = random.Random(1234).randbytes(81)  # incompressible: stored
        wire, flag = c.compress_chunk(content)
        count = c.packets_for(len(wire))
        assert count == 3, count
        start = c.frame(c.CHUNK_START, 7, count,
                        c._BODY[c.CHUNK_START].pack(0, len(content), len(wire),
                                                    c.crc32(wire), flag))
        data = [c.frame(c.CHUNK_DATA, 7, s, wire[s * 27:(s + 1) * 27])
                for s in range(count)]
        end = c.frame(c.SESSION_END, 7, 0,
                      c._BODY[c.SESSION_END].pack(1, c.crc32(content)))
        # After data[0], three empty 50 ms reads model the sender still in TX
        # (each gap NACK lost on the air); then the rest of the burst lands.
        incoming = [init_frame(size=len(content), chunks=1,
                               crc=c.crc32(content)),
                    start, data[0], None, None, None, data[1], data[2], end]
        radio = ScriptedRadio(incoming, clock)
        committed = {}
        c.receive_session(radio, clock, lambda s, crc_, total: 0,
                          lambda i, raw: committed.__setitem__(i, raw),
                          lambda crc_: True)
        nacks = [f for f in radio.sent
                 if c.parse(f) and c.parse(f)[0] == c.CHUNK_NACK]
        reasons = [c._BODY[c.CHUNK_NACK].unpack(c.parse(f)[3][:24])[1]
                   for f in nacks]
        self.assertGreaterEqual(len(nacks), 2)  # re-sent after each lost one
        self.assertTrue(all(r == c.MISSING_PKTS for r in reasons))
        acks = [f for f in radio.sent
                if c.parse(f) and c.parse(f)[0] == c.CHUNK_ACK]
        self.assertEqual(len(acks), 1)  # normal verdict once the burst lands
        self.assertEqual(committed[0], content)


class QuickModeSessionBurstTests(unittest.TestCase):
    """Full send_session through the real Quick Mode TX wrappers."""

    class BurstWire:
        """Loopback endpoint with the adapter's send_burst; records sizes."""
        def __init__(self, wire):
            self.wire, self.bursts = wire, []
        def send(self, frame):
            return self.wire.send(frame)
        def send_burst(self, frames):
            frames = list(frames)
            self.bursts.append(len(frames))
            return [self.wire.send(f) for f in frames]
        def receive(self, timeout):
            return self.wire.receive(timeout)

    def test_session_through_quick_mode_wrappers_uses_bursts(self):
        wire_tx, wire_rx = wire_pair()
        inner = self.BurstWire(wire_tx)
        ui = QuickModeBurstTests.Ui()
        tx_radio = quick_mode.CstpTxRadio(quick_mode.PadRadio(inner), ui=ui)
        content = random.Random(7).randbytes(100)
        expected_burst = 1 + c.packets_for(len(c.compress_chunk(content)[0]))
        box = {"committed": {}}
        def receive():
            c.receive_session(wire_rx, time.monotonic, lambda s, crc_, t: 0,
                              lambda i, raw: box["committed"].__setitem__(i, raw),
                              lambda crc_: c.crc32(box["committed"][0]) == crc_)
        with patch.object(c, "T_ACK_WAIT", 0.1),                 patch.object(c, "T_GAP", 0.05),                 patch.object(c, "GAP_NACK_IDLE", 0.05),                 patch.object(c, "END_LINGER", 0.05),                 patch.object(c, "START_TIMEOUT", 5.0):
            worker = threading.Thread(target=receive)
            worker.start()
            stats = c.send_session(
                lambda i: content[i * c.CHUNK_BYTES:(i + 1) * c.CHUNK_BYTES],
                1, len(content), c.crc32(content), 7, tx_radio, time.monotonic)
            worker.join(timeout=20)
        self.assertFalse(worker.is_alive())
        self.assertEqual(box["committed"][0], content)  # file arrived intact
        self.assertEqual(stats["chunks"], 1)
        self.assertIn(expected_burst, inner.bursts)  # CHUNK_START+DATA burst
        self.assertGreater(ui.pulses, 0)


if __name__ == "__main__":
    unittest.main()
