"""Regression tests for the deadline-expiry stream poisoning found on hardware
(2026-12-01, team D field test): a routine budget expiry raised _DeadlineExpired
(a TimeoutError, hence an OSError) inside _DeadlineSocket._call, which marked
io.broken=True and cascaded into "radio cleanup/recovery failed" on both Pis.
A budget expiry before a command is sent or after its full reply leaves the
command stream intact and must NOT poison it; only a genuine mid-command
socket failure may."""
import socket
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import radio_adapter as ra


class FakeRawSocket:
    """pigpio command socket: every command completes instantly and fully."""

    def __init__(self):
        self.timeout = None

    def settimeout(self, value):
        self.timeout = value

    def send(self, data):
        return len(data)

    def sendall(self, data):
        pass

    def recv(self, count):
        return b"\x00" * count


class FakePi:
    def __init__(self):
        class SL:
            pass
        self.sl = SL()
        self.sl.s = FakeRawSocket()
        self._notify = None

    def wait_for_edge(self, gpio, edge, timeout=60.0):
        time.sleep(0.05)  # real pigpio 1.78 _wait_for_edge: 50 ms steps
        return False


def make_io():
    io = ra._PiIO.__new__(ra._PiIO)
    io.pi = FakePi()
    io.enabled, io.handles, io.deadline = True, [], None
    io.broken = io.reply_pending = False
    io.pi.sl.s = ra._DeadlineSocket(io.pi.sl.s, io)
    return io


class DeadlineBudgetTests(unittest.TestCase):
    def test_expiry_before_send_keeps_stream_usable(self):
        io = make_io()
        try:
            with io.budget(0.001):
                time.sleep(0.002)  # deadline passes between commands
                with self.assertRaises(ra._DeadlineExpired):
                    io.pi.sl.s.sendall(b"cmd")
        except ra._DeadlineExpired:
            pass  # budget exit check, caught by send()/receive() in production
        self.assertFalse(io.broken)
        io.deadline = None
        self.assertEqual(io.pi.sl.s.recv(4), b"\x00" * 4)  # radio still usable

    def test_expiry_after_full_reply_keeps_stream_usable(self):
        io = make_io()
        try:
            with io.budget(0.001):
                io.pi.sl.s.sendall(b"cmd")
                io.pi.sl.s.recv(4)  # reply fully consumed
                time.sleep(0.002)   # deadline passes between commands
                with self.assertRaises(ra._DeadlineExpired):
                    io.pi.sl.s.sendall(b"next")
        except ra._DeadlineExpired:
            pass
        self.assertFalse(io.broken)

    def test_expiry_with_reply_still_owed_poisons(self):
        """Expiry between a command's send and its reply orphans the reply:
        the stream is no longer trustable (pre-existing safety, kept)."""
        io = make_io()
        with self.assertRaises(ra._DeadlineExpired):
            with io.budget(0.001):
                io.pi.sl.s.sendall(b"cmd")  # reply now owed
                time.sleep(0.002)
                io.pi.sl.s.recv(4)
        self.assertTrue(io.broken)

    def test_rx_gap_poll_stays_within_budget(self):
        """Fixed field failure shape: receive now polls in RX_POLL steps
        instead of one 50 ms wait_for_edge tick, so a T_GAP budget (5 ms)
        expires as a routine deadline inside the poll, not a dead radio."""
        io = make_io()
        with self.assertRaises(ra._DeadlineExpired):
            with io.budget(0.005):  # cstp24 T_GAP
                try:
                    while True:
                        io.sleep(min(io.remaining(), ra.RX_POLL))
                except ra._DeadlineExpired:
                    pass  # routine poll expiry at the deadline
                io.pi.sl.s.sendall(b"cmd")  # stream still consistent
        self.assertFalse(io.broken)

    def test_genuine_mid_reply_timeout_still_poisons(self):
        io = make_io()

        class BadRaw(FakeRawSocket):
            def recv(self, count):
                raise socket.timeout("timed out")  # reply may arrive late

        io.pi.sl.s.raw = BadRaw()
        with self.assertRaises(OSError):
            io.pi.sl.s.recv(4)
        self.assertTrue(io.broken)
        with self.assertRaisesRegex(OSError, "command stream failed"):
            io.pi.sl.s.recv(4)

    def test_closed_socket_still_poisons(self):
        io = make_io()

        class ClosedRaw(FakeRawSocket):
            def recv(self, count):
                return b""

        io.pi.sl.s.raw = ClosedRaw()
        with self.assertRaises(OSError):
            io.pi.sl.s.recv(4)
        self.assertTrue(io.broken)


if __name__ == "__main__":
    unittest.main()
