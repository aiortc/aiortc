from aiortc.codecs import get_decoder, get_encoder
from aiortc.codecs.base import EncoderConfig
from aiortc.codecs.opus import OpusDecoder, OpusEncoder
from aiortc.jitterbuffer import JitterFrame
from aiortc.rtcrtpparameters import RTCRtpCodecParameters

from .codecs import ENCODER_CONFIG, MAX_PAYLOAD_SIZE, CodecTestCase

OPUS_CODEC = RTCRtpCodecParameters(
    mimeType="audio/opus", clockRate=48000, channels=2, payloadType=100
)
OPUS_PAYLOAD = b"\xfc\xff\xfe"


class OpusTest(CodecTestCase):
    def test_decoder(self) -> None:
        decoder = get_decoder(OPUS_CODEC)
        self.assertIsInstance(decoder, OpusDecoder)

        frames = decoder.decode(JitterFrame(data=OPUS_PAYLOAD, timestamp=0))
        self.assertEqual(len(frames), 1)
        frame = frames[0]
        self.assertAudioFrame(
            frame,
            data=b"\x00" * 4 * 960,
            layout="stereo",
            pts=0,
            samples=960,
            sample_rate=48000,
        )

    def test_encoder_content_hint(self) -> None:
        encoder = self.ensureIsInstance(get_encoder(OPUS_CODEC), OpusEncoder)
        frames = self.create_audio_frames(layout="stereo", sample_rate=48000, count=4)

        # Only music changes the application, which reopens the codec.
        codecs = []
        timestamps = []
        for frame, content_hint, application in zip(
            frames,
            ["", "speech", "music", ""],
            ["voip", "voip", "audio", "voip"],
        ):
            with self.subTest(content_hint=content_hint):
                config = EncoderConfig(
                    content_hint=content_hint, max_payload_size=MAX_PAYLOAD_SIZE
                )
                payloads, timestamp = encoder.encode(frame, config=config)
                self.assertEqual(payloads, [OPUS_PAYLOAD])
                self.assertEqual(encoder.application, application)
                codecs.append(encoder.codec)
                timestamps.append(timestamp)

        self.assertIs(codecs[1], codecs[0])
        self.assertIsNot(codecs[2], codecs[1])
        self.assertIsNot(codecs[3], codecs[2])

        # Timestamps carry on across a new codec.
        self.assertEqual(timestamps, [0, 960, 1920, 2880])

    def test_encoder_mono_8khz(self) -> None:
        encoder = get_encoder(OPUS_CODEC)
        self.assertIsInstance(encoder, OpusEncoder)

        output = [
            encoder.encode(frame, config=ENCODER_CONFIG)
            for frame in self.create_audio_frames(
                layout="mono", sample_rate=8000, count=3
            )
        ]
        self.assertEqual(
            output,
            [
                ([], None),  # No output due to buffering.
                ([OPUS_PAYLOAD], 0),
                ([OPUS_PAYLOAD], 960),
            ],
        )

    def test_encoder_stereo_8khz(self) -> None:
        encoder = get_encoder(OPUS_CODEC)
        self.assertIsInstance(encoder, OpusEncoder)

        output = [
            encoder.encode(frame, config=ENCODER_CONFIG)
            for frame in self.create_audio_frames(
                layout="stereo", sample_rate=8000, count=3
            )
        ]
        self.assertEqual(
            output,
            [
                ([], None),  # No output due to buffering.
                ([OPUS_PAYLOAD], 0),
                ([OPUS_PAYLOAD], 960),
            ],
        )

    def test_encoder_stereo_48khz(self) -> None:
        encoder = get_encoder(OPUS_CODEC)
        self.assertIsInstance(encoder, OpusEncoder)

        frames = self.create_audio_frames(layout="stereo", sample_rate=48000, count=2)

        # first frame
        payloads, timestamp = encoder.encode(frames[0], config=ENCODER_CONFIG)
        self.assertEqual(payloads, [OPUS_PAYLOAD])
        self.assertEqual(timestamp, 0)

        # second frame
        payloads, timestamp = encoder.encode(frames[1], config=ENCODER_CONFIG)
        self.assertEqual(timestamp, 960)

    def test_encoder_pack(self) -> None:
        encoder = get_encoder(OPUS_CODEC)
        self.assertTrue(isinstance(encoder, OpusEncoder))

        packet = self.create_packet(payload=OPUS_PAYLOAD, pts=1)
        payloads, timestamp = encoder.pack(packet, config=ENCODER_CONFIG)
        self.assertEqual(payloads, [OPUS_PAYLOAD])
        self.assertEqual(timestamp, 48)

    def test_encoder_reset(self) -> None:
        encoder = get_encoder(OPUS_CODEC)
        self.assertIsInstance(encoder, OpusEncoder)

        for frame in self.create_audio_frames(
            layout="stereo", sample_rate=48000, count=2
        ):
            encoder.encode(frame, config=ENCODER_CONFIG)

        # After a reset, frames in another format are encoded from scratch.
        encoder.reset()
        output = [
            encoder.encode(frame, config=ENCODER_CONFIG)
            for frame in self.create_audio_frames(
                layout="mono", sample_rate=8000, count=3
            )
        ]
        self.assertEqual(
            output,
            [
                ([], None),  # No output due to buffering.
                ([OPUS_PAYLOAD], 0),
                ([OPUS_PAYLOAD], 960),
            ],
        )

    def test_roundtrip(self) -> None:
        self.roundtrip_audio(OPUS_CODEC, layout="stereo", sample_rate=48000)

    def test_roundtrip_with_loss(self) -> None:
        self.roundtrip_audio(OPUS_CODEC, layout="stereo", sample_rate=48000, drop=[1])
