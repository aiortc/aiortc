import asyncio
import contextlib
import itertools
import math
from collections.abc import AsyncGenerator, Generator
from struct import pack
from typing import TypeVar, cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aiortc.exceptions import InvalidStateError
from aiortc.rtcdatachannel import RTCDataChannel, RTCDataChannelParameters
from aiortc.rtcsctptransport import (
    DATA_CHANNEL_ACK,
    DATA_CHANNEL_OPEN,
    LOCAL_MAX_MESSAGE_SIZE,
    RECEIVE_CHUNK_OVERHEAD,
    RECEIVE_WINDOW,
    RECONFIG_RESULT_IN_PROGRESS,
    RECONFIG_RESULT_SUCCESS_PERFORMED,
    REMOTE_DEFAULT_MAX_MESSAGE_SIZE,
    SCTP_DATA_FIRST_FRAG,
    SCTP_DATA_LAST_FRAG,
    SCTP_DATA_UNORDERED,
    SCTP_MAX_PACKET_LENGTH,
    SCTP_PRSCTP_SUPPORTED,
    SCTP_STATE_COOKIE,
    SCTP_STR_RESET_OUT_REQUEST,
    SCTP_STR_RESET_RESPONSE,
    USERDATA_MAX_LENGTH,
    WEBRTC_BINARY,
    WEBRTC_DCEP,
    WEBRTC_STRING,
    AbortChunk,
    AssociationState,
    Chunk,
    CookieAckChunk,
    CookieEchoChunk,
    DataChunk,
    ErrorChunk,
    ForwardTsnChunk,
    HeartbeatAckChunk,
    HeartbeatChunk,
    InboundMessage,
    InboundReassembly,
    InboundStream,
    InitAckChunk,
    InitChunk,
    ReconfigChunk,
    RTCSctpCapabilities,
    RTCSctpTransport,
    SackChunk,
    ShutdownAckChunk,
    ShutdownChunk,
    ShutdownCompleteChunk,
    StreamAddOutgoingParam,
    StreamResetOutgoingParam,
    StreamResetResponseParam,
    parse_packet,
    serialize_packet,
    tsn_minus_one,
    tsn_plus_one,
)
from google_crc32c import value as crc32c

from .utils import (
    ClosedDtlsTransport,
    asynctest,
    dummy_dtls_transport_pair,
    load,
    set_loss_pattern,
    track_exceptions,
)

T = TypeVar("T")


@contextlib.asynccontextmanager
async def client_and_server() -> AsyncGenerator[
    tuple[RTCSctpTransport, RTCSctpTransport], None
]:
    # The controlled side resolves to the DTLS client in auto mode.
    async with dummy_dtls_transport_pair() as (server_transport, client_transport):
        client = RTCSctpTransport(client_transport)
        server = RTCSctpTransport(server_transport)
        assert client.is_server is False
        assert server.is_server is True

        try:
            yield client, server
        finally:
            await client.stop()
            await server.stop()
            assert client._association_state == AssociationState.CLOSED
            assert client.state == "closed"
            assert server._association_state == AssociationState.CLOSED
            assert server.state == "closed"


@contextlib.asynccontextmanager
async def client_standalone() -> AsyncGenerator[RTCSctpTransport, None]:
    async with dummy_dtls_transport_pair() as (_, client_transport):
        client = RTCSctpTransport(client_transport)
        assert client.is_server is False
        client._association_state = AssociationState.ESTABLISHED
        client._remote_rwnd = 131072

        try:
            yield client
        finally:
            client._set_association_state(AssociationState.CLOSED)


async def noop_init() -> None:
    pass


async def noop_send_chunk(chunk: Chunk) -> None:
    pass


def outstanding_tsns(client: RTCSctpTransport) -> list[int]:
    return [chunk.tsn for chunk in client._sent_queue]


def queued_tsns(client: RTCSctpTransport) -> list[int]:
    return [chunk.tsn for chunk in client._outbound_queue]


def track_channels(transport: RTCSctpTransport) -> list[RTCDataChannel]:
    channels = []

    @transport.on("datachannel")
    def on_datachannel(channel: RTCDataChannel) -> None:
        channels.append(channel)

    return channels


def track_states(transport: RTCSctpTransport) -> list[str]:
    states = []

    @transport.on("statechange")
    def on_statechange() -> None:
        states.append(transport.state)

    return states


async def wait_for_outcome(client: RTCSctpTransport, server: RTCSctpTransport) -> None:
    final = [AssociationState.ESTABLISHED, AssociationState.CLOSED]
    for i in range(100):
        if client._association_state in final and server._association_state in final:
            break
        await asyncio.sleep(0.1)


class SctpPacketTest(TestCase):
    def roundtrip_packet(self, data: bytes, cls: type[T]) -> T:
        source_port, destination_port, verification_tag, chunks = parse_packet(data)
        self.assertEqual(source_port, 5000)
        self.assertEqual(destination_port, 5000)
        self.assertEqual(len(chunks), 1)
        output = serialize_packet(
            source_port, destination_port, verification_tag, chunks[0]
        )
        self.assertEqual(output, data)

        self.assertIsInstance(chunks[0], cls)
        return cast(T, chunks[0])

    def assertParseFails(self, chunk_type: int, body: bytes, message: str) -> None:
        chunk = Chunk(body=body)
        chunk.type = chunk_type
        data = serialize_packet(5000, 5000, 0, chunk)
        with self.assertRaises(ValueError) as cm:
            parse_packet(data)
        self.assertEqual(str(cm.exception), message)

    def test_parse_init(self) -> None:
        data = load("sctp_init.bin")
        chunk = self.roundtrip_packet(data, InitChunk)

        self.assertEqual(chunk.type, 1)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(len(chunk.body), 82)
        self.assertEqual(repr(chunk), "InitChunk(flags=0)")

    def test_parse_init_invalid_checksum(self) -> None:
        data = load("sctp_init.bin")
        data = data[0:8] + b"\x01\x02\x03\x04" + data[12:]
        with self.assertRaises(ValueError) as cm:
            self.roundtrip_packet(data, None)
        self.assertEqual(str(cm.exception), "SCTP packet has invalid checksum")

    def test_parse_init_truncated_packet_header(self) -> None:
        data = load("sctp_init.bin")[0:10]
        with self.assertRaises(ValueError) as cm:
            self.roundtrip_packet(data, None)
        self.assertEqual(str(cm.exception), "SCTP packet length is less than 16 bytes")

    def test_parse_cookie_echo(self) -> None:
        data = load("sctp_cookie_echo.bin")
        chunk = self.roundtrip_packet(data, CookieEchoChunk)

        self.assertEqual(chunk.type, 10)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(len(chunk.body), 8)

    def test_parse_abort(self) -> None:
        data = load("sctp_abort.bin")
        chunk = self.roundtrip_packet(data, AbortChunk)

        self.assertEqual(chunk.type, 6)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(
            chunk.params, [(13, b"Expected B-bit for TSN=4ce1f17f, SID=0001, SSN=0000")]
        )

    def test_parse_data(self) -> None:
        data = load("sctp_data.bin")
        chunk = self.roundtrip_packet(data, DataChunk)

        self.assertEqual(chunk.type, 0)
        self.assertEqual(chunk.flags, 3)
        self.assertEqual(chunk.tsn, 2584679421)
        self.assertEqual(chunk.stream_id, 1)
        self.assertEqual(chunk.stream_seq, 1)
        self.assertEqual(chunk.protocol, 51)
        self.assertEqual(chunk.user_data, b"ping")
        self.assertEqual(
            repr(chunk), "DataChunk(flags=3, tsn=2584679421, stream_id=1, stream_seq=1)"
        )

    def test_serialize_data_max_length(self) -> None:
        """
        A DATA chunk carrying the maximum amount of user data must fit
        within the maximum SCTP packet size.
        """
        chunk = DataChunk()
        chunk.user_data = b"M" * USERDATA_MAX_LENGTH
        packet = serialize_packet(5000, 5000, 0, chunk)
        self.assertLessEqual(len(packet), SCTP_MAX_PACKET_LENGTH)

    def test_parse_data_padding(self) -> None:
        data = load("sctp_data_padding.bin")
        chunk = self.roundtrip_packet(data, DataChunk)

        self.assertEqual(chunk.type, 0)
        self.assertEqual(chunk.flags, 3)
        self.assertEqual(chunk.tsn, 2584679421)
        self.assertEqual(chunk.stream_id, 1)
        self.assertEqual(chunk.stream_seq, 1)
        self.assertEqual(chunk.protocol, 51)
        self.assertEqual(chunk.user_data, b"M")
        self.assertEqual(
            repr(chunk), "DataChunk(flags=3, tsn=2584679421, stream_id=1, stream_seq=1)"
        )

    def test_parse_data_truncated_chunk_value(self) -> None:
        data = load("sctp_data_truncated.bin")
        with self.assertRaises(ValueError) as cm:
            self.roundtrip_packet(data, None)
        self.assertEqual(
            str(cm.exception), "SCTP chunk has an invalid length of 8 bytes"
        )

    def test_parse_data_zero_length(self) -> None:
        data = load("sctp_data_zero_length.bin")
        with self.assertRaises(ValueError) as cm:
            self.roundtrip_packet(data, None)
        self.assertEqual(
            str(cm.exception), "SCTP chunk has an invalid length of 0 bytes"
        )

    def test_parse_error(self) -> None:
        data = load("sctp_error.bin")
        chunk = self.roundtrip_packet(data, ErrorChunk)

        self.assertEqual(chunk.type, 9)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(chunk.params, [(1, b"\x30\x39\x00\x00")])

    def test_parse_forward_tsn(self) -> None:
        data = load("sctp_forward_tsn.bin")
        chunk = self.roundtrip_packet(data, ForwardTsnChunk)

        self.assertEqual(chunk.type, 192)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(chunk.cumulative_tsn, 1234)
        self.assertEqual(chunk.streams, [(12, 34)])
        self.assertEqual(
            repr(chunk), "ForwardTsnChunk(cumulative_tsn=1234, streams=[(12, 34)])"
        )

    def test_parse_heartbeat(self) -> None:
        data = load("sctp_heartbeat.bin")
        chunk = self.roundtrip_packet(data, HeartbeatChunk)

        self.assertEqual(chunk.type, 4)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(
            chunk.params,
            [
                (
                    1,
                    b"\xb5o\xaaZvZ\x06\x00\x00\x00\x00\x00\x00\x00\x00\x00{\x10\x00\x00"
                    b"\x004\xeb\x07F\x10\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00",
                )
            ],
        )

    def test_parse_reconfig_reset_out(self) -> None:
        data = load("sctp_reconfig_reset_out.bin")
        chunk = self.roundtrip_packet(data, ReconfigChunk)

        self.assertEqual(chunk.type, 130)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(
            chunk.params, [(13, b"\x8b\xd8\n[\xe4\x8b\xecs\x8b\xd8\n^\x00\x01")]
        )

        # Outgoing SSN Reset Request Parameter
        param_data = chunk.params[0][1]
        param = StreamResetOutgoingParam.parse(param_data)
        self.assertEqual(param.request_sequence, 2346191451)
        self.assertEqual(param.response_sequence, 3834375283)
        self.assertEqual(param.last_tsn, 2346191454)
        self.assertEqual(param.streams, [1])
        self.assertEqual(bytes(param), param_data)

    def test_parse_reconfig_add_out(self) -> None:
        data = load("sctp_reconfig_add_out.bin")
        chunk = self.roundtrip_packet(data, ReconfigChunk)

        self.assertEqual(chunk.type, 130)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(chunk.params, [(17, b"\xca\x02\xf60\x00\x10\x00\x00")])

        # Add Outgoing Streams Request Parameter
        param_data = chunk.params[0][1]
        param = StreamAddOutgoingParam.parse(param_data)
        self.assertEqual(param.request_sequence, 3389191728)
        self.assertEqual(param.new_streams, 16)
        self.assertEqual(bytes(param), param_data)

    def test_parse_reconfig_response(self) -> None:
        data = load("sctp_reconfig_response.bin")
        chunk = self.roundtrip_packet(data, ReconfigChunk)

        self.assertEqual(chunk.type, 130)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(chunk.params, [(16, b"\x91S\x1fT\x00\x00\x00\x01")])

        # Re-configuration Response Parameter
        param_data = chunk.params[0][1]
        param = StreamResetResponseParam.parse(param_data)
        self.assertEqual(param.response_sequence, 2438143828)
        self.assertEqual(param.result, 1)
        self.assertEqual(bytes(param), param_data)

    def test_parse_sack(self) -> None:
        data = load("sctp_sack.bin")
        chunk = self.roundtrip_packet(data, SackChunk)

        self.assertEqual(chunk.type, 3)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(chunk.cumulative_tsn, 2222939037)
        self.assertEqual(chunk.gaps, [(2, 2), (4, 4)])
        self.assertEqual(chunk.duplicates, [2222939041])
        self.assertEqual(
            repr(chunk),
            "SackChunk(flags=0, advertised_rwnd=128160, cumulative_tsn=2222939037, "
            "gaps=[(2, 2), (4, 4)])",
        )

    def test_parse_shutdown(self) -> None:
        data = load("sctp_shutdown.bin")
        chunk = self.roundtrip_packet(data, ShutdownChunk)

        self.assertEqual(
            repr(chunk), "ShutdownChunk(flags=0, cumulative_tsn=2696426712)"
        )
        self.assertEqual(chunk.type, 7)
        self.assertEqual(chunk.flags, 0)
        self.assertEqual(chunk.cumulative_tsn, 2696426712)

    def test_parse_shutdown_ack(self) -> None:
        data = load("sctp_shutdown_ack.bin")
        chunk = self.roundtrip_packet(data, ShutdownAckChunk)

        self.assertEqual(chunk.type, 8)

    def test_parse_parameter_invalid_length(self) -> None:
        init_fields = pack("!LLHHL", 1, 65535, 1, 1, 1)
        for chunk_type, fields in [
            (AbortChunk.type, b""),
            (ErrorChunk.type, b""),
            (HeartbeatChunk.type, b""),
            (HeartbeatAckChunk.type, b""),
            (InitChunk.type, init_fields),
            (InitAckChunk.type, init_fields),
            (ReconfigChunk.type, b""),
        ]:
            # The length is shorter than the parameter header or exceeds the chunk.
            for param_length in [0, 3, 8]:
                with self.subTest(chunk_type=chunk_type, param_length=param_length):
                    self.assertParseFails(
                        chunk_type,
                        fields + pack("!HH", 5, param_length),
                        f"SCTP parameter has an invalid length of {param_length} bytes",
                    )

    def test_parse_truncated_value(self) -> None:
        for chunk_type, body in [
            (DataChunk.type, b""),
            (DataChunk.type, b"\x00" * 11),
            (ForwardTsnChunk.type, b""),
            (ForwardTsnChunk.type, b"\x00" * 6),
            (InitChunk.type, b""),
            (InitAckChunk.type, b"\x00" * 15),
            (SackChunk.type, b""),
            # The SACK announces a gap block which is missing.
            (SackChunk.type, pack("!LLHH", 0, 0, 1, 0)),
            (ShutdownChunk.type, b""),
        ]:
            with self.subTest(chunk_type=chunk_type, body=body):
                self.assertParseFails(
                    chunk_type,
                    body,
                    f"SCTP chunk of type {chunk_type} has a truncated value",
                )


class ChunkFactory:
    def __init__(self, tsn: int = 1) -> None:
        self.tsn = tsn
        self.stream_seq = 0

    def create(self, frags: list[bytes], ordered: bool = True) -> list[DataChunk]:
        chunks = []

        for i, frag in enumerate(frags):
            flags = 0
            if not ordered:
                flags |= SCTP_DATA_UNORDERED
            if i == 0:
                flags |= SCTP_DATA_FIRST_FRAG
            if i == len(frags) - 1:
                flags |= SCTP_DATA_LAST_FRAG

            chunk = DataChunk(flags=flags)
            chunk.protocol = 123
            chunk.stream_id = 456
            if ordered:
                chunk.stream_seq = self.stream_seq
            chunk.tsn = self.tsn
            chunk.user_data = frag
            chunks.append(chunk)

            self.tsn += 1

        if ordered:
            self.stream_seq += 1

        return chunks


