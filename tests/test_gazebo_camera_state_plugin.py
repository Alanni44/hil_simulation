"""隔离 Gazebo 实测相机回调、世界状态读取和图像时间戳。"""

import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import select
import socket
import subprocess
import tempfile
import threading
import sys
import time
import unittest
import uuid

from video_injection.gazebo_camera import GazeboCamera
from video_injection.rtp_probe import RtpFrameTracker


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_STATE_PLUGIN"), "需要已构建的隔离相机状态插件")
class GazeboCameraStatePluginTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('HIL_TEST_GAZEBO_FIXED_WING') == '1', '需要固定翼生成代码与 Gazebo')
    def test_fixed_wing_paired_video_and_model_state(self):
        plugin = Path(os.environ['HIL_TEST_GAZEBO_STATE_PLUGIN']).resolve()
        launcher = str(ROOT / 'scripts/gazebo_video_scene.sh')
        with tempfile.TemporaryDirectory(prefix='hil-fixed-wing-paired-') as directory:
            root = Path(directory)
            adapter, world = root / 'fixed-wing.so', root / 'world.sdf'
            subprocess.run(('bash', str(ROOT / 'scripts/build_gazebo_fixed_wing_adapter.sh'), str(adapter)),
                           check=True, capture_output=True, timeout=30)
            subprocess.run((sys.executable, str(ROOT / 'scripts/prepare_gazebo_model_scene.py'),
                            '--output', str(world), '--plugin', str(plugin), '--model-adapter', str(adapter),
                            '--initial-input', '0.8', '0', '0', '0'), check=True, capture_output=True, timeout=10)
            with socket.socket() as reserve:
                reserve.bind(('127.0.0.1', 0))
                port = reserve.getsockname()[1]
            uri = 'http://127.0.0.1:{}'.format(port)
            env = dict(os.environ, GAZEBO_MASTER_URI=uri, HIL_GAZEBO_WORLD=str(world),
                       HIL_GAZEBO_EXTRA_PLUGIN_PATH=str(plugin.parent))
            server_log = (root / 'gazebo.log').open('w+')
            server = subprocess.Popen(('bash', launcher, 'server'), env=env, stdout=server_log,
                                      stderr=subprocess.STDOUT, start_new_session=True)
            previous = os.environ.get('GAZEBO_MASTER_URI')
            os.environ['GAZEBO_MASTER_URI'] = uri
            try:
                topic = '/gazebo/hil_city/hil/camera_paired_diagnostic'
                deadline = time.monotonic() + 35
                while time.monotonic() < deadline:
                    self.assertIsNone(server.poll(), 'Gazebo 提前退出')
                    listed = subprocess.run(('bash', launcher, 'topic', '-l'), env=env,
                                            capture_output=True, text=True, timeout=5)
                    if topic in listed.stdout:
                        break
                    time.sleep(0.5)
                else:
                    self.fail('固定翼成对相机话题未就绪')
                with GazeboCamera(topic, paired_entity='camera_carrier') as camera:
                    frames = []
                    for _ in range(3):
                        stamp, rgb = camera.frame(timeout=20)
                        state = camera.sampled_state
                        model = state['model']
                        self.assertEqual(model['name'], 'fixed_wing_hil')
                        self.assertEqual(model['schema'], 'NED_FRD_MOTION13_V1')
                        self.assertEqual(model['input_schema'], 'FIXED_WING_AXIS_COMMAND_4_V1')
                        self.assertEqual(model['origin_ns'] + model['step'] * 1_000_000, stamp)
                        self.assertEqual(state['state_sim_time_ns'], stamp)
                        self.assertEqual(len(model['state']), 13)
                        self.assertEqual(len(rgb), 1280 * 720 * 3)
                        self.assertAlmostEqual(state['state'][0], -166 + model['state'][1], places=5)
                        self.assertAlmostEqual(state['state'][1], -166 + model['state'][0], places=5)
                        self.assertAlmostEqual(state['state'][2], 24 - model['state'][2], places=5)
                        frames.append((stamp, model['step']))
                    self.assertGreater(frames[-1][1], frames[0][1])
                    print('固定翼同消息图像与模型仿真步：{}'.format(frames), flush=True)
                if os.environ.get('HIL_TEST_GAZEBO_NETWORK_CONFIG'):
                    network = json.loads(os.environ['HIL_TEST_GAZEBO_NETWORK_CONFIG'])
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                        receiver.bind((network['destination'], 0))
                        receiver.settimeout(0.2)
                        tracker = RtpFrameTracker(inspect_sei=True)
                        stop = threading.Event()
                        def collect():
                            while not stop.is_set():
                                try:
                                    tracker.feed(receiver.recv(65535), time.monotonic_ns())
                                except socket.timeout:
                                    continue
                        thread = threading.Thread(target=collect)
                        thread.start()
                        remote_report = network['remote_dir'] + '/fixed-wing-paired-' + uuid.uuid4().hex + '.json'
                        command = [sys.executable, '-m', 'video_injection.gazebo_ssh_cli']
                        for key in ('ssh_target', 'control_socket', 'remote_dir', 'remote_python', 'source', 'destination', 'interface'):
                            command.extend(('--' + key.replace('_', '-'), network[key]))
                        command += ['--remote-report', remote_report, '--port', str(receiver.getsockname()[1]),
                                    '--run-id', 'FIXED-WING-PAIRED', '--fps', '5', '--seconds', '5',
                                    '--paired-state-topic', topic, '--sampled-state-entity', 'camera_carrier',
                                    '--sampled-state-model']
                        try:
                            sender = subprocess.run(command, env=env, capture_output=True, text=True, timeout=45)
                        finally:
                            stop.set()
                            thread.join(timeout=3)
                        self.assertEqual(sender.returncode, 0, sender.stderr)
                        tracker.finish()
                        metadata = [frame['sei']['items'][0]['metadata'] for frame in tracker.frames
                                    if frame['sei']['status'] == 'FOUND']
                        self.assertGreater(len(metadata), 0)
                        for item in metadata:
                            state = item['gazebo_sampled_state']
                            self.assertEqual(state['model']['name'], 'fixed_wing_hil')
                            self.assertEqual(state['model']['origin_ns'] + state['model']['step'] * 1_000_000,
                                             item['frame_sim_time_ns'])
                        print('固定翼双机收到 {} 帧；注入机报告 {}'.format(len(metadata), remote_report), flush=True)
                    if os.environ.get('HIL_TEST_FIXED_SIMULINK') == '1':
                        change = subprocess.run(('bash', launcher, 'write-model-input',
                            '/gazebo/hil_city/hil/model_adapter_input', 'FIXED_WING_AXIS_COMMAND_4_V1',
                            '1', '0.6', '0.1', '-0.1', '0'), env=env, capture_output=True, text=True, timeout=15)
                        self.assertEqual(change.returncode, 0, change.stderr)
                        self.assertIn(' APPLIED ', change.stdout)
                        applied = int(change.stdout.split()[-1])
                        paused = subprocess.run(('bash', launcher, 'world', '-w', 'hil_city', '-p', '1'),
                                                env=env, capture_output=True, text=True, timeout=10)
                        self.assertEqual(paused.returncode, 0, paused.stderr)
                        with socket.socket() as reserve:
                            reserve.bind(('127.0.0.1', 0))
                            sink_port = reserve.getsockname()[1]
                        ready, result_file = root / 'matlab.ready', root / 'matlab.json'
                        command = ("try; addpath('{}'); test_hil_video_simulink_stream({},'{}','{}',"
                                   "false,false,32,4096,'FIXED-WING-SIMULINK',true,true,"
                                   "'fixed_wing_hil','FIXED_WING_AXIS_COMMAND_4_V1'); "
                                   "catch e; disp(getReport(e)); exit(1); end; exit(0)").format(
                                       ROOT / 'matlab_scripts', sink_port, ready, result_file)
                        log_path = root / 'matlab.log'
                        with log_path.open('w') as log:
                            matlab = subprocess.Popen(('matlab', '-nodisplay', '-nosplash', '-nodesktop', '-r', command),
                                                      stdout=log, stderr=subprocess.STDOUT)
                            target = None
                            try:
                                deadline = time.monotonic() + 120
                                while not ready.exists():
                                    if matlab.poll() is not None or time.monotonic() >= deadline:
                                        self.fail('固定翼 Simulink 未就绪：' + log_path.read_text(errors='replace')[-4000:])
                                    time.sleep(0.1)
                                target = subprocess.Popen((sys.executable, '-u', '-m', 'video_injection.target_receiver_cli',
                                    '--bind', network['destination'], '--port', '0', '--sink-host', '127.0.0.1',
                                    '--sink-port', str(sink_port), '--run-id', 'FIXED-WING-SIMULINK', '--seconds', '15',
                                    '--decoder', 'native57', '--report', str(root / 'receiver.json')),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                                self.assertTrue(select.select([target.stdout], [], [], 10)[0])
                                target_address = json.loads(target.stdout.readline())['bind']
                                resumed = subprocess.run(('bash', launcher, 'world', '-w', 'hil_city', '-p', '0'),
                                                         env=env, capture_output=True, text=True, timeout=10)
                                self.assertEqual(resumed.returncode, 0, resumed.stderr)
                                remote_report = network['remote_dir'] + '/fixed-wing-simulink-' + uuid.uuid4().hex + '.json'
                                sender_command = [sys.executable, '-m', 'video_injection.gazebo_ssh_cli']
                                for key in ('ssh_target', 'control_socket', 'remote_dir', 'remote_python', 'source', 'destination', 'interface'):
                                    sender_command.extend(('--' + key.replace('_', '-'), network[key]))
                                sender_command += ['--remote-report', remote_report, '--port', str(target_address[1]),
                                    '--run-id', 'FIXED-WING-SIMULINK', '--fps', '5', '--seconds', '3',
                                    '--paired-state-topic', topic, '--sampled-state-entity', 'camera_carrier', '--sampled-state-model']
                                sender_result = subprocess.run(sender_command, env=env, capture_output=True, text=True, timeout=40)
                                if sender_result.returncode:
                                    server_log.flush()
                                    server_log.seek(0)
                                    self.fail('发送失败：{}\nGazebo 退出状态：{}\nGazebo 日志：{}'.format(
                                        sender_result.stderr, server.poll(), server_log.read()[-6000:]))
                                self.assertEqual(matlab.wait(timeout=50), 0, log_path.read_text(errors='replace')[-4000:])
                                result = json.loads(result_file.read_text())
                                self.assertTrue(result['gazebo_model_valid'])
                                self.assertTrue(result['gazebo_input_valid'])
                                self.assertEqual(result['gazebo_input_sequence'], 1)
                                self.assertEqual(result['gazebo_input_step'], applied)
                                self.assertEqual(result['gazebo_model_time_ns'], result['sim_time_ns'])
                                metadata = json.loads(result['sei_json'])
                                self.assertEqual(result['gazebo_model_state'], metadata['gazebo_sampled_state']['model']['state'])
                                print('固定翼输入序号 1 生效步 {}，Simulink 图像和状态已接收；注入机报告 {}'.format(
                                    applied, remote_report), flush=True)
                                if os.environ.get('HIL_TEST_FIXED_DIVERGENCE') == '1':
                                    deadline = time.monotonic() + 50
                                    while time.monotonic() < deadline:
                                        server_log.flush()
                                        server_log.seek(0)
                                        if '隔离模型位姿或状态无效' in server_log.read():
                                            break
                                        self.assertIsNone(server.poll(), '保护触发前 Gazebo 已退出')
                                        time.sleep(0.2)
                                    else:
                                        self.fail('指定时间内未观察到固定翼状态发散')
                                    time.sleep(2)
                                    self.assertIsNone(server.poll(), '模型异常后 Gazebo 退出')
                                    failed_source = subprocess.run((sys.executable, '-m', 'video_injection.gazebo_raw_cli',
                                        '--paired-state-topic', topic, '--sampled-state-entity', 'camera_carrier',
                                        '--sampled-state-model', '--seconds', '5'), env=env,
                                        capture_output=True, timeout=30)
                                    self.assertEqual(failed_source.returncode, 1)
                                    self.assertIn('隔离模型状态异常'.encode(), failed_source.stderr)
                                    print('模型发散后 Gazebo 仍在运行，要求模型状态的发送源明确报错', flush=True)
                                    if os.environ.get('HIL_TEST_FAULT_MANAGEMENT') == '1':
                                        from urllib.request import Request, urlopen
                                        from video_injection.management_http import VideoManagementServer
                                        management = VideoManagementServer(root / 'management.sqlite')
                                        management_thread = management.serve_in_thread()
                                        base = 'http://{}:{}'.format(*management.address)
                                        def request(path, payload=None):
                                            body = None if payload is None else json.dumps(payload).encode()
                                            headers = {} if body is None else {'Content-Type': 'application/json'}
                                            with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                                                return json.load(response)
                                        try:
                                            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve:
                                                reserve.bind((network['destination'], 0))
                                                port = reserve.getsockname()[1]
                                            payload = dict(network, port=port, run_id='FIXED-WING-FAULT',
                                                model_port=None, topic=topic, seconds=10, fps=5, acknowledge=True,
                                                sampled_state={'topic': topic, 'paired_topic': topic,
                                                               'entity': 'camera_carrier', 'include_model': True})
                                            run_id = request('/api/video/gazebo-runs', payload)['gazebo_run_id']
                                            deadline = time.monotonic() + 40
                                            saw_live_output = False
                                            while time.monotonic() < deadline:
                                                run = request('/api/video/gazebo-runs/' + run_id)
                                                if run['state'] == 'RUNNING' and run.get('output'):
                                                    saw_live_output = True
                                                if run['state'] not in ('RUNNING', 'COLLECTING', 'STOPPING'):
                                                    break
                                                time.sleep(0.1)
                                            self.assertEqual(run['state'], 'FAILED', run)
                                            self.assertTrue(saw_live_output, run)
                                            self.assertIn('隔离模型状态异常', run['output'])
                                            self.assertEqual(run['sender_report'], 'SAVED', run)
                                            report = request('/api/video/gazebo-reports/' + run_id + '/sender')
                                            self.assertEqual(report['run_id'], payload['run_id'])
                                            print('管理接口实时日志及失败后注入机报告已验证', flush=True)
                                        finally:
                                            management.close()
                                            management_thread.join(timeout=5)
                            finally:
                                for process in (target, matlab):
                                    if process is not None and process.poll() is None:
                                        process.terminate()
                                    if process is not None:
                                        process.communicate(timeout=10)
            finally:
                if previous is None:
                    os.environ.pop('GAZEBO_MASTER_URI', None)
                else:
                    os.environ['GAZEBO_MASTER_URI'] = previous
                if server.poll() is None:
                    os.killpg(server.pid, signal.SIGTERM)
                    server.wait(timeout=10)
                server_log.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_MODEL_ADAPTER"), "需要隔离模型适配器")
    def test_model_reinitializes_on_real_world_time_reset(self):
        plugin = Path(os.environ["HIL_TEST_GAZEBO_STATE_PLUGIN"]).resolve()
        adapter = Path(os.environ["HIL_TEST_GAZEBO_MODEL_ADAPTER"]).resolve()
        launcher = str(ROOT / "scripts/gazebo_video_scene.sh")
        with tempfile.TemporaryDirectory(prefix="hil-model-reset-world-") as directory:
            world = Path(directory) / "world.sdf"
            prepared = subprocess.run((sys.executable, str(ROOT / "scripts/prepare_gazebo_model_scene.py"),
                "--output", str(world), "--plugin", str(plugin), "--model-adapter", str(adapter),
                "--initial-input", "1", "1", "1", "1"), capture_output=True, text=True, timeout=10)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                port = reserve.getsockname()[1]
            uri = "http://127.0.0.1:{}".format(port)
            env = dict(os.environ, GAZEBO_MASTER_URI=uri, HIL_GAZEBO_WORLD=str(world),
                       HIL_GAZEBO_EXTRA_PLUGIN_PATH=str(plugin.parent))
            server = subprocess.Popen(("bash", launcher, "server"), env=env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)
            previous = os.environ.get("GAZEBO_MASTER_URI")
            os.environ["GAZEBO_MASTER_URI"] = uri
            source = sender = None
            try:
                topic = "/gazebo/hil_city/hil/camera_paired_diagnostic"
                deadline = time.monotonic() + 35
                while time.monotonic() < deadline:
                    self.assertIsNone(server.poll(), "Gazebo 提前退出")
                    result = subprocess.run(("bash", launcher, "topic", "-l"), env=env,
                                            capture_output=True, text=True, timeout=5)
                    if topic in result.stdout:
                        break
                    time.sleep(0.5)
                else:
                    self.fail("成对话题未就绪")
                with GazeboCamera(topic, paired_entity="camera_carrier") as camera:
                    before_stamp, _ = camera.frame(timeout=30)
                    before_model = camera.sampled_state["model"]
                    self.assertGreater(before_model["step"], 1)
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                        network = (json.loads(os.environ["HIL_TEST_GAZEBO_NETWORK_CONFIG"])
                                   if os.environ.get("HIL_TEST_GAZEBO_NETWORK_CONFIG") else None)
                        receiver.bind((network["destination"] if network else "127.0.0.1", 0))
                        receiver.settimeout(0.2)
                        tracker = RtpFrameTracker(inspect_sei=True)
                        received_first, stop_receiver = threading.Event(), threading.Event()
                        def collect_packets():
                            while not stop_receiver.is_set():
                                try:
                                    packet = receiver.recv(65535)
                                except socket.timeout:
                                    continue
                                tracker.feed(packet, time.monotonic_ns())
                                received_first.set()
                        packet_thread = threading.Thread(target=collect_packets, daemon=True)
                        packet_thread.start()
                        report = Path(directory) / "sender.json"
                        if network:
                            import uuid
                            remote_report = network["remote_dir"] + "/reset-paired-" + uuid.uuid4().hex + ".json"
                            command = [sys.executable, "-m", "video_injection.gazebo_ssh_cli"]
                            for key in ("ssh_target", "control_socket", "remote_dir", "remote_python", "source", "destination", "interface"):
                                command.extend(("--" + key.replace("_", "-"), network[key]))
                            command += ["--remote-report", remote_report, "--port", str(receiver.getsockname()[1]),
                                "--run-id", "MODEL-RESET", "--fps", "5", "--seconds", "12",
                                "--paired-state-topic", topic, "--sampled-state-entity", "camera_carrier", "--sampled-state-model"]
                            sender = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                        else:
                            source = subprocess.Popen((sys.executable, "-m", "video_injection.gazebo_raw_cli",
                                "--paired-state-topic", topic, "--sampled-state-entity", "camera_carrier",
                                "--sampled-state-model", "--seconds", "12"), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
                            sender = subprocess.Popen((sys.executable, "-m", "video_injection.gazebo_live_cli",
                                "--input-stdin", "--port", str(receiver.getsockname()[1]), "--run-id", "MODEL-RESET",
                                "--fps", "5", "--seconds", "20", "--report", str(report)), env=env,
                                stdin=source.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                            source.stdout.close()
                        self.assertTrue(received_first.wait(20), "未收到重置前的视频")
                        before_stamp, _ = camera.frame(timeout=15)
                        before_model = camera.sampled_state["model"]
                        reset = subprocess.run(("bash", launcher, "world", "-w", "hil_city", "-t"),
                                               env=env, capture_output=True, text=True, timeout=10)
                        self.assertEqual(reset.returncode, 0, reset.stderr)
                        deadline = time.monotonic() + 20
                        while time.monotonic() < deadline:
                            stamp, _ = camera.frame(timeout=15)
                            model = camera.sampled_state.get("model")
                            if stamp < before_stamp and model is not None:
                                break
                        else:
                            self.fail("重置后未恢复带模型状态的相机帧")
                        _, error = sender.communicate(timeout=25)
                        self.assertEqual(sender.returncode, 0, error.decode(errors="replace"))
                        stop_receiver.set()
                        packet_thread.join(timeout=3)
                        tracker.finish()
                        if network:
                            ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-S", network["control_socket"], network["ssh_target"]]
                            fetched = subprocess.run(ssh + ["head -c 16777217 -- " + remote_report],
                                                     capture_output=True, check=True, timeout=10)
                            events = json.loads(fetched.stdout)["events"]
                            kind = "NETWORK_UDP_SENT"
                            print("注入机跨重置报告：" + remote_report, flush=True)
                        else:
                            source_error = source.stderr.read().decode(errors="replace")
                            self.assertEqual(source.wait(timeout=5), 0, source_error)
                            source.stderr.close()
                            events = json.loads(report.read_text())["events"]
                            kind = "LOCAL_UDP_SENT"
                        sent_epochs = {event["epoch"] for event in events if event["kind"] == kind}
                        self.assertEqual(sent_epochs, {0, 1})
                        received_metadata = [frame["sei"]["items"][0]["metadata"] for frame in tracker.frames
                                             if frame["sei"]["status"] == "FOUND"]
                        self.assertEqual({item["epoch"] for item in received_metadata}, {0, 1})
                        self.assertEqual({item["gazebo_sampled_state"]["source_epoch"] for item in received_metadata}, {0, 1})
                    self.assertEqual(model["origin_ns"] + model["step"] * 1_000_000, stamp)
                    self.assertLess(model["step"], before_model["step"])
                    self.assertEqual(model["input_sequence"], 0)
            finally:
                for process in (sender, source):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        process.wait(timeout=5)
                if previous is None:
                    os.environ.pop("GAZEBO_MASTER_URI", None)
                else:
                    os.environ["GAZEBO_MASTER_URI"] = previous
                os.killpg(server.pid, signal.SIGTERM)
                server.wait(timeout=10)

    def test_camera_callback_timing_against_actual_frames(self):
        plugin = Path(os.environ["HIL_TEST_GAZEBO_STATE_PLUGIN"]).resolve()
        with tempfile.TemporaryDirectory(prefix="hil-camera-state-world-") as directory:
            model_adapter = os.environ.get("HIL_TEST_GAZEBO_MODEL_ADAPTER")
            path = Path(directory) / "world.sdf"
            scene_command = [sys.executable, str(ROOT / "scripts/prepare_gazebo_model_scene.py"), "--output", str(path),
                             "--plugin", str(plugin)]
            if model_adapter:
                scene_command += ["--model-adapter", str(Path(model_adapter).resolve()), "--initial-input", "1", "1", "1", "1"]
            prepared = subprocess.run(scene_command, capture_output=True, text=True, timeout=10)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            self.assertEqual(json.loads(prepared.stdout)["world"], str(path))
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                port = reserve.getsockname()[1]
            uri = "http://127.0.0.1:{}".format(port)
            env = dict(os.environ, GAZEBO_MASTER_URI=uri, HIL_GAZEBO_WORLD=str(path),
                       HIL_GAZEBO_EXTRA_PLUGIN_PATH=str(plugin.parent))
            launcher = str(ROOT / "scripts/gazebo_video_scene.sh")
            server = subprocess.Popen(("bash", launcher, "server"), env=env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)
            echo = None
            receiver = None
            matlab = None
            previous = os.environ.get("GAZEBO_MASTER_URI")
            os.environ["GAZEBO_MASTER_URI"] = uri
            try:
                topic = "/gazebo/hil_city/hil/camera_sampled_state"
                deadline = time.monotonic() + 35
                while time.monotonic() < deadline:
                    self.assertIsNone(server.poll(), "隔离 Gazebo 提前退出")
                    listed = subprocess.run(("bash", launcher, "topic", "-l"), env=env, capture_output=True,
                                            text=True, timeout=5)
                    if topic in listed.stdout:
                        break
                    time.sleep(0.5)
                else:
                    self.fail("插件话题未出现：" + listed.stderr)
                echo = subprocess.Popen(("bash", launcher, "topic", "-e", topic, "-d", "6"),
                                        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                stamps = []
                with GazeboCamera("/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image") as reader:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        stamp, _ = reader.frame(timeout=15)
                        stamps.append(stamp)
                output, error = echo.communicate(timeout=15)
                self.assertEqual(echo.returncode, 0, error)
                samples = [json.loads(json.loads('"' + raw + '"')) for raw in re.findall(r'^data: "(.*)"$', output, re.M)]
                self.assertGreater(len(stamps), 0)
                self.assertGreater(len(samples), 0, output[:1000])
                def ns(sample, prefix):
                    return sample[prefix + "_sec"] * 1_000_000_000 + sample[prefix + "_nsec"]
                camera_times = set(stamps)
                image_match = sum(ns(sample, "image") in camera_times for sample in samples)
                same_time = sum(ns(sample, "image") == ns(sample, "before") == ns(sample, "after") for sample in samples)
                history = sum(bool(sample["history_match"]) for sample in samples)
                self.assertGreater(history, 0, "相机时间没有对应的世界步状态")
                for sample in samples:
                    if sample["history_match"]:
                        self.assertEqual(ns(sample, "history"), ns(sample, "image"))
                        self.assertEqual(len(sample["history_position"]), 3)
                        self.assertEqual(len(sample["history_orientation_wxyz"]), 4)
                        self.assertEqual(len(sample["history_linear_world"]), 3)
                        self.assertEqual(len(sample["history_angular_world"]), 3)
                        if model_adapter:
                            self.assertTrue(sample["model_valid"], sample)
                            self.assertEqual(sample["model_name"], "quadrotor_hil")
                            self.assertEqual(sample["model_schema"], "NED_FRD_MOTION13_V1")
                            self.assertEqual(len(sample["model_state"]), 13)
                            self.assertEqual(sample["model_origin_ns"] + sample["model_step"] * 1_000_000,
                                             ns(sample, "image"))
                            self.assertAlmostEqual(sample["history_position"][0], -166 + sample["model_state"][1], places=5)
                            self.assertAlmostEqual(sample["history_position"][1], -166 + sample["model_state"][0], places=5)
                            self.assertAlmostEqual(sample["history_position"][2], 24 - sample["model_state"][2], places=5)
                if model_adapter:
                    modeled = [sample for sample in samples if sample["history_match"] and sample["model_valid"]]
                    self.assertGreater(len(modeled), 1)
                    self.assertGreater(modeled[-1]["model_step"], modeled[0]["model_step"])
                    self.assertGreater(abs(modeled[-1]["model_state"][2] - modeled[0]["model_state"][2]), 0.01)
                print("相机帧 {}，插件状态 {}，图像时间交集 {}，当前读取同时间 {}，历史精确匹配 {}".format(
                    len(stamps), len(samples), image_match, same_time, history), flush=True)
                if os.environ.get("HIL_TEST_GAZEBO_PAIRED") == "1":
                    original, paired_images, errors = {}, {}, []
                    def collect(reader, dest, deadline):
                        try:
                            while time.monotonic() < deadline:
                                stamp, pixels = reader.frame(timeout=8)
                                dest[stamp] = hashlib.sha256(pixels).hexdigest()
                        except Exception as exc:
                            errors.append(str(exc))
                    with GazeboCamera("/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image") as ordinary, \
                            GazeboCamera("/gazebo/hil_city/hil/camera_paired_diagnostic", paired_entity="camera_carrier") as paired_camera:
                        deadline = time.monotonic() + 3
                        workers = [threading.Thread(target=collect, args=(ordinary, original, deadline)),
                                   threading.Thread(target=collect, args=(paired_camera, paired_images, deadline))]
                        for worker in workers: worker.start()
                        for worker in workers: worker.join(timeout=12)
                        self.assertFalse(any(worker.is_alive() for worker in workers), "图像采集线程未结束")
                    self.assertFalse(errors, errors)
                    common = original.keys() & paired_images.keys()
                    self.assertTrue(common, "普通图像与成对图像没有相同时间戳")
                    self.assertTrue(all(original[stamp] == paired_images[stamp] for stamp in common),
                                    "相同时间戳的成对图像与 Gazebo 原图不一致")
                    print("成对图像与 Gazebo 原图像素摘要一致：{} 帧".format(len(common)), flush=True)
                if model_adapter:
                    echo = subprocess.Popen(("bash", launcher, "topic", "-e", topic, "-d", "4"),
                                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    command = subprocess.run(("bash", launcher, "write-model-input", "/gazebo/hil_city/hil/model_adapter_input",
                                              "MOTOR_COMMAND_4_V1", "1", "0", "0", "0", "0"),
                                             env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(command.returncode, 0, command.stderr)
                    ack = re.search(r'MOTOR_COMMAND_4_V1 1 APPLIED (\d+)', command.stdout)
                    self.assertIsNotNone(ack, command.stdout)
                    rejected = subprocess.run(("bash", launcher, "write-model-input", "/gazebo/hil_city/hil/model_adapter_input",
                                               "MOTOR_COMMAND_4_V1", "2", "2", "2", "2", "2"),
                                              env=env, capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(rejected.returncode, 0)
                    controlled_output, controlled_error = echo.communicate(timeout=10)
                    self.assertEqual(echo.returncode, 0, controlled_error)
                    controlled = [json.loads(json.loads('"' + raw + '"'))
                                  for raw in re.findall(r'^data: "(.*)"$', controlled_output, re.M)]
                    applied = [sample for sample in controlled if sample.get("model_input_sequence") == 1]
                    self.assertGreater(len(applied), 1, "未观察到输入序号 1 被模型应用")
                    self.assertEqual(applied[0]["model_input_schema"], "MOTOR_COMMAND_4_V1")
                    self.assertGreater(applied[0]["model_input_applied_step"], 0)
                    self.assertEqual(applied[0]["model_input_applied_step"], int(ack.group(1)))
                    self.assertLessEqual(applied[0]["model_input_applied_step"], applied[0]["model_step"])
                    self.assertGreater(applied[-1]["model_state"][5], applied[0]["model_state"][5])
                from video_injection.gazebo_ssh_cli import run_pipeline
                paired = os.environ.get("HIL_TEST_GAZEBO_PAIRED") == "1"
                frame_topic_options = (["--paired-state-topic", "/gazebo/hil_city/hil/camera_paired_diagnostic"] if paired else
                                       ["--sampled-state-topic", topic])
                receiver_report = Path(directory) / "receiver.json"
                receiver = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
                    "--bind", "127.0.0.1", "--port", "0", "--seconds", "20", "--report", str(receiver_report),
                    "--inspect-sei", "--control-stdin"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, env=env)
                self.assertTrue(select.select([receiver.stdout], [], [], 8)[0])
                receiver_port = json.loads(receiver.stdout.readline())["port"]
                raw_source = [sys.executable, "-m", "video_injection.gazebo_raw_cli", "--seconds", "5"] + frame_topic_options + [
                              "--sampled-state-entity", "camera_carrier"]
                if model_adapter:
                    raw_source.append("--sampled-state-model")
                run_pipeline(raw_source,
                    [sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin", "--port", str(receiver_port),
                     "--run-id", "SAMPLED-STATE", "--fps", "5", "--seconds", "20",
                     "--report", str(Path(directory) / "sender.json")], timeout=30)
                receiver.communicate(input="STOP\n", timeout=20)
                self.assertEqual(receiver.returncode, 0)
                data = json.loads(receiver_report.read_text())
                frames = [frame for frame in data["frames"] if frame.get("sei", {}).get("status") == "FOUND"]
                self.assertTrue(frames)
                for frame in frames:
                    metadata = frame["sei"]["items"][0]["metadata"]
                    state = metadata["gazebo_sampled_state"]
                    self.assertEqual(state["frame_sim_time_ns"], metadata["frame_sim_time_ns"])
                    self.assertEqual(state["state_sim_time_ns"], metadata["frame_sim_time_ns"])
                    self.assertEqual(len(state["state"]), 13)
                    self.assertFalse(state["synchronization_qualified"])
                    if model_adapter:
                        model_state = state["model"]
                        self.assertEqual(model_state["origin_ns"] + model_state["step"] * 1_000_000,
                                         metadata["frame_sim_time_ns"])
                        self.assertEqual(model_state["name"], "quadrotor_hil")
                        self.assertEqual(model_state["input_sequence"], 1)
                        self.assertEqual(model_state["input_schema"], "MOTOR_COMMAND_4_V1")
                        self.assertGreater(model_state["input_applied_step"], 0)
                        self.assertLessEqual(model_state["input_applied_step"], model_state["step"])
                print("真实相机经编码 RTP 接收 {} 帧带 Gazebo 诊断状态的 SEI".format(len(frames)), flush=True)
                if shutil.which("matlab") and os.environ.get("HIL_TEST_GAZEBO_SKIP_MATLAB") != "1":
                    network_config = (json.loads(os.environ["HIL_TEST_GAZEBO_NETWORK_CONFIG"])
                                      if os.environ.get("HIL_TEST_GAZEBO_NETWORK_CONFIG") else None)
                    with socket.socket() as reserve:
                        reserve.bind(("127.0.0.1", 0))
                        sink_port = reserve.getsockname()[1]
                    ready, result_path = Path(directory) / "matlab.ready", Path(directory) / "matlab.json"
                    command = ("try; addpath('{}'); test_hil_video_simulink_stream({},'{}','{}',false,false,32,4096,"
                               "'SAMPLED-STATE',true,{}); catch e; disp(getReport(e)); exit(1); end; exit(0)").format(
                                   ROOT / "matlab_scripts", sink_port, ready, result_path, "true" if model_adapter else "false")
                    matlab = subprocess.Popen(("matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r", command),
                                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                    deadline = time.monotonic() + 100
                    while not ready.exists():
                        if matlab.poll() is not None:
                            self.fail("Simulink 未就绪：" + matlab.communicate(timeout=5)[0])
                        self.assertLess(time.monotonic(), deadline, "Simulink 就绪超时")
                        time.sleep(0.1)
                    receiver = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.target_receiver_cli",
                        "--bind", network_config["destination"] if network_config else "127.0.0.1", "--port", "0",
                        "--sink-host", "127.0.0.1", "--sink-port", str(sink_port),
                        "--run-id", "SAMPLED-STATE", "--seconds", "12", "--decoder", "native57", "--report",
                        str(Path(directory) / "simulink-receiver.json")), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
                    receiver_address = json.loads(receiver.stdout.readline())["bind"]
                    if network_config:
                        import uuid
                        remote_report = network_config["remote_dir"] + "/simulink-sampled-" + uuid.uuid4().hex + ".json"
                        sender = [sys.executable, "-m", "video_injection.gazebo_ssh_cli"]
                        for key in ("ssh_target", "control_socket", "remote_dir", "remote_python", "source", "destination", "interface"):
                            sender.extend(("--" + key.replace("_", "-"), network_config[key]))
                        sender += ["--remote-report", remote_report, "--port", str(receiver_address[1]), "--run-id", "SAMPLED-STATE",
                                   "--fps", "5", "--seconds", "2"] + frame_topic_options + ["--sampled-state-entity", "camera_carrier"]
                        if model_adapter:
                            sender.append("--sampled-state-model")
                        sent = subprocess.run(sender, capture_output=True, text=True, timeout=35)
                        self.assertEqual(sent.returncode, 0, sent.stderr)
                        print("注入机状态试验报告 " + remote_report, flush=True)
                    else:
                        raw_source = [sys.executable, "-m", "video_injection.gazebo_raw_cli", "--seconds", "2"] + frame_topic_options + [
                                      "--sampled-state-entity", "camera_carrier"]
                        if model_adapter:
                            raw_source.append("--sampled-state-model")
                        run_pipeline(raw_source,
                            [sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin", "--port", str(receiver_address[1]),
                             "--run-id", "SAMPLED-STATE", "--fps", "5", "--seconds", "20",
                             "--report", str(Path(directory) / "simulink-sender.json")], timeout=30)
                    output, _ = matlab.communicate(timeout=50)
                    self.assertEqual(matlab.returncode, 0, output)
                    result = json.loads(result_path.read_text())
                    self.assertTrue(result["gazebo_state_valid"])
                    self.assertEqual(result["gazebo_state_time_ns"], result["sim_time_ns"])
                    self.assertFalse(result["state_valid"])
                    metadata = json.loads(result["sei_json"])
                    self.assertEqual(result["gazebo_state"], metadata["gazebo_sampled_state"]["state"])
                    if model_adapter:
                        self.assertTrue(result["gazebo_model_valid"])
                        self.assertEqual(result["gazebo_model_time_ns"], result["sim_time_ns"])
                        self.assertEqual(result["gazebo_model_state"], metadata["gazebo_sampled_state"]["model"]["state"])
                        self.assertEqual(result["gazebo_model_step"], metadata["gazebo_sampled_state"]["model"]["step"])
                        self.assertEqual(metadata["gazebo_sampled_state"]["model"]["input_sequence"], 1)
                        self.assertGreater(metadata["gazebo_sampled_state"]["model"]["input_applied_step"], 0)
                    print("真实 Gazebo 帧与诊断状态已输出到 Simulink，时间戳一致", flush=True)
            finally:
                if matlab is not None and matlab.poll() is None:
                    matlab.terminate()
                    matlab.communicate(timeout=10)
                if receiver is not None:
                    if receiver.poll() is None:
                        receiver.terminate()
                    receiver.communicate(timeout=5)
                if echo is not None and echo.poll() is None:
                    echo.terminate()
                    echo.communicate(timeout=5)
                os.killpg(server.pid, signal.SIGTERM)
                server.wait(timeout=10)
                if previous is None:
                    os.environ.pop("GAZEBO_MASTER_URI", None)
                else:
                    os.environ["GAZEBO_MASTER_URI"] = previous
