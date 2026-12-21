import asyncio
import datetime
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aiortc.rtcdtlstransport import (
    MAX_DATAGRAM_LENGTH,
    SRTP_AEAD_AES_256_GCM,
    SRTP_AES128_CM_SHA1_80,
    RTCCertificate,
    RTCDtlsFingerprint,
    RTCDtlsParameters,
    RTCDtlsTransport,
    RtpRouter,
    dtls_record_length,
    pack_dtls_records,
)
from aiortc.rtcicetransport import RTCIceTransport
from aiortc.rtcrtpparameters import (
    RTCRtpCodecParameters,
    RTCRtpDecodingParameters,
    RTCRtpHeaderExtensionParameters,
    RTCRtpReceiveParameters,
)
from aiortc.rtp import (
    RTCP_PSFB_APP,
    RTCP_PSFB_PLI,
    RTCP_RTPFB_NACK,
    AnyRtcpPacket,
    RtcpByePacket,
    RtcpDlrrInfo,
    RtcpPsfbPacket,
    RtcpReceiverInfo,
    RtcpRrPacket,
    RtcpRtpfbPacket,
    RtcpSenderInfo,
    RtcpSrPacket,
    RtcpXrPacket,
    RtpPacket,
    pack_remb_fci,
)
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from OpenSSL import SSL

from .utils import asynctest, dummy_ice_transport_pair, load, set_loss_pattern

RTP = load("rtp.bin")
RTCP = load("rtcp_sr.bin")


class BrokenDataReceiver:
    def __init__(self) -> None:
        self.disconnected = False

    async def _handle_data(self, data: bytes) -> None:
        raise Exception("some error")

    def _handle_disconnect(self) -> None:
        self.disconnected = True


class DummyDataReceiver:
    def __init__(self) -> None:
        self.data: list[bytes] = []
        self.disconnected = False

    async def _handle_data(self, data: bytes) -> None:
        self.data.append(data)

    def _handle_disconnect(self) -> None:
        self.disconnected = True


class DummyRtpReceiver:
    def __init__(self) -> None:
        self.rtp_packets: list[RtpPacket] = []
        self.rtcp_packets: list[AnyRtcpPacket] = []

    def _handle_disconnect(self) -> None:
        pass

    async def _handle_rtp_packet(self, packet: RtpPacket, arrival_time_ms: int) -> None:
        self.rtp_packets.append(packet)

    async def _handle_rtcp_packet(self, packet: AnyRtcpPacket) -> None:
        self.rtcp_packets.append(packet)


class DummyRtpSender:
    _rtx_ssrc = 0
    _ssrc = 0

    async def _handle_rtcp_packet(self, packet: AnyRtcpPacket) -> None:
        pass


def dtls_ciphertext(length: int, first_byte: int) -> bytes:
    """
    Build a DTLS 1.3 encrypted record whose header ends with the length.
    """
    sequence_number = bytes(2 if first_byte & 0x08 else 1)
    return (
        bytes([first_byte])
        + sequence_number
        + length.to_bytes(2, "big")
        + bytes(length)
    )


def dtls_plaintext(length: int) -> bytes:
    """
    Build a DTLS 1.2 handshake record.
    """
    return bytes([22, 254, 253]) + bytes(8) + length.to_bytes(2, "big") + bytes(length)


