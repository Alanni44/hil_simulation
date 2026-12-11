"""显式启用时，以隔离策略验证真实双机视频到 Simulink 接收块。"""

import json
import os
from pathlib import Path
import socket
import subprocess
import time
import unittest
from urllib.request import Request, urlopen

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from video_injection.management_http import VideoManagementServer


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get("HIL_TEST_SSH_FILE_CONFIG") and os.environ.get("HIL_TEST_WORK_DIR"),
                     "需要注入机隔离策略和新的持久证据目录")
class SshSimulinkTests(unittest.TestCase):
    def test_real_remote_file_reaches_simulink_and_delivery_comparison(self):
        config = json.loads(os.environ["HIL_TEST_SSH_FILE_CONFIG"])
        long_policy = os.environ.get("HIL_TEST_SSH_FILE_LONG_POLICY")
        if long_policy:
            config["policy"] = long_policy
        run_id = "SSH-FILE-CONTINUOUS" if long_policy else "SSH-FILE-NETWORK"
        root = Path(os.environ["HIL_TEST_WORK_DIR"])
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            sink_port = reserve.getsockname()[1]
        ready, result = root / "ready", root / "simulink-result.json"
        if long_policy:
            command = ("try, addpath('{}'); measure_hil_video_simulink_stream({},'{}','{}',15,'','{}'); "
                       "exit(0); catch e, disp(getReport(e,'extended')); exit(1); end").format(
                           ROOT / "matlab_scripts", sink_port, ready, result, run_id)
        else:
            ssh_observation = os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1'
            command = ("try, addpath('{}'); test_hil_video_simulink_stream({},'{}','{}',false,false,32,4096,'{}',"
                       "false,false,'quadrotor_hil','',{}); exit(0); catch e, disp(getReport(e,'extended')); exit(1); end").format(
                           ROOT / "matlab_scripts", sink_port, ready, result, run_id, 'true' if ssh_observation else 'false')
        core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt",
                          ROOT / "artifacts/z_mission/model/hil_contract.json",
                          fixture(ROOT / "docs/interfaces/baseline", 3), root)
        server = VideoManagementServer(root / "catalog.sqlite")
        thread = server.serve_in_thread()
        base = "http://{}:{}".format(*server.address)
        def request(path, payload=None):
            body = None if payload is None else json.dumps(payload).encode("utf-8")
            headers = {} if body is None else {"Content-Type": "application/json"}
            with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                return json.load(response)
        def wait(path, expected, timeout=30):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                value = request(path)
                if value["state"] in expected:
                    return value
                if value["state"] in ("FAILED", "COMPLETED", "STOPPED"):
                    self.fail("运行提前结束：" + str(value))
                time.sleep(0.1)
            self.fail("等待运行超时：" + path)
        matlab = None
        try:
            core.start()
            matlab = subprocess.Popen(("matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r", command),
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            deadline = time.monotonic() + 90
            while not ready.is_file():
                if matlab.poll() is not None:
                    self.fail("Simulink 未就绪：" + matlab.communicate(timeout=5)[0])
                self.assertLess(time.monotonic(), deadline, "Simulink 就绪超时")
                time.sleep(0.1)
            time.sleep(1)
            target = request("/api/video/target-runs", {"bind": config["destination"], "port": 0,
                "run_id": run_id, "seconds": 30, "decoder": "native57", "acknowledge": True,
                "mode": "simulink", "sink_port": sink_port, "queue_frames": 8 if long_policy else 1})["target_run_id"]
            listening = wait("/api/video/target-runs/" + target, {"LISTENING"})
            payload = dict(config, remote_report_dir=config["remote_dir"], port=listening["bind"][1],
                           model_port=core.command_port, seconds=5, poll_ms=1, max_late_steps=1 if long_policy else 0,
                           trigger="MANUAL", event=None, acknowledge=True)
            if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1':
                payload['include_model_observation'] = True
            sender = request("/api/video/ssh-file-runs", payload)["ssh_file_run_id"]
            sent = wait("/api/video/ssh-file-runs/" + sender, {"COMPLETED"})
            self.assertEqual(sent["sender_report"], "SAVED", sent)
            output, _ = matlab.communicate(timeout=30)
            self.assertEqual(matlab.returncode, 0, output)
            frame = json.loads(result.read_text(encoding="utf-8"))
            if long_policy:
                self.assertGreater(frame["received_frames"], 1)
            else:
                self.assertEqual(json.loads(frame["sei_json"])["run_id"], run_id)
                if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1':
                    model = json.loads(frame['sei_json'])['ssh_model_observation']
                    self.assertTrue(frame['ssh_model_valid'])
                    self.assertEqual(frame['ssh_model_state'], model['state'])
                    self.assertEqual(frame['ssh_model_observed_step'], model['model_step'])
                    self.assertEqual(frame['ssh_model_planned_step'], model['planned_model_step'])
                    self.assertFalse(model['synchronization_qualified'])
            request("/api/video/target-runs/" + target + "/stop", {})
            wait("/api/video/target-runs/" + target, {"COMPLETED"})
            comparison = request("/api/video/live-comparisons", {"ssh_file_report_id": sender,
                "target_report_id": target, "comparison_mode": "DELIVERY"})
            if long_policy:
                self.assertGreater(comparison["sent"], 1)
                self.assertEqual(frame["received_frames"], comparison["receiver_acknowledged"])
            else:
                self.assertEqual(comparison["status"], "OBSERVED_DELIVERY_RECORDS_MATCH")
                self.assertEqual((comparison["sent"], comparison["receiver_acknowledged"]), (1, 1))
            saved = request("/api/video/live-comparisons/" + comparison["comparison_id"])
            self.assertEqual(saved["model_application"], "NOT_VERIFIED")
            print("真实双机文件视频到 Simulink 接收对照：", comparison, flush=True)
        finally:
            if matlab is not None and matlab.poll() is None:
                matlab.terminate()
                matlab.communicate(timeout=10)
            server.close()
            thread.join(timeout=5)
            core.close()
