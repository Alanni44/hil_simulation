"""以真实编码发送和 UDP 回环验证被动接收探针。"""

import json
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.compare_probe_cli import compare
from video_injection.rtp import H264RtpPacketizer, RtpUdpSender
from video_injection.sei import insert_metadata


class ReceiverProbeCliTests(unittest.TestCase):
    def test_continuous_software_report_correlates_real_received_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, database = root / "source.mp4", root / "catalog.sqlite"
            receiving, sending = root / "receive.json", root / "run.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(source, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            process = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli", "--bind",
                                        "127.0.0.1", "--port", "0", "--seconds", "3", "--report", str(receiving),
                                        "--decode-first", "--inspect-sei"), stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                port = json.loads(process.stdout.readline())["port"]
                result = subprocess.run((sys.executable, "-m", "video_injection.software_cli", "--db", str(database),
                                         "--policy", policy, "--port", str(port), "--report", str(sending),
                                         "--seconds", "0.2", "--manual"), capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                _, error = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, error)
                sent = json.loads(sending.read_text(encoding="utf-8"))
                observed = json.loads(receiving.read_text(encoding="utf-8"))
                evidence = compare(sent, observed)
                self.assertGreater(evidence["counts"].get("PACKET_BOUNDARIES_MATCH", 0), 0)
                self.assertEqual(evidence["resource_sha256"], asset)
                self.assertTrue(any("probe_decoded_pixels_sha256" in frame for frame in evidence["frames"]))
                self.assertEqual(observed["sei"]["status"], "FOUND")
                self.assertEqual(observed["sei_frame_inspection"], "ALL_OBSERVED_FRAMES")
                self.assertEqual(observed["sei"]["items"][0]["metadata"]["resource_sha256"], asset)
                self.assertEqual(sum(frame["probe_sei"] == "MATCH" for frame in evidence["frames"]), len(evidence["frames"]))
                for frame in observed["frames"]:
                    self.assertEqual(frame["sei"]["status"], "FOUND")
                    self.assertEqual(frame["sei"]["items"][0]["metadata"]["model_step"] * 90 & 0xffffffff,
                                     frame["rtp_timestamp"])
                self.assertEqual(evidence["target_consumption"], "NOT_VERIFIED")
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)

    def test_incomplete_first_frame_is_not_decoded(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "incomplete.json"
            process = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli", "--bind",
                                        "127.0.0.1", "--port", "0", "--seconds", "0.4", "--report", str(report),
                                        "--decode-first", "--inspect-sei"), stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                port = json.loads(process.stdout.readline())["port"]
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                    sender.sendto(struct.pack("!BBHII", 0x80, 96, 1, 90000, 123) + b"\x65test",
                                  ("127.0.0.1", port))
                _, error = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, error)
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(saved["decode"]["status"], "SKIPPED_INCOMPLETE_OR_ABSENT")
                self.assertEqual(saved["sei"]["status"], "SKIPPED_INCOMPLETE_OR_ABSENT")
                self.assertEqual(saved["frames"][0]["sei"]["status"], "SKIPPED_INCOMPLETE")
                self.assertFalse(saved["frames"][0]["marker_received"])
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)

    def test_real_single_frame_is_observed_without_claiming_consumption(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, database = root / "source.mp4", root / "catalog.sqlite"
            receiving, sending = root / "receive.json", root / "send.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(source, operator="试验员")
                annotation = catalog.add_annotation(asset, 1, label="目标", phase="巡航",
                                                    details={"target_id": "T1"}, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            command = (sys.executable, "-u", "-m", "video_injection.receiver_probe_cli", "--bind", "127.0.0.1",
                       "--port", "0", "--seconds", "3", "--report", str(receiving), "--decode-first")
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                ready = json.loads(process.stdout.readline())
                self.assertEqual(ready["status"], "LISTENING")
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as unrelated:
                    unrelated.sendto(b"invalid", ("127.0.0.1", ready["port"]))
                result = subprocess.run((sys.executable, "-m", "video_injection.single_frame_cli", "--db", str(database),
                                         "--policy", policy, "--frame", "1", "--model-step", "1000", "--port",
                                         str(ready["port"]), "--report", str(sending)),
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                _, error = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, error)
                observed = json.loads(receiving.read_text(encoding="utf-8"))
                sent = json.loads(sending.read_text(encoding="utf-8"))
                self.assertEqual(observed["invalid_packets"], 1)
                self.assertEqual(observed["source"]["ssrc"], sent["rtp_ssrc"])
                self.assertEqual(observed["frames"][0]["rtp_timestamp"], sent["rtp_timestamp"])
                self.assertEqual(observed["packets"], sent["packets_sent"])
                self.assertTrue(observed["frames"][0]["marker_received"])
                self.assertEqual(observed["decode"]["status"], "PROBE_DECODED")
                self.assertLessEqual(observed["local_monotonic_end_ns"],
                                     observed["decode"]["local_monotonic_start_ns"])
                self.assertLess(observed["decode"]["local_monotonic_start_ns"],
                                observed["decode"]["local_monotonic_end_ns"])
                self.assertEqual(observed["decode"]["rtp_timestamp"], sent["rtp_timestamp"])
                self.assertEqual(len(observed["decode"]["decoded_pixels_sha256"]), 64)
                self.assertEqual(observed["decode"]["packet_boundaries"], "NOT_VERIFIED_WITHOUT_SENDER_RECORD")
                self.assertEqual(observed["sei"]["status"], "FOUND")
                self.assertEqual(observed["sei"]["items"][0]["json_sha256"], sent["sei_json_sha256"])
                self.assertEqual(observed["sei"]["items"][0]["metadata"]["annotations"][0]["annotation_id"], annotation)
                self.assertEqual(observed["target_consumption"], "NOT_VERIFIED")
                self.assertEqual(observed["frame_boundary_completeness"], "NOT_VERIFIED_WITHOUT_SENDER_RECORD")
                comparison = root / "comparison.json"
                compare_command = (sys.executable, "-m", "video_injection.compare_probe_cli", "--sender", str(sending),
                                   "--receiver", str(receiving), "--output", str(comparison))
                compared = subprocess.run(compare_command, capture_output=True, text=True, timeout=10)
                self.assertEqual(compared.returncode, 0, compared.stderr)
                evidence = json.loads(comparison.read_text(encoding="utf-8"))
                self.assertEqual(evidence["counts"], {"PACKET_BOUNDARIES_MATCH": 1})
                self.assertEqual(evidence["frames"][0]["rtp_content"], "MATCH")
                self.assertEqual(evidence["frames"][0]["probe_sei"], "MATCH")
                self.assertEqual(evidence["resource_sha256"], asset)
                self.assertEqual(evidence["policy"]["policy_id"], policy)
                self.assertEqual(evidence["frames"][0]["source_pixels_sha256"], sent["pixels_sha256"])
                self.assertEqual(evidence["frames"][0]["probe_decoded_pixels_sha256"],
                                 observed["decode"]["decoded_pixels_sha256"])
                self.assertEqual(evidence["target_consumption"], "NOT_VERIFIED")
                damaged = {**observed, "frames": [{**observed["frames"][0], "marker_received": False}]}
                self.assertEqual(compare(sent, damaged)["frames"][0]["status"], "PACKET_BOUNDARIES_DIFFER")
                self.assertEqual(compare(sent, damaged)["frames"][0]["probe_sei"], "NOT_VERIFIED")
                self.assertNotIn("probe_decoded_pixels_sha256", compare(sent, damaged)["frames"][0])
                altered = {**observed, "frames": [{**observed["frames"][0], "rtp_datagrams_sha256": "0" * 64}]}
                self.assertEqual(compare(sent, altered)["frames"][0]["rtp_content"], "DIFFERENT")
                self.assertEqual(compare(sent, altered)["frames"][0]["probe_sei"], "NOT_VERIFIED")
                self.assertNotIn("probe_decoded_pixels_sha256", compare(sent, altered)["frames"][0])
                foreign = {**observed, "source": {**observed["source"], "ssrc": observed["source"]["ssrc"] ^ 1}}
                self.assertEqual(compare(sent, foreign)["frames"][0]["status"], "SSRC_MISMATCH")
                repeated = {**observed, "frames": observed["frames"] * 2}
                self.assertEqual(compare(sent, repeated)["frames"][0]["status"], "AMBIGUOUS_TIMESTAMP")
                legacy = {key: value for key, value in sent.items() if key != "first_sequence"}
                self.assertEqual(compare(legacy, observed)["frames"][0]["status"], "SENDER_METADATA_MISSING")
                legacy_digest = {key: value for key, value in sent.items() if key != "rtp_datagrams_sha256"}
                self.assertEqual(compare(legacy_digest, observed)["frames"][0]["rtp_content"], "NOT_VERIFIED")
                self.assertNotIn("probe_decoded_pixels_sha256", compare(legacy_digest, observed)["frames"][0])
                self.assertEqual(compare(legacy_digest, observed)["frames"][0]["probe_sei"], "NOT_VERIFIED")
                wrong_sei = {**sent, "sei_json_sha256": "0" * 64}
                self.assertEqual(compare(wrong_sei, observed)["frames"][0]["probe_sei"], "DIFFERENT")
                legacy_sei = {key: value for key, value in sent.items() if key != "sei_json_sha256"}
                self.assertEqual(compare(legacy_sei, observed)["frames"][0]["probe_sei"], "NOT_VERIFIED")
                no_sei = {**observed, "sei": {"status": "NOT_FOUND", "rtp_timestamp": sent["rtp_timestamp"]}}
                self.assertEqual(compare(sent, no_sei)["frames"][0]["probe_sei"], "NOT_FOUND")
                legacy_probe = {key: value for key, value in observed.items() if key != "sei"}
                self.assertEqual(compare(sent, legacy_probe)["frames"][0]["probe_sei"], "NOT_VERIFIED")
                missing_receive_digest = {**observed, "frames": [
                    {key: value for key, value in observed["frames"][0].items() if key != "rtp_datagrams_sha256"}]}
                self.assertEqual(compare(sent, missing_receive_digest)["frames"][0]["rtp_content"], "NOT_VERIFIED")
                self.assertNotIn("probe_decoded_pixels_sha256", compare(sent, missing_receive_digest)["frames"][0])
                self.assertNotEqual(subprocess.run(compare_command, capture_output=True, timeout=10).returncode, 0)
                self.assertNotEqual(subprocess.run(command, capture_output=True, timeout=10).returncode, 0)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)

    def test_probe_distinguishes_missing_and_invalid_sei_from_video_decode(self):
        encoded = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                  "color=red:size=1280x720:rate=30", "-frames:v", "1", "-c:v", "libx264",
                                  "-pix_fmt", "yuv420p", "-f", "h264", "pipe:1"),
                                 capture_output=True, check=True).stdout
        with_sei, _ = insert_metadata(encoded, {"schema": "HIL_VIDEO_SEI_V1"})
        invalid = with_sei.replace(b'{"schema"', b'!"schema"', 1)
        self.assertNotEqual(invalid, with_sei)
        with tempfile.TemporaryDirectory() as directory:
            cases = (("missing", encoded, "NOT_FOUND", "NOT_FOUND", "PROBE_DECODED", False),
                     ("invalid", invalid, "INVALID", "INVALID", "PROBE_DECODED", False),
                     ("gap", with_sei, "SKIPPED_INCOMPLETE_OR_ABSENT", "SKIPPED_INCOMPLETE",
                      "SKIPPED_INCOMPLETE_OR_ABSENT", True))
            for name, access_unit, expected, frame_status, decode_status, drop_packet in cases:
                with self.subTest(name=name):
                    report = Path(directory) / (name + ".json")
                    process = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli", "--bind",
                                                "127.0.0.1", "--port", "0", "--seconds", "0.5", "--report",
                                                str(report), "--decode-first", "--inspect-sei"), stdout=subprocess.PIPE,
                                               stderr=subprocess.PIPE, text=True)
                    try:
                        self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                        port = json.loads(process.stdout.readline())["port"]
                        packets = H264RtpPacketizer(ssrc=123).packetize(access_unit, model_step=1000)
                        if drop_packet:
                            self.assertGreater(len(packets), 2)
                            packets = packets[:1] + packets[2:]
                        with RtpUdpSender(("127.0.0.1", port), bind=("127.0.0.1", 0)) as sender:
                            sender.send(packets)
                        _, error = process.communicate(timeout=10)
                        self.assertEqual(process.returncode, 0, error)
                        saved = json.loads(report.read_text(encoding="utf-8"))
                        self.assertEqual(saved["decode"]["status"], decode_status)
                        self.assertEqual(saved["sei"]["status"], expected)
                        self.assertEqual(saved["frames"][0]["sei"]["status"], frame_status)
                    finally:
                        if process.poll() is None:
                            process.terminate()
                            process.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