class InboundReassemblyTest(TestCase):
    def setUp(self) -> None:
        self.factory = ChunkFactory(tsn=100)
        self.reassembly = InboundReassembly()

    def add_chunks(self, chunks: list[DataChunk]) -> list[bytes]:
        """
        Add chunks and return the data of the messages they complete.
        """
        messages = [self.reassembly.add_chunk(chunk) for chunk in chunks]
        return [message.data for message in messages if message is not None]

    def assertHeld(self, *messages: list[DataChunk]) -> None:
        self.assertEqual(
            [message.chunks for message in self.reassembly.messages], list(messages)
        )

    def test_whole(self) -> None:
        chunks = self.factory.create([b"foo"])
        self.assertEqual(self.add_chunks(chunks), [b"foo"])
        self.assertHeld()

    def test_fragments(self) -> None:
        chunks = self.factory.create([b"foo", b"bar", b"baz", b"qux"])
        for order in itertools.permutations(range(4)):
            with self.subTest(order=order):
                shuffled = [chunks[i] for i in order]
                self.assertEqual(self.add_chunks(shuffled[:3]), [])
                self.assertEqual(self.add_chunks(shuffled[3:]), [b"foobarbazqux"])
                self.assertHeld()

    def test_fragments_tsn_wrap(self) -> None:
        self.factory.tsn = 4294967294
        chunks = self.factory.create([b"foo", b"bar", b"baz", b"qux"])
        for chunk in chunks:
            chunk.tsn %= 4294967296
        self.assertEqual(self.add_chunks([chunks[i] for i in (3, 0, 2)]), [])
        self.assertHeld([chunks[0]], [chunks[2], chunks[3]])
        self.assertEqual(self.add_chunks([chunks[1]]), [b"foobarbazqux"])

    def test_fragments_invalid(self) -> None:
        # The first message has no last fragment.
        chunks = self.factory.create([b"foo", b"bar"])
        chunks[1].flags = SCTP_DATA_FIRST_FRAG
        chunks += self.factory.create([b"baz"])
        chunks[2].flags = SCTP_DATA_LAST_FRAG
        self.assertEqual(self.add_chunks(chunks), [b"barbaz"])
        self.assertHeld([chunks[0]])

        # The last fragment is followed by another one.
        self.reassembly = InboundReassembly()
        chunks = self.factory.create([b"foo", b"bar", b"baz"])
        chunks[1].flags = SCTP_DATA_LAST_FRAG
        self.assertEqual(self.add_chunks([chunks[1], chunks[2]]), [])
        self.assertHeld([chunks[1]], [chunks[2]])
        self.assertEqual(self.add_chunks([chunks[0]]), [b"foobar"])
        self.assertHeld([chunks[2]])

    def test_messages_interleaved(self) -> None:
        first = self.factory.create([b"foo", b"bar"])
        second = self.factory.create([b"baz", b"qux"])

        # The neighbours belong to different messages.
        self.assertEqual(self.add_chunks([first[1], second[0]]), [])
        self.assertHeld([first[1]], [second[0]])

        self.assertEqual(self.add_chunks([second[1]]), [b"bazqux"])
        self.assertHeld([first[1]])
        self.assertEqual(self.add_chunks([first[0]]), [b"foobar"])
        self.assertHeld()

    def test_streams_not_mixed(self) -> None:
        chunks = self.factory.create([b"foo", b"bar"])
        chunks[1].stream_id = 789
        self.assertEqual(self.add_chunks(chunks), [])
        self.assertHeld([chunks[0]], [chunks[1]])

    def test_prune(self) -> None:
        first = self.factory.create([b"foo", b"bar"])
        second = self.factory.create([b"baz", b"qux"])

        self.assertEqual(self.reassembly.prune(99), 0)
        self.add_chunks([first[1], second[0]])
        self.assertEqual(self.reassembly.prune(101), 3 + RECEIVE_CHUNK_OVERHEAD)
        self.assertHeld([second[0]])

    def test_prune_message_in_progress(self) -> None:
        chunks = self.factory.create([b"foo", b"bar", b"baz", b"qux"])

        # The fragments up to the TSN are all received, so they are kept.
        self.add_chunks(chunks[0:2])
        self.assertEqual(self.reassembly.prune(101), 0)
        self.assertHeld(chunks[0:2])

        # The stream is reset, so they are pruned.
        self.assertEqual(self.reassembly.prune(101, reset_streams=[789]), 0)
        size = 6 + 2 * RECEIVE_CHUNK_OVERHEAD
        self.assertEqual(self.reassembly.prune(101, reset_streams=[456]), size)
        self.assertHeld()

        # A fragment before the TSN is missing, so they are pruned.
        self.add_chunks([chunks[0], chunks[2]])
        self.assertEqual(self.reassembly.prune(102), size)
        self.assertHeld()

        # The first fragment is missing, so they are pruned.
        self.add_chunks(chunks[1:3])
        self.assertEqual(self.reassembly.prune(102), size)
        self.assertHeld()


class InboundStreamTest(TestCase):
    def setUp(self) -> None:
        self.stream = InboundStream()

    def add_message(self, stream_seq: int) -> list[int]:
        """
        Add a message and return the sequence numbers of the delivered ones.
        """
        chunk = DataChunk(flags=SCTP_DATA_FIRST_FRAG | SCTP_DATA_LAST_FRAG)
        chunk.stream_seq = stream_seq
        self.stream.add_message(InboundMessage([chunk]))
        return self.pop_messages()

    def pop_messages(self) -> list[int]:
        return [message.chunks[0].stream_seq for message in self.stream.pop_messages()]

    def test_in_order(self) -> None:
        self.assertEqual(self.add_message(0), [0])
        self.assertEqual(self.add_message(1), [1])
        self.assertEqual(self.stream.sequence_number, 2)

    def test_out_of_order(self) -> None:
        for stream_seq in (3, 1, 4):
            self.assertEqual(self.add_message(stream_seq), [])
        self.assertEqual(self.add_message(0), [0, 1])
        self.assertEqual(self.stream.sequence_number, 2)
        self.assertEqual(self.add_message(2), [2, 3, 4])
        self.assertEqual(self.stream.sequence_number, 5)
        self.assertEqual(self.stream.messages, [])

    def test_sequence_number_advanced(self) -> None:
        for stream_seq in (1, 3, 5):
            self.assertEqual(self.add_message(stream_seq), [])

        # Messages up to the new sequence number are delivered.
        self.stream.sequence_number = 3
        self.assertEqual(self.pop_messages(), [1, 3])
        self.assertEqual(self.stream.sequence_number, 4)

    def test_sequence_number_old(self) -> None:
        self.stream.sequence_number = 5
        self.assertEqual(self.add_message(7), [])
        self.assertEqual(self.add_message(2), [2])
        self.assertEqual(self.stream.sequence_number, 5)

    def test_sequence_number_wrap(self) -> None:
        self.stream.sequence_number = 65534
        self.assertEqual(self.add_message(0), [])
        self.assertEqual(self.add_message(65535), [])
        self.assertEqual(self.add_message(65534), [65534, 65535, 0])
        self.assertEqual(self.stream.sequence_number, 1)


class SctpUtilTest(TestCase):
    def test_tsn_minus_one(self) -> None:
        self.assertEqual(tsn_minus_one(0), 4294967295)
        self.assertEqual(tsn_minus_one(1), 0)
        self.assertEqual(tsn_minus_one(4294967294), 4294967293)
        self.assertEqual(tsn_minus_one(4294967295), 4294967294)

    def test_tsn_plus_one(self) -> None:
        self.assertEqual(tsn_plus_one(0), 1)
        self.assertEqual(tsn_plus_one(1), 2)
        self.assertEqual(tsn_plus_one(4294967294), 4294967295)
        self.assertEqual(tsn_plus_one(4294967295), 0)


