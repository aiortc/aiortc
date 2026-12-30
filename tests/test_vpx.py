import fractions
import io
from contextlib import redirect_stderr
from unittest import TestCase

import av
from aiortc.codecs import get_decoder, get_encoder
from aiortc.codecs.base import EncoderConfig
from aiortc.codecs.vpx import (
    Vp8Decoder,
    Vp8Encoder,
    VpxPayloadDescriptor,
    number_of_threads,
    vp8_depayload,
    vp8_is_keyframe,
)
from aiortc.jitterbuffer import JitterFrame
from aiortc.rtcrtpparameters import RTCRtpCodecParameters

from .codecs import ENCODER_CONFIG, MAX_PAYLOAD_SIZE, CodecTestCase

VP8_CODEC = RTCRtpCodecParameters(
    mimeType="video/VP8", clockRate=90000, payloadType=100
)


class VpxPayloadDescriptorTest(TestCase):
    def test_no_picture_id(self) -> None:
        descr, rest = VpxPayloadDescriptor.parse(b"\x10")
        self.assertEqual(descr.partition_start, 1)
        self.assertEqual(descr.partition_id, 0)
        self.assertEqual(descr.picture_id, None)
        self.assertEqual(descr.tl0picidx, None)
        self.assertEqual(descr.tid, None)
        self.assertEqual(descr.keyidx, None)
        self.assertEqual(bytes(descr), b"\x10")
        self.assertEqual(repr(descr), "VpxPayloadDescriptor(S=1, PID=0, pic_id=None)")

        self.assertEqual(rest, b"")

    def test_short_picture_id_17(self) -> None:
        """
        From RFC 7741 - 4.6.3
        """
        descr, rest = VpxPayloadDescriptor.parse(b"\x90\x80\x11")
        self.assertEqual(descr.partition_start, 1)
        self.assertEqual(descr.partition_id, 0)
        self.assertEqual(descr.picture_id, 17)
        self.assertEqual(descr.tl0picidx, None)
        self.assertEqual(descr.tid, None)
        self.assertEqual(descr.keyidx, None)
        self.assertEqual(bytes(descr), b"\x90\x80\x80\x11")
        self.assertEqual(repr(descr), "VpxPayloadDescriptor(S=1, PID=0, pic_id=17)")

        self.assertEqual(rest, b"")

    def test_short_picture_id_127(self) -> None:
        descr, rest = VpxPayloadDescriptor.parse(b"\x90\x80\x7f")
        self.assertEqual(descr.partition_start, 1)
        self.assertEqual(descr.partition_id, 0)
        self.assertEqual(descr.picture_id, 127)
        self.assertEqual(descr.tl0picidx, None)
        self.assertEqual(descr.tid, None)
        self.assertEqual(descr.keyidx, None)
        self.assertEqual(bytes(descr), b"\x90\x80\x80\x7f")

        self.assertEqual(rest, b"")

    def test_long_picture_id_128(self) -> None:
        descr, rest = VpxPayloadDescriptor.parse(b"\x90\x80\x80\x80")
        self.assertEqual(descr.partition_start, 1)
        self.assertEqual(descr.partition_id, 0)
        self.assertEqual(descr.picture_id, 128)
        self.assertEqual(descr.tl0picidx, None)
        self.assertEqual(descr.tid, None)
        self.assertEqual(descr.keyidx, None)
        self.assertEqual(bytes(descr), b"\x90\x80\x80\x80")

        self.assertEqual(rest, b"")

    def test_long_picture_id_4711(self) -> None:
        """
        From RFC 7741 - 4.6.5
        """
        descr, rest = VpxPayloadDescriptor.parse(b"\x90\x80\x92\x67")
        self.assertEqual(descr.partition_start, 1)
        self.assertEqual(descr.partition_id, 0)
        self.assertEqual(descr.picture_id, 4711)
        self.assertEqual(descr.tl0picidx, None)
        self.assertEqual(descr.tid, None)
        self.assertEqual(descr.keyidx, None)
        self.assertEqual(bytes(descr), b"\x90\x80\x92\x67")

        self.assertEqual(rest, b"")

    def test_tl0picidx(self) -> None:
        descr, rest = VpxPayloadDescriptor.parse(b"\x90\xc0\x92\x67\x81")
        self.assertEqual(descr.partition_start, 1)
        self.assertEqual(descr.partition_id, 0)
        self.assertEqual(descr.picture_id, 4711)
        self.assertEqual(descr.tl0picidx, 129)
        self.assertEqual(descr.tid, None)
        self.assertEqual(descr.keyidx, None)
        self.assertEqual(bytes(descr), b"\x90\xc0\x92\x67\x81")

        self.assertEqual(rest, b"")

    def test_tid(self) -> None:
        descr, rest = VpxPayloadDescriptor.parse(b"\x90\x20\xe0")
        self.assertEqual(descr.partition_start, 1)
        self.assertEqual(descr.partition_id, 0)
        self.assertEqual(descr.picture_id, None)
        self.assertEqual(descr.tl0picidx, None)
        self.assertEqual(descr.tid, (3, 1))
        self.assertEqual(descr.keyidx, None)
        self.assertEqual(bytes(descr), b"\x90\x20\xe0")

        self.assertEqual(rest, b"")

    def test_keyidx(self) -> None:
        descr, rest = VpxPayloadDescriptor.parse(b"\x90\x10\x1f")
        self.assertEqual(descr.partition_start, 1)
        self.assertEqual(descr.partition_id, 0)
        self.assertEqual(descr.picture_id, None)
        self.assertEqual(descr.tl0picidx, None)
        self.assertEqual(descr.tid, None)
        self.assertEqual(descr.keyidx, 31)
        self.assertEqual(bytes(descr), b"\x90\x10\x1f")

        self.assertEqual(rest, b"")

    def test_truncated(self) -> None:
        with self.assertRaises(ValueError) as cm:
            VpxPayloadDescriptor.parse(b"")
        self.assertEqual(str(cm.exception), "VPX descriptor is too short")

        with self.assertRaises(ValueError) as cm:
            VpxPayloadDescriptor.parse(b"\x80")
        self.assertEqual(
            str(cm.exception), "VPX descriptor has truncated extended bits"
        )

        with self.assertRaises(ValueError) as cm:
            VpxPayloadDescriptor.parse(b"\x80\x80")
        self.assertEqual(str(cm.exception), "VPX descriptor has truncated PictureID")

        with self.assertRaises(ValueError) as cm:
            VpxPayloadDescriptor.parse(b"\x80\x80\x80")
        self.assertEqual(
            str(cm.exception), "VPX descriptor has truncated long PictureID"
        )

        with self.assertRaises(ValueError) as cm:
            VpxPayloadDescriptor.parse(b"\x80\x40")
        self.assertEqual(str(cm.exception), "VPX descriptor has truncated TL0PICIDX")

        with self.assertRaises(ValueError) as cm:
            VpxPayloadDescriptor.parse(b"\x80\x20")
        self.assertEqual(str(cm.exception), "VPX descriptor has truncated T/K")

        with self.assertRaises(ValueError) as cm:
            VpxPayloadDescriptor.parse(b"\x80\x10")
        self.assertEqual(str(cm.exception), "VPX descriptor has truncated T/K")


