from typing import Optional
from unittest import TestCase

from aiortc.jitterbuffer import (
    AudioJitterBuffer,
    JitterBuffer,
    JitterFrame,
    VideoJitterBuffer,
)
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
        jbuffer = AudioJitterBuffer(capacity=2)
        self.assertEqual(jbuffer._packets, [None, None])
        self.assertEqual(jbuffer._origin, None)

        jbuffer = AudioJitterBuffer(capacity=4)
        self.assertEqual(jbuffer._packets, [None, None, None, None])
        self.assertEqual(jbuffer._origin, None)

    def test_add_ordered(self) -> None:
        jbuffer = AudioJitterBuffer(capacity=4)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=0, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [0, None, None, None])
        self.assertEqual(jbuffer._origin, 0)
        self.assertFalse(request_keyframe)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=1, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [0, 1, None, None])
        self.assertEqual(jbuffer._origin, 0)
        self.assertFalse(request_keyframe)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=2, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [0, 1, 2, None])
        self.assertEqual(jbuffer._origin, 0)
        self.assertFalse(request_keyframe)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=3, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [0, 1, 2, 3])
        self.assertEqual(jbuffer._origin, 0)
        self.assertFalse(request_keyframe)

    def test_add_unordered(self) -> None:
        jbuffer = AudioJitterBuffer(capacity=4)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=1, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, 1, None, None])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(request_keyframe)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=3, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, 1, None, 3])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(request_keyframe)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=2, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, 1, 2, 3])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(request_keyframe)

    def test_add_seq_too_low_drop(self) -> None:
        jbuffer = AudioJitterBuffer(capacity=4)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=2, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, None, 2, None])
        self.assertEqual(jbuffer._origin, 2)
        self.assertFalse(request_keyframe)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=1, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, None, 2, None])
        self.assertEqual(jbuffer._origin, 2)
        self.assertFalse(request_keyframe)

    def test_add_seq_too_low_reset(self) -> None:
        jbuffer = AudioJitterBuffer(capacity=4)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=2000, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [2000, None, None, None])
        self.assertEqual(jbuffer._origin, 2000)
        self.assertFalse(request_keyframe)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=1, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertPackets(jbuffer, [None, 1, None, None])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(request_keyframe)

    def test_add_seq_too_low_reset_prefetch(self) -> None:
        """
        Audio jitter buffer, a reset releases the frames kept back.
        """
        jbuffer = AudioJitterBuffer(capacity=16, prefetch=4)
        for sequence_number in range(2000, 2005):
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=sequence_number
            )
            packet._data = b"%04d" % sequence_number
            request_keyframe, frames = jbuffer.add(packet)
        self.assertEqual(jbuffer._origin, 2001)

        packet = RtpPacket(sequence_number=1, timestamp=1)
        packet._data = b"0001"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"2001", 2001), (b"2002", 2002), (b"2003", 2003)])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(request_keyframe)

    def test_add_seq_too_low_retransmitted(self) -> None:
        """
        Video jitter buffer, late retransmissions far behind are dropped.
        """
        jbuffer = VideoJitterBuffer(capacity=128)
        for sequence_number in range(150):
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=sequence_number, marker=1
            )
            packet._data = b"%04d" % sequence_number
            packet._is_keyframe = sequence_number == 0
            jbuffer.add(packet)
        self.assertEqual(jbuffer._origin, 150)

        # Sequential retransmissions do not show the sender restarted.
        for sequence_number in [10, 11]:
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=sequence_number, marker=1
            )
            packet._data = b"%04d" % sequence_number
            request_keyframe, frames = jbuffer.add(packet, retransmitted=True)
            self.assertFrames(frames, [])
            self.assertEqual(jbuffer._origin, 150)
            self.assertFalse(request_keyframe)

        packet = RtpPacket(sequence_number=150, timestamp=150, marker=1)
        packet._data = b"0150"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0150", 150)])
        self.assertFalse(request_keyframe)

    def test_add_seq_too_high_discard_one(self) -> None:
        jbuffer = AudioJitterBuffer(capacity=4)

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
        jbuffer = AudioJitterBuffer(capacity=4)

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
        jbuffer = AudioJitterBuffer(capacity=4)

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
        jbuffer = AudioJitterBuffer(capacity=4)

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
        jbuffer = AudioJitterBuffer(capacity=4)

        jbuffer.add(RtpPacket(sequence_number=0, timestamp=1234))
        self.assertEqual(jbuffer._origin, 0)
        self.assertPackets(jbuffer, [0, None, None, None])

        jbuffer.add(RtpPacket(sequence_number=3000, timestamp=1234))
        self.assertEqual(jbuffer._origin, 3000)
        self.assertPackets(jbuffer, [3000, None, None, None])

    def test_remove(self) -> None:
        jbuffer = AudioJitterBuffer(capacity=4)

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
        jbuffer = AudioJitterBuffer(capacity=4)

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
        jbuffer = AudioJitterBuffer(capacity=16, prefetch=4)

        packet = RtpPacket(sequence_number=0, timestamp=1234)
        packet._data = b"0000"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1235)
        packet._data = b"0001"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=2, timestamp=1236)
        packet._data = b"0002"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=3, timestamp=1237)
        packet._data = b"0003"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=4, timestamp=1238)
        packet._data = b"0003"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0000", 1234)])

        packet = RtpPacket(sequence_number=5, timestamp=1239)
        packet._data = b"0004"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0001", 1235)])

    def test_remove_audio_frame_marker(self) -> None:
        """
        Audio jitter buffer, the marker bit starts a talkspurt.
        """
        jbuffer = AudioJitterBuffer(capacity=16)

        packet = RtpPacket(sequence_number=0, timestamp=1234, marker=1)
        packet._data = b"0000"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1235)
        packet._data = b"0001"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0000", 1234)])

    def test_remove_audio_frames(self) -> None:
        """
        Audio jitter buffer, a late packet completes several frames.
        """
        jbuffer = AudioJitterBuffer(capacity=16, prefetch=4)

        for sequence_number in [0, 2, 3, 4, 5, 6]:
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=1234 + sequence_number
            )
            packet._data = b"%04d" % sequence_number
            request_keyframe, frames = jbuffer.add(packet)
            self.assertFrames(frames, [])

        # All but the last 3 complete frames leave the buffer.
        packet = RtpPacket(sequence_number=1, timestamp=1235)
        packet._data = b"0001"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0000", 1234), (b"0001", 1235), (b"0002", 1236)])
        self.assertEqual(jbuffer._origin, 3)

    def test_remove_audio_frame_overflow(self) -> None:
        """
        Audio jitter buffer, an overflow releases the frames kept back.
        """
        jbuffer = AudioJitterBuffer(capacity=16, prefetch=4)

        for sequence_number in range(18):
            # Packet 6 is lost.
            if sequence_number == 6:
                continue
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=sequence_number
            )
            packet._data = b"%04d" % sequence_number
            request_keyframe, frames = jbuffer.add(packet)
        self.assertEqual(jbuffer._origin, 2)

        # The complete frames leave the buffer to make room.
        packet = RtpPacket(sequence_number=18, timestamp=18)
        packet._data = b"0018"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0002", 2), (b"0003", 3), (b"0004", 4)])
        self.assertEqual(jbuffer._origin, 5)
        self.assertFalse(request_keyframe)

    def test_remove_video_frame(self) -> None:
        """
        Video jitter buffer.
        """
        jbuffer = VideoJitterBuffer(capacity=128)

        packet = RtpPacket(sequence_number=0, timestamp=1234)
        packet._data = b"0000"
        packet._is_keyframe = True
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1234)
        packet._data = b"0001"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=2, timestamp=1234)
        packet._data = b"0002"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=3, timestamp=1235)
        packet._data = b"0003"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"000000010002", 1234)])

    def test_remove_video_frame_marker(self) -> None:
        """
        Video jitter buffer, the marker bit ends a frame.
        """
        jbuffer = VideoJitterBuffer(capacity=128)

        packet = RtpPacket(sequence_number=0, timestamp=1234)
        packet._data = b"0000"
        packet._is_keyframe = True
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1234, marker=1)
        packet._data = b"0001"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"00000001", 1234)])
        self.assertEqual(jbuffer._origin, 2)

        packet = RtpPacket(sequence_number=2, timestamp=1235, marker=1)
        packet._data = b"0002"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0002", 1235)])
        self.assertEqual(jbuffer._origin, 3)

    def test_remove_video_frame_marker_missing(self) -> None:
        """
        Video jitter buffer, the marker bit ends a frame only without a gap.
        """
        jbuffer = VideoJitterBuffer(capacity=128)

        packet = RtpPacket(sequence_number=0, timestamp=1234)
        packet._data = b"0000"
        packet._is_keyframe = True
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=2, timestamp=1234, marker=1)
        packet._data = b"0002"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])

        packet = RtpPacket(sequence_number=1, timestamp=1234)
        packet._data = b"0001"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"000000010002", 1234)])

    def test_remove_video_frames(self) -> None:
        """
        Video jitter buffer, a late packet completes several frames.
        """
        jbuffer = VideoJitterBuffer(capacity=128)

        packet = RtpPacket(sequence_number=0, timestamp=1234, marker=1)
        packet._data = b"0000"
        packet._is_keyframe = True
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0000", 1234)])

        for sequence_number in [2, 3]:
            packet = RtpPacket(
                sequence_number=sequence_number,
                timestamp=1234 + sequence_number,
                marker=1,
            )
            packet._data = b"%04d" % sequence_number
            request_keyframe, frames = jbuffer.add(packet)
            self.assertFrames(frames, [])

        # All the complete frames leave the buffer.
        packet = RtpPacket(sequence_number=1, timestamp=1235, marker=1)
        packet._data = b"0001"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0001", 1235), (b"0002", 1236), (b"0003", 1237)])
        self.assertEqual(jbuffer._origin, 4)

    def test_remove_video_keyframe_after_gap(self) -> None:
        """
        Video jitter buffer, a complete keyframe does not wait for older packets.
        """
        jbuffer = VideoJitterBuffer(capacity=128)

        # Packet 1 is lost. The keyframe is packets 3 to 5, and arrives out of order.
        packets = [
            RtpPacket(sequence_number=0, timestamp=0, marker=1),
            RtpPacket(sequence_number=2, timestamp=3000, marker=1),
            RtpPacket(sequence_number=6, timestamp=9000, marker=1),
            RtpPacket(sequence_number=5, timestamp=6000, marker=1),
            RtpPacket(sequence_number=3, timestamp=6000),
            RtpPacket(sequence_number=4, timestamp=6000),
        ]
        packets[0]._is_keyframe = True
        packets[4]._is_keyframe = True
        packets[5]._starts_frame = False
        packets[3]._starts_frame = False
        released = []
        for packet in packets:
            packet._data = b"%04d" % packet.sequence_number
            request_keyframe, frames = jbuffer.add(packet)
            self.assertFalse(request_keyframe)
            released.append([(x.data, x.timestamp) for x in frames])

        self.assertEqual(
            released,
            [
                [(b"0000", 0)],
                [],
                [],
                [],
                [],
                [(b"000300040005", 6000), (b"0006", 9000)],
            ],
        )
        self.assertEqual(jbuffer._origin, 7)

    def test_remove_video_keyframe_after_gap_incomplete(self) -> None:
        """
        Video jitter buffer, an incomplete keyframe waits for its packets.
        """
        for lost in [2, 3, 4]:
            with self.subTest(lost=lost):
                jbuffer = VideoJitterBuffer(capacity=128)

                # The keyframe is packets 2 to 4, and packet 1 is lost too.
                for sequence_number in [0, 2, 3, 4, 5]:
                    if sequence_number == lost:
                        continue
                    packet = RtpPacket(
                        sequence_number=sequence_number,
                        timestamp={0: 0, 5: 9000}.get(sequence_number, 6000),
                        marker=int(sequence_number in [0, 4, 5]),
                    )
                    packet._data = b"%04d" % sequence_number
                    packet._is_keyframe = sequence_number in [0, 2, 3, 4]
                    packet._starts_frame = sequence_number in [0, 2, 5]
                    request_keyframe, frames = jbuffer.add(packet)
                    self.assertFalse(request_keyframe)
                    self.assertEqual(len(frames), int(sequence_number == 0))
                self.assertEqual(jbuffer._origin, 1)

    def test_remove_video_frame_without_start(self) -> None:
        """
        Video jitter buffer, a frame whose start is missing is dropped.
        """
        jbuffer = VideoJitterBuffer(capacity=128)

        # The stream starts in the middle of a frame.
        packet = RtpPacket(sequence_number=0, timestamp=0, marker=1)
        packet._data = b"0000"
        packet._starts_frame = False
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])
        self.assertTrue(request_keyframe)
        self.assertEqual(jbuffer._origin, 1)

        packet = RtpPacket(sequence_number=1, timestamp=3000, marker=1)
        packet._data = b"0001"
        packet._is_keyframe = True
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0001", 3000)])
        self.assertFalse(request_keyframe)

    def test_remove_video_frame_without_start_overflow(self) -> None:
        """
        Video jitter buffer, an overflow does not release the end of a frame.
        """
        jbuffer = VideoJitterBuffer(capacity=4)

        # Packet 1 is lost, which starts the frame packet 2 ends.
        for sequence_number in [0, 2, 3]:
            packet = RtpPacket(
                sequence_number=sequence_number,
                timestamp=sequence_number * 3000,
                marker=int(sequence_number != 0),
            )
            packet._data = b"%04d" % sequence_number
            packet._starts_frame = sequence_number != 2
            request_keyframe, frames = jbuffer.add(packet)
            self.assertFrames(frames, [])
            self.assertFalse(request_keyframe)

        packet = RtpPacket(sequence_number=5, timestamp=15000, marker=1)
        packet._data = b"0005"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [])
        self.assertTrue(request_keyframe)
        self.assertEqual(jbuffer.frames_dropped, 1)

    def test_remove_padding(self) -> None:
        """
        Padding does not leave a gap, and is not released as a frame.
        """
        for jbuffer in [AudioJitterBuffer(capacity=16), VideoJitterBuffer(capacity=16)]:
            with self.subTest(jbuffer=jbuffer):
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
                    packet._is_keyframe = sequence_number == 0
                    request_keyframe, frames = jbuffer.add(packet)
                    self.assertFalse(request_keyframe)
                    released += [(x.data, x.timestamp) for x in frames]
                self.assertEqual(released, [(b"0000", 0), (b"0003", 1920)])
                self.assertEqual(jbuffer._origin, 4)

    def test_remove_video_frames_until_keyframe(self) -> None:
        """
        Video jitter buffer, frames are dropped until a keyframe.
        """
        jbuffer = VideoJitterBuffer(capacity=16)

        released = []
        for sequence_number in range(6):
            # The decoder reports an error after the fourth frame.
            if sequence_number == 4:
                jbuffer.keyframe_required = True
            packet = RtpPacket(
                sequence_number=sequence_number,
                timestamp=sequence_number * 3000,
                marker=1,
            )
            packet._data = b"%04d" % sequence_number
            packet._is_keyframe = sequence_number in [2, 5]
            request_keyframe, frames = jbuffer.add(packet)
            self.assertEqual(request_keyframe, sequence_number in [0, 1, 4])
            released += [x.data for x in frames]
        self.assertEqual(released, [b"0002", b"0003", b"0005"])
        self.assertEqual(jbuffer.frames_dropped, 3)

    def test_remove_video_frames_before_keyframe(self) -> None:
        """
        Video jitter buffer, complete frames skipped for a keyframe are counted.
        """
        jbuffer = VideoJitterBuffer(capacity=16)

        # Packet 1 is lost, and packet 5 in the middle of a frame.
        released = []
        for sequence_number, timestamp, marker in [
            (0, 0, 1),
            (2, 6000, 1),
            (3, 9000, 1),
            (4, 12000, 0),
            (6, 12000, 1),
            (7, 15000, 1),
        ]:
            packet = RtpPacket(
                sequence_number=sequence_number, timestamp=timestamp, marker=marker
            )
            packet._data = b"%04d" % sequence_number
            packet._starts_frame = sequence_number != 6
            packet._is_keyframe = sequence_number in [0, 7]
            request_keyframe, frames = jbuffer.add(packet)
            self.assertFalse(request_keyframe)
            released += [x.data for x in frames]
        self.assertEqual(released, [b"0000", b"0007"])
        self.assertEqual(jbuffer.frames_dropped, 2)

    def test_check_timeout(self) -> None:
        """
        Video jitter buffer, a keyframe is needed if there is no frame for too long.
        """
        jbuffer = VideoJitterBuffer(capacity=16)

        # The stream has to start with a keyframe.
        self.assertFalse(jbuffer.check_timeout(0.0))
        self.assertFalse(jbuffer.check_timeout(0.125))
        self.assertTrue(jbuffer.check_timeout(0.25))

        # Once it arrives, padding does not count as pending media.
        for sequence_number, data in [(0, b"0000"), (1, b"")]:
            packet = RtpPacket(
                sequence_number=sequence_number, marker=int(sequence_number == 0)
            )
            packet._data = data
            packet._is_keyframe = sequence_number == 0
            jbuffer.add(packet)
        self.assertFalse(jbuffer.check_timeout(1.0))
        self.assertFalse(jbuffer.check_timeout(2.0))

        # Packet 2 is lost.
        packet = RtpPacket(sequence_number=3, timestamp=6000, marker=1)
        packet._data = b"0003"
        jbuffer.add(packet)
        self.assertFalse(jbuffer.check_timeout(3.0))
        self.assertFalse(jbuffer.check_timeout(3.25))
        self.assertTrue(jbuffer.check_timeout(3.5))

        # It still arrives, so both frames are complete.
        packet = RtpPacket(sequence_number=2, timestamp=3000, marker=1)
        packet._data = b"0002"
        request_keyframe, frames = jbuffer.add(packet)
        self.assertFrames(frames, [(b"0002", 3000), (b"0003", 6000)])
        self.assertFalse(request_keyframe)
        self.assertFalse(jbuffer.check_timeout(4.0))

    def test_request_keyframe(self) -> None:
        """
        Video jitter buffer.
        """
        jbuffer = VideoJitterBuffer(capacity=128)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=2000, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 2000)
        self.assertFalse(request_keyframe)

        # test_add_seq_too_low_reset for video (capacity >= 128)
        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=1, timestamp=1234)
        )
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 1)
        self.assertTrue(request_keyframe)

        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=128, timestamp=1235)
        )
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 1)
        self.assertFalse(request_keyframe)

        # test_add_seq_too_high_discard_one for video (capacity >= 128)
        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=129, timestamp=1235)
        )
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 128)
        self.assertTrue(request_keyframe)

        # test_add_seq_too_high_reset for video (capacity >= 128)
        request_keyframe, frames = jbuffer.add(
            RtpPacket(sequence_number=2000, timestamp=2345)
        )
        self.assertFrames(frames, [])
        self.assertEqual(jbuffer._origin, 2000)
        self.assertTrue(request_keyframe)
