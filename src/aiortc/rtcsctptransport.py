import asyncio
import enum
import hmac
import itertools
import logging
import math
import os
import time
from bisect import bisect_left
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from struct import error as StructError
from struct import pack, unpack_from
from typing import Deque, Optional, Union, cast

from google_crc32c import value as crc32c

from .eventemitter import EventEmitter
from .exceptions import InvalidStateError
from .rtcdatachannel import RTCDataChannel, RTCDataChannelParameters
from .rtcdtlstransport import RTCDtlsTransport
from .utils import random32, uint16_add, uint16_gt, uint32_gt, uint32_gte

logger = logging.getLogger(__name__)

# local constants
COOKIE_LENGTH = 24
COOKIE_LIFETIME = 60
MAX_STREAMS = 65535
# The memory used by a chunk we hold, on top of its user data.
RECEIVE_CHUNK_OVERHEAD = 320
RECEIVE_WINDOW = 1024 * 1024

# packet and chunk constants
SCTP_COMMON_HEADER_LENGTH = 12
SCTP_CHUNK_HEADER_LENGTH = 4
SCTP_DATA_CHUNK_HEADER_LENGTH = 16
SCTP_SACK_CHUNK_HEADER_LENGTH = 16
# SCTP packet must contain at least one chunk.
SCTP_PACKET_MINIMUM_LENGTH = SCTP_COMMON_HEADER_LENGTH + SCTP_CHUNK_HEADER_LENGTH
# The maximum size of an SCTP packet, including the common header, which
# still fits the minimum IPv6 MTU once UDP and DTLS overhead is subtracted.
# See https://issues.webrtc.org/issues/42222640
SCTP_MAX_PACKET_LENGTH = 1189
# The maximum amount of user data in a DATA chunk. As chunks are padded to
# a multiple of 4 bytes, round down to stay within the packet size.
USERDATA_MAX_LENGTH = (
    (SCTP_MAX_PACKET_LENGTH - SCTP_COMMON_HEADER_LENGTH - SCTP_DATA_CHUNK_HEADER_LENGTH)
    // 4
    * 4
)

# The maximum number of Gap Ack Blocks and duplicate TSNs in a SACK chunk.
SACK_MAX_ENTRIES = (
    SCTP_MAX_PACKET_LENGTH - SCTP_COMMON_HEADER_LENGTH - SCTP_SACK_CHUNK_HEADER_LENGTH
) // 4

# The maximum message size we advertise in our SDP.
LOCAL_MAX_MESSAGE_SIZE = 262144

# The maximum message size to assume if the remote party does not
# advertise one, see RFC 8841 - section 6.
REMOTE_DEFAULT_MAX_MESSAGE_SIZE = 65536

# protocol constants
SCTP_CAUSE_INVALID_STREAM = 0x0001
SCTP_CAUSE_STALE_COOKIE = 0x0003

SCTP_DATA_LAST_FRAG = 0x01
SCTP_DATA_FIRST_FRAG = 0x02
SCTP_DATA_UNORDERED = 0x04

SCTP_MAX_ASSOCIATION_RETRANS = 10
SCTP_MAX_BURST = 4
SCTP_MAX_INIT_RETRANS = 8
SCTP_RTO_ALPHA = 1 / 8
SCTP_RTO_BACKOFF_MAX = 3
SCTP_RTO_BETA = 1 / 4
SCTP_RTO_INITIAL = 3.0
SCTP_RTO_MIN = 1
SCTP_RTO_MAX = 60
SCTP_TSN_MODULO = 2**32

RECONFIG_MAX_STREAMS = 135

# Re-configuration results (RFC 6525 section 4.4).
RECONFIG_RESULT_SUCCESS_NOTHING_TO_DO = 0
RECONFIG_RESULT_SUCCESS_PERFORMED = 1
RECONFIG_RESULT_IN_PROGRESS = 6

# parameters
SCTP_STATE_COOKIE = 0x0007
SCTP_STR_RESET_OUT_REQUEST = 0x000D
SCTP_STR_RESET_RESPONSE = 0x0010
SCTP_STR_RESET_ADD_OUT_STREAMS = 0x0011
SCTP_SUPPORTED_CHUNK_EXT = 0x8008
SCTP_PRSCTP_SUPPORTED = 0xC000

# data channel constants
DATA_CHANNEL_ACK = 2
DATA_CHANNEL_OPEN = 3

DATA_CHANNEL_RELIABLE = 0x00
DATA_CHANNEL_PARTIAL_RELIABLE_REXMIT = 0x01
DATA_CHANNEL_PARTIAL_RELIABLE_TIMED = 0x02
DATA_CHANNEL_RELIABLE_UNORDERED = 0x80
DATA_CHANNEL_PARTIAL_RELIABLE_REXMIT_UNORDERED = 0x81
DATA_CHANNEL_PARTIAL_RELIABLE_TIMED_UNORDERED = 0x82

WEBRTC_DCEP = 50
WEBRTC_STRING = 51
WEBRTC_BINARY = 53
WEBRTC_STRING_EMPTY = 56
WEBRTC_BINARY_EMPTY = 57

DataChannelQueue = Deque[tuple[RTCDataChannel, int, bytes]]


def chunk_type(chunk: "Chunk") -> str:
    return chunk.__class__.__name__


def decode_params(body: bytes) -> list[tuple[int, bytes]]:
    params = []
    pos = 0
    while pos <= len(body) - 4:
        param_type, param_length = unpack_from("!HH", body, pos)

        # The length includes the 4-byte parameter header (RFC 9260 section 3.2.1).
        if param_length < 4 or pos + param_length > len(body):
            raise ValueError(
                f"SCTP parameter has an invalid length of {param_length} bytes"
            )
        params.append((param_type, body[pos + 4 : pos + param_length]))
        pos += param_length + padl(param_length)
    return params


def encode_params(params: list[tuple[int, bytes]]) -> bytes:
    body = b""
    padding = b""
    for param_type, param_value in params:
        param_length = len(param_value) + 4
        body += padding
        body += pack("!HH", param_type, param_length) + param_value
        padding = b"\x00" * padl(param_length)
    return body


def padl(length: int) -> int:
    m = length % 4
    return 4 - m if m else 0


def tsn_minus_one(a: int) -> int:
    return (a - 1) % SCTP_TSN_MODULO


def tsn_plus_one(a: int) -> int:
    return (a + 1) % SCTP_TSN_MODULO


class AssociationState(enum.Enum):
    CLOSED = 1
    COOKIE_WAIT = 2
    COOKIE_ECHOED = 3
    ESTABLISHED = 4
    SHUTDOWN_PENDING = 5
    SHUTDOWN_SENT = 6
    SHUTDOWN_RECEIVED = 7
    SHUTDOWN_ACK_SENT = 8


class Chunk:
    type = -1

    def __init__(self, flags: int = 0, body: bytes = b"") -> None:
        self.flags = flags
        self.body = body

    def __bytes__(self) -> bytes:
        body = self.body
        data = pack("!BBH", self.type, self.flags, len(body) + 4) + body
        data += b"\x00" * padl(len(body))
        return data

    def __repr__(self) -> str:
        return f"{chunk_type(self)}(flags={self.flags})"


class BaseParamsChunk(Chunk):
    def __init__(self, flags: int = 0, body: Optional[bytes] = None) -> None:
        self.flags = flags
        if body:
            self.params = decode_params(body)
        else:
            self.params = []

    @property
    def body(self) -> bytes:  # type: ignore
        return encode_params(self.params)


class AbortChunk(BaseParamsChunk):
    type = 6


class CookieAckChunk(Chunk):
    type = 11


class CookieEchoChunk(Chunk):
    type = 10


class DataChunk(Chunk):
    type = 0

    _acked: bool
    _abandoned: bool
    _book_size: int
    _expiry: Optional[float]
    # Whether the chunk is counted in the flight size.
    _in_flight: bool
    _max_retransmits: Optional[int]
    _misses: int
    _retransmit: bool
    _sent_count: int
    _sent_time: Optional[float]

    def __init__(self, flags: int = 0, body: Optional[bytes] = None) -> None:
        self.flags = flags
        if body is not None:
            (self.tsn, self.stream_id, self.stream_seq, self.protocol) = unpack_from(
                "!LHHL", body
            )
            self.user_data = body[12:]
        else:
            self.tsn = 0
            self.stream_id = 0
            self.stream_seq = 0
            self.protocol = 0
            self.user_data = b""

    def __bytes__(self) -> bytes:
        length = SCTP_DATA_CHUNK_HEADER_LENGTH + len(self.user_data)
        data = (
            pack(
                "!BBHLHHL",
                self.type,
                self.flags,
                length,
                self.tsn,
                self.stream_id,
                self.stream_seq,
                self.protocol,
            )
            + self.user_data
        )
        if length % 4:
            data += b"\x00" * padl(length)
        return data

    def __repr__(self) -> str:
        return (
            f"DataChunk(flags={self.flags}, tsn={self.tsn}, "
            f"stream_id={self.stream_id}, stream_seq={self.stream_seq})"
        )


class ErrorChunk(BaseParamsChunk):
    type = 9


class ForwardTsnChunk(Chunk):
    type = 192

    def __init__(self, flags: int = 0, body: Optional[bytes] = None) -> None:
        self.flags = flags
        self.streams: list[tuple[int, int]] = []
        if body is not None:
            self.cumulative_tsn = unpack_from("!L", body, 0)[0]
            pos = 4
            while pos < len(body):
                self.streams.append(
                    cast(tuple[int, int], unpack_from("!HH", body, pos))
                )
                pos += 4
        else:
            self.cumulative_tsn = 0

    @property
    def body(self) -> bytes:  # type: ignore
        body = pack("!L", self.cumulative_tsn)
        for stream_id, stream_seq in self.streams:
            body += pack("!HH", stream_id, stream_seq)
        return body

    def __repr__(self) -> str:
        return (
            f"ForwardTsnChunk(cumulative_tsn={self.cumulative_tsn}, "
            f"streams={self.streams})"
        )


class HeartbeatChunk(BaseParamsChunk):
    type = 4


class HeartbeatAckChunk(BaseParamsChunk):
    type = 5


