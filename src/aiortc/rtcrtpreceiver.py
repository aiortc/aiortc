import asyncio
import datetime
import logging
import queue
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Optional

import av
from av.frame import Frame

from . import clock
from .codecs import depayload, get_capabilities, get_decoder, is_keyframe, is_rtx
from .exceptions import InvalidStateError
from .jitterbuffer import (
    AudioJitterBuffer,
    JitterBuffer,
    JitterFrame,
    VideoJitterBuffer,
)
from .mediastreams import MediaStreamError, MediaStreamTrack
from .rate import RemoteBitrateEstimator
from .rtcdtlstransport import RTCDtlsTransport
from .rtcrtpparameters import (
    RTCRtpCapabilities,
    RTCRtpCodecParameters,
    RTCRtpReceiveParameters,
)
from .rtp import (
    RTCP_PSFB_APP,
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
    RtcpSrPacket,
    RtcpXrPacket,
    RtpPacket,
    clamp_packets_lost,
    pack_remb_fci,
    unwrap_rtx,
)
from .stats import (
    RTCInboundRtpStreamStats,
    RTCRemoteOutboundRtpStreamStats,
    RTCStatsReport,
)
from .utils import uint16_add, uint16_gt

logger = logging.getLogger(__name__)

# Interval between checks for feedback to send or repeat.
FEEDBACK_CHECK_INTERVAL = 0.1

# How long to wait for a decodable frame while media is pending before sending a
# PLI. Unless a keyframe is needed anyway, leave time to repeat a NACK.
# libwebrtc also uses 200 ms if it needs a keyframe.
FRAME_TIMEOUT = 0.5
KEYFRAME_TIMEOUT = 0.2

# Wait before requesting a missing packet again. This should exceed the RTT, but a
# static value is allowed (RFC 4588 section 6.3).
NACK_RETRY_INTERVAL = 0.2

# How long to keep requesting a missing packet.
NACK_TIMEOUT = 1.0

# Minimum interval between PLIs. Sending one for every undecodable frame leads to
# many keyframes, which are large (RFC 4585 section 6.3.1), and hence low quality.
# Ideally this would be based on the RTT and frame rate, but a receiver does not
# know the RTT without RRTR (RFC 3611 section 4.4). 200 ms is a good practical
# value, also used by libwebrtc.
PLI_INTERVAL = 0.2

# Wait before repeating an unanswered PLI, and how long the sender may be silent.
PLI_RETRY_INTERVAL = 1.0
PLI_RETRY_TIMEOUT = 5.0

# How long an answer to a Receiver Reference Time Report Block is accepted.
RRTR_TIMEOUT = 10.0


def decoder_worker(
    loop: asyncio.AbstractEventLoop,
    input_q: queue.Queue,
    output_q: asyncio.Queue,
    decode_error: threading.Event,
) -> None:
    codec_name = None
    decoder = None

    while True:
        task = input_q.get()
        if task is None:
            # inform the track that is has ended
            asyncio.run_coroutine_threadsafe(output_q.put(None), loop)
            break
        codec, encoded_frame = task

        if codec.name != codec_name:
            decoder = get_decoder(codec)
            codec_name = codec.name

        try:
            frames = decoder.decode(encoded_frame)
        except av.FFmpegError as exc:
            # Keep the decoder state: resetting it would make every frame
            # fail to decode until the next keyframe.
            logger.warning(
                "RTCRtpReceiver(%s) failed to decode %s frame: %s",
                codec.mimeType.split("/")[0],
                codec.name,
                exc,
            )
            decode_error.set()
            continue

        for frame in frames:
            # pass the decoded frame to the track
            asyncio.run_coroutine_threadsafe(output_q.put(frame), loop)

    if decoder is not None:
        del decoder


