from abc import ABCMeta, abstractmethod

from av.frame import Frame
from av.packet import Packet

from ..jitterbuffer import JitterFrame

# The maximum UDP payload for video SRTP datagrams, avoiding IP fragmentation
# on paths with the 1280-byte minimum IPv6 MTU (RFC 8085 section 3.2, RFC 8200
# section 5).
VIDEO_MAX_DATAGRAM_LENGTH = 1200

# Per-packet overhead above the video RTP payload:
# - Fixed RTP header (RFC 3550 section 5.1).
# - Default video header extensions (abs-send-time and a mid of up to 3 bytes,
#   padded to a 4-byte boundary per RFC 8285 section 4.2).
# - RTX original sequence number (RFC 4588 section 4).
# - SRTP AEAD AES-GCM authentication tag (RFC 7714 section 13.2).
# Longer mids (such as Firefox's 9-byte "sdparta_0", yielding 1208 bytes) still
# stay below IPv6's 1232-byte UDP payload limit (1280 B MTU minus IPv6/UDP).
_RTP_HEADER_LENGTH = 12
_VIDEO_EXTENSIONS_LENGTH = 12
_RTX_HEADER_LENGTH = 2
_SRTP_TAG_LENGTH = 16

PACKET_MAX = (
    VIDEO_MAX_DATAGRAM_LENGTH
    - _RTP_HEADER_LENGTH
    - _VIDEO_EXTENSIONS_LENGTH
    - _RTX_HEADER_LENGTH
    - _SRTP_TAG_LENGTH
)


class Decoder(metaclass=ABCMeta):
    @abstractmethod
    def decode(self, encoded_frame: JitterFrame) -> list[Frame]:
        pass  # pragma: no cover


class Encoder(metaclass=ABCMeta):
    @abstractmethod
    def encode(
        self, frame: Frame, force_keyframe: bool = False
    ) -> tuple[list[bytes], int]:
        pass  # pragma: no cover

    @abstractmethod
    def pack(self, packet: Packet) -> tuple[list[bytes], int]:
        pass  # pragma: no cover

    @abstractmethod
    def reset(self) -> None:
        """
        Discard the state built from previous frames, before encoding frames
        from a different source.
        """
        pass  # pragma: no cover
