"""真实 UDP 消息触发软件试验，输出仍只允许本机视频回环。"""

import hashlib
import hmac
import json
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.external_trigger import canonical_payload


class ExternalTriggerTests(unittest.TestCase):
    def test_external_software_pause_resume_stop_with_real_udp_and_tcp(self):
        for transport in ("udp", "tcp"):
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                video, database, key_path, report = (root / name for name in ("video.mp4", "catalog.sqlite", "key", "report.json"))
                key_path.write_bytes(b"actual-test-key-32-bytes-minimum!!")
                subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                "color=red:size=64x64:rate=1", "-frames:v", "2", "-c:v", "libx264",
                                "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
                with VideoCatalog(database) as catalog:
                    asset = catalog.register(video, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="CONTROL", model_version="M", scene_version="S",
                                                trigger_kind="MANUAL", trigger_value=None, loop=True, operator="试验员")
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(3)
                    process = subprocess.Popen(
                        (sys.executable, "-u", "-m", "video_injection.software_cli", "--db", str(database),
                         "--policy", policy, "--port", str(receiver.getsockname()[1]), "--report", str(report),
                         "--seconds", "8", "--trigger-bind", "127.0.0.1", "--trigger-port", "0",
                         "--trigger-key", str(key_path), "--trigger-client", "controller-1",
                         "--trigger-transport", transport, "--enable-external-control"),
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    try:
                        self.assertTrue(select.select([process.stdout], [], [], 15)[0])
                        address = json.loads(process.stdout.readline())["address"]
                        def command(action, expected_success=True):
                            result = subprocess.run(
                                (sys.executable, "-m", "video_injection.external_trigger", "--host", address[0],
                                 "--port", str(address[1]), "--key", str(key_path), "--client", "controller-1",
                                 "--run-id", "CONTROL", "--transport", transport, "--action", action),
                                capture_output=True, text=True, timeout=5)
                            self.assertEqual(result.returncode == 0, expected_success, result.stderr)
                            return json.loads(result.stdout)["response_unverified"]["status"]
                        self.assertEqual(command("PAUSE", False), "REJECTED")
                        self.assertEqual(command("TRIGGER"), "TRIGGERED")
                        while not receiver.recv(2048)[1] & 0x80:
                            pass
                        self.assertEqual(command("PAUSE"), "PAUSED")
                        receiver.settimeout(0.2)
                        with self.assertRaises(socket.timeout):
                            receiver.recv(2048)
                        self.assertEqual(command("RESUME"), "RESUMED")
                        receiver.settimeout(3)
                        while not receiver.recv(2048)[1] & 0x80:
                            pass
                        self.assertEqual(command("STOP"), "STOP_REQUESTED")
                        _, error = process.communicate(timeout=10)
                        self.assertEqual(process.returncode, 0, error)
                        saved = json.loads(report.read_text(encoding="utf-8"))
                        self.assertEqual(saved["state"], "STOPPED")
                        actions = [event["response"]["status"] for event in saved["events"]
                                   if event["kind"] == "EXTERNAL_{}_CONTROL".format(transport.upper())]
                        self.assertEqual(actions, ["REJECTED", "PAUSED", "RESUMED", "STOP_REQUESTED"])
                    finally:
                        if process.poll() is None:
                            process.terminate()
                            process.wait(timeout=10)

    def test_tcp_event_with_fragmented_request_and_actual_video(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, database, key_path, report = (root / name for name in ("video.mp4", "catalog.sqlite", "key", "report.json"))
            key = b"actual-test-key-32-bytes-minimum!!"
            key_path.write_bytes(key)
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "30", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R2", model_version="M1", scene_version="S1",
                                            trigger_kind="EVENT", trigger_value="起飞", loop=False, operator="试验员")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(3)
                process = subprocess.Popen(
                    (sys.executable, "-u", "-m", "video_injection.software_cli", "--db", str(database),
                     "--policy", policy, "--port", str(receiver.getsockname()[1]), "--report", str(report),
                     "--seconds", "2", "--trigger-bind", "127.0.0.1", "--trigger-port", "0",
                     "--trigger-key", str(key_path), "--trigger-client", "controller-1", "--trigger-transport", "tcp"),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.assertTrue(select.select([process.stdout], [], [], 15)[0])
                    ready = json.loads(process.stdout.readline())
                    self.assertEqual(ready["transport"], "tcp")
                    payload = {"version": 1, "client_id": "controller-1", "run_id": "R2", "request_id": "tcp-1",
                               "issued_at_ms": time.time_ns() // 1_000_000, "action": "EVENT", "event": "起飞"}
                    signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                    message = canonical_payload({"payload": payload, "hmac_sha256": signature})
                    wire = struct.pack("!I", len(message)) + message
                    with socket.create_connection(tuple(ready["address"]), timeout=3) as control:
                        control.sendall(wire[:2])
                        time.sleep(0.02)
                        control.sendall(wire[2:10])
                        control.sendall(wire[10:])
                        with control.makefile("rb") as stream:
                            size = struct.unpack("!I", stream.read(4))[0]
                            self.assertEqual(json.loads(stream.read(size))["status"], "TRIGGERED")
                    self.assertGreater(len(receiver.recv(2048)), 12)
                    _, error = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 0, error)
                    saved = json.loads(report.read_text(encoding="utf-8"))
                    self.assertTrue(saved["summary"]["triggered"])
                    event = next(item for item in saved["events"] if item["kind"] == "EXTERNAL_TCP_TRIGGER")
                    self.assertEqual(event["response"]["request_id"], "tcp-1")
                    self.assertEqual(json.loads(event["request_utf8"])["payload"]["event"], "起飞")
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=10)

    def test_udp_trigger_authentication_replay_and_actual_video(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, database = root / "video.mp4", root / "catalog.sqlite"
            key_path, report = root / "key", root / "report.json"
            key = b"actual-test-key-32-bytes-minimum!!"
            key_path.write_bytes(key)
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "30", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
                    socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(3)
                control.settimeout(3)
                process = subprocess.Popen(
                    (sys.executable, "-u", "-m", "video_injection.software_cli", "--db", str(database),
                     "--policy", policy, "--port", str(receiver.getsockname()[1]), "--report", str(report),
                     "--seconds", "2", "--trigger-bind", "127.0.0.1", "--trigger-port", "0",
                     "--trigger-key", str(key_path), "--trigger-client", "controller-1"),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.assertTrue(select.select([process.stdout], [], [], 15)[0])
                    ready = json.loads(process.stdout.readline())
                    self.assertEqual(ready["external_trigger"], "LISTENING")
                    address = tuple(ready["address"])
                    payload = {"version": 1, "client_id": "controller-1", "run_id": "R1", "request_id": "req-1",
                               "issued_at_ms": time.time_ns() // 1_000_000, "action": "TRIGGER", "event": None}
                    message = {"payload": payload, "hmac_sha256": "0" * 64}
                    control.sendto(canonical_payload(message), address)
                    self.assertEqual(json.loads(control.recv(8192))["status"], "REJECTED")
                    expired = {**payload, "request_id": "expired", "issued_at_ms": payload["issued_at_ms"] - 6000}
                    expired_message = {"payload": expired, "hmac_sha256": hmac.new(
                        key, canonical_payload(expired), hashlib.sha256).hexdigest()}
                    control.sendto(canonical_payload(expired_message), address)
                    self.assertEqual(json.loads(control.recv(8192))["error"], "触发请求不在有效期内")
                    message["hmac_sha256"] = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                    raw = canonical_payload(message)
                    control.sendto(raw, address)
                    self.assertEqual(json.loads(control.recv(8192))["status"], "TRIGGERED")
                    pause = {**payload, "request_id": "pause-disabled", "action": "PAUSE"}
                    pause_message = {"payload": pause, "hmac_sha256": hmac.new(
                        key, canonical_payload(pause), hashlib.sha256).hexdigest()}
                    control.sendto(canonical_payload(pause_message), address)
                    self.assertEqual(json.loads(control.recv(8192))["status"], "REJECTED")
                    control.sendto(raw, address)
                    self.assertEqual(json.loads(control.recv(8192))["error"], "重复请求")
                    self.assertGreater(len(receiver.recv(2048)), 12)
                    _, error = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 0, error)
                    saved = json.loads(report.read_text(encoding="utf-8"))
                    events = [item for item in saved["events"] if item["kind"] == "EXTERNAL_UDP_TRIGGER"]
                    self.assertEqual([item["response"]["status"] for item in events],
                                     ["REJECTED", "REJECTED", "TRIGGERED", "REJECTED"])
                    controls = [item for item in saved["events"] if item["kind"] == "EXTERNAL_UDP_CONTROL"]
                    self.assertEqual([item["response"]["status"] for item in controls], ["REJECTED"])
                    self.assertTrue(saved["summary"]["triggered"])
                    self.assertGreater(saved["summary"]["frames_sent"], 0)
                    self.assertEqual(saved["transmission_scope"], "LOCAL_UDP_ONLY")
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
