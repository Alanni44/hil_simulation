"""跨机启动器的实际子进程接口测试；不模拟 SSH 连接成功。"""

from argparse import Namespace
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
import threading
import time
import unittest
import uuid

from video_injection.external_trigger import ExternalTriggerServer, canonical_payload
from video_injection.management_http import VideoManagementServer
from video_injection.rtp_probe import reassemble_h264
from video_injection.sei import extract_metadata

from video_injection.gazebo_ssh_cli import check_annotation_support, remote_command, run_pipeline


class GazeboSshTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('HIL_TEST_GAZEBO_SINGLE_NETWORK') == '1', '需要注入机 SSH')
    def test_real_rejected_trigger_details_reach_management(self):
        config = json.loads(os.environ['HIL_TEST_GAZEBO_NETWORK_CONFIG'])
        key = b'hil-test-single-frame-key-20261202'
        remote_key = '/tmp/hil-rejection-test-' + uuid.uuid4().hex + '.key'
        with tempfile.TemporaryDirectory(prefix='hil-rejection-') as directory:
            key_path = Path(directory) / 'key'
            key_path.write_bytes(key)
            subprocess.run(('scp', '-o', 'BatchMode=yes', '-o', 'ControlPath=' + config['control_socket'],
                            str(key_path), config['ssh_target'] + ':' + remote_key), check=True, capture_output=True, timeout=10)
            management = VideoManagementServer(Path(directory) / 'video.sqlite')
            process = subprocess.Popen(('sleep', '20'))
            stop = threading.Event()
            class Run:
                state = 'ARMED'
                policy = {'trigger_kind': 'MANUAL'}
                def _record(self, *args, **kwargs):
                    pass
            try:
                with ExternalTriggerServer((config['destination'], 0), key=key, client_id='controller', run_id='REJECT') as listener:
                    def poll():
                        while not stop.wait(0.01):
                            listener.poll(Run(), 0, allow_trigger=False)
                    thread = threading.Thread(target=poll)
                    thread.start()
                    management._processes['test'] = process
                    management._runs['test'] = {'state': 'RUNNING', 'trigger_listener': {'address': listener.address}}
                    management._gazebo_controls['test'] = {
                        'external': {'key_path': remote_key, 'client_id': 'controller', 'transport': 'udp', 'kind': 'MANUAL'},
                        'ssh_target': config['ssh_target'], 'control_socket': config['control_socket'],
                        'remote_dir': config['remote_dir'], 'remote_python': config['remote_python'], 'run_id': 'REJECT'}
                    try:
                        with self.assertRaisesRegex(ValueError, '未认证响应：.*当前运行未等待触发'):
                            management.control_gazebo_run('test', 'trigger')
                    finally:
                        stop.set()
                        thread.join(timeout=5)
            finally:
                process.terminate()
                process.wait(timeout=5)
                management._processes.clear()
                management.close()

    @unittest.skipUnless(os.environ.get('HIL_TEST_GAZEBO_SINGLE_NETWORK') == '1', '需要 Gazebo 和注入机正式服务')
    def test_real_gazebo_remote_manual_single_frame(self):
        config = json.loads(os.environ['HIL_TEST_GAZEBO_NETWORK_CONFIG'])
        root = Path(__file__).resolve().parents[1]
        launcher = str(root / 'scripts/gazebo_video_scene.sh')
        with tempfile.TemporaryDirectory(prefix='hil-remote-single-') as directory, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            with socket.socket() as reserve:
                reserve.bind(('127.0.0.1', 0)); master_port = reserve.getsockname()[1]
            env = dict(os.environ, GAZEBO_MASTER_URI='http://127.0.0.1:{}'.format(master_port))
            server = subprocess.Popen(('bash', launcher, 'server'), env=env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)
            sender = None
            key = b'hil-test-single-frame-key-20261202'
            key_path = Path(directory) / 'key'
            key_path.write_bytes(key)
            remote_key = '/tmp/hil-single-test-' + uuid.uuid4().hex + '.key'
            remote_report = config['remote_dir'] + '/single-frame-' + uuid.uuid4().hex + '.json'
            try:
                subprocess.run(('scp', '-o', 'BatchMode=yes', '-o', 'ControlPath=' + config['control_socket'],
                                str(key_path), config['ssh_target'] + ':' + remote_key), check=True, capture_output=True, timeout=10)
                topic = '/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image'
                deadline = time.monotonic() + 35
                while time.monotonic() < deadline:
                    self.assertIsNone(server.poll(), 'Gazebo 提前退出')
                    listed = subprocess.run(('bash', launcher, 'topic', '-l'), env=env, capture_output=True, text=True, timeout=5)
                    if topic in listed.stdout:
                        break
                    time.sleep(0.5)
                else:
                    self.fail('Gazebo 相机未就绪')
                receiver.bind((config['destination'], 0)); receiver.settimeout(1)
                control.settimeout(10)
                command = [sys.executable, '-u', '-m', 'video_injection.gazebo_ssh_cli']
                for field in ('ssh_target', 'control_socket', 'remote_dir', 'remote_python', 'source', 'destination', 'interface'):
                    command.extend(('--' + field.replace('_', '-'), config[field]))
                command += ['--remote-report', remote_report, '--port', str(receiver.getsockname()[1]),
                            '--run-id', 'SINGLE-NETWORK', '--seconds', '12', '--fps', '5', '--trigger-bind', config['source'],
                            '--trigger-port', '0', '--trigger-key', remote_key, '--trigger-client', 'controller',
                            '--trigger-kind', 'MANUAL', '--single-frame-per-trigger']
                sender = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([sender.stdout], [], [], 15)[0])
                ready = json.loads(sender.stdout.readline())
                self.assertEqual(ready['external_trigger'], 'LISTENING')
                with self.assertRaises(socket.timeout): receiver.recv(2048)
                def trigger(index):
                    payload = {'version': 1, 'client_id': 'controller', 'run_id': 'SINGLE-NETWORK',
                               'request_id': 'single-' + str(index), 'issued_at_ms': time.time_ns() // 1_000_000,
                               'action': 'TRIGGER', 'event': None}
                    signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                    control.sendto(canonical_payload({'payload': payload, 'hmac_sha256': signature}),
                                   (config['source'], ready['address'][1]))
                    response = json.loads(control.recv(8192))
                    self.assertEqual(response['status'], 'TRIGGERED', response)
                    receiver.settimeout(8)
                    packets = []
                    while True:
                        packet = receiver.recv(2048); packets.append(packet)
                        if packet[1] & 0x80: break
                    self.assertEqual(extract_metadata(reassemble_h264(packets))[0]['metadata']['run_id'], 'SINGLE-NETWORK')
                    receiver.settimeout(1)
                    with self.assertRaises(socket.timeout): receiver.recv(2048)
                trigger(1); trigger(2)
                _, error = sender.communicate(timeout=30)
                self.assertEqual(sender.returncode, 0, error)
                saved = subprocess.run(('ssh', '-S', config['control_socket'], '-o', 'BatchMode=yes', config['ssh_target'],
                                        'head -c 16777217 -- ' + remote_report), capture_output=True, check=True, timeout=10)
                events = json.loads(saved.stdout)['events']
                self.assertEqual(sum(event['kind'] == 'NETWORK_UDP_SENT' for event in events), 2)
                self.assertEqual(sum(event['kind'] == 'LIVE_SINGLE_FRAME_COMPLETE' for event in events), 2)
                print('注入机正式目录单帧报告：' + remote_report, flush=True)
            finally:
                if sender is not None:
                    if sender.poll() is None: sender.terminate()
                    sender.communicate(timeout=10)
                os.killpg(server.pid, signal.SIGTERM)
                server.wait(timeout=10)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_RESET_NETWORK") == "1", "需要独立 Gazebo 和注入机候选")
    def test_remote_pause_reset_and_resume(self):
        config = json.loads(os.environ["HIL_TEST_GAZEBO_NETWORK_CONFIG"])
        root = Path(__file__).resolve().parents[1]
        report = config["remote_dir"] + "/reset-" + uuid.uuid4().hex + ".json"
        ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-S", config["control_socket"], config["ssh_target"]]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind((config["destination"], 0))
            receiver.settimeout(25)
            command = [sys.executable, "-m", "video_injection.gazebo_ssh_cli"]
            for field in ("ssh_target", "control_socket", "remote_dir", "remote_python", "source", "destination", "interface"):
                command.extend(("--" + field.replace("_", "-"), config[field]))
            command += ["--remote-report", report, "--port", str(receiver.getsockname()[1]), "--run-id", "NETWORK-RESET",
                        "--seconds", "20", "--fps", "5"]
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                receiver.recv(2048)
                launcher = str(root / "scripts/gazebo_video_scene.sh")
                for options in (("-p", "1"),):
                    result = subprocess.run(("bash", launcher, "world", "-w", "hil_city", *options),
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                time.sleep(5)
                for options in (("-t",), ("-p", "0")):
                    result = subprocess.run(("bash", launcher, "world", "-w", "hil_city", *options),
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                _, error = process.communicate(timeout=40)
                self.assertEqual(process.returncode, 0, error)
                result = subprocess.run(ssh + ["head -c 16777217 -- " + report], capture_output=True, check=True, timeout=10)
                events = json.loads(result.stdout)["events"]
                first_sent = next(i for i, item in enumerate(events) if item["kind"] == "NETWORK_UDP_SENT")
                paused = next(i for i, item in enumerate(events) if item["kind"] == "SOURCE_PAUSED" and i > first_sent)
                resumed = next(i for i, item in enumerate(events) if item["kind"] == "SOURCE_RESUMED" and i > paused)
                self.assertTrue(any(item["kind"] == "NETWORK_UDP_SENT" for item in events[:paused]))
                self.assertFalse(any(item["kind"] == "NETWORK_UDP_SENT" for item in events[paused:resumed]))
                self.assertTrue(any(item["kind"] == "GAZEBO_FRAME_TIME_REGRESSION" for item in events[resumed:]))
                self.assertEqual({item["epoch"] for item in events if item["kind"] == "NETWORK_UDP_SENT"}, {0, 1})
                print("注入机暂停、时间复位和恢复报告：" + report, flush=True)
            finally:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=10)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_TRIGGER") == "1", "需要隔离 Gazebo 和注入机候选")
    def test_real_remote_event_triggers_camera_stream(self):
        config = json.loads(os.environ["HIL_TEST_GAZEBO_NETWORK_CONFIG"])
        key = b'gazebo-remote-test-key-not-production'
        with tempfile.TemporaryDirectory(prefix='hil-gazebo-trigger-') as directory, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as controller:
            root = Path(directory)
            local_key = root / 'key'
            local_key.write_bytes(key)
            remote_key = config['remote_dir'] + '/test-trigger-' + uuid.uuid4().hex + '.key'
            subprocess.run(['scp', '-o', 'BatchMode=yes', '-o', 'ControlPath=' + config['control_socket'],
                            str(local_key), config['ssh_target'] + ':' + remote_key],
                           check=True, capture_output=True, timeout=15)
            ssh = ['ssh', '-S', config['control_socket'], '-o', 'BatchMode=yes']
            receiver.bind((config['destination'], 0))
            receiver.settimeout(1)
            controller.settimeout(5)
            report = config['remote_dir'] + '/trigger-' + uuid.uuid4().hex + '.json'
            command = [sys.executable, '-u', '-m', 'video_injection.gazebo_ssh_cli']
            for field in ('ssh_target', 'control_socket', 'remote_dir', 'remote_python', 'source', 'destination', 'interface'):
                command.extend(('--' + field.replace('_', '-'), config[field]))
            enable_control = os.environ.get('HIL_TEST_GAZEBO_CONTROL') == '1'
            command += ['--remote-report', report, '--port', str(receiver.getsockname()[1]), '--run-id', 'GAZEBO-REMOTE',
                        '--seconds', '12' if enable_control else '8', '--fps', '5', '--trigger-bind', config['source'], '--trigger-port', '0',
                        '--trigger-key', remote_key, '--trigger-client', 'controller', '--trigger-kind', 'EVENT',
                        '--trigger-value', 'takeoff']
            if enable_control:
                command.append('--enable-external-control')
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 15)[0])
                ready = json.loads(process.stdout.readline())
                self.assertEqual(ready['external_trigger'], 'LISTENING')
                with self.assertRaises(socket.timeout):
                    receiver.recv(2048)
                payload = {'version': 1, 'client_id': 'controller', 'run_id': 'GAZEBO-REMOTE',
                           'request_id': 'real-remote-trigger', 'issued_at_ms': time.time_ns() // 1_000_000,
                           'action': 'EVENT', 'event': 'takeoff'}
                signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                controller.sendto(canonical_payload({'payload': payload, 'hmac_sha256': signature}),
                                  (config['source'], ready['address'][1]))
                self.assertEqual(json.loads(controller.recv(8192))['status'], 'TRIGGERED')
                packets = []
                while True:
                    packet = receiver.recv(2048)
                    packets.append(packet)
                    if packet[1] & 0x80:
                        break
                metadata = extract_metadata(reassemble_h264(packets))[0]['metadata']
                self.assertEqual(metadata['run_id'], 'GAZEBO-REMOTE')
                if enable_control:
                    for action, expected in (('PAUSE', 'PAUSED'), ('RESUME', 'RESUMED')):
                        payload = {'version': 1, 'client_id': 'controller', 'run_id': 'GAZEBO-REMOTE',
                                   'request_id': 'remote-' + action, 'issued_at_ms': time.time_ns() // 1_000_000,
                                   'action': action, 'event': None}
                        signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
                        controller.sendto(canonical_payload({'payload': payload, 'hmac_sha256': signature}),
                                          (config['source'], ready['address'][1]))
                        self.assertEqual(json.loads(controller.recv(8192))['status'], expected)
                        if action == 'PAUSE':
                            time.sleep(1)
                _, error = process.communicate(timeout=35)
                self.assertEqual(process.returncode, 0, error)
                saved = subprocess.run(ssh + [config['ssh_target'], 'head -c 16777217 -- ' + report],
                                       capture_output=True, check=True, timeout=15)
                events = json.loads(saved.stdout)['events']
                self.assertTrue(any(event['kind'] == 'LIVE_TRIGGERED' for event in events))
                self.assertTrue(any(event['kind'] == 'LIVE_FRAME_GATED' for event in events))
                if enable_control:
                    pause = next(i for i, event in enumerate(events) if event['kind'] == 'LIVE_CONTROL_PAUSED')
                    resume = next(i for i, event in enumerate(events) if event['kind'] == 'LIVE_CONTROL_RESUMED')
                    self.assertFalse(any(event['kind'] == 'NETWORK_UDP_SENT' for event in events[pause:resume]))
                    self.assertGreater(events[resume]['suppressed_frames'], 0)
                    self.assertTrue(any(event['kind'] == 'NETWORK_UDP_SENT' for event in events[resume:]))
                print('注入机隔离触发密钥 {}，报告 {}'.format(remote_key, report), flush=True)
            finally:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=10)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_NETWORK") == "1", "需要已部署的新旧注入机候选")
    def test_network_annotation_compatibility_preflight(self):
        config = json.loads(os.environ["HIL_TEST_GAZEBO_NETWORK_CONFIG"])
        ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-S", config["control_socket"]]
        check_annotation_support(ssh, config["ssh_target"], config["remote_dir"], config["remote_python"])
        with self.assertRaisesRegex(RuntimeError, "不支持实时标注"):
            check_annotation_support(ssh, config["ssh_target"], os.environ["HIL_TEST_OLD_GAZEBO_DIR"], config["remote_python"])

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO_NETWORK") == "1", "需要独立 Gazebo 和已部署的新注入机候选")
    def test_network_model_observation_and_annotations_reach_receiver(self):
        from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
        config = json.loads(os.environ["HIL_TEST_GAZEBO_NETWORK_CONFIG"])
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            core = LocalCcore(root / "artifacts/z_mission/bin/quadrotor_hil_rt",
                              root / "artifacts/z_mission/model/hil_contract.json",
                              fixture(root / "docs/interfaces/baseline", 3), tmp)
            probe = None
            try:
                core.start()
                probe = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
                                          "--bind", config["destination"], "--port", "0", "--seconds", "10",
                                          "--report", str(tmp / "receiver.json"), "--inspect-sei"),
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([probe.stdout], [], [], 10)[0])
                port = json.loads(probe.stdout.readline())["port"]
                report = config["remote_dir"] + "/annotation-test-" + uuid.uuid4().hex + ".json"
                command = [sys.executable, "-m", "video_injection.gazebo_ssh_cli"]
                for key in ("ssh_target", "control_socket", "remote_dir", "remote_python", "source", "destination", "interface"):
                    command.extend(("--" + key.replace("_", "-"), config[key]))
                command += ["--remote-report", report, "--port", str(port), "--run-id", "annotation-network",
                            "--seconds", "4", "--fps", "5", "--model-port", str(core.command_port),
                            "--annotation-provider", "tests.video_annotation_fixture:annotate"]
                sender = subprocess.run(command, capture_output=True, text=True, timeout=35)
                self.assertEqual(sender.returncode, 0, sender.stderr)
                _, error = probe.communicate(timeout=15)
                self.assertEqual(probe.returncode, 0, error)
                result = json.loads((tmp / "receiver.json").read_text())
                frames = [f for f in result["frames"] if f.get("sei", {}).get("status") == "FOUND"]
                self.assertGreater(len(frames), 0)
                for frame in frames:
                    metadata = frame["sei"]["items"][0]["metadata"]
                    self.assertEqual(metadata["annotation_status"], "PROVIDER_SUPPLIED_NOT_VERIFIED")
                    self.assertEqual(metadata["annotations"][0]["label"], "测试标注")
                    self.assertFalse(metadata["model_observation"]["synchronization_qualified"])
                print("跨机接收 {} 帧带标注与模型观察的 SEI；注入机报告 {}".format(len(frames), report), flush=True)
            finally:
                if probe is not None and probe.poll() is None:
                    probe.terminate()
                    probe.wait(timeout=5)
                core.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_real_camera_provider_annotation_reaches_encoded_sei(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            probe = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
                                      "--bind", "127.0.0.1", "--port", "0", "--seconds", "8",
                                      "--report", str(root / "receiver.json"), "--inspect-sei"),
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([probe.stdout], [], [], 10)[0])
                port = json.loads(probe.stdout.readline())["port"]
                run_pipeline([sys.executable, "-m", "video_injection.gazebo_raw_cli", "--seconds", "3",
                              "--annotation-provider", "tests.video_annotation_fixture:annotate_with_log"],
                             [sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin",
                              "--port", str(port), "--run-id", "annotation-test", "--seconds", "20",
                              "--report", str(root / "sender.json")], timeout=30)
                _, error = probe.communicate(timeout=15)
                self.assertEqual(probe.returncode, 0, error)
                report = json.loads((root / "receiver.json").read_text())
                frames = [f for f in report["frames"] if f.get("sei", {}).get("status") == "FOUND"]
                self.assertGreater(len(frames), 0)
                metadata = frames[0]["sei"]["items"][0]["metadata"]
                self.assertEqual(metadata["annotation_status"], "PROVIDER_SUPPLIED_NOT_VERIFIED")
                self.assertEqual(metadata["annotation_source"], "tests.video_annotation_fixture:annotate_with_log")
                self.assertEqual(metadata["annotations"][0]["label"], "测试标注")
            finally:
                if probe.poll() is None:
                    probe.terminate()
                    probe.wait(timeout=5)

    def test_failed_receiver_is_reported(self):
        with self.assertRaisesRegex(RuntimeError, "远端接收端退出码 3"):
            run_pipeline([sys.executable, "-c", "pass"], [sys.executable, "-c", "raise SystemExit(3)"], timeout=5)

    def test_remote_arguments_are_quoted(self):
        args = Namespace(remote_dir="/tmp/dir with spaces", remote_python="/tmp/python 3", topic="/camera",
                         port=5004, run_id="run with spaces", seconds=5, fps=30, remote_report="/tmp/report name.json",
                         destination="192.0.2.1", source="192.0.2.2", interface="eno1")
        command = remote_command(args)
        self.assertIn("cd '/tmp/dir with spaces' && exec '/tmp/python 3'", command)
        self.assertIn("--run-id 'run with spaces'", command)
        self.assertIn("--report '/tmp/report name.json'", command)

    def test_sigterm_cleans_actual_pipeline_children(self):
        code = (
            "import signal,sys; "
            "from video_injection.gazebo_ssh_cli import run_pipeline,_interrupt_on_sigterm; "
            "signal.signal(signal.SIGTERM,_interrupt_on_sigterm); "
            "run_pipeline([sys.executable,'-c','import time; time.sleep(30)'],"
            "[sys.executable,'-c','import time; time.sleep(30)'],timeout=40)"
        )
        parent = subprocess.Popen((sys.executable, "-c", code), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            children_file = Path("/proc/{0}/task/{0}/children".format(parent.pid))
            deadline = time.monotonic() + 5
            children = []
            while time.monotonic() < deadline:
                children = [int(value) for value in children_file.read_text().split()]
                if len(children) == 2:
                    break
                time.sleep(0.01)
            self.assertEqual(len(children), 2)
            parent.terminate()
            parent.wait(timeout=10)
            self.assertNotEqual(parent.returncode, 0)
            self.assertTrue(all(not Path("/proc/{}".format(pid)).exists() for pid in children))
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)

    @unittest.skipUnless(os.environ.get("HIL_TEST_GAZEBO") == "1", "需要独立 Gazebo 测试服务")
    def test_pipeline_with_real_camera_and_encoder(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "sender.json"
            run_pipeline([sys.executable, "-m", "video_injection.gazebo_raw_cli", "--seconds", "3"],
                         [sys.executable, "-m", "video_injection.gazebo_live_cli", "--input-stdin", "--port", "5004",
                          "--run-id", "pipeline-local", "--seconds", "20", "--report", str(report)], timeout=30)
            result = json.loads(report.read_text())
            self.assertEqual(result["model_time_source"], "GAZEBO_SIM_TIME_NOT_MODEL")
            self.assertTrue(any(event["kind"] == "LOCAL_UDP_SENT" for event in result["events"]))

    def test_run_pipeline_allows_early_stop_and_terminates_on_receiver_failure(self):
        # 1) 启用外部控制时，远端以 0 提前退出应立即收敛长时源进程并正常返回。
        started = time.monotonic()
        run_pipeline([sys.executable, "-c", "import time; time.sleep(30)"],
                     [sys.executable, "-c", "import time; time.sleep(0.1)"],
                     timeout=15, allow_receiver_early_stop=True)
        self.assertLess(time.monotonic() - started, 5.0)
        # 2) 远端异常非零退出（如断网）应立即终止长时源进程并报错，不干等超时。
        started = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "远端接收端退出码 7"):
            run_pipeline([sys.executable, "-c", "import time; time.sleep(30)"],
                         [sys.executable, "-c", "import sys, time; time.sleep(0.1); sys.exit(7)"],
                         timeout=15, allow_receiver_early_stop=False)
        self.assertLess(time.monotonic() - started, 5.0)


if __name__ == "__main__":
    unittest.main()
