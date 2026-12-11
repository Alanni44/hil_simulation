"""使用真实目录和网络进程验证一键本机收发自检。"""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.loopback_check import run_check


class LoopbackCheckTests(unittest.TestCase):
    def test_real_policy_runs_probe_and_compares_received_sei(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, database = root / "video.mp4", root / "catalog.sqlite"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), capture_output=True, check=True, timeout=30)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            output = root / "check"
            result = run_check(database, policy, 1, output)
            self.assertEqual(result["status"], "MATCHED", result)
            self.assertGreater(result["frames_sent"], 0)
            self.assertEqual(result["frames_sent"], result["frames_matched"])
            self.assertEqual(result["probe_decode"], "PROBE_DECODED")
            self.assertEqual(result["target_consumption"], "NOT_VERIFIED")
            self.assertEqual(json.loads((output / "result.json").read_text(encoding="utf-8")), result)
            self.assertEqual(json.loads((output / "comparison.json").read_text(encoding="utf-8"))["resource_sha256"], asset)
            with self.assertRaises(FileExistsError):
                run_check(database, policy, 1, output)


if __name__ == "__main__":
    unittest.main()