class NackGenerator:
    def __init__(self) -> None:
        self.last_request: Optional[float] = None
        self.max_seq: Optional[int] = None
        # The missing packets, and when each was found to be missing.
        self.missing: dict[int, float] = {}

    def add(self, packet: RtpPacket) -> bool:
        """
        Mark a new packet as received, and deduce missing packets.
        """
        missed = False
        now = time.monotonic()

        if self.max_seq is None:
            self.max_seq = packet.sequence_number
            return missed

        # mark missing packets
        if uint16_gt(packet.sequence_number, self.max_seq):
            seq = uint16_add(self.max_seq, 1)
            while uint16_gt(packet.sequence_number, seq):
                self.missing[seq] = now
                missed = True
                seq = uint16_add(seq, 1)
            self.max_seq = packet.sequence_number
        else:
            self.missing.pop(packet.sequence_number, None)

        # limit number of tracked packets
        self.truncate(now)
        if missed:
            self.last_request = now

        return missed

    def retry(self) -> bool:
        """
        Check whether to request the missing packets again.
        """
        now = time.monotonic()
        self.truncate(now)
        if not self.missing or now - self.last_request < NACK_RETRY_INTERVAL:
            return False
        self.last_request = now
        return True

    def truncate(self, now: float) -> None:
        """
        Limit the number of missing packets we track.

        Otherwise, the size of RTCP FB messages grows indefinitely. Packets which
        are too old are not useful either (RFC 4588 section 6.3).
        """
        if self.max_seq is not None:
            min_seq = uint16_add(self.max_seq, -RTP_HISTORY_SIZE)
            min_time = now - NACK_TIMEOUT
            for seq, missing_since in list(self.missing.items()):
                if uint16_gt(min_seq, seq) or missing_since < min_time:
                    del self.missing[seq]


class StreamStatistics:
    def __init__(self, clockrate: int) -> None:
        self.base_seq: Optional[int] = None
        self.max_seq: Optional[int] = None
        self.cycles = 0
        self.bytes_received = 0
        self.packets_received = 0
        self.heard_since_report = False

        # Retransmissions and NACKs are counted for stats, not RTCP reports.
        self.frames_dropped = 0
        self.nack_count = 0
        self.retransmitted_bytes_received = 0
        self.retransmitted_packets_received = 0

        # Interarrival jitter (RFC 3550 section 6.4.1).
        self._clockrate = clockrate
        self._jitter_q4 = 0
        self._last_arrival: Optional[int] = None
        self._last_timestamp: Optional[int] = None

        # Fraction lost (RFC 3550 section 6.4.1).
        self._expected_prior = 0
        self._received_prior = 0

    def add(self, packet: RtpPacket) -> None:
        in_order = self.max_seq is None or uint16_gt(
            packet.sequence_number, self.max_seq
        )
        self.bytes_received += len(packet.payload)
        self.heard_since_report = True
        self.packets_received += 1

        if self.base_seq is None:
            self.base_seq = packet.sequence_number

        if in_order:
            arrival = int(time.monotonic() * self._clockrate)

            if self.max_seq is not None and packet.sequence_number < self.max_seq:
                self.cycles += 1 << 16
            self.max_seq = packet.sequence_number

            if packet.timestamp != self._last_timestamp and self.packets_received > 1:
                diff = abs(
                    (arrival - self._last_arrival)
                    - (packet.timestamp - self._last_timestamp)
                )
                self._jitter_q4 += diff - ((self._jitter_q4 + 8) >> 4)

            self._last_arrival = arrival
            self._last_timestamp = packet.timestamp

    @property
    def fraction_lost(self) -> int:
        expected_interval = self.packets_expected - self._expected_prior
        self._expected_prior = self.packets_expected
        received_interval = self.packets_received - self._received_prior
        self._received_prior = self.packets_received
        lost_interval = expected_interval - received_interval
        if expected_interval == 0 or lost_interval <= 0:
            return 0
        else:
            return (lost_interval << 8) // expected_interval

    @property
    def jitter(self) -> int:
        return self._jitter_q4 >> 4

    @property
    def packets_expected(self) -> int:
        return self.cycles + self.max_seq - self.base_seq + 1

    @property
    def packets_lost(self) -> int:
        return clamp_packets_lost(self.packets_expected - self.packets_received)


