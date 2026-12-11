"""真实视频的离线转换、来源记录及不覆盖行为。"""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.resources import assess_30fps_steps


class VideoNormalizeCliTests(unittest.TestCase):
    def test_fractional_target_fps_converts_real_video(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output, manifest = root / "source.mp4", root / "output.mp4", root / "manifest.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=30", "-frames:v", "8", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            result = subprocess.run((sys.executable, "-m", "video_injection.normalize_cli", str(source), str(output),
                                     "--manifest", str(manifest), "--fps", "24000/1001"),
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(record["target_fps"], "24000/1001")
            with VideoCatalog(root / "catalog.sqlite") as catalog:
                asset_id = catalog.register(output, operator="试验员")
                self.assertEqual(catalog.load_asset(asset_id).average_frame_rate, "24000/1001")

    def test_real_25fps_video_is_converted_and_traceable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output, manifest = root / "source.mp4", root / "output.mp4", root / "manifest.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=25", "-frames:v", "25", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
            command = (sys.executable, "-m", "video_injection.normalize_cli", str(source), str(output),
                       "--manifest", str(manifest))
            result = subprocess.run(command, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(record["source"]["sha256"], source_hash)
            self.assertEqual(record["source"]["frames"], 25)
            self.assertEqual(record["output"]["frames"], 30)
            self.assertEqual(record["frame_mapping"], "NOT_RECORDED")
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), source_hash)
            with VideoCatalog(root / "catalog.sqlite") as catalog:
                asset_id = catalog.register(output, operator="试验员")
                asset = catalog.load_asset(asset_id)
                self.assertEqual(asset_id, record["output"]["sha256"])
                self.assertEqual((asset.codec, asset.width, asset.height), ("h264", 1280, 720))
                self.assertEqual(assess_30fps_steps(asset)["status"], "MATCHES_OBSERVED_STEPS")
            old_output = output.read_bytes()
            old_manifest = manifest.read_bytes()
            self.assertNotEqual(subprocess.run(command, capture_output=True, timeout=60).returncode, 0)
            self.assertEqual(output.read_bytes(), old_output)
            self.assertEqual(manifest.read_bytes(), old_manifest)


if __name__ == "__main__":
    unittest.main()
