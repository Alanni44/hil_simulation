"""真实双机、Gazebo 与 Simulink 在时间复位前后连续接收。"""

import json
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
import uuid


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get('HIL_TEST_SIMULINK_RESET_NETWORK'), '需要真实双机与 MATLAB 环境')
class SimulinkResetNetworkTests(unittest.TestCase):
    def test_continuous_receiver_across_reset(self):
        config = json.loads(os.environ['HIL_TEST_GAZEBO_NETWORK_CONFIG'])
        plugin = Path(os.environ['HIL_TEST_GAZEBO_STATE_PLUGIN']).resolve()
        adapter = Path(os.environ['HIL_TEST_GAZEBO_MODEL_ADAPTER']).resolve()
        report_root = ROOT / 'artifacts' / 'video-simulink-reset'
        report_root.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix='run-', dir=report_root))
        world = directory / 'world.sdf'
        subprocess.run((sys.executable, str(ROOT / 'scripts/prepare_gazebo_model_scene.py'), '--output', str(world),
                        '--plugin', str(plugin), '--model-adapter', str(adapter), '--initial-input', '1', '1', '1', '1'),
                       check=True, capture_output=True, timeout=10)
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0)); gazebo_port = reserve.getsockname()[1]
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0)); simulink_port = reserve.getsockname()[1]
        env = dict(os.environ, GAZEBO_MASTER_URI='http://127.0.0.1:{}'.format(gazebo_port),
                   HIL_GAZEBO_WORLD=str(world), HIL_GAZEBO_EXTRA_PLUGIN_PATH=str(plugin.parent))
        launcher = str(ROOT / 'scripts/gazebo_video_scene.sh')
        server = subprocess.Popen(('bash', launcher, 'server'), env=env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True)
        matlab = receiver = sender = None
        try:
            topic = '/gazebo/hil_city/hil/camera_paired_diagnostic'
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                self.assertIsNone(server.poll(), 'Gazebo 提前退出')
                result = subprocess.run(('bash', launcher, 'topic', '-l'), env=env, capture_output=True, text=True, timeout=5)
                if topic in result.stdout:
                    break
                time.sleep(0.5)
            else:
                self.fail('Gazebo 话题未就绪')
            ready, result_path = directory / 'ready', directory / 'simulink.json'
            command = ("try; addpath('{}'); warning('off','all'); test_hil_video_simulink_reset_stream({},'{}','{}','{}'); "
                       "catch e; disp(getReport(e)); exit(1); end; exit(0)").format(
                           ROOT / 'matlab_scripts', simulink_port, ready, result_path, directory)
            matlab = subprocess.Popen(('matlab', '-nodisplay', '-nosplash', '-nodesktop', '-r', command),
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            deadline = time.monotonic() + 80
            while not ready.exists():
                if matlab.poll() is not None:
                    self.fail('Simulink 未就绪：' + matlab.communicate()[0])
                self.assertLess(time.monotonic(), deadline, 'Simulink 启动超时')
                time.sleep(0.2)
            receiver = subprocess.Popen((sys.executable, '-u', '-m', 'video_injection.target_receiver_cli',
                '--bind', config['destination'], '--port', '0', '--sink-host', '127.0.0.1', '--sink-port', str(simulink_port),
                '--run-id', 'RESET-SIMULINK', '--seconds', '45', '--decoder', 'native57', '--progress',
                '--report', str(directory / 'receiver.json')), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
            address = json.loads(receiver.stdout.readline())['bind']
            remote_report = config['remote_dir'] + '/simulink-reset-' + uuid.uuid4().hex + '.json'
            sender_command = [sys.executable, '-m', 'video_injection.gazebo_ssh_cli']
            for key in ('ssh_target', 'control_socket', 'remote_dir', 'remote_python', 'source', 'destination', 'interface'):
                sender_command.extend(('--' + key.replace('_', '-'), config[key]))
            sender_command += ['--remote-report', remote_report, '--port', str(address[1]), '--run-id', 'RESET-SIMULINK',
                               '--fps', '5', '--seconds', '12', '--paired-state-topic', topic,
                               '--sampled-state-entity', 'camera_carrier', '--sampled-state-model']
            sender = subprocess.Popen(sender_command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                self.assertIsNone(receiver.poll(), '接收端提前结束')
                if select.select([receiver.stdout], [], [], 1)[0]:
                    progress = json.loads(receiver.stdout.readline())
                    if progress.get('acknowledged', 0) > 0:
                        break
            else:
                self.fail('Simulink 未确认重置前视频')
            reset = subprocess.run(('bash', launcher, 'world', '-w', 'hil_city', '-t'), env=env,
                                   capture_output=True, text=True, timeout=10)
            self.assertEqual(reset.returncode, 0, reset.stderr)
            _, error = sender.communicate(timeout=30)
            self.assertEqual(sender.returncode, 0, error)
            output, _ = matlab.communicate(timeout=45)
            self.assertEqual(matlab.returncode, 0, output)
            result = json.loads(result_path.read_text())
            self.assertGreater(result['epoch0_count'], 0)
            self.assertGreater(result['epoch1_count'], 0)
            self.assertTrue(result['state_times_match'])
            print('模型机报告：{}；注入机报告：{}'.format(directory, remote_report), flush=True)
        finally:
            for process in (sender, receiver, matlab):
                if process is not None and process.poll() is None:
                    process.terminate()
                if process is not None:
                    process.communicate(timeout=10)
            os.killpg(server.pid, signal.SIGTERM)
            server.wait(timeout=10)
