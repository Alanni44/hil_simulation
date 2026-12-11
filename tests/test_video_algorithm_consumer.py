"""实际 RTP、解码、目标进程与图像函数的联调。"""

import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from video_injection.live_source import LiveFrame
from video_injection.live_software_run import SoftwareLiveVideoRun
from video_injection.result_channel import acknowledge_result, receive_result


class AlgorithmConsumerTests(unittest.TestCase):
    def test_sink_failure_does_not_acknowledge_frame(self):
        pixels = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                 "color=red:size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
                                 "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            consumer = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.algorithm_consumer_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--run-id", "R1", "--processor", "tests.video_algorithm_fixture:mean_luma",
                 "--result-sink", "tests.video_algorithm_fixture:fail_result", "--frames", "1",
                 "--report", str(root / "algorithm.jsonl")), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            receiver = None
            try:
                self.assertTrue(select.select([consumer.stdout], [], [], 10)[0])
                address = json.loads(consumer.stdout.readline())["bind"]
                receiver = subprocess.Popen(
                    (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                     "--port", "0", "--sink-host", address[0], "--sink-port", str(address[1]),
                     "--run-id", "R1", "--seconds", "3", "--report", str(root / "receiver.json")),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
                destination = tuple(json.loads(receiver.stdout.readline())["bind"])
                with SoftwareLiveVideoRun(destination, source_id="camera", run_id="R1") as run:
                    run.observe_clock(epoch=1, sim_time_ns=1_000_000_000, state="RUNNING")
                    run.offer(LiveFrame(1, 0, 1_000_000_000, pixels))
                _, error = consumer.communicate(timeout=15)
                self.assertNotEqual(consumer.returncode, 0)
                self.assertIn("测试结果适配器失败", error)
                receiver.communicate(timeout=15)
                self.assertNotEqual(receiver.returncode, 0)
                report = json.loads((root / "receiver.json").read_text(encoding="utf-8"))
                self.assertEqual(report["frames"][0]["status"], "DELIVERY_FAILED")
            finally:
                for process in (receiver, consumer):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        process.communicate(timeout=10)

    def test_continuous_session_consumes_frames_until_receiver_closes(self):
        pixels = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                 "color=red:size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
                                 "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = root / "algorithm.jsonl"
            results, sink_errors = [], []
            sink = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sink.bind(("127.0.0.1", 0))
            sink.listen(2)
            sink.settimeout(10)
            def receive_results():
                try:
                    for _ in range(2):
                        connection, _peer = sink.accept()
                        with connection:
                            record = receive_result(connection)
                            results.append(record)
                            acknowledge_result(connection, record)
                except (OSError, ValueError) as exc:
                    sink_errors.append(str(exc))
            sink_thread = threading.Thread(target=receive_results, daemon=True)
            sink_thread.start()
            consumer = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.algorithm_consumer_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--run-id", "R1", "--processor", "tests.video_algorithm_fixture:mean_luma",
                 "--result-port", str(sink.getsockname()[1]),
                 "--until-eof", "--report", str(report)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            receiver = None
            try:
                self.assertTrue(select.select([consumer.stdout], [], [], 10)[0])
                address = json.loads(consumer.stdout.readline())["bind"]
                receiver = subprocess.Popen(
                    (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                     "--port", "0", "--sink-host", address[0], "--sink-port", str(address[1]),
                     "--run-id", "R1", "--seconds", "3", "--report", str(root / "receiver.json")),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
                destination = tuple(json.loads(receiver.stdout.readline())["bind"])
                with SoftwareLiveVideoRun(destination, source_id="camera", run_id="R1") as run:
                    for index in range(2):
                        stamp = 1_000_000_000 + index * 100_000_000
                        run.observe_clock(epoch=1, sim_time_ns=stamp, state="RUNNING")
                        run.offer(LiveFrame(1, index, stamp, pixels))
                        time.sleep(0.5)
                _, error = receiver.communicate(timeout=15)
                self.assertEqual(receiver.returncode, 0, error)
                _, error = consumer.communicate(timeout=15)
                self.assertEqual(consumer.returncode, 0, error)
                saved = [json.loads(line) for line in report.read_text().splitlines()]
                self.assertEqual([row["frame_index"] for row in saved], [0, 1])
                sink_thread.join(timeout=10)
                self.assertFalse(sink_errors)
                self.assertEqual([row["frame_index"] for row in results], [0, 1])
                self.assertEqual([row["metadata"]["frame_sim_time_ns"] for row in results],
                                 [1_000_000_000, 1_100_000_000])
                self.assertTrue(all(row["result_sink_status"] == "PEER_ACKNOWLEDGED" for row in saved))
            finally:
                for process in (receiver, consumer):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        process.communicate(timeout=10)
                sink.close()

    def test_partial_frame_is_not_a_clean_end(self):
        with tempfile.TemporaryDirectory() as directory:
            process = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.algorithm_consumer_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--run-id", "R1", "--processor", "tests.video_algorithm_fixture:mean_luma",
                 "--until-eof", "--report", str(Path(directory) / "result.jsonl")),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                address = json.loads(process.stdout.readline())["bind"]
                with socket.create_connection(tuple(address), timeout=5) as connection:
                    connection.sendall(b"\x00\x00")
                _, error = process.communicate(timeout=10)
                self.assertNotEqual(process.returncode, 0)
                self.assertIn("连接已关闭", error)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=10)

    def test_video_reaches_processor_and_result_is_recorded(self):
        pixels = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                 "color=red:size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
                                 "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            consumer_report, receiver_report = root / "algorithm.jsonl", root / "receiver.json"
            sink_report = root / "sink.jsonl"
            consumer = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.algorithm_consumer_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--run-id", "R1", "--processor", "tests.video_algorithm_fixture:mean_luma",
                 "--result-sink", "tests.video_algorithm_fixture:record_result",
                 "--frames", "1", "--report", str(consumer_report)),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=dict(os.environ, HIL_VIDEO_RESULT_SINK_PATH=str(sink_report)))
            receiver = None
            try:
                self.assertTrue(select.select([consumer.stdout], [], [], 10)[0])
                consumer_address = json.loads(consumer.stdout.readline())["bind"]
                receiver = subprocess.Popen(
                    (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                     "--port", "0", "--sink-host", consumer_address[0], "--sink-port", str(consumer_address[1]),
                     "--run-id", "R1", "--seconds", "2", "--report", str(receiver_report)),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
                destination = tuple(json.loads(receiver.stdout.readline())["bind"])
                with SoftwareLiveVideoRun(destination, source_id="camera", run_id="R1") as run:
                    run.observe_clock(epoch=1, sim_time_ns=1_000_000_000, state="RUNNING")
                    sent = run.offer(LiveFrame(1, 0, 1_000_000_000, pixels))
                _, error = consumer.communicate(timeout=15)
                self.assertEqual(consumer.returncode, 0, error)
                _, error = receiver.communicate(timeout=15)
                self.assertEqual(receiver.returncode, 0, error)
                result = json.loads(consumer_report.read_text(encoding="utf-8"))
                self.assertEqual(result["frame_index"], 0)
                self.assertEqual(result["metadata"]["frame_sim_time_ns"], 1_000_000_000)
                self.assertEqual(result["sei_json_sha256"], sent.sei_json_sha256)
                self.assertGreater(result["processor_result"]["mean_luma"], 0)
                delivered = json.loads(sink_report.read_text(encoding="utf-8"))
                self.assertEqual(delivered["sei_json_sha256"], sent.sei_json_sha256)
                self.assertEqual(delivered["metadata"]["frame_sim_time_ns"], 1_000_000_000)
                self.assertEqual(delivered["processor_result"], result["processor_result"])
                self.assertEqual(result["result_sink_status"], "CALL_RETURNED")
                self.assertEqual(result["result_sink_response"], {"status": "RECORDED_FOR_TEST"})
                self.assertEqual(json.loads(receiver_report.read_text(encoding="utf-8"))["frames"][0]["status"],
                                 "PEER_BYTES_ACKNOWLEDGED")
            finally:
                for process in (receiver, consumer):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        process.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
