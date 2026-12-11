"""本机 C 模型、文件视频和目标算法的端到端联调。"""

import json
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from video_injection.catalog import VideoCatalog
from video_injection.management_http import VideoManagementServer
from video_injection.result_channel import acknowledge_result, receive_result


ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE = ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt"
CONTRACT = ROOT / "artifacts/z_mission/model/hil_contract.json"


class ManagementResultConfigurationTests(unittest.TestCase):
    def test_rejects_invalid_result_configuration_before_opening_database(self):
        for config in ({"algorithm_result_port": 1000},
                       {"algorithm_processor": "test:process", "algorithm_result_port": 0},
                       {"algorithm_processor": "test:process", "algorithm_result_sink": ""},
                       {"algorithm_processor": "test:process", "algorithm_result_sink": "test:sink",
                        "algorithm_result_port": 1000}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                VideoManagementServer("unused.sqlite", **config)


@unittest.skipUnless(EXECUTABLE.is_file() and CONTRACT.is_file(), "本机生成 C 模型不可用")
class CcoreAlgorithmTests(unittest.TestCase):
    def test_management_launches_model_algorithm_and_exposes_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "source.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "30", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            db = root / "catalog.sqlite"
            with VideoCatalog(db) as catalog:
                asset = catalog.register(video, operator="test")
                policy = catalog.add_policy(asset, run_id="WEB", model_version="test", scene_version="test",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="test")
            core = LocalCcore(EXECUTABLE, CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), root)
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", 0))
            listener.listen(4)
            listener.settimeout(0.1)
            received = []
            stop = threading.Event()
            def receive_model_results():
                while not stop.is_set():
                    try:
                        connection, _ = listener.accept()
                    except socket.timeout:
                        continue
                    with connection:
                        record = receive_result(connection)
                        received.append(record)
                        acknowledge_result(connection, record)
            result_thread = threading.Thread(target=receive_model_results)
            result_thread.start()
            server = VideoManagementServer(db, algorithm_processor="tests.video_algorithm_fixture:mean_luma",
                                           algorithm_result_port=listener.getsockname()[1])
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return response.read()
            try:
                core.start()
                payload = {"policy_id": policy, "model_port": core.command_port, "seconds": 0.1,
                           "decoder": "native57", "max_late_steps": 1, "event": None}
                run_id = json.loads(request("/api/video/algorithm-runs", payload))["algorithm_run_id"]
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    state = json.loads(request("/api/video/algorithm-runs/" + run_id))
                    if state["state"] != "RUNNING":
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(state.get("summary"), state)
                summary = json.loads(request("/api/video/algorithm-reports/" + run_id + "/summary"))
                rows = request("/api/video/algorithm-reports/" + run_id + "/algorithm").splitlines()
                self.assertEqual(summary["resource_sha256"], asset)
                self.assertFalse(summary["source_playback_complete"])
                self.assertEqual(summary["status"], "INCOMPLETE")
                self.assertEqual(state["state"], "FAILED")
                self.assertGreater(len(rows), 0)
                self.assertEqual(summary["frames_processed"], len(rows))
                self.assertEqual(summary["result_peer_acknowledged"], len(rows))
                self.assertEqual(len(received), len(rows))
                self.assertEqual(received[0]["sei_json_sha256"], json.loads(rows[0])["sei_json_sha256"])
                self.assertEqual(json.loads(rows[0])["metadata"]["run_id"], "WEB")
                self.assertEqual(json.loads(request("/api/video/algorithm-reports?run_id=WEB"))[0]["report_id"], run_id)
                self.assertEqual(json.loads(request("/api/video/algorithm-reports?run_id=OTHER")), [])
                server.close()
                thread.join(timeout=5)
                server = VideoManagementServer(db)
                thread = server.serve_in_thread()
                base = "http://{}:{}".format(*server.address)
                self.assertEqual(json.loads(request("/api/video/algorithm-reports?run_id=WEB"))[0]["report_id"], run_id)
                self.assertEqual(json.loads(request("/api/video/algorithm-reports/" + run_id + "/summary"))["status"],
                                 "INCOMPLETE")
            finally:
                server.close()
                thread.join(timeout=5)
                core.close()
                stop.set()
                result_thread.join(timeout=5)
                listener.close()

    def test_file_model_and_algorithm_are_associated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "source.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            db = root / "catalog.sqlite"
            with VideoCatalog(db) as catalog:
                asset = catalog.register(video, operator="test")
                policy = catalog.add_policy(asset, run_id="R1", model_version="test", scene_version="test",
                                            trigger_kind="EVENT", trigger_value="takeoff", loop=True, operator="test")
            core = LocalCcore(EXECUTABLE, CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), root)
            process = None
            result_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            result_listener.bind(("127.0.0.1", 0))
            result_listener.listen(4)
            result_listener.settimeout(0.1)
            sink_results = []
            stop = threading.Event()
            def receive_model_results():
                while not stop.is_set():
                    try:
                        connection, _ = result_listener.accept()
                    except socket.timeout:
                        continue
                    with connection:
                        record = receive_result(connection)
                        sink_results.append(record)
                        acknowledge_result(connection, record)
            result_thread = threading.Thread(target=receive_model_results, daemon=True)
            result_thread.start()
            try:
                core.start()
                output = root / "result"
                key = root / "key"
                key.write_bytes(b"actual-test-key-at-least-32-bytes!")
                process = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.ccore_algorithm_cli",
                                          "--db", str(db), "--policy", policy, "--model-port", str(core.command_port),
                                          "--processor", "tests.video_algorithm_fixture:mean_luma", "--seconds", "3",
                                          "--result-port", str(result_listener.getsockname()[1]),
                                          "--poll-ms", "0.1", "--decoder", "native57", "--max-late-steps", "1",
                                          "--trigger-key", str(key), "--trigger-client", "controller", "--enable-external-stop",
                                          "--output", str(output)), cwd=ROOT,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([process.stdout], [], [], 15)[0])
                ready = json.loads(process.stdout.readline())
                self.assertEqual(ready["external_trigger"], "LISTENING")
                trigger = subprocess.run((sys.executable, "-m", "video_injection.external_trigger", "--host",
                                          ready["address"][0], "--port", str(ready["address"][1]), "--key", str(key),
                                          "--client", "controller", "--run-id", "R1", "--event", "takeoff"),
                                         cwd=ROOT, capture_output=True, text=True, timeout=10)
                self.assertEqual(trigger.returncode, 0, trigger.stderr)
                self.assertEqual(json.loads(trigger.stdout)["response_unverified"]["status"], "TRIGGERED")
                stopped = subprocess.run((sys.executable, "-m", "video_injection.external_trigger", "--host",
                                          ready["address"][0], "--port", str(ready["address"][1]), "--key", str(key),
                                          "--client", "controller", "--run-id", "R1", "--action", "STOP"),
                                         cwd=ROOT, capture_output=True, text=True, timeout=10)
                self.assertEqual(stopped.returncode, 0, stopped.stderr)
                self.assertEqual(json.loads(stopped.stdout)["response_unverified"]["status"], "STOP_REQUESTED")
                _, error = process.communicate(timeout=35)
                self.assertTrue((output / "summary.json").exists(), error)
                summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
                result = [json.loads(line) for line in (output / "algorithm.jsonl").read_text().splitlines()]
                sender_report = json.loads((output / "sender.json").read_text(encoding="utf-8"))
                self.assertEqual(sender_report["state"], "STOPPED")
                self.assertEqual(core.client.status()["fields"]["lifecycle"], "RUNNING")
                trigger_event = next(item for item in sender_report["events"] if item["kind"] == "EXTERNAL_UDP_TRIGGER")
                self.assertEqual(trigger_event["response"]["status"], "TRIGGERED")
                self.assertGreater(summary["frames_processed"], 0)
                self.assertEqual(len(sink_results), summary["frames_processed"])
                self.assertEqual(summary["result_peer_acknowledged"], len(sink_results))
                self.assertEqual(sink_results[0]["metadata"]["model_step"], result[0]["metadata"]["model_step"])
                self.assertEqual(summary["frames_processed"], len(result))
                self.assertEqual(summary["matched_sei"], len(result))
                self.assertEqual(summary["frames_with_exact_step_flight_state"],
                                 sum("flight_state" in row["metadata"] for row in result))
                self.assertEqual(summary["frames_with_late_observed_flight_state"],
                                 sum("observed_flight_state" in row["metadata"] for row in result))
                self.assertEqual(summary["resource_sha256"], asset)
                self.assertEqual(summary["decoder"], "native57")
                self.assertEqual(summary["max_late_steps"], 1)
                self.assertEqual(summary["trigger_kind"], "EVENT")
                self.assertEqual(summary["trigger_source"], "EXTERNAL_UDP")
                self.assertIsNone(summary["simulated_event"])
                self.assertEqual(result[0]["metadata"]["resource_sha256"], asset)
                self.assertIn("model_step", result[0]["metadata"])
                self.assertEqual(result[0]["metadata"]["model_step"], trigger_event["model_step"])
                self.assertEqual(result[0]["metadata"]["declared_model_version"], "test")
                self.assertEqual(result[0]["metadata"]["declared_scene_version"], "test")
                self.assertIn("model_contract_sha256", result[0]["metadata"]["flight_state"])
                self.assertEqual(summary["declared_model_version"], "test")
                self.assertIn(result[0]["metadata"]["flight_state"]["model_contract_sha256"],
                              summary["observed_model_contract_sha256"])
                self.assertGreater(result[0]["processor_result"]["mean_luma"], 0)
                self.assertEqual(process.returncode, 0 if summary["status"] == "ALL_SENT_FRAMES_PROCESSED" else 1)
                self.assertEqual(summary["hardware_sync"], "NOT_VERIFIED")
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)
                stop.set()
                result_thread.join(timeout=5)
                result_listener.close()
                core.close()


if __name__ == "__main__":
    unittest.main()