class BaseInitChunk(Chunk):
    def __init__(self, flags: int = 0, body: Optional[bytes] = None) -> None:
        self.flags = flags
        if body is not None:
            (
                self.initiate_tag,
                self.advertised_rwnd,
                self.outbound_streams,
                self.inbound_streams,
                self.initial_tsn,
            ) = unpack_from("!LLHHL", body)
            self.params = decode_params(body[16:])
        else:
            self.initiate_tag = 0
            self.advertised_rwnd = 0
            self.outbound_streams = 0
            self.inbound_streams = 0
            self.initial_tsn = 0
            self.params = []

    @property
    def body(self) -> bytes:  # type: ignore
        body = pack(
            "!LLHHL",
            self.initiate_tag,
            self.advertised_rwnd,
            self.outbound_streams,
            self.inbound_streams,
            self.initial_tsn,
        )
        body += encode_params(self.params)
        return body


class InitChunk(BaseInitChunk):
    type = 1


class InitAckChunk(BaseInitChunk):
    type = 2


class ReconfigChunk(BaseParamsChunk):
    type = 130


class SackChunk(Chunk):
    type = 3

    def __init__(self, flags: int = 0, body: Optional[bytes] = None) -> None:
        self.flags = flags
        self.gaps = []
        self.duplicates = []
        if body is not None:
            (
                self.cumulative_tsn,
                self.advertised_rwnd,
                nb_gaps,
                nb_duplicates,
            ) = unpack_from("!LLHH", body)
            pos = 12
            for i in range(nb_gaps):
                self.gaps.append(unpack_from("!HH", body, pos))
                pos += 4
            for i in range(nb_duplicates):
                self.duplicates.append(unpack_from("!L", body, pos)[0])
                pos += 4
        else:
            self.cumulative_tsn = 0
            self.advertised_rwnd = 0

    def __bytes__(self) -> bytes:
        length = 16 + 4 * (len(self.gaps) + len(self.duplicates))
        data = pack(
            "!BBHLLHH",
            self.type,
            self.flags,
            length,
            self.cumulative_tsn,
            self.advertised_rwnd,
            len(self.gaps),
            len(self.duplicates),
        )
        for gap in self.gaps:
            data += pack("!HH", *gap)
        for tsn in self.duplicates:
            data += pack("!L", tsn)
        return data

    def __repr__(self) -> str:
        return (
            f"SackChunk(flags={self.flags}, advertised_rwnd={self.advertised_rwnd}, "
            f"cumulative_tsn={self.cumulative_tsn}, gaps={self.gaps})"
        )


class ShutdownChunk(Chunk):
    type = 7

    def __init__(self, flags: int = 0, body: Optional[bytes] = None) -> None:
        self.flags = flags
        if body is not None:
            self.cumulative_tsn = unpack_from("!L", body)[0]
        else:
            self.cumulative_tsn = 0

    @property
    def body(self) -> bytes:  # type: ignore
        return pack("!L", self.cumulative_tsn)

    def __repr__(self) -> str:
        return (
            f"ShutdownChunk(flags={self.flags}, cumulative_tsn={self.cumulative_tsn})"
        )


class ShutdownAckChunk(Chunk):
    type = 8


class ShutdownCompleteChunk(Chunk):
    type = 14


CHUNK_CLASSES = [
    DataChunk,
    InitChunk,
    InitAckChunk,
    SackChunk,
    HeartbeatChunk,
    HeartbeatAckChunk,
    AbortChunk,
    ShutdownChunk,
    ShutdownAckChunk,
    ErrorChunk,
    CookieEchoChunk,
    CookieAckChunk,
    ShutdownCompleteChunk,
    ReconfigChunk,
    ForwardTsnChunk,
]
CHUNK_TYPES = dict((cls.type, cls) for cls in CHUNK_CLASSES)


def parse_packet(data: bytes) -> tuple[int, int, int, list[Chunk]]:
    length = len(data)

    # Check the packet is long enough to accomodate the common header
    # and one chunk's header.
    if length < SCTP_PACKET_MINIMUM_LENGTH:
        raise ValueError(
            f"SCTP packet length is less than {SCTP_PACKET_MINIMUM_LENGTH} bytes"
        )

    source_port, destination_port, verification_tag = unpack_from("!HHL", data)

    # Verify the checksum matches.
    checksum = unpack_from("<L", data, 8)[0]
    if checksum != crc32c(data[0:8] + b"\x00\x00\x00\x00" + data[12:]):
        raise ValueError("SCTP packet has invalid checksum")

    chunks: list[Chunk] = []
    pos = SCTP_COMMON_HEADER_LENGTH
    while pos <= length - SCTP_CHUNK_HEADER_LENGTH:
        chunk_type, chunk_flags, chunk_length = unpack_from("!BBH", data, pos)

        # Check the chunk length:
        # - It must be at least as long as the chunk header.
        # - It must not exceed the remaining packet data.
        if chunk_length < SCTP_CHUNK_HEADER_LENGTH or pos + chunk_length > length:
            raise ValueError(
                f"SCTP chunk has an invalid length of {chunk_length} bytes"
            )
        chunk_body = data[pos + SCTP_CHUNK_HEADER_LENGTH : pos + chunk_length]
        chunk_cls = CHUNK_TYPES.get(chunk_type)
        if chunk_cls:
            try:
                chunks.append(chunk_cls(flags=chunk_flags, body=chunk_body))
            except StructError:
                raise ValueError(
                    f"SCTP chunk of type {chunk_type} has a truncated value"
                ) from None
        pos += chunk_length + padl(chunk_length)
    return source_port, destination_port, verification_tag, chunks


def serialize_packet(
    source_port: int, destination_port: int, verification_tag: int, chunk: Chunk
) -> bytes:
    header = pack("!HHL", source_port, destination_port, verification_tag)
    data = bytes(chunk)
    checksum = crc32c(header + b"\x00\x00\x00\x00" + data)
    return header + pack("<L", checksum) + data


# RFC 6525


@dataclass
class StreamResetOutgoingParam:
    request_sequence: int
    response_sequence: int
    last_tsn: int
    streams: list[int] = field(default_factory=list)

    def __bytes__(self) -> bytes:
        data = pack(
            "!LLL", self.request_sequence, self.response_sequence, self.last_tsn
        )
        for stream in self.streams:
            data += pack("!H", stream)
        return data

    @classmethod
    def parse(cls, data: bytes) -> "StreamResetOutgoingParam":
        request_sequence, response_sequence, last_tsn = unpack_from("!LLL", data)
        streams = []
        for pos in range(12, len(data), 2):
            streams.append(unpack_from("!H", data, pos)[0])
        return cls(
            request_sequence=request_sequence,
            response_sequence=response_sequence,
            last_tsn=last_tsn,
            streams=streams,
        )


@dataclass
class StreamAddOutgoingParam:
    request_sequence: int
    new_streams: int

    def __bytes__(self) -> bytes:
        data = pack("!LHH", self.request_sequence, self.new_streams, 0)
        return data

    @classmethod
    def parse(cls, data: bytes) -> "StreamAddOutgoingParam":
        request_sequence, new_streams, reserved = unpack_from("!LHH", data)
        return cls(request_sequence=request_sequence, new_streams=new_streams)


@dataclass
class StreamResetResponseParam:
    response_sequence: int
    result: int

    def __bytes__(self) -> bytes:
        return pack("!LL", self.response_sequence, self.result)

    @classmethod
    def parse(cls, data: bytes) -> "StreamResetResponseParam":
        response_sequence, result = unpack_from("!LL", data)
        return cls(response_sequence=response_sequence, result=result)


RECONFIG_PARAM_TYPES: dict[
    int,
    Union[
        type[StreamResetOutgoingParam],
        type[StreamResetResponseParam],
        type[StreamAddOutgoingParam],
    ],
] = {
    13: StreamResetOutgoingParam,
    16: StreamResetResponseParam,
    17: StreamAddOutgoingParam,
}


@dataclass(slots=True)
class InboundMessage:
    """
    A user message, or consecutive fragments of one.
    """

    chunks: list[DataChunk]

    @property
    def data(self) -> bytes:
        return b"".join([chunk.user_data for chunk in self.chunks])

    @property
    def is_complete(self) -> bool:
        return self.is_started and bool(self.chunks[-1].flags & SCTP_DATA_LAST_FRAG)

    @property
    def is_started(self) -> bool:
        return bool(self.chunks[0].flags & SCTP_DATA_FIRST_FRAG)

    @property
    def window_size(self) -> int:
        """
        How much of the receive window the message uses.
        """
        return sum(
            len(chunk.user_data) + RECEIVE_CHUNK_OVERHEAD for chunk in self.chunks
        )

    def is_followed_by(self, other: "InboundMessage") -> bool:
        """
        Whether the other fragments continue this message.
        """
        last = self.chunks[-1]
        return (
            tsn_plus_one(last.tsn) == other.chunks[0].tsn
            and last.stream_id == other.chunks[0].stream_id
            and not last.flags & SCTP_DATA_LAST_FRAG
            and not other.is_started
        )

    def join(self, other: "InboundMessage") -> "InboundMessage":
        """
        Join the fragments which follow, and return the resulting message.
        """
        # Add to the longest list, as copying it for each fragment makes the
        # cost quadratic.
        if len(self.chunks) >= len(other.chunks):
            self.chunks += other.chunks
            return self
        else:
            other.chunks[:0] = self.chunks
            return other


class InboundReassembly:
    """
    The incomplete messages of all the streams.
    """

    def __init__(self) -> None:
        # Sorted by TSN.
        self.messages: list[InboundMessage] = []

    def add_chunk(self, chunk: DataChunk) -> Optional[InboundMessage]:
        """
        Add a chunk, and return its message if it is now complete.
        """
        message = InboundMessage([chunk])
        if message.is_complete:
            return message

        # Fragments have consecutive TSNs (RFC 9260 section 6.9), so only the
        # neighbours can belong to the same message.
        start = stop = self._find_after(chunk.tsn)
        if start > 0 and self.messages[start - 1].is_followed_by(message):
            start -= 1
            message = self.messages[start].join(message)
        if stop < len(self.messages) and message.is_followed_by(self.messages[stop]):
            message = message.join(self.messages[stop])
            stop += 1

        if message.is_complete:
            del self.messages[start:stop]
            return message
        self.messages[start:stop] = [message]
        return None

    def prune(self, tsn: int, *, reset_streams: Sequence[int] = ()) -> int:
        """
        Remove the messages which miss a TSN up to the given cumulative TSN, and
        return how much of the receive window they used (RFC 3758 section 3.6).
        """
        stop = self._find_after(tsn)
        if stop > 0:
            # Keep a message whose next fragment comes after the TSN, unless its
            # stream is reset.
            last = self.messages[stop - 1]
            if (
                last.is_started
                and last.chunks[-1].tsn == tsn
                and last.chunks[0].stream_id not in reset_streams
            ):
                stop -= 1

        size = sum(message.window_size for message in self.messages[:stop])
        del self.messages[:stop]
        return size

    def _find_after(self, tsn: int) -> int:
        """
        Return the index of the first message which starts after the given TSN.
        """
        return bisect_left(
            self.messages,
            True,
            key=lambda message: uint32_gt(message.chunks[0].tsn, tsn),
        )


