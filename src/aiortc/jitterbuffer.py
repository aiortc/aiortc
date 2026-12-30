from abc import ABCMeta, abstractmethod
from typing import Optional

from .rtcrtpparameters import RTCRtpCodecParameters
from .rtp import RtpPacket
from .utils import uint16_add, uint16_gt

# How long to wait for a decodable frame while media is pending before a keyframe
# is needed. Unless one is needed anyway, leave time to repeat a NACK.
# libwebrtc also uses 200 ms if it needs a keyframe.
FRAME_TIMEOUT = 0.5
KEYFRAME_TIMEOUT = 0.2

MAX_MISORDER = 100


class JitterFrame:
    def __init__(
        self,
        data: bytes,
        timestamp: int,
        is_keyframe: bool = False,
        has_start: bool = True,
        codec: Optional[RTCRtpCodecParameters] = None,
    ) -> None:
        self.data = data
        self.timestamp = timestamp
        self.is_keyframe = is_keyframe
        self.has_start = has_start
        self.codec = codec


class JitterBuffer(metaclass=ABCMeta):
    """
    Base class for jitter buffers, which put the RTP packets of a stream back in
    order and assemble them into frames.

    :param capacity: The number of packets the buffer holds, a power of 2.
    """

    # Whether the marker bit flags the last packet of a frame.
    _marker_ends_frame = False

    def __init__(self, capacity: int) -> None:
        assert capacity & (capacity - 1) == 0, "capacity must be a power of 2"
        self._capacity = capacity
        # The number of complete frames which were dropped.
        self.frames_dropped = 0
        # The number of complete frames to keep back.
        self._keep = 0
        self._origin: Optional[int] = None
        self._packets: list[Optional[RtpPacket]] = [None for i in range(capacity)]

    @property
    def capacity(self) -> int:
        """
        The number of packets the buffer holds.
        """
        return self._capacity

    @abstractmethod
    def add(
        self, packet: RtpPacket, retransmitted: bool = False
    ) -> tuple[bool, list[JitterFrame]]:
        """
        Add a packet and release the frames it completes.

        Set `retransmitted` for a packet which arrived in a retransmission.
        Returns whether to request a keyframe because something was dropped, and the
        frames which can be decoded in order.
        """

    def _insert(
        self, packet: RtpPacket, retransmitted: bool
    ) -> tuple[bool, list[JitterFrame]]:
        """
        Insert a packet and remove the frames it completes.

        Returns whether packets were dropped, and the frames in order.
        """
        frames: list[JitterFrame] = []
        dropped = False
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
                dropped = True
            else:
                return dropped, []

        if delta >= self.capacity:
            # Release the complete frames, including the ones kept back, then
            # remove just enough frames to fit the received packet.
            frames += self._remove_frames(keep=0)
            delta = uint16_add(packet.sequence_number, -self._origin)
            if delta >= self.capacity:
                excess = delta - self.capacity + 1
                if self.smart_remove(excess):
                    self._origin = packet.sequence_number
                dropped = True

        self._packets[packet.sequence_number % self._capacity] = packet
        frames += self._remove_frames(keep=self._keep)
        return dropped, frames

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
            if self._marker_ends_frame and packet.marker:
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
                frames.append(
                    JitterFrame(
                        data=data,
                        timestamp=packets[0].timestamp,
                        is_keyframe=any(x._is_keyframe for x in packets),
                        has_start=packets[0]._starts_frame,
                        codec=packets[0]._codec,
                    )
                )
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


class AudioJitterBuffer(JitterBuffer):
    """
    A jitter buffer for audio, which puts packets back in order and keeps a fixed
    number of complete frames back.

    :param capacity: The number of packets the buffer holds, a power of 2.
    :param prefetch: The number of complete frames needed to release the oldest.
    """

    def __init__(self, capacity: int, prefetch: int = 0) -> None:
        super().__init__(capacity)
        self._keep = max(prefetch - 1, 0)

    def add(
        self, packet: RtpPacket, retransmitted: bool = False
    ) -> tuple[bool, list[JitterFrame]]:
        return False, self._insert(packet, retransmitted)[1]


class VideoJitterBuffer(JitterBuffer):
    """
    A jitter buffer for video, which releases frames as soon as they are complete.

    It only gives up on missing packets if a complete keyframe follows them. Frames
    are dropped until a keyframe if they reference pictures the decoder lacks.

    :param capacity: The number of packets the buffer holds, a power of 2.
    """

    # RFC 7741 section 4.1, RFC 6184 section 5.1.
    _marker_ends_frame = True

    def __init__(self, capacity: int) -> None:
        super().__init__(capacity)
        self.keyframe_required = True
        # Since when media is pending without a decodable frame.
        self._waiting_since: Optional[float] = None

    def add(
        self, packet: RtpPacket, retransmitted: bool = False
    ) -> tuple[bool, list[JitterFrame]]:
        dropped, frames = self._insert(packet, retransmitted)

        # A complete keyframe does not need the missing packets before it.
        if self._packets[packet.sequence_number % self._capacity] is packet:
            start = self._find_keyframe(packet)
            if start is not None:
                # Frames between the missing packets are dropped below.
                first = uint16_add(self._origin, start)
                while uint16_gt(first, self._origin):
                    dropped = True
                    self.remove(1)
                    frames += self._remove_frames(keep=0)

        if dropped:
            self.keyframe_required = True
        released = []
        for frame in frames:
            if not frame.has_start:
                self.keyframe_required = dropped = True
            elif self.keyframe_required and not frame.is_keyframe:
                self.frames_dropped += 1
                dropped = True
            else:
                self.keyframe_required = False
                released.append(frame)
        if released:
            self._waiting_since = None
        return dropped and self.keyframe_required, released

    def check_timeout(self, now: float) -> bool:
        """
        Update how long media is pending without a decodable frame, and return
        whether to request a keyframe. This needs to be called regularly.
        """
        # A pause between frames is not a reason to need a keyframe, even if the
        # sender fills it with padding.
        if not self.keyframe_required and not any(
            packet is not None and packet._data for packet in self._packets
        ):
            self._waiting_since = None
            return False

        if self._waiting_since is None:
            self._waiting_since = now
        timeout = KEYFRAME_TIMEOUT if self.keyframe_required else FRAME_TIMEOUT
        return now - self._waiting_since >= timeout

    def _find_keyframe(self, packet: RtpPacket) -> Optional[int]:
        """
        Find the position where the frame of a packet starts, if that frame is a
        complete keyframe.
        """
        start = uint16_add(packet.sequence_number, -self._origin)
        end = start + 1
        while start > 0:
            other = self._packets[(self._origin + start - 1) % self._capacity]
            if other is None or other.timestamp != packet.timestamp:
                break
            start -= 1
        while end < self._capacity:
            other = self._packets[(self._origin + end) % self._capacity]
            if other is None or other.timestamp != packet.timestamp:
                break
            end += 1

        packets = [
            self._packets[(self._origin + i) % self._capacity]
            for i in range(start, end)
        ]
        # Padding may follow the packet with the marker bit.
        if (
            packets[0]._starts_frame
            and any(x._is_keyframe for x in packets)
            and any(x.marker for x in packets)
        ):
            return start
        return None
