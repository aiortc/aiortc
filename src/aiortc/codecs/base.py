from abc import ABCMeta, abstractmethod

from av.frame import Frame
from av.packet import Packet

from ..jitterbuffer import JitterFrame


class Decoder(metaclass=ABCMeta):
    @abstractmethod
    def decode(self, encoded_frame: JitterFrame) -> list[Frame]:
        pass  # pragma: no cover


class Encoder(metaclass=ABCMeta):
    @abstractmethod
    def encode(
        self, frame: Frame, *, force_keyframe: bool = False, max_payload_size: int
    ) -> tuple[list[bytes], int]:
        """
        Encode a frame into RTP payloads.

        Video payloads are at most `max_payload_size` bytes. Audio encoders
        ignore this limit, as their payloads are small.
        """
        pass  # pragma: no cover

    @abstractmethod
    def pack(self, packet: Packet, *, max_payload_size: int) -> tuple[list[bytes], int]:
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
