import asyncio
import fractions
import itertools
import time
from struct import pack
from unittest.mock import MagicMock, patch

from aiortc import MediaStreamTrack
from aiortc.codecs import HEADER_EXTENSIONS, PCMA_CODEC, PCMU_CODEC
from aiortc.codecs.base import EncoderConfig
from aiortc.codecs.h264 import FU_A_HEADER_SIZE
from aiortc.exceptions import InvalidStateError
from aiortc.mediastreams import VIDEO_TIME_BASE, AudioStreamTrack, VideoStreamTrack
from aiortc.rtcdtlstransport import (
    MAX_DATAGRAM_LENGTH,
    SRTP_PROFILES,
    RTCDtlsTransport,
)
from aiortc.rtcrtpparameters import (
    RTCRtcpParameters,
    RTCRtpCapabilities,
    RTCRtpCodecCapability,
    RTCRtpCodecParameters,
    RTCRtpHeaderExtensionCapability,
    RTCRtpHeaderExtensionParameters,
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
    HeaderExtensionsMap,
    RtcpByePacket,
    RtcpPacket,
    RtcpPsfbPacket,
    RtcpReceiverInfo,
    RtcpRrPacket,
    RtcpRtpfbPacket,
    RtcpSdesPacket,
    RtcpSenderInfo,
    RtcpSrPacket,
    RtcpXrPacket,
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

H264_RTX_CODEC = RTCRtpCodecParameters(
    mimeType="video/rtx", clockRate=90000, payloadType=99, parameters={"apt": 98}
)

OPUS_CODEC = RTCRtpCodecParameters(
    mimeType="audio/opus", clockRate=48000, channels=2, payloadType=96
)


class BuggyStreamTrack(MediaStreamTrack):
    kind = "audio"

    async def recv(self) -> None:
        raise Exception("I'm a buggy track!")


class QueuedPacketStreamTrack(MediaStreamTrack):
    """
    A dummy video track which reads the packets it is asked to.
    """

    kind = "video"

    def __init__(self) -> None:
        super().__init__()
        self._packets: asyncio.Queue[Packet] = asyncio.Queue()
        self._timestamp = 0

    def queue_packet(self, max_payload_size: int) -> None:
        """
        Queue a packet holding a NAL unit which fills two H.264 FU-A payloads.

        With VP8, it fills two payloads and leaves some data for a third one.
        """
        data = b"\x00\x00\x00\x01\x65" + bytes(
            2 * (max_payload_size - FU_A_HEADER_SIZE)
        )
        packet = Packet(len(data))
        packet.update(data)
        packet.pts = self._timestamp
        packet.time_base = VIDEO_TIME_BASE
        self._packets.put_nowait(packet)
        self._timestamp += 3000

    async def recv(self) -> Packet:
        return await self._packets.get()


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


def capture_rtp_datagrams(transport: RTCDtlsTransport) -> asyncio.Queue[bytes]:
    """
    Return a queue of the encrypted RTP packets sent by the transport.
    """
    datagrams: asyncio.Queue[bytes] = asyncio.Queue()
    ice_transport = transport.transport
    send = ice_transport._send

    async def capture_send(data: bytes) -> None:
        if not is_rtcp(data):
            datagrams.put_nowait(data)
        await send(data)

    ice_transport._send = capture_send
    return datagrams


async def receive_frame(datagrams: asyncio.Queue[bytes]) -> list[bytes]:
    """
    Return the datagrams of the next video frame, whose last packet is marked.
    """
    frame = []
    marker = 0
    while not marker:
        datagram = await asyncio.wait_for(datagrams.get(), timeout=2)
        frame.append(datagram)
        marker = RtpPacket.parse(datagram).marker
    return frame


def receiver_report(ssrc: int, highest_sequence: int) -> RtcpRrPacket:
    return RtcpRrPacket(
        ssrc=1234,
        reports=[
            RtcpReceiverInfo(
                ssrc=ssrc,
                fraction_lost=0,
                packets_lost=0,
                highest_sequence=highest_sequence,
                jitter=0,
                lsr=0,
                dlsr=0,
            )
        ],
    )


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
    async def test_content_hint(self) -> None:
        """
        The track's content hint is passed to the encoder, as soon as it changes.
        """
        async with dummy_dtls_transport_pair() as (local_transport, _):
            with patch(
                "aiortc.rtcrtpsender.EncoderConfig", wraps=EncoderConfig
            ) as mock_config:

                async def wait_for_content_hint(content_hint: str) -> None:
                    while not mock_config.call_args or (
                        mock_config.call_args.kwargs["content_hint"] != content_hint
                    ):
                        await asyncio.sleep(0.01)

                track = AudioStreamTrack()
                sender = RTCRtpSender(track, local_transport)
                await sender.send(RTCRtpSendParameters(codecs=[OPUS_CODEC]))
                await asyncio.wait_for(wait_for_content_hint(""), 1)

                track.contentHint = "music"
                await asyncio.wait_for(wait_for_content_hint("music"), 1)

                await sender.stop()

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
    async def test_handle_rtcp_nack_rtx(self) -> None:
        """
        A NACK for the RTX SSRC is counted but does not retransmit media packets.
        """
        async with dummy_dtls_transport_pair() as (local_transport, _):
            datagrams = capture_rtp_datagrams(local_transport)
            track = QueuedPacketStreamTrack()
            sender = RTCRtpSender(track, local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC, VP8_RTX_CODEC]))

            track.queue_packet(100)
            [datagram] = await receive_frame(datagrams)
            await sender._handle_rtcp_packet(
                RtcpRtpfbPacket(
                    fmt=RTCP_RTPFB_NACK,
                    ssrc=1234,
                    media_ssrc=sender._rtx_ssrc,
                    lost=[RtpPacket.parse(datagram).sequence_number],
                )
            )
            self.assertTrue(datagrams.empty())

            report = await sender.getStats()
            [outbound_rtp] = stats_of_type(report, RTCOutboundRtpStreamStats)
            self.assertEqual(outbound_rtp.nackCount, 1)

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
    async def test_handle_rtcp_keyframe_request_rtx(self) -> None:
        """
        A PLI or FIR for the RTX SSRC does not request a keyframe.
        """
        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC, VP8_RTX_CODEC]))

            for fmt in [RTCP_PSFB_FIR, RTCP_PSFB_PLI]:
                for media_ssrc, count in [(sender._rtx_ssrc, 0), (sender._ssrc, 1)]:
                    with (
                        self.subTest(fmt=fmt, count=count),
                        patch.object(sender, "_send_keyframe") as mock_send_keyframe,
                    ):
                        await sender._handle_rtcp_packet(
                            RtcpPsfbPacket(fmt=fmt, ssrc=1234, media_ssrc=media_ssrc)
                        )
                        self.assertEqual(mock_send_keyframe.call_count, count)

            await sender.stop()

    @asynctest
    async def test_handle_rtcp_remb(self) -> None:
        """
        The bitrate estimated by the receiver is passed to the encoder, even one
        created after the estimate arrived.
        """

        def remb(bitrate: int, ssrcs: list[int]) -> RtcpPsfbPacket:
            return RtcpPsfbPacket(
                fmt=RTCP_PSFB_APP,
                ssrc=1234,
                media_ssrc=0,
                fci=pack_remb_fci(bitrate, ssrcs),
            )

        async with dummy_dtls_transport_pair() as (local_transport, _):
            with patch(
                "aiortc.rtcrtpsender.EncoderConfig", wraps=EncoderConfig
            ) as mock_config:

                async def wait_for_target_bitrate(bitrate: int) -> None:
                    while not mock_config.call_args or (
                        mock_config.call_args.kwargs["target_bitrate"] != bitrate
                    ):
                        await asyncio.sleep(0.01)

                sender = RTCRtpSender(VideoStreamTrack(), local_transport)

                # Estimates for other streams and malformed ones are ignored.
                await sender._handle_rtcp_packet(remb(600000, [sender._ssrc]))
                await sender._handle_rtcp_packet(remb(900000, [5678]))
                await sender._handle_rtcp_packet(
                    RtcpPsfbPacket(
                        fmt=RTCP_PSFB_APP, ssrc=1234, media_ssrc=0, fci=b"JUNK"
                    )
                )

                await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))
                await asyncio.wait_for(wait_for_target_bitrate(600000), 1)
                self.assertEqual(
                    mock_config.call_args_list[0].kwargs["target_bitrate"], 600000
                )

                # A new estimate applies to the next frames.
                await sender._handle_rtcp_packet(remb(1200000, [sender._ssrc]))
                await asyncio.wait_for(wait_for_target_bitrate(1200000), 1)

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

    @asynctest
    async def test_rtcp_bye(self) -> None:
        for codecs, retransmit, sources in [
            ([VP8_CODEC], True, [1234]),
            ([VP8_CODEC, VP8_RTX_CODEC], False, [1234]),
            ([VP8_CODEC, VP8_RTX_CODEC], True, [1234, 2345]),
        ]:
            with self.subTest(codecs=codecs, retransmit=retransmit):
                byes: list[AnyRtcpPacket] = []
                queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

                async def mock_send_rtp(data: bytes) -> None:
                    if is_rtcp(data):
                        byes.extend(
                            packet
                            for packet in RtcpPacket.parse(data)
                            if isinstance(packet, RtcpByePacket)
                        )
                    else:
                        await queue.put(RtpPacket.parse(data))

                async with dummy_dtls_transport_pair() as (local_transport, _):
                    local_transport._send_rtp = mock_send_rtp  # type: ignore

                    sender = RTCRtpSender(VideoStreamTrack(), local_transport)
                    sender._ssrc = 1234
                    sender._rtx_ssrc = 2345
                    await sender.send(RTCRtpSendParameters(codecs=codecs))

                    packet = await queue.get()
                    if retransmit:
                        await sender._retransmit(packet.sequence_number)
                    self.assertEqual(byes, [])

                    # The BYE lists the streams which were sent.
                    await sender.stop()
                    self.assertEqual(byes, [RtcpByePacket(sources=sources)])

    @patch("aiortc.rtcrtpsender.random")
    @asynctest
    async def test_rtcp_round_trip_time(self, mock_random: MagicMock) -> None:
        # Send RTCP every 0.5 seconds.
        mock_random.random.return_value = 0
        reports: asyncio.Queue[list[AnyRtcpPacket]] = asyncio.Queue()

        async def mock_send_rtcp(packets: list[AnyRtcpPacket]) -> None:
            if isinstance(packets[0], RtcpSrPacket):
                await reports.put(packets)

        async def next_report() -> list[AnyRtcpPacket]:
            return await asyncio.wait_for(reports.get(), timeout=2)

        async def request(ssrc: int, lrr: int) -> None:
            # The middle 32 bits of the NTP timestamp identify the request.
            await sender._handle_rtcp_packet(
                RtcpXrPacket(ssrc=ssrc, ntp_timestamp=0xAAAA << 48 | lrr << 16 | 0xBBBB)
            )

        async with dummy_dtls_transport_pair() as (local_transport, _):
            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            sender._rcvr_rtt = True
            sender._send_rtcp = mock_send_rtcp  # type: ignore
            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC]))

            # SSRC 1234 reports on our stream.
            await sender._handle_rtcp_packet(
                RtcpRrPacket(
                    ssrc=1234,
                    reports=[
                        RtcpReceiverInfo(
                            ssrc=sender._ssrc,
                            fraction_lost=0,
                            packets_lost=0,
                            highest_sequence=0,
                            jitter=0,
                            lsr=0,
                            dlsr=0,
                        )
                    ],
                )
            )
            [report] = await next_report()
            self.assertIsInstance(report, RtcpSrPacket)

            # Check its last request is answered, but not one for another stream.
            await request(1234, lrr=1)
            await request(1234, lrr=0x11223344)
            await request(2345, lrr=3)
            _, packet = await next_report()
            xr = self.ensureIsInstance(packet, RtcpXrPacket)
            self.assertEqual(xr.ssrc, sender._ssrc)
            [info] = xr.dlrr
            self.assertEqual((info.ssrc, info.lrr), (1234, 0x11223344))
            self.assertTrue(0 < info.dlrr < 2 * 65536)

            # Check a request is only answered once.
            self.assertEqual(len(await next_report()), 1)

            # Check a delay which does not fit in 32 bits is not reported.
            with patch("time.monotonic", return_value=time.monotonic() - 65536):
                await request(1234, lrr=4)
            self.assertEqual(len(await next_report()), 1)

            # Check requests are ignored unless we signalled that we answer them.
            sender._rcvr_rtt = False
            await request(1234, lrr=5)
            self.assertEqual(len(await next_report()), 1)

            # clean shutdown
            await sender.stop()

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
    async def test_mid(self) -> None:
        """
        The MID is sent on each SSRC until a report block acknowledges it.
        """
        extensions_map = HeaderExtensionsMap()
        queue: asyncio.Queue[RtpPacket] = asyncio.Queue()

        async def mock_send_rtp(data: bytes) -> None:
            if not is_rtcp(data):
                await queue.put(RtpPacket.parse(data, extensions_map))

        parameters = RTCRtpSendParameters(
            codecs=[
                VP8_CODEC,
                RTCRtpCodecParameters(
                    mimeType="video/rtx",
                    clockRate=90000,
                    payloadType=101,
                    parameters={"apt": 100},
                ),
            ],
            headerExtensions=HEADER_EXTENSIONS["video"],
            muxId="0",
        )
        extensions_map.configure(parameters)

        async with dummy_dtls_transport_pair() as (local_transport, _):
            local_transport._send_rtp = mock_send_rtp  # type: ignore

            sender = RTCRtpSender(VideoStreamTrack(), local_transport)
            await sender.send(parameters)

            packet = await queue.get()
            self.assertEqual(packet.extensions.mid, "0")

            await sender._handle_rtcp_packet(
                receiver_report(sender._ssrc, packet.sequence_number)
            )
            while packet.extensions.mid is not None:
                packet = await queue.get()

            await sender._retransmit(packet.sequence_number)
            rtx = packet
            while rtx.payload_type != 101:
                rtx = await queue.get()
            self.assertEqual(rtx.extensions.mid, "0")

            report = receiver_report(sender._rtx_ssrc, rtx.sequence_number)
            self.assertEqual(local_transport._rtp_router.route_rtcp(report), {sender})
            await sender._handle_rtcp_packet(report)
            await sender._retransmit(packet.sequence_number)
            rtx = packet
            while rtx.payload_type != 101:
                rtx = await queue.get()
            self.assertIsNone(rtx.extensions.mid)

            await sender.stop()

    @asynctest
    async def test_mid_renegotiated(self) -> None:
        """
        Reports on packets sent before the MID was negotiated do not acknowledge it.
        """
        extensions_map = HeaderExtensionsMap()
        parameters = RTCRtpSendParameters(
            codecs=[VP8_CODEC],
            headerExtensions=HEADER_EXTENSIONS["video"],
            muxId="0",
        )
        extensions_map.configure(parameters)

        async with dummy_dtls_transport_pair() as (local_transport, _):
            datagrams = capture_rtp_datagrams(local_transport)
            track = QueuedPacketStreamTrack()
            sender = RTCRtpSender(track, local_transport)

            async def send_packet() -> RtpPacket:
                track.queue_packet(100)
                [datagram] = await receive_frame(datagrams)
                return RtpPacket.parse(datagram, extensions_map)

            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC], muxId="0"))
            packet = await send_packet()
            self.assertIsNone(packet.extensions.mid)
            report = receiver_report(sender._ssrc, packet.sequence_number)
            await sender._handle_rtcp_packet(report)

            await sender.send(parameters)
            packet = await send_packet()
            self.assertEqual(packet.extensions.mid, "0")

            # A late report does not cover the packets which carry the MID.
            await sender._handle_rtcp_packet(report)
            packet = await send_packet()
            self.assertEqual(packet.extensions.mid, "0")

            await sender._handle_rtcp_packet(
                receiver_report(sender._ssrc, packet.sequence_number)
            )
            packet = await send_packet()
            self.assertIsNone(packet.extensions.mid)

            await sender.stop()

    @asynctest
    async def test_mid_two_byte_header(self) -> None:
        """
        A MID which needs two-byte header extensions is always sent.
        """
        for mid, mid_id in [("a" * 17, 1), ("0", 15)]:
            with self.subTest(mid=mid, mid_id=mid_id):
                parameters = RTCRtpSendParameters(
                    codecs=[VP8_CODEC],
                    headerExtensions=[
                        RTCRtpHeaderExtensionParameters(
                            id=mid_id, uri="urn:ietf:params:rtp-hdrext:sdes:mid"
                        ),
                        HEADER_EXTENSIONS["video"][1],
                    ],
                    muxId=mid,
                )
                extensions_map = HeaderExtensionsMap()
                extensions_map.configure(parameters)

                async with dummy_dtls_transport_pair() as (local_transport, _):
                    datagrams = capture_rtp_datagrams(local_transport)
                    track = QueuedPacketStreamTrack()
                    sender = RTCRtpSender(track, local_transport)
                    await sender.send(parameters)

                    for _ in range(2):
                        track.queue_packet(100)
                        [datagram] = await receive_frame(datagrams)
                        packet = RtpPacket.parse(datagram, extensions_map)
                        self.assertEqual(packet.extensions.mid, mid)
                        await sender._handle_rtcp_packet(
                            receiver_report(sender._ssrc, packet.sequence_number)
                        )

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
        Full-size video packets fill a datagram once they are retransmitted
        using RTX, whatever the SRTP profile and the length of the mid.
        """
        for (codec, rtx_codec), profile, (mid, rtp_overhead) in itertools.product(
            [(VP8_CODEC, VP8_RTX_CODEC), (H264_CODEC, H264_RTX_CODEC)],
            SRTP_PROFILES,
            # The RTP header, header extensions and original sequence number.
            [("0", 12 + 12 + 2), ("sdparta_0", 12 + 20 + 2)],
        ):
            with (
                self.subTest(codec=codec.name, profile=profile, mid=mid),
                patch("aiortc.rtcdtlstransport.SRTP_PROFILES", [profile]),
            ):
                async with dummy_dtls_transport_pair() as (local_transport, _):
                    datagrams = capture_rtp_datagrams(local_transport)
                    track = QueuedPacketStreamTrack()
                    sender = RTCRtpSender(track, local_transport)
                    await sender.send(
                        RTCRtpSendParameters(
                            codecs=[codec, rtx_codec],
                            headerExtensions=HEADER_EXTENSIONS["video"],
                            muxId=mid,
                        )
                    )

                    track.queue_packet(
                        MAX_DATAGRAM_LENGTH - profile.tag_length - rtp_overhead
                    )
                    frame = await receive_frame(datagrams)
                    self.assertEqual(len(frame[0]), MAX_DATAGRAM_LENGTH - 2)
                    self.assertEqual(len(frame[1]), MAX_DATAGRAM_LENGTH - 2)

                    await sender._retransmit(RtpPacket.parse(frame[0]).sequence_number)
                    datagram = await asyncio.wait_for(datagrams.get(), timeout=2)
                    self.assertEqual(len(datagram), MAX_DATAGRAM_LENGTH)

                    await sender.stop()

    @asynctest
    async def test_video_datagram_size_mid_acknowledged(self) -> None:
        """
        Packets grow once the MID is no longer sent, first on the SSRC and then
        on the RTX SSRC.
        """
        async with dummy_dtls_transport_pair() as (local_transport, _):
            datagrams = capture_rtp_datagrams(local_transport)
            track = QueuedPacketStreamTrack()
            sender = RTCRtpSender(track, local_transport)
            await sender.send(
                RTCRtpSendParameters(
                    codecs=[VP8_CODEC, VP8_RTX_CODEC],
                    headerExtensions=HEADER_EXTENSIONS["video"],
                    muxId="0",
                )
            )

            # The MID "0" takes 4 bytes, including padding. The packet is acknowledged
            # once its size was checked.
            for acked_ssrc, size in [
                (sender._ssrc, MAX_DATAGRAM_LENGTH - 2),
                (sender._rtx_ssrc, MAX_DATAGRAM_LENGTH - 2 - 4),
                (None, MAX_DATAGRAM_LENGTH - 2),
            ]:
                track.queue_packet(MAX_DATAGRAM_LENGTH)
                frame = await receive_frame(datagrams)
                self.assertEqual(len(frame[0]), size)

                await sender._retransmit(RtpPacket.parse(frame[0]).sequence_number)
                datagram = await asyncio.wait_for(datagrams.get(), timeout=2)
                self.assertEqual(len(datagram), MAX_DATAGRAM_LENGTH)

                for packet in map(RtpPacket.parse, [frame[-1], datagram]):
                    if packet.ssrc == acked_ssrc:
                        await sender._handle_rtcp_packet(
                            receiver_report(packet.ssrc, packet.sequence_number)
                        )

            await sender.stop()

    @asynctest
    async def test_video_datagram_size_renegotiated(self) -> None:
        """
        The size of packets follows the latest negotiated parameters.
        """
        async with dummy_dtls_transport_pair() as (local_transport, _):
            datagrams = capture_rtp_datagrams(local_transport)
            track = QueuedPacketStreamTrack()
            sender = RTCRtpSender(track, local_transport)

            # Without RTX, packets are retransmitted as they are.
            await sender.send(RTCRtpSendParameters(codecs=[VP8_CODEC], muxId="0"))
            track.queue_packet(MAX_DATAGRAM_LENGTH)
            frame = await receive_frame(datagrams)
            self.assertEqual(len(frame[0]), MAX_DATAGRAM_LENGTH)

            # With RTX, there is room for the original sequence number.
            await sender.send(
                RTCRtpSendParameters(codecs=[VP8_CODEC, VP8_RTX_CODEC], muxId="0")
            )
            track.queue_packet(MAX_DATAGRAM_LENGTH)
            frame = await receive_frame(datagrams)
            self.assertEqual(len(frame[0]), MAX_DATAGRAM_LENGTH - 2)

            # Header extensions leave less room for the payload.
            await sender.send(
                RTCRtpSendParameters(
                    codecs=[VP8_CODEC, VP8_RTX_CODEC],
                    headerExtensions=HEADER_EXTENSIONS["video"],
                    muxId="0",
                )
            )
            track.queue_packet(MAX_DATAGRAM_LENGTH)
            frame = await receive_frame(datagrams)
            self.assertEqual(len(frame[0]), MAX_DATAGRAM_LENGTH - 2)

            await sender.stop()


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
