"""Gazebo 原生图像、本机编码和 UDP 接收的实际联调。"""

import json
import hashlib
import hmac
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from video_injection.gazebo_camera import (CAMERA_GEOMETRY, END_OF_STREAM, FRAME_ANNOTATIONS, GAZEBO_SAMPLED_STATE, MODEL_OBSERVATION, PAUSED_HEARTBEAT, FrameInput,
                                           FrameStreamPaused, GazeboCamera, HEADER, HEIGHT, WIDTH, RgbToYuv420, camera_geometry)
from video_injection.live_annotations import annotation_bytes
from video_injection.external_trigger import canonical_payload


class GazeboLiveTests(unittest.TestCase):
    def test_wait_new_sends_lower_rate_frames_with_original_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / 'report.json'
            pixels = bytes(WIDTH * HEIGHT * 3)
            stamps = [1_000_000_000 + (index * 1_000_000_000 + 12) // 24 for index in range(4)]
            stream = b''
            for stamp in stamps:
                seconds, nanos = divmod(stamp, 1_000_000_000)
                stream += HEADER.pack(seconds, nanos, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels)) + pixels
            result = subprocess.run((sys.executable, '-m', 'video_injection.gazebo_live_cli', '--input-stdin',
                '--port', '5004', '--run-id', 'wait-new', '--fps', '30', '--selection-policy', 'WAIT_NEW',
                '--report', str(report)), input=stream + END_OF_STREAM, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            events = json.loads(report.read_text())['events']
            sent = [event['frame_sim_time_ns'] for event in events if event['kind'] == 'LOCAL_UDP_SENT']
            self.assertEqual(sent, stamps)

    def test_manual_single_trigger_sends_one_frame_then_rearms(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            root = Path(directory)
            key = b'gazebo-single-frame-test-secret-32-bytes'
            key_path = root / 'key'
            key_path.write_bytes(key)
            receiver.bind(('127.0.0.1', 0))
            control.settimeout(5)
            report = root / 'report.json'
            process = subprocess.Popen((sys.executable, '-u', '-m', 'video_injection.gazebo_live_cli', '--input-stdin',
                '--port', str(receiver.getsockname()[1]), '--run-id', 'single-test', '--seconds', '15', '--fps', '5',
                '--report', str(report), '--trigger-bind', '127.0.0.1', '--trigger-port', '0', '--trigger-key', str(key_path),
                '--trigger-client', 'controller', '--trigger-kind', 'MANUAL', '--single-frame-per-trigger'),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                ready = json.loads(process.stdout.readline())
                def frame(index):
                    pixels = bytes(WIDTH * HEIGHT * 3)
                    seconds, nanos = divmod(1_000_000_000 + index * 200_000_000, 1_000_000_000)
                    process.stdin.write(HEADER.pack(seconds, nanos, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels)))
                    process.stdin.write(pixels)
                    process.stdin.flush()
                def trigger(index):
                    payload = {'version': 1, 'client_id': 'controller', 'run_id': 'single-test',
                               'request_id': 'trigger-' + str(index), 'issued_at_ms': time.time_ns() // 1_000_000,
                               'action': 'TRIGGER', 'event': None}
                    signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                    control.sendto(canonical_payload({'payload': payload, 'hmac_sha256': signature}), tuple(ready['address']))
                    frame(index)
                    self.assertEqual(json.loads(control.recv(8192))['status'], 'TRIGGERED')
                frame(0)
                trigger(1)
                frame(2)
                frame(3)
                trigger(4)
                try:
                    frame(5)
                except BrokenPipeError:
                    self.fail(process.stderr.read().decode(errors='replace'))
                process.stdin.write(END_OF_STREAM)
                process.stdin.close()
                process.stdin = None
                _, error = process.communicate(timeout=20)
                self.assertEqual(process.returncode, 0, error)
                events = json.loads(report.read_text())['events']
                self.assertEqual(len([e for e in events if e['kind'] == 'LOCAL_UDP_SENT']), 2)
                self.assertGreaterEqual(len([e for e in events if e['kind'] == 'LIVE_FRAME_GATED']), 2)
                self.assertEqual(len([e for e in events if e['kind'] == 'LIVE_SINGLE_FRAME_COMPLETE']), 2)
            finally:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=5)

    def test_paired_frame_requires_matching_timestamp_and_complete_pixels(self):
        sample = {"entity": "carrier", "image_sec": 1, "image_nsec": 0, "history_match": True,
                  "history_sec": 1, "history_nsec": 0, "history_position": [1, 2, 3],
                  "history_orientation_wxyz": [1, 0, 0, 0], "history_linear_world": [0, 0, 0],
                  "history_angular_world": [0, 0, 0]}
        pixels = bytes(WIDTH * HEIGHT * 3)
        def frame(data):
            metadata = json.dumps(data).encode()
            payload = len(metadata).to_bytes(4, "big") + metadata + pixels
            return HEADER.pack(1, 0, WIDTH, HEIGHT, WIDTH * 3, 3, len(payload)) + payload
        with tempfile.TemporaryFile() as f:
            f.write(frame(sample)); f.seek(0)
            reader = FrameInput(f.fileno(), paired_entity="carrier")
            stamp, actual = reader.frame()
            self.assertEqual((stamp, actual), (1_000_000_000, pixels))
            self.assertEqual(reader.sampled_state["state"][:3], [1, 2, 3])
        sample["history_nsec"] = 1
        with tempfile.TemporaryFile() as f:
            f.write(frame(sample)); f.seek(0)
            with self.assertRaisesRegex(ValueError, "时间不一致"):
                FrameInput(f.fileno(), paired_entity="carrier").frame()

    def test_sampled_state_is_bound_to_frame_and_not_claimed_synchronized(self):
        state = {"source": "GAZEBO_WORLD_UPDATE_END_DIAGNOSTIC", "entity": "camera_carrier", "frame": "GAZEBO_WORLD",
                 "frame_sim_time_ns": 1_000_000_000, "state_sim_time_ns": 1_000_000_000,
                 "state": list(range(13)), "synchronization_qualified": False}
        pixels = bytes(WIDTH * HEIGHT * 3)
        def stream(value):
            raw = json.dumps(value).encode()
            return GAZEBO_SAMPLED_STATE + len(raw).to_bytes(4, "big") + raw + HEADER.pack(
                1, 0, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels)) + pixels
        with tempfile.TemporaryFile() as f:
            f.write(stream(state)); f.seek(0)
            reader = FrameInput(f.fileno())
            self.assertEqual(reader.frame()[0], 1_000_000_000)
            self.assertEqual(reader.sampled_state, state)
        state["model"] = {"name": "test-model", "schema": "TEST_STATE_V1", "step": 1, "origin_ns": 999_000_000,
                          "state": [1, 2, 3], "source": "GAZEBO_LOCKSTEP_ADAPTER_DIAGNOSTIC"}
        with tempfile.TemporaryFile() as f:
            f.write(stream(state)); f.seek(0)
            reader = FrameInput(f.fileno()); reader.frame()
            self.assertEqual(reader.sampled_state["model"]["name"], "test-model")
        state["model"]["step"] = 2
        with tempfile.TemporaryFile() as f:
            f.write(stream(state)); f.seek(0)
            with self.assertRaisesRegex(ValueError, "模型状态无效"):
                FrameInput(f.fileno()).frame()
        state.pop("model")
        state["synchronization_qualified"] = True
        with tempfile.TemporaryFile() as f:
            f.write(stream(state)); f.seek(0)
            with self.assertRaisesRegex(ValueError, "状态无效"):
                FrameInput(f.fileno()).frame()
    def test_external_pause_and_resume_gate_actual_frame_stream(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            root = Path(directory)
            key = b'gazebo-control-test-secret-32-bytes!'
            key_path = root / 'key'
            key_path.write_bytes(key)
            receiver.bind(('127.0.0.1', 0))
            control.settimeout(5)
            report_path = root / 'report.json'
            process = subprocess.Popen((sys.executable, '-u', '-m', 'video_injection.gazebo_live_cli', '--input-stdin',
                '--port', str(receiver.getsockname()[1]), '--run-id', 'GAZEBO-CONTROL', '--seconds', '15', '--fps', '5',
                '--report', str(report_path), '--trigger-bind', '127.0.0.1', '--trigger-port', '0',
                '--trigger-key', str(key_path), '--trigger-client', 'controller', '--trigger-kind', 'MANUAL',
                '--enable-external-control'), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                ready = json.loads(process.stdout.readline())
                def frame(index):
                    pixels = bytes(WIDTH * HEIGHT * 3)
                    process.stdin.write(HEADER.pack(1, index * 200_000_000, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels)))
                    process.stdin.write(pixels)
                    process.stdin.flush()
                def action(name, index):
                    payload = {'version': 1, 'client_id': 'controller', 'run_id': 'GAZEBO-CONTROL',
                               'request_id': name, 'issued_at_ms': time.time_ns() // 1_000_000,
                               'action': name, 'event': None}
                    signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                    control.sendto(canonical_payload({'payload': payload, 'hmac_sha256': signature}), tuple(ready['address']))
                    frame(index)
                    return json.loads(control.recv(8192))['status']
                frame(0)
                self.assertEqual(action('TRIGGER', 1), 'TRIGGERED')
                self.assertEqual(action('PAUSE', 2), 'PAUSED')
                frame(3)
                self.assertEqual(action('RESUME', 4), 'RESUMED')
                process.stdin.write(END_OF_STREAM)
                process.stdin.close()
                process.stdin = None
                _, error = process.communicate(timeout=20)
                self.assertEqual(process.returncode, 0, error)
                events = json.loads(report_path.read_text())['events']
                pause = next(i for i, event in enumerate(events) if event['kind'] == 'LIVE_CONTROL_PAUSED')
                resume = next(i for i, event in enumerate(events) if event['kind'] == 'LIVE_CONTROL_RESUMED')
                self.assertFalse(any(event['kind'] == 'LOCAL_UDP_SENT' for event in events[pause:resume]))
                self.assertGreaterEqual(events[resume]['suppressed_frames'], 2)
                self.assertTrue(any(event['kind'] == 'LOCAL_UDP_SENT' for event in events[resume:]))
            finally:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=5)

    def test_external_stop_exits_cleanly_without_end_of_stream(self):
        with tempfile.TemporaryDirectory() as directory, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            root = Path(directory)
            key = b'hil-test-gazebo-stop-key-20261203'
            key_path = root / 'key'
            key_path.write_bytes(key)
            receiver.bind(('127.0.0.1', 0))
            control.settimeout(5)
            report_path = root / 'stop-report.json'
            process = subprocess.Popen((sys.executable, '-u', '-m', 'video_injection.gazebo_live_cli', '--input-stdin',
                '--port', str(receiver.getsockname()[1]), '--run-id', 'GAZEBO-STOP', '--seconds', '20', '--fps', '5',
                '--report', str(report_path), '--trigger-bind', '127.0.0.1', '--trigger-port', '0',
                '--trigger-key', str(key_path), '--trigger-client', 'controller', '--trigger-kind', 'MANUAL',
                '--enable-external-control'), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                ready = json.loads(process.stdout.readline())
                def frame(index):
                    pixels = bytes(WIDTH * HEIGHT * 3)
                    process.stdin.write(HEADER.pack(1, index * 200_000_000, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels)))
                    process.stdin.write(pixels)
                    process.stdin.flush()
                def action(name, index):
                    payload = {'version': 1, 'client_id': 'controller', 'run_id': 'GAZEBO-STOP',
                               'request_id': name, 'issued_at_ms': time.time_ns() // 1_000_000,
                               'action': name, 'event': None}
                    signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                    control.sendto(canonical_payload({'payload': payload, 'hmac_sha256': signature}), tuple(ready['address']))
                    frame(index)
                    return json.loads(control.recv(8192))['status']
                frame(0)
                self.assertEqual(action('TRIGGER', 1), 'TRIGGERED')
                stop_payload = {'version': 1, 'client_id': 'controller', 'run_id': 'GAZEBO-STOP',
                                'request_id': 'STOP', 'issued_at_ms': time.time_ns() // 1_000_000,
                                'action': 'STOP', 'event': None}
                stop_sig = hmac.new(key, canonical_payload(stop_payload), hashlib.sha256).hexdigest()
                control.sendto(canonical_payload({'payload': stop_payload, 'hmac_sha256': stop_sig}), tuple(ready['address']))
                process.stdin.write(PAUSED_HEARTBEAT)
                process.stdin.flush()
                self.assertEqual(json.loads(control.recv(8192))['status'], 'STOP_REQUESTED')
                _, error = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0, error)
                events = json.loads(report_path.read_text())['events']
                stop_idx = next(i for i, event in enumerate(events) if event['kind'] == 'LIVE_CONTROL_STOP_REQUESTED')
                self.assertTrue(any(event['kind'] == 'LOCAL_UDP_SENT' for event in events[:stop_idx]))
                self.assertFalse(any(event['kind'] == 'LOCAL_UDP_SENT' for event in events[stop_idx:]))
            finally:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=5)

    def test_separated_state_reader_recovers_on_epoch_reset_and_rejects_unepoched_regression(self):
        from video_injection.gazebo_sampled_state import GazeboSampledStateReader
        def make_sample(sec, nsec, epoch=None):
            sample = {
                'entity': 'camera_carrier', 'history_match': True,
                'image_sec': sec, 'image_nsec': nsec, 'history_sec': sec, 'history_nsec': nsec,
                'history_position': [1.0, 2.0, 3.0], 'history_orientation_wxyz': [1.0, 0.0, 0.0, 0.0],
                'history_linear_world': [0.0, 0.0, 0.0], 'history_angular_world': [0.0, 0.0, 0.0],
            }
            if epoch is not None:
                sample['source_epoch'] = epoch
            return (json.dumps(sample) + '\n').encode('utf-8')
        def make_reader(lines):
            r_fd, w_fd = os.pipe()
            for line in lines:
                os.write(w_fd, line)
            os.close(w_fd)
            reader = object.__new__(GazeboSampledStateReader)
            reader.entity = 'camera_carrier'
            class PipeProc:
                stdout = os.fdopen(r_fd, 'rb')
                def poll(self): return 0
            reader.process = PipeProc()
            reader.buffer = bytearray()
            reader.pending = None
            reader.last_stamp = None
            reader.last_epoch = None
            reader.last_matched_epoch = None
            reader.min_epoch = 0
            reader.match_stats = {'matched': 0, 'timeout': 0, 'state_ahead': 0, 'history_missing': 0,
                                  'epoch_resets': 0, 'stale_epoch_dropped': 0, 'last_frame_ns': None, 'last_state_ns': None}
            return reader
        # 图像先到：丢弃残留旧代次，匹配新代次
        reader = make_reader([make_sample(2, 0, 0), make_sample(2, 100_000_000, 0), make_sample(0, 200_000_000, 1)])
        try:
            self.assertEqual(reader.match(2_000_000_000)['source_epoch'], 0)
            self.assertTrue(reader.on_frame_time_regression())
            matched = reader.match(200_000_000)
            self.assertEqual(matched['source_epoch'], 1)
            self.assertEqual(reader.match_stats['epoch_resets'], 1)
            self.assertEqual(reader.match_stats['stale_epoch_dropped'], 1)
        finally:
            reader.process.stdout.close()
        # 状态先到：pending 已有新代次时保留并立即匹配
        reader = make_reader([make_sample(2, 0, 0), make_sample(0, 200_000_000, 1)])
        try:
            self.assertEqual(reader.match(2_000_000_000)['source_epoch'], 0)
            reader.pending = reader._read(time.monotonic() + 1)
            self.assertTrue(reader.on_frame_time_regression())
            self.assertEqual(reader.match(200_000_000)['source_epoch'], 1)
        finally:
            reader.process.stdout.close()
        # 无代次旧插件回退仍安全报错
        reader = make_reader([make_sample(2, 0, None), make_sample(0, 200_000_000, None)])
        try:
            self.assertIsNotNone(reader.match(2_000_000_000))
            self.assertFalse(reader.on_frame_time_regression())
            with self.assertRaisesRegex(RuntimeError, '时间回退'):
                reader.match(200_000_000)
        finally:
            reader.process.stdout.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_PAUSE") == "1", "需要独立 Gazebo 渲染环境")
    def test_real_gazebo_pause_resume_across_frame_pipe(self):
        root = Path(__file__).resolve().parents[1]
        launcher = str(root / "scripts/gazebo_video_scene.sh")
        with tempfile.TemporaryDirectory(prefix="hil-gazebo-pause-") as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            report_path = Path(directory) / "sender.json"
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                master_port = sock.getsockname()[1]
            env = dict(os.environ, GAZEBO_MASTER_URI="http://127.0.0.1:{}".format(master_port))
            server = subprocess.Popen(("bash", launcher, "server"), env=env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)
            source = sender = None
            try:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    self.assertIsNone(server.poll(), "Gazebo 服务提前退出")
                    with socket.socket() as sock:
                        if sock.connect_ex(("127.0.0.1", master_port)) == 0:
                            break
                    time.sleep(0.2)
                else:
                    self.fail("Gazebo 服务启动超时")
                # master 端口就绪不代表相机话题已经开始出帧。
                topic = "/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image"
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    result = subprocess.run(("bash", launcher, "topic", "-l"), env=env,
                                            capture_output=True, text=True, timeout=5)
                    if topic in result.stdout:
                        break
                    time.sleep(0.5)
                else:
                    self.fail("Gazebo 相机话题未就绪：" + result.stderr)
                previous_uri = os.environ.get("GAZEBO_MASTER_URI")
                os.environ["GAZEBO_MASTER_URI"] = env["GAZEBO_MASTER_URI"]
                try:
                    with GazeboCamera(topic) as camera:
                        camera.frame(timeout=35)
                finally:
                    if previous_uri is None:
                        os.environ.pop("GAZEBO_MASTER_URI", None)
                    else:
                        os.environ["GAZEBO_MASTER_URI"] = previous_uri
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(25)
                source = subprocess.Popen((sys.executable, "-m", "video_injection.gazebo_raw_cli", "--seconds", "20"),
                                          env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                sender = subprocess.Popen((sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin",
                    "--port", str(receiver.getsockname()[1]), "--run-id", "pause-test", "--seconds", "25",
                    "--fps", "5", "--report", str(report_path)), env=env, stdin=source.stdout,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                source.stdout.close()
                try:
                    receiver.recv(2048)
                except socket.timeout:
                    self.fail("等待视频超时；源状态 {}，发送端状态 {}；源错误 {}；发送端错误 {}".format(
                        source.poll(), sender.poll(), source.stderr.read().decode(errors="replace") if source.poll() is not None else "运行中",
                        sender.stderr.read() if sender.poll() is not None else "运行中"))
                pause = subprocess.run(("bash", launcher, "world", "-w", "hil_city", "-p", "1"),
                                       env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(pause.returncode, 0, pause.stderr)
                time.sleep(6)
                resume = subprocess.run(("bash", launcher, "world", "-w", "hil_city", "-p", "0"),
                                        env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(resume.returncode, 0, resume.stderr)
                _, error = sender.communicate(timeout=30)
                self.assertEqual(sender.returncode, 0, error)
                self.assertEqual(source.wait(timeout=5), 0)
                source.stderr.close()
                events = json.loads(report_path.read_text())["events"]
                first_sent = next(i for i, event in enumerate(events) if event["kind"] == "LOCAL_UDP_SENT")
                pauses = [i for i, event in enumerate(events) if event["kind"] == "SOURCE_PAUSED" and i > first_sent]
                self.assertTrue(pauses, "暂停期间没有无帧标记：" + str([(event["kind"], event.get("frame_sim_time_ns")) for event in events]))
                paused = pauses[0]
                resumed = next(i for i, event in enumerate(events) if event["kind"] == "SOURCE_RESUMED" and i > paused)
                self.assertTrue(any(event["kind"] == "LOCAL_UDP_SENT" for event in events[:paused]))
                self.assertFalse(any(event["kind"] == "LOCAL_UDP_SENT" for event in events[paused:resumed]))
                self.assertTrue(any(event["kind"] == "LOCAL_UDP_SENT" for event in events[resumed:]))
            finally:
                for process in (sender, source):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        process.wait(timeout=5)
                os.killpg(server.pid, signal.SIGTERM)
                server.wait(timeout=10)

    def test_external_event_gates_actual_gazebo_frame_stream(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            root = Path(directory)
            key = b'actual-gazebo-trigger-key-32-bytes!'
            key_path = root / 'key'
            key_path.write_bytes(key)
            receiver.bind(('127.0.0.1', 0))
            receiver.settimeout(5)
            control.settimeout(5)
            report_path = root / 'report.json'
            process = subprocess.Popen((sys.executable, '-u', '-m', 'video_injection.gazebo_live_cli', '--input-stdin',
                '--port', str(receiver.getsockname()[1]), '--run-id', 'GAZEBO-EVENT', '--seconds', '15',
                '--report', str(report_path), '--trigger-bind', '127.0.0.1', '--trigger-port', '0',
                '--trigger-key', str(key_path), '--trigger-client', 'controller', '--trigger-kind', 'EVENT',
                '--trigger-value', 'takeoff'), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                ready = json.loads(process.stdout.readline())
                self.assertEqual(ready['external_trigger'], 'LISTENING')
                def frame(index):
                    pixels = bytes(WIDTH * HEIGHT * 3)
                    process.stdin.write(HEADER.pack(1, index * 34_000_000, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels)))
                    process.stdin.write(pixels)
                    process.stdin.flush()
                def send_event(request_id, event):
                    payload = {'version': 1, 'client_id': 'controller', 'run_id': 'GAZEBO-EVENT',
                               'request_id': request_id, 'issued_at_ms': time.time_ns() // 1_000_000,
                               'action': 'EVENT', 'event': event}
                    signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                    control.sendto(canonical_payload({'payload': payload, 'hmac_sha256': signature}), tuple(ready['address']))
                frame(0)
                send_event('wrong', 'landing')
                frame(1)
                self.assertEqual(json.loads(control.recv(8192))['status'], 'REJECTED')
                send_event('correct', 'takeoff')
                frame(2)
                self.assertEqual(json.loads(control.recv(8192))['status'], 'TRIGGERED')
                process.stdin.write(END_OF_STREAM)
                process.stdin.close()
                process.stdin = None
                _, error = process.communicate(timeout=20)
                self.assertEqual(process.returncode, 0, error)
                packets = []
                while True:
                    packet = receiver.recv(2048)
                    packets.append(packet)
                    if packet[1] & 0x80:
                        break
                from video_injection.rtp_probe import reassemble_h264
                from video_injection.sei import extract_metadata
                metadata = extract_metadata(reassemble_h264(packets))[0]['metadata']
                events = json.loads(report_path.read_text())['events']
                self.assertIn(metadata['frame_index'], (1, 2), str(events))
                self.assertEqual(sum(event['kind'] == 'LIVE_FRAME_GATED' for event in events), metadata['frame_index'])
                self.assertEqual(sum(event['kind'] == 'LIVE_TRIGGERED' for event in events), 1)
            finally:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=5)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_RESIZE") == "1", "需要独立 Gazebo 渲染环境")
    def test_real_640x480_camera_to_rtp_decoder(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="hil-gazebo-resize-") as directory:
            temp = Path(directory)
            world = (root / "models/gazebo_video_scene/hil_city.sdf").read_text(encoding="utf-8")
            self.assertEqual(world.count("<width>1280</width>"), 1)
            world = world.replace("<width>1280</width>", "<width>640</width>")
            world = world.replace("<height>720</height>", "<height>480</height>")
            world_file = temp / "world.sdf"
            world_file.write_text(world, encoding="utf-8")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                master_port = sock.getsockname()[1]
            previous_uri = os.environ.get("GAZEBO_MASTER_URI")
            os.environ["GAZEBO_MASTER_URI"] = "http://127.0.0.1:{}".format(master_port)
            env = dict(os.environ, HIL_GAZEBO_WORLD=str(world_file))
            server = subprocess.Popen(("bash", str(root / "scripts/gazebo_video_scene.sh"), "server"),
                                      env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True)
            receiver = None
            try:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    if server.poll() is not None:
                        self.fail("隔离 Gazebo 服务提前退出")
                    with socket.socket() as sock:
                        if sock.connect_ex(("127.0.0.1", master_port)) == 0:
                            break
                    time.sleep(0.2)
                else:
                    self.fail("隔离 Gazebo 服务启动超时")
                topic = "/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image"
                with GazeboCamera(topic) as camera:
                    stamp, pixels = camera.frame(timeout=35)
                    self.assertGreater(stamp, 0)
                    self.assertEqual((camera._rgb_scaler.width, camera._rgb_scaler.height), (640, 480))
                    self.assertEqual(len(pixels), WIDTH * HEIGHT * 3)
                receiver = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
                    "--bind", "127.0.0.1", "--port", "0", "--seconds", "20", "--report", str(temp / "receiver.json"),
                    "--decode-first", "--inspect-sei", "--control-stdin"),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([receiver.stdout], [], [], 5)[0])
                port = json.loads(receiver.stdout.readline())["port"]
                sender = subprocess.run((sys.executable, "-m", "video_injection.gazebo_live_cli", "--port", str(port),
                    "--run-id", "gazebo-resize", "--seconds", "4", "--report", str(temp / "sender.json")),
                    capture_output=True, text=True, timeout=30)
                receiver.communicate(input="STOP\n", timeout=25)
                self.assertEqual(sender.returncode, 0, sender.stderr)
                self.assertEqual(receiver.returncode, 0)
                received = json.loads((temp / "receiver.json").read_text())
                self.assertEqual(received["decode"]["status"], "PROBE_DECODED")
                meta = received["sei"]["items"][0]["metadata"]
                geometry = meta["camera_geometry"]
                self.assertEqual((geometry["source_width"], geometry["source_height"]), (640, 480))
                self.assertEqual((geometry["scaled_width"], geometry["scaled_height"], geometry["pad_left"]), (960, 720, 160))
                self.assertEqual(geometry["frame_gazebo_time_ns"], meta["frame_sim_time_ns"])
                from video_injection.gazebo_ssh_cli import run_pipeline
                receiver = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
                    "--bind", "127.0.0.1", "--port", "0", "--seconds", "20", "--report", str(temp / "pipe-receiver.json"),
                    "--inspect-sei", "--control-stdin"),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([receiver.stdout], [], [], 5)[0])
                port = json.loads(receiver.stdout.readline())["port"]
                run_pipeline([sys.executable, "-m", "video_injection.gazebo_raw_cli", "--seconds", "3", "--camera-geometry"],
                    [sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin", "--port", str(port),
                     "--run-id", "gazebo-geometry-pipe", "--seconds", "20", "--report", str(temp / "pipe-sender.json")], timeout=30)
                receiver.communicate(input="STOP\n", timeout=25)
                self.assertEqual(receiver.returncode, 0)
                received = json.loads((temp / "pipe-receiver.json").read_text())
                frame = next(item for item in received["frames"] if item.get("sei", {}).get("status") == "FOUND")
                metadata = frame["sei"]["items"][0]["metadata"]
                self.assertEqual(metadata["camera_geometry"]["source_width"], 640)
                self.assertEqual(metadata["camera_geometry"]["pad_left"], 160)
                receiver = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
                    "--bind", "127.0.0.1", "--port", "0", "--seconds", "15", "--report", str(temp / "reset-receiver.json"),
                    "--inspect-sei", "--control-stdin"),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([receiver.stdout], [], [], 5)[0])
                port = json.loads(receiver.stdout.readline())["port"]
                reset_sender = subprocess.Popen((sys.executable, "-m", "video_injection.gazebo_live_cli", "--port", str(port),
                    "--run-id", "gazebo-reset", "--seconds", "8", "--fps", "5", "--report", str(temp / "reset-sender.json")),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    time.sleep(3)
                    reset = subprocess.run(("bash", str(root / "scripts/gazebo_video_scene.sh"), "world", "-w", "hil_city", "-t"),
                                           capture_output=True, text=True, timeout=10)
                    self.assertEqual(reset.returncode, 0, reset.stderr)
                    _, error = reset_sender.communicate(timeout=20)
                    self.assertEqual(reset_sender.returncode, 0, error)
                finally:
                    if reset_sender.poll() is None:
                        reset_sender.terminate()
                        reset_sender.wait(timeout=5)
                receiver.communicate(input="STOP\n", timeout=20)
                self.assertEqual(receiver.returncode, 0)
                reset_report = json.loads((temp / "reset-sender.json").read_text())
                self.assertTrue(any(event["kind"] == "GAZEBO_FRAME_TIME_REGRESSION" for event in reset_report["events"]))
                received = json.loads((temp / "reset-receiver.json").read_text())
                epochs = {item["sei"]["items"][0]["metadata"]["epoch"] for item in received["frames"]
                          if item.get("sei", {}).get("status") == "FOUND"}
                self.assertEqual(epochs, {0, 1})
            finally:
                if receiver is not None and receiver.poll() is None:
                    receiver.terminate()
                    receiver.wait(timeout=5)
                os.killpg(server.pid, signal.SIGTERM)
                server.wait(timeout=10)
                if previous_uri is None:
                    os.environ.pop("GAZEBO_MASTER_URI", None)
                else:
                    os.environ["GAZEBO_MASTER_URI"] = previous_uri

    def test_camera_resolution_is_scaled_before_downstream_processing(self):
        width, height = 320, 240
        pixels = bytes((255, 0, 0)) * (width * height)
        header = HEADER.pack(1, 0, width, height, width * 3, 3, len(pixels))
        with tempfile.TemporaryFile() as stream:
            stream.write(header + pixels)
            stream.seek(0)
            source = FrameInput(stream.fileno(), normalize_camera=True)
            try:
                stamp, scaled = source.frame()
                self.assertEqual(stamp, 1_000_000_000)
                self.assertEqual(len(scaled), WIDTH * HEIGHT * 3)
                self.assertEqual(scaled[:3], bytes((0, 0, 0)))
                center = (HEIGHT // 2 * WIDTH + WIDTH // 2) * 3
                self.assertEqual(scaled[center:center + 3], bytes((255, 0, 0)))
                with RgbToYuv420() as converter:
                    self.assertEqual(len(converter.convert(scaled)), WIDTH * HEIGHT * 3 // 2)
            finally:
                if source._rgb_scaler is not None:
                    source._rgb_scaler.close()
        with tempfile.TemporaryFile() as stream:
            stream.write(header + pixels)
            stream.seek(0)
            with self.assertRaisesRegex(ValueError, "传输帧必须是 1280×720"):
                FrameInput(stream.fileno()).frame()

    def test_camera_geometry_stream_is_bound_to_frame_and_optional(self):
        geometry = camera_geometry(640, 480, 1_000_000_000)
        raw = json.dumps(geometry).encode("utf-8")
        pixels = bytes(WIDTH * HEIGHT * 3)
        header = HEADER.pack(1, 0, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels))
        with tempfile.TemporaryFile() as stream:
            stream.write(CAMERA_GEOMETRY + len(raw).to_bytes(4, "big") + raw + header + pixels)
            stream.seek(0)
            source = FrameInput(stream.fileno())
            self.assertEqual(source.frame()[0], 1_000_000_000)
            self.assertEqual(source.geometry, geometry)
        with tempfile.TemporaryFile() as stream:
            stream.write(CAMERA_GEOMETRY + len(raw).to_bytes(4, "big") + raw + HEADER.pack(2, 0, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels)))
            stream.seek(0)
            with self.assertRaisesRegex(ValueError, "时间不一致"):
                FrameInput(stream.fileno()).frame()

    def test_external_annotation_is_bound_to_actual_frame(self):
        pixels = bytes(WIDTH * HEIGHT * 3)
        raw = annotation_bytes("tests.video_annotation_fixture:annotate", 1_000_000_000,
                               hashlib.sha256(pixels).hexdigest(), [{"label": "测试"}])
        header = HEADER.pack(1, 0, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels))
        with tempfile.TemporaryFile() as stream:
            stream.write(FRAME_ANNOTATIONS + len(raw).to_bytes(4, "big") + raw + header + pixels)
            stream.seek(0)
            source = FrameInput(stream.fileno())
            self.assertEqual(source.frame()[0], 1_000_000_000)
            self.assertEqual(source.annotations["items"], [{"label": "测试"}])
        with tempfile.TemporaryFile() as stream:
            bad = annotation_bytes("test:annotation", 1_000_000_000, "0" * 64, [{"label": "测试"}])
            stream.write(FRAME_ANNOTATIONS + len(bad).to_bytes(4, "big") + bad + header + pixels)
            stream.seek(0)
            with self.assertRaisesRegex(ValueError, "摘要不一致"):
                FrameInput(stream.fileno()).frame()
        with self.assertRaises(ValueError):
            annotation_bytes("test:annotation", 1, "0" * 64,
                             [{"label": "越界", "bounding_box": {"x": 1279, "y": 0, "width": 2, "height": 1}}])

    def test_model_observation_with_bad_receipt_hash_is_rejected(self):
        observation = {"association": "AFTER_FRAME_READ_NOT_SYNCHRONIZED", "synchronization_qualified": False,
                       "frame_gazebo_time_ns": 1, "receipt_utf8": "{}", "receipt_sha256": "invalid"}
        raw = json.dumps(observation).encode("utf-8")
        reader, writer = os.pipe()
        try:
            os.write(writer, MODEL_OBSERVATION + len(raw).to_bytes(4, "big") + raw)
            with self.assertRaisesRegex(ValueError, "不一致"):
                FrameInput(reader).frame()
        finally:
            os.close(reader)
            os.close(writer)

    def test_truncated_input_is_not_a_clean_end(self):
        reader, writer = os.pipe()
        try:
            os.write(writer, HEADER.pack(1, 0, WIDTH, HEIGHT, WIDTH * 3, 3, WIDTH * HEIGHT * 3))
            os.write(writer, b"incomplete")
            os.close(writer)
            writer = None
            with self.assertRaisesRegex(RuntimeError, "不完整"):
                FrameInput(reader).frame()
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)

    def test_empty_input_fails_and_reports_fault(self):
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "report.json"
            result = subprocess.run((sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin",
                                     "--port", "5004", "--run-id", "empty", "--report", str(report_path)),
                                    input=b"", capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(json.loads(report_path.read_text())["state"], "FAULT")

    def test_explicit_end_marker_is_clean(self):
        reader, writer = os.pipe()
        try:
            os.write(writer, END_OF_STREAM)
            with self.assertRaises(EOFError):
                FrameInput(reader).frame()
        finally:
            os.close(reader)
            os.close(writer)

    def test_pause_heartbeat_is_not_a_frame_or_end(self):
        reader, writer = os.pipe()
        try:
            os.write(writer, PAUSED_HEARTBEAT + END_OF_STREAM)
            with self.assertRaises(FrameStreamPaused):
                FrameInput(reader).frame()
            with self.assertRaises(EOFError):
                FrameInput(reader).frame()
        finally:
            os.close(reader)
            os.close(writer)

    def test_disconnect_after_complete_frame_is_fault(self):
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "report.json"
            header = HEADER.pack(1, 0, WIDTH, HEIGHT, WIDTH * 3, 3, WIDTH * HEIGHT * 3)
            result = subprocess.run((sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin",
                                     "--port", "5004", "--run-id", "disconnect", "--report", str(report_path)),
                                    input=header + bytes(WIDTH * HEIGHT * 3), capture_output=True, timeout=15)
            report = json.loads(report_path.read_text())
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(report["state"], "FAULT")
            self.assertTrue(any(event["kind"] == "LOCAL_UDP_SENT" for event in report["events"]))

    def test_pause_after_first_frame_and_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "report.json"
            length = WIDTH * HEIGHT * 3
            pixels = bytes(length)
            first = HEADER.pack(1, 0, WIDTH, HEIGHT, WIDTH * 3, 3, length)
            second = HEADER.pack(1, 34_000_000, WIDTH, HEIGHT, WIDTH * 3, 3, length)
            result = subprocess.run((sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin",
                                     "--port", "5004", "--run-id", "pause-resume", "--report", str(report_path)),
                                    input=first + pixels + PAUSED_HEARTBEAT + second + pixels + END_OF_STREAM,
                                    capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            events = json.loads(report_path.read_text())["events"]
            self.assertEqual([e["state"] for e in events if e["kind"] == "CLOCK_STATE"],
                             ["RUNNING", "PAUSED", "RUNNING"])
            self.assertEqual(sum(e["kind"] == "LOCAL_UDP_SENT" for e in events), 2)

    def test_frame_time_regression_starts_new_source_epoch(self):
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "report.json"
            length = WIDTH * HEIGHT * 3
            pixels = bytes(length)
            first = HEADER.pack(2, 0, WIDTH, HEIGHT, WIDTH * 3, 3, length)
            reset = HEADER.pack(0, 100_000_000, WIDTH, HEIGHT, WIDTH * 3, 3, length)
            next_frame = HEADER.pack(0, 140_000_000, WIDTH, HEIGHT, WIDTH * 3, 3, length)
            result = subprocess.run((sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin",
                                     "--port", "5004", "--run-id", "reset", "--fps", "25", "--report", str(report_path)),
                                    input=first + pixels + PAUSED_HEARTBEAT + reset + pixels + next_frame + pixels + END_OF_STREAM,
                                    capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            events = json.loads(report_path.read_text())["events"]
            sent = [event for event in events if event["kind"] == "LOCAL_UDP_SENT"]
            self.assertEqual([(event["epoch"], event["frame_sim_time_ns"]) for event in sent],
                             [(0, 2_000_000_000), (1, 100_000_000), (1, 140_000_000)])
            regressions = [event for event in events if event["kind"] == "GAZEBO_FRAME_TIME_REGRESSION"]
            self.assertEqual(len(regressions), 1)
            self.assertEqual(regressions[0]["association"], "SOURCE_ONLY_RESET_NOT_VERIFIED")
            self.assertTrue(any(event["kind"] == "CLOCK_EPOCH_RESET" for event in events))

    def test_sampled_epoch_change_at_same_timestamp_resets_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            pixels = bytes(WIDTH * HEIGHT * 3)
            def frame(epoch):
                state = {"source": "GAZEBO_WORLD_UPDATE_END_DIAGNOSTIC", "entity": "carrier", "frame": "GAZEBO_WORLD",
                         "frame_sim_time_ns": 1_000_000_000, "state_sim_time_ns": 1_000_000_000,
                         "state": [0] * 13, "synchronization_qualified": False, "source_epoch": epoch}
                data = json.dumps(state).encode()
                return (GAZEBO_SAMPLED_STATE + len(data).to_bytes(4, 'big') + data +
                        HEADER.pack(1, 0, WIDTH, HEIGHT, WIDTH * 3, 3, len(pixels)) + pixels)
            result = subprocess.run((sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin",
                "--port", "5004", "--run-id", "epoch-reset", "--fps", "25", "--report", str(report)),
                input=frame(4) + frame(5) + END_OF_STREAM, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            events = json.loads(report.read_text())["events"]
            self.assertEqual([e["epoch"] for e in events if e["kind"] == "LOCAL_UDP_SENT"], [0, 1])
            self.assertTrue(any(e["kind"] == "GAZEBO_SOURCE_EPOCH_CHANGED" for e in events))

    def test_conversion_of_black_frame(self):
        with RgbToYuv420() as converter:
            result = converter.convert(bytes(WIDTH * HEIGHT * 3))
        self.assertEqual(len(result), WIDTH * HEIGHT * 3 // 2)
        self.assertEqual(result[0], 16)
        self.assertEqual(result[WIDTH * HEIGHT], 128)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_rendered_frames_reach_loopback_decoder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receiver = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
                "--bind", "127.0.0.1", "--port", "0", "--seconds", "12", "--report", str(root / "receiver.json"),
                "--decode-first", "--inspect-sei", "--control-stdin"),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([receiver.stdout], [], [], 5)[0])
                port = json.loads(receiver.stdout.readline())["port"]
                sender = subprocess.run((sys.executable, "-m", "video_injection.gazebo_live_cli", "--port", str(port),
                    "--run-id", "gazebo-loopback", "--seconds", "4", "--report", str(root / "sender.json")),
                    capture_output=True, text=True, timeout=25)
                receiver.communicate(input="STOP\n", timeout=25)
                self.assertEqual(sender.returncode, 0, sender.stderr)
                self.assertEqual(receiver.returncode, 0)
                sent = json.loads((root / "sender.json").read_text())
                observed = json.loads((root / "receiver.json").read_text())
                self.assertEqual(sent["model_time_source"], "GAZEBO_SIM_TIME_NOT_MODEL")
                self.assertGreater(sum(e["kind"] == "LOCAL_UDP_SENT" for e in sent["events"]), 0)
                self.assertEqual(observed["decode"]["status"], "PROBE_DECODED")
                metadata = observed["sei"]["items"][0]["metadata"]
                self.assertEqual(metadata["clock_source"], "GAZEBO_SIM_TIME_NOT_MODEL")
            finally:
                if receiver.poll() is None:
                    receiver.terminate()
                    receiver.wait(timeout=5)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_raw_stream_to_rtp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            probe = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
                "--bind", "127.0.0.1", "--port", "0", "--seconds", "15", "--report", str(root / "receiver.json"),
                "--decode-first", "--inspect-sei", "--control-stdin"), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            raw = None
            try:
                self.assertTrue(select.select([probe.stdout], [], [], 5)[0])
                port = json.loads(probe.stdout.readline())["port"]
                raw = subprocess.Popen((sys.executable, "-m", "video_injection.gazebo_raw_cli", "--seconds", "3"),
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                live = subprocess.run((sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin",
                    "--port", str(port), "--run-id", "gazebo-pipe", "--seconds", "15",
                    "--report", str(root / "sender.json")), stdin=raw.stdout, capture_output=True, text=True, timeout=30)
                raw.stdout.close()
                raw_error = raw.stderr.read().decode("utf-8", errors="replace")
                raw.stderr.close()
                raw.wait(timeout=5)
                probe.communicate(input="STOP\n", timeout=25)
                self.assertEqual(raw.returncode, 0, raw_error)
                self.assertEqual(live.returncode, 0, live.stderr)
                observed = json.loads((root / "receiver.json").read_text())
                report = json.loads((root / "sender.json").read_text())
                self.assertEqual(observed["decode"]["status"], "PROBE_DECODED")
                self.assertEqual(report["model_time_source"], "GAZEBO_SIM_TIME_NOT_MODEL")
                self.assertGreater(sum(e["kind"] == "LOCAL_UDP_SENT" for e in report["events"]), 0)
            finally:
                for process in (raw, probe):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        process.wait(timeout=5)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_slow_reader_does_not_block_new_subscriber(self):
        topic = "/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image"
        with GazeboCamera(topic) as slow:
            slow.frame()
            time.sleep(3)
            with GazeboCamera(topic) as fresh:
                fresh_time, _ = fresh.frame()
            slow.frame()  # 已写入管道、无法撤回的帧。
            recovered_time, _ = slow.frame()
            self.assertGreaterEqual(recovered_time, fresh_time - 1_000_000_000)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_model_pause_gates_real_camera_frames(self):
        from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
        from video_injection.model_clock import CcoreModelClock
        root = Path(__file__).resolve().parents[1]
        contract = root / "artifacts/z_mission/model/hil_contract.json"
        with tempfile.TemporaryDirectory() as directory:
            core = LocalCcore(root / "artifacts/z_mission/bin/quadrotor_hil_rt", contract,
                              fixture(root / "docs/interfaces/baseline", 3), Path(directory))
            source = None
            try:
                core.start()
                clock = CcoreModelClock(("127.0.0.1", core.command_port))
                self.assertTrue(core.client.exchange({"request_id": "gate-test-pause", "cmd": "pause", "params": {}})["accepted"])
                deadline = time.monotonic() + 2
                while clock.read().lifecycle != "PAUSED" and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(clock.read().lifecycle, "PAUSED")
                source = subprocess.Popen((sys.executable, "-m", "video_injection.gazebo_raw_cli", "--seconds", "4",
                                           "--model-port", str(core.command_port)), stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE)
                reader = FrameInput(source.stdout.fileno())
                with self.assertRaises(FrameStreamPaused):
                    reader.frame()
                self.assertTrue(core.client.exchange({"request_id": "gate-test-resume", "cmd": "resume", "params": {}})["accepted"])
                received = 0
                observations = []
                while True:
                    try:
                        stamp, _ = reader.frame()
                        observation = reader.model_observation
                        self.assertEqual(observation["frame_gazebo_time_ns"], stamp)
                        self.assertFalse(observation["synchronization_qualified"])
                        self.assertEqual(hashlib.sha256(observation["receipt_utf8"].encode()).hexdigest(),
                                         observation["receipt_sha256"])
                        observations.append(observation["model_step"])
                        received += 1
                    except FrameStreamPaused:
                        continue
                    except EOFError:
                        break
                source.wait(timeout=5)
                error = source.stderr.read().decode("utf-8", errors="replace")
                source.stdout.close()
                source.stderr.close()
                self.assertEqual(source.returncode, 0, error)
                self.assertGreater(received, 0)
                self.assertEqual(observations, sorted(observations))
                self.assertIn("模型暂停门控丢弃", error)
            finally:
                if source is not None and source.poll() is None:
                    source.terminate()
                    source.wait(timeout=5)
                core.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_long_pause_then_resume_on_real_stream(self):
        from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
        from video_injection.model_clock import CcoreModelClock
        root = Path(__file__).resolve().parents[1]
        contract = root / "artifacts/z_mission/model/hil_contract.json"
        with tempfile.TemporaryDirectory() as directory:
            core = LocalCcore(root / "artifacts/z_mission/bin/quadrotor_hil_rt", contract,
                              fixture(root / "docs/interfaces/baseline", 3), Path(directory))
            source = receiver = None
            try:
                core.start()
                clock = CcoreModelClock(("127.0.0.1", core.command_port))
                self.assertTrue(core.client.exchange({"request_id": "long-pause", "cmd": "pause", "params": {}})["accepted"])
                deadline = time.monotonic() + 2
                while clock.read().lifecycle != "PAUSED" and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(clock.read().lifecycle, "PAUSED")
                report = Path(directory) / "receiver.json"
                source = subprocess.Popen((sys.executable, "-m", "video_injection.gazebo_raw_cli", "--seconds", "16",
                                           "--model-port", str(core.command_port)), stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE)
                receiver = subprocess.Popen((sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin",
                    "--port", "5004", "--run-id", "long-pause", "--seconds", "25", "--report", str(report)),
                    stdin=source.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                source.stdout.close()
                time.sleep(11.5)
                self.assertIsNone(receiver.poll(), "暂停超过旧超时时间后接收端仍应存活")
                self.assertTrue(core.client.exchange({"request_id": "long-resume", "cmd": "resume", "params": {}})["accepted"])
                receiver_out, receiver_error = receiver.communicate(timeout=20)
                source_error = source.stderr.read()
                source.stderr.close()
                source.wait(timeout=5)
                self.assertEqual(source.returncode, 0, source_error.decode(errors="replace"))
                self.assertEqual(receiver.returncode, 0, receiver_error.decode(errors="replace"))
                data = json.loads(report.read_text())
                events = [event["kind"] for event in data["events"]]
                self.assertIn("SOURCE_PAUSED", events)
                self.assertIn("SOURCE_RESUMED", events)
                self.assertIn("LOCAL_UDP_SENT", events)
            finally:
                for process in (receiver, source):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        process.wait(timeout=5)
                core.close()


if __name__ == "__main__":
    unittest.main()
