import math
import os
import hashlib
import io
import json
from pathlib import Path
import subprocess
import socket
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from video_injection.gazebo_pose_cli import GazeboPoseWriter, gazebo_pose, run
from video_injection.gazebo_camera import GazeboCamera
from video_injection.model_clock import CcoreModelClock
from video_injection.model_state_profile import Motion13Profile

ROOT = Path(__file__).resolve().parents[1]


class GazeboPoseTests(unittest.TestCase):
    def test_read_only_contract_preflight_with_actual_model(self):
        from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
        from video_injection.management_http import VideoManagementServer
        contract = ROOT / 'artifacts/z_mission/model/hil_contract.json'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core = LocalCcore(ROOT / 'artifacts/z_mission/bin/quadrotor_hil_rt', contract,
                              fixture(ROOT / 'docs/interfaces/baseline', 3), root)
            server = VideoManagementServer(root / 'video.sqlite')
            thread = server.serve_in_thread()
            try:
                core.start()
                base = 'http://{}:{}'.format(*server.address)
                def check(payload):
                    request = Request(base + '/api/video/model-contract-check', data=json.dumps(payload).encode(),
                                      headers={'Content-Type': 'application/json'})
                    with urlopen(request, timeout=5) as response:
                        return json.load(response)
                payload = {'model_port': core.command_port, 'contract': str(contract), 'require_contract_digest': False}
                result = check(payload)
                self.assertEqual(result['model_name'], json.loads(contract.read_text())['model_name'])
                self.assertEqual(result['contract_sha256'], hashlib.sha256(contract.read_bytes()).hexdigest())
                self.assertEqual(result['lifecycle'], 'RUNNING')
                self.assertFalse(result['synchronization_qualified'])
                self.assertIn(result['contract_binding'], ('NOT_REPORTED', 'MATCHES_REPORTED_DIGEST'))
                wrong = dict(payload, contract=str(ROOT / 'artifacts/generic_models/fixed_wing/hil_contract.json'))
                with self.assertRaises(HTTPError) as error:
                    check(wrong)
                self.assertEqual(error.exception.code, 400)
                if result['contract_binding'] == 'NOT_REPORTED':
                    with self.assertRaises(HTTPError) as error:
                        check(dict(payload, require_contract_digest=True))
                    self.assertEqual(error.exception.code, 400)
            finally:
                server.close()
                thread.join(timeout=5)
                core.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    @unittest.skipUnless((ROOT / "artifacts/generic_models/fixed_wing/logs/generated/fixed_wing_hil_ert_rtw/model_rt_bridge.h").is_file(),
                         "需要固定翼生成代码")
    def test_generated_fixed_wing_moves_actual_gazebo_carrier(self):
        from scripts.verify_l004_model_boundary import Core, configuration, configure_and_start, group_values
        from scripts.verify_l007_canplayer_session_vcan import fixture
        fixed = ROOT / "artifacts/generic_models/fixed_wing"
        code = fixed / "logs/generated/fixed_wing_hil_ert_rtw"
        source = ROOT / "c_core/src"
        contract_path = fixed / "hil_contract.json"
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="hil-fixed-wing-gazebo-") as directory:
            executable = Path(directory) / "fixed_wing_hil_rt"
            model_files = [code / name for name in ("fixed_wing_hil.c", "rtGetInf.c", "rtGetNaN.c", "rt_nonfinite.c")]
            core_files = [source / name for name in ("main_rt.c", "fixed_wing_v3_tcp.c", "mission_controller.c",
                          "model_rt_wrapper.c", "local_udp.c", "hal_stub.c", "realtime.c", "control_arbiter.c")]
            subprocess.run(["gcc", "-O2", "-pthread", "-I" + str(code), "-I" + str(source),
                            "-DMODEL_RT_BRIDGE_HEADER=model_rt_bridge.h", *map(str, model_files + core_files),
                            "-lm", "-lrt", "-ljson-c", "-o", str(executable)], check=True, capture_output=True, timeout=60)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserved:
                reserved.bind(("127.0.0.1", 0))
                port = reserved.getsockname()[1]
            environment = dict(os.environ, HIL_ALLOW_NONRT="1", HIL_UDP_CMD_PORT=str(port),
                               HIL_UDP_STATUS_PORT="0", HIL_UDP_SENSOR_PORT="0", HIL_V3_TCP_PORT="0")
            process = subprocess.Popen([str(executable)], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                core = Core(("127.0.0.1", port))
                deadline = time.monotonic() + 5
                while True:
                    try:
                        if core.status().get("accepted"):
                            break
                    except (OSError, TimeoutError):
                        if process.poll() is not None or time.monotonic() >= deadline:
                            self.fail("固定翼模型未启动")
                configure_and_start(core, configuration("fixed_wing_hil", contract, fixture(ROOT / "docs/interfaces/baseline", 3)))
                core.stage("flight_control", group_values(contract, "flight_control", altered=True))
                clock = CcoreModelClock(("127.0.0.1", port))
                first = clock.read()
                self.assertIsNone(first.model_contract_sha256)
                with self.assertRaisesRegex(ValueError, "严格模式拒绝启动"):
                    run(port, contract_path, (-166, -166, 30), 0.2, 1, "camera_carrier", require_contract_digest=True)
                from video_injection.management_http import VideoManagementServer
                management = VideoManagementServer(Path(directory) / "catalog.sqlite")
                management_thread = management.serve_in_thread()
                try:
                    base = "http://{}:{}".format(*management.address)
                    payload = {"model_port": port, "contract": str(contract_path), "origin": [-166, -166, 30],
                               "interval": 0.2, "seconds": 1, "entity": "camera_carrier", "acknowledge": True,
                               "require_contract_digest": True}
                    request = Request(base + "/api/video/gazebo-pose-runs", data=json.dumps(payload).encode(),
                                      headers={"Content-Type": "application/json"})
                    with urlopen(request, timeout=5) as response:
                        run_id = json.load(response)["pose_run_id"]
                    deadline = time.monotonic() + 5
                    while True:
                        with urlopen(base + "/api/video/gazebo-pose-runs/" + run_id, timeout=5) as response:
                            state = json.load(response)
                        if state["state"] != "RUNNING":
                            break
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                    self.assertEqual(state["state"], "FAILED")
                    self.assertIn("严格模式拒绝启动", state["output"])
                finally:
                    management.close()
                    management_thread.join(timeout=5)
                with GazeboCamera("/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image") as camera:
                    before_stamp, before_pixels = camera.frame()
                output = io.StringIO()
                with redirect_stdout(output):
                    run(port, contract_path, (-166, -166, 30), 0.2, 3, "camera_carrier")
                last = clock.read()
                with GazeboCamera("/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image") as camera:
                    after_stamp, after_pixels = camera.frame()
                lines = [line for line in output.getvalue().splitlines() if "已发布 ENU 位姿" in line]
                self.assertGreater(len(lines), 1, output.getvalue())
                published = [float(value) for value in lines[-1].split("已发布 ENU 位姿 ", 1)[1].split()]
                time.sleep(0.2)
                result = subprocess.run(("bash", str(ROOT / "scripts/gazebo_video_scene.sh"), "model", "-m",
                                         "camera_carrier", "-p"), capture_output=True, text=True, timeout=5, check=True)
                actual = [float(value) for value in result.stdout.split()]
                for expected, observed in zip(published, actual):
                    self.assertAlmostEqual(expected, observed, delta=0.03)
                first_pos, last_pos = first.model_state["position"], last.model_state["position"]
                distance = math.sqrt(sum((last_pos[k] - first_pos[k]) ** 2 for k in ("north_m", "east_m", "down_m")))
                self.assertGreater(distance, 0.05)
                self.assertGreater(after_stamp, before_stamp)
                self.assertNotEqual(hashlib.sha256(before_pixels).digest(), hashlib.sha256(after_pixels).digest())
                self.assertIn("fixed_wing_hil", output.getvalue())
                print("固定翼模型位移 {:.3f} m，最后载体位置 {}；摘要绑定 {}".format(
                    distance, actual[:3], "已验证" if first.model_contract_sha256 else "未验证"), flush=True)
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=5)

    def test_ned_frd_to_enu_flu(self):
        values = (10, 20, -5, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0)
        pose = gazebo_pose(values, (100, 200, 30))
        self.assertEqual(pose[:3], (120, 210, 35))
        self.assertAlmostEqual(pose[3], 0)
        self.assertAlmostEqual(pose[4], 0)
        self.assertAlmostEqual(pose[5], math.pi / 2)

    def test_reject_invalid_quaternion(self):
        with self.assertRaises(ValueError):
            gazebo_pose((0,) * 13, (0, 0, 0))

    def test_east_heading(self):
        root = math.sqrt(0.5)
        pose = gazebo_pose((0, 0, 0, 0, 0, 0, root, 0, 0, root, 0, 0, 0), (0, 0, 0))
        self.assertAlmostEqual(pose[5], 0)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_management_api_drives_actual_model_and_gazebo(self):
        from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
        from video_injection.management_http import VideoManagementServer
        contract = ROOT / "artifacts/z_mission/model/hil_contract.json"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt", contract,
                              fixture(ROOT / "docs/interfaces/baseline", 3), root)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=5) as response:
                    return json.load(response)
            try:
                core.start()
                payload = {"model_port": core.command_port, "contract": str(contract), "origin": [10, 20, 30],
                           "interval": 0.2, "seconds": 3, "entity": "camera_carrier", "acknowledge": False}
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/gazebo-pose-runs", payload)
                self.assertEqual(error.exception.code, 400)
                payload["acknowledge"] = True
                run_id = request("/api/video/gazebo-pose-runs", payload)["pose_run_id"]
                with self.assertRaises(HTTPError):
                    request("/api/video/gazebo-pose-runs", payload)
                deadline = time.monotonic() + 20
                while True:
                    result = request("/api/video/gazebo-pose-runs/" + run_id)
                    if result["state"] != "RUNNING":
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.2)
                self.assertEqual(result["state"], "COMPLETED", result.get("output"))
                self.assertIn("模型步", result["output"])
                self.assertTrue(result['report_available'])
                with urlopen(base + '/api/video/gazebo-pose-runs/' + run_id + '/report', timeout=5) as response:
                    entries = [json.loads(line) for line in response.read().splitlines()]
                self.assertEqual(entries[0]['kind'], 'START')
                self.assertEqual(entries[0]['contract_sha256'], hashlib.sha256(contract.read_bytes()).hexdigest())
                self.assertEqual(entries[-1]['kind'], 'TIME_LIMIT_REACHED')
                published = [row for row in entries if row['kind'] == 'POSE_PUBLISHED']
                self.assertGreater(len(published), 0)
                self.assertFalse(published[0]['synchronization_qualified'])
                self.assertEqual(published[0]['publication'], 'CALL_RETURNED_NOT_APPLICATION_VERIFIED')
                self.assertEqual(len(published[0]['model_receipt_sha256']), 64)
                fresh = VideoManagementServer(root / 'video.sqlite')
                fresh_thread = fresh.serve_in_thread()
                try:
                    url = 'http://{}:{}/api/video/gazebo-pose-runs/{}/report'.format(*fresh.address, run_id)
                    with urlopen(url, timeout=5) as response:
                        self.assertEqual([json.loads(line) for line in response.read().splitlines()], entries)
                finally:
                    fresh.close()
                    fresh_thread.join(timeout=5)
                actual = subprocess.run(("bash", str(ROOT / "scripts/gazebo_video_scene.sh"), "model", "-m",
                                         "camera_carrier", "-p"), capture_output=True, text=True, timeout=5, check=True)
                pose = [float(value) for value in actual.stdout.split()]
                self.assertAlmostEqual(pose[0], 10, delta=2)
                self.assertAlmostEqual(pose[1], 20, delta=2)
                self.assertAlmostEqual(pose[2], 30, delta=5)
                payload["seconds"] = 30
                second = request("/api/video/gazebo-pose-runs", payload)["pose_run_id"]
                deadline = time.monotonic() + 15
                while "模型步" not in request("/api/video/gazebo-pose-runs/" + second).get("output", ""):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.2)
                request("/api/video/gazebo-pose-runs/" + second + "/stop", {})
                while True:
                    stopped = request("/api/video/gazebo-pose-runs/" + second)
                    if stopped["state"] != "STOPPING":
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.2)
                self.assertEqual(stopped["state"], "STOPPED")
                self.assertTrue(stopped['report_available'])
            finally:
                server.close()
                thread.join(timeout=5)
                core.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_actual_core_drives_gazebo(self):
        from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
        contract = ROOT / "artifacts/z_mission/model/hil_contract.json"
        with tempfile.TemporaryDirectory() as directory:
            core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt", contract,
                              fixture(ROOT / "docs/interfaces/baseline", 3), Path(directory))
            try:
                core.start()
                run(core.command_port, contract, (10, 20, 30), 0.2, 2, "camera_carrier")
                result = subprocess.run(("bash", str(ROOT / "scripts/gazebo_video_scene.sh"),
                                         "model", "-m", "camera_carrier", "-p"),
                                        capture_output=True, text=True, timeout=5, check=True)
                pose = [float(value) for value in result.stdout.split()]
                self.assertEqual(len(pose), 6)
                self.assertAlmostEqual(pose[0], 10, delta=2)
                self.assertAlmostEqual(pose[1], 20, delta=2)
                self.assertAlmostEqual(pose[2], 30, delta=5)
            finally:
                core.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_published_distinct_poses_move_actual_carrier(self):
        with GazeboPoseWriter("camera_carrier") as writer:
            for target in ((12, 23, 34, 0, 0, 0), (19, 28, 38, 0, 0, 1.0)):
                writer.publish(target)
                time.sleep(0.2)
                result = subprocess.run(("bash", str(ROOT / "scripts/gazebo_video_scene.sh"),
                                         "model", "-m", "camera_carrier", "-p"),
                                        capture_output=True, text=True, timeout=5, check=True)
                actual = [float(value) for value in result.stdout.split()]
                self.assertEqual(len(actual), 6)
                for observed, expected in zip(actual, target):
                    self.assertAlmostEqual(observed, expected, delta=0.05)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_controlled_model_motion_drives_carrier(self):
        from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
        contract = ROOT / "artifacts/z_mission/model/hil_contract.json"
        with tempfile.TemporaryDirectory() as directory:
            core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt", contract,
                              fixture(ROOT / "docs/interfaces/baseline", 3), Path(directory))
            try:
                core.start()
                core.client.stage("flight_control", {"motor_command": [0.95, 0.95, 0.95, 0.95]})
                clock = CcoreModelClock(("127.0.0.1", core.command_port))
                first = clock.read()
                profile = Motion13Profile.load(contract)
                with GazeboPoseWriter("camera_carrier") as writer:
                    writer.publish(gazebo_pose(profile.project(first.model_state), (10, 20, 30)))
                with GazeboCamera("/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image") as camera:
                    before_time, before_pixels = camera.frame()
                run(core.command_port, contract, (10, 20, 30), 0.2, 3, "camera_carrier")
                last = clock.read()
                with GazeboCamera("/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image") as camera:
                    after_time, after_pixels = camera.frame()
                result = subprocess.run(("bash", str(ROOT / "scripts/gazebo_video_scene.sh"),
                                         "model", "-m", "camera_carrier", "-p"),
                                        capture_output=True, text=True, timeout=5, check=True)
                actual = [float(value) for value in result.stdout.split()]
                start_down = first.model_state["position"]["down_m"]
                end_down = last.model_state["position"]["down_m"]
                print("真实模型下向位置变化：{} -> {}，载体高度 {}".format(start_down, end_down, actual[2]))
                self.assertGreater(abs(end_down - start_down), 0.05)
                self.assertAlmostEqual(actual[2], 30 - end_down, delta=1.0)
                self.assertGreater(after_time, before_time)
                self.assertNotEqual(hashlib.sha256(before_pixels).digest(), hashlib.sha256(after_pixels).digest())
            finally:
                core.close()


if __name__ == "__main__":
    unittest.main()