class InboundStream:
    def __init__(self) -> None:
        # The complete messages waiting for an earlier one, sorted by stream
        # sequence number.
        self.messages: list[InboundMessage] = []
        self.sequence_number = 0

    def add_message(self, message: InboundMessage) -> None:
        """
        Add a complete ordered message.
        """
        stream_seq = message.chunks[0].stream_seq
        if uint16_gt(stream_seq, self.sequence_number):
            index = bisect_left(
                self.messages,
                True,
                key=lambda other: uint16_gt(other.chunks[0].stream_seq, stream_seq),
            )
        else:
            index = 0
        self.messages.insert(index, message)

    def pop_messages(self) -> Iterator[InboundMessage]:
        """
        Remove the messages which can be delivered.
        """
        while self.messages:
            stream_seq = self.messages[0].chunks[0].stream_seq
            if uint16_gt(stream_seq, self.sequence_number):
                break
            if stream_seq == self.sequence_number:
                self.sequence_number = uint16_add(self.sequence_number, 1)
            yield self.messages.pop(0)


@dataclass
class RTCSctpCapabilities:
    """
    The :class:`RTCSctpCapabilities` dictionary provides information about the
    capabilities of the :class:`RTCSctpTransport`.
    """

    maxMessageSize: int
    """
    The maximum size of data that the implementation can send or
    0 if the implementation can handle messages of any size.

    """


