"""真实视频和本地 UDP 的软件时序测量，不把测量结果视为验收通过。"""

from pathlib import Path
import subprocess
import math
import sys
import tempfile
import unittest

from scripts.verify_video_software_timing import measure


class VideoTimingTests(unittest.TestCase):
    def test_measurement_records_real_loopback_and_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "6", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            original_interval = sys.getswitchinterval()
            report = measure(video, duration_s=0.2, switch_interval_ms=0.5, decode_first=True)
            self.assertEqual(sys.getswitchinterval(), original_interval)
            self.assertAlmostEqual(report["python_switch_interval_ms"], 0.5, places=3)
            self.assertEqual(report["scope"], "LOCAL_LOOPBACK_DIAGNOSTIC")
            self.assertEqual(report["model_time_source"], "HOST_MONOTONIC_SIMULATION")
            self.assertEqual(report["model_driver"], "HOST_MONOTONIC_FRAME_DEADLINE")
            self.assertEqual(report["hardware_sync"], "NOT_VERIFIED")
            self.assertEqual(report["target_consumption"], "NOT_VERIFIED")
            self.assertEqual(report["first_frame_decode"]["status"], "LOCAL_DECODED")
            self.assertEqual(len(report["first_frame_decode"]["decoded_pixels_sha256"]), 64)
            self.assertTrue(report["first_frame_decode"]["lossy_encoding"])
            quality = report["first_frame_decode"]
            self.assertEqual(quality["quality_status"], "MEASURED")
            self.assertGreaterEqual(quality["luma_mse"], 0)
            self.assertEqual(quality["luma_peak"], 255)
            if not quality["luma_identical"]:
                self.assertTrue(math.isfinite(quality["luma_psnr_db"]))
            self.assertGreater(report["frames_sent"], 0)
            self.assertEqual(len(report["frames"]), report["frames_sent"])
            self.assertGreater(report["frames_received"], 0)
            self.assertLessEqual(report["frames_received_complete"], report["frames_sent"])
            self.assertEqual(report["frames_received_complete"],
                             sum(frame["rtp_receive_complete"] for frame in report["frames"]))
            self.assertEqual(report["frames_content_match"],
                             sum(frame["rtp_content_match"] is True for frame in report["frames"]))
            self.assertEqual(report["frames_received_complete"],
                             report["frames_content_match"] + report["frames_content_differ"])
            self.assertGreater(report["rtp_bytes_sent"], 0)
            self.assertGreater(report["average_rtp_mbps"], 0)
            self.assertTrue(any(frame["received_monotonic_ns"] is not None for frame in report["frames"]))
            self.assertTrue(all(frame["advance_started_ns"] <= frame["send_started_ns"] <= frame["send_finished_ns"]
                                for frame in report["frames"]))
            self.assertTrue(all(frame["due_step"] == frame["model_step"] for frame in report["frames"]))
            self.assertEqual(report["frames_send_start_over_1ms"],
                             sum(frame["send_start_delay_ms"] > 1 for frame in report["frames"]))
            self.assertEqual(report["max_send_start_delay_ms"], max(frame["send_start_delay_ms"] for frame in report["frames"]))
            self.assertEqual(report["segments"]["send_call"]["count"], report["frames_sent"])
            self.assertGreaterEqual(report["segments"]["send_call"]["mean_ms"], 0)
            self.assertEqual(report["segments"]["receive_after_send"]["count"],
                             sum(frame["received_monotonic_ns"] is not None for frame in report["frames"]))

    def test_invalid_duration_is_rejected(self):
        with self.assertRaises(ValueError):
            measure("unused.mp4", duration_s=0)

    def test_injected_step_jump_retains_real_fault_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "6", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            report = measure(video, duration_s=1, inject_step_jump=1000)
            self.assertEqual(report["simulated_step_jump"], 1000)
            self.assertEqual(report["run_state_before_stop"], "FAULT")
            self.assertTrue(any(event["kind"] == "CONSECUTIVE_FRAMES_MISSED" for event in report["events"]))
            self.assertGreaterEqual(report["late_frames_dropped"], 3)
            self.assertEqual(report["frames_sent"], 1)
            self.assertGreater(report["actual_duration_s"], 0)
            self.assertAlmostEqual(report["average_rtp_mbps"], report["rtp_bytes_sent"] * 8 /
                                   report["actual_duration_s"] / 1_000_000)


if __name__ == "__main__":
    unittest.main()
