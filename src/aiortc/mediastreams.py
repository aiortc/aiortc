import asyncio
import fractions
import time
import uuid
from abc import ABCMeta, abstractmethod
from typing import Protocol, Union

from av import AudioFrame, VideoFrame
from av.frame import Frame
from av.packet import Packet

from .eventemitter import EventEmitter

AUDIO_PTIME = 0.020  # 20ms audio packetization
CONTENT_HINTS = {
    "audio": ["", "speech", "speech-recognition", "music"],
    "video": ["", "motion", "detail", "text"],
}
VIDEO_CLOCK_RATE = 90000
VIDEO_PTIME = 1 / 30  # 30fps
VIDEO_TIME_BASE = fractions.Fraction(1, VIDEO_CLOCK_RATE)


class TimeBase(Protocol):
    """
    A time base, expressed as a rational number.

    PyAV < 19 represents time bases as :class:`fractions.Fraction`, whereas
    PyAV >= 19 uses its own :class:`av.rational.AVRational` type, which is not
    a subclass of :class:`fractions.Fraction`. This protocol accepts either by
    only requiring the ``numerator`` and ``denominator`` properties they both
    provide, so the code type-checks against all supported PyAV versions.
    """

    @property
    def numerator(self) -> int: ...

    @property
    def denominator(self) -> int: ...


def convert_timebase(pts: int, from_base: TimeBase, to_base: TimeBase) -> int:
    if from_base != to_base:
        from_fraction = fractions.Fraction(from_base.numerator, from_base.denominator)
        to_fraction = fractions.Fraction(to_base.numerator, to_base.denominator)
        pts = int(pts * from_fraction / to_fraction)
    return pts


class MediaStreamError(Exception):
    pass


class MediaStreamTrack(EventEmitter, metaclass=ABCMeta):
    """
    A single media track within a stream.
    """

    kind = "unknown"

    def __init__(self) -> None:
        super().__init__()
        self.__content_hint = ""
        self.__ended = False
        self._id = str(uuid.uuid4())

    @property
    def contentHint(self) -> str:
        """
        A hint of the type of content in the track, which guides how it is
        encoded, or `""` if none is given.

        Audio tracks accept `"speech"`, `"speech-recognition"` and `"music"`,
        video tracks `"motion"`, `"detail"` and `"text"`. Other values are
        ignored.
        """
        return self.__content_hint

    @contentHint.setter
    def contentHint(self, value: str) -> None:
        # Invalid values are ignored, not rejected (W3C mst-content-hint section 3).
        if value in CONTENT_HINTS.get(self.kind, []):
            self.__content_hint = value

    @property
    def id(self) -> str:
        """
        An automatically generated globally unique ID.
        """
        return self._id

    @property
    def readyState(self) -> str:
        return "ended" if self.__ended else "live"

    @abstractmethod
    async def recv(self) -> Union[Frame, Packet]:
        """
        Receive the next :class:`~av.audio.frame.AudioFrame`,
        :class:`~av.video.frame.VideoFrame` or :class:`~av.packet.Packet`
        """

    def stop(self) -> None:
        if not self.__ended:
            self.__ended = True
            self.emit("ended")

            # no more events will be emitted, so remove all event listeners
            # to facilitate garbage collection.
            self.remove_all_listeners()


class AudioStreamTrack(MediaStreamTrack):
    """
    A dummy audio track which reads silence.
    """

    kind = "audio"

    _start: float
    _timestamp: int

    async def recv(self) -> Frame:
        """
        Receive the next :class:`~av.audio.frame.AudioFrame`.

        The base implementation just reads silence, subclass
        :class:`AudioStreamTrack` to provide a useful implementation.
        """
        if self.readyState != "live":
            raise MediaStreamError

        sample_rate = 8000
        samples = int(AUDIO_PTIME * sample_rate)

        if hasattr(self, "_timestamp"):
            self._timestamp += samples
            wait = self._start + (self._timestamp / sample_rate) - time.monotonic()
            await asyncio.sleep(wait)
        else:
            self._start = time.monotonic()
            self._timestamp = 0

        frame = AudioFrame(format="s16", layout="mono", samples=samples)
        for p in frame.planes:
            p.update(bytes(p.buffer_size))
        frame.pts = self._timestamp
        frame.sample_rate = sample_rate
        frame.time_base = fractions.Fraction(1, sample_rate)
        return frame


class VideoStreamTrack(MediaStreamTrack):
    """
    A dummy video track which reads green frames.
    """

    kind = "video"

    _start: float
    _timestamp: int

    async def next_timestamp(self) -> tuple[int, fractions.Fraction]:
        if self.readyState != "live":
            raise MediaStreamError

        if hasattr(self, "_timestamp"):
            self._timestamp += int(VIDEO_PTIME * VIDEO_CLOCK_RATE)
            wait = self._start + (self._timestamp / VIDEO_CLOCK_RATE) - time.monotonic()
            await asyncio.sleep(wait)
        else:
            self._start = time.monotonic()
            self._timestamp = 0
        return self._timestamp, VIDEO_TIME_BASE

    async def recv(self) -> Frame:
        """
        Receive the next :class:`~av.video.frame.VideoFrame`.

        The base implementation just reads a 640x480 green frame at 30fps,
        subclass :class:`VideoStreamTrack` to provide a useful implementation.
        """
        pts, time_base = await self.next_timestamp()

        frame = VideoFrame(width=640, height=480)
        for p in frame.planes:
            p.update(bytes(p.buffer_size))
        frame.pts = pts
        frame.time_base = time_base
        return frame
