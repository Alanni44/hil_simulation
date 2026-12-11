"""同一 Simulink 模型经双机视频和隔离 Gazebo 实例形成软件控制往返。"""

import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get("HIL_TEST_CONTROL_ROUNDTRIP_NETWORK"), "需要双机、Gazebo 和 MATLAB")
class ControlRoundtripNetworkTests(unittest.TestCase):
    def test_simulink_receives_video_then_controls_same_gazebo_model(self):
        network = json.loads(os.environ["HIL_TEST_CONTROL_ROUNDTRIP_NETWORK"])
        plugin = ROOT / "runtime/hil-video-plugins/libhil_camera_state_fault_20261202.so"
        adapter = ROOT / "runtime/hil-video-plugins/libhil_quadrotor_demo_20261202.so"
        reports = ROOT / "artifacts/video-mainchain-control"
        reports.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="run-", dir=reports))
        world = directory / "world.sdf"
        subprocess.run((sys.executable, str(ROOT / "scripts/prepare_gazebo_model_scene.py"),
                        "--output", str(world), "--plugin", str(plugin), "--model-adapter", str(adapter),
                        "--initial-input", "1", "1", "1", "1"), check=True, capture_output=True, timeout=10)
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0)); gazebo_port = reserve.getsockname()[1]
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0)); simulink_port = reserve.getsockname()[1]
        env = dict(os.environ, GAZEBO_MASTER_URI="http://127.0.0.1:{}".format(gazebo_port),
                   HIL_GAZEBO_WORLD=str(world), HIL_GAZEBO_EXTRA_PLUGIN_PATH=str(plugin.parent))
        launcher = str(ROOT / "scripts/gazebo_video_scene.sh")
        remote_report = network["remote_dir"] + "/control-roundtrip-" + uuid.uuid4().hex + ".json"
        server_log = (directory / "gazebo.log").open("w")
        server = subprocess.Popen(("bash", launcher, "server"), env=env, stdout=server_log,
                                  stderr=subprocess.STDOUT, start_new_session=True)
        matlab = receiver = sender = None
        try:
            topic = "/gazebo/hil_city/hil/camera_paired_diagnostic"
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                self.assertIsNone(server.poll(), "隔离 Gazebo 提前退出")
                listing = subprocess.run(("bash", launcher, "topic", "-l"), env=env,
                                         capture_output=True, text=True, timeout=5)
                if topic in listing.stdout:
                    break
                time.sleep(0.5)
            else:
                self.fail("Gazebo 相机话题未就绪")
            subprocess.run(("bash", launcher, "world", "-w", "hil_city", "-p", "1"),
                           env=env, capture_output=True, text=True, timeout=10, check=True)
            ready, result_path = directory / "ready", directory / "simulink.json"
            matlab_command = ("try; addpath('{}'); warning('off','all'); "
                              "test_hil_video_control_roundtrip({},'{}','{}'); "
                              "catch e; disp(getReport(e,'extended')); exit(1); end; exit(0)").format(
                                  ROOT / "matlab_scripts", simulink_port, ready, result_path)
            matlab = subprocess.Popen(("matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r", matlab_command),
                                      env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            deadline = time.monotonic() + 90
            while not ready.exists():
                if matlab.poll() is not None:
                    self.fail("Simulink 未就绪：" + matlab.communicate()[0][-5000:])
                self.assertLess(time.monotonic(), deadline, "Simulink 启动超时")
                time.sleep(0.2)
            receiver = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.target_receiver_cli",
                "--bind", network["destination"], "--port", "0", "--sink-host", "127.0.0.1",
                "--sink-port", str(simulink_port), "--run-id", "CONTROL-ROUNDTRIP", "--seconds", "40",
                "--decoder", "native57", "--simulink-warmup", "--report", str(directory / "receiver.json")),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertTrue(select.select([receiver.stdout], [], [], 10)[0], "接收端未就绪")
            address = json.loads(receiver.stdout.readline())["bind"]
            subprocess.run(("bash", launcher, "world", "-w", "hil_city", "-p", "0"),
                           env=env, capture_output=True, text=True, timeout=10, check=True)
            command = [sys.executable, "-m", "video_injection.gazebo_ssh_cli"]
            for key in ("ssh_target", "control_socket", "remote_dir", "remote_python", "source", "destination", "interface"):
                command.extend(("--" + key.replace("_", "-"), network[key]))
            command += ["--remote-report", remote_report, "--port", str(address[1]), "--run-id", "CONTROL-ROUNDTRIP",
                        "--fps", str(network.get("fps", 5)), "--seconds", "10", "--paired-state-topic", topic,
                        "--sampled-state-entity", "camera_carrier", "--sampled-state-model"]
            sender = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            _, sender_error = sender.communicate(timeout=45)
            self.assertEqual(sender.returncode, 0, sender_error)
            matlab_output, _ = matlab.communicate(timeout=50)
            (directory / "matlab.log").write_text(matlab_output, encoding="utf-8")
            self.assertEqual(matlab.returncode, 0, matlab_output[-5000:])
            receiver.send_signal(signal.SIGTERM)
            _, receiver_error = receiver.communicate(timeout=15)
            self.assertEqual(receiver.returncode, 0, receiver_error)
            result = json.loads(result_path.read_text())
            report = json.loads((directory / "receiver.json").read_text())
            self.assertEqual(result["input_sequence"], 1)
            self.assertEqual(result["command_status"], 2)
            self.assertTrue(result["no_command_before_video"])
            self.assertEqual(result["input_applied_step"], result["command_applied_step"])
            self.assertGreater(result["matched_frames"], 1)
            self.assertEqual(report["simulink_warmup"]["status"], "ACKNOWLEDGED")
            self.assertTrue(any(frame["status"] == "PEER_BYTES_ACKNOWLEDGED" for frame in report["frames"]))
            subprocess.run(("scp", "-o", "BatchMode=yes", "-o", "ControlPath=" + network["control_socket"],
                            network["ssh_target"] + ":" + remote_report, str(directory / "sender.json")),
                           check=True, capture_output=True, text=True, timeout=15)
            print("主链路报告：{}；注入机报告：{}".format(directory, remote_report), flush=True)
        finally:
            for process in (sender, receiver, matlab):
                if process is not None and process.poll() is None:
                    process.terminate()
                if process is not None:
                    process.communicate(timeout=10)
            if server.poll() is None:
                os.killpg(server.pid, signal.SIGTERM)
            server.wait(timeout=10)
            server_log.close()