class Vp8Test(CodecTestCase):
    def test_decoder(self) -> None:
        decoder = get_decoder(VP8_CODEC)
        self.assertIsInstance(decoder, Vp8Decoder)

        # decode junk
        with redirect_stderr(io.StringIO()), self.assertRaises(av.InvalidDataError):
            decoder.decode(JitterFrame(data=b"123", timestamp=0))

    def test_encoder(self) -> None:
        encoder = self.ensureIsInstance(get_encoder(VP8_CODEC), Vp8Encoder)

        frame = self.create_video_frame(width=640, height=480, pts=0)
        payloads, timestamp = encoder.encode(frame, config=ENCODER_CONFIG)
        self.assertEqual(len(payloads), 1)
        self.assertTrue(len(payloads[0]) < MAX_PAYLOAD_SIZE)
        self.assertEqual(timestamp, 0)

        # change resolution
        frame = self.create_video_frame(width=320, height=240, pts=3000)
        payloads, timestamp = encoder.encode(frame, config=ENCODER_CONFIG)
        self.assertEqual(len(payloads), 1)
        self.assertTrue(len(payloads[0]) < MAX_PAYLOAD_SIZE)
        self.assertAlmostEqual(timestamp, 3000, delta=1)

    def test_depayload_starts_frame(self) -> None:
        self.assertEqual(vp8_depayload(b"\x10data"), (b"data", True))
        # The rest of the first partition, then the start of another one.
        self.assertEqual(vp8_depayload(b"\x00data"), (b"data", False))
        self.assertEqual(vp8_depayload(b"\x11data"), (b"data", False))

    def test_is_keyframe(self) -> None:
        encoder = get_encoder(VP8_CODEC)
        for pts, keyframe in [(0, True), (3000, False)]:
            frame = self.create_video_frame(width=640, height=480, pts=pts)
            payloads, timestamp = encoder.encode(frame, config=ENCODER_CONFIG)
            data = b"".join(vp8_depayload(p)[0] for p in payloads)
            self.assertEqual(vp8_is_keyframe(data), keyframe)

        self.assertFalse(vp8_is_keyframe(b"junk"))

    def test_encoder_rgb(self) -> None:
        encoder = self.ensureIsInstance(get_encoder(VP8_CODEC), Vp8Encoder)

        frame = self.create_video_frame(width=640, height=480, pts=0, format="rgb24")
        payloads, timestamp = encoder.encode(frame, config=ENCODER_CONFIG)
        self.assertEqual(len(payloads), 1)
        self.assertTrue(len(payloads[0]) < MAX_PAYLOAD_SIZE)
        self.assertEqual(timestamp, 0)

    def test_encoder_pack(self) -> None:
        encoder = self.ensureIsInstance(get_encoder(VP8_CODEC), Vp8Encoder)
        encoder.picture_id = 0

        packet = self.create_packet(payload=b"\x00", pts=1)
        payloads, timestamp = encoder.pack(packet, config=ENCODER_CONFIG)
        self.assertEqual(payloads, [b"\x90\x80\x80\x00\x00"])
        self.assertEqual(timestamp, 90)

    def test_encoder_reset(self) -> None:
        encoder = self.ensureIsInstance(get_encoder(VP8_CODEC), Vp8Encoder)
        encoder.picture_id = 0

        frame = self.create_video_frame(width=640, height=480, pts=0)
        encoder.encode(frame, config=ENCODER_CONFIG)

        # Changing the bitrate recreates the codec, starting from pts 3000.
        config = EncoderConfig(max_payload_size=MAX_PAYLOAD_SIZE, target_bitrate=600000)
        frame = self.create_video_frame(width=640, height=480, pts=3000)
        encoder.encode(frame, config=config)

        # After a reset, a new source can restart its timestamps, and the
        # PictureID keeps increasing.
        encoder.reset()
        frame = self.create_video_frame(width=640, height=480, pts=0)
        payloads, timestamp = encoder.encode(frame, config=ENCODER_CONFIG)
        descriptor, _ = VpxPayloadDescriptor.parse(payloads[0])
        self.assertEqual(descriptor.picture_id, 2)
        self.assertEqual(timestamp, 0)

    def test_encoder_large(self) -> None:
        encoder = self.ensureIsInstance(get_encoder(VP8_CODEC), Vp8Encoder)

        # first keyframe
        frame = self.create_video_frame(width=2560, height=1920, pts=0)
        payloads, timestamp = encoder.encode(frame, config=ENCODER_CONFIG)
        self.assertEqual(len(payloads), 7)
        self.assertEqual(len(payloads[0]), MAX_PAYLOAD_SIZE)
        self.assertEqual(timestamp, 0)

        # delta frame
        frame = self.create_video_frame(width=2560, height=1920, pts=3000)
        payloads, timestamp = encoder.encode(frame, config=ENCODER_CONFIG)
        self.assertEqual(len(payloads), 1)
        self.assertTrue(len(payloads[0]) < MAX_PAYLOAD_SIZE)
        self.assertAlmostEqual(timestamp, 3000, delta=1)

        # force keyframe
        frame = self.create_video_frame(width=2560, height=1920, pts=6000)
        payloads, timestamp = encoder.encode(
            frame, config=ENCODER_CONFIG, force_keyframe=True
        )
        self.assertEqual(len(payloads), 7)
        self.assertEqual(len(payloads[0]), MAX_PAYLOAD_SIZE)
        self.assertAlmostEqual(timestamp, 6000, delta=1)

    def test_encoder_target_bitrate(self) -> None:
        encoder = self.ensureIsInstance(get_encoder(VP8_CODEC), Vp8Encoder)

        # The codec is opened with the default bitrate, then with each target
        # bitrate within limits, unless it changes by 10% or less.
        pts = 0
        for target_bitrate, bit_rate in [
            (None, 500000),
            (600000, 600000),
            (650000, 600000),
            (100000, 250000),
            (5000000, 1500000),
        ]:
            with self.subTest(target_bitrate=target_bitrate):
                config = EncoderConfig(
                    max_payload_size=MAX_PAYLOAD_SIZE, target_bitrate=target_bitrate
                )
                frame = self.create_video_frame(width=640, height=480, pts=pts)
                payloads, timestamp = encoder.encode(frame, config=config)
                self.assertEqual(len(payloads), 1)
                self.assertAlmostEqual(timestamp, pts, delta=1)
                assert encoder.codec is not None
                self.assertEqual(encoder.codec.bit_rate, bit_rate)
            pts += 3000

    def test_number_of_threads(self) -> None:
        self.assertEqual(number_of_threads(1920 * 1080, 16), 8)
        self.assertEqual(number_of_threads(1920 * 1080, 8), 3)
        self.assertEqual(number_of_threads(1920 * 1080, 4), 2)
        self.assertEqual(number_of_threads(1920 * 1080, 2), 1)

    def test_roundtrip_1280_720(self) -> None:
        self.roundtrip_video(VP8_CODEC, 1280, 720)

    def test_roundtrip_960_540(self) -> None:
        self.roundtrip_video(VP8_CODEC, 960, 540)

    def test_roundtrip_640_480(self) -> None:
        self.roundtrip_video(VP8_CODEC, 640, 480)

    def test_roundtrip_640_480_time_base(self) -> None:
        self.roundtrip_video(VP8_CODEC, 640, 480, time_base=fractions.Fraction(1, 9000))

    def test_roundtrip_320_240(self) -> None:
        self.roundtrip_video(VP8_CODEC, 320, 240)
