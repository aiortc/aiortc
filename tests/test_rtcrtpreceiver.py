import asyncio
import contextlib
import datetime
import fractions
import time
from collections.abc import AsyncGenerator, Sequence
from unittest import TestCase
from unittest.mock import MagicMock, patch

import av
from aiortc.codecs import PCMU_CODEC, get_encoder
from aiortc.codecs.base import EncoderConfig
from aiortc.exceptions import InvalidStateError
from aiortc.mediastreams import MediaStreamError
from aiortc.rtcrtpparameters import (
    RTCRtpCapabilities,
    RTCRtpCodecCapability,
    RTCRtpCodecParameters,
    RTCRtpDecodingParameters,
    RTCRtpHeaderExtensionCapability,
    RTCRtpReceiveParameters,
    RTCRtpRtxParameters,
)
from aiortc.rtcrtpreceiver import (
    NackGenerator,
    RemoteStreamTrack,
    RTCRtpReceiver,
    RTCRtpSynchronizationSource,
    StreamStatistics,
    TimestampMapper,
)
from aiortc.rtp import (
    RTP_HISTORY_SIZE,
    AnyRtcpPacket,
    RtcpByePacket,
    RtcpDlrrInfo,
    RtcpPacket,
    RtcpRrPacket,
    RtcpSdesPacket,
    RtcpSenderInfo,
    RtcpSrPacket,
    RtcpXrPacket,
    RtpPacket,
    wrap_rtx,
)
from aiortc.stats import (
    RTCInboundRtpStreamStats,
    RTCRemoteOutboundRtpStreamStats,
    RTCStatsReport,
)
from aiortc.utils import uint16_add
from av.frame import Frame

from .codecs import ENCODER_CONFIG, CodecTestCase
from .utils import (
    ClosedDtlsTransport,
    asynctest,
    dummy_dtls_transport_pair,
    load,
    stats_of_type,
)

OPUS_CODEC = RTCRtpCodecParameters(
    mimeType="audio/opus", clockRate=48000, channels=2, payloadType=96
)
H264_CODEC = RTCRtpCodecParameters(
    mimeType="video/H264", clockRate=90000, payloadType=102
)
VP8_CODEC = RTCRtpCodecParameters(
    mimeType="video/VP8", clockRate=90000, payloadType=100
)


@contextlib.asynccontextmanager
async def create_receiver(kind: str) -> AsyncGenerator[RTCRtpReceiver, None]:
    async with dummy_dtls_transport_pair() as (local_transport, _):
        receiver = RTCRtpReceiver(kind, local_transport)
        assert receiver.transport == local_transport

        try:
            yield receiver
        finally:
            await receiver.stop()


def create_rtp_packets(
    count: int, seq: int = 0, payload: bytes = b""
) -> list[RtpPacket]:
    packets = []
    for i in range(count):
        packets.append(
            RtpPacket(
                payload_type=0,
                sequence_number=uint16_add(seq, i),
                ssrc=1234,
                timestamp=i * 160,
                payload=payload,
            )
        )
    return packets


def create_rtp_audio_packets(
    self: CodecTestCase, codec: RTCRtpCodecParameters, frames: int, seq: int = 0
) -> list[RtpPacket]:
    return encode_rtp_packets(
        self,
        codec=codec,
        frames=self.create_audio_frames(
            layout="stereo", sample_rate=48000, count=frames
        ),
        seq=seq,
    )


def create_rtp_video_packets(
    self: CodecTestCase,
    codec: RTCRtpCodecParameters,
    frames: int,
    seq: int = 0,
    keyframes: Sequence[int] = (),
) -> list[RtpPacket]:
    return encode_rtp_packets(
        self,
        codec=codec,
        frames=self.create_video_frames(width=640, height=480, count=frames),
        seq=seq,
        keyframes=keyframes,
    )


def encode_rtp_packets(
    self: CodecTestCase,
    codec: RTCRtpCodecParameters,
    frames: Sequence[Frame],
    seq: int,
    keyframes: Sequence[int] = (),
) -> list[RtpPacket]:
    encoder = get_encoder(codec)
    packets = []
    for i, frame in enumerate(frames):
        payloads, timestamp = encoder.encode(
            frame, config=ENCODER_CONFIG, force_keyframe=i in keyframes
        )
        self.assertEqual(len(payloads), 1)
        packet = RtpPacket(
            payload_type=codec.payloadType,
            sequence_number=seq,
            ssrc=1234,
            timestamp=timestamp,
        )
        packet.payload = payloads[0]
        packet.marker = 1
        packets.append(packet)

        seq = uint16_add(seq, 1)
    return packets


class NackGeneratorTest(TestCase):
    def test_no_loss(self) -> None:
        generator = NackGenerator()

        for packet in create_rtp_packets(20, 0):
            missed = generator.add(packet)
            self.assertEqual(missed, False)

        self.assertEqual(set(generator.missing), set())

    def test_with_loss(self) -> None:
        generator = NackGenerator()

        # receive packets: 0, <1 missing>, 2
        packets = create_rtp_packets(3, 0)
        missing = packets.pop(1)
        for packet in packets:
            missed = generator.add(packet)
            self.assertEqual(missed, packet.sequence_number == 2)

        self.assertEqual(set(generator.missing), set([1]))

        # late arrival
        missed = generator.add(missing)
        self.assertEqual(missed, False)
        self.assertEqual(set(generator.missing), set())

    def test_with_loss_truncate(self) -> None:
        generator = NackGenerator()
        size = RTP_HISTORY_SIZE
        packets = create_rtp_packets(2 * size + 3, 0)

        generator.add(packets[0])
        generator.add(packets[size + 1])
        self.assertEqual(set(generator.missing), set(range(1, size + 1)))

        generator.add(packets[2 * size + 2])
        self.assertEqual(set(generator.missing), set(range(size + 2, 2 * size + 2)))

    @patch("time.monotonic")
    def test_retry(self, mock_monotonic: MagicMock) -> None:
        generator = NackGenerator()

        # There is nothing to request before a packet is missing.
        mock_monotonic.return_value = 0.0
        self.assertFalse(generator.retry())
        packets = create_rtp_packets(5, 0)
        generator.add(packets[0])
        self.assertTrue(generator.add(packets[2]))

        # Another missing packet restarts the retry interval.
        mock_monotonic.return_value = 0.125
        self.assertFalse(generator.retry())
        self.assertTrue(generator.add(packets[4]))

        for now, retry, missing in [
            (0.25, False, {1, 3}),
            (0.375, True, {1, 3}),
            (0.5, False, {1, 3}),
            (0.625, True, {1, 3}),
            # A packet is no longer requested once it has been missing for a second.
            (1.125, True, {3}),
            (1.5, False, set()),
        ]:
            with self.subTest(now=now):
                mock_monotonic.return_value = now
                self.assertEqual(generator.retry(), retry)
                self.assertEqual(set(generator.missing), missing)


