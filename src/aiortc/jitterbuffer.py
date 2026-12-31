from typing import Optional

from .mediastreams import VIDEO_CLOCK_RATE
from .rtp import RtpPacket
from .utils import uint16_add, uint32_add, uint32_gt

MAX_MISORDER = 100

# Wait up to one second for a missing video packet. All video uses a 90 kHz
# clock (RFC 7741 section 4.1, RFC 6184 section 5.1).
MAX_VIDEO_WAIT = VIDEO_CLOCK_RATE


class JitterFrame:
    def __init__(self, data: bytes, timestamp: int) -> None:
        self.data = data
        self.timestamp = timestamp


class JitterBuffer:
    """
    A jitter buffer, which puts the RTP packets of a stream back in order and
    assembles them into frames.

    :param capacity: The number of packets the buffer holds, a power of 2.
    :param prefetch: The number of complete frames needed to release the oldest.
    :param is_video: Whether the stream is video. Its frames end on the marker
        bit, and dropping packets calls for a PLI.
    """

    def __init__(
        self, capacity: int, prefetch: int = 0, is_video: bool = False
    ) -> None:
        assert capacity & (capacity - 1) == 0, "capacity must be a power of 2"
        self._capacity = capacity
        self._origin: Optional[int] = None
        self._packets: list[Optional[RtpPacket]] = [None for i in range(capacity)]
        # A frame leaves once prefetch frames are complete, keeping the others back.
        self._keep = max(prefetch - 1, 0)
        self._is_video = is_video

    @property
    def capacity(self) -> int:
        """
        The number of packets the buffer holds.
        """
        return self._capacity

    def add(
        self, packet: RtpPacket, retransmitted: bool = False
    ) -> tuple[bool, list[JitterFrame]]:
        """
        Add a packet and release the frames it completes.

        Set `retransmitted` for a packet which arrived in a retransmission.
        Returns whether a PLI should be sent because packets were dropped, and
        the released frames in order.
        """
        frames: list[JitterFrame] = []
        pli_flag = False
        if self._origin is None:
            self._origin = packet.sequence_number
            delta = 0
            misorder = 0
        else:
            delta = uint16_add(packet.sequence_number, -self._origin)
            misorder = uint16_add(self._origin, -packet.sequence_number)

        if misorder < delta:
            # A retransmission has its own sequence numbers, so one far behind does
            # not show that the sender restarted (RFC 4588 section 4).
            if misorder >= MAX_MISORDER and not retransmitted:
                # Release the complete frames, including the ones kept back.
                frames += self._remove_frames(keep=0)
                self.remove(self.capacity)
                self._origin = packet.sequence_number
                delta = misorder = 0
                if self._is_video:
                    pli_flag = True
            else:
                return pli_flag, []

        if delta >= self.capacity:
            # Release the complete frames, including the ones kept back, then
            # remove just enough frames to fit the received packet.
            frames += self._remove_frames(keep=0)
            delta = uint16_add(packet.sequence_number, -self._origin)
            if delta >= self.capacity:
                excess = delta - self.capacity + 1
                if self.smart_remove(excess):
                    self._origin = packet.sequence_number
                if self._is_video:
                    pli_flag = True

        pos = packet.sequence_number % self._capacity
        self._packets[pos] = packet
        frames += self._remove_frames(keep=self._keep)

        # A packet which left the buffer has no missing packet before it.
        # Skip giving up if we already released frames or flagged a loss, so
        # frames from separate loss events are not merged under one PLI flag.
        if (
            self._is_video
            and not pli_flag
            and not frames
            and self._packets[pos] is packet
        ):
            gave_up, released = self.give_up(packet.timestamp)
            pli_flag = pli_flag or gave_up
            frames += released

        return pli_flag, frames

    def give_up(self, timestamp: int) -> tuple[bool, list[JitterFrame]]:
        """
        Give up on the missing video packets whose retransmission is overdue at
        the given RTP timestamp, and release the frames which waited for them.

        Stops once at least one complete frame has been released so frames from
        subsequent overdue gaps are handled in a separate batch with their own
        PLI flag.

        Returns whether a PLI should be sent because packets were dropped, and
        the released frames in order.
        """
        frames: list[JitterFrame] = []
        pli_flag = False
        while not frames and (gap := self._find_overdue_gap(timestamp)) is not None:
            # Remove the frame of the missing packet.
            self.smart_remove(gap + 1)
            pli_flag = True
            frames += self._remove_frames(keep=self._keep)
        return pli_flag, frames

    def _find_overdue_gap(self, timestamp: int) -> Optional[int]:
        """
        Find the position of the first missing packet, if a packet is held after
        it and the oldest packet held is more than `MAX_VIDEO_WAIT` old.
        """
        gap = None
        oldest = None
        for count in range(self._capacity):
            packet = self._packets[(self._origin + count) % self._capacity]
            if packet is None:
                if gap is None:
                    gap = count
                continue
            if oldest is None:
                oldest = packet
                if not uint32_gt(
                    timestamp, uint32_add(oldest.timestamp, MAX_VIDEO_WAIT)
                ):
                    return None
            if gap is not None:
                return gap
        return None

    def _remove_frames(self, keep: int) -> list[JitterFrame]:
        """
        Release the complete frames which precede the first missing packet,
        except the last `keep` of them.
        """
        # Find where the complete frames end, up to the first missing packet.
        ends: list[int] = []
        start = 0
        timestamp = None

        for count in range(self.capacity):
            pos = (self._origin + count) % self._capacity
            packet = self._packets[pos]
            if packet is None:
                break
            if count == start:
                timestamp = packet.timestamp
            elif packet.timestamp != timestamp:
                ends.append(count)
                start = count
                timestamp = packet.timestamp
            if self._is_video and packet.marker:
                # The marker bit flags the last packet of a video frame
                # (RFC 7741 section 4.1, RFC 6184 section 5.1).
                ends.append(count + 1)
                start = count + 1

        # Release the complete frames, except the last ones to keep back.
        frames: list[JitterFrame] = []
        start = 0
        for end in ends[: max(len(ends) - keep, 0)]:
            packets = [
                self._packets[(self._origin + i) % self._capacity]
                for i in range(start, end)
            ]
            data = b"".join([x._data for x in packets])
            # Padding only fills its sequence number, it is not a frame.
            if data:
                frames.append(JitterFrame(data=data, timestamp=packets[0].timestamp))
            start = end
        self.remove(start)
        return frames

    def remove(self, count: int) -> None:
        """
        Remove `count` packets from the start of the buffer.
        """
        assert count <= self._capacity
        for i in range(count):
            pos = self._origin % self._capacity
            self._packets[pos] = None
            self._origin = uint16_add(self._origin, 1)

    def smart_remove(self, count: int) -> bool:
        """
        Remove at least `count` packets from the start of the buffer, then the
        rest of the frame they end in, so that no partial frame is decoded.

        Returns whether the whole buffer was emptied.
        """
        timestamp = None
        for i in range(self._capacity):
            pos = self._origin % self._capacity
            packet = self._packets[pos]
            if packet is not None:
                if i >= count and timestamp != packet.timestamp:
                    break
                timestamp = packet.timestamp
            self._packets[pos] = None
            self._origin = uint16_add(self._origin, 1)
            if i == self._capacity - 1:
                return True
        return False
