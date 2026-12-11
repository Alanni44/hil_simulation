"""以实际编码和 UDP 验证实时源工作线程，不代表 ROS 或实体联调。"""

import hashlib
import hmac
import json
import socket
import subprocess
import threading
import time
import unittest

from video_injection.live_software_run import SoftwareLiveVideoRun
from video_injection.live_worker import LiveVideoWorker
from video_injection.external_trigger import ExternalTriggerServer, canonical_payload


class LiveWorkerTests(unittest.TestCase):
    def test_epoch_reset_discards_old_conversion_and_sends_new_frame(self):
        pixels = subprocess.run(
            ("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:size=1280x720:rate=30",
             "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
            capture_output=True, check=True, timeout=30).stdout
        entered, release = threading.Event(), threading.Event()
        def convert(image):
            if image == "old":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("测试转换等待超时")
            return pixels
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(3)
            run = SoftwareLiveVideoRun(receiver.getsockname(), source_id="camera", run_id="R1")
            worker = LiveVideoWorker(run, convert)
            try:
                worker.clock(1, 100_000_000, "RUNNING")
                self.assertTrue(worker.frame(1, 8, 100_000_000, "old"))
                self.assertTrue(entered.wait(5))
                worker.invalidate_clock()
                worker.clock(2, 0, "RUNNING")
                release.set()
                deadline = time.monotonic() + 5
                while run.selector.epoch != 2 and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertEqual(run.selector.epoch, 2)
                self.assertTrue(worker.frame(2, 0, 0, "new"))
                self.assertGreater(len(receiver.recv(2048)), 12)
            finally:
                release.set()
                worker.close()
            self.assertIsNone(worker.failure)
            sent = [event for event in run.events if event["kind"] == "LOCAL_UDP_SENT"]
            self.assertEqual([(event["epoch"], event["frame_index"]) for event in sent], [(2, 0)])
            self.assertEqual(worker.discarded_frames, 1)
            self.assertTrue(any(event["kind"] == "CLOCK_EPOCH_RESET" for event in run.events))

    def test_external_event_gates_real_stream_and_rejects_pause(self):
        pixels = subprocess.run(
            ("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:size=1280x720:rate=30",
             "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
            capture_output=True, check=True, timeout=30).stdout
        key = b"actual-test-key-32-bytes-minimum!!"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control, \
                ExternalTriggerServer(("127.0.0.1", 0), key=key, client_id="controller", run_id="R1") as server:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(3)
            control.settimeout(3)
            run = SoftwareLiveVideoRun(receiver.getsockname(), source_id="camera", run_id="R1")
            worker = LiveVideoWorker(run, lambda image: image, trigger_server=server,
                                     trigger_kind="EVENT", trigger_value="起飞")
            def send(request_id):
                payload = {"version": 1, "client_id": "controller", "run_id": "R1", "request_id": request_id,
                           "issued_at_ms": time.time_ns() // 1_000_000, "action": "EVENT", "event": "起飞"}
                signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                control.sendto(canonical_payload({"payload": payload, "hmac_sha256": signature}), server.address)
            try:
                worker.clock(1, 0, "RUNNING")
                self.assertFalse(worker.frame(1, 0, 0, pixels))
                worker.clock(1, 0, "PAUSED")
                deadline = time.monotonic() + 3
                while run.state != "PAUSED" and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertEqual(run.state, "PAUSED")
                send("paused")
                worker.clock(1, 0, "PAUSED")
                self.assertEqual(json.loads(control.recv(8192))["status"], "REJECTED")
                send("running")
                worker.clock(1, 0, "RUNNING")
                self.assertEqual(json.loads(control.recv(8192))["status"], "TRIGGERED")
                self.assertTrue(worker.frame(1, 1, 0, pixels))
                self.assertGreater(len(receiver.recv(2048)), 12)
            finally:
                worker.close()
            self.assertIsNone(worker.failure)
            self.assertEqual(worker.gated_frames, 1)
            triggered = next(event for event in run.events if event["kind"] == "LIVE_TRIGGERED")
            self.assertEqual(triggered["model_sim_time_ns"], 0)
            self.assertEqual(triggered["trigger_value"], "起飞")
            self.assertTrue(any(event["kind"] == "LOCAL_UDP_SENT" for event in run.events))

    def test_pause_during_conversion_discards_frame_then_resumes(self):
        pixels = subprocess.run(
            ("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:size=1280x720:rate=30",
             "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
            capture_output=True, check=True, timeout=30).stdout
        entered, release = threading.Event(), threading.Event()
        def convert(image):
            if image == "held":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("测试转换等待超时")
            return pixels

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(3)
            run = SoftwareLiveVideoRun(receiver.getsockname(), source_id="camera", run_id="R1")
            worker = LiveVideoWorker(run, convert)
            try:
                worker.clock(1, 0, "RUNNING")
                self.assertTrue(worker.frame(1, 0, 0, "held"))
                self.assertTrue(entered.wait(5))
                worker.clock(1, 0, "PAUSED")
                self.assertFalse(worker.frame(1, 1, 0, "paused"))
                worker.clock(1, 0, "RUNNING")
                release.set()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    states = [event.get("state") for event in run.events if event["kind"] == "CLOCK_STATE"]
                    if states == ["RUNNING", "PAUSED", "RUNNING"]:
                        break
                    time.sleep(0.005)
                self.assertEqual(states, ["RUNNING", "PAUSED", "RUNNING"])
                self.assertEqual(worker.discarded_frames, 1)
                self.assertTrue(worker.frame(1, 2, 0, "normal"))
                self.assertGreater(len(receiver.recv(2048)), 12)
            finally:
                release.set()
                worker.close()
            self.assertIsNone(worker.failure)
            self.assertEqual([event["frame_index"] for event in run.events if event["kind"] == "LOCAL_UDP_SENT"], [2])
            self.assertEqual(run.events[-1]["kind"], "LIVE_WORKER_SUMMARY")


if __name__ == "__main__":
    unittest.main()
