"""真实编码与 UDP 回环验证实时源软件链路，不代表目标端验收。"""

import json
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from video_injection.compare_probe_cli import compare
from video_injection.live_source import LiveFrame
from video_injection.live_odometry import OdometryCache, OdometryObservation
from video_injection.live_software_run import SoftwareLiveVideoRun
from video_injection.rtp_probe import reassemble_h264
from video_injection.sei import extract_metadata


class LiveSoftwareRunTests(unittest.TestCase):
    def test_new_epoch_allows_source_frame_index_to_restart(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(('127.0.0.1', 0))
            receiver.settimeout(5)
            with SoftwareLiveVideoRun(receiver.getsockname(), source_id='camera', run_id='EPOCH') as run:
                for epoch, index, stamp in ((1, 8, 1_000_000_000), (2, 0, 0)):
                    run.observe_clock(epoch=epoch, sim_time_ns=stamp, state='RUNNING')
                    sent = run.offer(LiveFrame(epoch, index, stamp, self.pixels))
                    packets = []
                    while not packets or not packets[-1][1] & 0x80:
                        packets.append(receiver.recv(2048))
                    metadata = extract_metadata(reassemble_h264(packets))[0]['metadata']
                    self.assertEqual((metadata['epoch'], metadata['frame_index'], metadata['frame_sim_time_ns']),
                                     (epoch, index, stamp))
                    self.assertEqual(sent.rtp_timestamp, (stamp * 90000 // 1_000_000_000) & 0xffffffff)

    def test_nondefault_live_annotation_is_rejected_before_send(self):
        width, height = 640, 480
        pixels = bytes(width * height * 3 // 2)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(('127.0.0.1', 0))
            receiver.settimeout(0.2)
            with SoftwareLiveVideoRun(receiver.getsockname(), source_id='camera', run_id='R',
                                      width=width, height=height) as run:
                run.observe_clock(epoch=0, sim_time_ns=0, state='RUNNING')
                with self.assertRaisesRegex(ValueError, '非默认尺寸尚不支持实时标注'):
                    run.offer(LiveFrame(0, 0, 0, pixels, annotations={'items': []}))
                with self.assertRaises(socket.timeout):
                    receiver.recv(2048)
    @classmethod
    def setUpClass(cls):
        cls.pixels = subprocess.run(
            ("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
             "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout

    def test_ros_entry_rejects_incomplete_backup_before_loading_ros(self):
        result = subprocess.run((sys.executable, "-m", "video_injection.ros2_live_cli", "--image-topic", "/camera",
                                 "--state-topic", "/state", "--source-id", "camera", "--run-id", "R1",
                                 "--port", "5004", "--report", "/tmp/unused-video-report.json",
                                 "--backup-destination", "192.0.2.2"), capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("主备联调须完整指定", result.stderr)

    def test_provider_annotations_are_written_to_actual_sei(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            annotation = {"source": "trusted:provider", "rgb_sha256": "a" * 64,
                          "items": [{"label": "测试", "bounding_box": {"x": 10, "y": 20, "width": 30, "height": 40}}]}
            with SoftwareLiveVideoRun(receiver.getsockname(), source_id="camera", run_id="R") as run:
                run.observe_clock(epoch=0, sim_time_ns=0, state="RUNNING")
                sent = run.offer(LiveFrame(0, 0, 0, self.pixels, annotations=annotation))
                metadata = extract_metadata(reassemble_h264(sent.packets))[0]["metadata"]
                self.assertEqual(metadata["annotation_status"], "PROVIDER_SUPPLIED_NOT_VERIFIED")
                self.assertEqual(metadata["annotations"], annotation["items"])
                self.assertEqual(metadata["annotation_frame_rgb_sha256"], annotation["rgb_sha256"])

    def test_configured_fps_drives_real_encoded_frames_and_report(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            with SoftwareLiveVideoRun(receiver.getsockname(), source_id="camera", run_id="R1", fps=25) as run:
                run.observe_clock(epoch=1, sim_time_ns=0, state="RUNNING")
                first = run.offer(LiveFrame(1, 0, 0, self.pixels))
                run.observe_clock(epoch=1, sim_time_ns=40_000_000, state="RUNNING")
                second = run.offer(LiveFrame(1, 1, 40_000_000, self.pixels))
                metadata = extract_metadata(reassemble_h264(second.packets))[0]["metadata"]
                self.assertEqual((first.decision.slot, second.decision.slot, second.rtp_timestamp), (0, 1, 3600))
                self.assertEqual(metadata["target_fps"], 25)
                run.observe_clock(epoch=1, sim_time_ns=40_000_000, state="STOPPED")
                report = run.export_report(Path(directory) / "report.json")
            self.assertEqual(report["target_fps"], 25)
            summary = report["delivery_summary"]
            self.assertEqual(summary["sent_frames"], 2)
            self.assertGreater(summary["sender_elapsed_ns"], 0)
            self.assertGreater(summary["sender_observed_fps"], 0)
            self.assertEqual(summary["skipped_nominal_slots"], 0)
            self.assertEqual(summary["source_selection_drops"], 0)
            self.assertEqual(summary["scope"], "SENDER_DIAGNOSTIC_NOT_ACCEPTANCE")
        with self.assertRaises(ValueError):
            SoftwareLiveVideoRun(("127.0.0.1", 5004), source_id="camera", run_id="R1", fps=0)

    def test_diagnostic_report_counts_skipped_slots_and_source_drops(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            with SoftwareLiveVideoRun(receiver.getsockname(), source_id="camera", run_id="R", fps=25,
                                      clock_source="GAZEBO_SIM_TIME_NOT_MODEL", diagnostic_frame_gaps=True) as run:
                for index, stamp in enumerate((0, 160_000_000, 161_000_000)):
                    run.observe_clock(epoch=0, sim_time_ns=stamp, state="RUNNING")
                    run.offer(LiveFrame(0, index, stamp, self.pixels))
                run.observe_clock(epoch=0, sim_time_ns=161_000_000, state="STOPPED")
                report = run.export_report(Path(directory) / "report.json")
            self.assertEqual(report["delivery_summary"]["sent_frames"], 2)
            self.assertEqual(report["delivery_summary"]["skipped_nominal_slots"], 3)
            self.assertEqual(report["delivery_summary"]["source_selection_drops"], 1)

    def test_live_redundant_output_preserves_rtp_and_simulation_time(self):
        interfaces = json.loads(subprocess.run(("ip", "-j", "-4", "addr", "show"), check=True,
                                               capture_output=True, text=True).stdout)
        candidates = [(interface["ifname"], address["local"]) for interface in interfaces
                      if interface["ifname"] != "lo" and "UP" in interface["flags"]
                      for address in interface.get("addr_info", []) if address.get("scope") == "global"]
        if not candidates:
            self.skipTest("没有可用的非回环 IPv4")
        interface, local_ip = candidates[0]
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as primary, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as backup:
            primary.bind((local_ip, 0))
            backup.bind((local_ip, 0))
            primary.settimeout(5)
            backup.settimeout(5)
            def receive(receiver):
                packets = []
                while not packets or not packets[-1][1] & 0x80:
                    packets.append(receiver.recv(2048))
                return packets
            carriers = {"lo": True, interface: True}
            def link(name):
                return {"name": name, "linux_link_type": 1, "carrier": carriers[name]}
            with patch("video_injection.rtp.observe_interface", side_effect=link):
                with SoftwareLiveVideoRun(primary.getsockname(), source_id="camera", run_id="R1",
                                          network_source=local_ip, output_interface="lo",
                                          backup_destination=backup.getsockname(), backup_source=local_ip,
                                          backup_interface=interface) as run:
                    run.observe_clock(epoch=1, sim_time_ns=1_000_000_000, state="RUNNING")
                    run.offer(LiveFrame(1, 0, 1_000_000_000, self.pixels))
                    first = receive(primary)
                    carriers["lo"] = False
                    run.observe_clock(epoch=1, sim_time_ns=1_033_333_333, state="RUNNING")
                    run.offer(LiveFrame(1, 1, 1_033_333_333, self.pixels))
                    second = receive(backup)
                    self.assertEqual(struct.unpack_from("!I", first[0], 8), struct.unpack_from("!I", second[0], 8))
                    self.assertEqual((struct.unpack_from("!H", first[-1], 2)[0] + 1) & 0xffff,
                                     struct.unpack_from("!H", second[0], 2)[0])
                    metadata = extract_metadata(reassemble_h264(second))[0]["metadata"]
                    self.assertEqual((metadata["epoch"], metadata["frame_sim_time_ns"]), (1, 1_033_333_333))
                    carriers[interface] = False
                    run.observe_clock(epoch=1, sim_time_ns=1_066_666_667, state="RUNNING")
                    with self.assertRaises(OSError):
                        run.offer(LiveFrame(1, 2, 1_066_666_667, self.pixels))
                    report = run.export_report(Path(directory) / "report.json")
                    self.assertEqual(report["state"], "FAULT")
                    sent = [event for event in report["events"] if event["kind"] == "NETWORK_UDP_SENT"]
                    self.assertEqual([event["network_channel"] for event in sent], ["primary", "backup"])
                    self.assertEqual(sum(event["kind"] == "NETWORK_LINK_SWITCHED" for event in report["events"]), 1)
                    self.assertEqual(report["hardware_sync"], "NOT_VERIFIED")

    def test_explicit_network_stream_has_sei_and_network_report(self):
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
            receiving = root / "receiver.json"
            process = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.receiver_probe_cli", "--bind", local_ip,
                 "--port", "0", "--seconds", "2", "--report", str(receiving), "--decode-first", "--inspect-sei"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                port = json.loads(process.stdout.readline())["port"]
                with self.assertRaises(ValueError):
                    SoftwareLiveVideoRun((local_ip, port), source_id="camera", run_id="R1")
                with SoftwareLiveVideoRun((local_ip, port), source_id="camera", run_id="R1",
                                          network_source=local_ip, output_interface=interface) as run:
                    run.observe_clock(epoch=1, sim_time_ns=1_000_000_000, state="RUNNING")
                    run.offer(LiveFrame(1, 0, 1_000_000_000, self.pixels))
                    run.observe_clock(epoch=1, sim_time_ns=1_000_000_000, state="STOPPED")
                    report = run.export_report(root / "sender.json")
                _, error = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, error)
                observed = json.loads(receiving.read_text(encoding="utf-8"))
                result = compare(report, observed)
                self.assertEqual(result["counts"], {"PACKET_BOUNDARIES_MATCH": 1})
                self.assertEqual(result["frames"][0]["probe_sei"], "MATCH")
                self.assertEqual(observed["decode"]["status"], "PROBE_DECODED")
                self.assertEqual(report["transmission_scope"], "NETWORK_UDP_UNQUALIFIED")
                self.assertEqual(report["network_source"], local_ip)
                self.assertEqual(report["output_interface"], interface)
                self.assertEqual(report["target_consumption"], "NOT_VERIFIED")
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)

    def test_real_stream_matches_probe_and_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receiving = root / "receiver.json"
            process = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.receiver_probe_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--seconds", "5", "--report", str(receiving), "--decode-first", "--inspect-sei"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                port = json.loads(process.stdout.readline())["port"]
                cache = OdometryCache(max_age_ns=1_000_000)
                cache.add(OdometryObservation(7, 7_999_500_000, "/vehicle/odom", "world", "body",
                                              (1.0, 2.0, 3.0), (0.0, 0.0, 0.0, 1.0),
                                              (4.0, 5.0, 6.0), (0.1, 0.2, 0.3)))
                with SoftwareLiveVideoRun(("127.0.0.1", port), source_id="camera-1", run_id="R1") as run:
                    run.observe_clock(epoch=7, sim_time_ns=8_000_000_000, state="RUNNING")
                    first = run.offer(LiveFrame(7, 0, 8_000_000_000, self.pixels,
                                                cache.match(7, 8_000_000_000), "MATCHED"))
                    run.observe_clock(epoch=7, sim_time_ns=8_000_000_000, state="PAUSED")
                    self.assertIsNone(run.offer(LiveFrame(7, 1, 8_000_000_000, self.pixels)))
                    run.observe_clock(epoch=7, sim_time_ns=8_000_000_000, state="RUNNING")
                    run.observe_clock(epoch=7, sim_time_ns=8_033_333_333, state="RUNNING")
                    second = run.offer(LiveFrame(7, 1, 8_033_333_333, self.pixels))
                    run.observe_clock(epoch=7, sim_time_ns=8_033_333_333, state="STOPPED")
                    report = run.export_report(root / "sender.json")
                self.assertEqual((first.rtp_timestamp, second.rtp_timestamp), (720000, 723000))
                _, error = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, error)
                observed = json.loads(receiving.read_text(encoding="utf-8"))
                result = compare(report, observed)
                self.assertEqual(result["counts"], {"PACKET_BOUNDARIES_MATCH": 2})
                self.assertTrue(all(frame["rtp_content"] == "MATCH" and frame["probe_sei"] == "MATCH"
                                    for frame in result["frames"]))
                self.assertEqual(observed["decode"]["status"], "PROBE_DECODED")
                metadata = observed["frames"][0]["sei"]["items"][0]["metadata"]
                self.assertEqual((metadata["source_id"], metadata["epoch"], metadata["frame_sim_time_ns"]),
                                 ("camera-1", 7, 8_000_000_000))
                self.assertIsNone(metadata["resource_sha256"])
                self.assertEqual(metadata["annotation_status"], "NOT_SUPPLIED")
                self.assertEqual(metadata["odometry_status"], "MATCHED")
                self.assertEqual(metadata["odometry"]["age_ns"], 500_000)
                self.assertEqual(metadata["odometry"]["pose_frame"], "world")
                self.assertEqual(metadata["odometry"]["twist_frame"], "body")
                self.assertEqual(metadata["odometry"]["position"], [1.0, 2.0, 3.0])
                self.assertFalse(metadata["odometry"]["synchronization_qualified"])
                self.assertEqual(result["target_consumption"], "NOT_VERIFIED")
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)

    def test_frame_time_regression_fault_closes_encoder(self):
        with SoftwareLiveVideoRun(("127.0.0.1", 12345), source_id="camera", run_id="R") as run:
            run.observe_clock(epoch=1, sim_time_ns=100_000_000, state="RUNNING")
            run.offer(LiveFrame(1, 0, 100_000_000, self.pixels))
            with self.assertRaises(ValueError):
                run.offer(LiveFrame(1, 1, 99_000_000, self.pixels))
            self.assertEqual(run.state, "FAULT")
            self.assertEqual(run.events[-1]["kind"], "FAULT")
            self.assertIsNotNone(run._encoder._process.poll())


if __name__ == "__main__":
    unittest.main()
