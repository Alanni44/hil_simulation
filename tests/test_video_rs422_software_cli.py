"""双伪终端、真实子进程和 UDP 回环联调；不作为实体验收。"""

import hashlib
import hmac
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import termios
import time
import tty
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.external_trigger import canonical_payload
from video_injection.rs422_draft import SyncFrame, encode_frame


class Rs422SoftwareCliTests(unittest.TestCase):
    def test_explicit_network_output_with_local_interface_address(self):
        interfaces = json.loads(subprocess.run(("ip", "-j", "-4", "addr", "show"), check=True,
                                               capture_output=True, text=True).stdout)
        candidates = [(interface["ifname"], address["local"]) for interface in interfaces
                      if interface["ifname"] != "lo" and "UP" in interface["flags"]
                      for address in interface.get("addr_info", []) if address.get("scope") == "global"]
        if not candidates:
            self.skipTest("没有可用的本机非回环 IPv4")
        interface, local_ip = candidates[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, database, report = root / "source.mp4", root / "catalog.sqlite", root / "report.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(source, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            ports = [os.openpty(), os.openpty()]
            process = None
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind((local_ip, 0))
                    receiver.settimeout(5)
                    command = [sys.executable, "-u", "-m", "video_injection.rs422_software_cli",
                               "--db", str(database), "--policy", policy,
                               "--primary", os.ttyname(ports[0][1]), "--secondary", os.ttyname(ports[1][1]),
                               "--baud", "115200", "--timeout-ms", "1500", "--initial-timeout-ms", "1500",
                               "--seconds", "1", "--port", str(receiver.getsockname()[1]), "--report", str(report),
                               "--manual", "--network-destination", local_ip, "--network-source", local_ip,
                               "--output-interface", interface]
                    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    self.assertTrue(select.select([process.stdout], [], [], 15)[0])
                    self.assertEqual(json.loads(process.stdout.readline())["status"], "WAITING_DRAFT_SYNC")
                    os.write(ports[0][0], encode_frame(SyncFrame(7, 1000, 1_000_000_000, "RUNNING")))
                    while not (receiver.recv(2048)[1] & 0x80):
                        pass
                    _, error = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 0, error)
                    saved = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual(saved["network_source"], local_ip)
                    self.assertEqual(saved["output_interface"], interface)
                    self.assertEqual(saved["transmission_scope"], "NETWORK_UDP_UNQUALIFIED")
                    self.assertEqual(saved["hardware_sync"], "NOT_VERIFIED")
                    self.assertEqual(saved["summary"]["frames_sent"], 1)
                    self.assertIn("NETWORK_UDP_SENT", [event["kind"] for event in saved["events"]])
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=10)
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)

    def test_external_trigger_follows_fresh_pty_sync_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, database, report, key_path = (root / name for name in ("source.mp4", "catalog.sqlite", "run.json", "key"))
            key = b"actual-test-key-32-bytes-minimum!!"
            key_path.write_bytes(key)
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(source, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="EVENT", trigger_value="起飞", loop=False, operator="试验员")
            ports = [os.openpty(), os.openpty()]
            process = None
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as video_receiver, \
                        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
                    video_receiver.bind(("127.0.0.1", 0))
                    video_receiver.settimeout(5)
                    control.settimeout(5)
                    process = subprocess.Popen(
                        (sys.executable, "-u", "-m", "video_injection.rs422_software_cli", "--db", str(database),
                         "--policy", policy, "--primary", os.ttyname(ports[0][1]), "--secondary", os.ttyname(ports[1][1]),
                         "--baud", "115200", "--timeout-ms", "2000", "--initial-timeout-ms", "2000", "--seconds", "5",
                         "--port", str(video_receiver.getsockname()[1]), "--report", str(report), "--trigger-bind", "127.0.0.1",
                         "--trigger-port", "0", "--trigger-key", str(key_path), "--trigger-client", "controller-1"),
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    self.assertTrue(select.select([process.stdout], [], [], 15)[0])
                    ready = json.loads(process.stdout.readline())
                    address = tuple(ready["external_trigger"]["address"])
                    def request(request_id, state, step):
                        payload = {"version": 1, "client_id": "controller-1", "run_id": "R1", "request_id": request_id,
                                   "issued_at_ms": time.time_ns() // 1_000_000, "action": "EVENT", "event": "起飞"}
                        signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                        control.sendto(canonical_payload({"payload": payload, "hmac_sha256": signature}), address)
                        os.write(ports[0][0], encode_frame(SyncFrame(7, step, step * 1_000_000, state)))
                        return json.loads(control.recv(8192))
                    self.assertEqual(request("paused", "PAUSED", 1000)["status"], "REJECTED")
                    self.assertEqual(request("running", "RUNNING", 1000)["status"], "TRIGGERED")
                    while not (video_receiver.recv(2048)[1] & 0x80):
                        pass
                    time.sleep(0.1)
                    for step in (1033, 1067):
                        os.write(ports[0][0], encode_frame(SyncFrame(7, step, step * 1_000_000, "RUNNING")))
                        time.sleep(0.1)
                    _, error = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 0, error)
                    saved = json.loads(report.read_text(encoding="utf-8"))
                    trigger = next(event for event in saved["events"] if event["kind"] == "EXTERNAL_UDP_TRIGGER"
                                   and event["response"]["status"] == "TRIGGERED")
                    self.assertEqual(trigger["model_step"], 1000)
                    self.assertEqual(saved["model_time_source"], "RS422_DRAFT_UNQUALIFIED")
                    self.assertEqual(saved["hardware_sync"], "NOT_VERIFIED")
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=10)
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)

    def test_initial_timeout_saves_fault_and_restores_both_ports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, database, report = root / "source.mp4", root / "catalog.sqlite", root / "report.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=30", "-frames:v", "4", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(source, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            ports = [os.openpty(), os.openpty()]
            try:
                original = [termios.tcgetattr(slave) for _, slave in ports]
                command = [sys.executable, "-m", "video_injection.rs422_software_cli",
                           "--db", str(database), "--policy", policy,
                           "--primary", os.ttyname(ports[0][1]), "--secondary", os.ttyname(ports[1][1]),
                           "--baud", "115200", "--timeout-ms", "500", "--initial-timeout-ms", "100",
                           "--seconds", "2", "--port", "50001", "--report", str(report), "--manual"]
                impossible = subprocess.run(command + ["--frame-period-us", "1000"], capture_output=True,
                                            text=True, timeout=15)
                self.assertNotEqual(impossible.returncode, 0)
                self.assertIn("理想串行时间超过声明周期", impossible.stderr)
                self.assertFalse(report.exists())
                self.assertEqual([termios.tcgetattr(slave) for _, slave in ports], original)
                command.extend(["--frame-period-us", "3000"])
                result = subprocess.run(command, capture_output=True, text=True, timeout=15)
                self.assertNotEqual(result.returncode, 0)
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(saved["state"], "FAULT")
                self.assertIn("CLOCK_UNSYNC", [event["kind"] for event in saved["events"]])
                config = next(event for event in saved["events"] if event["kind"] == "DRAFT_SERIAL_CONFIG")
                self.assertEqual(config["serial_mode"], "ASYNC_8N1")
                self.assertEqual(config["synchronous_rs422_adapter"], "NOT_IMPLEMENTED")
                self.assertEqual(config["wire_budget"]["ideal_capacity"], "NECESSARY_CONDITION_MET")
                self.assertEqual(config["wire_budget"]["declared_period_us"], 3000)
                self.assertFalse(config["synchronization_qualified"])
                self.assertEqual([termios.tcgetattr(slave) for _, slave in ports], original)
            finally:
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)

    def test_two_pty_links_drive_and_fail_over_real_software_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, database, report = root / "source.mp4", root / "catalog.sqlite", root / "report.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=30", "-frames:v", "4", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(source, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            ports = [list(os.openpty()), list(os.openpty())]
            process = None
            try:
                for _, slave in ports:
                    tty.setraw(slave)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(5)
                    command = [sys.executable, "-u", "-m", "video_injection.rs422_software_cli",
                               "--db", str(database), "--policy", policy,
                               "--primary", os.ttyname(ports[0][1]), "--secondary", os.ttyname(ports[1][1]),
                               "--baud", "115200", "--timeout-ms", "2000", "--initial-timeout-ms", "2000",
                               "--seconds", "10", "--port", str(receiver.getsockname()[1]),
                               "--report", str(report), "--manual", "--max-late-steps", "1"]
                    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    self.assertTrue(select.select([process.stdout], [], [], 15)[0], "联调进程没有就绪消息")
                    self.assertEqual(json.loads(process.stdout.readline())["status"], "WAITING_DRAFT_SYNC")

                    def frame(epoch, step):
                        return encode_frame(SyncFrame(epoch, step, step * 1_000_000, "RUNNING"))

                    def receive_frame():
                        while not (receiver.recv(2048)[1] & 0x80):
                            pass

                    os.write(ports[0][0], frame(7, 1000))
                    receive_frame()
                    os.write(ports[1][0], frame(7, 1000))
                    time.sleep(0.15)
                    os.close(ports[0][0])
                    ports[0][0] = None
                    time.sleep(0.15)
                    os.write(ports[1][0], frame(7, 1034))
                    receive_frame()
                    os.close(ports[1][0])
                    ports[1][0] = None
                    _, stderr = process.communicate(timeout=15)
                    self.assertNotEqual(process.returncode, 0, stderr)
                    saved = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual(saved["state"], "FAULT")
                    self.assertEqual(saved["model_time_source"], "RS422_DRAFT_UNQUALIFIED")
                    self.assertEqual(saved["hardware_sync"], "NOT_VERIFIED")
                    kinds = [event["kind"] for event in saved["events"]]
                    self.assertIn("DRAFT_LINK_SWITCHED", kinds)
                    self.assertIn("CLOCK_UNSYNC", kinds)
                    self.assertEqual(saved["summary"]["frames_sent"], 2)
                    sent = [event for event in saved["events"] if event["kind"] == "LOCAL_UDP_SENT"]
                    self.assertEqual((sent[-1]["due_step"], sent[-1]["model_step"]), (1033, 1034))
                    self.assertEqual(saved["max_late_steps"], 1)
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                for master, slave in ports:
                    if master is not None:
                        os.close(master)
                    os.close(slave)


if __name__ == "__main__":
    unittest.main()