class RemoteStreamTrack(MediaStreamTrack):
    def __init__(self, kind: str, id: Optional[str] = None) -> None:
        super().__init__()
        self.kind = kind
        if id is not None:
            self._id = id
        self._queue: asyncio.Queue = asyncio.Queue()

    async def recv(self) -> Frame:
        """
        Receive the next frame.
        """
        if self.readyState != "live":
            raise MediaStreamError

        frame = await self._queue.get()
        if frame is None:
            self.stop()
            raise MediaStreamError
        return frame


class TimestampMapper:
    def __init__(self) -> None:
        self._last: Optional[int] = None
        self._origin: Optional[int] = None

    def map(self, timestamp: int) -> int:
        if self._origin is None:
            # first timestamp
            self._origin = timestamp
        elif timestamp < self._last:
            # RTP timestamp wrapped
            self._origin -= 1 << 32

        self._last = timestamp
        return timestamp - self._origin


@dataclass
class RTCRtpContributingSource:
    """
    The :class:`RTCRtpContributingSource` dictionary contains information about
    a contributing source (CSRC).
    """

    timestamp: datetime.datetime
    "The timestamp associated with this source."
    source: int
    "The CSRC identifier associated with this source."


@dataclass
class RTCRtpSynchronizationSource:
    """
    The :class:`RTCRtpSynchronizationSource` dictionary contains information about
    a synchronization source (SSRC).
    """

    timestamp: datetime.datetime
    "The timestamp associated with this source."
    source: int
    "The SSRC identifier associated with this source."