class RTCSctpTransportTest(TestCase):
    @contextlib.contextmanager
    def assertTimerPreserved(self, client: RTCSctpTransport) -> Generator[None]:
        previous_timer = client._t3_handle
        yield
        self.assertIsNotNone(client._t3_handle)
        self.assertEqual(client._t3_handle, previous_timer)

    @contextlib.contextmanager
    def assertTimerRestarted(self, client: RTCSctpTransport) -> Generator[None]:
        previous_timer = client._t3_handle
        yield
        self.assertIsNotNone(client._t3_handle)
        self.assertNotEqual(client._t3_handle, previous_timer)

    @contextlib.contextmanager
    def assertTimerStopped(self, client: RTCSctpTransport) -> Generator[None]:
        yield
        self.assertIsNone(client._t3_handle)

    @asynctest
    async def test_construct(self) -> None:
        async with dummy_dtls_transport_pair() as (client_transport, _):
            sctpTransport = RTCSctpTransport(client_transport)
            self.assertEqual(sctpTransport.transport, client_transport)
            self.assertEqual(sctpTransport.port, 5000)

    @asynctest
    async def test_construct_invalid_dtls_transport_state(self) -> None:
        dtlsTransport = ClosedDtlsTransport()
        with self.assertRaises(InvalidStateError):
            RTCSctpTransport(dtlsTransport)  # type: ignore

    @asynctest
    async def test_connect_broken_transport(self) -> None:
        """
        Transport with 100% loss never connects.
        """
        loss_pattern = [True]

        async with client_and_server() as (client, server):
            client._rto = 0.1
            set_loss_pattern(client.transport.transport, loss_pattern)

            server._rto = 0.1
            set_loss_pattern(server.transport.transport, loss_pattern)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.CLOSED)
            self.assertEqual(client.state, "closed")
            self.assertEqual(server._association_state, AssociationState.CLOSED)
            self.assertEqual(server.state, "closed")

    @asynctest
    async def test_connect_one_side_initiates(self) -> None:
        for initiator in ["client", "server"]:
            async with client_and_server() as (client, server):
                if initiator == "client":
                    server._init = noop_init  # type: ignore
                else:
                    client._init = noop_init  # type: ignore

                await server.start(client.getCapabilities(), client.port)
                await client.start(server.getCapabilities(), server.port)

                await wait_for_outcome(client, server)
                self.assertEqual(
                    client._association_state, AssociationState.ESTABLISHED
                )
                self.assertEqual(
                    server._association_state, AssociationState.ESTABLISHED
                )
                self.assertEqual(client._remote_rwnd, server._advertised_rwnd)
                self.assertEqual(server._remote_rwnd, client._advertised_rwnd)

    @asynctest
    async def test_connect_peer_ignores_init(self) -> None:
        async with client_and_server() as (client, server):
            real_receive_chunk = client._receive_chunk

            async def mock_receive_chunk(chunk: Chunk) -> None:
                if not isinstance(chunk, InitChunk):
                    await real_receive_chunk(chunk)

            client._receive_chunk = mock_receive_chunk  # type: ignore

            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertIsNone(server._t1_handle)

    @asynctest
    async def test_connect_lossy_transport(self) -> None:
        """
        Transport with 25% loss eventually connects.
        """
        loss_pattern = [True, False, False, False]

        async with client_and_server() as (client, server):
            client._rto = 0.1
            set_loss_pattern(client.transport.transport, loss_pattern)

            server._rto = 0.1
            set_loss_pattern(server.transport.transport, loss_pattern)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client.state, "connected")
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server.state, "connected")

            # transmit data
            server_queue: asyncio.Queue[tuple[int, int, bytes]] = asyncio.Queue()

            async def mock_receive(stream_id: int, pp_id: int, data: bytes) -> None:
                await server_queue.put((stream_id, pp_id, data))

            server._receive = mock_receive  # type: ignore

            for i in range(20):
                message = (123, i, b"ping")
                await client._send(*message)
                received = await server_queue.get()
                self.assertEqual(received, message)

    @asynctest
    async def test_connect_client_limits_streams(self) -> None:
        async with client_and_server() as (client, server):
            client._inbound_streams_max = 2048
            client._outbound_streams_count = 256
            self.assertEqual(client.maxChannels, None)
            self.assertEqual(server.maxChannels, None)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client.maxChannels, 256)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 2048)
            self.assertEqual(client._outbound_streams_count, 256)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server.maxChannels, 256)
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 256)
            self.assertEqual(server._outbound_streams_count, 2048)
            self.assertEqual(server._remote_extensions, [192, 130])

            # client requests additional outbound streams
            param = StreamAddOutgoingParam(
                request_sequence=client._reconfig_request_seq, new_streams=16
            )
            await client._send_reconfig_param(param)

            await asyncio.sleep(0.1)

            self.assertEqual(server.maxChannels, 272)
            self.assertEqual(server._inbound_streams_count, 272)
            self.assertEqual(server._outbound_streams_count, 2048)

    @asynctest
    async def test_connect_server_limits_streams(self) -> None:
        async with client_and_server() as (client, server):
            server._inbound_streams_max = 2048
            server._outbound_streams_count = 256

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client.maxChannels, 256)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 256)
            self.assertEqual(client._outbound_streams_count, 2048)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server.maxChannels, 256)
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 2048)
            self.assertEqual(server._outbound_streams_count, 256)
            self.assertEqual(server._remote_extensions, [192, 130])

            await asyncio.sleep(0.1)

    @asynctest
    async def test_connect_then_server_stops(self) -> None:
        async with client_and_server() as (client, server):
            client_states = track_states(client)
            server_states = track_states(server)
            self.assertEqual(client.state, "connecting")
            self.assertEqual(server.state, "connecting")

            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)
            self.assertEqual(client.state, "connected")

            # The server aborts the association, which closes the client.
            await server.stop()
            await asyncio.sleep(0.1)
            self.assertEqual(client.state, "closed")
            self.assertEqual(client_states, ["connected", "closed"])
            self.assertEqual(server.state, "closed")
            self.assertEqual(server_states, ["connected", "closed"])

    @asynctest
    async def test_connect_then_server_stops_with_data_channel(self) -> None:
        async with client_and_server() as (client, server):
            events = []
            channel = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))

            @channel.on("close")
            def on_close() -> None:
                events.append("close")

            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)
            self.assertEqual(channel.readyState, "open")

            @client.on("statechange")
            def on_statechange() -> None:
                events.append(client.state)

            # The transport closes before its data channels.
            await server.stop()
            await asyncio.sleep(0.1)
            self.assertEqual(events, ["closed", "close"])

    @asynctest
    async def test_connect_then_client_creates_data_channel(self) -> None:
        async with client_and_server() as (client, server):
            self.assertFalse(client.is_server)
            self.assertEqual(client.maxChannels, None)
            self.assertTrue(server.is_server)
            self.assertEqual(server.maxChannels, None)

            client_channels = track_channels(client)
            server_channels = track_channels(server)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client.maxChannels, 65535)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 65535)
            self.assertEqual(client._outbound_streams_count, 65535)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server.maxChannels, 65535)
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 65535)
            self.assertEqual(server._outbound_streams_count, 65535)
            self.assertEqual(server._remote_extensions, [192, 130])

            # create data channel
            channel = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))
            self.assertEqual(channel.id, None)
            self.assertEqual(channel.label, "chat")

            await asyncio.sleep(0.1)
            self.assertEqual(channel.id, 0)
            self.assertEqual(channel.label, "chat")
            self.assertEqual(len(client_channels), 0)
            self.assertEqual(len(server_channels), 1)
            self.assertEqual(server_channels[0].id, 0)
            self.assertEqual(server_channels[0].label, "chat")

    @asynctest
    async def test_connect_then_client_creates_data_channel_with_non_ascii_label(
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            server_channels = track_channels(server)

            # Connect the client and the server.
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            # Open a data channel whose label and protocol are not ASCII.
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="café", protocol="😀")
            )
            await asyncio.sleep(0.1)
            self.assertEqual(channel.readyState, "open")
            self.assertEqual(len(server_channels), 1)
            self.assertEqual(server_channels[0].label, "café")
            self.assertEqual(server_channels[0].protocol, "😀")

    @asynctest
    async def test_connect_then_receive_message_and_close(self) -> None:
        async with client_and_server() as (client, server):
            server_channels = track_channels(server)

            # Connect the client and the server.
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            # Open a data channel.
            channel = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))
            await asyncio.sleep(0.1)
            self.assertEqual(channel.readyState, "open")
            self.assertEqual(len(server_channels), 1)

            # Open a new data channel as soon as the first one closes.
            new_channels: list[RTCDataChannel] = []
            new_received: list[bytes] = []

            @channel.on("close")
            def on_close() -> None:
                new_channel = RTCDataChannel(
                    client, RTCDataChannelParameters(label="chat")
                )
                new_channel.on("message", new_received.append)
                new_channels.append(new_channel)

            # The server sends a message larger than the congestion window, and
            # the client closes the channel.
            server_channels[0].send(b"M" * (16 * USERDATA_MAX_LENGTH))
            channel.close()

            # The new data channel reuses the stream identifier, but not the stream.
            for i in range(50):
                if new_channels and new_channels[0].readyState == "open":
                    break
                await asyncio.sleep(0.1)
            self.assertEqual(channel.readyState, "closed")
            self.assertEqual(server_channels[0].readyState, "closed")
            self.assertEqual(len(new_channels), 1)
            self.assertEqual(new_channels[0].id, channel.id)
            self.assertEqual(new_channels[0].readyState, "open")
            self.assertEqual(new_received, [])
            self.assertEqual(len(server_channels), 2)
            self.assertEqual(server_channels[1].readyState, "open")

    @asynctest
    async def test_connect_then_receive_message_with_handler_error(self) -> None:
        async with client_and_server() as (client, server):
            server_channels = track_channels(server)
            error = Exception("some error")
            exceptions = track_exceptions()

            # Connect.
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            # Open a data channel.
            channel = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))
            await asyncio.sleep(0.1)
            self.assertEqual(len(server_channels), 1)

            @server_channels[0].on("message")
            def on_message(message: str) -> None:
                raise error

            # The error is reported for each message, the connection stays up.
            channel.send("one")
            channel.send("two")
            await asyncio.sleep(0.1)
            self.assertEqual(
                exceptions,
                [('Exception in RTCDataChannel "message" event handler', error)] * 2,
            )
            self.assertEqual(server.state, "connected")
            self.assertEqual(server.transport.state, "connected")

    @asynctest
    async def test_connect_then_send_message_and_close(self) -> None:
        async with client_and_server() as (client, server):
            server_channels = track_channels(server)

            # Connect the client and the server.
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            # Open a data channel.
            channel = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))
            await asyncio.sleep(0.1)
            self.assertEqual(channel.readyState, "open")
            self.assertEqual(len(server_channels), 1)

            received: list[bytes] = []
            server_channels[0].on("message", received.append)

            # Send a message larger than the congestion window, then close.
            message = b"M" * (4 * USERDATA_MAX_LENGTH)
            channel.send(message)
            channel.close()

            # The message is received before the channel closes.
            for i in range(50):
                if (
                    channel.readyState == "closed"
                    and server_channels[0].readyState == "closed"
                ):
                    break
                await asyncio.sleep(0.1)
            self.assertEqual(channel.readyState, "closed")
            self.assertEqual(server_channels[0].readyState, "closed")
            self.assertEqual(received, [message])

    @asynctest
    async def test_connect_then_send_message_too_large(self) -> None:
        async with client_and_server() as (client, server):
            # connect, the server only accepts messages of up to 1000 bytes
            await server.start(client.getCapabilities(), client.port)
            await client.start(RTCSctpCapabilities(maxMessageSize=1000), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)

            # create data channel
            channel = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))
            await asyncio.sleep(0.1)
            self.assertEqual(channel.readyState, "open")

            # a message which fits is accepted
            channel.send(b"M" * 1000)

            # a larger message is rejected and is not buffered
            buffered_amount = channel.bufferedAmount
            with self.assertRaises(ValueError) as cm:
                channel.send(b"M" * 1001)
            self.assertEqual(
                str(cm.exception),
                "Cannot send message of 1001 bytes, the remote party only supports "
                "messages up to 1000 bytes",
            )
            self.assertEqual(channel.bufferedAmount, buffered_amount)

    @asynctest
    async def test_connect_then_send_message_unlimited(self) -> None:
        async with client_and_server() as (client, server):
            # connect, the server accepts messages of any size
            await server.start(client.getCapabilities(), client.port)
            await client.start(RTCSctpCapabilities(maxMessageSize=0), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)

            # create data channel
            channel = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))
            await asyncio.sleep(0.1)
            self.assertEqual(channel.readyState, "open")

            # a large message is accepted
            channel.send(b"M" * (2 * LOCAL_MAX_MESSAGE_SIZE))

    @asynctest
    async def test_connect_without_remote_capabilities(self) -> None:
        async with client_and_server() as (client, server):
            # connect, the server did not advertise a maximum message size
            await server.start(client.getCapabilities(), client.port)
            await client.start(None, server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(
                client._remote_max_message_size, REMOTE_DEFAULT_MAX_MESSAGE_SIZE
            )

    @asynctest
    async def test_connect_then_client_creates_data_channel_with_custom_id(
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            client_channels = track_channels(client)
            server_channels = track_channels(server)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 65535)
            self.assertEqual(client._outbound_streams_count, 65535)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 65535)
            self.assertEqual(server._outbound_streams_count, 65535)
            self.assertEqual(server._remote_extensions, [192, 130])

            # create data channel
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", id=100)
            )
            self.assertEqual(channel.id, 100)
            self.assertEqual(channel.label, "chat")

            # create second data channel
            channel2 = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", id=101)
            )
            self.assertEqual(channel2.id, 101)
            self.assertEqual(channel2.label, "chat")

            await asyncio.sleep(0.1)
            self.assertEqual(channel.id, 100)
            self.assertEqual(channel.label, "chat")
            self.assertEqual(channel2.id, 101)
            self.assertEqual(channel2.label, "chat")
            self.assertEqual(len(client_channels), 0)
            self.assertEqual(len(server_channels), 2)
            self.assertEqual(server_channels[0].id, 100)
            self.assertEqual(server_channels[0].label, "chat")
            self.assertEqual(server_channels[1].id, 101)
            self.assertEqual(server_channels[1].label, "chat")

    @asynctest
    async def test_connect_then_client_creates_data_channel_with_custom_id_and_then_normal(  # noqa: E501
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            client_channels = track_channels(client)
            server_channels = track_channels(server)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 65535)
            self.assertEqual(client._outbound_streams_count, 65535)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 65535)
            self.assertEqual(server._outbound_streams_count, 65535)
            self.assertEqual(server._remote_extensions, [192, 130])

            # create data channel
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", id=1)
            )
            self.assertEqual(channel.id, 1)
            self.assertEqual(channel.label, "chat")

            # create second data channel
            channel2 = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))
            self.assertEqual(channel2.id, None)
            self.assertEqual(channel2.label, "chat")

            await asyncio.sleep(0.1)
            self.assertEqual(channel.id, 1)
            self.assertEqual(channel.label, "chat")
            self.assertEqual(channel2.id, 0)
            self.assertEqual(channel2.label, "chat")
            self.assertEqual(len(client_channels), 0)
            self.assertEqual(len(server_channels), 2)
            self.assertEqual(server_channels[0].id, 1)
            self.assertEqual(server_channels[0].label, "chat")
            self.assertEqual(server_channels[1].id, 0)
            self.assertEqual(server_channels[1].label, "chat")

    @asynctest
    async def test_connect_then_client_creates_second_data_channel_with_custom_already_used_id(  # noqa: E501
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            client_channels = track_channels(client)
            server_channels = track_channels(server)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 65535)
            self.assertEqual(client._outbound_streams_count, 65535)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 65535)
            self.assertEqual(server._outbound_streams_count, 65535)
            self.assertEqual(server._remote_extensions, [192, 130])

            # create data channel
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", id=100)
            )
            self.assertEqual(channel.id, 100)
            self.assertEqual(channel.label, "chat")

            # create second data channel with the same id
            self.assertRaises(
                ValueError,
                lambda: RTCDataChannel(
                    client, RTCDataChannelParameters(label="chat", id=100)
                ),
            )

            await asyncio.sleep(0.1)
            self.assertEqual(channel.id, 100)
            self.assertEqual(channel.label, "chat")
            self.assertEqual(len(client_channels), 0)
            self.assertEqual(len(server_channels), 1)
            self.assertEqual(server_channels[0].id, 100)
            self.assertEqual(server_channels[0].label, "chat")

    @asynctest
    async def test_connect_then_client_creates_negotiated_data_channel_without_id(
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 65535)
            self.assertEqual(client._outbound_streams_count, 65535)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 65535)
            self.assertEqual(server._outbound_streams_count, 65535)
            self.assertEqual(server._remote_extensions, [192, 130])

            # create data channel
            self.assertRaises(
                ValueError,
                lambda: RTCDataChannel(
                    client, RTCDataChannelParameters(label="chat", negotiated=True)
                ),
            )

            await asyncio.sleep(0.1)

    @asynctest
    async def test_connect_then_client_and_server_creates_negotiated_data_channel(
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            client_channels = track_channels(client)
            server_channels = track_channels(server)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 65535)
            self.assertEqual(client._outbound_streams_count, 65535)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 65535)
            self.assertEqual(server._outbound_streams_count, 65535)
            self.assertEqual(server._remote_extensions, [192, 130])

            # create data channel for client
            channel_client = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=100)
            )
            self.assertEqual(channel_client.id, 100)
            self.assertEqual(channel_client.label, "chat")

            # create data channel for server
            channel_server = RTCDataChannel(
                server, RTCDataChannelParameters(label="chat", negotiated=True, id=100)
            )
            self.assertEqual(channel_server.id, 100)
            self.assertEqual(channel_server.label, "chat")

            await asyncio.sleep(0.1)
            self.assertEqual(channel_client.id, 100)
            self.assertEqual(channel_client.label, "chat")
            self.assertEqual(channel_server.id, 100)
            self.assertEqual(channel_server.label, "chat")
            # both arrays should be 0 as they track data channels created by event
            #   which is not the case in out-of-band
            self.assertEqual(len(client_channels), 0)
            self.assertEqual(len(server_channels), 0)

    @asynctest
    async def test_connect_then_client_creates_negotiated_data_channel_with_used_id(
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            client_channels = track_channels(client)
            server_channels = track_channels(server)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 65535)
            self.assertEqual(client._outbound_streams_count, 65535)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 65535)
            self.assertEqual(server._outbound_streams_count, 65535)
            self.assertEqual(server._remote_extensions, [192, 130])

            # create data channel for client
            channel_client = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=100)
            )
            self.assertEqual(channel_client.id, 100)
            self.assertEqual(channel_client.label, "chat")

            self.assertRaises(
                ValueError,
                lambda: RTCDataChannel(
                    client,
                    RTCDataChannelParameters(label="chat", negotiated=True, id=100),
                ),
            )

            await asyncio.sleep(0.1)
            self.assertEqual(channel_client.id, 100)
            self.assertEqual(channel_client.label, "chat")
            # both arrays should be 0 as they track data channels created by event
            #   which is not the case in out-of-band
            self.assertEqual(len(client_channels), 0)
            self.assertEqual(len(server_channels), 0)

    @asynctest
    async def test_connect_then_client_and_server_creates_negotiated_data_channel_before_transport(  # noqa: E501
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            client_channels = track_channels(client)
            server_channels = track_channels(server)

            self.assertEqual(client._association_state, AssociationState.CLOSED)
            self.assertEqual(server._association_state, AssociationState.CLOSED)

            # create data channel for client
            channel_client = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=100)
            )
            self.assertEqual(channel_client.id, 100)
            self.assertEqual(channel_client.label, "chat")
            self.assertEqual(channel_client.readyState, "connecting")

            # create data channel for server
            channel_server = RTCDataChannel(
                server, RTCDataChannelParameters(label="chat", negotiated=True, id=100)
            )
            self.assertEqual(channel_server.id, 100)
            self.assertEqual(channel_server.label, "chat")
            self.assertEqual(channel_server.readyState, "connecting")

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._inbound_streams_count, 65535)
            self.assertEqual(client._outbound_streams_count, 65535)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._inbound_streams_count, 65535)
            self.assertEqual(server._outbound_streams_count, 65535)
            self.assertEqual(server._remote_extensions, [192, 130])

            self.assertEqual(channel_client.readyState, "open")
            self.assertEqual(channel_server.readyState, "open")

            await asyncio.sleep(0.1)
            self.assertEqual(channel_client.id, 100)
            self.assertEqual(channel_client.label, "chat")
            self.assertEqual(channel_server.id, 100)
            self.assertEqual(channel_server.label, "chat")
            # both arrays should be 0 as they track data channels created by event
            #   which is not the case in out-of-band
            self.assertEqual(len(client_channels), 0)
            self.assertEqual(len(server_channels), 0)

    @asynctest
    async def test_connect_then_client_closes_negotiated_data_channel_in_open_handler(
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            events = []

            # Create two data channels, opening the first one closes the second one.
            channel1 = RTCDataChannel(
                client, RTCDataChannelParameters(label="one", negotiated=True, id=100)
            )
            channel2 = RTCDataChannel(
                client, RTCDataChannelParameters(label="two", negotiated=True, id=102)
            )
            RTCDataChannel(
                server, RTCDataChannelParameters(label="two", negotiated=True, id=102)
            )
            channel1.on("open", channel2.close)
            channel2.on("close", lambda: events.append("close"))
            channel2.on("open", lambda: events.append("open"))

            # Connect.
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            # The second data channel is closed without having been opened.
            await asyncio.sleep(0.1)
            self.assertEqual(channel1.readyState, "open")
            self.assertEqual(channel2.readyState, "closed")
            self.assertEqual(events, ["close"])

    @asynctest
    async def test_connect_then_client_creates_data_channel_and_closes_it(
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            server_channels = track_channels(server)

            # Connect the client and the server.
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            # Open a data channel.
            other = RTCDataChannel(client, RTCDataChannelParameters(label="other"))
            await asyncio.sleep(0.1)
            self.assertEqual(other.readyState, "open")
            self.assertEqual(len(server_channels), 1)

            received: list[bytes] = []
            server_channels[0].on("message", received.append)

            # A new data channel has no stream identifier until the next flush,
            # so it closes at once. Messages queued for other channels are kept.
            other.send(b"ping")
            channel = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))
            channel.close()
            self.assertIsNone(channel.id)
            self.assertEqual(channel.readyState, "closed")

            # The peer never learns about the data channel.
            other.send(b"pong")
            for i in range(50):
                if len(received) == 2:
                    break
                await asyncio.sleep(0.1)
            self.assertEqual(received, [b"ping", b"pong"])
            self.assertEqual(len(server_channels), 1)
            self.assertEqual(channel.readyState, "closed")

    @asynctest
    async def test_connect_then_client_creates_data_channel_and_closes_it_before_ack(
        self,
    ) -> None:
        async with client_and_server() as (client, server):
            server_channels = track_channels(server)

            # Connect the client and the server.
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            # Open a data channel, then close it before the server acknowledges it.
            channel = RTCDataChannel(client, RTCDataChannelParameters(label="chat"))
            events: list[str] = []
            channel.on("open", lambda: events.append("open"))
            channel.on("close", lambda: events.append("close"))
            await asyncio.sleep(0)
            self.assertIsNotNone(channel.id)
            self.assertEqual(channel.readyState, "connecting")
            channel.close()

            # The acknowledgement does not open the data channel again.
            for i in range(50):
                if (
                    channel.readyState == "closed"
                    and server_channels
                    and server_channels[0].readyState == "closed"
                ):
                    break
                await asyncio.sleep(0.1)
            self.assertEqual(events, ["close"])
            self.assertEqual(channel.readyState, "closed")
            self.assertEqual(server_channels[0].readyState, "closed")

    @asynctest
    async def test_connect_then_client_stops_after_ice(self) -> None:
        async with client_and_server() as (client, server):
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            # The DTLS transport has not noticed that ICE is closed yet, so
            # sending the ABORT fails.
            await client.transport.transport.stop()
            self.assertEqual(client.transport.state, "connected")
            self.assertEqual(client.state, "connected")
            await client.stop()
            self.assertEqual(client.state, "closed")

    @asynctest
    async def test_connect_then_server_closes_dtls(self) -> None:
        async with client_and_server() as (client, server):
            # Create a data channel on both sides.
            parameters = RTCDataChannelParameters(label="chat", negotiated=True, id=100)
            channel_client = RTCDataChannel(client, parameters)
            channel_server = RTCDataChannel(server, parameters)
            events = []
            channel_client.on("close", lambda: events.append("client close"))
            channel_server.on("close", lambda: events.append("server close"))

            # Connect.
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)
            self.assertEqual(channel_client.readyState, "open")
            self.assertEqual(channel_server.readyState, "open")

            # Only the DTLS transport is stopped, so no ABORT is sent.
            await server.transport.stop()
            await asyncio.sleep(0.1)
            self.assertEqual(client.state, "closed")
            self.assertEqual(server.state, "closed")
            self.assertEqual(channel_client.readyState, "closed")
            self.assertEqual(channel_server.readyState, "closed")
            self.assertEqual(sorted(events), ["client close", "server close"])

            # Sending is refused.
            with self.assertRaises(InvalidStateError):
                channel_client.send("hello")

    @asynctest
    async def test_connect_interrupted_closes_data_channels(self) -> None:
        async with client_and_server() as (client, server):
            # Create data channels with and without a stream identifier.
            channels = [
                RTCDataChannel(client, RTCDataChannelParameters(label="one", id=100)),
                RTCDataChannel(client, RTCDataChannelParameters(label="two")),
                RTCDataChannel(client, RTCDataChannelParameters(label="three")),
            ]
            events = []
            for channel in channels:
                channel.on("close", lambda label=channel.label: events.append(label))

            # The server does not start, so the association is not established.
            await client.start(server.getCapabilities(), server.port)
            await asyncio.sleep(0.1)
            self.assertEqual(client.state, "connecting")
            for channel in channels:
                self.assertEqual(channel.readyState, "connecting")

            await client.stop()
            self.assertEqual(client.state, "closed")
            for channel in channels:
                self.assertEqual(channel.readyState, "closed")
            self.assertEqual(events, ["one", "two", "three"])

    @asynctest
    async def test_connect_then_close_handler_closes_data_channel(self) -> None:
        async with client_and_server() as (client, server):
            channel1 = RTCDataChannel(
                client, RTCDataChannelParameters(label="one", negotiated=True, id=100)
            )
            channel2 = RTCDataChannel(
                client, RTCDataChannelParameters(label="two", negotiated=True, id=102)
            )
            events = []
            channel1.on("close", channel2.close)
            channel1.on("close", lambda: events.append("one"))
            channel2.on("close", lambda: events.append("two"))

            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            await client.stop()
            self.assertEqual(channel1.readyState, "closed")
            self.assertEqual(channel2.readyState, "closed")
            self.assertEqual(sorted(events), ["one", "two"])

    @asynctest
    async def test_connect_then_close_handler_creates_data_channel(self) -> None:
        for parameters in [
            RTCDataChannelParameters(label="chat"),
            RTCDataChannelParameters(label="chat", negotiated=True, id=100),
        ]:
            with self.subTest(parameters=parameters):
                async with client_and_server() as (client, server):
                    channels: list[RTCDataChannel] = []

                    def create_channel() -> None:
                        # Guard against closing the new data channels endlessly.
                        self.assertLess(len(channels), 10)
                        channel = RTCDataChannel(client, parameters)
                        channel.on("close", create_channel)
                        channels.append(channel)

                    create_channel()
                    await server.start(client.getCapabilities(), client.port)
                    await client.start(server.getCapabilities(), server.port)
                    await wait_for_outcome(client, server)

                    # The server aborts the association, a new data channel is created.
                    await server.stop()
                    await asyncio.sleep(0.1)
                    self.assertEqual(client.state, "closed")
                    self.assertEqual(len(channels), 2)
                    self.assertEqual(channels[0].readyState, "closed")

                    # The new data channel is closed when the transport is stopped.
                    await client.stop()
                    self.assertEqual(channels[1].readyState, "closed")

    @asynctest
    async def test_connect_then_server_creates_data_channel(self) -> None:
        async with client_and_server() as (client, server):
            client_channels = track_channels(client)
            server_channels = track_channels(server)

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._remote_extensions, [192, 130])
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._remote_extensions, [192, 130])

            # create data channel
            channel = RTCDataChannel(server, RTCDataChannelParameters(label="chat"))
            self.assertEqual(channel.id, None)
            self.assertEqual(channel.label, "chat")

            await asyncio.sleep(0.1)
            self.assertEqual(len(client_channels), 1)
            self.assertEqual(client_channels[0].id, 1)
            self.assertEqual(client_channels[0].label, "chat")
            self.assertEqual(len(server_channels), 0)

    @patch("aiortc.rtcsctptransport.logger.isEnabledFor")
    @asynctest
    async def test_connect_with_logging(self, mock_is_enabled_for: MagicMock) -> None:
        mock_is_enabled_for.return_value = True

        async with client_and_server() as (client, server):
            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)

    @asynctest
    async def test_connect_with_partial_reliability(self) -> None:
        async with client_and_server() as (client, server):
            client._local_partial_reliability = True
            server._local_partial_reliability = False

            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(client._remote_extensions, [130])
            self.assertEqual(client._remote_partial_reliability, False)
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._remote_extensions, [192, 130])
            self.assertEqual(server._remote_partial_reliability, True)

    @asynctest
    async def test_abrupt_disconnect(self) -> None:
        """
        Abrupt disconnect causes sending ABORT chunk to fail.
        """
        async with client_and_server() as (client, server):
            # connect
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await wait_for_outcome(client, server)
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(server._association_state, AssociationState.ESTABLISHED)

            # break connection
            await client.transport.stop()
            await server.transport.stop()
            await asyncio.sleep(0)  # FIXME

    @asynctest
    async def test_garbage(self) -> None:
        async with client_and_server() as (_, server):
            await server.start(RTCSctpCapabilities(maxMessageSize=65536), 5000)
            await server._handle_data(b"garbage")

            # check outcome
            await asyncio.sleep(0.1)
            self.assertEqual(server._association_state, AssociationState.COOKIE_WAIT)

    @asynctest
    async def test_bad_init_bundled(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._association_state = AssociationState.CLOSED
            client._send_chunk = capture_send_chunk  # type: ignore
            init = InitChunk()
            init.initiate_tag = 1

            # An INIT bundled with another chunk is discarded.
            header = pack("!HHL", 5000, 5000, 0)
            data = bytes(init) + bytes(ShutdownAckChunk())
            checksum = crc32c(header + b"\x00\x00\x00\x00" + data)
            await client._handle_data(header + pack("<L", checksum) + data)
            self.assertEqual(sent, [])

            # The same INIT on its own is answered.
            await client._handle_data(serialize_packet(5000, 5000, 0, init))
            self.assertEqual(len(sent), 1)
            self.assertIsInstance(sent[0], InitAckChunk)

    @asynctest
    async def test_bad_verification_tag(self) -> None:
        # verification tag is 12345 instead of 0
        data = load("sctp_init_bad_verification.bin")

        async with client_and_server() as (_, server):
            await server.start(RTCSctpCapabilities(maxMessageSize=65536), 5000)
            await server._handle_data(data)

            # check outcome
            await asyncio.sleep(0.1)
            self.assertEqual(server._association_state, AssociationState.COOKIE_WAIT)

    @asynctest
    async def test_bad_cookie(self) -> None:
        async with client_and_server() as (client, server):
            # corrupt cookie
            real_send_chunk = client._send_chunk

            async def mock_send_chunk(chunk: Chunk) -> None:
                if isinstance(chunk, CookieEchoChunk):
                    chunk.body = b"garbage"
                return await real_send_chunk(chunk)

            client._send_chunk = mock_send_chunk  # type: ignore
            server._init = noop_init  # type: ignore

            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await asyncio.sleep(0.1)
            self.assertEqual(client._association_state, AssociationState.COOKIE_ECHOED)
            self.assertEqual(server._association_state, AssociationState.CLOSED)

    @asynctest
    async def test_closed_not_restarted(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client.transport._register_data_receiver(client)
            client._set_association_state(AssociationState.ESTABLISHED)
            echo = CookieEchoChunk()
            echo.body = dict(client._build_init_ack(1).params)[SCTP_STATE_COOKIE]

            # A COOKIE ECHO bundled after an ABORT is discarded.
            header = pack("!HHL", 5000, 5000, client._local_verification_tag)
            data = bytes(AbortChunk()) + bytes(echo)
            checksum = crc32c(header + b"\x00\x00\x00\x00" + data)
            await client._handle_data(header + pack("<L", checksum) + data)
            self.assertEqual(client._association_state, AssociationState.CLOSED)
            self.assertEqual(sent, [])

            # Later packets are no longer delivered.
            self.assertIsNone(client.transport._data_receiver)

    @asynctest
    async def test_closed_no_sack(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            # The FORWARD TSN needs a SACK, but the ABORT closes the association.
            forward_tsn = ForwardTsnChunk()
            forward_tsn.cumulative_tsn = 1
            header = pack("!HHL", 5000, 5000, client._local_verification_tag)
            data = bytes(forward_tsn) + bytes(AbortChunk())
            checksum = crc32c(header + b"\x00\x00\x00\x00" + data)
            await client._handle_data(header + pack("<L", checksum) + data)
            self.assertEqual(client._last_received_tsn, 1)
            self.assertEqual(client._association_state, AssociationState.CLOSED)
            self.assertEqual(sent, [])

    @asynctest
    async def test_get_timestamp(self) -> None:
        async with client_standalone() as client:
            # The timestamp reaches the peer, so it cannot be the monotonic clock.
            with patch("time.time", return_value=1234.5):
                self.assertEqual(client._get_timestamp(), 1234)

    @asynctest
    async def test_maybe_abandon(self) -> None:
        async with client_standalone() as client:
            client._local_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore

            # send 3 chunks
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 3)
            self.assertEqual(outstanding_tsns(client), [0, 1, 2])
            self.assertEqual(queued_tsns(client), [])
            for chunk in client._outbound_queue:
                self.assertEqual(chunk._abandoned, False)

            # try abandon middle chunk
            client._maybe_abandon(client._sent_queue[1])
            for chunk in client._outbound_queue:
                self.assertEqual(chunk._abandoned, False)

    @asynctest
    async def test_maybe_abandon_max_packet_lifetime(self) -> None:
        async with client_and_server() as (client, server):
            # Connect the client and the server.
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)
            await wait_for_outcome(client, server)

            # Open a data channel whose messages live for 100 ms.
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", maxPacketLifeTime=100)
            )
            await asyncio.sleep(0.1)
            self.assertEqual(channel.readyState, "open")

            client._send_chunk = noop_send_chunk  # type: ignore
            with patch("aiortc.rtcsctptransport.time") as mock_time:
                # Send a message.
                mock_time.monotonic.return_value = 1000.0
                channel.send(b"ping")
                await client._data_channel_flush()
                chunk = client._sent_queue[0]

                # The message is kept during its lifetime.
                mock_time.monotonic.return_value = 1000.05
                self.assertEqual(client._maybe_abandon(chunk), False)
                self.assertEqual(chunk._abandoned, False)

                # The message is abandoned once its lifetime is over.
                mock_time.monotonic.return_value = 1000.2
                self.assertEqual(client._maybe_abandon(chunk), True)
                self.assertEqual(chunk._abandoned, True)

    @asynctest
    async def test_maybe_abandon_max_packet_lifetime_zero(self) -> None:
        async with client_standalone() as client:
            client._association_state = AssociationState.ESTABLISHED
            client._send_chunk = noop_send_chunk  # type: ignore

            channel = RTCDataChannel(
                client,
                RTCDataChannelParameters(
                    label="chat", maxPacketLifeTime=0, negotiated=True, id=100
                ),
            )
            self.assertEqual(channel.readyState, "open")

            with patch("aiortc.rtcsctptransport.time") as mock_time:
                # Send a message.
                mock_time.monotonic.return_value = 1000.0
                channel.send(b"ping")
                await client._data_channel_flush()
                chunk = client._sent_queue[0]

                # The message expires as soon as any time has passed.
                mock_time.monotonic.return_value = 1000.001
                self.assertEqual(client._maybe_abandon(chunk), True)
                self.assertEqual(chunk._abandoned, True)

    @asynctest
    async def test_maybe_abandon_max_retransmits(self) -> None:
        async with client_standalone() as client:
            client._local_tsn = 1
            client._last_sacked_tsn = 0
            client._advanced_peer_ack_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore

            # send 3 chunks
            await client._send(
                123, 456, b"M" * USERDATA_MAX_LENGTH * 3, max_retransmits=0
            )
            self.assertEqual(outstanding_tsns(client), [1, 2, 3])
            self.assertEqual(queued_tsns(client), [])
            self.assertEqual(client._local_tsn, 4)
            self.assertEqual(client._advanced_peer_ack_tsn, 0)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            for chunk in client._outbound_queue:
                self.assertEqual(chunk._abandoned, False)

            # try abandon middle chunk
            client._maybe_abandon(client._sent_queue[1])
            self.assertEqual(client._flight_size, 0)
            for chunk in client._outbound_queue:
                self.assertEqual(chunk._abandoned, True)

            # try abandon middle chunk (again)
            client._maybe_abandon(client._sent_queue[1])
            for chunk in client._outbound_queue:
                self.assertEqual(chunk._abandoned, True)

            # update advanced peer ack point
            client._update_advanced_peer_ack_point()
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])
            self.assertEqual(client._advanced_peer_ack_tsn, 3)

            # check forward TSN
            self.assertIsNotNone(client._forward_tsn_chunk)
            self.assertEqual(client._forward_tsn_chunk.cumulative_tsn, 3)
            self.assertEqual(client._forward_tsn_chunk.streams, [(123, 0)])

            # transmit
            client._t3_cancel()
            await client._transmit()
            self.assertIsNone(client._forward_tsn_chunk)
            self.assertIsNotNone(client._t3_handle)

    @asynctest
    async def test_stale_cookie(self) -> None:
        mock_timestamp_values = [0, 61]

        def mock_timestamp() -> int:
            return mock_timestamp_values.pop(0)

        async with client_and_server() as (client, server):
            server._get_timestamp = mock_timestamp  # type: ignore
            server._init = noop_init  # type: ignore
            await server.start(client.getCapabilities(), client.port)
            await client.start(server.getCapabilities(), server.port)

            # check outcome
            await asyncio.sleep(0.1)
            self.assertEqual(client._association_state, AssociationState.CLOSED)
            self.assertEqual(server._association_state, AssociationState.CLOSED)

    @asynctest
    async def test_receive_data(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            # receive chunk
            chunk = DataChunk(flags=(SCTP_DATA_FIRST_FRAG | SCTP_DATA_LAST_FRAG))
            chunk.user_data = b"foo"
            chunk.tsn = 1
            await client._receive_chunk(chunk)

            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [])
            self.assertEqual(client._sack_ranges, [])
            self.assertEqual(client._last_received_tsn, 1)
            client._sack_needed = False

            # receive chunk again
            await client._receive_chunk(chunk)
            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [1])
            self.assertEqual(client._sack_ranges, [])
            self.assertEqual(client._last_received_tsn, 1)

            # The duplicate is still reported after receiving the next chunk.
            chunk.tsn = 2
            await client._receive_chunk(chunk)
            self.assertEqual(client._sack_duplicates, [1])
            self.assertEqual(client._last_received_tsn, 2)

    @asynctest
    async def test_receive_data_far_ahead(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            # The TSN is beyond the 16-bit gap offsets of a SACK.
            chunk = DataChunk(flags=(SCTP_DATA_FIRST_FRAG | SCTP_DATA_LAST_FRAG))
            chunk.tsn = 70000
            chunk.user_data = b"foo"
            await client._handle_data(
                serialize_packet(5000, 5000, client._local_verification_tag, chunk)
            )
            self.assertEqual(client._last_received_tsn, 0)
            sacks = [chunk for chunk in sent if isinstance(chunk, SackChunk)]
            self.assertEqual(len(sacks), 1)
            self.assertEqual(sacks[0].cumulative_tsn, 0)
            self.assertEqual(sacks[0].gaps, [])

    @asynctest
    async def test_receive_data_many_gaps(self) -> None:
        sent: list[bytes] = []

        async def capture_send_data(data: bytes) -> None:
            sent.append(data)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._remote_port = 5000
            client._remote_verification_tag = 1
            client.transport._send_data = capture_send_data  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            # Every other TSN is missing, and the last chunk is a duplicate.
            for tsn in itertools.chain(range(2, 802, 2), [800]):
                chunk = DataChunk(flags=SCTP_DATA_FIRST_FRAG | SCTP_DATA_LAST_FRAG)
                chunk.stream_seq = tsn
                chunk.tsn = tsn
                chunk.user_data = b"x"
                await client._receive_chunk(chunk)
            self.assertEqual(len(client._sack_ranges), 400)
            self.assertEqual(client._sack_duplicates, [800])

            # The SACK reports the first gaps, and fits in a packet.
            await client._send_sack()
            self.assertLessEqual(len(sent[0]), SCTP_MAX_PACKET_LENGTH)
            sack = parse_packet(sent[0])[3][0]
            assert isinstance(sack, SackChunk)
            self.assertEqual(sack.gaps, [(i, i) for i in range(2, 582, 2)])
            self.assertEqual(sack.duplicates, [])

    @asynctest
    async def test_receive_data_out_of_order(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            # build chunks
            chunks = []

            chunk = DataChunk(flags=SCTP_DATA_FIRST_FRAG)
            chunk.user_data = b"foo"
            chunk.tsn = 1
            chunks.append(chunk)

            chunk = DataChunk()
            chunk.user_data = b"bar"
            chunk.tsn = 2
            chunks.append(chunk)

            chunk = DataChunk(flags=SCTP_DATA_LAST_FRAG)
            chunk.user_data = b"baz"
            chunk.tsn = 3
            chunks.append(chunk)

            # receive first chunk
            await client._receive_chunk(chunks[0])
            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [])
            self.assertEqual(client._sack_ranges, [])
            self.assertEqual(client._last_received_tsn, 1)
            client._sack_needed = False

            # receive last chunk
            await client._receive_chunk(chunks[2])
            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [])
            self.assertEqual(client._sack_ranges, [(3, 3)])
            self.assertEqual(client._last_received_tsn, 1)
            client._sack_needed = False

            # receive middle chunk
            await client._receive_chunk(chunks[1])
            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [])
            self.assertEqual(client._sack_ranges, [])
            self.assertEqual(client._last_received_tsn, 3)
            client._sack_needed = False

            # receive last chunk again
            await client._receive_chunk(chunks[2])
            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [3])
            self.assertEqual(client._sack_ranges, [])
            self.assertEqual(client._last_received_tsn, 3)
            client._sack_needed = False

    @asynctest
    async def test_receive_data_before_established(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        data = DataChunk(flags=(SCTP_DATA_FIRST_FRAG | SCTP_DATA_LAST_FRAG))
        data.tsn = 1
        data.user_data = b"foo"
        forward_tsn = ForwardTsnChunk()
        forward_tsn.cumulative_tsn = 1

        for chunk in [data, forward_tsn]:
            with self.subTest(chunk=chunk):
                sent.clear()
                async with client_standalone() as client:
                    client._send_chunk = capture_send_chunk  # type: ignore
                    client._set_association_state(AssociationState.COOKIE_WAIT)

                    # The peer knows the verification tag from the INIT, but no
                    # TSN has been received yet.
                    await client._handle_data(
                        serialize_packet(
                            5000, 5000, client._local_verification_tag, chunk
                        )
                    )
                    self.assertIsNone(client._last_received_tsn)
                    self.assertEqual(sent, [])

    @asynctest
    async def test_receive_data_channel_ack_unknown_stream(self) -> None:
        async with client_standalone() as client:
            # An ACK on a stream without a data channel is ignored.
            await client._data_channel_receive(
                1, WEBRTC_DCEP, pack("!B", DATA_CHANNEL_ACK)
            )
            self.assertEqual(client._data_channels, {})

    @asynctest
    async def test_receive_data_channel_open_invalid(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channels = track_channels(client)

            for data in [
                # The label is longer than the message.
                pack("!BBHLHH", DATA_CHANNEL_OPEN, 0, 0, 0, 5, 0) + b"chat",
                # The protocol is longer than the message.
                pack("!BBHLHH", DATA_CHANNEL_OPEN, 0, 0, 0, 4, 1) + b"chat",
                # The label is not valid UTF-8.
                pack("!BBHLHH", DATA_CHANNEL_OPEN, 0, 0, 0, 1, 0) + b"\xff",
                # The protocol is not valid UTF-8.
                pack("!BBHLHH", DATA_CHANNEL_OPEN, 0, 0, 0, 0, 1) + b"\xff",
            ]:
                with self.subTest(data=data):
                    await client._data_channel_receive(1, WEBRTC_DCEP, data)
                    self.assertEqual(channels, [])
                    self.assertEqual(client._data_channels, {})
                    self.assertEqual(sent, [])

            # A well formed message opens the data channel.
            await client._data_channel_receive(
                1,
                WEBRTC_DCEP,
                pack("!BBHLHH", DATA_CHANNEL_OPEN, 0, 0, 0, 4, 0) + b"chat",
            )
            self.assertEqual([channel.label for channel in channels], ["chat"])
            self.assertEqual(len(sent), 1)

    @asynctest
    async def test_receive_data_channel_open_used_stream(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )
            channels = track_channels(client)

            # The stream is used by a data channel, so the message is ignored.
            await client._data_channel_receive(
                1,
                WEBRTC_DCEP,
                pack("!BBHLHH", DATA_CHANNEL_OPEN, 0, 0, 0, 4, 0) + b"chat",
            )
            self.assertEqual(channels, [])
            self.assertIs(client._data_channels[1], channel)
            self.assertEqual(sent, [])

    @asynctest
    async def test_receive_data_channel_string_invalid_utf8(self) -> None:
        async with client_standalone() as client:
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )
            received: list[str] = []
            channel.on("message", received.append)

            # Invalid UTF-8 is replaced rather than dropping the message.
            await client._data_channel_receive(1, WEBRTC_STRING, b"chat\xff")
            self.assertEqual(received, ["chat\ufffd"])

    @asynctest
    async def test_receive_data_unordered(self) -> None:
        received = []

        async def mock_receive(stream_id: int, pp_id: int, data: bytes) -> None:
            received.append((stream_id, pp_id, data))

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._receive = mock_receive  # type: ignore
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            factory = ChunkFactory()
            chunks = (
                factory.create([b"foo"])
                + factory.create([b"bar"])
                + factory.create([b"baz", b"qux"], ordered=False)
            )

            # The unordered message does not wait for the first ordered one.
            for i in [1, 2, 3]:
                await client._receive_chunk(chunks[i])
            self.assertEqual(received, [(456, 123, b"bazqux")])
            received.clear()

            await client._receive_chunk(chunks[0])
            self.assertEqual(received, [(456, 123, b"foo"), (456, 123, b"bar")])

    @asynctest
    async def test_receive_data_window_full(self) -> None:
        received = []

        async def mock_receive(stream_id: int, pp_id: int, data: bytes) -> None:
            received.append(data)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._receive = mock_receive  # type: ignore
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            # Leave room for a single chunk.
            advertised_rwnd = client._advertised_rwnd = 1

            factory = ChunkFactory()
            chunks = []
            for data in [b"foo", b"bar", b"baz", b"qux"]:
                chunks += factory.create([data])
            await client._receive_chunk(chunks[2])
            self.assertLess(client._advertised_rwnd, 0)

            # Chunks before and after the one we hold are dropped.
            for i in [1, 3]:
                await client._receive_chunk(chunks[i])
            self.assertTrue(client._sack_needed)
            self.assertEqual(client._sack_ranges, [(3, 3)])
            self.assertEqual(client._last_received_tsn, 0)
            self.assertEqual(received, [])

            # The next TSN is accepted.
            await client._receive_chunk(chunks[0])
            self.assertEqual(client._last_received_tsn, 1)
            self.assertEqual(received, [b"foo"])

            # A duplicate is still reported.
            await client._receive_chunk(chunks[0])
            self.assertEqual(client._sack_duplicates, [1])

            # The chunks which were dropped are retransmitted.
            await client._receive_chunk(chunks[1])
            self.assertEqual(client._advertised_rwnd, advertised_rwnd)
            await client._receive_chunk(chunks[3])
            self.assertEqual(received, [b"foo", b"bar", b"baz", b"qux"])
            self.assertEqual(client._advertised_rwnd, advertised_rwnd)

    @asynctest
    async def test_receive_data_window_full_gap(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            # Hold a chunk after a gap, then fill the gap with fragments.
            factory = ChunkFactory()
            chunks = factory.create([bytes(16000)] * 200)
            await client._receive_chunk(chunks[-1])
            for chunk in chunks:
                await client._receive_chunk(chunk)
                self.assertGreater(client._advertised_rwnd, -RECEIVE_WINDOW - 17000)
                if client._association_state == AssociationState.CLOSED:
                    break
            self.assertLess(client._advertised_rwnd, -RECEIVE_WINDOW)
            self.assertEqual([type(chunk) for chunk in sent], [AbortChunk])

    @asynctest
    async def test_receive_data_window_full_no_gap(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            # Fill the window with fragments of a message.
            factory = ChunkFactory()
            chunks = factory.create([bytes(16000)] * 100)
            count = math.ceil(RECEIVE_WINDOW / (16000 + RECEIVE_CHUNK_OVERHEAD))
            for chunk in chunks[:count]:
                await client._receive_chunk(chunk)
            self.assertLessEqual(client._advertised_rwnd, 0)

            # A duplicate is ignored.
            await client._receive_chunk(chunks[0])
            self.assertEqual(client._association_state, AssociationState.ESTABLISHED)
            self.assertEqual(sent, [])

            # The message does not fit in the window.
            await client._receive_chunk(chunks[count])
            self.assertEqual(client._association_state, AssociationState.CLOSED)
            self.assertEqual([type(chunk) for chunk in sent], [AbortChunk])

    @asynctest
    async def test_receive_forward_tsn(self) -> None:
        received = []

        async def mock_receive(stream_id: int, pp_id: int, data: bytes) -> None:
            received.append((stream_id, pp_id, data))

        async with client_standalone() as client:
            client._last_received_tsn = 101
            client._receive = mock_receive  # type: ignore
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            factory = ChunkFactory(tsn=102)
            chunks = (
                factory.create([b"foo"])
                + factory.create([b"baz"])
                + factory.create([b"qux"])
                + factory.create([b"quux"])
                + factory.create([b"corge"])
                + factory.create([b"grault"])
            )

            # receive chunks with gaps
            for i in [0, 2, 3, 5]:
                await client._receive_chunk(chunks[i])

            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [])
            self.assertEqual(client._sack_ranges, [(104, 105), (107, 107)])
            self.assertEqual(client._last_received_tsn, 102)
            self.assertEqual(received, [(456, 123, b"foo")])
            received.clear()
            client._sack_needed = False

            # receive forward tsn
            chunk = ForwardTsnChunk()
            chunk.cumulative_tsn = 103
            chunk.streams = [(456, 1)]
            await client._receive_chunk(chunk)
            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [])
            self.assertEqual(client._sack_ranges, [(107, 107)])
            self.assertEqual(client._last_received_tsn, 105)
            self.assertEqual(received, [(456, 123, b"qux"), (456, 123, b"quux")])
            received.clear()
            client._sack_needed = False

            # receive forward tsn again
            await client._receive_chunk(chunk)
            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [])
            self.assertEqual(client._sack_ranges, [(107, 107)])
            self.assertEqual(client._last_received_tsn, 105)
            self.assertEqual(received, [])
            client._sack_needed = False

            # receive chunk
            await client._receive_chunk(chunks[4])

            self.assertEqual(client._sack_needed, True)
            self.assertEqual(client._sack_duplicates, [])
            self.assertEqual(client._sack_ranges, [])
            self.assertEqual(client._last_received_tsn, 107)
            self.assertEqual(received, [(456, 123, b"corge"), (456, 123, b"grault")])
            received.clear()
            client._sack_needed = False

    @asynctest
    async def test_receive_forward_tsn_partly_abandoned(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 101
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            advertised_rwnd = client._advertised_rwnd

            # Only the last fragment is received.
            factory = ChunkFactory(tsn=102)
            chunks = factory.create([b"foo", b"bar", b"baz"])
            await client._receive_chunk(chunks[2])
            self.assertEqual(
                client._advertised_rwnd, advertised_rwnd - 3 - RECEIVE_CHUNK_OVERHEAD
            )

            # The other fragments are abandoned, so it is removed too.
            chunk = ForwardTsnChunk()
            chunk.cumulative_tsn = 103
            chunk.streams = [(456, 0)]
            await client._receive_chunk(chunk)
            self.assertEqual(client._last_received_tsn, 104)
            self.assertEqual(client._advertised_rwnd, advertised_rwnd)
            self.assertEqual(client._inbound_reassembly.messages, [])

    @asynctest
    async def test_receive_forward_tsn_within_range(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._sack_ranges = [(2, 3), (5, 8), (10, 11)]
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            chunk = ForwardTsnChunk()
            chunk.cumulative_tsn = 6
            await client._receive_chunk(chunk)
            self.assertEqual(client._last_received_tsn, 8)
            self.assertEqual(client._sack_ranges, [(10, 11)])

    @asynctest
    async def test_receive_forward_tsn_too_far(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            # A TSN more than 65535 ahead is discarded.
            chunk = ForwardTsnChunk()
            chunk.cumulative_tsn = 0x10000
            await client._receive_chunk(chunk)
            self.assertEqual(client._last_received_tsn, 0)

            # The last one within the limit is accepted.
            chunk.cumulative_tsn = 0xFFFF
            await client._receive_chunk(chunk)
            self.assertEqual(client._last_received_tsn, 0xFFFF)

    @asynctest
    async def test_receive_forward_tsn_message_in_progress(self) -> None:
        received = []

        async def mock_receive(stream_id: int, pp_id: int, data: bytes) -> None:
            received.append((stream_id, pp_id, data))

        async with client_standalone() as client:
            client._last_received_tsn = 101
            client._receive = mock_receive  # type: ignore
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            factory = ChunkFactory(tsn=102)
            chunks = factory.create([b"foo"]) + factory.create([b"bar", b"baz", b"qux"])

            # Receive the first two fragments of the second message.
            for i in [1, 2]:
                await client._receive_chunk(chunks[i])
            self.assertEqual(client._last_received_tsn, 101)

            # The first message is abandoned, so the cumulative TSN moves past
            # the fragments received so far.
            chunk = ForwardTsnChunk()
            chunk.cumulative_tsn = 102
            chunk.streams = [(456, 0)]
            await client._receive_chunk(chunk)
            self.assertEqual(client._last_received_tsn, 104)
            self.assertEqual(received, [])

            # Receive the last fragment of the second message.
            await client._receive_chunk(chunks[3])
            self.assertEqual(client._last_received_tsn, 105)
            self.assertEqual(received, [(456, 123, b"barbazqux")])

    @asynctest
    async def test_receive_forward_tsn_message_waiting(self) -> None:
        received = []

        async def mock_receive(stream_id: int, pp_id: int, data: bytes) -> None:
            received.append((stream_id, pp_id, data))

        async with client_standalone() as client:
            client._last_received_tsn = 101
            client._receive = mock_receive  # type: ignore
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            advertised_rwnd = client._advertised_rwnd

            factory = ChunkFactory(tsn=102)
            chunks = factory.create([b"foo", b"bar"]) + factory.create([b"baz"])

            # The second fragment of the first message is missing.
            for i in [0, 2]:
                await client._receive_chunk(chunks[i])
            self.assertEqual(received, [])

            # The first message is abandoned, and the second one is delivered.
            chunk = ForwardTsnChunk()
            chunk.cumulative_tsn = 103
            chunk.streams = [(456, 0)]
            await client._receive_chunk(chunk)
            self.assertEqual(client._last_received_tsn, 104)
            self.assertEqual(received, [(456, 123, b"baz")])
            self.assertEqual(client._advertised_rwnd, advertised_rwnd)

    @asynctest
    async def test_receive_forward_tsn_stale_stream(self) -> None:
        received = []

        async def mock_receive(stream_id: int, pp_id: int, data: bytes) -> None:
            received.append((stream_id, pp_id, data))

        async with client_standalone() as client:
            client._last_received_tsn = 101
            client._receive = mock_receive  # type: ignore
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            factory = ChunkFactory(tsn=102)
            chunks = factory.create([b"foo"]) + factory.create([b"bar"])
            # The next TSN carries a chunk of another stream.
            factory.tsn += 1
            chunks += factory.create([b"baz"])

            # The first message is abandoned, and the second one is delivered.
            chunk = ForwardTsnChunk()
            chunk.cumulative_tsn = 102
            chunk.streams = [(456, 0)]
            await client._receive_chunk(chunk)
            await client._receive_chunk(chunks[1])
            self.assertEqual(received, [(456, 123, b"bar")])
            self.assertEqual(client._inbound_streams[456].sequence_number, 2)
            received.clear()

            # The chunk of the other stream is abandoned, and the sender reports
            # the first message again.
            chunk = ForwardTsnChunk()
            chunk.cumulative_tsn = 104
            chunk.streams = [(456, 0), (789, 0)]
            await client._receive_chunk(chunk)
            self.assertEqual(client._inbound_streams[456].sequence_number, 2)

            # The third message is delivered.
            await client._receive_chunk(chunks[2])
            self.assertEqual(received, [(456, 123, b"baz")])

    @asynctest
    async def test_receive_heartbeat(self) -> None:
        ack = None

        async def mock_send_chunk(chunk: Chunk) -> None:
            nonlocal ack
            assert isinstance(chunk, HeartbeatAckChunk)
            ack = chunk

        async with client_standalone() as client:
            client._send_chunk = mock_send_chunk  # type: ignore

            # receive heartbeat
            chunk = HeartbeatChunk()
            chunk.params.append((1, b"\x01\x02\x03\x04"))
            await client._receive_chunk(chunk)

            # check response
            self.assertIsInstance(ack, HeartbeatAckChunk)
            self.assertEqual(ack.params, [(1, b"\x01\x02\x03\x04")])

    @asynctest
    async def test_receive_init_established(self) -> None:
        sent: list[bytes] = []

        async def capture_send_data(data: bytes) -> None:
            sent.append(data)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._remote_port = 5000
            client._remote_verification_tag = 1234
            client._ssthresh = 131072
            client._set_association_state(AssociationState.ESTABLISHED)
            client.transport._send_data = capture_send_data  # type: ignore

            def association() -> tuple[object, ...]:
                return (
                    client._association_state,
                    client._inbound_streams_count,
                    client._last_received_tsn,
                    client._outbound_streams_count,
                    client._reconfig_response_seq,
                    client._remote_extensions,
                    client._remote_partial_reliability,
                    client._remote_verification_tag,
                    client._ssthresh,
                )

            before = association()

            # The peer sends an INIT for a new association.
            init = InitChunk()
            init.initiate_tag = 5678
            init.advertised_rwnd = 1500
            init.outbound_streams = 1
            init.inbound_streams = 1
            init.initial_tsn = 1000
            init.params = [(SCTP_PRSCTP_SUPPORTED, b"")]
            await client._handle_data(serialize_packet(5000, 5000, 0, init))

            # It is answered with a new tag, without changing the association.
            self.assertEqual(association(), before)
            self.assertEqual(len(sent), 1)
            _, _, verification_tag, chunks = parse_packet(sent[0])
            self.assertEqual(verification_tag, 5678)
            assert isinstance(chunks[0], InitAckChunk)
            self.assertNotEqual(chunks[0].initiate_tag, client._local_verification_tag)
            self.assertEqual(chunks[0].advertised_rwnd, RECEIVE_WINDOW)

            # The receive window is exceeded, so it is advertised as 0.
            client._advertised_rwnd = -1
            await client._handle_data(serialize_packet(5000, 5000, 0, init))
            _, _, _, chunks = parse_packet(sent[1])
            assert isinstance(chunks[0], InitAckChunk)
            self.assertEqual(chunks[0].advertised_rwnd, 0)

    @asynctest
    async def test_receive_cookie_echo_shutdown_ack_sent(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            echo = CookieEchoChunk()
            echo.body = dict(client._build_init_ack(1).params)[SCTP_STATE_COOKIE]
            await client._receive_chunk(ShutdownChunk())

            # A duplicate COOKIE ECHO is acknowledged but the shutdown goes on.
            await client._receive_chunk(echo)
            self.assertIsInstance(sent[-1], CookieAckChunk)
            self.assertEqual(
                client._association_state, AssociationState.SHUTDOWN_ACK_SENT
            )

    @asynctest
    async def test_receive_init_shutdown_ack_sent(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.SHUTDOWN_ACK_SENT)

            # The INIT is discarded and the SHUTDOWN ACK is sent again.
            init = InitChunk()
            init.initiate_tag = 5678
            init.initial_tsn = 1000
            await client._receive_chunk(init)
            self.assertEqual(client._last_received_tsn, 0)
            self.assertEqual(
                client._association_state, AssociationState.SHUTDOWN_ACK_SENT
            )
            self.assertEqual(len(sent), 1)
            self.assertIsInstance(sent[0], ShutdownAckChunk)

    @asynctest
    async def test_receive_reconfig_reset_deferred(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        def reset_results() -> list[int]:
            return [
                StreamResetResponseParam.parse(param[1]).result
                for chunk in sent
                if isinstance(chunk, ReconfigChunk)
                for param in chunk.params
                if param[0] == SCTP_STR_RESET_RESPONSE
            ]

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )
            received: list[bytes] = []
            channel.on("message", received.append)

            # The request follows data which is not received yet.
            request = StreamResetOutgoingParam(
                request_sequence=1, response_sequence=0, last_tsn=1, streams=[1]
            )
            await client._receive_reconfig_param(request)
            self.assertEqual(reset_results(), [RECONFIG_RESULT_IN_PROGRESS])
            self.assertEqual(channel.readyState, "open")

            # The request is sent again before the data is received.
            await client._receive_reconfig_param(request)
            self.assertEqual(reset_results(), [RECONFIG_RESULT_IN_PROGRESS] * 2)
            self.assertEqual(channel.readyState, "open")

            # The data is delivered, then the stream is reset and the reset reported.
            chunk = DataChunk(flags=(SCTP_DATA_FIRST_FRAG | SCTP_DATA_LAST_FRAG))
            chunk.protocol = WEBRTC_BINARY
            chunk.stream_id = 1
            chunk.tsn = 1
            chunk.user_data = b"foo"
            await client._receive_chunk(chunk)
            self.assertEqual(received, [b"foo"])
            self.assertEqual(channel.readyState, "closing")
            self.assertEqual(client._inbound_streams, {})
            self.assertEqual(
                reset_results(),
                [RECONFIG_RESULT_IN_PROGRESS] * 2 + [RECONFIG_RESULT_SUCCESS_PERFORMED],
            )

            # The request is sent again after the stream is reset.
            await client._receive_reconfig_param(request)
            self.assertEqual(
                reset_results(),
                [RECONFIG_RESULT_IN_PROGRESS] * 2
                + [RECONFIG_RESULT_SUCCESS_PERFORMED] * 2,
            )

    @asynctest
    async def test_receive_reconfig_reset_deferred_forward_tsn(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )

            await client._receive_reconfig_param(
                StreamResetOutgoingParam(
                    request_sequence=1, response_sequence=0, last_tsn=1, streams=[1]
                )
            )
            self.assertEqual(channel.readyState, "open")

            # The data is abandoned, then the stream is reset.
            chunk = ForwardTsnChunk()
            chunk.cumulative_tsn = 1
            chunk.streams = [(1, 0)]
            await client._receive_chunk(chunk)
            self.assertEqual(channel.readyState, "closing")

    @asynctest
    async def test_receive_reconfig_reset_partial_message(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            advertised_rwnd = client._advertised_rwnd

            # The first fragment of a message is held for reassembly.
            chunk = DataChunk(flags=SCTP_DATA_FIRST_FRAG)
            chunk.stream_id = 1
            chunk.tsn = 1
            chunk.user_data = b"foo"
            await client._receive_chunk(chunk)
            self.assertEqual(
                client._advertised_rwnd, advertised_rwnd - 3 - RECEIVE_CHUNK_OVERHEAD
            )

            # The reset discards the fragment and releases the receive window.
            request = StreamResetOutgoingParam(
                request_sequence=1, response_sequence=0, last_tsn=1, streams=[1]
            )
            await client._receive_reconfig_param(request)
            self.assertEqual(client._inbound_streams, {})
            self.assertEqual(client._advertised_rwnd, advertised_rwnd)

    @asynctest
    async def test_receive_reconfig_reset_message_waiting(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            advertised_rwnd = client._advertised_rwnd

            # A complete message waits for an earlier one, which is never sent.
            chunk = DataChunk(flags=SCTP_DATA_FIRST_FRAG | SCTP_DATA_LAST_FRAG)
            chunk.stream_id = 1
            chunk.stream_seq = 1
            chunk.tsn = 1
            chunk.user_data = b"foo"
            await client._receive_chunk(chunk)
            self.assertEqual(
                client._advertised_rwnd, advertised_rwnd - 3 - RECEIVE_CHUNK_OVERHEAD
            )

            # The reset discards the message and releases the receive window.
            request = StreamResetOutgoingParam(
                request_sequence=1, response_sequence=0, last_tsn=1, streams=[1]
            )
            await client._receive_reconfig_param(request)
            self.assertEqual(client._inbound_streams, {})
            self.assertEqual(client._advertised_rwnd, advertised_rwnd)

    @asynctest
    async def test_receive_reconfig_reset_performed(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 1
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )

            # All the data sent before the request is received.
            await client._receive_reconfig_param(
                StreamResetOutgoingParam(
                    request_sequence=1, response_sequence=0, last_tsn=1, streams=[1]
                )
            )
            self.assertEqual(channel.readyState, "closing")
            assert isinstance(sent[0], ReconfigChunk)
            self.assertEqual(
                StreamResetResponseParam.parse(sent[0].params[0][1]),
                StreamResetResponseParam(
                    response_sequence=1, result=RECONFIG_RESULT_SUCCESS_PERFORMED
                ),
            )

            # The channel closes once its outgoing stream is reset too.
            await asyncio.sleep(0)
            assert client._reconfig_request is not None
            await client._receive_reconfig_param(
                StreamResetResponseParam(
                    response_sequence=client._reconfig_request.request_sequence,
                    result=RECONFIG_RESULT_SUCCESS_PERFORMED,
                )
            )
            self.assertEqual(channel.readyState, "closed")
            self.assertEqual(client._data_channels, {})

    @asynctest
    async def test_receive_reconfig_response_before_reset(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 1
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )

            channel.close()
            await asyncio.sleep(0)
            assert client._reconfig_request is not None

            # The stream identifier stays in use until the peer resets its stream.
            await client._receive_reconfig_param(
                StreamResetResponseParam(
                    response_sequence=client._reconfig_request.request_sequence,
                    result=RECONFIG_RESULT_SUCCESS_PERFORMED,
                )
            )
            self.assertEqual(channel.readyState, "closing")
            self.assertEqual(client._data_channels, {1: channel})

            await client._receive_reconfig_param(
                StreamResetOutgoingParam(
                    request_sequence=1, response_sequence=0, last_tsn=1, streams=[1]
                )
            )
            self.assertEqual(channel.readyState, "closed")
            self.assertEqual(client._data_channels, {})

    @asynctest
    async def test_receive_reconfig_response_denied(self) -> None:
        async with client_standalone() as client:
            client._outbound_stream_seq = {1: 1}
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )

            channel.close()
            await asyncio.sleep(0)
            assert client._reconfig_request is not None

            # The peer denies the request, so the stream is not reset.
            await client._receive_reconfig_param(
                StreamResetResponseParam(
                    response_sequence=client._reconfig_request.request_sequence,
                    result=2,
                )
            )
            self.assertEqual(channel.readyState, "closed")
            self.assertEqual(client._outbound_stream_seq, {1: 1})
            self.assertIsNone(client._reconfig_handle)
            self.assertIsNone(client._reconfig_request)

    @asynctest
    async def test_receive_reconfig_response_in_progress(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._outbound_stream_seq = {1: 1}
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )

            channel.close()
            await asyncio.sleep(0)
            assert client._reconfig_request is not None
            request_sequence = client._reconfig_request.request_sequence
            self.assertEqual(len(sent), 1)

            # The peer has not reset the stream yet, so the channel is still closing.
            await client._receive_reconfig_param(
                StreamResetResponseParam(
                    response_sequence=request_sequence,
                    result=RECONFIG_RESULT_IN_PROGRESS,
                )
            )
            self.assertEqual(channel.readyState, "closing")
            self.assertIsNotNone(client._reconfig_handle)
            self.assertIsNotNone(client._reconfig_request)

            # Sending the request again is not a failure.
            client._reconfig_timer_expired()
            await asyncio.sleep(0)
            self.assertEqual(client._reconfig_failures, 0)
            self.assertEqual(len(sent), 2)
            self.assertEqual(bytes(sent[1]), bytes(sent[0]))

            # The peer has now reset the stream.
            await client._receive_reconfig_param(
                StreamResetResponseParam(
                    response_sequence=request_sequence,
                    result=RECONFIG_RESULT_SUCCESS_PERFORMED,
                )
            )
            self.assertEqual(channel.readyState, "closing")
            self.assertEqual(client._outbound_stream_seq, {})
            self.assertIsNone(client._reconfig_handle)
            self.assertIsNone(client._reconfig_request)

    @asynctest
    async def test_receive_reconfig_truncated_param(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 1
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )

            # The truncated request is skipped and the next one is handled.
            request = StreamResetOutgoingParam(
                request_sequence=1, response_sequence=0, last_tsn=1, streams=[1]
            )
            chunk = ReconfigChunk()
            chunk.params.append((SCTP_STR_RESET_OUT_REQUEST, b"\x00\x00\x00\x01"))
            chunk.params.append((SCTP_STR_RESET_OUT_REQUEST, bytes(request)))
            await client._receive_chunk(chunk)
            self.assertEqual(channel.readyState, "closing")
            assert isinstance(sent[0], ReconfigChunk)
            self.assertEqual(
                StreamResetResponseParam.parse(sent[0].params[0][1]),
                StreamResetResponseParam(
                    response_sequence=1, result=RECONFIG_RESULT_SUCCESS_PERFORMED
                ),
            )

    @asynctest
    async def test_receive_sack_abandoned_fragments_flight_size(self) -> None:
        async with client_standalone() as client:
            client._cwnd = 8 * USERDATA_MAX_LENGTH
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._advanced_peer_ack_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore

            # Send a 5 fragment message.
            await client._send(
                123, 456, b"M" * USERDATA_MAX_LENGTH * 5, max_retransmits=0
            )
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4])
            self.assertEqual(queued_tsns(client), [5])

            # The first fragment is reported missing three times, which
            # abandons the whole message, including the last fragment which
            # is not acknowledged.
            for last_acked in (2, 3, 4):
                sack = SackChunk()
                sack.cumulative_tsn = 0
                sack.gaps = [(2, last_acked)]
                await client._receive_chunk(sack)

            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])
            self.assertEqual(client._flight_size, 0)

    @asynctest
    async def test_receive_sack_abandoned_queued_fragments(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._cwnd = 4 * USERDATA_MAX_LENGTH
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = capture_send_chunk  # type: ignore

            # Send an 8 fragment message, of which only 4 fragments fit.
            await client._send(
                123, 456, b"M" * USERDATA_MAX_LENGTH * 8, max_retransmits=0
            )
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4])
            self.assertEqual(queued_tsns(client), [5, 6, 7, 8])
            sent.clear()

            # The first fragment is reported missing three times, while each
            # SACK lets one more fragment be sent. This abandons the whole
            # message, including the fragments which are still queued.
            for last_acked in (2, 3, 4):
                sack = SackChunk()
                sack.advertised_rwnd = 131072
                sack.cumulative_tsn = 0
                sack.gaps = [(2, last_acked)]
                await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])
            self.assertEqual(client._advanced_peer_ack_tsn, 8)

            # Fragments 5 and 6 are sent, then a FORWARD TSN which skips the
            # whole message, and fragments 7 and 8 are never sent.
            self.assertEqual(
                [type(chunk) for chunk in sent],
                [DataChunk, DataChunk, ForwardTsnChunk],
            )

    @asynctest
    async def test_receive_sack_abandoned_then_acked(self) -> None:
        async with client_standalone() as client:
            client._cwnd = 8 * USERDATA_MAX_LENGTH
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._advanced_peer_ack_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore

            # Send a reliable chunk, a 2 fragment message which is never
            # retransmitted, then 4 reliable chunks.
            await client._send(123, 456, b"A" * USERDATA_MAX_LENGTH)
            await client._send(
                123, 456, b"B" * USERDATA_MAX_LENGTH * 2, max_retransmits=0
            )
            await client._send(123, 456, b"C" * USERDATA_MAX_LENGTH * 4)
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(queued_tsns(client), [])
            self.assertEqual(client._flight_size, 7 * USERDATA_MAX_LENGTH)

            # TSN 1, 2 and 3 are reported missing three times, so TSN 1 is
            # retransmitted and TSN 2 and 3 are abandoned behind it.
            for last_acked in (4, 5, 6):
                sack = SackChunk()
                sack.cumulative_tsn = 0
                sack.gaps = [(4, last_acked)]
                await client._receive_chunk(sack)

            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(client._flight_size, 2 * USERDATA_MAX_LENGTH)

            # The abandoned chunks arrived after all and are acknowledged.
            sack = SackChunk()
            sack.cumulative_tsn = 6
            await client._receive_chunk(sack)

            self.assertEqual(outstanding_tsns(client), [7])
            self.assertEqual(client._flight_size, USERDATA_MAX_LENGTH)

    @asynctest
    async def test_receive_sack_discard(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0

            # receive sack
            sack_point = client._last_sacked_tsn
            chunk = SackChunk()
            chunk.cumulative_tsn = tsn_minus_one(sack_point)
            await client._receive_chunk(chunk)

            # sack point must not changed
            self.assertEqual(client._last_sacked_tsn, sack_point)

    @asynctest
    async def test_receive_sack_forward_tsn_acked_stream(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        def forward_tsns() -> list[tuple[int, list[tuple[int, int]]]]:
            return [
                (chunk.cumulative_tsn, chunk.streams)
                for chunk in sent
                if isinstance(chunk, ForwardTsnChunk)
            ]

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._cwnd = 10 * USERDATA_MAX_LENGTH
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = capture_send_chunk  # type: ignore

            # Send a chunk on stream 1 and a chunk on stream 2 which are never
            # retransmitted, each followed by 3 reliable chunks.
            await client._send(1, 456, b"A", max_retransmits=0)
            await client._send(9, 456, b"B" * USERDATA_MAX_LENGTH * 3)
            await client._send(2, 456, b"C", max_retransmits=0)
            await client._send(9, 456, b"D" * USERDATA_MAX_LENGTH * 3)
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4, 5, 6, 7, 8])

            # TSN 1 and 5 are each reported missing three times, so they are
            # abandoned.
            for gaps in (
                [(2, 2)],
                [(2, 3)],
                [(2, 4)],
                [(2, 4), (6, 6)],
                [(2, 4), (6, 7)],
                [(2, 4), (6, 8)],
            ):
                sack = SackChunk()
                sack.cumulative_tsn = 0
                sack.gaps = gaps
                await client._receive_chunk(sack)
            self.assertEqual(forward_tsns()[-1], (1, [(1, 0)]))
            sent.clear()

            # The peer acknowledges TSN 1, so stream 1 is no longer reported.
            sack = SackChunk()
            sack.cumulative_tsn = 4
            sack.gaps = [(2, 4)]
            await client._receive_chunk(sack)
            self.assertEqual(forward_tsns(), [(5, [(2, 0)])])

    @asynctest
    async def test_receive_sack_forward_tsn_lost(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        def forward_tsns() -> list[tuple[int, list[tuple[int, int]]]]:
            return [
                (chunk.cumulative_tsn, chunk.streams)
                for chunk in sent
                if isinstance(chunk, ForwardTsnChunk)
            ]

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._cwnd = 8 * USERDATA_MAX_LENGTH
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = capture_send_chunk  # type: ignore

            # Send a chunk which is never retransmitted, then 3 reliable chunks.
            await client._send(123, 456, b"A", max_retransmits=0)
            await client._send(124, 456, b"B" * USERDATA_MAX_LENGTH * 3)
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4])

            # TSN 1 is reported missing three times, so it is abandoned.
            for last_acked in (2, 3, 4):
                sack = SackChunk()
                sack.cumulative_tsn = 0
                sack.gaps = [(2, last_acked)]
                await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [2, 3, 4])
            self.assertEqual(forward_tsns(), [(1, [(123, 0)])])
            sent.clear()

            # The FORWARD TSN is lost, so it is sent again.
            await client._receive_chunk(sack)
            self.assertEqual(forward_tsns(), [(1, [(123, 0)])])
            sent.clear()

            # The peer catches up, so no FORWARD TSN is sent.
            sack = SackChunk()
            sack.cumulative_tsn = 4
            await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(forward_tsns(), [])
            self.assertEqual(client._forward_tsn_streams, {})

    @asynctest
    async def test_receive_sack_gap_acked_after_retransmit(self) -> None:
        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = noop_send_chunk  # type: ignore

            # Send 2 chunks, and acknowledge the second one.
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 2)
            sack = SackChunk()
            sack.cumulative_tsn = 0
            sack.gaps = [(2, 2)]
            await client._receive_chunk(sack)
            self.assertEqual(client._flight_size, USERDATA_MAX_LENGTH)

            # T3 expires, and cwnd is raised so that both chunks are
            # retransmitted.
            client._t3_expired()
            client._cwnd = 4 * USERDATA_MAX_LENGTH
            await asyncio.sleep(0)
            self.assertEqual(client._flight_size, 2 * USERDATA_MAX_LENGTH)

            # TSN 1 is lost again, and TSN 2 is acknowledged again.
            await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [1, 2])
            self.assertEqual(client._flight_size, USERDATA_MAX_LENGTH)

    @asynctest
    async def test_receive_sack_half_range(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        # A TSN 2^31 after the last one sent was not sent either, whether or not
        # Gap Ack Blocks reach past it.
        for cumulative_tsn, gaps in [
            (2**31, []),
            (2**31, [(1, 1)]),
            (2**31 - 1, [(2, 2)]),
        ]:
            with self.subTest(cumulative_tsn=cumulative_tsn, gaps=gaps):
                sent.clear()
                async with client_standalone() as client:
                    client._last_sacked_tsn = 0
                    client._local_tsn = 1
                    client._send_chunk = capture_send_chunk  # type: ignore
                    client._set_association_state(AssociationState.ESTABLISHED)

                    sack = SackChunk()
                    sack.cumulative_tsn = cumulative_tsn
                    sack.gaps = gaps
                    await client._receive_chunk(sack)
                    self.assertEqual(len(sent), 1)
                    self.assertIsInstance(sent[0], AbortChunk)
                    self.assertEqual(client._association_state, AssociationState.CLOSED)

    @asynctest
    async def test_receive_sack_invalid_gap(self) -> None:
        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = noop_send_chunk  # type: ignore

            # Send 3 chunks, then receive a gap block which ends before it starts.
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 3)
            sack = SackChunk()
            sack.cumulative_tsn = 0
            sack.gaps = [(3, 2)]
            await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [1, 2, 3])
            self.assertEqual(
                [chunk._acked for chunk in client._sent_queue], [False, False, False]
            )
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)

    @asynctest
    async def test_receive_sack_struck_again_before_retransmit(self) -> None:
        async def noop_transmit() -> None:
            pass

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._cwnd = 8 * USERDATA_MAX_LENGTH
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = noop_send_chunk  # type: ignore

            # Send 8 chunks.
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 4)
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 4)
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4, 5, 6, 7, 8])
            self.assertEqual(client._flight_size, 8 * USERDATA_MAX_LENGTH)

            # TSN 1 is reported missing six times, but is never retransmitted.
            client._transmit = noop_transmit  # type: ignore
            for last_acked in (2, 3, 4, 5, 6, 7):
                sack = SackChunk()
                sack.cumulative_tsn = 0
                sack.gaps = [(2, last_acked)]
                await client._receive_chunk(sack)

            self.assertEqual(client._sent_queue[0]._retransmit, True)
            self.assertEqual(client._flight_size, USERDATA_MAX_LENGTH)

    @asynctest
    async def test_receive_sack_unsent_tsn(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        for cumulative_tsn, gaps in [
            # The Cumulative TSN Ack is beyond the last TSN sent.
            (3, []),
            # A gap block ends beyond the last TSN sent.
            (0, [(2, 3)]),
        ]:
            with self.subTest(cumulative_tsn=cumulative_tsn, gaps=gaps):
                sent.clear()
                async with client_standalone() as client:
                    client._advanced_peer_ack_tsn = 0
                    client._last_sacked_tsn = 0
                    client._local_tsn = 1
                    client._send_chunk = capture_send_chunk  # type: ignore
                    client._set_association_state(AssociationState.ESTABLISHED)

                    # Send 2 chunks, then receive a SACK for TSN 3 which was not sent.
                    await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 2)
                    sack = SackChunk()
                    sack.cumulative_tsn = cumulative_tsn
                    sack.gaps = gaps
                    await client._receive_chunk(sack)
                    self.assertIsInstance(sent[-1], AbortChunk)
                    self.assertEqual(client._association_state, AssociationState.CLOSED)

    @asynctest
    async def test_receive_shutdown(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            client_states = track_states(client)

            # receive shutdown
            chunk = ShutdownChunk()
            chunk.cumulative_tsn = tsn_minus_one(client._last_sacked_tsn)
            await client._receive_chunk(chunk)
            self.assertEqual(
                client._association_state, AssociationState.SHUTDOWN_ACK_SENT
            )
            self.assertEqual(client.state, "closed")
            self.assertEqual(client_states, ["closed"])

            # receive shutdown complete
            chunk2 = ShutdownCompleteChunk()
            await client._receive_chunk(chunk2)
            self.assertEqual(client._association_state, AssociationState.CLOSED)
            self.assertEqual(client_states, ["closed"])

    @asynctest
    async def test_receive_shutdown_retransmitted_with_sack(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._last_received_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)

            shutdown = ShutdownChunk()
            shutdown.cumulative_tsn = tsn_minus_one(client._last_sacked_tsn)
            sack = SackChunk()
            sack.cumulative_tsn = tsn_minus_one(client._last_sacked_tsn)

            for data in [bytes(shutdown), bytes(sack) + bytes(shutdown)]:
                header = pack("!HHL", 5000, 5000, client._local_verification_tag)
                checksum = crc32c(header + b"\x00\x00\x00\x00" + data)
                await client._handle_data(header + pack("<L", checksum) + data)
            self.assertEqual(client.state, "closed")
            self.assertEqual(
                [type(chunk) for chunk in sent], [ShutdownAckChunk, ShutdownAckChunk]
            )

    @asynctest
    async def test_receive_shutdown_before_established(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        for state in [
            AssociationState.COOKIE_WAIT,
            AssociationState.COOKIE_ECHOED,
        ]:
            with self.subTest(state=state):
                sent.clear()
                async with client_standalone() as client:
                    client._send_chunk = capture_send_chunk  # type: ignore
                    client._set_association_state(state)

                    # The SHUTDOWN is discarded.
                    await client._receive_chunk(ShutdownChunk())
                    self.assertEqual(client._association_state, state)
                    self.assertEqual(sent, [])

    @asynctest
    async def test_mark_received(self) -> None:
        async with client_standalone() as client:
            client._last_received_tsn = 0

            # receive 1
            self.assertFalse(client._mark_received(1))
            self.assertEqual(client._last_received_tsn, 1)
            self.assertEqual(client._sack_ranges, [])

            # receive 3
            self.assertFalse(client._mark_received(3))
            self.assertEqual(client._last_received_tsn, 1)
            self.assertEqual(client._sack_ranges, [(3, 3)])

            # receive 4
            self.assertFalse(client._mark_received(4))
            self.assertEqual(client._last_received_tsn, 1)
            self.assertEqual(client._sack_ranges, [(3, 4)])

            # receive 6
            self.assertFalse(client._mark_received(6))
            self.assertEqual(client._last_received_tsn, 1)
            self.assertEqual(client._sack_ranges, [(3, 4), (6, 6)])

            # Receive 4 again, which is within a range.
            self.assertTrue(client._mark_received(4))
            self.assertEqual(client._sack_ranges, [(3, 4), (6, 6)])
            self.assertEqual(client._sack_duplicates, [4])

            # receive 2
            self.assertFalse(client._mark_received(2))
            self.assertEqual(client._last_received_tsn, 4)
            self.assertEqual(client._sack_ranges, [(6, 6)])

            # Receive 8 then 7, which joins the ranges around it.
            self.assertFalse(client._mark_received(8))
            self.assertFalse(client._mark_received(7))
            self.assertEqual(client._sack_ranges, [(6, 8)])

    @asynctest
    async def test_send_sack(self) -> None:
        sack = None

        async def mock_send_chunk(chunk: Chunk) -> None:
            nonlocal sack
            assert isinstance(chunk, SackChunk)
            sack = chunk

        async with client_standalone() as client:
            client._last_received_tsn = 123
            client._send_chunk = mock_send_chunk  # type: ignore

            await client._send_sack()
            self.assertIsNotNone(sack)
            self.assertEqual(sack.duplicates, [])
            self.assertEqual(sack.gaps, [])
            self.assertEqual(sack.cumulative_tsn, 123)

    @asynctest
    async def test_send_sack_with_duplicates(self) -> None:
        sack = None

        async def mock_send_chunk(chunk: Chunk) -> None:
            nonlocal sack
            assert isinstance(chunk, SackChunk)
            sack = chunk

        async with client_standalone() as client:
            client._last_received_tsn = 123
            client._sack_duplicates = [125, 127]
            client._send_chunk = mock_send_chunk  # type: ignore

            await client._send_sack()
            self.assertIsNotNone(sack)
            self.assertEqual(sack.duplicates, [125, 127])
            self.assertEqual(sack.gaps, [])
            self.assertEqual(sack.cumulative_tsn, 123)

    @asynctest
    async def test_send_sack_with_gaps(self) -> None:
        sack = None

        async def mock_send_chunk(chunk: SackChunk) -> None:
            nonlocal sack
            sack = chunk

        async with client_standalone() as client:
            client._last_received_tsn = 12
            client._sack_ranges = [(14, 15), (17, 17)]
            client._send_chunk = mock_send_chunk  # type: ignore

            await client._send_sack()
            self.assertIsNotNone(sack)
            self.assertEqual(sack.duplicates, [])
            self.assertEqual(sack.gaps, [(2, 3), (5, 5)])
            self.assertEqual(sack.cumulative_tsn, 12)

    @asynctest
    async def test_send_data(self) -> None:
        async with client_standalone() as client:
            client._local_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore

            # no data
            await client._transmit()
            self.assertIsNone(client._t3_handle)
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])
            self.assertEqual(client._outbound_stream_seq, {})

            # 1 chunk
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH)
            self.assertIsNotNone(client._t3_handle)
            self.assertEqual(outstanding_tsns(client), [0])
            self.assertEqual(queued_tsns(client), [])
            self.assertEqual(client._outbound_stream_seq, {123: 1})

    @asynctest
    async def test_send_data_unordered(self) -> None:
        async with client_standalone() as client:
            client._local_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore

            # 1 chunk
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH, ordered=False)
            self.assertIsNotNone(client._t3_handle)
            self.assertEqual(outstanding_tsns(client), [0])
            self.assertEqual(queued_tsns(client), [])
            self.assertEqual(client._outbound_stream_seq, {})

    @asynctest
    async def test_send_data_congestion_control(self) -> None:
        sent_tsns = []

        async def mock_send_chunk(chunk: Chunk) -> None:
            assert isinstance(chunk, DataChunk)
            sent_tsns.append(chunk.tsn)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 4294967295
            client._cwnd = 4 * USERDATA_MAX_LENGTH
            client._last_sacked_tsn = 4294967295
            client._local_tsn = 0
            client._ssthresh = 4 * USERDATA_MAX_LENGTH
            client._send_chunk = mock_send_chunk  # type: ignore

            # queue 16 chunks, but cwnd only allows 4
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 16)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3])
            self.assertEqual(outstanding_tsns(client), [0, 1, 2, 3])
            self.assertEqual(
                queued_tsns(client), [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
            )

            # SACK comes in acknowledging 2 chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 1
            await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6])
            self.assertEqual(outstanding_tsns(client), [2, 3, 4, 5, 6])
            self.assertEqual(queued_tsns(client), [7, 8, 9, 10, 11, 12, 13, 14, 15])

            # SACK comes in acknowledging 2 more chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 3
            await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7, 8])
            self.assertEqual(outstanding_tsns(client), [4, 5, 6, 7, 8])
            self.assertEqual(queued_tsns(client), [9, 10, 11, 12, 13, 14, 15])

            # SACK comes in acknowledging 2 more chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 5
            await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
            self.assertEqual(outstanding_tsns(client), [6, 7, 8, 9, 10])
            self.assertEqual(queued_tsns(client), [11, 12, 13, 14, 15])

            # SACK comes in acknowledging 2 more chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 7
            await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 6 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 6 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13])
            self.assertEqual(outstanding_tsns(client), [8, 9, 10, 11, 12, 13])
            self.assertEqual(queued_tsns(client), [14, 15])

            # SACK comes in acknowledging 2 more chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 9
            await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 6 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 6 * USERDATA_MAX_LENGTH)
            self.assertEqual(
                sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
            )
            self.assertEqual(outstanding_tsns(client), [10, 11, 12, 13, 14, 15])
            self.assertEqual(queued_tsns(client), [])

    @asynctest
    async def test_send_data_slow_start(self) -> None:
        sent_tsns = []

        async def mock_send_chunk(chunk: Chunk) -> None:
            assert isinstance(chunk, DataChunk)
            sent_tsns.append(chunk.tsn)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 4294967295
            client._last_sacked_tsn = 4294967295
            client._local_tsn = 0
            client._ssthresh = 131072
            client._send_chunk = mock_send_chunk  # type: ignore

            # queue 8 chunks, but cwnd only allows 3
            with self.assertTimerRestarted(client):
                await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 8)

            self.assertEqual(client._cwnd, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2])
            self.assertEqual(outstanding_tsns(client), [0, 1, 2])
            self.assertEqual(queued_tsns(client), [3, 4, 5, 6, 7])

            # SACK comes in acknowledging 2 chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 1
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5])
            self.assertEqual(outstanding_tsns(client), [2, 3, 4, 5])
            self.assertEqual(queued_tsns(client), [6, 7])

            # SACK sack comes in acknowledging 2 more chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 3
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [4, 5, 6, 7])
            self.assertEqual(queued_tsns(client), [])

            # SACK comes in acknowledging 2 more chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 5
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 2 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [6, 7])
            self.assertEqual(queued_tsns(client), [])

            # SACK comes in acknowledging final chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 7
            with self.assertTimerStopped(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 0)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])

    @asynctest
    async def test_send_data_then_close(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        def reset_requests() -> list[StreamResetOutgoingParam]:
            return [
                StreamResetOutgoingParam.parse(param[1])
                for chunk in sent
                if isinstance(chunk, ReconfigChunk)
                for param in chunk.params
            ]

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 4294967295
            client._cwnd = 3 * USERDATA_MAX_LENGTH
            client._last_sacked_tsn = 4294967295
            client._local_tsn = 0
            client._send_chunk = capture_send_chunk  # type: ignore
            client._ssthresh = 4 * USERDATA_MAX_LENGTH
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )

            # The second message waits until the first one is sent.
            channel.send(b"A" * (4 * USERDATA_MAX_LENGTH))
            channel.send(b"B")
            await asyncio.sleep(0)
            self.assertEqual(outstanding_tsns(client), [0, 1, 2])
            self.assertEqual(queued_tsns(client), [3])
            self.assertEqual(len(client._data_channel_queue), 1)

            # The stream is not reset while the second message is pending.
            channel.close()
            await asyncio.sleep(0)
            self.assertEqual(reset_requests(), [])

            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 2
            await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [3])
            self.assertEqual(len(client._data_channel_queue), 1)
            self.assertEqual(reset_requests(), [])

            # Once the second message is sent, the stream is reset after it.
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 3
            await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [4])
            self.assertEqual(len(client._data_channel_queue), 0)
            self.assertEqual(
                reset_requests(),
                [
                    StreamResetOutgoingParam(
                        request_sequence=client._reconfig_request_seq - 1,
                        response_sequence=0,
                        last_tsn=4,
                        streams=[1],
                    )
                ],
            )
            self.assertEqual(channel.readyState, "closing")

    @asynctest
    async def test_send_data_window_closed(self) -> None:
        sent_tsns = []

        async def mock_send_chunk(chunk: Chunk) -> None:
            assert isinstance(chunk, DataChunk)
            sent_tsns.append(chunk.tsn)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 4294967295
            client._last_sacked_tsn = 4294967295
            client._local_tsn = 0
            client._remote_rwnd = USERDATA_MAX_LENGTH - 1
            client._send_chunk = mock_send_chunk  # type: ignore
            client._ssthresh = 131072

            # The first chunk does not fit, so a probe is scheduled.
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 3)
            self.assertIsNotNone(client._t3_handle)
            self.assertEqual(sent_tsns, [])
            self.assertEqual(queued_tsns(client), [0, 1, 2])

            # Sending more data does not delay the probe.
            with self.assertTimerPreserved(client):
                await client._send(123, 456, b"M")
            self.assertEqual(sent_tsns, [])

            # A single chunk is sent as a probe.
            client._t3_expired()
            await asyncio.sleep(0)
            self.assertIsNotNone(client._t3_handle)
            self.assertEqual(sent_tsns, [0])
            self.assertEqual(outstanding_tsns(client), [0])
            self.assertEqual(queued_tsns(client), [1, 2, 3])

            # The probe is dropped, so it is sent again.
            sack = SackChunk()
            sack.cumulative_tsn = 4294967295
            await client._receive_chunk(sack)
            self.assertEqual(sent_tsns, [0])
            client._t3_expired()
            await asyncio.sleep(0)
            self.assertEqual(sent_tsns, [0, 0])

            # The probe is acknowledged but the window is still closed, so
            # another one is scheduled.
            sack.cumulative_tsn = 0
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)
            self.assertEqual(sent_tsns, [0, 0])
            self.assertEqual(outstanding_tsns(client), [])

            # The congestion window is not affected.
            self.assertEqual(client._cwnd, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._ssthresh, 131072)

            # The window opens, so the remaining data is sent.
            sack.advertised_rwnd = 131072
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)
            self.assertEqual(sent_tsns, [0, 0, 1, 2, 3])
            self.assertEqual(queued_tsns(client), [])

    @asynctest
    async def test_send_data_window_limited(self) -> None:
        sent_tsns = []

        async def mock_send_chunk(chunk: Chunk) -> None:
            assert isinstance(chunk, DataChunk)
            sent_tsns.append(chunk.tsn)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 4294967295
            client._last_sacked_tsn = 4294967295
            client._local_tsn = 0
            client._remote_rwnd = 2 * USERDATA_MAX_LENGTH
            client._send_chunk = mock_send_chunk  # type: ignore
            client._ssthresh = 131072

            # The congestion window allows 3 chunks, but the peer only 2.
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 6)
            self.assertEqual(sent_tsns, [0, 1])
            self.assertEqual(queued_tsns(client), [2, 3, 4, 5])

            # The window includes the data which is still outstanding.
            sack = SackChunk()
            sack.advertised_rwnd = 2 * USERDATA_MAX_LENGTH
            sack.cumulative_tsn = 0
            await client._receive_chunk(sack)
            self.assertEqual(sent_tsns, [0, 1, 2])

            # The window closes, but outstanding data is still retransmitted.
            sack = SackChunk()
            sack.cumulative_tsn = 0
            await client._receive_chunk(sack)
            self.assertEqual(sent_tsns, [0, 1, 2])
            client._t3_expired()
            await asyncio.sleep(0)
            self.assertEqual(sent_tsns, [0, 1, 2, 1])
            self.assertEqual(queued_tsns(client), [3, 4, 5])

            # This is not a probe, so the congestion window is reduced.
            self.assertEqual(client._cwnd, USERDATA_MAX_LENGTH)

    @asynctest
    async def test_send_data_with_gap(self) -> None:
        sent_tsns = []

        async def mock_send_chunk(chunk: Chunk) -> None:
            assert isinstance(chunk, DataChunk)
            sent_tsns.append(chunk.tsn)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 4294967295
            client._last_sacked_tsn = 4294967295
            client._local_tsn = 0
            client._ssthresh = 131072
            client._send_chunk = mock_send_chunk  # type: ignore

            # queue 8 chunks, but cwnd only allows 3
            with self.assertTimerRestarted(client):
                await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 8)

            self.assertEqual(client._cwnd, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2])
            self.assertEqual(outstanding_tsns(client), [0, 1, 2])
            self.assertEqual(queued_tsns(client), [3, 4, 5, 6, 7])

            # SACK comes in acknowledging chunks 0 and 2
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 0
            sack.gaps = [(2, 2)]  # TSN 1 is missing
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5])
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4, 5])
            self.assertEqual(queued_tsns(client), [6, 7])

            # SACK comes in acknowledging chunks 1 and 3
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 3
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [4, 5, 6, 7])
            self.assertEqual(queued_tsns(client), [])

            # SACK comes in acknowledging 2 more chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 5
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 2 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [6, 7])
            self.assertEqual(queued_tsns(client), [])

            # SACK comes in acknowledging final chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 7
            with self.assertTimerStopped(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 5 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 0)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])

    @asynctest
    async def test_send_data_with_gap_1_retransmit(self) -> None:
        sent_tsns = []

        async def mock_send_chunk(chunk: Chunk) -> None:
            assert isinstance(chunk, DataChunk)
            sent_tsns.append(chunk.tsn)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 4294967295
            client._last_sacked_tsn = 4294967295
            client._local_tsn = 0
            client._ssthresh = 131072
            client._send_chunk = mock_send_chunk  # type: ignore

            # queue 8 chunks, but cwnd only allows 3
            with self.assertTimerRestarted(client):
                await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 8)

            self.assertEqual(client._cwnd, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2])
            self.assertEqual(outstanding_tsns(client), [0, 1, 2])
            self.assertEqual(queued_tsns(client), [3, 4, 5, 6, 7])

            # SACK comes in acknowledging chunks 0 and 2
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 0
            sack.gaps = [(2, 2)]  # TSN 1 is missing
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5])
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4, 5])
            self.assertEqual(queued_tsns(client), [6, 7])

            # SACK comes in acknowledging chunks 3 and 4
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 0
            sack.gaps = [(2, 4)]  # TSN 1 is missing
            with self.assertTimerPreserved(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(queued_tsns(client), [])

            # SACK comes in acknowledging 2 more chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 0
            sack.gaps = [(2, 6)]  # TSN 1 is missing
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, 7)
            self.assertEqual(client._flight_size, 2 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7, 1])
            self.assertEqual(outstanding_tsns(client), [1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(queued_tsns(client), [])

            # SACK comes in acknowledging final chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 7
            with self.assertTimerStopped(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 0)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7, 1])
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])

    @asynctest
    async def test_send_data_with_gap_2_retransmit(self) -> None:
        sent_tsns = []

        async def mock_send_chunk(chunk: Chunk) -> None:
            assert isinstance(chunk, DataChunk)
            sent_tsns.append(chunk.tsn)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 4294967295
            client._last_sacked_tsn = 4294967295
            client._local_tsn = 0
            client._ssthresh = 131072
            client._send_chunk = mock_send_chunk  # type: ignore

            # queue 8 chunks, but cwnd only allows 3
            with self.assertTimerRestarted(client):
                await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 8)

            self.assertEqual(client._cwnd, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2])
            self.assertEqual(outstanding_tsns(client), [0, 1, 2])
            self.assertEqual(queued_tsns(client), [3, 4, 5, 6, 7])

            # SACK comes in acknowledging chunk 2
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 4294967295
            sack.gaps = [(3, 3)]  # TSN 0 and 1 are missing
            with self.assertTimerPreserved(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3])
            self.assertEqual(outstanding_tsns(client), [0, 1, 2, 3])
            self.assertEqual(queued_tsns(client), [4, 5, 6, 7])

            # SACK comes in acknowledging chunk 3
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 4294967295
            sack.gaps = [(3, 4)]  # TSN 0 and 1 are missing
            with self.assertTimerPreserved(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4])
            self.assertEqual(outstanding_tsns(client), [0, 1, 2, 3, 4])
            self.assertEqual(queued_tsns(client), [5, 6, 7])

            # SACK comes in acknowledging chunk 4
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 4294967295
            sack.gaps = [(3, 5)]  # TSN 0 and 1 are missing
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, 4)
            self.assertEqual(client._flight_size, 2 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 0, 1])
            self.assertEqual(outstanding_tsns(client), [0, 1, 2, 3, 4])
            self.assertEqual(queued_tsns(client), [5, 6, 7])

            # SACK comes in acknowledging all chunks up to 4
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 4
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 0, 1, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [5, 6, 7])
            self.assertEqual(queued_tsns(client), [])

            # SACK comes in acknowledging final chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 7
            with self.assertTimerStopped(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 0)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 0, 1, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])

    @asynctest
    async def test_send_data_with_gap_3_retransmit(self) -> None:
        sent_tsns = []

        async def mock_send_chunk(chunk: Chunk) -> None:
            assert isinstance(chunk, DataChunk)
            sent_tsns.append(chunk.tsn)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 4294967295
            client._last_sacked_tsn = 4294967295
            client._local_tsn = 0
            client._ssthresh = 131072
            client._send_chunk = mock_send_chunk  # type: ignore

            # queue 8 chunks, but cwnd only allows 3
            with self.assertTimerRestarted(client):
                await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 8)

            self.assertEqual(client._cwnd, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2])
            self.assertEqual(outstanding_tsns(client), [0, 1, 2])
            self.assertEqual(queued_tsns(client), [3, 4, 5, 6, 7])

            # SACK comes in acknowledging chunks 0 and 1
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 1
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5])
            self.assertEqual(outstanding_tsns(client), [2, 3, 4, 5])
            self.assertEqual(queued_tsns(client), [6, 7])

            # SACK comes in acknowledging chunk 5
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 1
            sack.gaps = [(4, 4)]  # TSN 2, 3 and 4 are missing
            with self.assertTimerPreserved(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6])
            self.assertEqual(outstanding_tsns(client), [2, 3, 4, 5, 6])
            self.assertEqual(queued_tsns(client), [7])

            # SACK comes in acknowledging chunk 6
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 1
            sack.gaps = [(4, 5)]  # TSN 2, 3 and 4 are missing
            with self.assertTimerPreserved(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(outstanding_tsns(client), [2, 3, 4, 5, 6, 7])
            self.assertEqual(queued_tsns(client), [])

            # artificially raise flight size to hit cwnd
            client._flight_size += 2 * USERDATA_MAX_LENGTH

            # SACK comes in acknowledging chunk 7
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 1
            sack.gaps = [(4, 6)]  # TSN 2, 3 and 4 are missing
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, 7)
            self.assertEqual(client._flight_size, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7, 2, 3])
            self.assertEqual(outstanding_tsns(client), [2, 3, 4, 5, 6, 7])
            self.assertEqual(queued_tsns(client), [])

            # SACK comes in acknowledging all chunks up to 3, and 5, 6, 7
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 3
            sack.gaps = [(2, 4)]  # TSN 4 is missing
            with self.assertTimerRestarted(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, 7)
            self.assertEqual(client._flight_size, 3 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7, 2, 3, 4])
            self.assertEqual(outstanding_tsns(client), [4, 5, 6, 7])
            self.assertEqual(queued_tsns(client), [])

            # SACK comes in ackowledging all chunks
            sack = SackChunk()
            sack.advertised_rwnd = 131072
            sack.cumulative_tsn = 7
            with self.assertTimerStopped(client):
                await client._receive_chunk(sack)

            self.assertEqual(client._cwnd, 4 * USERDATA_MAX_LENGTH)
            self.assertEqual(client._fast_recovery_exit, None)
            self.assertEqual(client._flight_size, 2 * USERDATA_MAX_LENGTH)
            self.assertEqual(sent_tsns, [0, 1, 2, 3, 4, 5, 6, 7, 2, 3, 4])
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])

    @asynctest
    async def test_reconfig_timer_expired(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        def timer_delay() -> float:
            assert client._reconfig_handle is not None
            return client._reconfig_handle.when() - client._loop.time()

        async with client_standalone() as client:
            client._send_chunk = capture_send_chunk  # type: ignore
            client._set_association_state(AssociationState.ESTABLISHED)
            channel = RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )

            channel.close()
            await asyncio.sleep(0)
            self.assertEqual(len(sent), 1)
            self.assertAlmostEqual(timer_delay(), 3, places=1)

            # The request is lost, so it is sent again after twice the delay.
            client._reconfig_timer_expired()
            await asyncio.sleep(0)
            self.assertEqual(client._reconfig_failures, 1)
            self.assertEqual(len(sent), 2)
            self.assertEqual(bytes(sent[1]), bytes(sent[0]))
            self.assertAlmostEqual(timer_delay(), 6, places=1)

            # The delay is capped.
            client._reconfig_failures = 9
            client._reconfig_timer_expired()
            self.assertEqual(client._reconfig_failures, 10)
            self.assertAlmostEqual(timer_delay(), 60, places=1)
            self.assertEqual(channel.readyState, "closing")

            # The association fails.
            client._reconfig_timer_expired()
            self.assertEqual(client._reconfig_failures, 11)
            self.assertIsNone(client._reconfig_handle)
            self.assertEqual(client._association_state, AssociationState.CLOSED)
            self.assertEqual(channel.readyState, "closed")

            # Let the resent requests go out.
            await asyncio.sleep(0)

    @asynctest
    async def test_t2_expired_when_shutdown_ack_sent(self) -> None:
        async with client_standalone() as client:
            client._send_chunk = noop_send_chunk  # type: ignore

            chunk = ShutdownAckChunk()

            # fails once
            client._set_association_state(AssociationState.SHUTDOWN_ACK_SENT)
            client._t2_start(chunk)
            client._t2_expired()
            self.assertEqual(client._t2_failures, 1)
            self.assertIsNotNone(client._t2_handle)
            self.assertEqual(
                client._association_state, AssociationState.SHUTDOWN_ACK_SENT
            )

            # fails 10 times
            client._t2_failures = 9
            client._t2_expired()
            self.assertEqual(client._t2_failures, 10)
            self.assertIsNotNone(client._t2_handle)
            self.assertEqual(
                client._association_state, AssociationState.SHUTDOWN_ACK_SENT
            )

            # fails 11 times
            client._t2_expired()
            self.assertEqual(client._t2_failures, 11)
            self.assertIsNone(client._t2_handle)
            self.assertEqual(client._association_state, AssociationState.CLOSED)

            # let async code complete
            await asyncio.sleep(0)

    @asynctest
    async def test_t3_expired(self) -> None:
        async def noop_transmit(*, window_probe: bool) -> None:
            pass

        async with client_standalone() as client:
            client._local_tsn = 0
            client._send_chunk = noop_send_chunk  # type: ignore

            # 1 chunk
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH)
            self.assertIsNotNone(client._t3_handle)
            self.assertEqual(outstanding_tsns(client), [0])
            self.assertEqual(queued_tsns(client), [])

            # t3 expires
            client._transmit = noop_transmit  # type: ignore
            client._t3_expired()
            self.assertIsNone(client._t3_handle)
            self.assertEqual(outstanding_tsns(client), [0])
            self.assertEqual(queued_tsns(client), [])
            for chunk in client._outbound_queue:
                self.assertEqual(chunk._retransmit, True)
            self.assertEqual(client._cwnd, USERDATA_MAX_LENGTH)

            # let async code complete
            await asyncio.sleep(0)

    @asynctest
    async def test_t3_expired_abandoned_queued_fragments(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = capture_send_chunk  # type: ignore

            # Send a 6 fragment message, of which only 3 fragments fit.
            await client._send(
                123, 456, b"M" * USERDATA_MAX_LENGTH * 6, max_retransmits=0
            )
            self.assertEqual(outstanding_tsns(client), [1, 2, 3])
            self.assertEqual(queued_tsns(client), [4, 5, 6])
            sent.clear()

            # T3 expires, which abandons the whole message, including the
            # queued fragments, so only a FORWARD TSN is sent.
            client._t3_expired()
            await asyncio.sleep(0)
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(queued_tsns(client), [])
            self.assertEqual(client._advanced_peer_ack_tsn, 6)
            self.assertEqual([type(chunk) for chunk in sent], [ForwardTsnChunk])

    @asynctest
    async def test_t3_expired_association_closed(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        async with client_standalone() as client:
            client._send_chunk = capture_send_chunk  # type: ignore
            await client._send(123, 456, b"M")
            self.assertEqual(len(sent), 1)

            # The association closes right after T3 expires, so the chunk is not
            # sent again.
            client._t3_expired()
            client._set_association_state(AssociationState.CLOSED)
            await asyncio.sleep(0)
            self.assertEqual(len(sent), 1)
            self.assertIsNone(client._t3_handle)

    @asynctest
    async def test_t3_expired_backoff(self) -> None:
        async with client_standalone() as client:
            client._rto = 1
            client._send_chunk = noop_send_chunk  # type: ignore
            await client._send(123, 456, b"M")

            # The timer backs off, up to a limit.
            for expected in [2, 3, 3]:
                client._t3_expired()
                await asyncio.sleep(0)
                self.assertEqual(client._rto, expected)
                assert client._t3_handle is not None
                self.assertAlmostEqual(
                    client._t3_handle.when() - client._loop.time(), expected, places=1
                )

            # The limit does not reduce a longer RTO.
            client._rto = 5
            client._t3_expired()
            self.assertEqual(client._rto, 5)

            # A new RTT measurement ends the backoff.
            client._update_rto(0.1)
            self.assertEqual(client._rto, 1)

    @asynctest
    async def test_t3_expired_forward_tsn_lost(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        def forward_tsns() -> list[tuple[int, list[tuple[int, int]]]]:
            return [
                (chunk.cumulative_tsn, chunk.streams)
                for chunk in sent
                if isinstance(chunk, ForwardTsnChunk)
            ]

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = capture_send_chunk  # type: ignore

            # Send a chunk which is never retransmitted.
            await client._send(123, 456, b"A", max_retransmits=0)
            self.assertEqual(outstanding_tsns(client), [1])

            # T3 expires, so the chunk is abandoned.
            client._t3_expired()
            await asyncio.sleep(0)
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(forward_tsns(), [(1, [(123, 0)])])
            self.assertIsNotNone(client._t3_handle)
            sent.clear()

            # The FORWARD TSN is lost and T3 expires again, so it is sent again.
            client._t3_expired()
            await asyncio.sleep(0)
            self.assertEqual(forward_tsns(), [(1, [(123, 0)])])
            self.assertIsNotNone(client._t3_handle)

    @asynctest
    async def test_t3_expired_forward_tsn_lost_stream_reset(self) -> None:
        sent: list[Chunk] = []

        async def capture_send_chunk(chunk: Chunk) -> None:
            sent.append(chunk)

        def forward_tsns() -> list[tuple[int, list[tuple[int, int]]]]:
            return [
                (chunk.cumulative_tsn, chunk.streams)
                for chunk in sent
                if isinstance(chunk, ForwardTsnChunk)
            ]

        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = capture_send_chunk  # type: ignore
            RTCDataChannel(
                client, RTCDataChannelParameters(label="chat", negotiated=True, id=1)
            )

            # Send a chunk which is never retransmitted, and T3 expires.
            await client._send(1, 456, b"A", max_retransmits=0)
            client._t3_expired()
            await asyncio.sleep(0)
            self.assertEqual(forward_tsns(), [(1, [(1, 0)])])
            sent.clear()

            # The stream is reset, so it may be reused.
            client._reconfig_request = StreamResetOutgoingParam(
                request_sequence=client._reconfig_request_seq,
                response_sequence=0,
                last_tsn=1,
                streams=[1],
            )
            await client._receive_reconfig_param(
                StreamResetResponseParam(
                    response_sequence=client._reconfig_request_seq, result=1
                )
            )

            # The FORWARD TSN is lost and T3 expires again, so it is sent again
            # without the reset stream.
            client._t3_expired()
            await asyncio.sleep(0)
            self.assertEqual(forward_tsns(), [(1, [])])

    @asynctest
    async def test_t3_expired_gap_acked(self) -> None:
        async with client_standalone() as client:
            client._advanced_peer_ack_tsn = 0
            client._last_sacked_tsn = 0
            client._local_tsn = 1
            client._send_chunk = noop_send_chunk  # type: ignore

            # Send 2 chunks, and acknowledge the second one.
            await client._send(123, 456, b"M" * USERDATA_MAX_LENGTH * 2)
            sack = SackChunk()
            sack.cumulative_tsn = 0
            sack.gaps = [(2, 2)]
            await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [1, 2])
            self.assertEqual(client._flight_size, USERDATA_MAX_LENGTH)

            # T3 expires, and cwnd only allows retransmitting TSN 1.
            client._t3_expired()
            await asyncio.sleep(0)
            self.assertEqual(client._flight_size, USERDATA_MAX_LENGTH)

            # TSN 1 is acknowledged, so TSN 2 is retransmitted.
            sack = SackChunk()
            sack.cumulative_tsn = 1
            await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [2])
            self.assertEqual(client._flight_size, USERDATA_MAX_LENGTH)

            # TSN 2 is acknowledged.
            sack = SackChunk()
            sack.cumulative_tsn = 2
            await client._receive_chunk(sack)
            self.assertEqual(outstanding_tsns(client), [])
            self.assertEqual(client._flight_size, 0)