class StreamStatisticsTest(TestCase):
    def create_counter(self) -> StreamStatistics:
        return StreamStatistics(clockrate=8000)

    def test_bytes_received(self) -> None:
        counter = self.create_counter()

        # Receive 10 packets carrying a 160-byte payload.
        for packet in create_rtp_packets(10, 0, payload=b"\xd5" * 160):
            counter.add(packet)

        self.assertEqual(counter.bytes_received, 1600)
        self.assertEqual(counter.packets_received, 10)

    def test_bytes_received_padding_only(self) -> None:
        counter = self.create_counter()

        # Receive a packet which consists solely of padding.
        packet = RtpPacket.parse(load("rtp_only_padding.bin"))
        self.assertEqual(packet.padding_size, 224)
        counter.add(packet)

        # Check padding is not counted as payload bytes.
        self.assertEqual(counter.bytes_received, 0)
        self.assertEqual(counter.packets_received, 1)

    def test_no_loss(self) -> None:
        counter = self.create_counter()
        packets = create_rtp_packets(20, 0)

        # receive 10 packets
        for packet in packets[0:10]:
            counter.add(packet)

        self.assertEqual(counter.max_seq, 9)
        self.assertEqual(counter.packets_received, 10)
        self.assertEqual(counter.packets_lost, 0)
        self.assertEqual(counter.fraction_lost, 0)

        # receive 10 more packets
        for packet in packets[10:20]:
            counter.add(packet)

        self.assertEqual(counter.max_seq, 19)
        self.assertEqual(counter.packets_received, 20)
        self.assertEqual(counter.packets_lost, 0)
        self.assertEqual(counter.fraction_lost, 0)

    def test_no_loss_cycle(self) -> None:
        counter = self.create_counter()

        # receive 10 packets (with sequence cycle)
        for packet in create_rtp_packets(10, 65530):
            counter.add(packet)

        self.assertEqual(counter.max_seq, 3)
        self.assertEqual(counter.packets_received, 10)
        self.assertEqual(counter.packets_lost, 0)
        self.assertEqual(counter.fraction_lost, 0)

    def test_with_loss(self) -> None:
        counter = self.create_counter()
        packets = create_rtp_packets(20, 0)
        packets.pop(1)

        # receive 9 packets (one missing)
        for packet in packets[0:9]:
            counter.add(packet)

        self.assertEqual(counter.max_seq, 9)
        self.assertEqual(counter.packets_received, 9)
        self.assertEqual(counter.packets_lost, 1)
        self.assertEqual(counter.fraction_lost, 25)

        # receive 10 more packets
        for packet in packets[9:19]:
            counter.add(packet)

        self.assertEqual(counter.max_seq, 19)
        self.assertEqual(counter.packets_received, 19)
        self.assertEqual(counter.packets_lost, 1)
        self.assertEqual(counter.fraction_lost, 0)

    @patch("time.monotonic")
    def test_no_jitter(self, mock_monotonic: MagicMock) -> None:
        counter = self.create_counter()
        packets = create_rtp_packets(3, 0)

        mock_monotonic.return_value = 1531562330.00
        counter.add(packets[0])
        self.assertEqual(counter._jitter_q4, 0)
        self.assertEqual(counter.jitter, 0)

        mock_monotonic.return_value = 1531562330.02
        counter.add(packets[1])
        self.assertEqual(counter._jitter_q4, 0)
        self.assertEqual(counter.jitter, 0)

        mock_monotonic.return_value = 1531562330.04
        counter.add(packets[2])
        self.assertEqual(counter._jitter_q4, 0)
        self.assertEqual(counter.jitter, 0)

    @patch("time.monotonic")
    def test_with_jitter(self, mock_monotonic: MagicMock) -> None:
        counter = self.create_counter()
        packets = create_rtp_packets(3, 0)

        mock_monotonic.return_value = 1531562330.00
        counter.add(packets[0])
        self.assertEqual(counter._jitter_q4, 0)
        self.assertEqual(counter.jitter, 0)

        mock_monotonic.return_value = 1531562330.03
        counter.add(packets[1])
        self.assertEqual(counter._jitter_q4, 80)
        self.assertEqual(counter.jitter, 5)

        mock_monotonic.return_value = 1531562330.05
        counter.add(packets[2])
        self.assertEqual(counter._jitter_q4, 75)
        self.assertEqual(counter.jitter, 4)