class RTCRtpReceiver:
    """
    The :class:`RTCRtpReceiver` interface manages the reception and decoding
    of data for a :class:`MediaStreamTrack`.

    :param kind: The kind of media (`'audio'` or `'video'`).
    :param transport: An :class:`RTCDtlsTransport`.
    """

    def __init__(self, kind: str, transport: RTCDtlsTransport) -> None:
        if transport.state == "closed":
            raise InvalidStateError

        self._enabled = True
        self.__active_ssrc: dict[int, tuple[float, datetime.datetime]] = {}
        self.__codecs: dict[int, RTCRtpCodecParameters] = {}
        self.__decoder_error = threading.Event()
        self.__decoder_queue: queue.Queue = queue.Queue()
        self.__decoder_thread: Optional[threading.Thread] = None
        self.__feedback_task: Optional[asyncio.Future[None]] = None
        self.__keyframe_required = kind == "video"
        self.__kind = kind
        # The SSRC and arrival of the last media packet, except retransmissions.
        self.__last_packet: Optional[tuple[int, float]] = None
        self.__last_pli: Optional[float] = None
        if kind == "audio":
            self.__jitter_buffer: JitterBuffer = AudioJitterBuffer(
                capacity=16, prefetch=4
            )
            self.__nack_generator = None
            self.__remote_bitrate_estimator = None
        else:
            self.__jitter_buffer = VideoJitterBuffer(capacity=512)
            self.__nack_generator = NackGenerator()
            self.__remote_bitrate_estimator = RemoteBitrateEstimator()
        # Whether to send Receiver Reference Time Report Blocks to the remote end.
        self._rcvr_rtt = False
        self._track: Optional[RemoteStreamTrack] = None
        self.__rtcp_exited = asyncio.Event()
        self.__rtcp_started = asyncio.Event()
        self.__rtcp_task: Optional[asyncio.Future[None]] = None
        self.__rtx_ssrc: dict[int, int] = {}
        self.__started = False
        self.__stats = RTCStatsReport()
        # SSRCs are only unique within an RTP session (RFC 3550 section 3), so
        # stats IDs are scoped to this receiver.
        self.__stats_id = str(id(self))
        self.__stopped = False
        self.__timestamp_mapper = TimestampMapper()
        self.__transport = transport
        # Since when media is pending without a decodable frame.
        self.__waiting_since: Optional[float] = None

        # RTCP
        self.__lsr: dict[int, int] = {}
        self.__lsr_time: dict[int, float] = {}
        self.__remote_streams: dict[int, StreamStatistics] = {}
        self.__rtcp_cname: Optional[str] = None
        self.__rtcp_ssrc: Optional[int] = None
        # When the latest Receiver Reference Time Report Blocks were sent, by the
        # middle 32 bits of their NTP timestamp.
        self.__rrtr_times: dict[int, float] = {}

        # logging
        self.__log_debug: Callable[..., None] = lambda *args: None
        if logger.isEnabledFor(logging.DEBUG):
            self.__log_debug = lambda msg, *args: logger.debug(
                f"RTCRtpReceiver(%s) {msg}", self.__kind, *args
            )

    @property
    def track(self) -> MediaStreamTrack:
        """
        The :class:`MediaStreamTrack` which is being handled by the receiver.
        """
        return self._track

    @property
    def transport(self) -> RTCDtlsTransport:
        """
        The :class:`RTCDtlsTransport` over which the media for the receiver's
        track is received.
        """
        return self.__transport

    @classmethod
    def getCapabilities(self, kind: str) -> Optional[RTCRtpCapabilities]:
        """
        Returns the most optimistic view of the system's capabilities for
        receiving media of the given `kind`.

        :rtype: :class:`RTCRtpCapabilities`
        """
        return get_capabilities(kind)

    async def getStats(self) -> RTCStatsReport:
        """
        Returns statistics about the RTP receiver.

        :rtype: :class:`RTCStatsReport`
        """
        for ssrc, stream in self.__remote_streams.items():
            # RTX streams are not reported separately (webrtc-stats, "inbound-rtp").
            if ssrc in self.__rtx_ssrc:
                continue

            # Link the local and remote statistics, once an RTCP SR was received.
            local_id = self.__stats_object_id("inbound-rtp", ssrc)
            remote = self.__stats.get(
                self.__stats_object_id("remote-outbound-rtp", ssrc)
            )
            if remote is not None:
                remote.localId = local_id

            self.__stats.add(
                RTCInboundRtpStreamStats(
                    # RTCStats
                    timestamp=clock.current_datetime(),
                    type="inbound-rtp",
                    id=local_id,
                    # RTCStreamStats
                    ssrc=ssrc,
                    kind=self.__kind,
                    transportId=self.transport._stats_id,
                    # RTCReceivedRtpStreamStats
                    packetsReceived=stream.packets_received
                    + stream.retransmitted_packets_received,
                    packetsLost=stream.packets_lost,
                    jitter=stream.jitter / stream._clockrate,
                    # RTCInboundRtpStreamStats
                    bytesReceived=stream.bytes_received
                    + stream.retransmitted_bytes_received,
                    nackCount=stream.nack_count,
                    framesDropped=stream.frames_dropped
                    if self.__kind == "video"
                    else None,
                    trackIdentifier=self.track.id,
                    remoteId=remote.id if remote is not None else None,
                )
            )
        self.__stats.update(self.transport._get_stats())

        return self.__stats

    def getSynchronizationSources(self) -> list[RTCRtpSynchronizationSource]:
        """
        Returns a :class:`RTCRtpSynchronizationSource` for each unique SSRC identifier
        received in the last 10 seconds.
        """
        cutoff = time.monotonic() - 10
        sources = []
        for source, (received_at, timestamp) in self.__active_ssrc.items():
            if received_at >= cutoff:
                sources.append(
                    RTCRtpSynchronizationSource(source=source, timestamp=timestamp)
                )
        return sources

    async def receive(self, parameters: RTCRtpReceiveParameters) -> None:
        """
        Attempt to set the parameters controlling the receiving of media.

        :param parameters: The :class:`RTCRtpParameters` for the receiver.
        """
        if self.__stopped:
            return

        self.__codecs = {codec.payloadType: codec for codec in parameters.codecs}
        self.__rtx_ssrc = {
            encoding.rtx.ssrc: encoding.ssrc
            for encoding in parameters.encodings
            if encoding.rtx
        }

        if not self.__started:
            # start decoder thread
            self.__decoder_thread = threading.Thread(
                target=decoder_worker,
                name=self.__kind + "-decoder",
                args=(
                    asyncio.get_event_loop(),
                    self.__decoder_queue,
                    self._track._queue,
                    self.__decoder_error,
                ),
            )
            self.__decoder_thread.start()

            if self.__kind == "video":
                self.__feedback_task = asyncio.ensure_future(self._run_feedback())
            self.__rtcp_task = asyncio.ensure_future(self._run_rtcp())
            self.__started = True

        # The routing tables MUST follow a change to the "m=" section's
        # configuration (RFC 9143 section 9.2).
        self.__transport._register_rtp_receiver(self, parameters)

    def setTransport(self, transport: RTCDtlsTransport) -> None:
        self.__transport = transport

    async def stop(self) -> None:
        """
        Irreversibly stop the receiver.
        """
        self.__stopped = True
        if self.__started:
            self.__transport._unregister_rtp_receiver(self)
            self.__stop_decoder()

            # shutdown feedback task
            if self.__feedback_task is not None:
                self.__feedback_task.cancel()
                await asyncio.wait([self.__feedback_task])

            # shutdown RTCP task
            await self.__rtcp_started.wait()
            self.__rtcp_task.cancel()
            await self.__rtcp_exited.wait()

    def _handle_disconnect(self) -> None:
        self.__stop_decoder()

    async def _handle_encoded_frames(
        self,
        codec: RTCRtpCodecParameters,
        media_ssrc: int,
        encoded_frames: list[JitterFrame],
        pli_flag: bool,
    ) -> None:
        """
        Decode the frames released by the jitter buffer, and send a PLI if needed.
        """
        # Check if a PLI should be sent.
        if self.__decoder_error.is_set():
            self.__decoder_error.clear()
            if self.__kind == "video":
                # Report the lost picture data to the sender (RFC 4585 section 6.3.1.1).
                pli_flag = True
        if pli_flag:
            self.__keyframe_required = True

        # Until a keyframe arrives, frames reference pictures the decoder lacks.
        if self.__keyframe_required:
            dropped = 0
            for encoded_frame in encoded_frames:
                if is_keyframe(codec, encoded_frame.data):
                    self.__keyframe_required = False
                    break
                dropped += 1
            if dropped:
                encoded_frames = encoded_frames[dropped:]
                pli_flag = True
                stream = self.__remote_streams.get(media_ssrc)
                if stream is not None:
                    stream.frames_dropped += dropped

        # Decode the complete encoded frames. This comes before anything is
        # awaited, so that frames are queued in order.
        if self.__decoder_thread:
            for encoded_frame in encoded_frames:
                encoded_frame.timestamp = self.__timestamp_mapper.map(
                    encoded_frame.timestamp
                )
                self.__decoder_queue.put((codec, encoded_frame))
        if encoded_frames:
            self.__waiting_since = None

        if pli_flag and self.__keyframe_required:
            now = time.monotonic()
            if self.__last_pli is None or now - self.__last_pli >= PLI_INTERVAL:
                self.__last_pli = now
                await self._send_rtcp_pli(media_ssrc)

    async def _handle_rtcp_packet(self, packet: AnyRtcpPacket) -> None:
        self.__log_debug("< %s", packet)

        if isinstance(packet, RtcpSrPacket):
            stats_id = self.__stats_object_id("remote-outbound-rtp", packet.ssrc)
            previous = self.__stats.get(stats_id)
            self.__stats.add(
                RTCRemoteOutboundRtpStreamStats(
                    # RTCStats
                    timestamp=clock.current_datetime(),
                    type="remote-outbound-rtp",
                    id=stats_id,
                    # RTCStreamStats
                    ssrc=packet.ssrc,
                    kind=self.__kind,
                    transportId=self.transport._stats_id,
                    # RTCSentRtpStreamStats
                    packetsSent=packet.sender_info.packet_count,
                    bytesSent=packet.sender_info.octet_count,
                    # RTCRemoteOutboundRtpStreamStats
                    remoteTimestamp=clock.datetime_from_ntp(
                        packet.sender_info.ntp_timestamp
                    ),
                    totalRoundTripTime=previous.totalRoundTripTime if previous else 0.0,
                    roundTripTimeMeasurements=previous.roundTripTimeMeasurements
                    if previous
                    else 0,
                )
            )
            self.__lsr[packet.ssrc] = (
                (packet.sender_info.ntp_timestamp) >> 16
            ) & 0xFFFFFFFF
            self.__lsr_time[packet.ssrc] = time.monotonic()
        elif isinstance(packet, RtcpXrPacket):
            remote = self.__stats.get(
                self.__stats_object_id("remote-outbound-rtp", packet.ssrc)
            )
            for info in filter(lambda x: x.ssrc == self.__rtcp_ssrc, packet.dlrr):
                # The local clock measures the round trip, as the wall clock can step.
                # A zero delay is not a measurement (webrtc-stats, roundTripTime).
                sent_at = self.__rrtr_times.get(info.lrr)
                if remote is not None and sent_at is not None and info.dlrr:
                    rtt = time.monotonic() - sent_at - (info.dlrr / 65536)

                    # Ignore delays which are too long to be true, and only count one
                    # measurement per RTCP SR.
                    if rtt >= 0 and remote.roundTripTime is None:
                        remote.roundTripTime = rtt
                        remote.totalRoundTripTime += rtt
                        remote.roundTripTimeMeasurements += 1
        elif isinstance(packet, RtcpByePacket):
            # Stop requesting retransmissions from the source (RFC 4588 section 5.3).
            if (
                self.__nack_generator is not None
                and self.__last_packet is not None
                and self.__last_packet[0] in packet.sources
            ):
                self.__nack_generator.missing.clear()

    async def _handle_rtp_packet(self, packet: RtpPacket, arrival_time_ms: int) -> None:
        """
        Handle an incoming RTP packet.
        """
        self.__log_debug("< %s", packet)

        # If the receiver is disabled, discard the packet.
        if not self._enabled:
            return

        # feed bitrate estimator
        if self.__remote_bitrate_estimator is not None:
            if packet.extensions.abs_send_time is not None:
                remb = self.__remote_bitrate_estimator.add(
                    abs_send_time=packet.extensions.abs_send_time,
                    arrival_time_ms=arrival_time_ms,
                    payload_size=len(packet.payload) + packet.padding_size,
                    ssrc=packet.ssrc,
                )
                if self.__rtcp_ssrc is not None and remb is not None:
                    # send Receiver Estimated Maximum Bitrate feedback
                    rtcp_packet = RtcpPsfbPacket(
                        fmt=RTCP_PSFB_APP,
                        ssrc=self.__rtcp_ssrc,
                        media_ssrc=0,
                        fci=pack_remb_fci(*remb),
                    )
                    await self._send_rtcp([rtcp_packet])

        # keep track of sources
        self.__active_ssrc[packet.ssrc] = (time.monotonic(), clock.current_datetime())

        # check the codec is known
        codec = self.__codecs.get(packet.payload_type)
        if codec is None:
            self.__log_debug(
                "x RTP packet with unknown payload type %d", packet.payload_type
            )
            return

        # Feed the RTCP statistics.
        if packet.ssrc not in self.__remote_streams:
            self.__remote_streams[packet.ssrc] = StreamStatistics(codec.clockRate)
        self.__remote_streams[packet.ssrc].add(packet)

        # Unwrap a retransmission packet.
        retransmitted = is_rtx(codec)
        if retransmitted:
            original_ssrc = self.__rtx_ssrc.get(packet.ssrc)
            if original_ssrc is None:
                self.__log_debug("x RTX packet from unknown SSRC %d", packet.ssrc)
                return

            apt = codec.parameters.get("apt")
            if (
                len(packet.payload) < 2
                or not isinstance(apt, int)
                or apt not in self.__codecs
            ):
                return

            packet = unwrap_rtx(packet, payload_type=apt, ssrc=original_ssrc)
            codec = self.__codecs[apt]

            # Retransmissions count towards the media stream's stats (webrtc-stats,
            # "inbound-rtp"), but not its RTCP statistics (RFC 4588 section 6.2).
            media_stream = self.__remote_streams.get(original_ssrc)
            if media_stream is not None:
                media_stream.retransmitted_packets_received += 1
                media_stream.retransmitted_bytes_received += len(packet.payload)

        # send NACKs for any missing any packets
        if self.__nack_generator is not None and self.__nack_generator.add(packet):
            await self._send_rtcp_nack(
                packet.ssrc, sorted(self.__nack_generator.missing)
            )

        # parse codec-specific information
        try:
            if packet.payload:
                packet._data, packet._starts_frame = depayload(codec, packet.payload)
                if self.__kind == "video":
                    packet._is_keyframe = is_keyframe(codec, packet._data)
            else:
                packet._data = b""
        except ValueError as exc:
            self.__log_debug("x RTP payload parsing failed: %s", exc)
            return

        if packet._data and not retransmitted:
            self.__last_packet = (packet.ssrc, time.monotonic())

        # Try to re-assemble encoded frames.
        pli_flag, encoded_frames = self.__jitter_buffer.add(
            packet, retransmitted=retransmitted
        )
        await self._handle_encoded_frames(
            codec, packet.ssrc, encoded_frames, pli_flag=pli_flag
        )

    async def _retry_feedback(self) -> None:
        """
        Send a PLI if no frame could be decoded for some time, and repeat feedback
        which was not answered, whether or not packets still arrive.
        """
        if (
            not self._enabled
            or self.__decoder_thread is None
            or self.__last_packet is None
            or not isinstance(self.__jitter_buffer, VideoJitterBuffer)
        ):
            return
        media_ssrc, received_at = self.__last_packet
        now = time.monotonic()

        # The NACK or the retransmission may have been lost (RFC 4588 section 6.3).
        if self.__nack_generator.retry():
            await self._send_rtcp_nack(
                media_ssrc, sorted(self.__nack_generator.missing)
            )

        # A pause between frames is not a reason to send a PLI.
        if not self.__keyframe_required and not self.__jitter_buffer.has_media:
            self.__waiting_since = None
            return
        if self.__waiting_since is None:
            self.__waiting_since = now

        # Leave the keyframe some time to arrive before repeating a PLI, and stop if
        # the sender is gone.
        timeout = KEYFRAME_TIMEOUT if self.__keyframe_required else FRAME_TIMEOUT
        if (
            now - self.__waiting_since >= timeout
            and (self.__last_pli is None or now - self.__last_pli >= PLI_RETRY_INTERVAL)
            and now - received_at < PLI_RETRY_TIMEOUT
        ):
            self.__last_pli = now
            await self._send_rtcp_pli(media_ssrc)

    async def _run_feedback(self) -> None:
        while True:
            await asyncio.sleep(FEEDBACK_CHECK_INTERVAL)
            await self._retry_feedback()

    async def _run_rtcp(self) -> None:
        self.__log_debug("- RTCP started")
        self.__rtcp_started.set()

        try:
            while True:
                # The interval between RTCP packets is varied randomly over the
                # range [0.5, 1.5] times the calculated interval.
                await asyncio.sleep(0.5 + random.random())

                # Report sources heard since their last report, 31 at most and in
                # round-robin order so all of them get reported (RFC 3550 section 6.4).
                ssrcs = [
                    ssrc
                    for ssrc, stream in self.__remote_streams.items()
                    if stream.heard_since_report
                ][:31]
                reports = []
                for ssrc in ssrcs:
                    stream = self.__remote_streams[ssrc]
                    lsr = 0
                    dlsr = 0
                    if ssrc in self.__lsr:
                        lsr = self.__lsr[ssrc]
                        delay = time.monotonic() - self.__lsr_time[ssrc]
                        if delay > 0 and delay < 65536:
                            dlsr = int(delay * 65536)

                    reports.append(
                        RtcpReceiverInfo(
                            ssrc=ssrc,
                            fraction_lost=stream.fraction_lost,
                            packets_lost=stream.packets_lost,
                            highest_sequence=stream.max_seq,
                            jitter=stream.jitter,
                            lsr=lsr,
                            dlsr=dlsr,
                        )
                    )

                if self.__rtcp_ssrc is not None:
                    # Mark the sources as reported and move them to the end of the
                    # dict, so the others come first next time.
                    for ssrc in ssrcs:
                        stream = self.__remote_streams.pop(ssrc)
                        stream.heard_since_report = False
                        self.__remote_streams[ssrc] = stream

                    # Send an RR even with nothing to report (RFC 3550 section 6.4.2).
                    packets: list[AnyRtcpPacket] = [
                        RtcpRrPacket(ssrc=self.__rtcp_ssrc, reports=reports)
                    ]

                    # Compound packets include an SDES CNAME (RFC 3550 section 6.1).
                    if self.__rtcp_cname is not None:
                        packets.append(
                            RtcpSdesPacket.cname(self.__rtcp_ssrc, self.__rtcp_cname)
                        )

                    # Measure the round-trip time to the sender of the media being
                    # received (RFC 3611 section 4.4).
                    if self._rcvr_rtt and reports:
                        packets.append(self.__create_rrtr_packet(self.__rtcp_ssrc))

                    await self._send_rtcp(packets)

        except asyncio.CancelledError:
            pass

        self.__log_debug("- RTCP finished")
        self.__rtcp_exited.set()

    async def _send_rtcp(self, packets: list[AnyRtcpPacket]) -> None:
        payload = b""
        for packet in packets:
            self.__log_debug("> %s", packet)
            payload += bytes(packet)

        try:
            await self.transport._send_rtp(payload)
        except ConnectionError:
            pass

    async def _send_rtcp_nack(self, media_ssrc: int, lost: list[int]) -> None:
        """
        Send an RTCP packet to report missing RTP packets.
        """
        if self.__rtcp_ssrc is not None:
            packet = RtcpRtpfbPacket(
                fmt=RTCP_RTPFB_NACK, ssrc=self.__rtcp_ssrc, media_ssrc=media_ssrc
            )
            packet.lost = lost
            stream = self.__remote_streams.get(media_ssrc)
            if stream is not None:
                stream.nack_count += 1
            await self._send_rtcp([packet])

    async def _send_rtcp_pli(self, media_ssrc: int) -> None:
        """
        Send an RTCP packet to report picture loss.
        """
        if self.__rtcp_ssrc is not None:
            packet = RtcpPsfbPacket(
                fmt=RTCP_PSFB_PLI, ssrc=self.__rtcp_ssrc, media_ssrc=media_ssrc
            )
            await self._send_rtcp([packet])

    def _set_rtcp_cname(self, cname: str) -> None:
        self.__rtcp_cname = cname

    def _set_rtcp_ssrc(self, ssrc: int) -> None:
        self.__rtcp_ssrc = ssrc

    def __create_rrtr_packet(self, ssrc: int) -> RtcpXrPacket:
        """
        Create a packet asking for the round-trip time, and note when it is sent.
        """
        now = time.monotonic()
        ntp_timestamp = clock.current_ntp_time()

        # An answer may still arrive after the next block is sent.
        self.__rrtr_times = {
            lrr: sent_at
            for lrr, sent_at in self.__rrtr_times.items()
            if now - sent_at < RRTR_TIMEOUT
        }
        self.__rrtr_times[(ntp_timestamp >> 16) & 0xFFFFFFFF] = now
        return RtcpXrPacket(ssrc=ssrc, ntp_timestamp=ntp_timestamp)

    def __stats_object_id(self, stats_type: str, ssrc: int) -> str:
        return f"{stats_type}_{self.__stats_id}_{ssrc}"

    def __stop_decoder(self) -> None:
        """
        Stop the decoder thread, which will in turn stop the track.
        """
        if self.__decoder_thread:
            self.__decoder_queue.put(None)
            self.__decoder_thread.join()
            self.__decoder_thread = None
