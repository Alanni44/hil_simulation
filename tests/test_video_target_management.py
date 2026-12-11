"""使用真实视频和本机 RTP 验证模型端网页接收控制。"""

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from video_injection.catalog import VideoCatalog
from video_injection.management_http import VideoManagementServer
from video_injection.target_receiver_cli import acknowledge_frame, receive_frame


class TargetManagementTests(unittest.TestCase):
    def test_simulink_mode_delivers_to_local_frame_receiver_without_python_algorithm(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            root = Path(directory)
            source = root / "source.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "1", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            db = root / "video.sqlite"
            with VideoCatalog(db) as catalog:
                asset = catalog.register(source, operator="test")
                policy = catalog.add_policy(asset, run_id="TARGET", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="test")
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(15)
            received, errors = [], []
            def peer():
                try:
                    with listener.accept()[0] as connection:
                        connection.settimeout(15)
                        while True:
                            try:
                                header, _pixels = receive_frame(connection, allow_eof=True)
                            except EOFError:
                                break
                            received.append(header)
                            acknowledge_frame(connection, header)
                except Exception as exc:
                    errors.append(exc)
            peer_thread = threading.Thread(target=peer, daemon=True)
            peer_thread.start()
            server = VideoManagementServer(db)
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)
            try:
                payload = {"mode": "simulink", "sink_port": listener.getsockname()[1], "bind": "127.0.0.1",
                           "port": 0, "run_id": "TARGET", "seconds": 15, "decoder": "native57", "acknowledge": True}
                run_id = request("/api/video/target-runs", payload)["target_run_id"]
                deadline = time.monotonic() + 15
                while True:
                    state = request("/api/video/target-runs/" + run_id)
                    if state["state"] == "LISTENING":
                        break
                    self.assertEqual(state["state"], "PREPARING", state)
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                sender = subprocess.run((sys.executable, "-m", "video_injection.software_cli", "--db", str(db),
                                         "--policy", policy, "--port", str(state["bind"][1]), "--seconds", "1",
                                         "--manual", "--report", str(root / "sender.json")),
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(sender.returncode, 0, sender.stderr)
                while not received:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                while True:
                    progress = request("/api/video/target-runs/" + run_id).get("progress")
                    if progress and progress["acknowledged"] > 0:
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                self.assertEqual(progress["dropped_frames"], 0)
                request("/api/video/target-runs/" + run_id + "/stop", {})
                while True:
                    state = request("/api/video/target-runs/" + run_id)
                    if state["state"] not in ("PREPARING", "LISTENING", "STOPPING"):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                peer_thread.join(timeout=5)
                self.assertEqual(errors, [])
                self.assertEqual(state["state"], "COMPLETED", state)
                self.assertEqual(received[0]["metadata"]["run_id"], "TARGET")
                report = request("/api/video/target-reports/" + run_id + "/receiver")
                self.assertEqual(report["frames"][0]["status"], "PEER_BYTES_ACKNOWLEDGED")
                self.assertEqual(report["end_reason"], "STOP_REQUESTED")
            finally:
                server.close()
                thread.join(timeout=5)

    def test_web_starts_receives_stops_and_serves_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            db = root / "video.sqlite"
            with VideoCatalog(db) as catalog:
                asset = catalog.register(source, operator="test")
                policy = catalog.add_policy(asset, run_id="TARGET", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="test")
            server = VideoManagementServer(db, algorithm_processor="tests.video_verbose_algorithm_fixture:process",
                                           algorithm_result_sink="tests.video_verbose_algorithm_fixture:result_sink")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return response.read()
            try:
                payload = {"bind": "127.0.0.1", "port": 0, "run_id": "TARGET", "seconds": 20,
                           "decoder": "native57", "acknowledge": False}
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/target-runs", payload)
                self.assertEqual(error.exception.code, 400)
                payload["acknowledge"] = True
                payload["backup_source"] = "224.0.0.1"
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/target-runs", payload)
                self.assertEqual(error.exception.code, 400)
                payload["backup_source"] = "127.0.0.2"
                run_id = json.loads(request("/api/video/target-runs", payload))["target_run_id"]
                deadline = time.monotonic() + 15
                while True:
                    state = json.loads(request("/api/video/target-runs/" + run_id))
                    if state["state"] == "LISTENING":
                        break
                    self.assertEqual(state["state"], "PREPARING", state)
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                sender = subprocess.run((sys.executable, "-m", "video_injection.software_cli", "--db", str(db),
                                         "--policy", policy, "--port", str(state["bind"][1]), "--seconds", "1",
                                         "--manual", "--report", str(root / "sender.json")),
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(sender.returncode, 0, sender.stderr)
                records = root / "video_target_runs" / run_id / "algorithm.jsonl"
                while not records.exists() or not records.stat().st_size:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                self.assertEqual(json.loads(request("/api/video/target-runs/" + run_id + "/stop", {}))["state"], "STOPPING")
                while True:
                    state = json.loads(request("/api/video/target-runs/" + run_id))
                    if state["state"] not in ("PREPARING", "LISTENING", "STOPPING"):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                self.assertEqual(state["state"], "COMPLETED", state)
                summary = json.loads(request("/api/video/target-reports/" + run_id + "/summary"))
                receiver = json.loads(request("/api/video/target-reports/" + run_id + "/receiver"))
                self.assertEqual(receiver["backup_source"], "127.0.0.2")
                self.assertEqual(summary["end_reason"], "STOP_REQUESTED")
                self.assertGreater(summary["processed"], 0)
                self.assertEqual(summary["result_sink_calls_returned"], summary["processed"])
                self.assertEqual(summary["model_application"], "NOT_VERIFIED")
                algorithm_log = (root / "video_target_runs" / run_id / "algorithm.stderr.log").read_text()
                self.assertIn("测试算法模块加载", algorithm_log)
                self.assertIn("测试算法处理", algorithm_log)
                self.assertIn("测试结果适配输出", algorithm_log)
                self.assertEqual(len(request("/api/video/target-reports/" + run_id + "/algorithm").splitlines()),
                                 summary["processed"])
                server.close()
                thread.join(timeout=5)
                server = VideoManagementServer(db)
                thread = server.serve_in_thread()
                base = "http://{}:{}".format(*server.address)
                saved = json.loads(request("/api/video/target-reports/" + run_id + "/summary"))
                self.assertEqual(saved["processed"], summary["processed"])
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/target-runs", payload)
                self.assertEqual(error.exception.code, 400)
            finally:
                server.close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
