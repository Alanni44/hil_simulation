"""真实同机 C 模型状态驱动视频回环，不代表实体同步。"""

import hashlib
import hmac
import json
from pathlib import Path
import socket
import select
import subprocess
import sys
import tempfile
import time
import unittest

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from scripts.verify_l010_ccore_lifecycle import stage, wait_status
from video_injection.catalog import VideoCatalog
from video_injection.external_trigger import canonical_payload
from video_injection.model_clock import CcoreModelClock
from video_injection.rtp_probe import reassemble_h264
from video_injection.sei import extract_metadata


ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE = ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt"
MODEL_CONTRACT = ROOT / "artifacts/z_mission/model/hil_contract.json"


@unittest.skipUnless(EXECUTABLE.is_file() and MODEL_CONTRACT.is_file(), "本机生成 C 模型不可用")
class CcoreSoftwareCliTests(unittest.TestCase):
    def test_external_trigger_uses_observed_model_state_and_rejects_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, database, report, key_path = (root / name for name in ("source.mp4", "catalog.sqlite", "run.json", "key"))
            key = b"actual-test-key-32-bytes-minimum!!"
            key_path.write_bytes(key)
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R", model_version="M", scene_version="S",
                                            trigger_kind="EVENT", trigger_value="起飞", loop=True, operator="试验员")
            core = LocalCcore(EXECUTABLE, MODEL_CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), root)
            process = None
            try:
                core.start()
                current = core.client.status()["fields"]["sequence"]
                stage(core.client, "PAUSE", current + 50, [])
                paused = wait_status(core.client, "PAUSED")["fields"]["sequence"]
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as video_receiver, \
                        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
                    video_receiver.bind(("127.0.0.1", 0))
                    video_receiver.settimeout(5)
                    control.settimeout(5)
                    process = subprocess.Popen(
                        (sys.executable, "-u", "-m", "video_injection.ccore_software_cli", "--db", str(database),
                         "--policy", policy, "--model-port", str(core.command_port), "--port",
                         str(video_receiver.getsockname()[1]), "--seconds", "2", "--report", str(report),
                         "--trigger-bind", "127.0.0.1", "--trigger-port", "0", "--trigger-key", str(key_path),
                         "--trigger-client", "controller-1", "--enable-external-stop"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                    ready = json.loads(process.stdout.readline())
                    address = tuple(ready["address"])
                    def send_control(request_id, action="EVENT", event="起飞"):
                        payload = {"version": 1, "client_id": "controller-1", "run_id": "R", "request_id": request_id,
                                   "issued_at_ms": time.time_ns() // 1_000_000, "action": action, "event": event}
                        signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                        control.sendto(canonical_payload({"payload": payload, "hmac_sha256": signature}), address)
                        return json.loads(control.recv(8192))
                    self.assertEqual(send_control("paused")["status"], "REJECTED")
                    stage(core.client, "RESUME", paused, [])
                    wait_status(core.client, "RUNNING", after_step=paused)
                    self.assertEqual(send_control("running")["status"], "TRIGGERED")
                    packets = [video_receiver.recv(2048)]
                    while not packets[-1][1] & 0x80:
                        packets.append(video_receiver.recv(2048))
                    metadata = extract_metadata(reassemble_h264(packets))[0]["metadata"]
                    self.assertEqual(send_control("pause", "PAUSE", None)["status"], "REJECTED")
                    self.assertEqual(send_control("stop", "STOP", None)["status"], "STOP_REQUESTED")
                    _, error = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 0, error)
                    saved = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual(saved["state"], "STOPPED")
                    self.assertEqual(core.client.status()["fields"]["lifecycle"], "RUNNING")
                    stopped = next(event for event in saved["events"] if event["kind"] == "EXTERNAL_UDP_CONTROL"
                                   and event["response"]["status"] == "STOP_REQUESTED")
                    self.assertFalse(any(event["kind"] == "LOCAL_UDP_SENT" and
                                         event["local_monotonic_ns"] > stopped["local_monotonic_ns"]
                                         for event in saved["events"]))
                    triggered = next(event for event in saved["events"] if event["kind"] == "EXTERNAL_UDP_TRIGGER"
                                     and event["response"]["status"] == "TRIGGERED")
                    state = metadata["flight_state"]
                    self.assertEqual(state["receipt_sha256"], triggered["model_receipt_sha256"])
                    self.assertEqual(state["model_step"], triggered["model_step"])
                    self.assertFalse(state["synchronization_qualified"])
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)
                core.close()

    def test_real_model_pause_stops_new_loopback_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, database, report = root / "source.mp4", root / "catalog.sqlite", root / "pause.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=True, operator="试验员")
            core = LocalCcore(EXECUTABLE, MODEL_CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), root)
            process = None
            try:
                core.start()
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(5)
                    process = subprocess.Popen([sys.executable, "-m", "video_injection.ccore_software_cli", "--db",
                                                str(database), "--policy", policy, "--model-port", str(core.command_port),
                                                "--port", str(receiver.getsockname()[1]), "--seconds", "1.2", "--manual",
                                                "--report", str(report)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                               text=True)
                    self.assertGreater(len(receiver.recv(2048)), 12)
                    current = core.client.status()["fields"]["sequence"]
                    stage(core.client, "PAUSE", current + 50, [])
                    model_paused = wait_status(core.client, "PAUSED")
                    time.sleep(0.1)
                    receiver.settimeout(0.05)
                    try:
                        while receiver.recv(2048):
                            pass
                    except socket.timeout:
                        pass
                    with self.assertRaises(socket.timeout):
                        receiver.recv(2048)
                    stage(core.client, "STOP", model_paused["fields"]["sequence"], [])
                    wait_status(core.client, "STOPPED")
                    _, error = process.communicate(timeout=10)
                    self.assertNotEqual(process.returncode, 0, error)
                    saved = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual(saved["state"], "FAULT")
                    self.assertIn("CLOCK_UNSYNC", [event["kind"] for event in saved["events"]])
                    self.assertTrue(any(event["kind"] == "MODEL_STATUS_OBSERVED" and event["lifecycle"] == "STOPPED"
                                        for event in saved["events"]))
                    paused = next(event for event in saved["events"] if event["kind"] == "PAUSED")
                    self.assertFalse(any(event["kind"] == "LOCAL_UDP_SENT" and
                                         event["local_monotonic_ns"] > paused["local_monotonic_ns"]
                                         for event in saved["events"]))
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                core.close()

    def test_real_core_step_drives_loopback_and_timeout_stops_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, database = root / "source.mp4", root / "catalog.sqlite"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=True, operator="试验员")
            core = LocalCcore(EXECUTABLE, MODEL_CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), root)
            try:
                core.start()
                clock = CcoreModelClock(("127.0.0.1", core.command_port))
                earlier = clock.read()
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(5)
                    report = root / "run.json"
                    command = [sys.executable, "-m", "video_injection.ccore_software_cli", "--db", str(database),
                               "--policy", policy, "--model-port", str(core.command_port), "--port",
                               str(receiver.getsockname()[1]), "--seconds", "0.02", "--manual", "--report", str(report)]
                    completed = subprocess.run(command, capture_output=True, text=True, timeout=30)
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    packets = [receiver.recv(2048)]
                    self.assertGreater(len(packets[0]), 12)
                    while not packets[-1][1] & 0x80:
                        packets.append(receiver.recv(2048))
                    later = clock.read()
                    saved = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual(saved["model_time_source"], "LOCAL_CCORE_STATUS_UNQUALIFIED")
                    self.assertEqual(saved["hardware_sync"], "NOT_VERIFIED")
                    self.assertEqual(saved["target_consumption"], "NOT_VERIFIED")
                    sent = [event for event in saved["events"] if event["kind"] == "LOCAL_UDP_SENT"]
                    observed = [event for event in saved["events"] if event["kind"] == "MODEL_STATUS_OBSERVED"]
                    self.assertGreaterEqual(len(sent), 1)
                    self.assertTrue(all(earlier.model_step <= event["model_step"] <= later.model_step for event in sent))
                    self.assertTrue(all(any(item["model_step"] == event["model_step"] for item in observed) for event in sent))
                    self.assertTrue(all(any(item["receipt_sha256"] == event["model_receipt_sha256"] and
                                                item["model_step"] == event["model_step"] for item in observed)
                                        for event in sent))
                    self.assertTrue(all(not item["synchronization_qualified"] and len(item["receipt_sha256"]) == 64
                                        for item in observed))
                    metadata = extract_metadata(reassemble_h264(packets))[0]["metadata"]
                    state = metadata["flight_state"]
                    receipt_event = next(item for item in observed if item["receipt_sha256"] == state["receipt_sha256"])
                    receipt = json.loads(receipt_event["receipt_utf8"])
                    self.assertEqual(state["source"], "LOCAL_CCORE_STATE132")
                    self.assertFalse(state["synchronization_qualified"])
                    self.assertEqual(state["model_step"], metadata["model_step"])
                    self.assertEqual(state["snapshot"], receipt["fields"]["model_state"])
                    self.assertEqual(state["model_contract_sha256"], receipt["fields"].get("model_contract_sha256"))
                    self.assertEqual(state["model_contract_sha256"], receipt_event["model_contract_sha256"])
                    for item in observed:
                        raw = item["receipt_utf8"].encode("utf-8")
                        receipt = json.loads(raw)
                        self.assertEqual(hashlib.sha256(raw).hexdigest(), item["receipt_sha256"])
                        self.assertEqual(receipt["fields"]["sequence"], item["model_step"])
                        self.assertEqual(receipt["fields"]["model_state"]["model_step"], item["model_step"])
                        self.assertIn("position", receipt["fields"]["model_state"])
                        self.assertIn("orientation", receipt["fields"]["model_state"])
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent, \
                        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    silent.bind(("127.0.0.1", 0))
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(0.1)
                    failed_report = root / "failed.json"
                    command[command.index("--model-port") + 1] = str(silent.getsockname()[1])
                    command[command.index("--port") + 1] = str(receiver.getsockname()[1])
                    command[command.index("--report") + 1] = str(failed_report)
                    failed = subprocess.run(command, capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(failed.returncode, 0)
                    saved = json.loads(failed_report.read_text(encoding="utf-8"))
                    self.assertEqual(saved["state"], "FAULT")
                    self.assertEqual(saved["summary"]["frames_sent"], 0)
                    self.assertIn("CLOCK_UNSYNC", [event["kind"] for event in saved["events"]])
                    with self.assertRaises(socket.timeout):
                        receiver.recv(2048)
            finally:
                core.close()


if __name__ == "__main__":
    unittest.main()
