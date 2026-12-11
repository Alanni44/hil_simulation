"""实际启动本机 C 模型与 RTP 探针，核对诊断脚本生成的证据。"""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE = ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt"
MODEL_CONTRACT = ROOT / "artifacts/z_mission/model/hil_contract.json"


@unittest.skipUnless(EXECUTABLE.is_file() and MODEL_CONTRACT.is_file(), "本机生成 C 模型不可用")
class CcoreDiagnosticTests(unittest.TestCase):
    def test_diagnostic_records_real_sender_probe_and_model_receipts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, output = root / "source.mp4", root / "diagnostic"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            completed = subprocess.run((sys.executable, str(ROOT / "scripts/verify_video_ccore_software.py"),
                                        "--video", str(video), "--output", str(output), "--seconds", "0.1",
                                        "--poll-ms", "0.1", "--inspect-sei"), cwd=ROOT, capture_output=True,
                                       text=True, timeout=30)
            result = json.loads((output / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(completed.returncode, 0 if result["sender_exit_code"] == 0 else 1)
            sender_bytes, receiver_bytes = (output / "sender.json").read_bytes(), (output / "receiver.json").read_bytes()
            sender, receiver = json.loads(sender_bytes), json.loads(receiver_bytes)
            comparison = json.loads((output / "comparison.json").read_text(encoding="utf-8"))
            self.assertEqual(comparison["sender_report_sha256"], hashlib.sha256(sender_bytes).hexdigest())
            self.assertEqual(comparison["receiver_report_sha256"], hashlib.sha256(receiver_bytes).hexdigest())
            self.assertEqual(result["scope"], "LOCAL_CCORE_NONRT_ALLOWED_AND_UDP_LOOPBACK")
            self.assertEqual(result["summary"], sender["summary"])
            self.assertGreater(result["summary"]["frames_sent"], 0)
            self.assertEqual(result["frames_with_matching_model_receipt"], result["summary"]["frames_sent"])
            self.assertEqual(result["probe_packets"], receiver["packets"])
            self.assertEqual(result["probe_sei_status"], receiver["sei"]["status"])
            self.assertEqual(result["probe_sei_status"], "FOUND")
            self.assertEqual(result["probe_sei_frame_inspection"], "ALL_OBSERVED_FRAMES")
            self.assertEqual(result["comparison_counts"], comparison["counts"])
            self.assertEqual(result["comparison_sei_match"],
                             sum(frame["probe_sei"] == "MATCH" for frame in comparison["frames"]))
            self.assertEqual(result["comparison_sei_match"], result["comparison_content_match"])
            self.assertEqual(result["model_log_sha256"], hashlib.sha256((output / "ccore-runtime.log").read_bytes()).hexdigest())
            self.assertGreater(result["model_realtime_stats"]["samples"], 0)
            self.assertEqual(result["model_realtime_stats_scope"], "WHOLE_PROCESS_INCLUDING_PREPARATION_AND_POSTRUN")
            self.assertIsNotNone(result["model_process_before_sender"])
            self.assertIsNotNone(result["model_process_after_sender"])
            self.assertLess(result["sender_process_start_ns"], result["sender_process_end_ns"])
            self.assertEqual(result["hardware_sync"], "NOT_VERIFIED")
            self.assertEqual(result["target_consumption"], "NOT_VERIFIED")
            second = subprocess.run((sys.executable, str(ROOT / "scripts/verify_video_ccore_software.py"), "--video",
                                     str(video), "--output", str(output), "--seconds", "0.1"),
                                    cwd=ROOT, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(second.returncode, 0)
            self.assertEqual(json.loads((output / "result.json").read_text(encoding="utf-8")), result)
            failed_output = root / "fault-diagnostic"
            failed = subprocess.run((sys.executable, str(ROOT / "scripts/verify_video_ccore_software.py"), "--video",
                                     str(video), "--output", str(failed_output), "--seconds", "2", "--poll-ms",
                                     "1000"), cwd=ROOT, capture_output=True, text=True, timeout=30)
            fault_result = json.loads((failed_output / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(failed.returncode, 1)
            self.assertEqual(fault_result["run_state"], "FAULT")
            self.assertGreaterEqual(fault_result["summary"]["frames_late_dropped"], 3)


if __name__ == "__main__":
    unittest.main()
