import asyncio
import fractions
import itertools
from struct import pack
from unittest.mock import MagicMock, patch

from aiortc import MediaStreamTrack
from aiortc.codecs import HEADER_EXTENSIONS, PCMA_CODEC, PCMU_CODEC
from aiortc.codecs.base import PACKET_MAX, VIDEO_MAX_DATAGRAM_LENGTH
from aiortc.codecs.h264 import FU_A_HEADER_SIZE
from aiortc.exceptions import InvalidStateError
from aiortc.mediastreams import (
    VIDEO_TIME_BASE,
    AudioStreamTrack,
    MediaStreamError,
    VideoStreamTrack,
)
from aiortc.rtcdtlstransport import SRTP_AES128_CM_SHA1_80
from aiortc.rtcrtpparameters import (
    RTCRtcpParameters,
    RTCRtpCapabilities,
    RTCRtpCodecCapability,
    RTCRtpCodecParameters,
    RTCRtpHeaderExtensionCapability,
    RTCRtpSendParameters,
)
from aiortc.rtcrtpsender import RTCEncodedFrame, RTCRtpSender, RtpTimeline
from aiortc.rtp import (
    RTCP_PSFB_APP,
    RTCP_PSFB_FIR,
    RTCP_PSFB_PLI,
    RTCP_RTPFB_NACK,
    RTP_HISTORY_SIZE,
    AnyRtcpPacket,
    RtcpByePacket,
    RtcpPsfbPacket,
    RtcpReceiverInfo,
    RtcpRrPacket,
    RtcpRtpfbPacket,
    RtcpSdesPacket,
    RtcpSenderInfo,
    RtcpSrPacket,
    RtpPacket,
    is_rtcp,
    pack_remb_fci,
)
from aiortc.stats import (
    RTCOutboundRtpStreamStats,
    RTCRemoteInboundRtpStreamStats,
    RTCStatsReport,
)
from aiortc.utils import uint16_add, uint32_add
from av import AudioFrame
from av.packet import Packet

from tests.test_mediastreams import VideoPacketStreamTrack

from .utils import (
    ClosedDtlsTransport,
    TestCase,
    asynctest,
    dummy_dtls_transport_pair,
    stats_of_type,
)

VP8_CODEC = RTCRtpCodecParameters(
    mimeType="video/VP8", clockRate=90000, payloadType=100
)

VP8_RTX_CODEC = RTCRtpCodecParameters(
    mimeType="video/rtx", clockRate=90000, payloadType=101, parameters={"apt": 100}
)

H264_CODEC = RTCRtpCodecParameters(
    mimeType="video/H264", clockRate=90000, payloadType=98
)

OPUS_CODEC = RTCRtpCodecParameters(
    mimeType="audio/opus", clockRate=48000, channels=2, payloadType=96
)


class BuggyStreamTrack(MediaStreamTrack):
    kind = "audio"

    async def recv(self) -> None:
        raise Exception("I'm a buggy track!")


class StereoAudioStreamTrack(MediaStreamTrack):
    """
    A dummy audio track which reads silence in stereo at 44.1kHz.
    """

    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        self._timestamp = 0

    async def recv(self) -> AudioFrame:
        await asyncio.sleep(0.02)
        frame = AudioFrame(format="s16", layout="stereo", samples=882)
        for p in frame.planes:
            p.update(bytes(p.buffer_size))
        frame.pts = self._timestamp
        frame.sample_rate = 44100
        frame.time_base = fractions.Fraction(1, 44100)
        self._timestamp += 882
        return frame


def timestamp_steps(timestamps: list[int]) -> list[int]:
    """
    Return the steps between consecutive RTP timestamps.
    """
    return [uint32_add(b, -a) for a, b in zip(timestamps, timestamps[1:])]


