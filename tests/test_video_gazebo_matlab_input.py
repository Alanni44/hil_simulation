"""隔离 Gazebo 中验证 MATLAB 输入经模型生效并出现在同帧状态中。"""

import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import tempfile
import time
import unittest

from video_injection.gazebo_camera import GazeboCamera


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_MATLAB_INPUT") == "1", "需要 Gazebo 和 MATLAB")
class GazeboMatlabInputTests(unittest.TestCase):
    def test_actual_model_applies_matlab_input_and_camera_reports_it(self):
        plugin = ROOT / "runtime/hil-video-plugins/libhil_camera_state_fault_20261202.so"
        adapter = ROOT / "runtime/hil-video-plugins/libhil_quadrotor_demo_20261202.so"
        launcher = str(ROOT / "scripts/gazebo_video_scene.sh")
        with tempfile.TemporaryDirectory(prefix="hil-matlab-input-") as directory:
            world = Path(directory) / "world.sdf"
            subprocess.run((str(ROOT / "runtime/python3.12/bin/python3"), str(ROOT / "scripts/prepare_gazebo_model_scene.py"),
                            "--output", str(world), "--plugin", str(plugin), "--model-adapter", str(adapter),
                            "--initial-input", "1", "1", "1", "1"), check=True, capture_output=True, timeout=10)
            with socket.socket() as reserved:
                reserved.bind(("127.0.0.1", 0))
                port = reserved.getsockname()[1]
            uri = "http://127.0.0.1:{}".format(port)
            env = dict(os.environ, GAZEBO_MASTER_URI=uri, HIL_GAZEBO_WORLD=str(world),
                       HIL_GAZEBO_EXTRA_PLUGIN_PATH=str(plugin.parent))
            server = subprocess.Popen(("bash", launcher, "server"), env=env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)
            previous = os.environ.get("GAZEBO_MASTER_URI")
            os.environ["GAZEBO_MASTER_URI"] = uri
            try:
                topic = "/gazebo/hil_city/hil/camera_paired_diagnostic"
                deadline = time.monotonic() + 35
                while time.monotonic() < deadline:
                    self.assertIsNone(server.poll(), "隔离 Gazebo 提前退出")
                    listed = subprocess.run(("bash", launcher, "topic", "-l"), env=env,
                                            capture_output=True, text=True, timeout=5)
                    if topic in listed.stdout:
                        break
                    time.sleep(0.5)
                else:
                    self.fail("相机话题未就绪")
                script = ("addpath('{}'); try, test_hil_gazebo_model_input; "
                          "catch err, disp(getReport(err,'extended')); exit(1); end; exit(0);").format(
                              str(ROOT / "matlab_scripts").replace("'", "''"))
                matlab = subprocess.run(("matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r", script),
                                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
                self.assertEqual(matlab.returncode, 0, matlab.stdout + matlab.stderr)
                self.assertIn("SIMULINK_GAZEBO_INPUT_APPLIED sequence=1", matlab.stdout)
                self.assertIn("SIMULINK_BLOCK_INPUT_APPLIED sequence=2", matlab.stdout)
                applied = int(re.search(r"SIMULINK_BLOCK_INPUT_APPLIED sequence=2 step=(\d+)", matlab.stdout).group(1))
                with GazeboCamera(topic, paired_entity="camera_carrier") as camera:
                    stamp, pixels = camera.frame(timeout=20)
                    sample = camera.sampled_state
                    self.assertEqual(sample["model"]["input_sequence"], 2)
                    self.assertEqual(sample["model"]["input_applied_step"], applied)
                    self.assertGreater(sample["model"]["input_applied_step"], 0)
                    self.assertLessEqual(sample["model"]["input_applied_step"], sample["model"]["step"])
                    self.assertEqual(sample["model"]["origin_ns"] + sample["model"]["step"] * 1000000, stamp)
                    self.assertEqual(len(pixels), 1280 * 720 * 3)
            finally:
                if previous is None:
                    os.environ.pop("GAZEBO_MASTER_URI", None)
                else:
                    os.environ["GAZEBO_MASTER_URI"] = previous
                os.killpg(server.pid, signal.SIGTERM)
                server.wait(timeout=10)
