"""持续编码器尺寸契约：使用真实 FFmpeg 编码并读取码流信息。"""

import hashlib
import json
import shutil
import subprocess
import unittest

from video_injection.continuous_encoder import ContinuousH264Encoder
from video_injection.decode import DecodedFrame
from video_injection.rtp_probe import reassemble_h264


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), '需要 FFmpeg 和 FFprobe')
class EncoderDimensionsTests(unittest.TestCase):
    def test_actual_h264_sizes_and_session_consistency(self):
        for width, height in ((640, 480), (1280, 720)):
            with self.subTest(width=width, height=height):
                pixels = bytes([80]) * (width * height) + bytes([128]) * (width * height // 2)
                frame = DecodedFrame('test', 0, 0, width, height, 'yuv420p',
                                     hashlib.sha256(pixels).hexdigest(), pixels)
                with ContinuousH264Encoder(width=width, height=height, intra_only=True) as encoder:
                    stream = reassemble_h264(encoder.encode(frame, model_step=1))
                    wrong = DecodedFrame('test', 1, 0, 2, 2, 'yuv420p', '', bytes(6))
                    with self.assertRaises(ValueError):
                        encoder.encode(wrong, model_step=2)
                probe = subprocess.run(('ffprobe', '-v', 'error', '-show_entries', 'stream=width,height',
                                        '-of', 'json', '-f', 'h264', 'pipe:0'), input=stream,
                                       capture_output=True, check=True, timeout=10)
                info = json.loads(probe.stdout)['streams'][0]
                self.assertEqual((info['width'], info['height']), (width, height))

    def test_invalid_dimensions_rejected(self):
        for width, height in ((0, 480), (641, 480), (640, 8194)):
            with self.subTest(width=width, height=height), self.assertRaises(ValueError):
                ContinuousH264Encoder(width=width, height=height)
