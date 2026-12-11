"""使用实际 Gazebo 位姿话题测试源适配器，不将其等同于飞行模型。"""

import os
from pathlib import Path
import subprocess
import time
import unittest

from video_injection.gazebo_pose_reader import GazeboPoseReader


class GazeboPoseReaderTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_reads_actual_timestamped_world_pose(self):
        with GazeboPoseReader("/gazebo/hil_city/pose/info", "camera_carrier") as reader:
            first = reader.read(timeout=15)
            second = reader.read(timeout=15)
        self.assertEqual(first["source"], "GAZEBO_POSES_STAMPED")
        self.assertEqual(first["frame"], "GAZEBO_WORLD")
        self.assertEqual(first["entity"], "camera_carrier")
        self.assertEqual(first["epoch"], 0)
        self.assertEqual(len(first["state"]), 7)
        self.assertFalse(first["synchronization_qualified"])
        self.assertGreaterEqual(second["sim_time_ns"], first["sim_time_ns"])
        self.assertAlmostEqual(first["state"][0], -166, delta=2)
        self.assertAlmostEqual(first["state"][1], -166, delta=2)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_actual_world_time_reset_starts_new_pose_epoch(self):
        launcher = Path(__file__).resolve().parents[1] / "scripts/gazebo_video_scene.sh"
        with GazeboPoseReader("/gazebo/hil_city/pose/info", "camera_carrier") as reader:
            before = reader.read(timeout=15)
            self.assertGreater(before["sim_time_ns"], 1_000_000_000)
            result = subprocess.run(("bash", str(launcher), "world", "-w", "hil_city", "-t"),
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                sample = reader.read(timeout=5)
                if sample["epoch"] == 1:
                    break
            else:
                self.fail("没有观察到位姿话题时间回退")
            self.assertLess(sample["sim_time_ns"], before["sim_time_ns"])


if __name__ == "__main__":
    unittest.main()
