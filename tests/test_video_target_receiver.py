"""实际 UDP、H.264 解码和模型侧 TCP 字节确认；不是 Simulink 验收。"""

import json
import hashlib
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from video_injection.live_source import LiveFrame
from video_injection.live_software_run import SoftwareLiveVideoRun
from video_injection.catalog import VideoCatalog
from video_injection.continuous_encoder import ContinuousH264Encoder
from video_injection.decode import DecodedFrame
from video_injection.encode import encode_h264_frame
from video_injection.rtp import H264RtpPacketizer
from video_injection.sei import insert_metadata
from video_injection.software_run import SoftwareVideoRun
from video_injection.target_receiver_cli import _deliver, acknowledge_frame, receive_frame


class TargetReceiverTests(unittest.TestCase):
    def test_process_decoder_delivers_valid_frame(self):
        pixels = bytes([80]) * (1280 * 720) + bytes([128]) * (1280 * 720 // 2)
        frame = DecodedFrame('0' * 64, 0, 0, 1280, 720, 'yuv420p', hashlib.sha256(pixels).hexdigest(), pixels)
        access_unit, _ = insert_metadata(encode_h264_frame(frame), {'schema': 'HIL_VIDEO_SEI_V1',
            'run_id': 'PROCESS', 'frame_index': 0, 'model_step': 10})
        packets = H264RtpPacketizer(ssrc=123).packetize(access_unit, model_step=10)
        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.settimeout(10)
            receiver.settimeout(10)
            received = []
            def peer():
                header, data = receive_frame(receiver)
                received.append((header, data))
                acknowledge_frame(receiver, header)
            thread = threading.Thread(target=peer)
            thread.start()
            try:
                result = _deliver(sender, packets, 'PROCESS', None)
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(received), 1)
                self.assertEqual(len(received[0][1]), len(pixels))
                self.assertEqual(result['status'], 'PEER_BYTES_ACKNOWLEDGED')
            finally:
                receiver.shutdown(socket.SHUT_RDWR)
                thread.join(timeout=10)

    def test_process_decoder_rejects_wrong_shape_with_same_pixel_count(self):
        width, height = 1440, 640
        pixels = bytes([80]) * (width * height) + bytes([128]) * (width * height // 2)
        frame = DecodedFrame('0' * 64, 0, 0, width, height, 'yuv420p', hashlib.sha256(pixels).hexdigest(), pixels)
        with ContinuousH264Encoder(width=width, height=height, intra_only=True) as encoder:
            from video_injection.rtp_probe import reassemble_h264
            encoded = reassemble_h264(encoder.encode(frame, model_step=10))
        access_unit, _ = insert_metadata(encoded, {'schema': 'HIL_VIDEO_SEI_V1', 'run_id': 'SIZE-TEST',
                                                    'frame_index': 0, 'model_step': 10})
        packets = H264RtpPacketizer(ssrc=123).packetize(access_unit, model_step=10)
        with self.assertRaisesRegex(ValueError, '解码输出尺寸'):
            _deliver(None, packets, 'SIZE-TEST', None)

    def test_configured_640x480_real_rtp_to_python_peer(self):
        width, height = 640, 480
        pixels = bytes([80]) * (width * height) + bytes([128]) * (width * height // 2)
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            listener.settimeout(10)
            received = []
            def peer():
                with listener.accept()[0] as connection:
                    connection.settimeout(10)
                    header, data = receive_frame(connection, width=width, height=height)
                    received.append((header, len(data)))
                    acknowledge_frame(connection, header)
            thread = threading.Thread(target=peer)
            thread.start()
            report = Path(directory) / 'report.json'
            process = subprocess.Popen((sys.executable, '-u', '-m', 'video_injection.target_receiver_cli',
                '--bind', '127.0.0.1', '--port', '0', '--sink-host', '127.0.0.1', '--sink-port',
                str(listener.getsockname()[1]), '--run-id', 'SIZE-TEST', '--seconds', '3', '--decoder', 'native57',
                '--width', str(width), '--height', str(height), '--report', str(report)),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                address = tuple(json.loads(process.stdout.readline())['bind'])
                with SoftwareLiveVideoRun(address, source_id='test-camera', run_id='SIZE-TEST',
                                          width=width, height=height) as run:
                    run.observe_clock(epoch=1, sim_time_ns=1_000_000_000, state='RUNNING')
                    run.offer(LiveFrame(1, 0, 1_000_000_000, pixels))
                _, error = process.communicate(timeout=10)
                thread.join(timeout=5)
                self.assertEqual(process.returncode, 0, error)
                self.assertEqual(len(received), 1)
                self.assertEqual((received[0][0]['width'], received[0][0]['height'], received[0][1]),
                                 (width, height, len(pixels)))
                self.assertEqual((received[0][0]['metadata']['output_width'],
                                  received[0][0]['metadata']['output_height']), (width, height))
                saved = json.loads(report.read_text())
                self.assertEqual((saved['width'], saved['height']), (width, height))
                self.assertEqual(saved['frames'][0]['status'], 'PEER_BYTES_ACKNOWLEDGED')
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                thread.join(timeout=5)

    def test_buffered_delivery_preserves_order_with_slow_real_peer(self):
        pixels = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                 "color=red:size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
                                 "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        frame = DecodedFrame("0" * 64, 0, 0, 1280, 720, "yuv420p", hashlib.sha256(pixels).hexdigest(), pixels)
        encoded = encode_h264_frame(frame)
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            report = Path(directory) / "target.json"
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(5)
            received = []
            def model_peer():
                with listener.accept()[0] as connection:
                    connection.settimeout(5)
                    for _ in range(5):
                        header, _ = receive_frame(connection)
                        received.append(header["metadata"]["frame_index"])
                        time.sleep(0.15)
                        acknowledge_frame(connection, header)
            thread = threading.Thread(target=model_peer)
            thread.start()
            process = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.target_receiver_cli",
                "--bind", "127.0.0.1", "--port", "0", "--sink-host", "127.0.0.1", "--sink-port",
                str(listener.getsockname()[1]), "--run-id", "R1", "--seconds", "2", "--queue-frames", "8",
                "--report", str(report), "--decoder", "native57"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                destination = tuple(json.loads(process.stdout.readline())["bind"])
                packetizer = H264RtpPacketizer(ssrc=12345)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                    for index in range(5):
                        step = 1000 + index * 33
                        access_unit, _ = insert_metadata(encoded, {"schema": "HIL_VIDEO_SEI_V1", "run_id": "R1",
                                                                   "frame_index": index, "model_step": step})
                        for packet in packetizer.packetize(access_unit, model_step=step):
                            sender.sendto(packet, destination)
                _, error = process.communicate(timeout=10)
                thread.join(timeout=5)
                self.assertEqual(process.returncode, 0, error)
                self.assertEqual(received, list(range(5)))
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(saved["queue_frames"], 8)
                self.assertEqual(saved["drop_reasons"]["delivery_queue_full"], 0)
                self.assertGreater(saved["frames"][-1]["queue_wait_duration_ns"], 0)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                thread.join(timeout=5)

    def test_run_id_mismatch_reports_both_trial_ids(self):
        pixels = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                 "color=red:size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
                                 "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        frame = DecodedFrame("0" * 64, 0, 0, 1280, 720, "yuv420p", hashlib.sha256(pixels).hexdigest(), pixels)
        access_unit, _ = insert_metadata(encode_h264_frame(frame), {"schema": "HIL_VIDEO_SEI_V1",
            "run_id": "SENDER-TRIAL", "frame_index": 0, "model_step": 10})
        packets = H264RtpPacketizer(ssrc=12345).packetize(access_unit, model_step=10)
        with self.assertRaisesRegex(ValueError, "SENDER-TRIAL.*RECEIVER-TRIAL"):
            _deliver(None, packets, "RECEIVER-TRIAL", None)

    def test_peer_disconnect_preserves_delivery_failure_report(self):
        pixels = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                 "color=red:size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
                                 "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        frame = DecodedFrame("0" * 64, 0, 0, 1280, 720, "yuv420p", hashlib.sha256(pixels).hexdigest(), pixels)
        encoded = encode_h264_frame(frame)
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            report = Path(directory) / "target.json"
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(5)
            def model_peer():
                with listener.accept()[0] as connection:
                    connection.settimeout(5)
                    header, _ = receive_frame(connection)
                    acknowledge_frame(connection, header)
                    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            thread = threading.Thread(target=model_peer)
            thread.start()
            process = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--sink-host", "127.0.0.1", "--sink-port", str(listener.getsockname()[1]),
                 "--run-id", "R1", "--seconds", "3", "--report", str(report), "--decoder", "native57"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                destination = tuple(json.loads(process.stdout.readline())["bind"])
                packetizer = H264RtpPacketizer(ssrc=12345)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                    for index in range(2):
                        step = 1000 + index * 33
                        access_unit, _ = insert_metadata(encoded, {"schema": "HIL_VIDEO_SEI_V1", "run_id": "R1",
                                                                   "frame_index": index, "model_step": step})
                        for packet in packetizer.packetize(access_unit, model_step=step):
                            sender.sendto(packet, destination)
                        if index == 0:
                            thread.join(timeout=5)
                            self.assertFalse(thread.is_alive())
                _, error = process.communicate(timeout=10)
                self.assertNotEqual(process.returncode, 0, error)
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(saved["end_reason"], "DELIVERY_FAILED")
                self.assertEqual(sum(saved["drop_reasons"].values()), saved["dropped_frames"])
                self.assertEqual(saved["frames"][0]["status"], "PEER_BYTES_ACKNOWLEDGED")
                self.assertGreaterEqual(saved["frames"][0]["decode_duration_ns"], 0)
                self.assertGreaterEqual(saved["frames"][0]["delivery_ack_duration_ns"], 0)
                self.assertEqual(saved["frames"][0]["delivery_ack_duration_ns"],
                                 saved["frames"][0]["delivery_send_duration_ns"] +
                                 saved["frames"][0]["delivery_ack_wait_duration_ns"])
                self.assertEqual(saved["frames"][1]["status"], "DELIVERY_FAILED")
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                thread.join(timeout=5)

    def test_explicit_backup_source_accepts_continuous_ssrc_from_new_udp_socket(self):
        pixels = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                 "color=red:size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
                                 "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        frame = DecodedFrame("0" * 64, 0, 0, 1280, 720, "yuv420p", hashlib.sha256(pixels).hexdigest(), pixels)
        encoded = encode_h264_frame(frame)
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as primary, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as backup:
            report = Path(directory) / "target.json"
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(5)
            primary.bind(("127.0.0.1", 0))
            backup.bind(("127.0.0.1", 0))
            frames, errors = [], []
            def model_peer():
                try:
                    with listener.accept()[0] as connection:
                        connection.settimeout(5)
                        for _ in range(2):
                            header, _ = receive_frame(connection)
                            frames.append(header)
                            acknowledge_frame(connection, header)
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=model_peer)
            thread.start()
            process = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--sink-host", "127.0.0.1", "--sink-port", str(listener.getsockname()[1]),
                 "--run-id", "R1", "--seconds", "2", "--report", str(report), "--decoder", "native57",
                 "--backup-source", "127.0.0.1"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                destination = tuple(json.loads(process.stdout.readline())["bind"])
                packetizer = H264RtpPacketizer(ssrc=12345)
                for index, sender in enumerate((primary, backup)):
                    step = 1000 + index * 33
                    access_unit, _ = insert_metadata(encoded, {"schema": "HIL_VIDEO_SEI_V1", "run_id": "R1",
                                                               "frame_index": index, "model_step": step})
                    for packet in packetizer.packetize(access_unit, model_step=step):
                        sender.sendto(packet, destination)
                    time.sleep(0.2)
                _, error = process.communicate(timeout=10)
                thread.join(timeout=5)
                self.assertEqual(process.returncode, 0, error)
                self.assertEqual(errors, [])
                self.assertEqual([item["metadata"]["frame_index"] for item in frames], [0, 1])
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(saved["backup_source"], "127.0.0.1")
                self.assertEqual(len(saved["rtp_source_switches"]), 1)
                self.assertEqual(saved["rtp_source_switches"][0]["active"][1], backup.getsockname()[1])
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                thread.join(timeout=5)

    def test_native_decoder_delivers_multiple_live_frames_in_order(self):
        raw = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                              "testsrc2=size=1280x720:rate=30", "-frames:v", "3", "-pix_fmt", "yuv420p",
                              "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        size = 1280 * 720 * 3 // 2
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            report = Path(directory) / "target.json"
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(5)
            frames, errors = [], []
            def model_peer():
                try:
                    with listener.accept()[0] as connection:
                        connection.settimeout(5)
                        for _ in range(3):
                            header, decoded = receive_frame(connection)
                            frames.append((header, decoded))
                            acknowledge_frame(connection, header)
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=model_peer)
            thread.start()
            process = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--sink-host", "127.0.0.1", "--sink-port", str(listener.getsockname()[1]),
                 "--run-id", "R1", "--seconds", "2", "--report", str(report), "--decoder", "native57"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                ready = json.loads(process.stdout.readline())
                sent = []
                with SoftwareLiveVideoRun(tuple(ready["bind"]), source_id="camera", run_id="R1") as run:
                    for index in range(3):
                        stamp = 8_000_000_000 + (index * 1_000_000_000 + 15) // 30
                        run.observe_clock(epoch=1, sim_time_ns=stamp, state="RUNNING")
                        sent.append(run.offer(LiveFrame(1, index, stamp, raw[index * size:(index + 1) * size])))
                        time.sleep(0.08)
                _, error = process.communicate(timeout=10)
                thread.join(timeout=5)
                self.assertEqual(process.returncode, 0, error)
                self.assertEqual(errors, [])
                self.assertEqual([frame[0]["metadata"]["frame_index"] for frame in frames], [0, 1, 2])
                self.assertEqual([frame[0]["sei_json_sha256"] for frame in frames],
                                 [item.sei_json_sha256 for item in sent])
                self.assertEqual(len({frame[0]["decoded_pixels_sha256"] for frame in frames}), 3)
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(saved["decoder"], "native57")
                self.assertEqual(saved["dropped_frames"], 0)
                self.assertEqual(len(saved["frames"]), 3)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                thread.join(timeout=5)

    def test_file_policy_metadata_reaches_target_peer(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            root = Path(directory)
            video, database, report = root / "file.mp4", root / "catalog.sqlite", root / "target.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:size=64x64:rate=30",
                            "-frames:v", "3", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)),
                           capture_output=True, check=True, timeout=30)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R2", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(5)
            frames, errors = [], []
            def model_peer():
                try:
                    with listener.accept()[0] as connection:
                        connection.settimeout(5)
                        header, _ = receive_frame(connection)
                        frames.append(header)
                        acknowledge_frame(connection, header)
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=model_peer)
            thread.start()
            process = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--sink-host", "127.0.0.1", "--sink-port", str(listener.getsockname()[1]),
                 "--run-id", "R2", "--seconds", "2", "--report", str(report)),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                ready = json.loads(process.stdout.readline())
                with VideoCatalog(database) as catalog, SoftwareVideoRun(catalog, policy, tuple(ready["bind"])) as run:
                    self.assertTrue(run.prepare(timeout=10))
                    run.advance(1000, manual_trigger=True)
                _, error = process.communicate(timeout=10)
                thread.join(timeout=5)
                self.assertEqual(process.returncode, 0, error)
                self.assertEqual(errors, [])
                self.assertEqual(frames[0]["metadata"]["resource_sha256"], asset)
                self.assertEqual(frames[0]["metadata"]["model_step"], 1000)
                self.assertEqual(frames[0]["rtp_timestamp"], 90000)
                self.assertEqual(hashlib.sha256(frames[0]["sei_json_utf8"].encode("utf-8")).hexdigest(),
                                 frames[0]["sei_json_sha256"])
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(saved["frames"][0]["status"], "PEER_BYTES_ACKNOWLEDGED")
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                thread.join(timeout=5)

    def test_live_frame_is_decoded_delivered_and_acknowledged(self):
        pixels = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                 "testsrc2=size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
                                 "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            report = Path(directory) / "target.json"
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(5)
            frames, errors = [], []
            def model_peer():
                try:
                    with listener.accept()[0] as connection:
                        connection.settimeout(5)
                        header, decoded = receive_frame(connection)
                        frames.append((header, decoded))
                        acknowledge_frame(connection, header)
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=model_peer)
            thread.start()
            process = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--sink-host", "127.0.0.1", "--sink-port", str(listener.getsockname()[1]),
                 "--run-id", "R1", "--seconds", "2", "--report", str(report)),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                ready = json.loads(process.stdout.readline())
                self.assertEqual(ready["status"], "LISTENING")
                with SoftwareLiveVideoRun(tuple(ready["bind"]), source_id="camera", run_id="R1") as run:
                    run.observe_clock(epoch=1, sim_time_ns=8_000_000_000, state="RUNNING")
                    sent = run.offer(LiveFrame(1, 0, 8_000_000_000, pixels))
                _, error = process.communicate(timeout=10)
                thread.join(timeout=5)
                self.assertEqual(process.returncode, 0, error)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                header, decoded = frames[0]
                self.assertEqual(len(decoded), 1280 * 720 * 3 // 2)
                self.assertEqual(header["metadata"]["run_id"], "R1")
                self.assertEqual(header["sei_json_sha256"], sent.sei_json_sha256)
                self.assertEqual(header["rtp_timestamp"], sent.rtp_timestamp)
                saved = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(saved["frames"][0]["status"], "PEER_BYTES_ACKNOWLEDGED")
                self.assertEqual(saved["target_algorithm_consumption"], "NOT_VERIFIED")
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