class RTCRtpReceiverTest(CodecTestCase):
    def test_capabilities(self) -> None:
        # audio
        capabilities = RTCRtpReceiver.getCapabilities("audio")
        self.assertIsInstance(capabilities, RTCRtpCapabilities)
        self.assertEqual(
            capabilities.codecs,
            [
                RTCRtpCodecCapability(
                    mimeType="audio/opus", clockRate=48000, channels=2
                ),
                RTCRtpCodecCapability(
                    mimeType="audio/G722", clockRate=8000, channels=1
                ),
                RTCRtpCodecCapability(
                    mimeType="audio/PCMU", clockRate=8000, channels=1
                ),
                RTCRtpCodecCapability(
                    mimeType="audio/PCMA", clockRate=8000, channels=1
                ),
            ],
        )
        self.assertEqual(
            capabilities.headerExtensions,
            [
                RTCRtpHeaderExtensionCapability(
                    uri="urn:ietf:params:rtp-hdrext:sdes:mid"
                ),
                RTCRtpHeaderExtensionCapability(
                    uri="urn:ietf:params:rtp-hdrext:ssrc-audio-level"
                ),
            ],
        )

        # video
        capabilities = RTCRtpReceiver.getCapabilities("video")
        self.assertIsInstance(capabilities, RTCRtpCapabilities)
        self.assertEqual(
            capabilities.codecs,
            [
                RTCRtpCodecCapability(mimeType="video/VP8", clockRate=90000),
                RTCRtpCodecCapability(mimeType="video/rtx", clockRate=90000),
                RTCRtpCodecCapability(
                    mimeType="video/H264",
                    clockRate=90000,
                    parameters={
                        "level-asymmetry-allowed": "1",
                        "packetization-mode": "1",
                        "profile-level-id": "42001f",
                    },
                ),
                RTCRtpCodecCapability(
                    mimeType="video/H264",
                    clockRate=90000,
                    parameters={
                        "level-asymmetry-allowed": "1",
                        "packetization-mode": "1",
                        "profile-level-id": "42e01f",
                    },
                ),
            ],
        )
        self.assertEqual(
            capabilities.headerExtensions,
            [
                RTCRtpHeaderExtensionCapability(
                    uri="urn:ietf:params:rtp-hdrext:sdes:mid"
                ),
                RTCRtpHeaderExtensionCapability(
                    uri="http://www.webrtc.org/experiments/rtp-hdrext/abs-send-time"
                ),
            ],
        )

        # bogus
        with self.assertRaises(ValueError):
            RTCRtpReceiver.getCapabilities("bogus")

    @asynctest
    async def test_connection_error(self) -> None:
        """
        Close the underlying transport before the receiver.
        """
        async with create_receiver("audio") as receiver:
            receiver._track = RemoteStreamTrack(kind="audio")
            receiver._set_rtcp_ssrc(1234)

            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))

            # receive a packet to prime RTCP
            packet = RtpPacket.parse(load("rtp.bin"))
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # break connection
            await receiver.transport.stop()

            # give RTCP time to send a report
            await asyncio.sleep(2)

    @patch("aiortc.rtcrtpreceiver.logger.isEnabledFor")
    @asynctest
    async def test_log_debug(self, mock_is_enabled_for: MagicMock) -> None:
        mock_is_enabled_for.return_value = True

        async with create_receiver("audio"):
            pass

    @asynctest
    async def test_receive_after_stop(self) -> None:
        async with create_receiver("audio") as receiver:
            receiver._track = RemoteStreamTrack(kind="audio")
            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))
            await receiver.stop()

            # A stopped receiver is not registered again.
            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))
            self.assertEqual(receiver.transport._rtp_router.receivers, set())

    @asynctest
    async def test_stop_tasks(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")
            tasks = asyncio.all_tasks()

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))
            self.assertGreater(len(asyncio.all_tasks()), len(tasks))

            await receiver.stop()
            self.assertEqual(asyncio.all_tasks(), tasks)

    @asynctest
    async def test_rtp_and_rtcp(self) -> None:
        async with create_receiver("audio") as receiver:
            receiver._track = RemoteStreamTrack(kind="audio")
            self.assertEqual(receiver.track.readyState, "live")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))

            # receive RTP
            for i in range(10):
                packet = RtpPacket.parse(load("rtp.bin"))
                packet.sequence_number += i
                packet.timestamp += i * 160
                await receiver._handle_rtp_packet(packet, arrival_time_ms=i * 20)

            # receive RTCP SR
            for rtcp_packet in RtcpPacket.parse(load("rtcp_sr.bin")):
                await receiver._handle_rtcp_packet(rtcp_packet)

            # check stats
            report = await receiver.getStats()
            self.assertIsInstance(report, RTCStatsReport)
            self.assertEqual(
                sorted([s.type for s in report.values()]),
                ["inbound-rtp", "remote-outbound-rtp", "transport"],
            )

            [inbound_rtp] = stats_of_type(report, RTCInboundRtpStreamStats)
            self.assertEqual(inbound_rtp.packetsReceived, 10)
            self.assertEqual(inbound_rtp.bytesReceived, 1600)
            self.assertIsNone(inbound_rtp.framesDropped)

            # check sources
            sources = receiver.getSynchronizationSources()
            self.assertEqual(len(sources), 1)
            self.assertIsInstance(sources[0], RTCRtpSynchronizationSource)
            self.assertEqual(sources[0].source, 4028317929)

            # A wall clock step must not make the source look stale.
            later = sources[0].timestamp + datetime.timedelta(hours=1)
            with patch("aiortc.clock.current_datetime", return_value=later):
                self.assertEqual(len(receiver.getSynchronizationSources()), 1)

            # Sources expire 10 seconds after their last packet.
            with patch("time.monotonic", return_value=time.monotonic() + 11):
                self.assertEqual(receiver.getSynchronizationSources(), [])

            # check remote track
            frame = self.ensureIsInstance(await receiver.track.recv(), av.AudioFrame)
            self.assertEqual(frame.pts, 0)
            self.assertEqual(frame.sample_rate, 8000)
            self.assertEqual(frame.time_base, fractions.Fraction(1, 8000))

            frame = self.ensureIsInstance(await receiver.track.recv(), av.AudioFrame)
            self.assertEqual(frame.pts, 160)
            self.assertEqual(frame.sample_rate, 8000)
            self.assertEqual(frame.time_base, fractions.Fraction(1, 8000))

            # shutdown
            await receiver.stop()

            # read until end
            with self.assertRaises(MediaStreamError):
                while True:
                    await receiver.track.recv()
            self.assertEqual(receiver.track.readyState, "ended")

            # try reading again
            with self.assertRaises(MediaStreamError):
                await receiver.track.recv()

    @asynctest
    async def test_rtp_missing_video_packet(self) -> None:
        nacks = []
        pli = []

        async def mock_send_rtcp_nack(media_ssrc: int, lost: list[int]) -> None:
            nacks.append((media_ssrc, lost))

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append(media_ssrc)

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_nack = mock_send_rtcp_nack  # type: ignore
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # generate some packets
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=514)

            # receive RTP with a with a gap
            await receiver._handle_rtp_packet(packets[0], arrival_time_ms=0)
            await receiver._handle_rtp_packet(packets[513], arrival_time_ms=0)

            # check NACK was triggered
            lost_packets = list(range(513 - RTP_HISTORY_SIZE, 513))
            self.assertEqual(nacks[0], (1234, lost_packets))

            # check PLI was triggered
            self.assertEqual(pli, [1234])

    @asynctest
    async def test_rtp_lost_video_retransmission(self) -> None:
        nacks = []
        pli = []

        async def mock_send_rtcp_nack(media_ssrc: int, lost: list[int]) -> None:
            nacks.append((media_ssrc, lost))

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append(media_ssrc)

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_nack = mock_send_rtcp_nack  # type: ignore
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            packets = create_rtp_video_packets(
                self, codec=VP8_CODEC, frames=131, keyframes=[130]
            )

            # Packet 1 is lost, and so is its retransmission.
            with patch("time.monotonic", return_value=0):
                await receiver._handle_rtp_packet(packets[0], arrival_time_ms=0)
                await receiver._handle_rtp_packet(packets[2], arrival_time_ms=0)
                self.assertEqual(nacks, [(1234, [1])])
                for packet in packets[3:]:
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # The keyframe does not need packet 1, so there is no need for a PLI.
            self.assertEqual(pli, [])
            for packet in [packets[0], packets[130]]:
                frame = self.ensureIsInstance(
                    await receiver.track.recv(), av.VideoFrame
                )
                self.assertEqual(frame.pts, packet.timestamp)

    @asynctest
    async def test_rtp_late_video_packet(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # Packet 1 arrives late, completing the frames queued behind it.
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=4)
            for packet in [packets[0], packets[2], packets[3], packets[1]]:
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # Check all the frames are decoded.
            for packet in packets:
                frame = self.ensureIsInstance(
                    await receiver.track.recv(), av.VideoFrame
                )
                self.assertEqual(frame.pts, packet.timestamp)

    @asynctest
    async def test_rtp_silence_after_loss(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append(media_ssrc)

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # Packet 1 is lost, then the sender falls silent after a keyframe.
            packets = create_rtp_video_packets(
                self, codec=VP8_CODEC, frames=5, keyframes=[3]
            )
            with patch("time.monotonic", return_value=0.0):
                for packet in [packets[0]] + packets[2:]:
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            with patch("time.monotonic", return_value=1.0):
                await receiver._retry_feedback()

            # The frames are decoded from the keyframe, so there is no need for a PLI.
            for packet in [packets[0], packets[3], packets[4]]:
                frame = self.ensureIsInstance(
                    await receiver.track.recv(), av.VideoFrame
                )
                self.assertEqual(frame.pts, packet.timestamp)
            self.assertEqual(pli, [])

    @asynctest
    async def test_rtp_silence_after_loss_without_keyframe(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append((time.monotonic(), media_ssrc))

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # Packet 1 is lost, then the sender falls silent.
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=3)
            with patch("time.monotonic", return_value=0.0):
                for packet in [packets[0], packets[2]]:
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # A PLI is sent after 500 ms without a frame. It is repeated every second
            # until the sender has been silent for 5 seconds.
            for i in range(0, 80):
                with patch("time.monotonic", return_value=i / 8):
                    await receiver._retry_feedback()
            self.assertEqual(
                pli,
                [(0.5, 1234), (1.5, 1234), (2.5, 1234), (3.5, 1234), (4.5, 1234)],
            )

    @asynctest
    async def test_rtp_silence_with_padding(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append((time.monotonic(), media_ssrc))

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # The sender pauses after a complete frame, then only sends padding.
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=3)
            with patch("time.monotonic", return_value=0.0):
                await receiver._handle_rtp_packet(packets[0], arrival_time_ms=0)
            packets[1].payload = b""
            packets[1].marker = 0
            for i in range(0, 80):
                with patch("time.monotonic", return_value=i / 8):
                    packets[1].sequence_number = i + 1
                    await receiver._handle_rtp_packet(packets[1], arrival_time_ms=0)
                    await receiver._retry_feedback()
            self.assertEqual(pli, [])

            # A frame is lost before the next one, then padding follows again.
            packets[2].sequence_number = 82
            with patch("time.monotonic", return_value=10.0):
                await receiver._handle_rtp_packet(packets[2], arrival_time_ms=0)
            for i in range(80, 160):
                with patch("time.monotonic", return_value=i / 8):
                    packets[1].sequence_number = i + 3
                    await receiver._handle_rtp_packet(packets[1], arrival_time_ms=0)
                    await receiver._retry_feedback()
            self.assertEqual(pli, [(10.5 + i, 1234) for i in range(5)])

    @asynctest
    async def test_rtp_lost_start_of_keyframe(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append(media_ssrc)

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[H264_CODEC]))

            # Every frame is a keyframe, split into many packets.
            encoder = get_encoder(H264_CODEC)
            frames = []
            seq = 0
            for frame in self.create_video_frames(width=640, height=480, count=3):
                payloads, timestamp = encoder.encode(
                    frame,
                    config=EncoderConfig(max_payload_size=100),
                    force_keyframe=True,
                )
                self.assertGreater(len(payloads), 4)
                packets = []
                for payload in payloads:
                    packet = RtpPacket(
                        payload_type=H264_CODEC.payloadType,
                        sequence_number=seq,
                        ssrc=1234,
                        timestamp=timestamp,
                        payload=payload,
                    )
                    packets.append(packet)
                    seq += 1
                packets[-1].marker = 1
                frames.append(packets)

            # The parameter sets and the start of the second keyframe are lost.
            with patch("time.monotonic", return_value=0.0):
                for packet in frames[0] + frames[1][2:]:
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
                await receiver._retry_feedback()
            self.assertEqual(pli, [])
            with patch("time.monotonic", return_value=0.5):
                await receiver._retry_feedback()
            self.assertEqual(pli, [1234])

            # Decoding resumes at the third keyframe.
            for packet in frames[2]:
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
            for packets in [frames[0], frames[2]]:
                received = self.ensureIsInstance(
                    await receiver.track.recv(), av.VideoFrame
                )
                self.assertEqual(received.pts, packets[0].timestamp)

    @asynctest
    async def test_rtp_codec_change(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(
                RTCRtpReceiveParameters(codecs=[H264_CODEC, VP8_CODEC])
            )

            # The H.264 frame has no marker bit, so the VP8 keyframe completes it.
            packets: list[RtpPacket] = []
            for codec, frame in zip(
                [H264_CODEC, VP8_CODEC],
                self.create_video_frames(width=640, height=480, count=2),
            ):
                payloads, timestamp = get_encoder(codec).encode(
                    frame, config=ENCODER_CONFIG
                )
                for payload in payloads:
                    packets.append(
                        RtpPacket(
                            payload_type=codec.payloadType,
                            sequence_number=len(packets),
                            ssrc=1234,
                            timestamp=timestamp,
                            payload=payload,
                        )
                    )
            packets[-1].marker = 1
            for packet in packets:
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # Each frame is decoded with its own codec.
            for packet in [packets[0], packets[-1]]:
                received = self.ensureIsInstance(
                    await asyncio.wait_for(receiver.track.recv(), timeout=5),
                    av.VideoFrame,
                )
                self.assertEqual(received.pts, packet.timestamp)

    @asynctest
    async def test_rtp_padding_between_frames(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # Packet 1 is only padding, with the timestamp of the previous frame.
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=3)
            padding = RtpPacket(
                payload_type=VP8_CODEC.payloadType,
                sequence_number=1,
                ssrc=1234,
                timestamp=packets[0].timestamp,
            )
            packets[1].sequence_number = 2
            packets[2].sequence_number = 3
            for packet in [packets[0], padding, packets[1], packets[2]]:
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # The frames which follow the padding are decoded.
            for packet in packets:
                frame = self.ensureIsInstance(
                    await asyncio.wait_for(receiver.track.recv(), timeout=5),
                    av.VideoFrame,
                )
                self.assertEqual(frame.pts, packet.timestamp)

    @asynctest
    async def test_rtp_loss_around_keyframe(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append((time.monotonic(), media_ssrc))

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # Packets 1 and 3 are lost, before and after a keyframe.
            packets = create_rtp_video_packets(
                self, codec=VP8_CODEC, frames=6, keyframes=[2, 5]
            )
            with patch("time.monotonic", return_value=0.0):
                for packet in [packets[0], packets[2], packets[4]]:
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
            for now in [0.0, 0.5, 0.9, 1.1]:
                with patch("time.monotonic", return_value=now):
                    await receiver._retry_feedback()
            self.assertEqual(pli, [(0.5, 1234)])

            # Packet 4 is not decoded, as it references packet 3.
            await receiver._handle_rtp_packet(packets[5], arrival_time_ms=0)
            for packet in [packets[0], packets[2], packets[5]]:
                frame = self.ensureIsInstance(
                    await receiver.track.recv(), av.VideoFrame
                )
                self.assertEqual(frame.pts, packet.timestamp)

    @asynctest
    async def test_rtp_silence_after_retransmission(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append(media_ssrc)

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(
                RTCRtpReceiveParameters(
                    codecs=[
                        VP8_CODEC,
                        RTCRtpCodecParameters(
                            mimeType="video/rtx",
                            clockRate=90000,
                            payloadType=101,
                            parameters={"apt": 100},
                        ),
                    ],
                    encodings=[
                        RTCRtpDecodingParameters(
                            ssrc=1234,
                            payloadType=100,
                            rtx=RTCRtpRtxParameters(ssrc=2345),
                        )
                    ],
                )
            )

            # Packets 1 and 2 are lost, then the sender falls silent.
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=4)
            with patch("time.monotonic", return_value=0.0):
                for packet in [packets[0], packets[3]]:
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            with patch("time.monotonic", return_value=0.1):
                await receiver._retry_feedback()

            # Only packet 2 is retransmitted, which does not complete the frame.
            packet = wrap_rtx(
                packets[2], payload_type=101, sequence_number=0, ssrc=2345
            )
            with patch("time.monotonic", return_value=0.5):
                await receiver._handle_rtp_packet(packet, arrival_time_ms=500)

            with patch("time.monotonic", return_value=0.6):
                await receiver._retry_feedback()
            self.assertEqual(pli, [1234])

    @asynctest
    async def test_rtp_retry_nack(self) -> None:
        nacks = []

        async def mock_send_rtcp_nack(media_ssrc: int, lost: list[int]) -> None:
            nacks.append((media_ssrc, lost))

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_nack = mock_send_rtcp_nack  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=3)

            # Nothing is requested before a packet is received.
            await receiver._retry_feedback()
            self.assertEqual(nacks, [])

            # The missing packet is requested again by the feedback task.
            with (
                patch("aiortc.rtcrtpreceiver.FEEDBACK_CHECK_INTERVAL", 0.01),
                patch("aiortc.rtcrtpreceiver.NACK_RETRY_INTERVAL", 0.01),
            ):
                await receiver._handle_rtp_packet(packets[0], arrival_time_ms=0)
                await receiver._handle_rtp_packet(packets[2], arrival_time_ms=0)
                self.assertEqual(nacks, [(1234, [1])])
                await asyncio.sleep(0.3)
            self.assertGreater(len(nacks), 2)
            self.assertEqual(nacks, [(1234, [1])] * len(nacks))

            # Once the packet is received, it is no longer requested.
            await receiver._handle_rtp_packet(packets[1], arrival_time_ms=0)
            nacks.clear()
            with patch("time.monotonic", return_value=time.monotonic() + 0.5):
                await receiver._retry_feedback()
            self.assertEqual(nacks, [])

    @asynctest
    async def test_rtp_retry_nack_disabled(self) -> None:
        nacks = []

        async def mock_send_rtcp_nack(media_ssrc: int, lost: list[int]) -> None:
            nacks.append((media_ssrc, lost))

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_nack = mock_send_rtcp_nack  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=3)
            with patch("time.monotonic", return_value=0.0):
                await receiver._handle_rtp_packet(packets[0], arrival_time_ms=0)
                await receiver._handle_rtp_packet(packets[2], arrival_time_ms=0)
            self.assertEqual(nacks, [(1234, [1])])

            # A disabled receiver discards packets, so it does not request any.
            receiver._enabled = False
            with patch("time.monotonic", return_value=0.5):
                await receiver._retry_feedback()
            self.assertEqual(nacks, [(1234, [1])])

            # After a disconnect, there is nothing left to receive.
            receiver._enabled = True
            receiver._handle_disconnect()
            with patch("time.monotonic", return_value=0.5):
                await receiver._retry_feedback()
            self.assertEqual(nacks, [(1234, [1])])

    @asynctest
    async def test_rtp_retry_pli(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append((time.monotonic(), media_ssrc))

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # The stream does not start with a keyframe.
            packets = create_rtp_video_packets(
                self, codec=VP8_CODEC, frames=3, keyframes=[2]
            )
            with patch("time.monotonic", return_value=0.0):
                await receiver._handle_rtp_packet(packets[1], arrival_time_ms=0)
            self.assertEqual(pli, [(0.0, 1234)])

            # The start of a keyframe arrives.
            packets[2].marker = 0
            with patch("time.monotonic", return_value=0.75):
                await receiver._handle_rtp_packet(packets[2], arrival_time_ms=750)

            # The PLI is repeated if the keyframe is not complete after 200 ms.
            for now in [0.75, 1.0, 1.25, 1.5]:
                with patch("time.monotonic", return_value=now):
                    await receiver._retry_feedback()
            self.assertEqual(pli, [(0.0, 1234), (1.0, 1234)])

    @asynctest
    async def test_rtp_audio_decode_error(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append(media_ssrc)

        async with create_receiver("audio") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="audio")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[OPUS_CODEC]))

            # Generate some packets and corrupt the second frame.
            packets = create_rtp_audio_packets(self, codec=OPUS_CODEC, frames=8)
            packets[1].payload = b"junk"

            # The jitter buffer holds back four frames before passing one on.
            with self.assertLogs("aiortc.rtcrtpreceiver", level="WARNING") as cm:
                for packet in packets[0:7]:
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

                # The decoder skips the corrupt frame and keeps decoding.
                frame = self.ensureIsInstance(
                    await receiver.track.recv(), av.AudioFrame
                )
                self.assertEqual(frame.pts, packets[0].timestamp)
                frame = self.ensureIsInstance(
                    await receiver.track.recv(), av.AudioFrame
                )
                self.assertEqual(frame.pts, packets[2].timestamp)
            self.assertEqual(len(cm.output), 1)
            self.assertIn(
                "RTCRtpReceiver(audio) failed to decode opus frame", cm.output[0]
            )

            # Check no PLI is sent for audio.
            await receiver._handle_rtp_packet(packets[7], arrival_time_ms=0)
            self.assertEqual(pli, [])

    @asynctest
    async def test_rtp_video_decode_error(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append(media_ssrc)

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # Generate some packets and corrupt the second frame.
            packets = create_rtp_video_packets(
                self, codec=VP8_CODEC, frames=5, keyframes=[4]
            )
            packets[1].payload = b"\x10junk"

            # Each frame ends on its packet's marker bit, so it is decoded at once.
            with self.assertLogs("aiortc.rtcrtpreceiver", level="WARNING") as cm:
                for packet in packets[0:2]:
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
                frame = self.ensureIsInstance(
                    await receiver.track.recv(), av.VideoFrame
                )
                self.assertEqual(frame.pts, packets[0].timestamp)
                while not cm.output:
                    await asyncio.sleep(0.01)
            self.assertEqual(len(cm.output), 1)
            self.assertIn(
                "RTCRtpReceiver(video) failed to decode VP8 frame", cm.output[0]
            )

            # Check a PLI is sent once the decoder has reported the error.
            with patch("time.monotonic", return_value=0):
                for packet in packets[2:]:
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
            self.assertEqual(pli, [1234])

            # Check decoding resumes at the keyframe.
            frame = self.ensureIsInstance(await receiver.track.recv(), av.VideoFrame)
            self.assertEqual(frame.pts, packets[4].timestamp)

    @asynctest
    async def test_rtp_video_wait_for_keyframe(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append(media_ssrc)

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # The stream starts with delta frames, so PLIs are sent at most
            # every 200 ms.
            packets = create_rtp_video_packets(
                self, codec=VP8_CODEC, frames=6, keyframes=[4]
            )
            for packet, now in zip(packets[1:4], [0.0, 0.1, 0.2]):
                with patch("time.monotonic", return_value=now):
                    await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
            self.assertEqual(pli, [1234, 1234])
            [inbound_rtp] = stats_of_type(
                await receiver.getStats(), RTCInboundRtpStreamStats
            )
            self.assertEqual(inbound_rtp.framesDropped, 3)

            # Decoding starts at the keyframe.
            for packet in packets[4:]:
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
            for packet in packets[4:]:
                frame = self.ensureIsInstance(
                    await receiver.track.recv(), av.VideoFrame
                )
                self.assertEqual(frame.pts, packet.timestamp - packets[4].timestamp)
            self.assertEqual(pli, [1234, 1234])

    @asynctest
    async def test_rtp_empty_video_packet(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # receive RTP with empty payload
            packet = RtpPacket(payload_type=100)
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

    @asynctest
    async def test_rtp_inbound_stats(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._set_rtcp_ssrc(5678)
            receiver._track = RemoteStreamTrack(kind="video")
            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # Receive RTP with a gap, which sends a NACK.
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=3)
            await receiver._handle_rtp_packet(packets[0], arrival_time_ms=0)
            await receiver._handle_rtp_packet(packets[2], arrival_time_ms=0)

            # Check the stats before any RTCP SR.
            report = await receiver.getStats()
            [inbound_rtp] = stats_of_type(report, RTCInboundRtpStreamStats)
            self.assertEqual(inbound_rtp.trackIdentifier, receiver.track.id)
            self.assertEqual(inbound_rtp.nackCount, 1)
            self.assertIsNone(inbound_rtp.remoteId)

            # Receive an RTCP SR for the stream.
            sender_info = RtcpSenderInfo(
                ntp_timestamp=0, rtp_timestamp=0, packet_count=3, octet_count=0
            )
            await receiver._handle_rtcp_packet(
                RtcpSrPacket(ssrc=1234, sender_info=sender_info)
            )

            # Check the stats point to the remote outbound stream.
            report = await receiver.getStats()
            [inbound_rtp] = stats_of_type(report, RTCInboundRtpStreamStats)
            [remote_outbound_rtp] = stats_of_type(
                report, RTCRemoteOutboundRtpStreamStats
            )
            self.assertEqual(inbound_rtp.remoteId, remote_outbound_rtp.id)
            self.assertEqual(remote_outbound_rtp.localId, inbound_rtp.id)

    @patch("aiortc.rtcrtpreceiver.time")
    @asynctest
    async def test_rtp_jitter_stats(self, mock_time: MagicMock) -> None:
        async with create_receiver("audio") as receiver:
            receiver._track = RemoteStreamTrack(kind="audio")
            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))

            # Receive 20 ms packets, 30 ms then 20 ms apart.
            arrivals = [1531562330.00, 1531562330.03, 1531562330.05]
            for packet, arrival in zip(create_rtp_packets(3, 0), arrivals):
                mock_time.monotonic.return_value = arrival
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # Check the jitter of 4 timestamp units is reported in seconds.
            report = await receiver.getStats()
            [inbound_rtp] = stats_of_type(report, RTCInboundRtpStreamStats)
            self.assertEqual(inbound_rtp.jitter, 4 / 8000)

    @asynctest
    async def test_rtp_invalid_payload(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # receive RTP with unknown payload type
            packet = RtpPacket(payload_type=100, payload=b"\x80")
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

    @asynctest
    async def test_rtp_unknown_payload_type(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # receive RTP with unknown payload type
            packet = RtpPacket(payload_type=123)
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

    @asynctest
    async def test_rtp_disabled(self) -> None:
        async with create_receiver("audio") as receiver:
            self.assertEqual(receiver._enabled, True)
            receiver._track = RemoteStreamTrack(kind="audio")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))
            receiver._enabled = False
            self.assertEqual(receiver._enabled, False)

            # receive RTP while disabled.
            packet = RtpPacket(payload_type=0)
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # check stats
            report = await receiver.getStats()
            self.assertIsInstance(report, RTCStatsReport)
            self.assertEqual(
                sorted([s.type for s in report.values()]),
                ["transport"],
            )

    @asynctest
    async def test_rtp_rtx(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(
                RTCRtpReceiveParameters(
                    codecs=[
                        VP8_CODEC,
                        RTCRtpCodecParameters(
                            mimeType="video/rtx",
                            clockRate=90000,
                            payloadType=101,
                            parameters={"apt": 100},
                        ),
                    ],
                    encodings=[
                        RTCRtpDecodingParameters(
                            ssrc=1234,
                            payloadType=100,
                            rtx=RTCRtpRtxParameters(ssrc=2345),
                        )
                    ],
                )
            )

            # receive RTX with payload
            packet = RtpPacket(payload_type=101, ssrc=2345, payload=b"\x00\x00")
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # receive RTX without payload
            packet = RtpPacket(payload_type=101, ssrc=2345)
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

    @asynctest
    async def test_rtp_rtx_late(self) -> None:
        pli = []

        async def mock_send_rtcp_pli(media_ssrc: int) -> None:
            pli.append(media_ssrc)

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_pli = mock_send_rtcp_pli  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(
                RTCRtpReceiveParameters(
                    codecs=[
                        VP8_CODEC,
                        RTCRtpCodecParameters(
                            mimeType="video/rtx",
                            clockRate=90000,
                            payloadType=101,
                            parameters={"apt": 100},
                        ),
                    ],
                    encodings=[
                        RTCRtpDecodingParameters(
                            ssrc=1234,
                            payloadType=100,
                            rtx=RTCRtpRtxParameters(ssrc=2345),
                        )
                    ],
                )
            )

            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=111)
            for packet in packets:
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # A retransmission of packet 0 arrives far behind.
            packet = wrap_rtx(
                packets[0], payload_type=101, sequence_number=0, ssrc=2345
            )
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # Check it does not reset the jitter buffer.
            self.assertEqual(pli, [])

    @asynctest
    async def test_rtp_rtx_stats(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(
                RTCRtpReceiveParameters(
                    codecs=[
                        VP8_CODEC,
                        RTCRtpCodecParameters(
                            mimeType="video/rtx",
                            clockRate=90000,
                            payloadType=101,
                            parameters={"apt": 100},
                        ),
                    ],
                    encodings=[
                        RTCRtpDecodingParameters(
                            ssrc=1234,
                            payloadType=100,
                            rtx=RTCRtpRtxParameters(ssrc=2345),
                        )
                    ],
                )
            )

            # Receive media packets 0 and 2, packet 1 is missing.
            for seq in (0, 2):
                packet = RtpPacket(
                    payload_type=100,
                    sequence_number=seq,
                    ssrc=1234,
                    timestamp=seq * 3000,
                    payload=b"\xd5" * 10,
                )
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # Receive the missing packet as a retransmission on the RTX stream.
            packet = wrap_rtx(
                RtpPacket(
                    payload_type=100,
                    sequence_number=1,
                    ssrc=1234,
                    timestamp=3000,
                    payload=b"\xd5" * 10,
                ),
                payload_type=101,
                sequence_number=0,
                ssrc=2345,
            )
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # Check the retransmission counts towards the media stream.
            report = await receiver.getStats()
            inbound = stats_of_type(report, RTCInboundRtpStreamStats)
            self.assertEqual([s.ssrc for s in inbound], [1234])
            self.assertEqual(inbound[0].packetsReceived, 3)
            self.assertEqual(inbound[0].bytesReceived, 30)

    @asynctest
    async def test_rtp_ssrc_change_stats(self) -> None:
        async with create_receiver("audio") as receiver:
            receiver._track = RemoteStreamTrack(kind="audio")
            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))

            # Receive packets from two SSRCs.
            for ssrc in [1234, 5678]:
                packet = RtpPacket(payload_type=0, ssrc=ssrc)
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # Check each SSRC has its own stats.
            report = await receiver.getStats()
            inbound = stats_of_type(report, RTCInboundRtpStreamStats)
            self.assertEqual([s.ssrc for s in inbound], [1234, 5678])

    @asynctest
    async def test_rtp_rtx_unknown_ssrc(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(
                RTCRtpReceiveParameters(
                    codecs=[
                        VP8_CODEC,
                        RTCRtpCodecParameters(
                            mimeType="video/rtx",
                            clockRate=90000,
                            payloadType=101,
                            parameters={"apt": 100},
                        ),
                    ]
                )
            )

            # receive RTX with unknown SSRC
            packet = RtpPacket(payload_type=101, ssrc=1234)
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

    @asynctest
    async def test_rtcp_bye(self) -> None:
        async with create_receiver("audio") as receiver:
            receiver._track = RemoteStreamTrack(kind="audio")
            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))
            packets = create_rtp_packets(20, payload=bytes(160))

            # The source says goodbye, then resumes sending.
            for packet in packets[:10]:
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
            await receiver._handle_rtcp_packet(RtcpByePacket(sources=[1234]))
            for packet in packets[10:]:
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # The track delivers the frames from before and after the BYE.
            for i in range(15):
                frame = self.ensureIsInstance(
                    await receiver.track.recv(), av.AudioFrame
                )
                self.assertEqual(frame.pts, i * 160)
            self.assertEqual(receiver.track.readyState, "live")

    @asynctest
    async def test_rtcp_bye_stops_nack(self) -> None:
        nacks = []

        async def mock_send_rtcp_nack(media_ssrc: int, lost: list[int]) -> None:
            nacks.append((media_ssrc, lost))

        async with create_receiver("video") as receiver:
            receiver._send_rtcp_nack = mock_send_rtcp_nack  # type: ignore
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))
            packets = create_rtp_video_packets(self, codec=VP8_CODEC, frames=5)
            with patch("time.monotonic", return_value=0.0):
                await receiver._handle_rtp_packet(packets[0], arrival_time_ms=0)
                await receiver._handle_rtp_packet(packets[2], arrival_time_ms=0)
            self.assertEqual(nacks, [(1234, [1])])

            # A BYE from another source does not stop the requests.
            await receiver._handle_rtcp_packet(RtcpByePacket(sources=[2345]))
            with patch("time.monotonic", return_value=0.25):
                await receiver._retry_feedback()
            self.assertEqual(nacks, [(1234, [1])] * 2)

            # A BYE from the source does.
            nacks.clear()
            await receiver._handle_rtcp_packet(RtcpByePacket(sources=[1234]))
            with patch("time.monotonic", return_value=0.5):
                await receiver._retry_feedback()
            self.assertEqual(nacks, [])

            # If the source resumes, new losses are requested.
            with patch("time.monotonic", return_value=0.75):
                await receiver._handle_rtp_packet(packets[4], arrival_time_ms=0)
            self.assertEqual(nacks, [(1234, [3])])

    @patch("aiortc.rtcrtpreceiver.random")
    @asynctest
    async def test_rtcp_receiver_reports(self, mock_random: MagicMock) -> None:
        # Send RTCP every 0.5 seconds.
        mock_random.random.return_value = 0

        resume = asyncio.Event()
        sent: list[bytes] = []

        async def mock_send_rtcp(packets: list[AnyRtcpPacket]) -> None:
            sent.append(b"".join(bytes(packet) for packet in packets))
            # Hold the RTCP loop until the test resumes it.
            await resume.wait()

        async def wait_for_reports(count: int) -> None:
            while len(sent) < count:
                await asyncio.sleep(0.05)

        def reported_ssrcs(data: bytes) -> list[int]:
            # Each report is an RR followed by an SDES CNAME.
            rr, sdes = RtcpPacket.parse(data)
            assert isinstance(rr, RtcpRrPacket)
            self.assertEqual(rr.ssrc, 1234)
            self.assertEqual(sdes, RtcpSdesPacket.cname(1234, "some-cname"))
            return [report.ssrc for report in rr.reports]

        async with create_receiver("audio") as receiver:
            receiver._send_rtcp = mock_send_rtcp  # type: ignore
            receiver._set_rtcp_cname("some-cname")
            receiver._set_rtcp_ssrc(1234)
            receiver._track = RemoteStreamTrack(kind="audio")
            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))

            # Receive packets from more sources than one RR packet can report.
            for ssrc in range(1, 33):
                packet = RtpPacket(payload_type=0, ssrc=ssrc)
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)

            # Check only 31 sources are reported.
            await asyncio.wait_for(wait_for_reports(1), timeout=2)
            self.assertEqual(reported_ssrcs(sent[0]), list(range(1, 32)))

            # Receive packets from all the sources again, while the report is sent.
            for ssrc in range(1, 33):
                packet = RtpPacket(payload_type=0, sequence_number=1, ssrc=ssrc)
                await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
            resume.set()

            # Check the source left out is reported first, then the rest.
            await asyncio.wait_for(wait_for_reports(3), timeout=2)
            self.assertEqual(
                [reported_ssrcs(data) for data in sent[1:]],
                [[32] + list(range(1, 31)), [31]],
            )

            # Check an empty RR is sent once no source is heard.
            await asyncio.wait_for(wait_for_reports(4), timeout=2)
            self.assertEqual(reported_ssrcs(sent[3]), [])

    @patch("aiortc.rtcrtpreceiver.clock.current_ntp_time")
    @patch("aiortc.rtcrtpreceiver.random")
    @patch("aiortc.rtcrtpreceiver.time")
    @asynctest
    async def test_rtcp_round_trip_time(
        self,
        mock_time: MagicMock,
        mock_random: MagicMock,
        mock_current_ntp_time: MagicMock,
    ) -> None:
        # Send RTCP every 0.5 seconds, with local and NTP times chosen by the test.
        mock_random.random.return_value = 0
        resume = asyncio.Event()
        sent: list[list[AnyRtcpPacket]] = []

        async def mock_send_rtcp(packets: list[AnyRtcpPacket]) -> None:
            sent.append(packets)
            # Hold the RTCP loop until the test resumes it.
            await resume.wait()
            resume.clear()

        async def next_report(at: float, lrr: int) -> list[AnyRtcpPacket]:
            # The middle 32 bits of the NTP timestamp identify the request.
            count = len(sent)
            mock_time.monotonic.return_value = at
            mock_current_ntp_time.return_value = lrr << 16
            resume.set()
            while len(sent) == count:
                await asyncio.sleep(0.05)
            return sent[-1]

        async def receive_rtp(sequence_number: int) -> None:
            await receiver._handle_rtp_packet(
                RtpPacket(payload_type=0, sequence_number=sequence_number, ssrc=5678),
                arrival_time_ms=0,
            )

        async def receive_answer(
            at: float, dlrr: list[RtcpDlrrInfo]
        ) -> RTCRemoteOutboundRtpStreamStats:
            # Receive an SR with a DLRR block at the given time.
            mock_time.monotonic.return_value = at
            sender_info = RtcpSenderInfo(
                ntp_timestamp=0, rtp_timestamp=0, packet_count=0, octet_count=0
            )
            for packet in (
                RtcpSrPacket(ssrc=5678, sender_info=sender_info),
                RtcpXrPacket(ssrc=5678, dlrr=dlrr),
            ):
                await receiver._handle_rtcp_packet(packet)
            [remote_outbound] = stats_of_type(
                await receiver.getStats(), RTCRemoteOutboundRtpStreamStats
            )
            return remote_outbound

        async with create_receiver("audio") as receiver:
            receiver._rcvr_rtt = True
            receiver._send_rtcp = mock_send_rtcp  # type: ignore
            receiver._set_rtcp_ssrc(1234)
            receiver._track = RemoteStreamTrack(kind="audio")
            mock_time.monotonic.return_value = 0.0
            await receiver.receive(RTCRtpReceiveParameters(codecs=[PCMU_CODEC]))

            # Check the round-trip time is not requested before media arrives.
            [report] = await next_report(0.5, lrr=1)
            self.assertIsInstance(report, RtcpRrPacket)

            # Check an answer is ignored before there are any statistics to update.
            await receiver._handle_rtcp_packet(
                RtcpXrPacket(ssrc=5678, dlrr=[RtcpDlrrInfo(ssrc=1234, lrr=1, dlrr=1)])
            )

            # Check the round-trip time is requested once media arrives.
            for at, lrr in [(1.0, 2), (2.0, 3)]:
                await receive_rtp(lrr)
                report, xr = await next_report(at, lrr=lrr)
                self.assertIsInstance(report, RtcpRrPacket)
                self.assertEqual(xr, RtcpXrPacket(ssrc=1234, ntp_timestamp=lrr << 16))

            # Check the answers to both requests are used, after a 0.5 second delay.
            for at, dlrr, rtt, total, measurements in [
                (2.0, [RtcpDlrrInfo(ssrc=1234, lrr=2, dlrr=32768)], 0.5, 0.5, 1),
                (2.75, [RtcpDlrrInfo(ssrc=1234, lrr=3, dlrr=32768)], 0.25, 0.75, 2),
                # A repeated answer is only counted once.
                (2.75, [RtcpDlrrInfo(ssrc=1234, lrr=3, dlrr=32768)] * 2, 0.25, 1.0, 3),
                # There is no answer.
                (2.75, [], None, 1.0, 3),
                # There is no delay, so this is not a measurement.
                (2.75, [RtcpDlrrInfo(ssrc=1234, lrr=3, dlrr=0)], None, 1.0, 3),
                # The delay exceeds the time since the request.
                (2.75, [RtcpDlrrInfo(ssrc=1234, lrr=3, dlrr=65536)], None, 1.0, 3),
                # This answers another receiver.
                (2.75, [RtcpDlrrInfo(ssrc=2345, lrr=3, dlrr=32768)], None, 1.0, 3),
                # This does not answer any request.
                (2.75, [RtcpDlrrInfo(ssrc=1234, lrr=4, dlrr=32768)], None, 1.0, 3),
            ]:
                with self.subTest(at=at, dlrr=dlrr):
                    stats = await receive_answer(at, dlrr)
                    self.assertEqual(stats.roundTripTime, rtt)
                    self.assertEqual(stats.totalRoundTripTime, total)
                    self.assertEqual(stats.roundTripTimeMeasurements, measurements)

            # Check an answer to an old request is ignored.
            await receive_rtp(4)
            await next_report(11.5, lrr=5)
            for lrr, rtt in [(2, None), (3, 9.0)]:
                with self.subTest(lrr=lrr):
                    stats = await receive_answer(
                        11.5, [RtcpDlrrInfo(ssrc=1234, lrr=lrr, dlrr=32768)]
                    )
                    self.assertEqual(stats.roundTripTime, rtt)

            # Check there are no more requests once they are disabled.
            receiver._rcvr_rtt = False
            await receive_rtp(5)
            [report] = await next_report(12.0, lrr=6)
            self.assertIsInstance(report, RtcpRrPacket)
            resume.set()

    @asynctest
    async def test_send_rtcp_nack(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._set_rtcp_ssrc(1234)
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # send RTCP feedback NACK
            await receiver._send_rtcp_nack(5678, [7654])

    @asynctest
    async def test_send_rtcp_pli(self) -> None:
        async with create_receiver("video") as receiver:
            receiver._set_rtcp_ssrc(1234)
            receiver._track = RemoteStreamTrack(kind="video")

            await receiver.receive(RTCRtpReceiveParameters(codecs=[VP8_CODEC]))

            # send RTCP feedback PLI
            await receiver._send_rtcp_pli(5678)

    def test_invalid_dtls_transport_state(self) -> None:
        dtlsTransport = ClosedDtlsTransport()
        with self.assertRaises(InvalidStateError):
            RTCRtpReceiver("audio", dtlsTransport)  # type: ignore


class TimestampMapperTest(TestCase):
    def test_simple(self) -> None:
        mapper = TimestampMapper()
        self.assertEqual(mapper.map(1000), 0)
        self.assertEqual(mapper.map(1001), 1)
        self.assertEqual(mapper.map(1003), 3)
        self.assertEqual(mapper.map(1004), 4)
        self.assertEqual(mapper.map(1010), 10)

    def test_wrap(self) -> None:
        mapper = TimestampMapper()
        self.assertEqual(mapper.map(4294967293), 0)
        self.assertEqual(mapper.map(4294967294), 1)
        self.assertEqual(mapper.map(4294967295), 2)
        self.assertEqual(mapper.map(0), 3)
        self.assertEqual(mapper.map(1), 4)
