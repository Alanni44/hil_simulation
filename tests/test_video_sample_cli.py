"""通过真实 FFmpeg 验证样例资源生成、登记和不覆盖。"""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.resources import assess_30fps_steps, inspect_mp4


class VideoSampleCliTests(unittest.TestCase):
    def test_sample_is_real_video_and_existing_file_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "测试 样例.mp4"
            command = (sys.executable, "-m", "video_injection.sample_cli", str(video), "--seconds", "1")
            generated = subprocess.run(command, capture_output=True, text=True, timeout=60)
            self.assertEqual(generated.returncode, 0, generated.stderr)
            with VideoCatalog(root / "catalog.sqlite") as catalog:
                asset = catalog.load_asset(catalog.register(video, operator="试验员"))
                self.assertEqual((asset.width, asset.height, asset.codec, asset.average_frame_rate),
                                 (1280, 720, "h264", "30/1"))
                self.assertEqual(len(asset.frames), 30)
                self.assertEqual(assess_30fps_steps(asset)["status"], "MATCHES_OBSERVED_STEPS")
                original_hash = asset.sha256
            again = subprocess.run(command, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(again.returncode, 0)
            with VideoCatalog(root / "catalog.sqlite") as catalog:
                self.assertEqual(catalog.load_asset(original_hash).sha256, original_hash)

    def test_25fps_source_reports_first_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "25fps.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=25", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            check = assess_30fps_steps(inspect_mp4(video))
            self.assertEqual(check, {"status": "DIFFERENT", "first_mismatch": {
                "frame_index": 1, "actual_step_offset": 40, "expected_step_offset": 33}})


if __name__ == "__main__":
    unittest.main()
