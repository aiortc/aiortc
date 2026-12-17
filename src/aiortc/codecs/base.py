from abc import ABCMeta, abstractmethod
from dataclasses import dataclass
from typing import Optional

from av.frame import Frame
from av.packet import Packet

from ..jitterbuffer import JitterFrame


class Decoder(metaclass=ABCMeta):
    @abstractmethod
    def decode(self, encoded_frame: JitterFrame) -> list[Frame]:
        pass  # pragma: no cover


@dataclass(frozen=True, kw_only=True)
class EncoderConfig:
    """
    The settings an encoder applies to the frames it encodes, which can change
    from one frame to the next.
    """

    content_hint: str = ""
    "The content hint of the track, see :attr:`MediaStreamTrack.contentHint`."

    max_payload_size: int
    "The maximum size of an RTP payload, in bytes."

    target_bitrate: Optional[int] = None
    "The target bitrate in bits per second, or `None` for the codec's default."


class Encoder(metaclass=ABCMeta):
    @abstractmethod
    def encode(
        self, frame: Frame, *, config: EncoderConfig, force_keyframe: bool = False
    ) -> tuple[list[bytes], int]:
        """
        Encode a frame into RTP payloads.

        Video payloads are at most `config.max_payload_size` bytes. Audio
        encoders ignore this limit, as their payloads are small.
        """
        pass  # pragma: no cover

    @abstractmethod
    def pack(self, packet: Packet, *, config: EncoderConfig) -> tuple[list[bytes], int]:
        """
        Split a pre-encoded packet into RTP payloads, with the same limit as
        :meth:`encode`.
        """
        pass  # pragma: no cover

    @abstractmethod
    def reset(self) -> None:
        """
        Discard the state built from previous frames, before encoding frames
        from a different source.
        """
        pass  # pragma: no cover
