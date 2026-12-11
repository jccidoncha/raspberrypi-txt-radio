"""Deterministic half-duplex model; not an RF or timing measurement."""
from collections import deque
import unittest

import cstp24 as c


class HalfDuplexPeer:
    def __init__(self, first_ack):
        self.first_ack = first_ack
        self.committed = False
        self.clock = 0.0
        self.pending = deque()
        self.bursts = []
        self.singles = []
        self.missed_duplicates = 0

    def reply(self, kind, session, *fields):
        self.pending.append(c.frame(kind, session, 0, c._BODY[kind].pack(*fields)))

    def send(self, frame):
        kind, session, _, _ = c.parse(frame)
        self.singles.append(kind)
        if kind == c.SESSION_INIT:
            self.reply(c.SESSION_ACK, session, c.OK_NEW, 0, 0)
        elif kind == c.CHUNK_START and self.committed:
            self.reply(c.CHUNK_ACK, session, 0, 0)
        elif kind == c.SESSION_END:
            self.reply(c.SESSION_END_ACK, session, 0)
        return True

    def send_burst(self, frames):
        parsed = [c.parse(frame) for frame in frames]
        self.bursts.append([frame[0] for frame in parsed])
        for kind, session, _, _ in parsed:
            if kind == c.CHUNK_START and self.committed:
                self.missed_duplicates += 1  # Cannot hear RX's immediate reply.
        if parsed and not self.committed:
            self.committed = True
            if self.first_ack:
                self.reply(c.CHUNK_ACK, parsed[-1][1], 0, 0)
        return [True] * len(parsed)

    def receive(self, timeout):
        if self.pending:
            return self.pending.popleft()
        self.clock += timeout
        return None


class RetryStartAckTests(unittest.TestCase):
    def transfer(self, peer):
        payload = b"one block, one data frame"
        return c.send_session(lambda _: payload, 1, len(payload), c.crc32(payload),
                              7, peer, lambda: peer.clock)

    def test_already_saved_block_recovers_after_first_ack_lost(self):
        peer = HalfDuplexPeer(first_ack=False)
        stats = self.transfer(peer)
        self.assertEqual(peer.bursts, [[c.CHUNK_START, c.CHUNK_DATA]])
        self.assertEqual(peer.singles, [c.SESSION_INIT, c.CHUNK_START, c.SESSION_END])
        self.assertEqual(stats["chunk_retries"], 1)
        self.assertEqual(stats["data_frames"], 1)
        self.assertEqual(peer.missed_duplicates, 0)

    def test_first_attempt_still_sends_start_and_data_as_one_burst(self):
        peer = HalfDuplexPeer(first_ack=True)
        stats = self.transfer(peer)
        self.assertEqual(peer.bursts, [[c.CHUNK_START, c.CHUNK_DATA]])
        self.assertEqual(peer.singles, [c.SESSION_INIT, c.SESSION_END])
        self.assertEqual(stats["chunk_retries"], 0)
        self.assertEqual(peer.clock, 0.0)

    def test_uncommitted_receiver_gets_burst_of_data_after_retry_start(self):
        peer = HalfDuplexPeer(first_ack=True)
        send = peer.send_burst
        def lose_first_burst(frames):
            if not peer.bursts:
                peer.bursts.append([c.parse(frame)[0] for frame in frames])
                return [False] * len(frames)
            return send(frames)
        peer.send_burst = lose_first_burst
        stats = self.transfer(peer)
        self.assertEqual(peer.bursts, [[c.CHUNK_START, c.CHUNK_DATA], [c.CHUNK_DATA]])
        self.assertAlmostEqual(peer.clock, c.T_ACK_WAIT + c.RETRY_START_ACK_WAIT)
        self.assertEqual(stats["chunk_retries"], 1)
