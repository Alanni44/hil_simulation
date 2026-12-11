"""以真实视频、手动策略和 UDP 回环验证单帧入口。"""

import json
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.rtp_probe import reassemble_h264
from video_injection.sei import extract_metadata


class SingleFrameCliTests(unittest.TestCase):
    def test_manual_frame_is_received_decodable_and_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, database, report = root / "source.mp4", root / "catalog.sqlite", root / "single.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(source, operator="试验员")
                annotation = catalog.add_annotation(asset, 1, label="目标", phase="巡航", details={}, operator="试验员")
                long_annotation = catalog.add_annotation(asset, 1, label="L" * 1500, phase="巡航",
                                                         details={}, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                automatic = catalog.add_policy(asset, run_id="R2", model_version="M1", scene_version="S1",
                                               trigger_kind="MODEL_STEP", trigger_value=1000,
                                               loop=False, operator="试验员")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(5)
                command = (sys.executable, "-m", "video_injection.single_frame_cli", "--db", str(database),
                           "--policy", policy, "--frame", "1", "--model-step", "1000", "--port",
                           str(receiver.getsockname()[1]), "--report", str(report))
                result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                packets = []
                while not packets or not packets[-1][1] & 0x80:
                    packets.append(receiver.recv(2048))
                self.assertTrue(all(struct.unpack_from("!I", packet, 4)[0] == 90000 for packet in packets))
                access_unit = reassemble_h264(packets)
                sei = extract_metadata(access_unit)
                self.assertEqual(len(sei), 1)
                decoded = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i",
                                          "pipe:0", "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
                                         input=access_unit, capture_output=True, check=True, timeout=20)
                self.assertEqual(len(decoded.stdout), 1280 * 720 * 3 // 2)
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(sei[0]["json_sha256"], saved["sei_json_sha256"])
                self.assertEqual(sei[0]["metadata"]["schema"], "HIL_VIDEO_SEI_V1")
                self.assertEqual(sei[0]["metadata"]["resource_sha256"], asset)
                self.assertEqual(sei[0]["metadata"]["frame_index"], 1)
                self.assertEqual(sei[0]["metadata"]["model_step"], 1000)
                self.assertEqual(sei[0]["metadata"]["annotations"][0]["annotation_id"], annotation)
                self.assertEqual(sei[0]["metadata"]["annotations"][1]["annotation_id"], long_annotation)
                self.assertTrue(any((packet[12] & 31) == 28 and (packet[13] & 31) == 6 for packet in packets))
                self.assertEqual((saved["frame_index"], saved["packets_sent"]), (1, len(packets)))
                self.assertEqual(saved["annotations"][0]["annotation_id"], annotation)
                self.assertEqual(saved["model_time_source"], "MANUALLY_SUPPLIED")
                self.assertEqual(saved["target_consumption"], "NOT_VERIFIED")
                self.assertNotEqual(subprocess.run(command, capture_output=True, timeout=30).returncode, 0)
                self.assertEqual(json.loads(report.read_text(encoding="utf-8")), saved)
                automatic_report = root / "automatic.json"
                automatic_command = list(command)
                automatic_command[automatic_command.index("--policy") + 1] = automatic
                automatic_command[automatic_command.index("--report") + 1] = str(automatic_report)
                self.assertNotEqual(subprocess.run(automatic_command, capture_output=True, timeout=30).returncode, 0)
                self.assertFalse(automatic_report.exists())
                with VideoCatalog(database) as catalog:
                    catalog.add_annotation(asset, 1, label="x" * (16 * 1024), phase="巡航",
                                           details={}, operator="试验员")
                    oversized_policy = catalog.add_policy(asset, run_id="R3", model_version="M1", scene_version="S1",
                                                           trigger_kind="MANUAL", trigger_value=None, loop=False,
                                                           operator="试验员")
                oversized_report = root / "oversized.json"
                oversized_command = list(command)
                oversized_command[oversized_command.index("--policy") + 1] = oversized_policy
                oversized_command[oversized_command.index("--report") + 1] = str(oversized_report)
                oversized = subprocess.run(oversized_command, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(oversized.returncode, 0)
                self.assertIn("超过 16 KiB", oversized.stderr)
                self.assertFalse(oversized_report.exists())
                receiver.settimeout(0.2)
                with self.assertRaises(socket.timeout):
                    receiver.recv(2048)


if __name__ == "__main__":
    unittest.main()
