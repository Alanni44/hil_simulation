"""使用实际目录、视频和 UDP 回环验证软件联调入口。"""

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from video_injection.catalog import VideoCatalog


class SoftwareCliTests(unittest.TestCase):
    def test_manual_policy_sends_and_exports_existing_catalog(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video, database, report = root / "source.mp4", root / "catalog.sqlite", root / "report.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(2)
                command = [sys.executable, "-m", "video_injection.software_cli", "--db", str(database),
                           "--policy", policy, "--port", str(receiver.getsockname()[1]),
                           "--report", str(report), "--seconds", "0.2", "--output-interface", "lo", "--manual"]
                result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertGreater(len(receiver.recv(2048)), 12)
                self.assertEqual(json.loads(result.stdout)["model_clock"], "HOST_MONOTONIC_SIMULATION")
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(saved["policy"]["policy_id"], policy)
                self.assertEqual(saved["model_time_source"], "HOST_MONOTONIC_SIMULATION")
                self.assertEqual(saved["output_interface"], "lo")
                self.assertEqual(saved["target_consumption"], "NOT_VERIFIED")
                self.assertTrue(saved["summary"]["triggered"])
                self.assertTrue(any(event["kind"] == "LOCAL_UDP_SENT" for event in saved["events"]))
                second = subprocess.run(command, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(second.returncode, 0)
                self.assertEqual(json.loads(report.read_text(encoding="utf-8")), saved)
                waiting_report = root / "waiting.json"
                waiting_command = command[:-1]
                waiting_command[waiting_command.index("--report") + 1] = str(waiting_report)
                waiting = subprocess.run(waiting_command, capture_output=True, text=True, timeout=30)
                self.assertEqual(waiting.returncode, 0, waiting.stderr)
                waiting_data = json.loads(waiting_report.read_text(encoding="utf-8"))
                self.assertEqual(waiting_data["summary"]["outcome"], "NOT_TRIGGERED")
                self.assertEqual(waiting_data["summary"]["frames_sent"], 0)
                with VideoCatalog(database) as catalog:
                    late_policy = catalog.add_policy(asset, run_id="R2", model_version="M1", scene_version="S1",
                                                     trigger_kind="MODEL_STEP", trigger_value=4, loop=False,
                                                     operator="试验员")
                fault_report = root / "fault.json"
                failed = subprocess.run([sys.executable, "-m", "video_injection.software_cli", "--db", str(database),
                                         "--policy", late_policy, "--port", str(receiver.getsockname()[1]),
                                         "--report", str(fault_report), "--start-step", "5"],
                                        capture_output=True, text=True, timeout=30)
                self.assertNotEqual(failed.returncode, 0)
                fault = json.loads(fault_report.read_text(encoding="utf-8"))
                self.assertEqual(fault["state"], "FAULT")
                self.assertEqual(fault["events"][-1]["kind"], "TRIGGER_MISSED")
                self.assertEqual(fault["summary"]["outcome"], "FAULT")


if __name__ == "__main__":
    unittest.main()