class RTCRtpSenderTest(TestCase):
    def test_capabilities(self) -> None:
        # audio
        capabilities = RTCRtpSender.getCapabilities("audio")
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
        capabilities = RTCRtpSender.getCapabilities("video")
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
            RTCRtpSender.getCapabilities("bogus")

    @asynctest
    async def test_construct(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender("audio", local_transport)
            self.assertEqual(sender.kind, "audio")
            self.assertEqual(sender.transport, local_transport)

    def test_construct_invalid_dtls_transport_state(self) -> None:
        dtlsTransport = ClosedDtlsTransport()
        with self.assertRaises(InvalidStateError):
            RTCRtpSender("audio", dtlsTransport)  # type: ignore

    @asynctest
    async def test_connection_error(self) -> None:
        """
        Close the underlying transport before the sender.
        """
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "audio")

            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))

            await local_transport.stop()

    @asynctest
    async def test_handle_rtcp_nack(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "video")

            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # receive RTCP feedback NACK
            packet = RtcpRtpfbPacket(
                fmt=RTCP_RTPFB_NACK, ssrc=1234, media_ssrc=sender._ssrc
            )
            packet.lost.append(7654)
            await sender._handle_rtcp_packet(packet)

            # Check the NACK is counted.
            report = await sender.getStats()
            [outbound_rtp] = stats_of_type(report, RTCOutboundRtpStreamStats)
            self.assertEqual(outbound_rtp.nackCount, 1)

            # clean shutdown
            await sender.stop()

    @asynctest
    async def test_handle_rtcp_nack_budget(self) -> None:
        """
        Retransmissions requested by NACKs do not outnumber the packets sent.
        """
        frames: asyncio.Queue[int] = asyncio.Queue()
        rtp: list[RtpPacket] = []

        async def mock_next_encoded_frame(
            codec: RTCRtpCodecParameters, track: MediaStreamTrack
        ) -> RTCEncodedFrame:
            # Send a frame of the given number of packets, once the test asks.
            count = await frames.get()
            return RTCEncodedFrame([b"a"] * count, 3000, None)

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                rtp.append(RtpPacket.parse(data))

        async def send_frame(count: int) -> list[int]:
            total = len(rtp) + count
            await frames.put(count)
            while len(rtp) < total:
                await asyncio.sleep(0.01)
            return [packet.sequence_number for packet in rtp[-count:]]

        async def nack(lost: list[int]) -> int:
            count = len(rtp)
            await sender._handle_rtcp_packet(
                RtcpRtpfbPacket(
                    fmt=RTCP_RTPFB_NACK,
                    ssrc=1234,
                    media_ssrc=sender._ssrc,
                    lost=lost,
                )
            )
            return len(rtp) - count

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            sender._next_encoded_frame = mock_next_encoded_frame  # type: ignore
            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # Send 3 packets, then check a NACK naming them over and over only
            # gets 3 retransmissions, and the next NACK gets none.
            sent = await send_frame(3)
            self.assertEqual(await nack(sent * 100), 3)
            self.assertEqual(await nack(sent), 0)

            # Send 600 packets, then check the budget is capped to the history.
            sent = await send_frame(600)
            self.assertEqual(await nack(sent * 2), RTP_HISTORY_SIZE)
            self.assertEqual(await nack(sent), 0)

            # Send 1 packet, then check a NACK for packets which are no longer
            # in the history does not use up the budget.
            sent = await send_frame(1)
            self.assertEqual(await nack([uint16_add(sent[0], -RTP_HISTORY_SIZE)]), 0)
            self.assertEqual(await nack(sent), 1)

            await sender.stop()

    @asynctest
    async def test_handle_rtcp_pli(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "video")

            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # receive RTCP feedback PLI
            packet = RtcpPsfbPacket(
                fmt=RTCP_PSFB_PLI, ssrc=1234, media_ssrc=sender._ssrc
            )
            await sender._handle_rtcp_packet(packet)

            # clean shutdown
            await sender.stop()

    @asynctest
    async def test_handle_rtcp_fir(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "video")

            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # receive RTCP feedback FIR
            packet = RtcpPsfbPacket(
                fmt=RTCP_PSFB_FIR, ssrc=1234, media_ssrc=sender._ssrc
            )
            await sender._handle_rtcp_packet(packet)

            # clean shutdown
            await sender.stop()

    @asynctest
    async def test_handle_rtcp_remb(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "video")

            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # receive RTCP feedback REMB
            packet = RtcpPsfbPacket(
                fmt=RTCP_PSFB_APP,
                ssrc=1234,
                media_ssrc=0,
                fci=pack_remb_fci(4160000, [sender._ssrc]),
            )
            await sender._handle_rtcp_packet(packet)

            # receive RTCP feedback REMB (malformed)
            packet = RtcpPsfbPacket(
                fmt=RTCP_PSFB_APP, ssrc=1234, media_ssrc=0, fci=b"JUNK"
            )
            await sender._handle_rtcp_packet(packet)

            # clean shutdown
            await sender.stop()

    @asynctest
    async def test_handle_rtcp_rr(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "video")

            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # receive RTCP RR
            packet = RtcpRrPacket(
                ssrc=1234,
                reports=[
                    RtcpReceiverInfo(
                        ssrc=sender._ssrc,
                        fraction_lost=64,
                        packets_lost=0,
                        highest_sequence=630,
                        jitter=1906,
                        lsr=0,
                        dlsr=0,
                    )
                ],
            )
            await sender._handle_rtcp_packet(packet)

            # check stats
            report = await sender.getStats()
            self.assertIsInstance(report, RTCStatsReport)
            self.assertEqual(
                sorted([s.type for s in report.values()]),
                ["outbound-rtp", "remote-inbound-rtp", "transport"],
            )

            # Check the remote inbound stream is the one being sent.
            [remote_inbound] = stats_of_type(report, RTCRemoteInboundRtpStreamStats)
            self.assertEqual(remote_inbound.ssrc, sender._ssrc)

            # Check the jitter of 1906 timestamp units is reported in seconds.
            self.assertEqual(remote_inbound.jitter, 1906 / 90000)

            # Check the fixed point fraction lost is reported between 0 and 1.
            self.assertEqual(remote_inbound.fractionLost, 0.25)

            # Check there is no round trip time, as the RR echoes no sender report.
            self.assertIsNone(remote_inbound.roundTripTime)

            # Check the local and remote stats point to each other.
            [outbound_rtp] = stats_of_type(report, RTCOutboundRtpStreamStats)
            self.assertEqual(outbound_rtp.remoteId, remote_inbound.id)
            self.assertEqual(remote_inbound.localId, outbound_rtp.id)

            # clean shutdown
            await sender.stop()

    @patch("aiortc.rtcrtpsender.logger.isEnabledFor")
    @asynctest
    async def test_log_debug(self, mock_is_enabled_for: MagicMock) -> None:
        mock_is_enabled_for.return_value = True

        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # clean shutdown
            await sender.stop()

    @asynctest
    async def test_send_after_stop(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))
            await sender.stop()

            # A stopped sender is not registered again.
            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))
            self.assertEqual(local_transport._rtp_router.senders, {})

    @asynctest
    async def test_send_codec_change(self) -> None:
        """
        A codec of the same clock rate is sent on the same RTP stream, whose
        timestamps carry on.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))
            packets = [await queue.get() for _ in range(3)]

            await sender.send(RTCRtpSendParameters(codecs=[PCMA_CODEC]))
            while packets[-1].payload_type != PCMA_CODEC.payloadType:
                packets.append(await asyncio.wait_for(queue.get(), 1))
            packets.append(await queue.get())

            self.assertEqual({packet.ssrc for packet in packets}, {sender._ssrc})

            # Each frame lasts 160 ticks, the switch may add the elapsed time.
            steps = timestamp_steps([packet.timestamp for packet in packets])
            self.assertTrue(all(160 <= step < 8000 for step in steps), steps)

            await sender.stop()

    @asynctest
    async def test_send_codec_change_clock_rate(self) -> None:
        """
        A codec of another clock rate is sent on the same RTP stream, with
        timestamps at its own clock rate.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))
            packet = await queue.get()
            ssrc = sender._ssrc

            await sender.send(RTCRtpSendParameters(codecs=[OPUS_CODEC]))
            while packet.payload_type != OPUS_CODEC.payloadType:
                self.assertEqual(packet.ssrc, ssrc)
                packet = await asyncio.wait_for(queue.get(), 1)

            self.assertEqual(packet.ssrc, ssrc)

            # The Opus encoder sends 20ms frames at 48kHz.
            next_packet = await queue.get()
            self.assertEqual(
                timestamp_steps([packet.timestamp, next_packet.timestamp]), [960]
            )

            await sender.stop()

    @asynctest
    async def test_send_codec_change_while_encoding(self) -> None:
        """
        A frame encoded with the previous codec is not sent.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        timestamps = itertools.count(step=160)

        async def mock_next_encoded_frame(
            codec: RTCRtpCodecParameters, track: MediaStreamTrack
        ) -> RTCEncodedFrame:
            await asyncio.sleep(0.02)
            if codec == PCMU_CODEC:
                await sender.send(RTCRtpSendParameters(codecs=[PCMA_CODEC]))
            return RTCEncodedFrame([b"a"], next(timestamps), None)

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            sender._next_encoded_frame = mock_next_encoded_frame  # type: ignore
            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))

            packet = await queue.get()
            self.assertEqual(packet.payload_type, PCMA_CODEC.payloadType)

            await sender.stop()

    @asynctest
    async def test_send_keyframe(self) -> None:
        """
        Ask for a keyframe.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "video")

            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # wait for one packet to be transmitted, and ask for keyframe
            await queue.get()
            sender._send_keyframe()

            # wait for packet to be transmitted, then shutdown
            await asyncio.sleep(0.1)
            await sender.stop()

    @asynctest
    async def test_handle_encoded_packet(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoPacketStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "video")

            await sender.send(RTCRtpSendParameters(codecs=[H264_CODEC]))

            # wait for cleanup
            await asyncio.sleep(0.1)
            await sender.stop()

    @asynctest
    async def test_retransmit(self) -> None:
        """
        Ask for an RTP packet retransmission.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            sender._ssrc = 1234
            self.assertEqual(sender.kind, "video")

            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # wait for one packet to be transmitted, and ask to retransmit
            packet = await queue.get()
            await sender._retransmit(packet.sequence_number)

            # wait for packet to be retransmitted, then shutdown
            await asyncio.sleep(0.1)
            await sender.stop()

            # check packet was retransmitted
            found_rtx = None
            while not queue.empty():
                queue_packet = queue.get_nowait()
                if queue_packet.sequence_number == packet.sequence_number:
                    found_rtx = queue_packet
                    break
            self.assertIsNotNone(found_rtx)
            self.assertEqual(found_rtx.payload_type, 100)
            self.assertEqual(found_rtx.ssrc, 1234)

    @asynctest
    async def test_retransmit_with_rtx(self) -> None:
        """
        Ask for an RTP packet retransmission.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()
        sent: list[RtpPacket] = []

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                sent.append(RtpPacket.parse(data))
                await queue.put(sent[-1])

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            sender._ssrc = 1234
            sender._rtx_ssrc = 2345
            self.assertEqual(sender.kind, "video")

            await sender.send(
                RTCRtpSendParameters(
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

            # wait for one packet to be transmitted, and ask to retransmit
            packet = await queue.get()
            await sender._retransmit(packet.sequence_number)

            # wait for packet to be retransmitted, then shutdown
            await asyncio.sleep(0.1)
            await sender.stop()

            # check packet was retransmitted
            found_rtx = None
            while not queue.empty():
                queue_packet = queue.get_nowait()
                if queue_packet.payload_type == 101:
                    found_rtx = queue_packet
                    break
            self.assertIsNotNone(found_rtx)
            self.assertEqual(found_rtx.payload_type, 101)
            self.assertEqual(found_rtx.ssrc, 2345)
            self.assertEqual(found_rtx.payload[0:2], pack("!H", packet.sequence_number))

            # Check the retransmission counts towards the stream, without the
            # original sequence number.
            report = await sender.getStats()
            [outbound_rtp] = stats_of_type(report, RTCOutboundRtpStreamStats)
            self.assertEqual(outbound_rtp.packetsSent, len(sent))
            self.assertEqual(
                outbound_rtp.bytesSent,
                sum(len(p.payload) - (2 if p.ssrc == 2345 else 0) for p in sent),
            )

    @patch("aiortc.rtcrtpsender.clock.current_ntp_time")
    @patch("aiortc.rtcrtpsender.random")
    @patch("aiortc.rtcrtpsender.time")
    @asynctest
    async def test_rtcp_sender_reports(
        self,
        mock_time: MagicMock,
        mock_random: MagicMock,
        mock_current_ntp_time: MagicMock,
    ) -> None:
        """
        An SR is only sent if data was sent since the report before last, and
        describes the time at which it is sent.
        """
        # Send RTCP every 0.5 seconds, with local and NTP times chosen by the test.
        mock_random.random.return_value = 0
        second = 1 << 32
        start = 3_900_000_000 * second
        now = [0.0]
        step = [0]
        mock_current_ntp_time.side_effect = lambda: (
            start + round((now[0] + step[0]) * second)
        )
        mock_time.monotonic.side_effect = lambda: now[0]

        connected = True
        frame_ready = asyncio.Event()
        resume = asyncio.Event()
        rtcp: list[list[AnyRtcpPacket]] = []
        rtp: list[RtpPacket] = []

        async def mock_next_encoded_frame(
            codec: RTCRtpCodecParameters, track: MediaStreamTrack
        ) -> RTCEncodedFrame:
            # Send a single frame, once the test allows it.
            await frame_ready.wait()
            frame_ready.clear()
            return RTCEncodedFrame([b"a"], 3000, None)

        async def mock_send_rtcp(packets: list[AnyRtcpPacket]) -> None:
            if not isinstance(packets[0], RtcpByePacket):
                rtcp.append(packets)
                # Hold the RTCP loop until the test resumes it.
                await resume.wait()
                resume.clear()

        async def mock_send_rtp(data: bytes) -> None:
            if not connected:
                raise ConnectionError
            if not is_rtcp(data):
                rtp.append(RtpPacket.parse(data))

        async def wait_for(items: list, count: int) -> None:
            while len(items) < count:
                await asyncio.sleep(0.05)

        def check_report(packets: list[AnyRtcpPacket]) -> AnyRtcpPacket:
            # Each report is an SR or RR followed by an SDES CNAME.
            report, sdes = packets
            self.assertEqual(sdes, RtcpSdesPacket.cname(sender._ssrc, "some-cname"))
            return report

        async def next_report(at: float) -> AnyRtcpPacket:
            # Resume the RTCP loop, so it sends its next report at the given time.
            count = len(rtcp)
            now[0] = at
            resume.set()
            await asyncio.wait_for(wait_for(rtcp, count + 1), timeout=2)
            return check_report(rtcp[-1])

        def sender_info(at: float, count: int) -> RtcpSenderInfo:
            # The packet was sent at time 0, so its RTP timestamp is extrapolated.
            return RtcpSenderInfo(
                ntp_timestamp=start + round((at + step[0]) * second),
                rtp_timestamp=uint32_add(rtp[0].timestamp, round(at * 90000)),
                packet_count=count,
                octet_count=count,
            )

        async def answer(report: RtcpSrPacket) -> None:
            # Receive an RR answering the given SR, 1/65536 second after it.
            await sender._handle_rtcp_packet(
                RtcpRrPacket(
                    ssrc=1234,
                    reports=[
                        RtcpReceiverInfo(
                            ssrc=sender._ssrc,
                            fraction_lost=0,
                            packets_lost=0,
                            highest_sequence=rtp[0].sequence_number,
                            jitter=0,
                            lsr=(report.sender_info.ntp_timestamp >> 16) & 0xFFFFFFFF,
                            dlsr=1,
                        )
                    ],
                )
            )

        async def round_trip_time() -> float | None:
            report = await sender.getStats()
            [remote_inbound] = stats_of_type(report, RTCRemoteInboundRtpStreamStats)
            return remote_inbound.roundTripTime

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            sender._next_encoded_frame = mock_next_encoded_frame  # type: ignore
            sender._send_rtcp = mock_send_rtcp  # type: ignore
            await sender.send(
                RTCRtpSendParameters(
                    codecs=[VP8_CODEC], rtcp=RTCRtcpParameters(cname="some-cname")
                )
            )

            # Check an empty RR is sent before any data.
            await asyncio.wait_for(wait_for(rtcp, 1), timeout=2)
            self.assertEqual(check_report(rtcp[0]), RtcpRrPacket(ssrc=sender._ssrc))

            # Send a packet at time 0.
            frame_ready.set()
            await asyncio.wait_for(wait_for(rtp, 1), timeout=1)

            # Check the next two reports are SRs carrying the time they are sent,
            # and the RTP timestamp at that time (RFC 3550 section 6.4.1).
            reports = []
            for at in (1, 2):
                report = self.ensureIsInstance(await next_report(at), RtcpSrPacket)
                self.assertEqual(report.ssrc, sender._ssrc)
                self.assertEqual(report.sender_info, sender_info(at, 1))
                reports.append(report)

            # Check an RR answering the first SR does not measure the round trip
            # from the second one, but an RR answering the second one does.
            now[0] = 2.25
            await answer(reports[0])
            self.assertIsNone(await round_trip_time())
            await answer(reports[1])
            self.assertAlmostEqual(await round_trip_time(), 0.25 - 1 / 65536)

            # Check an empty RR is sent once no data was sent in two intervals.
            self.assertEqual(await next_report(3), RtcpRrPacket(ssrc=sender._ssrc))

            # Check a retransmission which could not be sent does not count.
            connected = False
            with self.assertRaises(ConnectionError):
                await sender._retransmit(rtp[0].sequence_number)
            connected = True
            self.assertEqual(await next_report(4), RtcpRrPacket(ssrc=sender._ssrc))

            # Retransmit the packet, on the stream itself as RTX is not negotiated.
            await sender._retransmit(rtp[0].sequence_number)
            self.assertEqual(len(rtp), 2)
            self.assertEqual(rtp[1].ssrc, sender._ssrc)

            # Check the retransmission is data sent, and counts towards the SR,
            # without changing the relation between RTP and NTP timestamps.
            report = self.ensureIsInstance(await next_report(5), RtcpSrPacket)
            self.assertEqual(report.sender_info, sender_info(5, 2))

            # Renegotiate RTX and step the wall clock, then check the retransmission
            # sent on the stream still counts, until no data was sent in two
            # intervals, and the RTP timestamp follows the local clock.
            await sender.send(
                RTCRtpSendParameters(
                    codecs=[VP8_CODEC, VP8_RTX_CODEC],
                    rtcp=RTCRtcpParameters(cname="some-cname"),
                )
            )
            step[0] = 10
            report = self.ensureIsInstance(await next_report(6), RtcpSrPacket)
            self.assertEqual(report.sender_info, sender_info(6, 2))
            self.assertEqual(await next_report(7), RtcpRrPacket(ssrc=sender._ssrc))

            resume.set()
            await sender.stop()

    @asynctest
    async def test_marker_audio(self) -> None:
        """
        The marker bit is only set when sending starts or resumes.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))

            markers = [(await queue.get()).marker for _ in range(3)]
            self.assertEqual(markers, [1, 0, 0])

            # pause and resume sending
            sender._enabled = False
            await asyncio.sleep(0.1)
            while not queue.empty():
                queue.get_nowait()
            sender._enabled = True

            markers = [(await queue.get()).marker for _ in range(3)]
            self.assertEqual(markers, [1, 0, 0])

            # remove and restore the track
            sender.replaceTrack(None)
            await asyncio.sleep(0.1)
            while not queue.empty():
                queue.get_nowait()
            sender.replaceTrack(AudioStreamTrack())

            markers = [(await queue.get()).marker for _ in range(3)]
            self.assertEqual(markers, [1, 0, 0])

            await sender.stop()

    @asynctest
    async def test_marker_video(self) -> None:
        """
        The marker bit is set on the last packet of each frame.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        timestamps = itertools.count(step=3000)

        async def mock_next_encoded_frame(
            codec: RTCRtpCodecParameters, track: MediaStreamTrack
        ) -> RTCEncodedFrame:
            await asyncio.sleep(0.02)
            return RTCEncodedFrame([b"a", b"b", b"c"], next(timestamps), None)

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            # The track only sets the kind, frames of three packets come from
            # the mock.
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            sender._next_encoded_frame = mock_next_encoded_frame  # type: ignore
            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            markers = [(await queue.get()).marker for _ in range(6)]
            self.assertEqual(markers, [0, 0, 1, 0, 0, 1])

            await sender.stop()

    @asynctest
    async def test_stats_frames(self) -> None:
        """
        Video frames are counted once encoded, and once all their packets are sent.
        """
        frames = [
            RTCEncodedFrame([b"a", b"b"], 0, None),
            RTCEncodedFrame([b"c"], 3000, None),
        ]
        exhausted = asyncio.Event()

        async def mock_next_encoded_frame(
            codec: RTCRtpCodecParameters, track: MediaStreamTrack
        ) -> RTCEncodedFrame:
            if frames:
                return frames.pop(0)

            # Block once both frames have been sent.
            exhausted.set()
            return await asyncio.get_running_loop().create_future()

        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            sender._next_encoded_frame = mock_next_encoded_frame  # type: ignore
            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))
            await asyncio.wait_for(exhausted.wait(), timeout=1)

            # Check the frames and their packets are counted.
            report = await sender.getStats()
            [outbound_rtp] = stats_of_type(report, RTCOutboundRtpStreamStats)
            self.assertEqual(outbound_rtp.framesEncoded, 2)
            self.assertEqual(outbound_rtp.framesSent, 2)
            self.assertEqual(outbound_rtp.packetsSent, 3)

            await sender.stop()

    @asynctest
    async def test_replace_track_audio(self) -> None:
        """
        RTP timestamps carry on when the track is replaced by one in another
        format.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))
            timestamps = [(await queue.get()).timestamp for _ in range(3)]

            sender.replaceTrack(StereoAudioStreamTrack())
            for _ in range(5):
                packet = await asyncio.wait_for(queue.get(), 1)
                timestamps.append(packet.timestamp)

            # Each frame lasts 160 ticks, the switch may add the elapsed time.
            steps = timestamp_steps(timestamps)
            self.assertTrue(all(160 <= step < 8000 for step in steps), steps)

            await sender.stop()

    @asynctest
    async def test_replace_track_video(self) -> None:
        """
        RTP timestamps carry on when the track is replaced, even after a change
        of bitrate recreated the encoder.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))
            await queue.get()

            # Receive RTCP feedback REMB, which changes the bitrate.
            remb = RtcpPsfbPacket(
                fmt=RTCP_PSFB_APP,
                ssrc=1234,
                media_ssrc=0,
                fci=pack_remb_fci(1000000, [sender._ssrc]),
            )
            await sender._handle_rtcp_packet(remb)
            timestamps = [(await queue.get()).timestamp for _ in range(3)]

            sender.replaceTrack(VideoStreamTrack())
            for _ in range(3):
                packet = await asyncio.wait_for(queue.get(), 1)
                timestamps.append(packet.timestamp)

            # Each frame lasts about 3000 ticks, the switch may add the elapsed
            # time.
            steps = timestamp_steps(timestamps)
            self.assertTrue(all(2990 <= step < 90000 for step in steps), steps)

            await sender.stop()

    @asynctest
    async def test_replace_track_wrong_kind(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            track = AudioStreamTrack()
            sender = RTCRtpSender(track, local_transport)

            with self.assertRaises(TypeError) as cm:
                sender.replaceTrack(VideoStreamTrack())
            self.assertEqual(str(cm.exception), "Expected a track of kind 'audio'")
            self.assertIs(sender.track, track)

    @asynctest
    async def test_disabled(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "audio")
            self.assertEqual(sender._enabled, True)

            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))
            sender._enabled = False
            self.assertEqual(sender._enabled, False)

            # check stats
            report = await sender.getStats()
            self.assertIsInstance(report, RTCStatsReport)
            self.assertEqual(
                sorted([s.type for s in report.values()]),
                ["outbound-rtp", "transport"],
            )

            [outbound_rtp] = stats_of_type(report, RTCOutboundRtpStreamStats)
            self.assertEqual(outbound_rtp.packetsSent, 0)

            # Check frame counters do not exist for audio.
            self.assertIsNone(outbound_rtp.framesEncoded)
            self.assertIsNone(outbound_rtp.framesSent)

            # clean shutdown
            await sender.stop()

    @asynctest
    async def test_stop(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "audio")

            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))

            # clean shutdown
            await sender.stop()

    @asynctest
    async def test_stop_before_send(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(AudioStreamTrack(), local_transport)
            await sender.stop()

    @asynctest
    async def test_stop_on_exception(self) -> None:
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(BuggyStreamTrack(), local_transport)
            self.assertEqual(sender.kind, "audio")

            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))

            # clean shutdown
            await sender.stop()

    @asynctest
    async def test_track_ended(self) -> None:
        """
        Once its track has ended, the sender sends nothing until the track is
        replaced.
        """
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data))

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            track = AudioStreamTrack()
            sender = RTCRtpSender(track, local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[PCMU_CODEC]))
            await queue.get()

            # End the track, the sender keeps it but stops sending.
            track.stop()
            await asyncio.sleep(0.1)
            while not queue.empty():
                queue.get_nowait()
            await asyncio.sleep(0.1)
            self.assertTrue(queue.empty())
            self.assertIs(sender.track, track)

            # Replace the track, sending resumes with a new talkspurt.
            sender.replaceTrack(AudioStreamTrack())
            packet = await asyncio.wait_for(queue.get(), 1)
            self.assertEqual(packet.marker, 1)

            await sender.stop()

    @asynctest
    async def test_video_datagram_size(self) -> None:
        """
        Encrypted video SRTP datagrams, including header extensions and RTX
        retransmissions, fit within the safe path MTU.
        """

        class LargeVideoPacketTrack(MediaStreamTrack):
            kind = "video"

            def __init__(self) -> None:
                super().__init__()
                self._frames = [
                    # A 1300-byte NAL unit (the old PACKET_MAX) plus a larger
                    # frame that produces exact full-size packets in both VP8
                    # and H.264 FU-A.
                    b"\x00\x00\x00\x01\x65" + bytes(1299),
                    b"\x00\x00\x00\x01\x65"
                    + bytes(2 * (PACKET_MAX - FU_A_HEADER_SIZE)),
                ]
                self._pts = 0

            async def recv(self) -> Packet:
                if not self._frames:
                    raise MediaStreamError
                data = self._frames.pop(0)
                packet = Packet(len(data))
                packet.update(data)
                packet.pts = self._pts
                packet.time_base = VIDEO_TIME_BASE
                self._pts += 3000
                return packet

        for codec in (VP8_CODEC, H264_CODEC):
            with self.subTest(codec=codec.name):
                rtx_codec = RTCRtpCodecParameters(
                    mimeType="video/rtx",
                    clockRate=90000,
                    payloadType=codec.payloadType + 1,
                    parameters={"apt": codec.payloadType},
                )
                datagrams: list[bytes] = []
                sent_rtp: asyncio.Queue[RtpPacket] = asyncio.Queue()

                async with dummy_dtls_transport_pair() as (local_transport, _):
                    srtp_profile = local_transport._ssl.get_selected_srtp_profile()
                    tag_overhead_diff = (
                        6
                        if srtp_profile == SRTP_AES128_CM_SHA1_80.openssl_profile
                        else 0
                    )
                    expected_max = VIDEO_MAX_DATAGRAM_LENGTH - tag_overhead_diff

                    orig_ice_send = local_transport.transport._send
                    orig_send_rtp = local_transport._send_rtp

                    async def spy_ice_send(data: bytes) -> None:
                        datagrams.append(data)
                        await orig_ice_send(data)

                    async def spy_send_rtp(data: bytes) -> None:
                        if not is_rtcp(data):
                            await sent_rtp.put(RtpPacket.parse(data))
                        await orig_send_rtp(data)

                    local_transport.transport._send = spy_ice_send
                    local_transport._send_rtp = spy_send_rtp  # type: ignore

                    sender = RTCRtpSender(LargeVideoPacketTrack(), local_transport)
                    await sender.send(
                        RTCRtpSendParameters(
                            codecs=[codec, rtx_codec],
                            headerExtensions=HEADER_EXTENSIONS["video"],
                            muxId="0",
                        )
                    )

                    # Wait for both frames to be sent and retransmit their
                    # first (full-size) packets over RTX.
                    first_packets: list[RtpPacket] = []
                    for _ in range(2):
                        first = await asyncio.wait_for(sent_rtp.get(), timeout=2)
                        first_packets.append(first)
                        packet = first
                        while not packet.marker:
                            packet = await asyncio.wait_for(sent_rtp.get(), timeout=2)

                    for first in first_packets:
                        before_rtx = len(datagrams)
                        await sender._retransmit(first.sequence_number)
                        await asyncio.wait_for(sent_rtp.get(), timeout=2)
                        self.assertGreater(len(datagrams), before_rtx)

                    await sender.stop()

                for datagram in datagrams:
                    self.assertLessEqual(len(datagram), VIDEO_MAX_DATAGRAM_LENGTH)
                # Full-size RTX packets fill the datagram budget for the
                # negotiated SRTP profile.
                self.assertIn(expected_max, [len(d) for d in datagrams])


class RtpTimelineTest(TestCase):
    @patch("aiortc.rtcrtpsender.random32")
    @patch("aiortc.rtcrtpsender.time.monotonic")
    def test_restart(self, mock_monotonic: MagicMock, mock_random32: MagicMock) -> None:
        mock_random32.return_value = 1000
        timeline = RtpTimeline(clock_rate=8000)

        # Before any frame, a restart has no effect.
        timeline.restart()
        mock_monotonic.return_value = 0.0
        self.assertEqual(timeline.timestamp(0), 1000)
        mock_monotonic.return_value = 0.125
        self.assertEqual(timeline.timestamp(160), 1160)

        # A new source starting at once does not overlap the last frame.
        timeline.restart()
        self.assertEqual(timeline.timestamp(0), 1320)
        mock_monotonic.return_value = 0.25
        self.assertEqual(timeline.timestamp(160), 1480)

        # A new source starting after a gap carries on after the elapsed time.
        timeline.restart()
        mock_monotonic.return_value = 1.25
        self.assertEqual(timeline.timestamp(5000), 9480)
        mock_monotonic.return_value = 1.375
        self.assertEqual(timeline.timestamp(5160), 9640)
