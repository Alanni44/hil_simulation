"""实际 libavcodec 多帧解码与 FFmpeg 单帧输出对照。"""

import hashlib
import subprocess
import unittest

from video_injection.continuous_encoder import ContinuousH264Encoder
from video_injection.decode import DecodedFrame
from video_injection.native_decoder import NativeDecoder
from video_injection.rtp_probe import reassemble_h264


class NativeDecoderTests(unittest.TestCase):
    def test_same_pixel_count_wrong_shape_is_rejected(self):
        width, height = 640, 480
        pixels = bytes([80]) * (width * height) + bytes([128]) * (width * height // 2)
        frame = DecodedFrame('0' * 64, 0, 0, width, height, 'yuv420p', hashlib.sha256(pixels).hexdigest(), pixels)
        with ContinuousH264Encoder(width=width, height=height, intra_only=True) as encoder:
            access_unit = reassemble_h264(encoder.encode(frame, model_step=0))
        with NativeDecoder(width=height, height=width) as decoder:
            with self.assertRaisesRegex(ValueError, '尺寸或像素格式'):
                decoder.decode(access_unit)

    def test_real_distinct_frames_match_independent_decoder(self):
        raw = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                              "testsrc2=size=1280x720:rate=30", "-frames:v", "3", "-pix_fmt", "yuv420p",
                              "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        size = 1280 * 720 * 3 // 2
        hashes = []
        with ContinuousH264Encoder(intra_only=True) as encoder, NativeDecoder() as decoder:
            for index in range(3):
                pixels = raw[index * size:(index + 1) * size]
                frame = DecodedFrame("0" * 64, index, index * 33333, 1280, 720, "yuv420p",
                                     hashlib.sha256(pixels).hexdigest(), pixels)
                access_unit = reassemble_h264(encoder.encode(frame, model_step=index))
                actual = decoder.decode(access_unit)
                reference = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i", "pipe:0",
                                            "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
                                           input=access_unit, capture_output=True, check=True, timeout=10).stdout
                self.assertEqual(actual, reference)
                hashes.append(hashlib.sha256(actual).hexdigest())
        self.assertEqual(len(set(hashes)), 3)


if __name__ == "__main__":
    unittest.main()
