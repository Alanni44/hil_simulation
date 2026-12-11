"""可选的真实双机联调：管理接口、C 模型、Gazebo 与演示算法。"""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import subprocess
import sys
import unittest
import uuid
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from video_injection.management_http import VideoManagementServer


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_NETWORK") == "1", "需要已启动的独立 Gazebo 和注入机")
class GazeboManagedNetworkTests(unittest.TestCase):
    def test_managed_model_pose_network_and_receiver(self):
        config = json.loads(os.environ["HIL_TEST_GAZEBO_NETWORK_CONFIG"])
        contract = ROOT / "artifacts/z_mission/model/hil_contract.json"
        with tempfile.TemporaryDirectory(prefix="hil-managed-network-") as directory:
            root = Path(directory)
            core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt", contract,
                              fixture(ROOT / "docs/interfaces/baseline", 3), root)
            provider = os.environ.get("HIL_TEST_ANNOTATION_PROVIDER")
            server = VideoManagementServer(root / "video.sqlite", algorithm_processor="tests.video_algorithm_fixture:mean_luma",
                                           gazebo_annotation_provider=provider)
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)
            def wait_state(path, wanted, timeout=30):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    result = request(path)
                    if result["state"] in wanted:
                        return result
                    if result["state"] in ("FAILED", "COMPLETED", "STOPPED"):
                        self.fail("运行提前结束：" + str(result))
                    time.sleep(0.2)
                self.fail("运行等待超时：" + path)
            try:
                core.start()
                self.assertEqual(request("/api/video/gazebo-config")["annotation_provider"], provider)
                pose = request("/api/video/gazebo-pose-runs", {"model_port": core.command_port,
                    "contract": str(contract), "origin": [-166, -166, 30], "interval": 0.2,
                    "seconds": 8 if os.environ.get('HIL_TEST_POSE_NATURAL') == '1' else 60,
                    "entity": "camera_carrier", "acknowledge": True})["pose_run_id"]
                deadline = time.monotonic() + 20
                while "模型步" not in request("/api/video/gazebo-pose-runs/" + pose).get("output", ""):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.2)
                run_name = "managed-network-test"
                target = request("/api/video/target-runs", {"bind": config["destination"], "port": 0,
                    "run_id": run_name, "seconds": 45, "decoder": "native57", "acknowledge": True})["target_run_id"]
                listening = wait_state("/api/video/target-runs/" + target, {"LISTENING"})
                payload = dict(config, port=listening["bind"][1], run_id=run_name, model_port=core.command_port,
                               topic="/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image",
                               seconds=10, fps=int(os.environ.get("HIL_TEST_GAZEBO_FPS", "5")), acknowledge=True)
                if os.environ.get('HIL_TEST_GAZEBO_MODEL_BINDING') == '1':
                    payload['model_port'] = None
                    payload['pose_run_id'] = '0' * 32
                    with self.assertRaises(HTTPError) as error:
                        request('/api/video/gazebo-runs', payload)
                    self.assertEqual(error.exception.code, 400)
                    payload['pose_run_id'] = pose
                if os.environ.get("HIL_TEST_CAMERA_GEOMETRY") == "1":
                    payload["camera_geometry"] = True
                trigger_key = None
                if os.environ.get("HIL_TEST_GAZEBO_TRIGGER") == "1":
                    trigger_key = root / "key"
                    trigger_key.write_bytes(b"managed-gazebo-test-key-32-bytes!")
                    remote_key = config["remote_dir"] + "/managed-trigger-" + uuid.uuid4().hex + ".key"
                    subprocess.run(["scp", "-o", "BatchMode=yes", "-o", "ControlPath=" + config["control_socket"],
                                    str(trigger_key), config["ssh_target"] + ":" + remote_key],
                                   check=True, capture_output=True, timeout=15)
                    payload["external"] = {"bind": config["source"], "port": 0, "key_path": remote_key,
                                           "client_id": "controller", "kind": "EVENT", "value": "takeoff",
                                           "transport": "udp", "acknowledge": True}
                    if os.environ.get("HIL_TEST_GAZEBO_MANAGED_CONTROL") == "1":
                        payload["external"]["enable_control"] = True
                sender = request("/api/video/gazebo-runs", payload)["gazebo_run_id"]
                if os.environ.get('HIL_TEST_POSE_END_STOP') == '1':
                    records_path = root / 'video_target_runs' / target / 'algorithm.jsonl'
                    deadline = time.monotonic() + 20
                    while not (records_path.exists() and records_path.stat().st_size):
                        self.assertLess(time.monotonic(), deadline)
                        self.assertEqual(request('/api/video/gazebo-runs/' + sender)['state'], 'RUNNING')
                        time.sleep(0.1)
                    natural = os.environ.get('HIL_TEST_POSE_NATURAL') == '1'
                    failure = os.environ.get('HIL_TEST_POSE_FAILURE') == '1'
                    if failure:
                        with server._runs_lock:
                            bridge_process = server._processes[pose]
                        bridge_process.terminate()
                    elif not natural:
                        request('/api/video/gazebo-pose-runs/' + pose + '/stop', {})
                    sent = wait_state('/api/video/gazebo-runs/' + sender, {'FAILED'}, timeout=30)
                    reason = ('POSE_BRIDGE_FAILED' if failure else
                              'POSE_BRIDGE_COMPLETED' if natural else 'POSE_BRIDGE_STOP_REQUESTED')
                    self.assertEqual(sent['stop_reason'], reason)
                    self.assertEqual(sent['pose_run_id'], pose)
                    saved = request('/api/video/gazebo-reports/' + sender + '/summary')
                    self.assertEqual(saved['stop_reason'], reason)
                    time.sleep(0.5)
                    size = records_path.stat().st_size
                    time.sleep(1)
                    self.assertEqual(records_path.stat().st_size, size)
                    request('/api/video/target-runs/' + target + '/stop', {})
                    wait_state('/api/video/target-runs/' + target, {'COMPLETED'}, timeout=20)
                    print('位姿桥停止后关联视频已停止；发送报告状态：{}'.format(sent['sender_report']), flush=True)
                    return
                if trigger_key is not None:
                    deadline = time.monotonic() + 20
                    while True:
                        status = request("/api/video/gazebo-runs/" + sender)
                        if status.get("trigger_listener"):
                            break
                        self.assertEqual(status["state"], "RUNNING", status)
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.1)
                    time.sleep(1)
                    records_path = root / "video_target_runs" / target / "algorithm.jsonl"
                    self.assertFalse(records_path.exists() and records_path.stat().st_size)
                    trigger = request("/api/video/gazebo-runs/" + sender + "/trigger", {})
                    self.assertEqual(trigger["response_unverified"]["status"], "TRIGGERED")
                    if os.environ.get("HIL_TEST_GAZEBO_MANAGED_CONTROL") == "1":
                        pause = request("/api/video/gazebo-runs/" + sender + "/pause", {})
                        self.assertEqual(pause["response_unverified"]["status"], "PAUSED")
                        time.sleep(0.5)
                        resume = request("/api/video/gazebo-runs/" + sender + "/resume", {})
                        self.assertEqual(resume["response_unverified"]["status"], "RESUMED")
                sent = wait_state("/api/video/gazebo-runs/" + sender, {"COMPLETED"}, timeout=45)
                if os.environ.get('HIL_TEST_GAZEBO_MODEL_BINDING') == '1':
                    self.assertEqual(sent['model_contract'], str(contract))
                    self.assertEqual(sent['pose_run_id'], pose)
                    self.assertEqual(sent['expected_model_contract_sha256'], hashlib.sha256(contract.read_bytes()).hexdigest())
                self.assertEqual(sent["sender_report"], "SAVED", sent)
                sender_report = request("/api/video/gazebo-reports/" + sender + "/sender")
                if os.environ.get("HIL_TEST_GAZEBO_MANAGED_CONTROL") == "1":
                    events = sender_report["events"]
                    paused = next(i for i, event in enumerate(events) if event["kind"] == "LIVE_CONTROL_PAUSED")
                    resumed = next(i for i, event in enumerate(events) if event["kind"] == "LIVE_CONTROL_RESUMED")
                    self.assertFalse(any(event["kind"] == "NETWORK_UDP_SENT" for event in events[paused:resumed]))
                self.assertEqual(sender_report["run_id"], run_name)
                self.assertEqual(request("/api/video/gazebo-reports?run_id=" + run_name)[0]["report_id"], sender)
                fresh_server = VideoManagementServer(root / "video.sqlite")
                fresh_thread = fresh_server.serve_in_thread()
                try:
                    fresh_url = "http://{}:{}/api/video/gazebo-reports/{}/summary".format(*fresh_server.address, sender)
                    with urlopen(fresh_url, timeout=5) as response:
                        self.assertEqual(json.load(response)["sender_report"], "SAVED")
                finally:
                    fresh_server.close()
                    fresh_thread.join(timeout=5)
                request("/api/video/target-runs/" + target + "/stop", {})
                received = wait_state("/api/video/target-runs/" + target, {"COMPLETED"}, timeout=20)
                records = [json.loads(line) for line in (root / "video_target_runs" / target / "algorithm.jsonl").read_text().splitlines()]
                self.assertGreater(len(records), 0)
                for record in records:
                    observation = record["metadata"]["model_observation"]
                    self.assertEqual(observation["association"], "AFTER_FRAME_READ_NOT_SYNCHRONIZED")
                    self.assertFalse(observation["synchronization_qualified"])
                    self.assertEqual(hashlib.sha256(observation["receipt_utf8"].encode()).hexdigest(), observation["receipt_sha256"])
                    if provider:
                        self.assertEqual(record["metadata"]["annotation_status"], "PROVIDER_SUPPLIED_NOT_VERIFIED")
                        self.assertEqual(record["metadata"]["annotation_source"], provider)
                    if os.environ.get("HIL_TEST_CAMERA_GEOMETRY") == "1":
                        geometry = record["metadata"]["camera_geometry"]
                        self.assertEqual((geometry["source_width"], geometry["source_height"]), (1280, 720))
                        self.assertEqual(geometry["frame_gazebo_time_ns"], record["metadata"]["frame_sim_time_ns"])
                print("管理接口跨机联调：处理 {} 帧，注入机报告 {}，接收摘要 {}".format(
                    len(records), sent["remote_report"], received["summary"]), flush=True)
                print("发送事件统计：{}".format({kind: sum(event["kind"] == kind for event in sender_report["events"])
                                      for kind in ("NETWORK_UDP_SENT", "FRAME_DROPPED")}), flush=True)
            finally:
                server.close()
                thread.join(timeout=5)
                core.close()