def generate_large_certificate() -> RTCCertificate:
    """
    Generate a certificate which does not fit in a single datagram.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "aiortc")])
    now = datetime.datetime.now(tz=datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(
            x509.UnrecognizedExtension(x509.ObjectIdentifier("2.999.1"), bytes(2000)),
            critical=False,
        )
    )
    return RTCCertificate(key=key, cert=builder.sign(key, hashes.SHA256()))


def record_datagrams(transport: RTCIceTransport) -> list[bytes]:
    """
    Keep a copy of the datagrams sent over the transport.
    """
    datagrams: list[bytes] = []
    send = transport._send

    async def record(data: bytes) -> None:
        datagrams.append(data)
        await send(data)

    transport._send = record
    return datagrams


class PackDtlsRecordsTest(TestCase):
    def test_ciphertext(self) -> None:
        # 16 bit and 8 bit sequence numbers.
        record1 = dtls_ciphertext(700, first_byte=0x2E)
        record2 = dtls_ciphertext(700, first_byte=0x26)
        record3 = dtls_ciphertext(100, first_byte=0x2F)
        self.assertEqual(len(record1), 705)
        self.assertEqual(len(record2), 704)
        self.assertEqual(
            pack_dtls_records(record1 + record2 + record3),
            [record1, record2 + record3],
        )

    def test_ciphertext_without_length(self) -> None:
        record1 = dtls_plaintext(100)
        # Neither a length, nor a length we can find after a connection ID.
        for first_byte in [0x2A, 0x3E]:
            record2 = bytes([first_byte]) + bytes(200)
            self.assertEqual(pack_dtls_records(record1 + record2), [record1 + record2])

        record1 = dtls_plaintext(1100)
        record2 = bytes([0x2A]) + bytes(200)
        self.assertEqual(pack_dtls_records(record1 + record2), [record1, record2])

    def test_empty(self) -> None:
        self.assertEqual(pack_dtls_records(b""), [])

    def test_large_record(self) -> None:
        small = dtls_plaintext(100)
        large = dtls_plaintext(MAX_DATAGRAM_LENGTH)
        self.assertEqual(pack_dtls_records(large), [large])
        self.assertEqual(
            pack_dtls_records(small + large + small), [small, large, small]
        )

    def test_plaintext(self) -> None:
        record = dtls_plaintext(500)
        self.assertEqual(len(record), 513)
        self.assertEqual(pack_dtls_records(record), [record])
        self.assertEqual(pack_dtls_records(2 * record), [2 * record])
        self.assertEqual(pack_dtls_records(3 * record), [2 * record, record])
        self.assertEqual(
            pack_dtls_records(5 * record), [2 * record, 2 * record, record]
        )


class RTCCertificateTest(TestCase):
    def test_generate(self) -> None:
        certificate = RTCCertificate.generateCertificate()
        self.assertIsNotNone(certificate)

        expires = certificate.expires
        self.assertIsNotNone(expires)
        self.assertIsInstance(expires, datetime.datetime)

        fingerprints = certificate.getFingerprints()
        self.assertEqual(len(fingerprints), 3)
        self.assertEqual(fingerprints[0].algorithm, "sha-256")
        self.assertEqual(len(fingerprints[0].value), 95)
        self.assertEqual(fingerprints[1].algorithm, "sha-384")
        self.assertEqual(len(fingerprints[1].value), 143)
        self.assertEqual(fingerprints[2].algorithm, "sha-512")
        self.assertEqual(len(fingerprints[2].value), 191)


class RTCDtlsTransportTest(TestCase):
    def assertCounters(
        self,
        transport_a: RTCDtlsTransport,
        transport_b: RTCDtlsTransport,
        packets_sent_a: int,
        packets_sent_b: int,
    ) -> None:
        stats_a = transport_a._get_stats()[transport_a._stats_id]
        stats_b = transport_b._get_stats()[transport_b._stats_id]

        self.assertEqual(stats_a.packetsSent, packets_sent_a)
        self.assertEqual(stats_a.packetsReceived, packets_sent_b)
        self.assertGreater(stats_a.bytesSent, 0)
        self.assertGreater(stats_a.bytesReceived, 0)

        self.assertEqual(stats_b.packetsSent, packets_sent_b)
        self.assertEqual(stats_b.packetsReceived, packets_sent_a)
        self.assertGreater(stats_b.bytesSent, 0)
        self.assertGreater(stats_b.bytesReceived, 0)

        self.assertEqual(stats_a.bytesSent, stats_b.bytesReceived)
        self.assertEqual(stats_b.bytesSent, stats_a.bytesReceived)

    @asynctest
    async def test_data(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])
        receiver1 = DummyDataReceiver()
        session1._register_data_receiver(receiver1)

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])
        receiver2 = DummyDataReceiver()
        session2._register_data_receiver(receiver2)

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )

        # send encypted data
        await session1._send_data(b"ping")
        await asyncio.sleep(0.1)
        self.assertEqual(receiver2.data, [b"ping"])

        await session2._send_data(b"pong")
        await asyncio.sleep(0.1)
        self.assertEqual(receiver1.data, [b"pong"])
        self.assertFalse(receiver1.disconnected)
        self.assertFalse(receiver2.disconnected)

        # Shutdown.
        await session1.stop()
        await asyncio.sleep(0.1)
        self.assertEqual(session1.state, "closed")
        self.assertEqual(session2.state, "closed")
        self.assertTrue(receiver1.disconnected)
        self.assertTrue(receiver2.disconnected)

        # try closing again
        await session1.stop()
        await session2.stop()

        # try sending after close
        with self.assertRaises(ConnectionError):
            await session1._send_data(b"foo")

    @asynctest
    async def test_data_handler_error(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])
        receiver1 = DummyDataReceiver()
        session1._register_data_receiver(receiver1)

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])
        receiver2 = BrokenDataReceiver()
        session2._register_data_receiver(receiver2)

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )

        # Send encrypted data, the error closes the transport.
        await session1._send_data(b"ping")
        await asyncio.sleep(0.1)
        self.assertEqual(session2.state, "closed")
        self.assertTrue(receiver2.disconnected)

        # Shutdown.
        await session1.stop()
        await session2.stop()

    @asynctest
    async def test_rtp(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])
        receiver1 = DummyRtpReceiver()
        session1._register_rtp_receiver(
            receiver1,
            RTCRtpReceiveParameters(
                codecs=[
                    RTCRtpCodecParameters(
                        mimeType="audio/PCMU", clockRate=8000, payloadType=0
                    )
                ],
                encodings=[RTCRtpDecodingParameters(ssrc=1831097322, payloadType=0)],
            ),
        )

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])
        receiver2 = DummyRtpReceiver()
        session2._register_rtp_receiver(
            receiver2,
            RTCRtpReceiveParameters(
                codecs=[
                    RTCRtpCodecParameters(
                        mimeType="audio/PCMU", clockRate=8000, payloadType=0
                    )
                ],
                encodings=[RTCRtpDecodingParameters(ssrc=4028317929, payloadType=0)],
            ),
        )

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )
        await asyncio.sleep(0.1)

        # The number of handshake packets depends on the DTLS version.
        sent1 = session1._get_stats()[session1._stats_id].packetsSent
        sent2 = session2._get_stats()[session2._stats_id].packetsSent
        self.assertCounters(session1, session2, sent1, sent2)

        # Send RTP.
        await session1._send_rtp(RTP)
        await asyncio.sleep(0.1)
        self.assertCounters(session1, session2, sent1 + 1, sent2)
        self.assertEqual(len(receiver2.rtcp_packets), 0)
        self.assertEqual(len(receiver2.rtp_packets), 1)

        # Send RTCP.
        await session2._send_rtp(RTCP)
        await asyncio.sleep(0.1)
        self.assertCounters(session1, session2, sent1 + 1, sent2 + 1)
        self.assertEqual(len(receiver1.rtcp_packets), 1)
        self.assertEqual(len(receiver1.rtp_packets), 0)

        # Shut down.
        await session1.stop()
        await asyncio.sleep(0.1)
        self.assertCounters(session1, session2, sent1 + 2, sent2 + 1)
        self.assertEqual(session1.state, "closed")
        self.assertEqual(session2.state, "closed")

        # try closing again
        await session1.stop()
        await session2.stop()

        # try sending after close
        with self.assertRaises(ConnectionError):
            await session1._send_rtp(RTP)

    @asynctest
    async def test_rtp_malformed(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])

        # receive truncated RTP
        await session1._handle_rtp_data(RTP[0:8], 0)

        # receive truncated RTCP
        await session1._handle_rtcp_data(RTCP[0:8])

    @asynctest
    async def test_rtp_malformed_values(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])
        receiver1 = DummyRtpReceiver()
        session1._register_rtp_receiver(
            receiver1,
            RTCRtpReceiveParameters(
                codecs=[
                    RTCRtpCodecParameters(
                        mimeType="audio/PCMU", clockRate=8000, payloadType=0
                    )
                ],
                encodings=[RTCRtpDecodingParameters(ssrc=1234, payloadType=0)],
                headerExtensions=[
                    RTCRtpHeaderExtensionParameters(
                        id=1,
                        uri="http://www.webrtc.org/experiments/rtp-hdrext/abs-send-time",
                    )
                ],
            ),
        )

        # receive RTP with a 2-byte abs-send-time
        await session1._handle_rtp_data(
            b"\x90\x00\x00\x01\x00\x00\x00\x00\x00\x00\x04\xd2"
            + b"\xbe\xde\x00\x01\x11\x12\x34\x00",
            0,
        )
        self.assertEqual(len(receiver1.rtp_packets), 1)

        # receive a REMB announcing more SSRCs than it carries
        await session1._handle_rtcp_data(
            bytes(
                RtcpPsfbPacket(
                    fmt=RTCP_PSFB_APP,
                    ssrc=4321,
                    media_ssrc=0,
                    fci=b"REMB\x02\x00\x00\x00\x00\x00\x04\xd2",
                )
            )
        )

    @asynctest
    async def test_srtp_unprotect_error(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])
        receiver1 = DummyRtpReceiver()
        session1._register_rtp_receiver(
            receiver1,
            RTCRtpReceiveParameters(
                codecs=[
                    RTCRtpCodecParameters(
                        mimeType="audio/PCMU", clockRate=8000, payloadType=0
                    )
                ],
                encodings=[RTCRtpDecodingParameters(ssrc=1831097322, payloadType=0)],
            ),
        )

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])
        receiver2 = DummyRtpReceiver()
        session2._register_rtp_receiver(
            receiver2,
            RTCRtpReceiveParameters(
                codecs=[
                    RTCRtpCodecParameters(
                        mimeType="audio/PCMU", clockRate=8000, payloadType=0
                    )
                ],
                encodings=[RTCRtpDecodingParameters(ssrc=4028317929, payloadType=0)],
            ),
        )

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )

        # send same RTP twice, to trigger error on the receiver side:
        # "replay check failed (bad index)"
        await session1._send_rtp(RTP)
        await session1._send_rtp(RTP)
        await asyncio.sleep(0.1)
        self.assertEqual(len(receiver2.rtcp_packets), 0)
        self.assertEqual(len(receiver2.rtp_packets), 1)

        # shutdown
        await session1.stop()
        await session2.stop()

    @asynctest
    async def test_abrupt_disconnect(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )

        # break connections -> tasks exits
        await transport1.stop()
        await transport2.stop()
        await asyncio.sleep(0.1)

        # close DTLS
        await session1.stop()
        await session2.stop()

        # check outcome
        self.assertEqual(session1.state, "closed")
        self.assertEqual(session2.state, "closed")

    @asynctest
    async def test_abrupt_disconnect_2(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )

        def fake_write_ssl() -> None:
            raise ConnectionError

        session1._write_ssl = fake_write_ssl  # type: ignore

        # close DTLS -> ConnectionError
        await session1.stop()
        await session2.stop()
        await asyncio.sleep(0.1)

        # check outcome
        self.assertEqual(session1.state, "closed")
        self.assertEqual(session2.state, "closed")

    @asynctest
    async def test_bad_client_fingerprint(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])

        bogus_parameters = RTCDtlsParameters(
            fingerprints=[
                RTCDtlsFingerprint(algorithm="sha-256", value="bogus_fingerprint")
            ]
        )
        await asyncio.gather(
            session1.start(bogus_parameters),
            session2.start(session1.getLocalParameters()),
        )
        self.assertEqual(session1.state, "failed")
        self.assertEqual(session2.state, "connected")

        await session1.stop()
        await session2.stop()

    @patch("aiortc.rtcdtlstransport.SSL.Connection.do_handshake")
    @asynctest
    async def test_handshake_error(self, mock_do_handshake: MagicMock) -> None:
        mock_do_handshake.side_effect = SSL.Error(
            [("SSL routines", "", "decryption failed or bad record mac")]
        )

        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )
        self.assertEqual(session1.state, "failed")
        self.assertEqual(session2.state, "failed")

        await session1.stop()
        await session2.stop()

    @asynctest
    async def test_handshake_error_no_common_srtp_profile(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])
        session1._srtp_profiles = [SRTP_AEAD_AES_256_GCM]

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])
        session2._srtp_profiles = [SRTP_AES128_CM_SHA1_80]

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )
        self.assertEqual(session1.state, "failed")
        self.assertEqual(session2.state, "failed")

        await session1.stop()
        await session2.stop()

    @asynctest
    async def test_retransmit_after_handshake(self) -> None:
        transport1, transport2 = dummy_ice_transport_pair()

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )
        self.assertEqual(session1.state, "connected")
        self.assertIsNone(session1._ssl.DTLSv1_get_timeout())

        await session1.stop()
        await session2.stop()

    @asynctest
    async def test_large_flight(self) -> None:
        """
        Flights which do not fit in a datagram are sent as whole records.
        """
        transport1, transport2 = dummy_ice_transport_pair()
        datagrams1 = record_datagrams(transport1)
        datagrams2 = record_datagrams(transport2)

        certificate1 = generate_large_certificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])

        certificate2 = generate_large_certificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )
        self.assertEqual(session1.state, "connected")
        self.assertEqual(session2.state, "connected")

        for datagrams in [datagrams1, datagrams2]:
            self.assertGreater(sum(len(datagram) for datagram in datagrams), 2000)
            for datagram in datagrams:
                self.assertLessEqual(len(datagram), MAX_DATAGRAM_LENGTH)

            # The certificate is split into records which fill the MTU.
            self.assertIn(
                MAX_DATAGRAM_LENGTH,
                [dtls_record_length(datagram, 0) for datagram in datagrams],
            )

        await session1.stop()
        await session2.stop()

    @asynctest
    async def test_lossy_channel(self) -> None:
        """
        Transport with 25% loss eventually connects.
        """
        transport1, transport2 = dummy_ice_transport_pair()
        loss_pattern = [True, False, False, False]
        set_loss_pattern(transport1, loss_pattern)
        set_loss_pattern(transport2, loss_pattern)

        certificate1 = RTCCertificate.generateCertificate()
        session1 = RTCDtlsTransport(transport1, [certificate1])

        certificate2 = RTCCertificate.generateCertificate()
        session2 = RTCDtlsTransport(transport2, [certificate2])

        await asyncio.gather(
            session1.start(session2.getLocalParameters()),
            session2.start(session1.getLocalParameters()),
        )

        await session1.stop()
        await session2.stop()


class RtpRouterTest(TestCase):
    def test_route_rtcp(self) -> None:
        receiver = DummyRtpReceiver()
        sender = DummyRtpSender()

        router = RtpRouter()
        router.register_receiver(receiver, ssrcs=[1234, 2345], payload_types=[96, 97])
        router.register_sender(sender, ssrc=3456)

        # BYE
        packet: AnyRtcpPacket = RtcpByePacket(sources=[1234, 2345])
        self.assertEqual(router.route_rtcp(packet), set([receiver]))

        # RR
        packet = RtcpRrPacket(
            ssrc=1234,
            reports=[
                RtcpReceiverInfo(
                    ssrc=3456,
                    fraction_lost=0,
                    packets_lost=0,
                    highest_sequence=630,
                    jitter=1906,
                    lsr=0,
                    dlsr=0,
                )
            ],
        )
        self.assertEqual(router.route_rtcp(packet), set([sender]))

        # SR
        packet = RtcpSrPacket(
            ssrc=1234,
            sender_info=RtcpSenderInfo(
                ntp_timestamp=0, rtp_timestamp=0, packet_count=0, octet_count=0
            ),
            reports=[
                RtcpReceiverInfo(
                    ssrc=3456,
                    fraction_lost=0,
                    packets_lost=0,
                    highest_sequence=630,
                    jitter=1906,
                    lsr=0,
                    dlsr=0,
                )
            ],
        )
        self.assertEqual(router.route_rtcp(packet), set([receiver, sender]))

        # PSFB - PLI
        packet = RtcpPsfbPacket(fmt=RTCP_PSFB_PLI, ssrc=1234, media_ssrc=3456)
        self.assertEqual(router.route_rtcp(packet), set([sender]))

        # PSFB - REMB
        packet = RtcpPsfbPacket(
            fmt=RTCP_PSFB_APP,
            ssrc=1234,
            media_ssrc=0,
            fci=pack_remb_fci(4160000, [3456]),
        )
        self.assertEqual(router.route_rtcp(packet), set([sender]))

        # PSFB - JUNK
        packet = RtcpPsfbPacket(fmt=RTCP_PSFB_APP, ssrc=1234, media_ssrc=0, fci=b"JUNK")
        self.assertEqual(router.route_rtcp(packet), set())

        # RTPFB
        packet = RtcpRtpfbPacket(fmt=RTCP_RTPFB_NACK, ssrc=1234, media_ssrc=3456)
        self.assertEqual(router.route_rtcp(packet), set([sender]))

        # XR - RRTR
        packet = RtcpXrPacket(ssrc=4567, ntp_timestamp=0)
        self.assertEqual(router.route_rtcp(packet), set([sender]))

        # XR - DLRR
        packet = RtcpXrPacket(ssrc=1234, dlrr=[RtcpDlrrInfo(ssrc=3456, lrr=1, dlrr=1)])
        self.assertEqual(router.route_rtcp(packet), set([receiver]))

        # XR - other blocks
        packet = RtcpXrPacket(ssrc=1234)
        self.assertEqual(router.route_rtcp(packet), set())

    def test_route_rtp(self) -> None:
        receiver1 = DummyRtpReceiver()
        receiver2 = DummyRtpReceiver()

        router = RtpRouter()
        router.register_receiver(receiver1, ssrcs=[1234, 2345], payload_types=[96, 97])
        router.register_receiver(receiver2, ssrcs=[3456, 4567], payload_types=[98, 99])

        # known SSRC and payload type
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=1234, payload_type=96)), receiver1
        )
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=2345, payload_type=97)), receiver1
        )
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=3456, payload_type=98)), receiver2
        )
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=4567, payload_type=99)), receiver2
        )

        # unknown SSRC, known payload type
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=5678, payload_type=96)), receiver1
        )
        self.assertEqual(router.learned_ssrc_table[5678], receiver1)

        # unknown SSRC and payload type
        self.assertEqual(router.route_rtp(RtpPacket(ssrc=6789, payload_type=100)), None)

    def test_route_rtp_ambiguous_payload_type(self) -> None:
        receiver1 = DummyRtpReceiver()
        receiver2 = DummyRtpReceiver()

        router = RtpRouter()
        router.register_receiver(receiver1, ssrcs=[1234, 2345], payload_types=[96, 97])
        router.register_receiver(receiver2, ssrcs=[3456, 4567], payload_types=[96, 97])

        # known SSRC and payload type
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=1234, payload_type=96)), receiver1
        )
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=2345, payload_type=97)), receiver1
        )
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=3456, payload_type=96)), receiver2
        )
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=4567, payload_type=97)), receiver2
        )

        # unknown SSRC, ambiguous payload type
        self.assertEqual(router.route_rtp(RtpPacket(ssrc=5678, payload_type=96)), None)
        self.assertEqual(router.route_rtp(RtpPacket(ssrc=5678, payload_type=97)), None)

    def test_route_rtp_reconfigured(self) -> None:
        receiver1 = DummyRtpReceiver()
        receiver2 = DummyRtpReceiver()

        router = RtpRouter()
        router.register_receiver(receiver1, ssrcs=[1234], payload_types=[96])

        # Learn an SSRC from its payload type.
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=5678, payload_type=96)), receiver1
        )

        # Share the payload type, then signal a new SSRC for the first receiver.
        router.register_receiver(receiver2, ssrcs=[3456], payload_types=[96])
        router.register_receiver(receiver1, ssrcs=[2345], payload_types=[96])

        # The old SSRC is no longer routed, but the learned one still is.
        self.assertEqual(router.route_rtp(RtpPacket(ssrc=1234, payload_type=96)), None)
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=2345, payload_type=96)), receiver1
        )
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=5678, payload_type=96)), receiver1
        )

        # An SSRC signalled in the SDP takes precedence over a learned one.
        router.register_receiver(receiver2, ssrcs=[5678], payload_types=[96])
        self.assertEqual(
            router.route_rtp(RtpPacket(ssrc=5678, payload_type=96)), receiver2
        )
