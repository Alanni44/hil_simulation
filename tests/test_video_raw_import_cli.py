"""真实 RAW 转换、帧来源和后续视频回环验证。"""

import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.rtp_probe import reassemble_h264
from video_injection.sei import extract_metadata


class RawImportCliTests(unittest.TestCase):
    def test_real_raw_formats_convert_and_retain_frame_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = (("yuv420p", 4608, "25", [0, 40000, 80000]),
                     ("rgb24", 9216, "30000/1001", [0, 33367, 66733]),
                     ("bgr24", 9216, "30", [0, 33333, 66667]))
            for pixel_format, frame_bytes, fps, expected_pts in cases:
                with self.subTest(pixel_format=pixel_format):
                    raw = root / (pixel_format + ".raw")
                    output = root / (pixel_format + ".mp4")
                    manifest = root / (pixel_format + ".json")
                    frames = [bytes((30 + index * 50,)) * frame_bytes for index in range(3)]
                    original = b"".join(frames)
                    raw.write_bytes(original)
                    command = (sys.executable, "-m", "video_injection.raw_import_cli", str(raw), str(output),
                               "--manifest", str(manifest), "--width", "64", "--height", "48",
                               "--pixel-format", pixel_format, "--fps", fps)
                    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    saved = json.loads(manifest.read_text(encoding="utf-8"))
                    self.assertEqual(saved["source"]["sha256"], hashlib.sha256(original).hexdigest())
                    self.assertEqual(saved["source"]["frame_bytes"], frame_bytes)
                    self.assertEqual(saved["source"]["pixel_format"], pixel_format)
                    self.assertEqual(saved["source"]["malware_scan"], "NOT_PERFORMED_BY_MODULE")
                    self.assertEqual([item["source_frame_sha256"] for item in saved["frames"]],
                                     [hashlib.sha256(frame).hexdigest() for frame in frames])
                    self.assertEqual([item["source_byte_offset"] for item in saved["frames"]],
                                     [0, frame_bytes, frame_bytes * 2])
                    self.assertEqual([item["output_pts_us"] for item in saved["frames"]], expected_pts)
                    self.assertEqual(saved["mapping_content_validation"], "NOT_VERIFIED_LOSSY")
                    self.assertTrue(saved["lossy"])
                    self.assertEqual(raw.read_bytes(), original)
                    with VideoCatalog(root / (pixel_format + ".sqlite")) as catalog:
                        asset = catalog.register(output, operator="试验员")
                        self.assertEqual(asset, saved["output"]["sha256"])
                        inspected = catalog.load_asset(asset)
                        self.assertEqual([frame.pixels_sha256 for frame in inspected.frames],
                                         [item["output_canonical_pixels_sha256"] for item in saved["frames"]])
                        policy = catalog.add_policy(asset, run_id="RAW", model_version="M", scene_version="S",
                                                    trigger_kind="MANUAL", trigger_value=None, loop=False,
                                                    operator="试验员")
                    if pixel_format == "yuv420p":
                        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                            receiver.bind(("127.0.0.1", 0))
                            receiver.settimeout(5)
                            report = root / "single.json"
                            sent = subprocess.run((sys.executable, "-m", "video_injection.single_frame_cli", "--db",
                                                   str(root / (pixel_format + ".sqlite")), "--policy", policy,
                                                   "--frame", "1", "--model-step", "1000", "--port",
                                                   str(receiver.getsockname()[1]), "--report", str(report)),
                                                  capture_output=True, text=True, timeout=30)
                            self.assertEqual(sent.returncode, 0, sent.stderr)
                            packets = []
                            while not packets or not packets[-1][1] & 0x80:
                                packets.append(receiver.recv(2048))
                            metadata = extract_metadata(reassemble_h264(packets))[0]["metadata"]
                            self.assertEqual((metadata["resource_sha256"], metadata["frame_index"]), (asset, 1))
                            self.assertEqual(saved["frames"][metadata["frame_index"]]["source_frame_sha256"],
                                             hashlib.sha256(frames[1]).hexdigest())
                    old_output, old_manifest = output.read_bytes(), manifest.read_bytes()
                    self.assertNotEqual(subprocess.run(command, capture_output=True, timeout=30).returncode, 0)
                    self.assertEqual(output.read_bytes(), old_output)
                    self.assertEqual(manifest.read_bytes(), old_manifest)

    def test_incomplete_raw_and_invalid_geometry_are_rejected_before_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw, output, manifest = root / "partial.raw", root / "output.mp4", root / "output.json"
            raw.write_bytes(b"\x00" * 4609)
            command = [sys.executable, "-m", "video_injection.raw_import_cli", str(raw), str(output),
                       "--manifest", str(manifest), "--width", "64", "--height", "48", "--pixel-format",
                       "yuv420p", "--fps", "30"]
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("完整帧整数倍", result.stderr)
            self.assertFalse(output.exists())
            self.assertFalse(manifest.exists())
            command[command.index("--width") + 1] = "63"
            self.assertNotEqual(subprocess.run(command, capture_output=True, timeout=10).returncode, 0)
            command[command.index("--width") + 1] = "64"
            command[command.index("--fps") + 1] = "0"
            self.assertNotEqual(subprocess.run(command, capture_output=True, timeout=10).returncode, 0)
            self.assertFalse(output.exists())
            self.assertFalse(manifest.exists())


if __name__ == "__main__":
    unittest.main()