class RTCSctpTransport(EventEmitter):
    """
    The :class:`RTCSctpTransport` interface includes information relating to
    Stream Control Transmission Protocol (SCTP) transport.

    :param transport: An :class:`RTCDtlsTransport`.
    """

    def __init__(self, transport: RTCDtlsTransport, port: int = 5000) -> None:
        if transport.state == "closed":
            raise InvalidStateError

        super().__init__()
        self._association_state = AssociationState.CLOSED
        self.__log_debug: Callable[..., None] = lambda *args: None
        self.__started = False
        # Unlike other transports, there is no "new" state (W3C WebRTC section 6.1.2).
        self.__transport_state = "connecting"
        self.__transport = transport

        self._loop = asyncio.get_event_loop()
        self._hmac_key = os.urandom(16)

        self._local_partial_reliability = True
        self._local_port = port
        self._local_verification_tag = random32()

        self._remote_extensions: list[int] = []
        self._remote_max_message_size = REMOTE_DEFAULT_MAX_MESSAGE_SIZE
        self._remote_partial_reliability = False
        self._remote_port: Optional[int] = None
        self._remote_rwnd = 0
        self._remote_verification_tag = 0

        # inbound
        self._advertised_rwnd = RECEIVE_WINDOW
        self._inbound_reassembly = InboundReassembly()
        self._inbound_streams: dict[int, InboundStream] = {}
        self._inbound_streams_count = 0
        self._inbound_streams_max = MAX_STREAMS
        self._last_received_tsn: Optional[int] = None
        self._sack_duplicates: list[int] = []
        # The first and last TSN of each range received after a gap, sorted.
        self._sack_ranges: list[tuple[int, int]] = []
        self._sack_needed = False

        # outbound
        self._cwnd = 3 * USERDATA_MAX_LENGTH
        self._fast_recovery_exit = None
        self._fast_recovery_transmit = False
        self._forward_tsn_chunk: Optional[ForwardTsnChunk] = None
        # Stream sequence number and TSN of the last abandoned chunk per stream.
        self._forward_tsn_streams: dict[int, tuple[int, int]] = {}
        self._flight_size = 0
        self._local_tsn = random32()
        self._last_sacked_tsn = tsn_minus_one(self._local_tsn)
        self._advanced_peer_ack_tsn = tsn_minus_one(self._local_tsn)
        self._outbound_queue: Deque[DataChunk] = deque()
        self._outbound_stream_seq: dict[int, int] = {}
        self._outbound_streams_count = MAX_STREAMS
        self._partial_bytes_acked = 0
        self._sent_queue: Deque[DataChunk] = deque()

        # reconfiguration
        self._reconfig_deferred: Optional[StreamResetOutgoingParam] = None
        self._reconfig_failures = 0
        self._reconfig_handle: Optional[asyncio.TimerHandle] = None
        self._reconfig_in_progress = False
        self._reconfig_queue: list[int] = []
        self._reconfig_request: Optional[StreamResetOutgoingParam] = None
        self._reconfig_request_seq = self._local_tsn
        self._reconfig_response_seq = 0

        # rtt calculation
        self._srtt: Optional[float] = None
        self._rttvar: Optional[float] = None

        # timers
        self._rto = SCTP_RTO_INITIAL
        self._t1_chunk: Optional[Chunk] = None
        self._t1_failures = 0
        self._t1_handle: Optional[asyncio.TimerHandle] = None
        self._t2_chunk: Optional[Chunk] = None
        self._t2_failures = 0
        self._t2_handle: Optional[asyncio.TimerHandle] = None
        self._t3_handle: Optional[asyncio.TimerHandle] = None

        # data channels
        self._data_channel_id: Optional[int] = None
        self._data_channel_inbound_reset: set[int] = set()
        self._data_channel_outbound_reset: set[int] = set()
        self._data_channel_queue: DataChannelQueue = deque()
        self._data_channels: dict[int, RTCDataChannel] = {}

        # FIXME: this is only used by RTCPeerConnection
        self._bundled = False
        self.mid: Optional[str] = None

    @property
    def is_server(self) -> bool:
        # RFC 8832 ties SCTP behaviour to the DTLS role, not the ICE role.
        return self.transport._role == "server"

    @property
    def maxChannels(self) -> Optional[int]:
        """
        The maximum number of :class:`RTCDataChannel` that can be used simultaneously.
        """
        if self._inbound_streams_count:
            return min(self._inbound_streams_count, self._outbound_streams_count)
        return None

    @property
    def port(self) -> int:
        """
        The local SCTP port number used for data channels.
        """
        return self._local_port

    @property
    def state(self) -> str:
        """
        The current state of the SCTP transport.
        """
        return self.__transport_state

    @property
    def transport(self) -> RTCDtlsTransport:
        """
        The :class:`RTCDtlsTransport` over which SCTP data is transmitted.
        """
        return self.__transport

    @classmethod
    def getCapabilities(cls) -> RTCSctpCapabilities:
        """
        Retrieve the capabilities of the transport.

        :rtype: RTCSctpCapabilities
        """
        return RTCSctpCapabilities(maxMessageSize=LOCAL_MAX_MESSAGE_SIZE)

    def setTransport(self, transport: RTCDtlsTransport) -> None:
        self.__transport = transport

    async def start(
        self, remoteCaps: Optional[RTCSctpCapabilities], remotePort: int
    ) -> None:
        """
        Start the transport.
        """
        if not self.__started:
            self.__started = True
            self._remote_port = remotePort
            if remoteCaps is not None:
                self._remote_max_message_size = remoteCaps.maxMessageSize

            # configure logging
            if logger.isEnabledFor(logging.DEBUG):
                prefix = "RTCSctpTransport(%s) " % (
                    self.is_server and "server" or "client"
                )
                self.__log_debug = lambda msg, *args: logger.debug(prefix + msg, *args)

            # initialise local channel ID counter
            # RFC 8832: the DTLS client uses even IDs, the DTLS server odd IDs
            if self.is_server:
                self._data_channel_id = 1
            else:
                self._data_channel_id = 0

            # both endpoints initiate the association, see RFC 8841 section 9.3
            self.__transport._register_data_receiver(self)
            await self._init()

    async def stop(self) -> None:
        """
        Stop the transport.
        """
        if self._association_state != AssociationState.CLOSED:
            await self._abort()
        self.__transport._unregister_data_receiver(self)
        self._set_association_state(AssociationState.CLOSED)

    async def _abort(self) -> None:
        """
        Abort the association.
        """
        chunk = AbortChunk()
        try:
            await self._send_chunk(chunk)
        except ConnectionError:
            pass

    def _advance_received_tsn(self, tsn: int) -> None:
        """
        Advance the cumulative TSN, through any range it reaches.
        """
        self._last_received_tsn = tsn
        count = 0
        for first, last in self._sack_ranges:
            if uint32_gt(first, tsn_plus_one(self._last_received_tsn)):
                break
            if uint32_gt(last, self._last_received_tsn):
                self._last_received_tsn = last
            count += 1
        del self._sack_ranges[:count]

    def _build_init_ack(self, initiate_tag: int) -> InitAckChunk:
        """
        Build an INIT ACK chunk from the association's parameters.
        """
        init_ack = InitAckChunk()
        init_ack.initiate_tag = initiate_tag
        init_ack.advertised_rwnd = max(0, self._advertised_rwnd)
        init_ack.outbound_streams = self._outbound_streams_count
        init_ack.inbound_streams = self._inbound_streams_max
        init_ack.initial_tsn = self._local_tsn
        self._set_extensions(init_ack.params)

        # Generate the State Cookie.
        cookie = pack("!L", self._get_timestamp())
        cookie += hmac.new(self._hmac_key, cookie, "sha1").digest()
        init_ack.params.append((SCTP_STATE_COOKIE, cookie))
        return init_ack

    async def _init(self) -> None:
        """
        Initialize the association.
        """
        chunk = InitChunk()
        chunk.initiate_tag = self._local_verification_tag
        chunk.advertised_rwnd = self._advertised_rwnd
        chunk.outbound_streams = self._outbound_streams_count
        chunk.inbound_streams = self._inbound_streams_max
        chunk.initial_tsn = self._local_tsn
        self._set_extensions(chunk.params)
        await self._send_chunk(chunk)

        # start T1 timer and enter COOKIE-WAIT state
        self._t1_start(chunk)
        self._set_association_state(AssociationState.COOKIE_WAIT)

    def _flight_size_decrease(self, chunk: DataChunk) -> None:
        """
        Stop counting a chunk in the flight size.

        This does nothing if the chunk is not in flight, so it is safe to call
        whenever a chunk is acknowledged, abandoned or marked for
        retransmission, even if an earlier event already released it.
        """
        if chunk._in_flight:
            chunk._in_flight = False
            self._flight_size -= chunk._book_size

    def _flight_size_increase(self, chunk: DataChunk) -> None:
        """
        Start counting a chunk in the flight size, as it is sent or resent.

        This does nothing if the chunk is already in flight, as a resent chunk
        is counted once (RFC 9260 section 1.3).
        """
        if not chunk._in_flight:
            chunk._in_flight = True
            self._flight_size += chunk._book_size

    def _get_extensions(self, params: list[tuple[int, bytes]]) -> None:
        """
        Gets what extensions are supported by the remote party.
        """
        for k, v in params:
            if k == SCTP_PRSCTP_SUPPORTED:
                self._remote_partial_reliability = True
            elif k == SCTP_SUPPORTED_CHUNK_EXT:
                self._remote_extensions = list(v)

    def _set_extensions(self, params: list[tuple[int, bytes]]) -> None:
        """
        Sets what extensions are supported by the local party.
        """
        extensions = []
        if self._local_partial_reliability:
            params.append((SCTP_PRSCTP_SUPPORTED, b""))
            extensions.append(ForwardTsnChunk.type)

        extensions.append(ReconfigChunk.type)
        params.append((SCTP_SUPPORTED_CHUNK_EXT, bytes(extensions)))

    def _get_inbound_stream(self, stream_id: int) -> InboundStream:
        """
        Get or create the inbound stream with the specified ID.
        """
        if stream_id not in self._inbound_streams:
            self._inbound_streams[stream_id] = InboundStream()
        return self._inbound_streams[stream_id]

    def _get_timestamp(self) -> int:
        # The State Cookie is sent to the peer, so it must not reveal the system
        # uptime (RFC 9260 section 5.1.3).
        return int(time.time())

    async def _handle_data(self, data: bytes) -> None:
        """
        Handle data received from the network.
        """
        try:
            _, _, verification_tag, chunks = parse_packet(data)
        except ValueError:
            return

        # Check whether this is an INIT.
        init_chunk = len([x for x in chunks if isinstance(x, InitChunk)])
        if init_chunk:
            # An INIT bundled with other chunks is silently discarded
            # (RFC 9260 section 12.3).
            if len(chunks) != 1:
                self.__log_debug("x INIT chunk is bundled with other chunks")
                return
            expected_tag = 0
        else:
            expected_tag = self._local_verification_tag

        # Check the verification tag.
        if verification_tag != expected_tag:
            self.__log_debug(
                "Bad verification tag %d vs %d", verification_tag, expected_tag
            )
            return

        # handle chunks
        for chunk in chunks:
            await self._receive_chunk(chunk)

            # Once the association is closed, the remaining chunks are discarded
            # and no SACK is sent.
            if self._association_state == AssociationState.CLOSED:
                return

        # send SACK if needed
        if self._sack_needed:
            await self._send_sack()

    def _handle_disconnect(self) -> None:
        """
        Handle the closure of the DTLS transport.
        """
        # An SCTP association requires an established DTLS connection
        # (W3C WebRTC section 6.1.2).
        self._set_association_state(AssociationState.CLOSED)

    def _maybe_abandon(self, chunk: DataChunk) -> bool:
        """
        Determine if a chunk needs to be marked as abandoned.

        If it does, it marks the chunk and any other chunk belong to the same
        message as abandoned.
        """
        if chunk._abandoned:
            return True

        abandon = (
            chunk._max_retransmits is not None
            and chunk._sent_count > chunk._max_retransmits
        ) or (chunk._expiry is not None and chunk._expiry < time.monotonic())
        if not abandon:
            return False

        # Abandoned chunks are no longer outstanding (RFC 3758 section 3.5).
        chunk_pos = self._sent_queue.index(chunk)
        for pos in range(chunk_pos, -1, -1):
            ochunk = self._sent_queue[pos]
            ochunk._abandoned = True
            ochunk._retransmit = False
            self._flight_size_decrease(ochunk)
            if ochunk.flags & SCTP_DATA_FIRST_FRAG:
                break
        # Abandon the following fragments too, including those not sent yet
        # (RFC 3758 section 3.5 A3). They are at the end of the sent queue,
        # then at the start of the outbound queue.
        for ochunk in itertools.chain(
            itertools.islice(self._sent_queue, chunk_pos, None), self._outbound_queue
        ):
            ochunk._abandoned = True
            ochunk._retransmit = False
            self._flight_size_decrease(ochunk)
            if ochunk.flags & SCTP_DATA_LAST_FRAG:
                break

        return True

    def _mark_received(self, tsn: int) -> bool:
        """
        Mark an incoming data TSN as received.
        """
        if uint32_gte(self._last_received_tsn, tsn):
            self._sack_duplicates.append(tsn)
            return True

        if tsn == tsn_plus_one(self._last_received_tsn):
            self._advance_received_tsn(tsn)
            return False

        # Find the first range which starts after the TSN.
        start = stop = bisect_left(
            self._sack_ranges, True, key=lambda r: uint32_gt(r[0], tsn)
        )
        first = last = tsn
        if start > 0:
            previous = self._sack_ranges[start - 1]
            if uint32_gte(previous[1], tsn):
                self._sack_duplicates.append(tsn)
                return True
            # Join the previous range.
            if tsn_plus_one(previous[1]) == tsn:
                first = previous[0]
                start -= 1
        if stop < len(self._sack_ranges):
            # Join the next range.
            following = self._sack_ranges[stop]
            if tsn_plus_one(tsn) == following[0]:
                last = following[1]
                stop += 1
        self._sack_ranges[start:stop] = [(first, last)]
        return False

    async def _receive(self, stream_id: int, pp_id: int, data: bytes) -> None:
        """
        Receive data stream -> ULP.
        """
        await self._data_channel_receive(stream_id, pp_id, data)

    async def _receive_chunk(self, chunk: Chunk) -> None:
        """
        Handle an incoming chunk.
        """
        self.__log_debug("< %s", chunk)

        # DATA chunks, and the FORWARD TSN chunks which skip them, are only
        # received in these states (RFC 9260 section 6).
        if isinstance(
            chunk, (DataChunk, ForwardTsnChunk)
        ) and self._association_state not in (
            AssociationState.ESTABLISHED,
            AssociationState.SHUTDOWN_PENDING,
            AssociationState.SHUTDOWN_SENT,
        ):
            self.__log_debug(
                "x %s discarded in state %s", chunk, self._association_state
            )
            return

        # Chunks handled in any state.
        if isinstance(chunk, DataChunk):
            await self._receive_data_chunk(chunk)
        elif isinstance(chunk, SackChunk):
            await self._receive_sack_chunk(chunk)
        elif isinstance(chunk, ForwardTsnChunk):
            await self._receive_forward_tsn_chunk(chunk)
        elif isinstance(chunk, HeartbeatChunk):
            heartbeat_ack = HeartbeatAckChunk()
            heartbeat_ack.params = chunk.params
            await self._send_chunk(heartbeat_ack)
        elif isinstance(chunk, AbortChunk):
            self.__log_debug("x Association was aborted by remote party")
            self._set_association_state(AssociationState.CLOSED)
        elif isinstance(chunk, ShutdownChunk) and self._association_state in (
            AssociationState.ESTABLISHED,
            AssociationState.SHUTDOWN_PENDING,
            AssociationState.SHUTDOWN_RECEIVED,
            AssociationState.SHUTDOWN_SENT,
            AssociationState.SHUTDOWN_ACK_SENT,
        ):
            self._t2_cancel()
            self._set_association_state(AssociationState.SHUTDOWN_RECEIVED)
            shutdown_ack = ShutdownAckChunk()
            await self._send_chunk(shutdown_ack)
            self._t2_start(shutdown_ack)
            self._set_association_state(AssociationState.SHUTDOWN_ACK_SENT)
        elif (
            isinstance(chunk, ShutdownCompleteChunk)
            and self._association_state == AssociationState.SHUTDOWN_ACK_SENT
        ):
            self._t2_cancel()
            self._set_association_state(AssociationState.CLOSED)
        elif (
            isinstance(chunk, ReconfigChunk)
            and self._association_state == AssociationState.ESTABLISHED
        ):
            for param in chunk.params:
                cls = RECONFIG_PARAM_TYPES.get(param[0])
                if cls is not None:
                    try:
                        reconfig_param = cls.parse(param[1])
                    except StructError:
                        self.__log_debug("x RE-CONFIG parameter is truncated")
                        continue
                    await self._receive_reconfig_param(reconfig_param)

        elif (
            isinstance(chunk, InitChunk)
            and self._association_state == AssociationState.SHUTDOWN_ACK_SENT
        ):
            # The INIT is discarded and the SHUTDOWN ACK sent again
            # (RFC 9260 section 9.2).
            self.__log_debug("x INIT chunk discarded during shutdown")
            await self._send_chunk(ShutdownAckChunk())
        elif isinstance(chunk, InitChunk) and self._association_state in (
            AssociationState.ESTABLISHED,
            AssociationState.SHUTDOWN_PENDING,
            AssociationState.SHUTDOWN_RECEIVED,
            AssociationState.SHUTDOWN_SENT,
        ):
            # An unexpected INIT is answered with a new tag but does not change
            # the association, which is never restarted (RFC 9260 section 5.2.2).
            self.__log_debug("x Unexpected INIT chunk, association not restarted")
            await self._send_chunk(
                self._build_init_ack(random32()), verification_tag=chunk.initiate_tag
            )

        # An INIT may collide with our own (RFC 9260 section 5.2.1).
        elif isinstance(chunk, InitChunk):
            self._last_received_tsn = tsn_minus_one(chunk.initial_tsn)
            self._reconfig_response_seq = tsn_minus_one(chunk.initial_tsn)
            self._remote_verification_tag = chunk.initiate_tag
            self._remote_rwnd = chunk.advertised_rwnd
            self._ssthresh = chunk.advertised_rwnd
            self._get_extensions(chunk.params)

            self.__log_debug(
                "- Peer supports %d outbound streams, %d max inbound streams",
                chunk.outbound_streams,
                chunk.inbound_streams,
            )
            self._inbound_streams_count = min(
                chunk.outbound_streams, self._inbound_streams_max
            )
            self._outbound_streams_count = min(
                self._outbound_streams_count, chunk.inbound_streams
            )

            await self._send_chunk(self._build_init_ack(self._local_verification_tag))
        elif isinstance(chunk, CookieEchoChunk):
            # check state cookie MAC
            cookie = chunk.body
            if (
                len(cookie) != COOKIE_LENGTH
                or hmac.new(self._hmac_key, cookie[0:4], "sha1").digest() != cookie[4:]
            ):
                self.__log_debug("x State cookie is invalid")
                return

            # check state cookie lifetime
            now = self._get_timestamp()
            stamp = unpack_from("!L", cookie)[0]
            if stamp < now - COOKIE_LIFETIME or stamp > now:
                self.__log_debug("x State cookie has expired")
                error = ErrorChunk()
                error.params.append((SCTP_CAUSE_STALE_COOKIE, b"\x00" * 8))
                await self._send_chunk(error)
                return

            self._t1_cancel()
            cookie_ack = CookieAckChunk()
            await self._send_chunk(cookie_ack)

            # A duplicate COOKIE ECHO does not take a shutting down association
            # back to ESTABLISHED (RFC 9260 section 5.2.4).
            if self._association_state in (
                AssociationState.CLOSED,
                AssociationState.COOKIE_WAIT,
                AssociationState.COOKIE_ECHOED,
            ):
                self._set_association_state(AssociationState.ESTABLISHED)

        elif (
            isinstance(chunk, InitAckChunk)
            and self._association_state == AssociationState.COOKIE_WAIT
        ):
            # cancel T1 timer and process chunk
            self._t1_cancel()
            self._last_received_tsn = tsn_minus_one(chunk.initial_tsn)
            self._reconfig_response_seq = tsn_minus_one(chunk.initial_tsn)
            self._remote_verification_tag = chunk.initiate_tag
            self._remote_rwnd = chunk.advertised_rwnd
            self._ssthresh = chunk.advertised_rwnd
            self._get_extensions(chunk.params)

            self.__log_debug(
                "- Peer supports %d outbound streams, %d max inbound streams",
                chunk.outbound_streams,
                chunk.inbound_streams,
            )
            self._inbound_streams_count = min(
                chunk.outbound_streams, self._inbound_streams_max
            )
            self._outbound_streams_count = min(
                self._outbound_streams_count, chunk.inbound_streams
            )

            echo = CookieEchoChunk()
            for k, v in chunk.params:
                if k == SCTP_STATE_COOKIE:
                    echo.body = v
                    break
            await self._send_chunk(echo)

            # start T1 timer and enter COOKIE-ECHOED state
            self._t1_start(echo)
            self._set_association_state(AssociationState.COOKIE_ECHOED)
        elif (
            isinstance(chunk, CookieAckChunk)
            and self._association_state == AssociationState.COOKIE_ECHOED
        ):
            # cancel T1 timer and enter ESTABLISHED state
            self._t1_cancel()
            self._set_association_state(AssociationState.ESTABLISHED)
        elif isinstance(chunk, ErrorChunk) and self._association_state in [
            AssociationState.COOKIE_WAIT,
            AssociationState.COOKIE_ECHOED,
        ]:
            self._t1_cancel()
            self._set_association_state(AssociationState.CLOSED)
            self.__log_debug("x Could not establish association")
            return
        else:
            self.__log_debug(
                "x %s discarded in state %s", chunk, self._association_state
            )

    async def _receive_data_chunk(self, chunk: DataChunk) -> None:
        """
        Handle a DATA chunk.
        """
        self._sack_needed = True

        # A TSN beyond the 16-bit Gap Ack Block offsets cannot be acknowledged, so
        # the chunk is dropped and left out of the SACK (RFC 9260 section 6.2).
        if uint32_gt(chunk.tsn, (self._last_received_tsn + 0xFFFF) % SCTP_TSN_MODULO):
            self.__log_debug("x DATA chunk TSN %d is too far ahead", chunk.tsn)
            return

        if self._advertised_rwnd <= 0:
            next_tsn = tsn_plus_one(self._last_received_tsn)

            # Once the window is full, only accept the next TSN, as the data we
            # hold after a gap is waiting for it (RFC 9260 section 6.2).
            if uint32_gt(chunk.tsn, next_tsn):
                self.__log_debug("x DATA chunk TSN %d exceeds the window", chunk.tsn)
                return

            # Without a gap, the window is full of a message which is too large to
            # ever be complete. With one, bound what is received to fill it.
            if chunk.tsn == next_tsn and (
                not self._sack_ranges or self._advertised_rwnd <= -RECEIVE_WINDOW
            ):
                self.__log_debug("x DATA cannot be reassembled within the window")
                await self._abort()
                self._set_association_state(AssociationState.CLOSED)
                return

        # Mark the TSN as received.
        if self._mark_received(chunk.tsn):
            return

        # Reassemble the message, then deliver those which are in order.
        self._advertised_rwnd -= len(chunk.user_data) + RECEIVE_CHUNK_OVERHEAD
        message = self._inbound_reassembly.add_chunk(chunk)
        if message is not None:
            if message.chunks[0].flags & SCTP_DATA_UNORDERED:
                await self._receive_message(message)
            else:
                inbound_stream = self._get_inbound_stream(chunk.stream_id)
                inbound_stream.add_message(message)
                for message in inbound_stream.pop_messages():
                    await self._receive_message(message)

        await self._reset_deferred_streams()

    async def _receive_forward_tsn_chunk(self, chunk: ForwardTsnChunk) -> None:
        """
        Handle a FORWARD TSN chunk.
        """
        self._sack_needed = True

        # it's a duplicate
        if uint32_gte(self._last_received_tsn, chunk.cumulative_tsn):
            return

        # RFC 3758 sets no limit, but a jump close to 2^31 TSNs breaks comparisons
        # with the fragments we hold, so apply the same limit as for DATA.
        if uint32_gt(
            chunk.cumulative_tsn, (self._last_received_tsn + 0xFFFF) % SCTP_TSN_MODULO
        ):
            self.__log_debug(
                "x FORWARD TSN chunk TSN %d is too far ahead", chunk.cumulative_tsn
            )
            return

        # Advance the cumulative TSN, then remove the messages which miss a TSN.
        self._advance_received_tsn(chunk.cumulative_tsn)
        self._advertised_rwnd += self._inbound_reassembly.prune(self._last_received_tsn)

        # Deliver the messages which were waiting for the abandoned ones.
        for stream_id, stream_seq in chunk.streams:
            inbound_stream = self._get_inbound_stream(stream_id)

            # Advance the sequence number, but never move it backwards as a
            # FORWARD TSN can report a message again (RFC 3758 section 3.6).
            sequence_number = uint16_add(stream_seq, 1)
            if uint16_gt(sequence_number, inbound_stream.sequence_number):
                inbound_stream.sequence_number = sequence_number
            for message in inbound_stream.pop_messages():
                await self._receive_message(message)

        await self._reset_deferred_streams()

    async def _receive_message(self, message: InboundMessage) -> None:
        """
        Release a message from the receive window and deliver it.
        """
        self._advertised_rwnd += message.window_size
        await self._receive(
            message.chunks[0].stream_id, message.chunks[0].protocol, message.data
        )

    async def _receive_sack_chunk(self, chunk: SackChunk) -> None:
        """
        Handle a SACK chunk.
        """
        if uint32_gt(self._last_sacked_tsn, chunk.cumulative_tsn):
            return

        # Gap Ack Blocks acknowledge TSNs above the Cumulative TSN Ack, from their
        # start to their end (RFC 9260 section 3.3.4).
        if any(start < 1 or start > end for start, end in chunk.gaps):
            self.__log_debug("x SACK chunk has an invalid Gap Ack Block")
            return

        # Acknowledging a TSN which was not sent aborts the association
        # (RFC 9260 section 12.4). The outbound queue only holds unsent chunks.
        if self._outbound_queue:
            highest_sent_tsn = tsn_minus_one(self._outbound_queue[0].tsn)
        else:
            highest_sent_tsn = tsn_minus_one(self._local_tsn)
        highest_acked_tsn = (
            chunk.cumulative_tsn + max((end for _, end in chunk.gaps), default=0)
        ) % SCTP_TSN_MODULO
        # TSNs 2^31 apart compare neither way (RFC 1982 section 3.2). The Gap Ack
        # Blocks can reach past that point, so check the Cumulative TSN Ack too.
        if not (
            uint32_gte(highest_sent_tsn, chunk.cumulative_tsn)
            and uint32_gte(highest_sent_tsn, highest_acked_tsn)
        ):
            self.__log_debug("x SACK chunk acknowledges TSN %d", highest_acked_tsn)
            await self._abort()
            self._set_association_state(AssociationState.CLOSED)
            return

        received_time = time.monotonic()
        self._last_sacked_tsn = chunk.cumulative_tsn
        self._remote_rwnd = chunk.advertised_rwnd
        cwnd_fully_utilized = self._flight_size >= self._cwnd
        done = 0
        done_bytes = 0

        # handle acknowledged data
        while self._sent_queue and uint32_gte(
            self._last_sacked_tsn, self._sent_queue[0].tsn
        ):
            schunk = self._sent_queue.popleft()
            done += 1
            if not schunk._acked:
                done_bytes += schunk._book_size
            self._flight_size_decrease(schunk)

            # update RTO estimate
            if done == 1 and schunk._sent_count == 1:
                self._update_rto(received_time - schunk._sent_time)

        # Handle the Gap Ack Blocks.
        loss = False
        if chunk.gaps:
            # Offsets covered by an earlier block are skipped, so each TSN in flight
            # is added once however many blocks overlap.
            seen = set()
            covered = 0
            for start, end in sorted(chunk.gaps):
                for pos in range(max(start, covered + 1), end + 1):
                    seen.add((chunk.cumulative_tsn + pos) % SCTP_TSN_MODULO)
                covered = max(covered, end)

            # Determine the Highest TSN Newly Acknowledged (RFC 9260 section 7.2.4).
            highest_newly_acked = chunk.cumulative_tsn
            for schunk in self._sent_queue:
                if uint32_gt(schunk.tsn, highest_acked_tsn):
                    break
                if schunk.tsn in seen:
                    if not schunk._acked:
                        done_bytes += schunk._book_size
                        schunk._acked = True
                        highest_newly_acked = schunk.tsn
                    self._flight_size_decrease(schunk)

            # Count a miss for each missing TSN below it.
            for schunk in self._sent_queue:
                if uint32_gt(schunk.tsn, highest_newly_acked):
                    break
                if schunk.tsn not in seen:
                    schunk._misses += 1
                    if schunk._misses == 3:
                        schunk._misses = 0
                        if not self._maybe_abandon(schunk):
                            schunk._retransmit = True

                        schunk._acked = False
                        self._flight_size_decrease(schunk)

                        loss = True

        # adjust congestion window
        if self._fast_recovery_exit is None:
            if done and cwnd_fully_utilized:
                if self._cwnd <= self._ssthresh:
                    # slow start
                    self._cwnd += min(done_bytes, USERDATA_MAX_LENGTH)
                else:
                    # congestion avoidance
                    self._partial_bytes_acked += done_bytes
                    if self._partial_bytes_acked >= self._cwnd:
                        self._partial_bytes_acked -= self._cwnd
                        self._cwnd += USERDATA_MAX_LENGTH
            if loss:
                self._ssthresh = max(self._cwnd // 2, 4 * USERDATA_MAX_LENGTH)
                self._cwnd = self._ssthresh
                self._partial_bytes_acked = 0
                self._fast_recovery_exit = self._sent_queue[-1].tsn
                self._fast_recovery_transmit = True
        elif uint32_gte(chunk.cumulative_tsn, self._fast_recovery_exit):
            self._fast_recovery_exit = None

        if not self._sent_queue:
            # there is no outstanding data, stop T3
            self._t3_cancel()
        elif done:
            # the earliest outstanding chunk was acknowledged, restart T3
            self._t3_restart()

        self._update_advanced_peer_ack_point()
        await self._data_channel_flush()
        await self._transmit()

    async def _receive_reconfig_param(
        self,
        param: Union[
            StreamAddOutgoingParam, StreamResetOutgoingParam, StreamResetResponseParam
        ],
    ) -> None:
        """
        Handle a RE-CONFIG parameter.
        """
        self.__log_debug("<< %s", param)

        if isinstance(param, StreamResetOutgoingParam):
            if param.request_sequence != self._reconfig_response_seq:
                self._reconfig_deferred = param
                self._reconfig_response_seq = param.request_sequence
                await self._reset_deferred_streams()
            elif self._reconfig_deferred is None:
                # A retransmitted request is answered again (RFC 6525 section 5.2.1).
                await self._send_reconfig_param(
                    StreamResetResponseParam(
                        response_sequence=param.request_sequence,
                        result=RECONFIG_RESULT_SUCCESS_PERFORMED,
                    )
                )

            if self._reconfig_deferred is not None:
                await self._send_reconfig_param(
                    StreamResetResponseParam(
                        response_sequence=param.request_sequence,
                        result=RECONFIG_RESULT_IN_PROGRESS,
                    )
                )
        elif isinstance(param, StreamAddOutgoingParam):
            # increase inbound streams
            self._inbound_streams_count += param.new_streams

            # send response
            response_param = StreamResetResponseParam(
                response_sequence=param.request_sequence,
                result=RECONFIG_RESULT_SUCCESS_PERFORMED,
            )
            self._reconfig_response_seq = param.request_sequence

            await self._send_reconfig_param(response_param)
        elif isinstance(param, StreamResetResponseParam):
            if (
                self._reconfig_request
                and param.response_sequence == self._reconfig_request.request_sequence
            ):
                self._reconfig_timer_cancel()

                # The peer has not reset the streams yet, so the request is
                # sent again later (RFC 6525 section 5.2.7 H2).
                if param.result == RECONFIG_RESULT_IN_PROGRESS:
                    self._reconfig_timer_start()
                    self._reconfig_in_progress = True
                    return

                # Reset the streams only on success (RFC 6525 section 5.2.7 H3 and H4).
                # Otherwise the data channels close at once, as the application asked.
                reset = param.result in (
                    RECONFIG_RESULT_SUCCESS_NOTHING_TO_DO,
                    RECONFIG_RESULT_SUCCESS_PERFORMED,
                )
                for stream_id in self._reconfig_request.streams:
                    if reset:
                        self._forward_tsn_streams.pop(stream_id, None)
                        self._outbound_stream_seq.pop(stream_id, None)
                        self._data_channel_outbound_reset.add(stream_id)
                        self._data_channel_reset(stream_id)
                    else:
                        self._data_channel_closed(stream_id)

                self._reconfig_request = None
                await self._transmit_reconfig()

    async def _reset_deferred_streams(self) -> None:
        """
        Reset the streams of the peer's last request once their data is received.
        """
        # The reset waits for the data sent before the request, and is reported
        # as soon as it is done (RFC 6525 section 5.2.2 E2 and E5).
        request = self._reconfig_deferred
        if request is not None and uint32_gte(
            self._last_received_tsn, request.last_tsn
        ):
            self._reconfig_deferred = None

            # Discard the data of the streams.
            self._advertised_rwnd += self._inbound_reassembly.prune(
                self._last_received_tsn, reset_streams=request.streams
            )

            # mark closed inbound streams
            for stream_id in request.streams:
                inbound_stream = self._inbound_streams.pop(stream_id, None)
                if inbound_stream is not None:
                    self._advertised_rwnd += sum(
                        message.window_size for message in inbound_stream.messages
                    )

                # close data channel
                channel = self._data_channels.get(stream_id)
                if channel:
                    self._data_channel_inbound_reset.add(stream_id)
                    self._data_channel_close(channel)
                    self._data_channel_reset(stream_id)

            await self._send_reconfig_param(
                StreamResetResponseParam(
                    response_sequence=request.request_sequence,
                    result=RECONFIG_RESULT_SUCCESS_PERFORMED,
                )
            )

    async def _send(
        self,
        stream_id: int,
        pp_id: int,
        user_data: bytes,
        expiry: Optional[float] = None,
        max_retransmits: Optional[int] = None,
        ordered: bool = True,
    ) -> None:
        """
        Send data ULP -> stream.
        """
        if ordered:
            stream_seq = self._outbound_stream_seq.get(stream_id, 0)
        else:
            stream_seq = 0

        fragments = math.ceil(len(user_data) / USERDATA_MAX_LENGTH)
        pos = 0
        for fragment in range(0, fragments):
            chunk = DataChunk()
            chunk.flags = 0
            if not ordered:
                chunk.flags = SCTP_DATA_UNORDERED
            if fragment == 0:
                chunk.flags |= SCTP_DATA_FIRST_FRAG
            if fragment == fragments - 1:
                chunk.flags |= SCTP_DATA_LAST_FRAG
            chunk.tsn = self._local_tsn
            chunk.stream_id = stream_id
            chunk.stream_seq = stream_seq
            chunk.protocol = pp_id
            chunk.user_data = user_data[pos : pos + USERDATA_MAX_LENGTH]

            # FIXME: dynamically added attributes, mypy can't handle them
            # initialize counters
            chunk._abandoned = False
            chunk._acked = False
            chunk._book_size = len(chunk.user_data)
            chunk._expiry = expiry
            chunk._in_flight = False
            chunk._max_retransmits = max_retransmits
            chunk._misses = 0
            chunk._retransmit = False
            chunk._sent_count = 0
            chunk._sent_time = None

            pos += USERDATA_MAX_LENGTH
            self._local_tsn = tsn_plus_one(self._local_tsn)
            self._outbound_queue.append(chunk)

        if ordered:
            self._outbound_stream_seq[stream_id] = uint16_add(stream_seq, 1)

        # transmit outbound data
        await self._transmit()

    async def _send_chunk(
        self, chunk: Chunk, verification_tag: Optional[int] = None
    ) -> None:
        """
        Transmit a chunk (no bundling for now).

        The packet carries the peer's verification tag unless another is given.
        """
        self.__log_debug("> %s", chunk)
        await self.__transport._send_data(
            serialize_packet(
                self._local_port,
                self._remote_port,
                (
                    self._remote_verification_tag
                    if verification_tag is None
                    else verification_tag
                ),
                chunk,
            )
        )

    async def _send_reconfig_param(
        self,
        param: Union[
            StreamAddOutgoingParam, StreamResetOutgoingParam, StreamResetResponseParam
        ],
    ) -> None:
        chunk = ReconfigChunk()
        for k, cls in RECONFIG_PARAM_TYPES.items():
            if isinstance(param, cls):
                param_type = k
                break
        chunk.params.append((param_type, bytes(param)))

        self.__log_debug(">> %s", param)
        await self._send_chunk(chunk)

    async def _send_sack(self) -> None:
        """
        Build and send a selective acknowledgement (SACK) chunk.
        """
        # Report as many Gap Ack Blocks as fit in a packet (RFC 9260 section 6.2),
        # then as many duplicates.
        gaps = [
            (
                (first - self._last_received_tsn) % SCTP_TSN_MODULO,
                (last - self._last_received_tsn) % SCTP_TSN_MODULO,
            )
            for first, last in self._sack_ranges[:SACK_MAX_ENTRIES]
        ]

        sack = SackChunk()
        sack.cumulative_tsn = self._last_received_tsn
        sack.advertised_rwnd = max(0, self._advertised_rwnd)
        sack.duplicates = self._sack_duplicates[: SACK_MAX_ENTRIES - len(gaps)]
        sack.gaps = gaps

        await self._send_chunk(sack)

        self._sack_duplicates.clear()
        self._sack_needed = False

    def _set_association_state(self, state: AssociationState) -> None:
        """
        Transition the SCTP association to a new state.
        """
        if state != self._association_state:
            self.__log_debug("- %s -> %s", self._association_state, state)
            self._association_state = state

        if state == AssociationState.ESTABLISHED:
            self._set_transport_state("connected")
            for channel in list(self._data_channels.values()):
                # A data channel which is already closing must not become open
                # (W3C WebRTC section 6.2.2).
                if channel.negotiated and channel.readyState == "connecting":
                    channel._setReadyState("open")
            asyncio.ensure_future(self._data_channel_flush())
        elif state == AssociationState.SHUTDOWN_RECEIVED:
            self._set_transport_state("closed")
        elif state == AssociationState.CLOSED:
            self._reconfig_timer_cancel()
            self._t1_cancel()
            self._t2_cancel()
            self._t3_cancel()
            self._set_transport_state("closed")
            self.__transport._unregister_data_receiver(self)

            # Close data channels (W3C WebRTC section 6.2.5). Those which have no
            # stream identifier yet are only found in the queue.
            queued = [channel for channel, _, _ in self._data_channel_queue]
            self._data_channel_queue.clear()
            for stream_id in list(self._data_channels.keys()):
                # A "close" handler may already have closed this data channel.
                if stream_id in self._data_channels:
                    self._data_channel_closed(stream_id)
            for channel in queued:
                channel._setReadyState("closed")

            # no more events will be emitted, so remove all event listeners
            # to facilitate garbage collection.
            self.remove_all_listeners()

    def _set_transport_state(self, state: str) -> None:
        if state != self.__transport_state:
            self.__transport_state = state
            self.emit("statechange")

    # timers

    def _reconfig_timer_cancel(self) -> None:
        if self._reconfig_handle is not None:
            self.__log_debug("- RECONFIG cancel")
            self._reconfig_handle.cancel()
            self._reconfig_handle = None

    def _reconfig_timer_expired(self) -> None:
        assert self._reconfig_request is not None
        self._reconfig_handle = None

        # Sending the request again after an "In progress" response is not a
        # failure (RFC 6525 section 5.2.7 H2).
        if self._reconfig_in_progress:
            self._reconfig_in_progress = False
        else:
            self._reconfig_failures += 1
        self.__log_debug("x RECONFIG expired %d", self._reconfig_failures)

        if self._reconfig_failures > SCTP_MAX_ASSOCIATION_RETRANS:
            self._set_association_state(AssociationState.CLOSED)
        else:
            asyncio.ensure_future(self._send_reconfig_param(self._reconfig_request))

            # The timer backs off exponentially (RFC 6525 section 5.1.1).
            delay = min(self._rto * 2**self._reconfig_failures, SCTP_RTO_MAX)
            self._reconfig_handle = self._loop.call_later(
                delay, self._reconfig_timer_expired
            )

    def _reconfig_timer_start(self) -> None:
        assert self._reconfig_handle is None
        self._reconfig_failures = 0
        self._reconfig_in_progress = False
        self.__log_debug("- RECONFIG start")
        self._reconfig_handle = self._loop.call_later(
            self._rto, self._reconfig_timer_expired
        )

    def _t1_cancel(self) -> None:
        if self._t1_handle is not None:
            self.__log_debug("- T1(%s) cancel", chunk_type(self._t1_chunk))
            self._t1_handle.cancel()
            self._t1_handle = None
            self._t1_chunk = None

    def _t1_expired(self) -> None:
        self._t1_failures += 1
        self._t1_handle = None
        self.__log_debug(
            "x T1(%s) expired %d", chunk_type(self._t1_chunk), self._t1_failures
        )
        if self._t1_failures > SCTP_MAX_INIT_RETRANS:
            self._set_association_state(AssociationState.CLOSED)
        else:
            asyncio.ensure_future(self._send_chunk(self._t1_chunk))
            self._t1_handle = self._loop.call_later(self._rto, self._t1_expired)

    def _t1_start(self, chunk: Chunk) -> None:
        assert self._t1_handle is None
        self._t1_chunk = chunk
        self._t1_failures = 0
        self.__log_debug("- T1(%s) start", chunk_type(self._t1_chunk))
        self._t1_handle = self._loop.call_later(self._rto, self._t1_expired)

    def _t2_cancel(self) -> None:
        if self._t2_handle is not None:
            self.__log_debug("- T2(%s) cancel", chunk_type(self._t2_chunk))
            self._t2_handle.cancel()
            self._t2_handle = None
            self._t2_chunk = None

    def _t2_expired(self) -> None:
        self._t2_failures += 1
        self._t2_handle = None
        self.__log_debug(
            "x T2(%s) expired %d", chunk_type(self._t2_chunk), self._t2_failures
        )
        if self._t2_failures > SCTP_MAX_ASSOCIATION_RETRANS:
            self._set_association_state(AssociationState.CLOSED)
        else:
            asyncio.ensure_future(self._send_chunk(self._t2_chunk))
            self._t2_handle = self._loop.call_later(self._rto, self._t2_expired)

    def _t2_start(self, chunk: ShutdownAckChunk) -> None:
        assert self._t2_handle is None
        self._t2_chunk = chunk
        self._t2_failures = 0
        self.__log_debug("- T2(%s) start", chunk_type(self._t2_chunk))
        self._t2_handle = self._loop.call_later(self._rto, self._t2_expired)

    def _t3_expired(self) -> None:
        self._t3_handle = None
        self.__log_debug("x T3 expired")

        # Back off until the next RTT measurement (RFC 9260 section 6.3.3).
        self._rto = max(self._rto, min(self._rto * 2, SCTP_RTO_BACKOFF_MAX))

        # When probing a closed window, the probe is the only chunk outstanding, or
        # is about to be sent.
        if self._sent_queue:
            probing = (
                len(self._sent_queue) == 1
                and self._sent_queue[0]._book_size > self._remote_rwnd
            )
        else:
            probing = len(self._outbound_queue) > 0

        # mark retransmit or abandoned chunks
        for chunk in self._sent_queue:
            if not self._maybe_abandon(chunk):
                chunk._retransmit = True
            # Chunks awaiting retransmission are not outstanding (RFC 9260 section 1.3).
            self._flight_size_decrease(chunk)
        self._update_advanced_peer_ack_point()

        # Probing does not change the congestion window (RFC 9260 section 6.1).
        if not probing:
            self._fast_recovery_exit = None
            self._partial_bytes_acked = 0

            self._ssthresh = max(self._cwnd // 2, 4 * USERDATA_MAX_LENGTH)
            self._cwnd = USERDATA_MAX_LENGTH

        asyncio.ensure_future(self._transmit(window_probe=True))

    def _t3_restart(self) -> None:
        self.__log_debug("- T3 restart")
        if self._t3_handle is not None:
            self._t3_handle.cancel()
            self._t3_handle = None
        self._t3_handle = self._loop.call_later(self._rto, self._t3_expired)

    def _t3_start(self) -> None:
        assert self._t3_handle is None
        self.__log_debug("- T3 start")
        self._t3_handle = self._loop.call_later(self._rto, self._t3_expired)

    def _t3_cancel(self) -> None:
        if self._t3_handle is not None:
            self.__log_debug("- T3 cancel")
            self._t3_handle.cancel()
            self._t3_handle = None

    async def _transmit(self, *, window_probe: bool = False) -> None:
        """
        Transmit outbound data.

        If `window_probe` is `True`, one chunk may exceed the peer's receive window
        when no data is outstanding.
        """
        # The association may have closed since T3 expired.
        if self._association_state == AssociationState.CLOSED:
            return

        # send FORWARD TSN
        if self._forward_tsn_chunk is not None:
            await self._send_chunk(self._forward_tsn_chunk)
            self._forward_tsn_chunk = None

            # ensure T3 is running
            if not self._t3_handle:
                self._t3_start()

        # limit burst size
        if self._fast_recovery_exit is not None:
            burst_size = 2 * USERDATA_MAX_LENGTH
        else:
            burst_size = 4 * USERDATA_MAX_LENGTH
        cwnd = min(self._flight_size + burst_size, self._cwnd)

        # retransmit
        retransmit_earliest = True
        for chunk in self._sent_queue:
            if chunk._retransmit:
                if self._fast_recovery_transmit:
                    self._fast_recovery_transmit = False
                elif self._flight_size >= cwnd:
                    return
                self._flight_size_increase(chunk)

                chunk._misses = 0
                chunk._retransmit = False
                chunk._sent_count += 1
                await self._send_chunk(chunk)
                if retransmit_earliest:
                    # restart the T3 timer as the earliest outstanding TSN
                    # is being retransmitted
                    self._t3_restart()
            retransmit_earliest = False

        while self._outbound_queue and self._flight_size < cwnd:
            # Only a probe may exceed the peer's window (RFC 9260 section 6.1).
            chunk = self._outbound_queue[0]
            is_probe = window_probe and not self._sent_queue
            fits_window = self._flight_size + chunk._book_size <= self._remote_rwnd
            if not fits_window and not is_probe:
                break

            self._outbound_queue.popleft()
            self._sent_queue.append(chunk)
            self._flight_size_increase(chunk)

            # update counters
            chunk._sent_count += 1
            chunk._sent_time = time.monotonic()

            await self._send_chunk(chunk)
            if not self._t3_handle:
                self._t3_start()

        # The peer's window is closed. Send a probe after one RTO, as the SACK which
        # opens the window can be lost (RFC 9260 section 6.1).
        if self._outbound_queue and not self._sent_queue and not self._t3_handle:
            self._t3_start()

    async def _transmit_reconfig(self) -> None:
        if (
            self._association_state == AssociationState.ESTABLISHED
            and self._reconfig_queue
            and not self._reconfig_request
        ):
            streams = self._reconfig_queue[0:RECONFIG_MAX_STREAMS]

            # Pending messages are sent before the streams are reset (W3C WebRTC
            # section 6.2.4), so their TSNs precede the last assigned TSN.
            pending = {channel.id for channel, _, _ in self._data_channel_queue}
            if pending.intersection(streams):
                return

            self._reconfig_queue = self._reconfig_queue[RECONFIG_MAX_STREAMS:]
            param = StreamResetOutgoingParam(
                request_sequence=self._reconfig_request_seq,
                response_sequence=self._reconfig_response_seq,
                last_tsn=tsn_minus_one(self._local_tsn),
                streams=streams,
            )
            self._reconfig_request = param
            self._reconfig_request_seq = tsn_plus_one(self._reconfig_request_seq)

            self._reconfig_timer_start()
            await self._send_reconfig_param(param)

    def _update_advanced_peer_ack_point(self) -> None:
        """
        Try to advance "Advanced.Peer.Ack.Point" according to RFC 3758.
        """
        if uint32_gt(self._last_sacked_tsn, self._advanced_peer_ack_tsn):
            self._advanced_peer_ack_tsn = self._last_sacked_tsn

        # Abandoned chunks which are not sent yet are never sent, but their TSNs
        # follow those of the sent chunks, so they are skipped the same way.
        while self._outbound_queue and self._outbound_queue[0]._abandoned:
            self._sent_queue.append(self._outbound_queue.popleft())

        while self._sent_queue and self._sent_queue[0]._abandoned:
            chunk = self._sent_queue.popleft()
            self._advanced_peer_ack_tsn = chunk.tsn
            if not (chunk.flags & SCTP_DATA_UNORDERED):
                self._forward_tsn_streams[chunk.stream_id] = (
                    chunk.stream_seq,
                    chunk.tsn,
                )

        # Stop reporting streams whose abandoned chunks the peer acknowledged.
        self._forward_tsn_streams = {
            stream_id: (stream_seq, tsn)
            for stream_id, (stream_seq, tsn) in self._forward_tsn_streams.items()
            if uint32_gt(tsn, self._last_sacked_tsn)
        }

        # Send a FORWARD TSN until the peer acknowledges it, as an earlier one
        # may have been lost (RFC 3758 section 3.5 C3 and A5).
        if uint32_gt(self._advanced_peer_ack_tsn, self._last_sacked_tsn):
            self._forward_tsn_chunk = ForwardTsnChunk()
            self._forward_tsn_chunk.cumulative_tsn = self._advanced_peer_ack_tsn
            self._forward_tsn_chunk.streams = [
                (stream_id, stream_seq)
                for stream_id, (stream_seq, _) in self._forward_tsn_streams.items()
            ]

    def _update_rto(self, R: float) -> None:
        """
        Update RTO given a new roundtrip measurement R.
        """
        if self._srtt is None:
            self._rttvar = R / 2
            self._srtt = R
        else:
            self._rttvar = (1 - SCTP_RTO_BETA) * self._rttvar + SCTP_RTO_BETA * abs(
                self._srtt - R
            )
            self._srtt = (1 - SCTP_RTO_ALPHA) * self._srtt + SCTP_RTO_ALPHA * R
        self._rto = max(SCTP_RTO_MIN, min(self._srtt + 4 * self._rttvar, SCTP_RTO_MAX))

    def _data_channel_close(self, channel: RTCDataChannel) -> None:
        """
        Request closing the datachannel by sending an Outgoing Stream Reset Request.
        """
        if channel.readyState not in ["closing", "closed"]:
            channel._setReadyState("closing")

            # A data channel without a stream identifier has not been announced
            # to the peer yet, so it closes at once.
            if (
                self._association_state == AssociationState.ESTABLISHED
                and channel.id is not None
            ):
                # queue a stream reset
                self._reconfig_queue.append(channel.id)
                if len(self._reconfig_queue) == 1:
                    asyncio.ensure_future(self._transmit_reconfig())
            else:
                # remove any queued messages for the datachannel
                new_queue: DataChannelQueue = deque()
                for queue_item in self._data_channel_queue:
                    if queue_item[0] != channel:
                        new_queue.append(queue_item)
                self._data_channel_queue = new_queue

                # mark the datachannel as closed
                if channel.id is not None:
                    self._data_channels.pop(channel.id)
                channel._setReadyState("closed")

    def _data_channel_closed(self, stream_id: int) -> None:
        self._data_channel_inbound_reset.discard(stream_id)
        self._data_channel_outbound_reset.discard(stream_id)
        channel = self._data_channels.pop(stream_id)
        channel._setReadyState("closed")

    async def _data_channel_flush(self) -> None:
        """
        Try to flush buffered data to the SCTP layer.

        We wait until the association is established, as we need to know
        whether we are a client or a server to correctly assign an odd/even ID
        to the data channels.
        """
        if self._association_state != AssociationState.ESTABLISHED:
            return

        while self._data_channel_queue and not self._outbound_queue:
            channel, protocol, user_data = self._data_channel_queue.popleft()

            # register channel if necessary
            stream_id = channel.id
            if stream_id is None:
                stream_id = self._data_channel_id
                while stream_id in self._data_channels:
                    stream_id += 2
                self._data_channels[stream_id] = channel
                channel._setId(stream_id)

            # send data
            if protocol == WEBRTC_DCEP:
                await self._send(stream_id, protocol, user_data)
            else:
                if channel.maxPacketLifeTime is not None:
                    expiry = time.monotonic() + (channel.maxPacketLifeTime / 1000)
                else:
                    expiry = None
                await self._send(
                    stream_id,
                    protocol,
                    user_data,
                    expiry=expiry,
                    max_retransmits=channel.maxRetransmits,
                    ordered=channel.ordered,
                )
                channel._addBufferedAmount(-len(user_data))

        # A stream reset may have been waiting for these messages.
        await self._transmit_reconfig()

    def _data_channel_add_negotiated(self, channel: RTCDataChannel) -> None:
        if channel.id in self._data_channels:
            raise ValueError(f"Data channel with ID {channel.id} already registered")

        self._data_channels[channel.id] = channel

        if self._association_state == AssociationState.ESTABLISHED:
            channel._setReadyState("open")

    def _data_channel_open(self, channel: RTCDataChannel) -> None:
        if channel.id is not None:
            if channel.id in self._data_channels:
                raise ValueError(
                    f"Data channel with ID {channel.id} already registered"
                )
            else:
                self._data_channels[channel.id] = channel

        channel_type = DATA_CHANNEL_RELIABLE
        priority = 0
        reliability = 0

        if not channel.ordered:
            channel_type |= 0x80
        if channel.maxRetransmits is not None:
            channel_type |= 1
            reliability = channel.maxRetransmits
        elif channel.maxPacketLifeTime is not None:
            channel_type |= 2
            reliability = channel.maxPacketLifeTime

        # The label and protocol lengths count bytes, not characters
        # (RFC 8832 section 5.1).
        label = channel.label.encode("utf8")
        protocol = channel.protocol.encode("utf8")
        data = pack(
            "!BBHLHH",
            DATA_CHANNEL_OPEN,
            channel_type,
            priority,
            reliability,
            len(label),
            len(protocol),
        )
        data += label
        data += protocol
        self._data_channel_queue.append((channel, WEBRTC_DCEP, data))
        asyncio.ensure_future(self._data_channel_flush())

    async def _data_channel_receive(
        self, stream_id: int, pp_id: int, data: bytes
    ) -> None:
        if pp_id == WEBRTC_DCEP and len(data):
            msg_type = data[0]
            if msg_type == DATA_CHANNEL_OPEN and len(data) >= 12:
                # A DATA_CHANNEL_OPEN on a used stream or which is not well formed
                # is not acknowledged (RFC 8832 section 6).
                if stream_id in self._data_channels:
                    self.__log_debug("x DATA_CHANNEL_OPEN on used stream %d", stream_id)
                    return

                (
                    msg_type,
                    channel_type,
                    priority,
                    reliability,
                    label_length,
                    protocol_length,
                ) = unpack_from("!BBHLHH", data)
                if 12 + label_length + protocol_length > len(data):
                    self.__log_debug("x DATA_CHANNEL_OPEN has an invalid length")
                    return
                pos = 12
                try:
                    label = data[pos : pos + label_length].decode("utf8")
                    pos += label_length
                    protocol = data[pos : pos + protocol_length].decode("utf8")
                except UnicodeDecodeError:
                    self.__log_debug("x DATA_CHANNEL_OPEN is not valid UTF-8")
                    return

                # Check the channel type.
                maxPacketLifeTime = None
                maxRetransmits = None
                if (channel_type & 0x03) == 1:
                    maxRetransmits = reliability
                elif (channel_type & 0x03) == 2:
                    maxPacketLifeTime = reliability

                # Register the channel.
                parameters = RTCDataChannelParameters(
                    label=label,
                    ordered=(channel_type & 0x80) == 0,
                    maxPacketLifeTime=maxPacketLifeTime,
                    maxRetransmits=maxRetransmits,
                    protocol=protocol,
                    id=stream_id,
                )
                channel = RTCDataChannel(self, parameters, False)
                channel._setReadyState("open")
                self._data_channels[stream_id] = channel

                # Send the ACK.
                self._data_channel_queue.append(
                    (channel, WEBRTC_DCEP, pack("!B", DATA_CHANNEL_ACK))
                )
                await self._data_channel_flush()

                # Emit the channel.
                self.emit("datachannel", channel)
            elif msg_type == DATA_CHANNEL_ACK and stream_id in self._data_channels:
                channel = self._data_channels[stream_id]

                # A closing data channel is not opened again (W3C WebRTC section 6.2.2).
                if channel.readyState == "connecting":
                    channel._setReadyState("open")
        elif pp_id == WEBRTC_STRING and stream_id in self._data_channels:
            # Decoding as UTF-8 replaces invalid sequences (W3C WebRTC section 6.2.8).
            self._data_channels[stream_id].emit(
                "message", data.decode("utf8", errors="replace")
            )
        elif pp_id == WEBRTC_STRING_EMPTY and stream_id in self._data_channels:
            # emit message
            self._data_channels[stream_id].emit("message", "")
        elif pp_id == WEBRTC_BINARY and stream_id in self._data_channels:
            # emit message
            self._data_channels[stream_id].emit("message", data)
        elif pp_id == WEBRTC_BINARY_EMPTY and stream_id in self._data_channels:
            # emit message
            self._data_channels[stream_id].emit("message", b"")

    def _data_channel_reset(self, stream_id: int) -> None:
        # The data channel and its stream identifier are only released once the
        # streams are reset in both directions (RFC 8831 section 6.7).
        if (
            stream_id in self._data_channel_inbound_reset
            and stream_id in self._data_channel_outbound_reset
        ):
            self._data_channel_closed(stream_id)

    def _data_channel_send(
        self, channel: RTCDataChannel, data: Union[bytes, str]
    ) -> None:
        if data == "":
            pp_id, user_data = WEBRTC_STRING_EMPTY, b"\x00"
        elif isinstance(data, str):
            pp_id, user_data = WEBRTC_STRING, data.encode("utf8")
        elif data == b"":
            pp_id, user_data = WEBRTC_BINARY_EMPTY, b"\x00"
        else:
            pp_id, user_data = WEBRTC_BINARY, data

        # A maximum message size of 0 means the remote party can handle
        # messages of any size.
        if self._remote_max_message_size and (
            len(user_data) > self._remote_max_message_size
        ):
            raise ValueError(
                f"Cannot send message of {len(user_data)} bytes, the remote party "
                f"only supports messages up to {self._remote_max_message_size} bytes"
            )

        channel._addBufferedAmount(len(user_data))
        self._data_channel_queue.append((channel, pp_id, user_data))
        asyncio.ensure_future(self._data_channel_flush())
