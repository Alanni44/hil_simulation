"""使用真实视频、数据库和本机 HTTP 服务验证视频准备接口。"""

import json
import os
import signal
import socket
from pathlib import Path
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.parse import quote

from video_injection.management_http import VideoManagementServer
from video_injection.catalog import VideoCatalog
from video_injection.rs422_draft import SyncFrame, encode_frame


class VideoManagementHttpTests(unittest.TestCase):
    def test_remote_deployment_rejects_invalid_or_unreachable_ssh(self):
        with tempfile.TemporaryDirectory() as directory:
            server = VideoManagementServer(Path(directory) / 'video.sqlite')
            thread = server.serve_in_thread()
            base = 'http://{}:{}'.format(*server.address)
            def request(payload):
                body = json.dumps(payload).encode()
                with urlopen(Request(base + '/api/video/remote-deployment', data=body,
                                     headers={'Content-Type': 'application/json'}), timeout=15) as response:
                    return json.load(response)
            try:
                for payload in ({'ssh_target': 'bad host', 'control_socket': ''},
                                {'ssh_target': 'user@127.0.0.1', 'control_socket': 'relative'}):
                    with self.assertRaises(HTTPError) as error:
                        request(payload)
                    self.assertEqual(error.exception.code, 400)
                if os.environ.get('HIL_TEST_VIDEO_REMOTE_SOCKET'):
                    result = request({'ssh_target': os.environ['HIL_TEST_VIDEO_REMOTE_TARGET'],
                                      'control_socket': os.environ['HIL_TEST_VIDEO_REMOTE_SOCKET']})
                    self.assertEqual(result['service'], 'hil-video-injection-user.service')
                    self.assertTrue(result['remote_dir'].startswith('/'))
                    self.assertTrue(result['remote_python'].startswith('/'))
            finally:
                server.close()
                thread.join(timeout=5)

    def test_external_control_management_uses_real_video_and_reports_listener(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            root = Path(directory)
            video, db, key = root / "source.mp4", root / "video.sqlite", root / "trigger.key"
            key.write_bytes(b"actual-test-key-32-bytes-minimum!!")
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:size=64x64:rate=1",
                            "-frames:v", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)),
                           check=True, capture_output=True)
            with VideoCatalog(db) as catalog:
                asset = catalog.register(video, operator="test")
                policy = catalog.add_policy(asset, run_id="EXTERNAL-WEB", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=True, operator="test")
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(5)
            server = VideoManagementServer(db)
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode()
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=5) as response:
                    return json.load(response)
            external = {"bind": "127.0.0.1", "port": 0, "key_path": str(key), "client_id": "controller-1",
                        "transport": "udp", "enable_control": True, "acknowledge": False}
            payload = {"policy_id": policy, "port": receiver.getsockname()[1], "seconds": 8, "start_step": 0,
                       "manual": False, "event": None, "external": external}
            try:
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/software-runs", payload)
                self.assertEqual(error.exception.code, 400)
                external["acknowledge"] = True
                run_id = request("/api/video/software-runs", payload)["software_run_id"]
                deadline = time.monotonic() + 15
                while True:
                    status = request("/api/video/software-runs/" + run_id)
                    if status.get("trigger_listener"):
                        break
                    self.assertEqual(status["state"], "RUNNING", status)
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                listener = status["trigger_listener"]
                self.assertEqual(listener["transport"], "udp")
                self.assertTrue(listener["control_enabled"])
                self.assertNotIn(str(key), json.dumps(listener))
                def control(action):
                    result = subprocess.run((sys.executable, "-m", "video_injection.external_trigger", "--host",
                                             listener["address"][0], "--port", str(listener["address"][1]),
                                             "--key", str(key), "--client", "controller-1", "--run-id",
                                             "EXTERNAL-WEB", "--action", action), capture_output=True,
                                            text=True, timeout=5, check=True)
                    return json.loads(result.stdout)["response_unverified"]["status"]
                self.assertEqual(control("TRIGGER"), "TRIGGERED")
                while not receiver.recv(2048)[1] & 0x80:
                    pass
                self.assertEqual(control("PAUSE"), "PAUSED")
                self.assertEqual(control("RESUME"), "RESUMED")
                self.assertEqual(control("STOP"), "STOP_REQUESTED")
                deadline = time.monotonic() + 10
                while True:
                    status = request("/api/video/software-runs/" + run_id)
                    if status["state"] not in ("RUNNING", "STOPPING"):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                self.assertEqual((status["state"], status["run_state"]), ("COMPLETED", "STOPPED"))
                self.assertEqual(status["trigger_listener"], listener)
                report = request("/api/video/software-reports/" + run_id)
                self.assertEqual([x["response"]["status"] for x in report["events"]
                                  if x["kind"] == "EXTERNAL_UDP_CONTROL"], ["PAUSED", "RESUMED", "STOP_REQUESTED"])
            finally:
                server.close()
                thread.join(timeout=5)

    def test_gazebo_run_http_requires_confirmation_and_reports_real_process_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            server = VideoManagementServer(Path(directory) / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)
            payload = {"ssh_target": "nobody@127.0.0.1", "control_socket": "", "remote_dir": "/tmp",
                       "remote_python": "/usr/bin/python3", "source": "127.0.0.1", "destination": "127.0.0.1",
                       "interface": "lo", "port": 5004, "run_id": "TEST", "model_port": None,
                       "topic": "/gazebo/nonexistent/image", "seconds": 0.1, "fps": 30, "acknowledge": False}
            for action in ("trigger", "pause", "resume"):
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/gazebo-runs/unknown/" + action, {})
                self.assertEqual(error.exception.code, 400)
            try:
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/gazebo-runs", payload)
                self.assertEqual(error.exception.code, 400)
                payload["camera_geometry"] = "true"
                payload["acknowledge"] = True
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/gazebo-runs", payload)
                self.assertEqual(error.exception.code, 400)
                del payload["camera_geometry"]
                payload["selection_policy"] = "INVALID"
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/gazebo-runs", payload)
                self.assertEqual(error.exception.code, 400)
                payload["selection_policy"] = "WAIT_NEW"
                payload["acknowledge"] = True
                run_id = request("/api/video/gazebo-runs", payload)["gazebo_run_id"]
                deadline = time.monotonic() + 20
                while True:
                    run = request("/api/video/gazebo-runs/" + run_id)
                    if run["state"] not in ("RUNNING", "COLLECTING"):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.1)
                self.assertEqual(run["state"], "FAILED")
                self.assertNotEqual(run["returncode"], 0)
                self.assertIn("gazebo-report-" + run_id + ".json", run["remote_report"])
                self.assertIn("跨机联调失败", run["output"])
                reports = request("/api/video/gazebo-reports?run_id=TEST")
                self.assertEqual(reports[0]["report_id"], run_id)
                self.assertEqual(request("/api/video/gazebo-reports/" + run_id + "/summary")["state"], "FAILED")
            finally:
                server.close()
                thread.join(timeout=5)

    def test_sigterm_stops_active_software_run_and_saves_report(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            db = root / "video.sqlite"
            with VideoCatalog(db) as catalog:
                asset = catalog.register(source, operator="test")
                policy = catalog.add_policy(asset, run_id="STOP", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=True, operator="test")
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(10)
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            process = subprocess.Popen((sys.executable, "-m", "video_injection.management_http", "--db", str(db),
                                        "--port", str(port)), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            base = "http://127.0.0.1:{}".format(port)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=5) as response:
                    return json.load(response)
            try:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        request("/api/video/assets")
                        break
                    except OSError:
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                run = request("/api/video/software-runs", {"policy_id": policy, "port": receiver.getsockname()[1],
                              "seconds": 30, "start_step": 0, "manual": True, "event": None})["software_run_id"]
                self.assertGreater(len(receiver.recv(2048)), 12)
                process.send_signal(signal.SIGTERM)
                _, error = process.communicate(timeout=20)
                self.assertEqual(process.returncode, 0, error)
                report = json.loads((root / "video_runs" / (run + ".json")).read_text(encoding="utf-8"))
                self.assertEqual(report["state"], "STOPPED")
                self.assertGreater(report["summary"]["frames_sent"], 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=5)

    def test_simulated_network_run_requires_confirmation_and_sends_to_configured_interface(self):
        links = json.loads(subprocess.check_output(("ip", "-j", "-4", "addr", "show", "up"), text=True))
        addresses = [(link["ifname"], info["local"]) for link in links for info in link.get("addr_info", [])
                     if info.get("scope") == "global"]
        if not addresses:
            self.skipTest("没有可用的非回环 IPv4 接口")
        interface, address = addresses[0]
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            db = root / "video.sqlite"
            with VideoCatalog(db) as catalog:
                asset = catalog.register(source, operator="test")
                policy = catalog.add_policy(asset, run_id="NETWORK", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="test")
            receiver.bind((address, 0))
            receiver.settimeout(10)
            server = VideoManagementServer(db)
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)
            try:
                network = {"destination": address, "source": address, "interface": interface, "acknowledge": False}
                payload = {"policy_id": policy, "port": receiver.getsockname()[1], "seconds": 1,
                           "start_step": 0, "manual": False, "event": None, "network": network}
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/software-runs", payload)
                self.assertEqual(error.exception.code, 400)
                network["acknowledge"] = True
                run_id = request("/api/video/software-runs", payload)["software_run_id"]
                deadline = time.monotonic() + 10
                while request("/api/video/software-runs/" + run_id).get("control_state") != "ARMED":
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                request("/api/video/software-runs/" + run_id + "/trigger", {})
                self.assertGreater(len(receiver.recv(2048)), 12)
                deadline = time.monotonic() + 10
                while True:
                    state = request("/api/video/software-runs/" + run_id)
                    if state["state"] not in ("RUNNING", "STOPPING"):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                self.assertEqual(state["state"], "COMPLETED", state)
                self.assertEqual(state["scope"], "NETWORK_SIMULATION_UNQUALIFIED")
                report = json.loads(Path(state["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(report["destination"]["host"], address)
                self.assertEqual(report["output_interface"], interface)
                self.assertEqual(report["transmission_scope"], "NETWORK_UDP_UNQUALIFIED")
                self.assertEqual(report["model_time_source"], "HOST_MONOTONIC_SIMULATION")
            finally:
                server.close()
                thread.join(timeout=5)

    def test_field_run_http_controls_real_pty_and_preserves_separate_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            ports = [os.openpty(), os.openpty()]
            original = [termios.tcgetattr(slave) for _, slave in ports]
            def request(path, value=None):
                body = None if value is None else json.dumps(value, ensure_ascii=False).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)
            try:
                with VideoCatalog(root / "video.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(5)
                    asset = catalog.register(source, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="FIELD", model_version="M", scene_version="S",
                                                trigger_kind="MANUAL", trigger_value=None, loop=True, operator="试验员")
                    data = {"policy_id": policy, "primary": os.ttyname(ports[0][1]), "secondary": os.ttyname(ports[1][1]),
                            "baud": 115200, "sync_format": "v1", "max_late_steps": 0, "timeout_ms": 5000,
                            "initial_timeout_ms": 5000, "seconds": 30, "port": receiver.getsockname()[1],
                            "network_destination": None, "network_source": None, "output_interface": None,
                            "backup_destination": None, "backup_port": None, "backup_source": None,
                            "backup_interface": None, "manual": True, "event": None,
                            "operator": "现场操作员", "acknowledge": False}
                    with self.assertRaises(HTTPError):
                        request("/api/video/field-runs", data)
                    data["acknowledge"] = True
                    run_id = request("/api/video/field-runs", data)["field_run_id"]
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        status = request("/api/video/field-runs/" + run_id)
                        if status["state"] == "WAITING_DRAFT_SYNC":
                            break
                        if status["state"] == "FAILED":
                            self.fail(str(status))
                        time.sleep(0.05)
                    self.assertEqual(status["state"], "WAITING_DRAFT_SYNC")
                    os.write(ports[0][0], encode_frame(SyncFrame(7, 1000, 1_000_000_000, "RUNNING")))
                    self.assertGreater(len(receiver.recv(2048)), 12)
                    self.assertEqual(request("/api/video/field-runs/" + run_id + "/stop", {})["state"], "STOPPING")
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        status = request("/api/video/field-runs/" + run_id)
                        if status["state"] in ("COMPLETED", "FAILED"):
                            break
                        time.sleep(0.05)
                    self.assertEqual(status["state"], "COMPLETED", status)
                    self.assertEqual(status["run_state"], "STOPPED")
                    report = request("/api/video/field-reports/" + run_id)
                    self.assertEqual(report["model_time_source"], "RS422_DRAFT_UNQUALIFIED")
                    self.assertEqual(report["hardware_sync"], "NOT_VERIFIED")
                    self.assertEqual(next(item for item in report["events"] if item["kind"] == "FIELD_OPERATOR")["operator"],
                                     "现场操作员")
                    self.assertEqual([entry["report_id"] for entry in request("/api/video/field-reports?run_id=FIELD")], [run_id])
                    self.assertEqual(request("/api/video/software-reports?run_id=FIELD"), [])
                    self.assertEqual([termios.tcgetattr(slave) for _, slave in ports], original)
            finally:
                server.close()
                thread.join(timeout=5)
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)

    def test_one_click_loopback_check_uses_real_sender_and_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, value=None):
                body = None if value is None else json.dumps(value, ensure_ascii=False).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=30) as response:
                    return json.load(response)
            try:
                with VideoCatalog(root / "video.sqlite") as catalog:
                    asset = catalog.register(source, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="R", model_version="M", scene_version="S",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                result = request("/api/video/loopback-checks", {"policy_id": policy, "seconds": 1})
                self.assertEqual(result["status"], "MATCHED", result)
                self.assertEqual(result["frames_sent"], result["frames_matched"])
                base_path = "/api/video/loopback-checks/" + result["check_id"]
                self.assertEqual(request(base_path + "/sender")["policy"]["policy_id"], policy)
                self.assertEqual(request(base_path + "/receiver")["decode"]["status"], "PROBE_DECODED")
                self.assertEqual(request(base_path + "/comparison")["resource_sha256"], asset)
                self.assertEqual(request(base_path + "/result")["target_consumption"], "NOT_VERIFIED")
                reports = request("/api/video/loopback-checks?run_id=R")
                self.assertEqual([item["check_id"] for item in reports], [result["check_id"]])
                self.assertEqual(reports[0]["status"], "MATCHED")
                self.assertEqual(request("/api/video/loopback-checks?run_id=other"), [])
                server.close()
                thread.join(timeout=5)
                server = VideoManagementServer(root / "video.sqlite")
                thread = server.serve_in_thread()
                base = "http://{}:{}".format(*server.address)
                self.assertEqual(request("/api/video/loopback-checks?run_id=R")[0]["check_id"], result["check_id"])
                with self.assertRaises(HTTPError):
                    request("/api/video/loopback-checks", {"policy_id": policy, "seconds": 6})
            finally:
                server.close()
                thread.join(timeout=5)

    def test_elementary_import_registers_asset_and_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source.h264'
            subprocess.run(('/usr/bin/ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=red:size=64x64:rate=25',
                            '-frames:v', '3', '-c:v', 'libx264', '-f', 'h264', str(source)), check=True, capture_output=True)
            server = VideoManagementServer(root / 'video.sqlite')
            thread = server.serve_in_thread()
            base = 'http://{}:{}'.format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode()
                headers = {} if body is None else {'Content-Type': 'application/json'}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=30) as response:
                    return json.load(response)
            try:
                result = request('/api/video/elementary-imports', {'path': str(source), 'operator': 'test',
                                                                     'codec': 'h264', 'fps': '25'})
                self.assertEqual(result['status'], 'REGISTERED', result)
                asset = request('/api/video/assets/' + result['asset_id'])
                self.assertEqual(len(asset['frames']), 3)
                manifest = request('/api/video/elementary-imports/' + result['conversion_id'])
                self.assertEqual(manifest['source']['codec'], 'h264')
                self.assertEqual(manifest['output']['sha256'], result['asset_id'])
                self.assertEqual(manifest['timing'], 'USER_DECLARED_CONSTANT_FPS_NOT_SOURCE_TIMESTAMPS')
            finally:
                server.close()
                thread.join(timeout=5)

    def test_raw_import_registers_new_asset_and_exposes_its_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "source.raw"
            original = b"\x10" * 4608 + b"\x20" * 4608
            raw.write_bytes(original)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)

            def request(path, value=None):
                body = None if value is None else json.dumps(value, ensure_ascii=False).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=30) as response:
                    return json.load(response)

            try:
                params = {"path": str(raw), "operator": "试验员", "width": 64, "height": 48,
                          "pixel_format": "yuv420p", "fps": "25"}
                result = request("/api/video/raw-imports", params)
                self.assertEqual(result["status"], "REGISTERED", result)
                asset = request("/api/video/assets/" + result["asset_id"])
                self.assertEqual((asset["width"], asset["height"], len(asset["frames"])), (64, 48, 2))
                self.assertEqual(asset["average_frame_rate"], "25/1")
                self.assertEqual(request("/api/video/assets/" + result["asset_id"] + "/annotations"), [])
                provenance = request("/api/video/raw-imports/" + result["conversion_id"])
                self.assertEqual(provenance["output"]["sha256"], result["asset_id"])
                self.assertEqual(provenance["source"]["pixel_format"], "yuv420p")
                self.assertEqual(provenance["annotations"], "NOT_COPIED")
                self.assertEqual(raw.read_bytes(), original)
                params["width"] = 63
                invalid = request("/api/video/raw-imports", params)
                self.assertEqual(invalid["status"], "FAILED")
                self.assertIn("偶数", invalid["error"])
                self.assertFalse(Path(invalid["output_path"]).exists())
                self.assertEqual(raw.read_bytes(), original)
                with self.assertRaises(HTTPError):
                    request("/api/video/raw-imports/not-an-id")
            finally:
                server.close()
                thread.join(timeout=5)

    def test_closing_server_stops_its_running_software_trial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(10)
                try:
                    with VideoCatalog(root / "video.sqlite") as catalog:
                        asset = catalog.register(source, operator="试验员")
                        policy = catalog.add_policy(asset, run_id="R", model_version="M", scene_version="S",
                                                    trigger_kind="MANUAL", trigger_value=None, loop=True,
                                                    operator="试验员")
                    run_id = server.start_software_run({"policy_id": policy, "port": receiver.getsockname()[1],
                                                        "seconds": 30, "start_step": 0, "manual": True,
                                                        "event": None}, "MANUAL")
                    process = server._processes[run_id]
                    self.assertGreater(len(receiver.recv(2048)), 12)
                    self.assertIsNone(process.poll())
                    server.close()
                    self.assertEqual(process.returncode, 0)
                    report = json.loads((root / "video_runs" / (run_id + ".json")).read_text(encoding="utf-8"))
                    self.assertEqual(report["state"], "STOPPED")
                    self.assertEqual(report["events"][-1]["kind"], "STOPPED")
                finally:
                    server.close()
                    thread.join(timeout=5)

    def test_offline_normalization_registers_new_video_and_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=25", "-frames:v", "25", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            original = source.read_bytes()
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)

            def request(path, value=None):
                body = None if value is None else json.dumps(value, ensure_ascii=False).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=30) as response:
                    return json.load(response)

            try:
                asset = request("/api/video/assets", {"path": str(source), "operator": "试验员"})["asset_id"]
                request("/api/video/assets/" + asset + "/annotations", {"frame_index": 0, "label": "目标",
                        "phase": "巡航", "details": {}, "operator": "试验员"})
                result = request("/api/video/assets/" + asset + "/normalize", {"operator": "试验员"})
                self.assertEqual(result["status"], "REGISTERED", result)
                normalized = request("/api/video/assets/" + result["asset_id"])
                self.assertEqual((normalized["width"], normalized["height"], len(normalized["frames"])), (1280, 720, 30))
                self.assertEqual(normalized["source_30fps_step_check"]["status"], "MATCHES_OBSERVED_STEPS")
                self.assertEqual(request("/api/video/assets/" + result["asset_id"] + "/annotations"), [])
                provenance = request("/api/video/normalizations/" + result["conversion_id"])
                self.assertEqual((provenance["source"]["sha256"], provenance["output"]["sha256"]),
                                 (asset, result["asset_id"]))
                self.assertEqual(provenance["annotations"], "NOT_COPIED")
                adjusted = request("/api/video/assets/" + asset + "/normalize", {"operator": "试验员", "fps": "25",
                                                                                  "width": 640, "height": 480})
                self.assertEqual(adjusted["status"], "REGISTERED", adjusted)
                adjusted_asset = request("/api/video/assets/" + adjusted["asset_id"])
                self.assertEqual(adjusted_asset["average_frame_rate"], "25/1")
                self.assertEqual((adjusted_asset["width"], adjusted_asset["height"]), (640, 480))
                record = request("/api/video/normalizations/" + adjusted["conversion_id"])
                self.assertEqual((record["target_fps"], record["target_width"], record["target_height"]), ("25/1", 640, 480))
                with self.assertRaises(HTTPError):
                    request("/api/video/assets/" + asset + "/normalize", {"operator": "试验员", "width": 641, "height": 480})
                self.assertEqual(source.read_bytes(), original)
            finally:
                server.close()
                thread.join(timeout=5)

    def test_waiting_run_accepts_later_manual_or_matching_event(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)

            def request(path, value=None):
                body = None if value is None else json.dumps(value, ensure_ascii=False).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)

            try:
                asset = request("/api/video/assets", {"path": str(source), "operator": "试验员"})["asset_id"]
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    for kind, trigger in (("MANUAL", None), ("EVENT", "目标出现")):
                        with self.subTest(kind=kind):
                            policy = request("/api/video/policies", {"asset_id": asset, "run_id": kind,
                                             "model_version": "M1", "scene_version": "S1", "trigger_kind": kind,
                                             "trigger_value": trigger, "loop": False, "operator": "试验员"})["policy_id"]
                            run_id = request("/api/video/software-runs", {"policy_id": policy, "port": receiver.getsockname()[1],
                                             "seconds": 5, "start_step": 0, "manual": False, "event": None})["software_run_id"]
                            deadline = time.monotonic() + 10
                            while request("/api/video/software-runs/" + run_id).get("control_state") != "ARMED":
                                self.assertLess(time.monotonic(), deadline)
                                time.sleep(0.05)
                            if kind == "EVENT":
                                request("/api/video/software-runs/" + run_id + "/event", {"event": "其他事件"})
                                receiver.settimeout(0.2)
                                with self.assertRaises(socket.timeout):
                                    receiver.recv(2048)
                                self.assertEqual(request("/api/video/software-runs/" + run_id)["control_state"], "ARMED")
                                request("/api/video/software-runs/" + run_id + "/event", {"event": trigger})
                            else:
                                request("/api/video/software-runs/" + run_id + "/trigger", {})
                            receiver.settimeout(5)
                            self.assertGreater(len(receiver.recv(2048)), 12)
                            while True:
                                state = request("/api/video/software-runs/" + run_id)
                                if state["state"] != "RUNNING":
                                    break
                                self.assertLess(time.monotonic(), deadline)
                                time.sleep(0.05)
                            report = json.loads(Path(state["report_path"]).read_text(encoding="utf-8"))
                            kinds = [event["kind"] for event in report["events"]]
                            self.assertIn("TRIGGERED", kinds)
                            self.assertIn("SIMULATED_MANUAL_TRIGGER" if kind == "MANUAL" else "SIMULATED_EVENT", kinds)
                            if kind == "EVENT":
                                self.assertEqual([event["event"] for event in report["events"] if event["kind"] == "SIMULATED_EVENT"],
                                                 ["其他事件", "目标出现"])
                            receiver.settimeout(0.05)
                            try:
                                while receiver.recv(2048):
                                    pass
                            except socket.timeout:
                                pass
            finally:
                server.close()
                thread.join(timeout=5)

    def test_http_starts_and_reports_real_software_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)

            def request(path, value=None):
                body = None if value is None else json.dumps(value).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)

            try:
                asset = request("/api/video/assets", {"path": str(source), "operator": "operator"})["asset_id"]
                policy = request("/api/video/policies", {"asset_id": asset, "run_id": "R1", "model_version": "M1",
                                 "scene_version": "S1", "trigger_kind": "MANUAL", "trigger_value": None,
                                 "loop": False, "operator": "operator"})["policy_id"]
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(10)
                    single = request("/api/video/single-frames", {"asset_id": asset, "policy_id": policy,
                                     "frame": 1, "model_step": 1000, "port": receiver.getsockname()[1]})
                    self.assertEqual(single["status"], "LOCAL_UDP_SENT")
                    self.assertGreater(len(receiver.recv(2048)), 12)
                    single_report = request("/api/video/single-frames/" + single["report_id"])
                    self.assertEqual((single_report["frame_index"], single_report["model_time_source"]),
                                     (1, "MANUALLY_SUPPLIED"))
                    self.assertEqual(single_report["target_consumption"], "NOT_VERIFIED")
                    with self.assertRaises(HTTPError):
                        request("/api/video/single-frames", {"asset_id": "wrong", "policy_id": policy,
                                "frame": 1, "model_step": 1000, "port": receiver.getsockname()[1]})
                    params = {"policy_id": policy, "port": receiver.getsockname()[1], "seconds": 0.2,
                              "start_step": 0, "manual": True, "event": None}
                    run_id = request("/api/video/software-runs", params)["software_run_id"]
                    self.assertGreater(len(receiver.recv(2048)), 12)
                    deadline = time.monotonic() + 15
                    while True:
                        status = request("/api/video/software-runs/" + run_id)
                        if status["state"] != "RUNNING" or time.monotonic() >= deadline:
                            break
                        time.sleep(0.1)
                    self.assertEqual(status["state"], "COMPLETED", status)
                    self.assertEqual(status["scope"], "LOCAL_LOOPBACK_SIMULATION")
                    report = json.loads(Path(status["report_path"]).read_text(encoding="utf-8"))
                    self.assertEqual(report["policy"]["policy_id"], policy)
                    self.assertEqual(report["model_time_source"], "HOST_MONOTONIC_SIMULATION")
                    self.assertEqual(status["summary"], report["summary"])
                    self.assertTrue(any(event["kind"] == "LOCAL_UDP_SENT" for event in report["events"]))
                    late_policy = request("/api/video/policies", {"asset_id": asset, "run_id": "R2", "model_version": "M1",
                                          "scene_version": "S1", "trigger_kind": "MODEL_STEP", "trigger_value": 1,
                                          "loop": False, "operator": "operator"})["policy_id"]
                    params.update({"policy_id": late_policy, "start_step": 2, "manual": False})
                    late_id = request("/api/video/software-runs", params)["software_run_id"]
                    deadline = time.monotonic() + 15
                    while True:
                        failed = request("/api/video/software-runs/" + late_id)
                        if failed["state"] != "RUNNING" or time.monotonic() >= deadline:
                            break
                        time.sleep(0.1)
                    self.assertEqual(failed["state"], "FAILED", failed)
                    self.assertEqual(failed["run_state"], "FAULT")
                    self.assertTrue(Path(failed["report_path"]).is_file())
                    receiver.settimeout(0.05)
                    try:
                        while receiver.recv(2048):
                            pass
                    except socket.timeout:
                        pass
                    receiver.settimeout(10)
                    loop_policy = request("/api/video/policies", {"asset_id": asset, "run_id": "R3", "model_version": "M1",
                                          "scene_version": "S1", "trigger_kind": "MANUAL", "trigger_value": None,
                                          "loop": True, "operator": "operator"})["policy_id"]
                    params.update({"policy_id": loop_policy, "start_step": 0, "manual": True, "seconds": 30})
                    stop_id = request("/api/video/software-runs", params)["software_run_id"]
                    self.assertGreater(len(receiver.recv(2048)), 12)
                    deadline = time.monotonic() + 10
                    while request("/api/video/software-runs/" + stop_id).get("control_state") != "RUNNING":
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                    self.assertEqual(request("/api/video/software-runs/" + stop_id + "/pause", {})["state"], "PAUSING")
                    while request("/api/video/software-runs/" + stop_id).get("control_state") != "PAUSED":
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                    receiver.settimeout(0.1)
                    try:
                        while receiver.recv(2048):
                            pass
                    except socket.timeout:
                        pass
                    with self.assertRaises(socket.timeout):
                        receiver.recv(2048)
                    self.assertEqual(request("/api/video/software-runs/" + stop_id + "/resume", {})["state"], "RESUMING")
                    receiver.settimeout(10)
                    self.assertGreater(len(receiver.recv(2048)), 12)
                    self.assertEqual(request("/api/video/software-runs/" + stop_id + "/stop", {})["state"], "STOPPING")
                    deadline = time.monotonic() + 15
                    while True:
                        stopped = request("/api/video/software-runs/" + stop_id)
                        if stopped["state"] not in ("RUNNING", "STOPPING") or time.monotonic() >= deadline:
                            break
                        time.sleep(0.1)
                    self.assertEqual(stopped["state"], "COMPLETED", stopped)
                    self.assertEqual(stopped["run_state"], "STOPPED")
                    stopped_report = json.loads(Path(stopped["report_path"]).read_text(encoding="utf-8"))
                    self.assertEqual(stopped_report["events"][-1]["kind"], "STOPPED")
                    paused = next(event for event in stopped_report["events"] if event["kind"] == "PAUSED")
                    resumed = next(event for event in stopped_report["events"] if event["kind"] == "RESUMED")
                    self.assertEqual(paused["model_step"], resumed["model_step"])
            finally:
                server.close()
                thread.join(timeout=5)
            restarted = VideoManagementServer(root / "video.sqlite")
            restart_thread = restarted.serve_in_thread()
            base = "http://{}:{}".format(*restarted.address)
            try:
                history = request("/api/video/software-reports?run_id=R1")
                self.assertEqual([entry["report_id"] for entry in history], [run_id])
                self.assertEqual(history[0]["summary"], report["summary"])
                self.assertEqual(request("/api/video/software-reports/" + run_id), report)
                self.assertEqual(request("/api/video/software-reports?run_id=unknown"), [])
                self.assertEqual(request("/api/video/software-reports?run_id=R3")[0]["report_id"], stop_id)
                single_history = request("/api/video/single-frames?run_id=R1")
                self.assertEqual([entry["report_id"] for entry in single_history], [single["report_id"]])
                self.assertEqual(request("/api/video/single-frames/" + single["report_id"]), single_report)
                self.assertEqual(request("/api/video/single-frames?run_id=unknown"), [])
            finally:
                restarted.close()
                restart_thread.join(timeout=5)
            other = VideoManagementServer(root / "other-video.sqlite")
            other_thread = other.serve_in_thread()
            base = "http://{}:{}".format(*other.address)
            try:
                self.assertEqual(request("/api/video/software-reports?run_id=R1"), [])
                self.assertEqual(request("/api/video/single-frames?run_id=R1"), [])
                with self.assertRaises(HTTPError):
                    request("/api/video/single-frames/" + single["report_id"])
                with self.assertRaises(HTTPError):
                    request("/api/video/software-reports/" + run_id)
            finally:
                other.close()
                other_thread.join(timeout=5)

    def test_upload_registers_real_video_and_discards_invalid_or_duplicate_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "2", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)

            def upload(data):
                request = Request(base + "/api/video/uploads?operator=" + quote("试验员"), data=data,
                                  headers={"Content-Type": "application/octet-stream"})
                with urlopen(request, timeout=20) as response:
                    return json.load(response)

            try:
                result = upload(source.read_bytes())
                with urlopen(base + "/api/video/assets/" + result["asset_id"], timeout=10) as response:
                    asset = json.load(response)
                self.assertEqual(Path(asset["path"]).read_bytes(), source.read_bytes())
                self.assertEqual(upload(source.read_bytes()), result)
                with self.assertRaises(HTTPError) as invalid:
                    upload(b"not an mp4")
                self.assertEqual(invalid.exception.code, 400)
                oversized = Request(base + "/api/video/uploads?operator=test", data=b"x",
                                    headers={"Content-Type": "application/octet-stream",
                                             "Content-Length": str(512 * 1024 * 1024 + 1)})
                with self.assertRaises(HTTPError) as too_large:
                    urlopen(oversized, timeout=10)
                self.assertEqual(too_large.exception.code, 400)
                self.assertEqual(list((root / "video_uploads").iterdir()), [Path(asset["path"])])
            finally:
                server.close()
                thread.join(timeout=5)

    def test_real_http_resource_annotation_and_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc=size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)

            def request(path, value=None):
                data = None if value is None else json.dumps(value, ensure_ascii=False).encode("utf-8")
                headers = {} if data is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=data, headers=headers), timeout=10) as response:
                    return response.status, json.load(response)

            try:
                with urlopen(base + "/video", timeout=10) as response:
                    self.assertIn("视频流与图像注入", response.read().decode("utf-8"))
                with urlopen(base + "/video_console.js", timeout=10) as response:
                    self.assertIn("policyForm", response.read().decode("utf-8"))
                status, result = request("/api/video/assets", {"path": str(source), "operator": "试验员"})
                self.assertEqual(status, 201)
                asset_id = result["asset_id"]
                self.assertEqual(request("/api/video/assets")[1][0]["asset_id"], asset_id)
                asset = request("/api/video/assets/" + asset_id)[1]
                self.assertEqual([frame["pts_us"] for frame in asset["frames"]], [0, 33333, 66667])
                self.assertEqual((asset["average_frame_rate"], asset["duration_us"]), ("30/1", 100000))
                self.assertEqual(asset["source_30fps_step_check"]["status"], "MATCHES_OBSERVED_STEPS")
                self.assertEqual(asset["malware_scan"], "NOT_PERFORMED_BY_MODULE")
                with urlopen(base + "/api/video/assets/" + asset_id + "/frames/1/preview", timeout=10) as response:
                    self.assertEqual(response.headers.get_content_type(), "image/jpeg")
                    self.assertTrue(response.read().startswith(b"\xff\xd8"))
                annotation = {"frame_index": 1, "label": "目标", "phase": "巡航",
                              "details": {"target_id": "T1", "category": "飞机", "event": "目标出现",
                                          "bounding_box": {"x": 2, "y": 3, "width": 10, "height": 12},
                                          "longitude": 120.1, "latitude": 30.2, "coordinate_system": "WGS84",
                                          "attitude": "航向 20 度", "notes": "待复核"}, "operator": "试验员"}
                self.assertEqual(request("/api/video/assets/" + asset_id + "/annotations", annotation)[0], 201)
                self.assertEqual(request("/api/video/assets/" + asset_id + "/annotations")[1][0]["label"], "目标")
                self.assertEqual(request("/api/video/assets/" + asset_id + "/annotations")[1][0]["details"],
                                 annotation["details"])
                for details in ({"bounding_box": {"x": 60, "y": 3, "width": 10, "height": 12}},
                                {"bounding_box": {"x": True, "y": 3, "width": 10, "height": 12}},
                                {"longitude": 120}, {"longitude": 181, "latitude": 0},
                                {"longitude": 0, "latitude": -91}):
                    invalid = {**annotation, "details": details}
                    with self.subTest(details=details), self.assertRaises(HTTPError) as error:
                        request("/api/video/assets/" + asset_id + "/annotations", invalid)
                    self.assertEqual(error.exception.code, 400)
                self.assertEqual(len(request("/api/video/assets/" + asset_id + "/annotations")[1]), 1)
                policy = {"asset_id": asset_id, "run_id": "RUN-1", "model_version": "M1", "scene_version": "S1",
                          "trigger_kind": "MODEL_STEP", "trigger_value": 1000, "loop": False, "operator": "试验员"}
                self.assertEqual(request("/api/video/policies", policy)[0], 201)
                self.assertEqual(request("/api/video/policies?run_id=RUN-1")[1][0]["trigger_value"], 1000)
                policy["trigger_value"] = True
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/policies", policy)
                self.assertEqual(error.exception.code, 400)
                self.assertEqual(len(request("/api/video/policies?run_id=RUN-1")[1]), 1)
                moved = root / "moved.mp4"
                moved.write_bytes(source.read_bytes())
                source.write_bytes(source.read_bytes() + b"changed")
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/assets/" + asset_id)
                self.assertEqual(error.exception.code, 400)
                with self.assertRaises(HTTPError):
                    request("/api/video/assets/" + asset_id + "/relink", {"path": str(source), "operator": "维护人"})
                self.assertEqual(request("/api/video/assets/" + asset_id + "/path-history")[1], [])
                self.assertEqual(request("/api/video/assets/" + asset_id + "/relink",
                                         {"path": str(moved), "operator": "维护人"})[0], 201)
                self.assertEqual(request("/api/video/assets/" + asset_id)[1]["path"], str(moved))
                self.assertEqual(request("/api/video/assets/" + asset_id + "/path-history")[1][0]["operator"], "维护人")
                self.assertEqual(request("/api/video/assets/" + asset_id + "/annotations")[1][0]["label"], "目标")
            finally:
                server.close()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())

    def test_gazebo_external_stop_route_validates_control_enabled_and_body(self):
        with tempfile.TemporaryDirectory() as directory:
            server = VideoManagementServer(Path(directory) / "video.sqlite", port=0)
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            process = subprocess.Popen(("sleep", "20"))
            try:
                server._processes["gz-stop-test"] = process
                server._runs["gz-stop-test"] = {
                    "state": "RUNNING", "scope": "GAZEBO_SSH_DIAGNOSTIC",
                    "trigger_listener": {"address": ["127.0.0.1", 19000], "transport": "udp"},
                }
                server._gazebo_controls["gz-stop-test"] = {
                    "external": {"enable_control": False, "key_path": "/tmp/k", "client_id": "c",
                                 "transport": "udp", "kind": "MANUAL"},
                    "ssh_target": "user@127.0.0.1", "control_socket": "",
                    "remote_dir": "/tmp", "remote_python": "/usr/bin/python3", "run_id": "R1",
                }
                req = Request(base + "/api/video/gazebo-runs/gz-stop-test/external-stop",
                              data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
                with self.assertRaises(HTTPError) as exc:
                    urlopen(req, timeout=5)
                self.assertEqual(exc.exception.code, 400)
                self.assertIn("未启用外部暂停、恢复和停止", exc.exception.read().decode("utf-8"))
                req_bad = Request(base + "/api/video/gazebo-runs/gz-stop-test/external-stop",
                                  data=b'{"extra":1}', headers={"Content-Type": "application/json"}, method="POST")
                with self.assertRaises(HTTPError) as exc2:
                    urlopen(req_bad, timeout=5)
                self.assertEqual(exc2.exception.code, 400)
                self.assertIn("控制请求不需要参数", exc2.exception.read().decode("utf-8"))
            finally:
                process.terminate()
                process.wait(timeout=5)
                server._processes.clear()
                server.close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
