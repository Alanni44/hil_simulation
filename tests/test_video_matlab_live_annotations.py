"""可选真实双机 + Simulink 标注解析测试，不代表实体同步验收。"""

import json
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_NETWORK") == "1" and shutil.which("matlab"),
                     "需要 MATLAB、独立 Gazebo 和已部署兼容注入机候选")
class MatlabLiveAnnotationsTests(unittest.TestCase):
    def test_network_annotation_reaches_simulink_outputs(self):
        config = json.loads(os.environ["HIL_TEST_GAZEBO_NETWORK_CONFIG"])
        with tempfile.TemporaryDirectory(prefix="hil-annotation-simulink-") as directory:
            root = Path(directory)
            core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt",
                              ROOT / "artifacts/z_mission/model/hil_contract.json",
                              fixture(ROOT / "docs/interfaces/baseline", 3), root)
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                sink_port = reserve.getsockname()[1]
            ready, result = root / "ready", root / "result.json"
            command = ("try, addpath('{}'); test_hil_video_simulink_stream({},'{}','{}',false,true); "
                       "exit(0); catch e, disp(getReport(e,'extended')); exit(1); end").format(
                           ROOT / "matlab_scripts", sink_port, ready, result)
            matlab = receiver = None
            try:
                core.start()
                matlab = subprocess.Popen(("matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r", command),
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                deadline = time.monotonic() + 90
                while not ready.exists():
                    if matlab.poll() is not None or time.monotonic() > deadline:
                        self.fail("Simulink 未就绪：" + matlab.communicate(timeout=5)[0])
                    time.sleep(0.1)
                time.sleep(1)
                receiver = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.target_receiver_cli",
                    "--bind", config["destination"], "--port", "0", "--sink-host", "127.0.0.1",
                    "--sink-port", str(sink_port), "--run-id", "R1", "--seconds", "20", "--decoder", "native57",
                    "--report", str(root / "receiver.json"), "--progress"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
                listening = json.loads(receiver.stdout.readline())
                self.assertEqual(listening["status"], "LISTENING")
                remote_report = config["remote_dir"] + "/simulink-annotation-" + uuid.uuid4().hex + ".json"
                sender = [sys.executable, "-m", "video_injection.gazebo_ssh_cli"]
                for key in ("ssh_target", "control_socket", "remote_dir", "remote_python", "source", "destination", "interface"):
                    sender.extend(("--" + key.replace("_", "-"), config[key]))
                sender += ["--remote-report", remote_report, "--port", str(listening["bind"][1]), "--run-id", "R1",
                           "--seconds", "2", "--fps", "5", "--model-port", str(core.command_port),
                           "--annotation-provider", "tests.video_annotation_fixture:annotate"]
                sent = subprocess.run(sender, capture_output=True, text=True, timeout=35)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                output, _ = matlab.communicate(timeout=40)
                self.assertEqual(matlab.returncode, 0, output)
                observed = json.loads(result.read_text(encoding="utf-8"))
                self.assertEqual(observed["annotation_status"], 2)
                self.assertEqual(observed["annotation_count"], 1)
                self.assertTrue(observed["annotation_first_box_valid"])
                self.assertEqual(observed["annotation_first_box"], [10, 20, 30, 40])
                self.assertEqual(observed["annotation_first_label"], "测试标注")
                self.assertFalse(observed["state_valid"])
                metadata = json.loads(observed["sei_json"])
                self.assertFalse(metadata["model_observation"]["synchronization_qualified"])
                print("Simulink 已输出测试标签和目标框；注入机报告 {}".format(remote_report), flush=True)
            finally:
                if receiver is not None:
                    if receiver.poll() is None:
                        receiver.terminate()
                    receiver.communicate(timeout=10)
                if matlab is not None and matlab.poll() is None:
                    matlab.terminate()
                    matlab.communicate(timeout=10)
                core.close()
