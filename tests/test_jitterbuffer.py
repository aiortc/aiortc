from typing import Optional
from unittest import TestCase

from aiortc.jitterbuffer import JitterBuffer, JitterFrame
from aiortc.rtp import RtpPacket


class JitterBufferTest(TestCase):
    def assertFrames(
        self, frames: list[JitterFrame], expected: list[tuple[bytes, int]]
    ) -> None:
        self.assertEqual([(x.data, x.timestamp) for x in frames], expected)

    def assertPackets(
        self, jbuffer: JitterBuffer, expected: list[Optional[int]]
    ) -> None:
        found = [x.sequence_number if x else None for x in jbuffer._packets]
        self.assertEqual(found, expected)

    def test_create(self) -> None:
        jbuffer = JitterBuffer(capacity=2)
        self.assertEqual(jbuffer._packets, [None, None])
        self.assertEqual(jbuffer._origin, None)

        jbuffer = JitterBuffer(capacity=4)
        self.assertEqual(jbuffer._packets, [None, None, None, None])
        self.assertEqual(jbuffer._origin, None)

    def test_add_ordered(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=0, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [0, None, None, None])
        self.assertEqual(jbuffer._origin, 0)
        self.assertFalse(pli_flag)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [0, 1, None, None])
        self.assertEqual(jbuffer._origin, 0)
        self.assertFalse(pli_flag)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=2, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [0, 1, 2, None])
        self.assertEqual(jbuffer._origin, 0)
        self.assertFalse(pli_flag)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=3, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [0, 1, 2, 3])
        self.assertEqual(jbuffer._origin, 0)
        self.assertFalse(pli_flag)

    def test_add_unordered(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, 1, None, None])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(pli_flag)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=3, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, 1, None, 3])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(pli_flag)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=2, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, 1, 2, 3])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(pli_flag)

    def test_add_seq_too_low_drop(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=2, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, None, 2, None])
        self.assertEqual(jbuffer._origin, 2)
        self.assertFalse(pli_flag)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, None, 2, None])
        self.assertEqual(jbuffer._origin, 2)
        self.assertFalse(pli_flag)

    def test_add_seq_too_low_reset(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=2000, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [2000, None, None, None])
        self.assertEqual(jbuffer._origin, 2000)
        self.assertFalse(pli_flag)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, 1, None, None])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(pli_flag)

    def test_add_seq_too_low_reset_prefetch(self) -> None:
        """
        Audio jitter buffer, a reset releases the frames kept back.
        """
        jbuffer = JitterBuffer(capacity=16, prefetch=4)
        for sequence_number in range(2000, 2005):
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=sequence_number
            )
            packet._data = b"%04d" % sequence_number
            pli_flag, frames = jbuffer.add(packet)
        self.assertEqual(jbuffer._origin, 2001)

        packet = RtpPacket(sequence_number=1, timestamp=1)
        packet._data = b"0001"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"2001", 2001), (b"2002", 2002), (b"2003", 2003)])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(pli_flag)

    def test_add_seq_too_low_retransmitted(self) -> None:
        """
        Video jitter buffer, late retransmissions far behind are dropped.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)
        for sequence_number in range(150):
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=sequence_number, marker=1
            )
            packet._data = b"%04d" % sequence_number
            jbuffer.add(packet)
        self.assertEqual(jbuffer._origin, 150)

        # Sequential retransmissions do not show the sender restarted.
        for sequence_number in [10, 11]:
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=sequence_number, marker=1
            )
            packet._data = b"%04d" % sequence_number
            pli_flag, frames = jbuffer.add(packet, retransmitted=True)
            self.assertFrames(frames, [])
            self.assertEqual(jbuffer._origin, 150)
            self.assertFalse(pli_flag)

        packet = RtpPacket(sequence_number=150, timestamp=150, marker=1)
        packet._data = b"0150"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0150", 150)])
        self.assertFalse(pli_flag)

    def test_add_seq_too_high_discard_one(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        jbuffer.add(RtpPacket(sequence_number=0, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=2, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=3, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=4, timestamp=1234))
        self.assertEqual(jbuffer._origin, 4)

        self.assertPackets(jbuffer, [4, None, None, None])

    def test_add_seq_too_high_discard_one_v2(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        jbuffer.add(RtpPacket(sequence_number=0, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=2, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=3, timestamp=1235))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=4, timestamp=1235))
        self.assertEqual(jbuffer._origin, 3)

        self.assertPackets(jbuffer, [4, None, None, 3])

    def test_add_seq_too_high_discard_four(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        jbuffer.add(RtpPacket(sequence_number=0, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=3, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=7, timestamp=1235))
        self.assertEqual(jbuffer._origin, 7)

        self.assertPackets(jbuffer, [None, None, None, 7])

    def test_add_seq_too_high_discard_more(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        jbuffer.add(RtpPacket(sequence_number=0, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=2, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=3, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)

        jbuffer.add(RtpPacket(sequence_number=8, timestamp=1234))
        self.assertEqual(jbuffer._origin, 8)

        self.assertPackets(jbuffer, [8, None, None, None])

    def test_add_seq_too_high_reset(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        jbuffer.add(RtpPacket(sequence_number=0, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)
        self.assertPackets(jbuffer, [0, None, None, None])

        jbuffer.add(RtpPacket(sequence_number=3000, timestamp=1234))
        self.assertEqual(jbuffer._origin, 3000)
        self.assertPackets(jbuffer, [3000, None, None, None])

    def test_remove(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        jbuffer.add(RtpPacket(sequence_number=0, timestamp=1234))
        jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        jbuffer.add(RtpPacket(sequence_number=2, timestamp=1234))
        jbuffer.add(RtpPacket(sequence_number=3, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)
        self.assertPackets(jbuffer, [0, 1, 2, 3])

        # remove 1 packet
        jbuffer.remove(1)
        self.assertEqual(jbuffer._origin, 1)
        self.assertPackets(jbuffer, [None, 1, 2, 3])

        # remove 2 packets
        jbuffer.remove(2)
        self.assertEqual(jbuffer._origin, 3)
        self.assertPackets(jbuffer, [None, None, None, 3])

    def test_smart_remove(self) -> None:
        jbuffer = JitterBuffer(capacity=4)

        jbuffer.add(RtpPacket(sequence_number=0, timestamp=1234))
        jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        jbuffer.add(RtpPacket(sequence_number=3, timestamp=1235))
        self.assertEqual(jbuffer._origin, 0)
        self.assertPackets(jbuffer, [0, 1, None, 3])

        # remove 1 packet
        jbuffer.smart_remove(1)
        self.assertEqual(jbuffer._origin, 3)
        self.assertPackets(jbuffer, [None, None, None, 3])

    def test_remove_audio_frame(self) -> None:
        """
        Audio jitter buffer.
        """
        jbuffer = JitterBuffer(capacity=16, prefetch=4)

        packet = RtpPacket(sequence_number=0, timestamp=1234)
        packet._data = b"0000"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1235)
        packet._data = b"0001"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=2, timestamp=1236)
        packet._data = b"0002"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=3, timestamp=1237)
        packet._data = b"0003"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=4, timestamp=1238)
        packet._data = b"0003"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0000", 1234)])

        packet = RtpPacket(sequence_number=5, timestamp=1239)
        packet._data = b"0004"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0001", 1235)])

    def test_remove_audio_frame_marker(self) -> None:
        """
        Audio jitter buffer, the marker bit starts a talkspurt.
        """
        jbuffer = JitterBuffer(capacity=16)

        packet = RtpPacket(sequence_number=0, timestamp=1234, marker=1)
        packet._data = b"0000"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1235)
        packet._data = b"0001"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0000", 1234)])

    def test_remove_audio_frames(self) -> None:
        """
        Audio jitter buffer, a late packet completes several frames.
        """
        jbuffer = JitterBuffer(capacity=16, prefetch=4)

        for sequence_number in [0, 2, 3, 4, 5, 6]:
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=1234 + sequence_number
            )
            packet._data = b"%04d" % sequence_number
            pli_flag, frames = jbuffer.add(packet)
            self.assertFrames(frames, [])

        # All but the last 3 complete frames leave the buffer.
        packet = RtpPacket(sequence_number=1, timestamp=1235)
        packet._data = b"0001"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0000", 1234), (b"0001", 1235), (b"0002", 1236)])
        self.assertEqual(jbuffer._origin, 3)

    def test_remove_audio_frame_overflow(self) -> None:
        """
        Audio jitter buffer, an overflow releases the frames kept back.
        """
        jbuffer = JitterBuffer(capacity=16, prefetch=4)

        for sequence_number in range(18):
            # Packet 6 is lost.
            if sequence_number == 6:
                continue
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=sequence_number
            )
            packet._data = b"%04d" % sequence_number
            pli_flag, frames = jbuffer.add(packet)
        self.assertEqual(jbuffer._origin, 2)

        # The complete frames leave the buffer to make room.
        packet = RtpPacket(sequence_number=18, timestamp=18)
        packet._data = b"0018"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0002", 2), (b"0003", 3), (b"0004", 4)])
        self.assertEqual(jbuffer._origin, 5)
        self.assertFalse(pli_flag)

    def test_remove_video_frame(self) -> None:
        """
        Video jitter buffer.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        packet = RtpPacket(sequence_number=0, timestamp=1234)
        packet._data = b"0000"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1234)
        packet._data = b"0001"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=2, timestamp=1234)
        packet._data = b"0002"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=3, timestamp=1235)
        packet._data = b"0003"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"000000010002", 1234)])

    def test_remove_video_frame_marker(self) -> None:
        """
        Video jitter buffer, the marker bit ends a frame.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        packet = RtpPacket(sequence_number=0, timestamp=1234)
        packet._data = b"0000"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1234, marker=1)
        packet._data = b"0001"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"00000001", 1234)])
        self.assertEqual(jbuffer._origin, 2)

        packet = RtpPacket(sequence_number=2, timestamp=1235, marker=1)
        packet._data = b"0002"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0002", 1235)])
        self.assertEqual(jbuffer._origin, 3)

    def test_remove_video_frame_marker_missing(self) -> None:
        """
        Video jitter buffer, the marker bit ends a frame only without a gap.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        packet = RtpPacket(sequence_number=0, timestamp=1234)
        packet._data = b"0000"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=2, timestamp=1234, marker=1)
        packet._data = b"0002"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1234)
        packet._data = b"0001"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"000000010002", 1234)])

    def test_remove_video_frames(self) -> None:
        """
        Video jitter buffer, a late packet completes several frames.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        packet = RtpPacket(sequence_number=0, timestamp=1234, marker=1)
        packet._data = b"0000"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0000", 1234)])

        for sequence_number in [2, 3]:
            packet = RtpPacket(
                sequence_number=sequence_number,
                timestamp=1234 + sequence_number,
                marker=1,
            )
            packet._data = b"%04d" % sequence_number
            pli_flag, frames = jbuffer.add(packet)
            self.assertFrames(frames, [])

        # All the complete frames leave the buffer.
        packet = RtpPacket(sequence_number=1, timestamp=1235, marker=1)
        packet._data = b"0001"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0001", 1235), (b"0002", 1236), (b"0003", 1237)])
        self.assertEqual(jbuffer._origin, 4)

    def test_remove_video_frame_overdue(self) -> None:
        """
        Video jitter buffer, a missing packet is given up on after a second.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        # The first frame is packets 0 to 2, and packet 1 is lost.
        packets = [
            RtpPacket(sequence_number=0, timestamp=0),
            RtpPacket(sequence_number=2, timestamp=0, marker=1),
        ]

        # The next frames are complete, with one packet each.
        for sequence_number in range(3, 33):
            packets.append(
                RtpPacket(
                    sequence_number=sequence_number,
                    timestamp=(sequence_number - 2) * 3000,
                    marker=1,
                )
            )

        for packet in packets:
            packet._data = b"%04d" % packet.sequence_number
            pli_flag, frames = jbuffer.add(packet)
            self.assertFrames(frames, [])
            self.assertFalse(pli_flag)

        # One second after the first frame, it is dropped.
        packet = RtpPacket(sequence_number=33, timestamp=93000, marker=1)
        packet._data = b"0033"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"%04d" % i, (i - 2) * 3000) for i in range(3, 34)])
        self.assertEqual(jbuffer._origin, 34)
        self.assertTrue(pli_flag)

    def test_remove_video_frames_overdue(self) -> None:
        """
        Video jitter buffer, several missing packets are given up on at once.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        # Packet 1 of the first frame and packet 4 of the second frame are lost.
        packets = [
            RtpPacket(sequence_number=0, timestamp=0),
            RtpPacket(sequence_number=2, timestamp=0, marker=1),
            RtpPacket(sequence_number=3, timestamp=3000),
            RtpPacket(sequence_number=5, timestamp=3000, marker=1),
        ]
        for packet in packets:
            packet._data = b"%04d" % packet.sequence_number
            pli_flag, frames = jbuffer.add(packet)
            self.assertFrames(frames, [])
            self.assertFalse(pli_flag)

        # After a pause, both incomplete frames are dropped.
        packet = RtpPacket(sequence_number=6, timestamp=120000, marker=1)
        packet._data = b"0006"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0006", 120000)])
        self.assertEqual(jbuffer._origin, 7)
        self.assertTrue(pli_flag)

    def test_give_up(self) -> None:
        """
        Video jitter buffer, a missing packet is given up on without a new packet.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        # Packet 1 of the first frame is lost.
        for packet in [
            RtpPacket(sequence_number=0, timestamp=0),
            RtpPacket(sequence_number=2, timestamp=0, marker=1),
            RtpPacket(sequence_number=3, timestamp=3000, marker=1),
        ]:
            packet._data = b"%04d" % packet.sequence_number
            pli_flag, frames = jbuffer.add(packet)
            self.assertFrames(frames, [])
            self.assertFalse(pli_flag)

        # After exactly a second, the packet may still arrive.
        pli_flag, frames = jbuffer.give_up(90000)
        self.assertFrames(frames, [])
        self.assertFalse(pli_flag)

        pli_flag, frames = jbuffer.give_up(90001)
        self.assertFrames(frames, [(b"0003", 3000)])
        self.assertEqual(jbuffer._origin, 4)
        self.assertTrue(pli_flag)

        # There is nothing left to give up on.
        pli_flag, frames = jbuffer.give_up(180000)
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 4)
        self.assertFalse(pli_flag)

    def test_give_up_two_losses_separate_batches(self) -> None:
        """
        Video jitter buffer, two overdue losses separated by a complete frame
        are released in separate batches so each loss carries its own PLI flag.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        # Packets 1 and 3 are lost; frames 2 and 4 are complete.
        for seq, ts in [(0, 0), (2, 6000), (4, 12000)]:
            packet = RtpPacket(sequence_number=seq, timestamp=ts, marker=1)
            packet._data = b"%04d" % seq
            pli_flag, frames = jbuffer.add(packet)
            if seq == 0:
                self.assertFrames(frames, [(b"0000", 0)])
            else:
                self.assertFrames(frames, [])
            self.assertFalse(pli_flag)

        # Both packet 1 (next frame ts=6000) and packet 3 (next frame ts=12000)
        # are overdue at timestamp=102001 (> 12000 + MAX_VIDEO_WAIT).
        # First give_up drops packet 1 and releases only frame 2.
        pli_flag, frames = jbuffer.give_up(102001)
        self.assertFrames(frames, [(b"0002", 6000)])
        self.assertEqual(jbuffer._origin, 3)
        self.assertTrue(pli_flag)

        # Second give_up drops packet 3 and releases frame 4 with its own PLI flag.
        pli_flag, frames = jbuffer.give_up(102001)
        self.assertFrames(frames, [(b"0004", 12000)])
        self.assertEqual(jbuffer._origin, 5)
        self.assertTrue(pli_flag)

        # Nothing left to give up on.
        pli_flag, frames = jbuffer.give_up(102001)
        self.assertFrames(frames, [])
        self.assertFalse(pli_flag)

    def test_add_overflow_does_not_merge_give_up(self) -> None:
        """
        Video jitter buffer, overflow removal in add() does not also run
        give_up() in the same call and merge a later loss into the same batch.
        """
        jbuffer = JitterBuffer(capacity=16, is_video=True)

        for seq, ts in [(0, 0), (2, 6000), (4, 12000)]:
            packet = RtpPacket(sequence_number=seq, timestamp=ts, marker=1)
            packet._data = b"%04d" % seq
            jbuffer.add(packet)

        # Packet 17 overflows capacity (origin=1, delta=16), skipping packet 1
        # and releasing frame 2; packet 3 must not also be given up on here.
        packet = RtpPacket(sequence_number=17, timestamp=120000, marker=1)
        packet._data = b"0017"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0002", 6000)])
        self.assertEqual(jbuffer._origin, 3)
        self.assertTrue(pli_flag)

        # A subsequent give_up drops packet 3 and releases frame 4 separately.
        pli_flag, frames = jbuffer.give_up(120000)
        self.assertFrames(frames, [(b"0004", 12000)])
        self.assertEqual(jbuffer._origin, 5)
        self.assertTrue(pli_flag)

    def test_give_up_no_gap(self) -> None:
        """
        Video jitter buffer, a frame which is not missing any packet is kept.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        # The sender pauses without setting the marker bit.
        packet = RtpPacket(sequence_number=0, timestamp=0)
        packet._data = b"0000"
        jbuffer.add(packet)
        pli_flag, frames = jbuffer.give_up(180000)
        self.assertFrames(frames, [])
        self.assertFalse(pli_flag)

        # The frame is released once the sender resumes.
        packet = RtpPacket(sequence_number=1, timestamp=270000)
        packet._data = b"0001"
        pli_flag, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0000", 0)])
        self.assertFalse(pli_flag)

    def test_remove_padding(self) -> None:
        """
        Padding does not leave a gap, and is not released as a frame.
        """
        for is_video in [False, True]:
            with self.subTest(is_video=is_video):
                jbuffer = JitterBuffer(capacity=16, is_video=is_video)
                released = []
                for sequence_number, timestamp, data in [
                    (0, 0, b"0000"),
                    (1, 0, b""),
                    (2, 960, b""),
                    (3, 1920, b"0003"),
                    (4, 2880, b"0004"),
                ]:
                    packet = RtpPacket(
                        sequence_number=sequence_number,
                        timestamp=timestamp,
                        marker=int(sequence_number == 0),
                    )
                    packet._data = data
                    pli_flag, frames = jbuffer.add(packet)
                    self.assertFalse(pli_flag)
                    released += [(x.data, x.timestamp) for x in frames]
                self.assertEqual(released, [(b"0000", 0), (b"0003", 1920)])
                self.assertEqual(jbuffer._origin, 4)

    def test_pli_flag(self) -> None:
        """
        Video jitter buffer.
        """
        jbuffer = JitterBuffer(capacity=128, is_video=True)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=2000, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 2000)
        self.assertFalse(pli_flag)

        # test_add_seq_too_low_reset for video (capacity >= 128)
        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=1, timestamp=1234))
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 1)
        self.assertTrue(pli_flag)

        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=128, timestamp=1235))
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(pli_flag)

        # test_add_seq_too_high_discard_one for video (capacity >= 128)
        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=129, timestamp=1235))
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 128)
        self.assertTrue(pli_flag)

        # test_add_seq_too_high_reset for video (capacity >= 128)
        pli_flag, frames = jbuffer.add(RtpPacket(sequence_number=2000, timestamp=2345))
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 2000)
        self.assertTrue(pli_flag)
