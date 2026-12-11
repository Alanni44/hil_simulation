"""实际 C 模型和网络回环验证跨机观察协议的两端。"""

import json
import io
import copy
from contextlib import nullcontext, redirect_stderr
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from video_injection.catalog import VideoCatalog
from video_injection.compare_probe_cli import compare
from video_injection.compare_algorithm_cli import compare as compare_algorithm
from video_injection.model_clock import CcoreModelClock
from video_injection.management_http import VideoManagementServer
from video_injection.rtp_probe import reassemble_h264
from video_injection.sei import encode_metadata, extract_metadata
from video_injection.ssh_ccore_file_cli import drive_receiver, inspect_model_contract


ROOT = Path(__file__).resolve().parents[1]


class SshCcoreFileTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('HIL_TEST_SSH_FILE_CONFIG'), '需要注入机测试目录和策略')
    def test_actual_file_external_trigger_waits_and_sends(self):
        config = json.loads(os.environ['HIL_TEST_SSH_FILE_CONFIG'])
        event_mode = os.environ.get('HIL_TEST_FILE_TRIGGER_EVENT') == '1'
        transport = 'tcp' if event_mode else 'udp'
        trial_id = 'SSH-FILE-EVENT' if event_mode else 'SSH-FILE-NETWORK'
        with tempfile.TemporaryDirectory(prefix='hil-file-trigger-') as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            root = Path(directory)
            key, bad_key = root / 'key', root / 'bad-key'
            key.write_bytes(b'file-external-test-key-32-bytes-000')
            bad_key.write_bytes(b'file-external-test-key-32-bytes-111')
            remote_key = config['remote_dir'] + '/trigger-test-' + uuid.uuid4().hex + '.key'
            subprocess.run(('scp', '-o', 'BatchMode=yes', '-o', 'ControlPath=' + config['control_socket'],
                            str(key), config['ssh_target'] + ':' + remote_key), check=True, capture_output=True)
            receiver.bind((config['destination'], 0))
            core = LocalCcore(ROOT / 'artifacts/z_mission/bin/quadrotor_hil_rt',
                              ROOT / 'artifacts/z_mission/model/hil_contract.json',
                              fixture(ROOT / 'docs/interfaces/baseline', 3), root)
            server = VideoManagementServer(root / 'catalog.sqlite')
            thread = server.serve_in_thread()
            base = 'http://{}:{}'.format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode()
                headers = {} if body is None else {'Content-Type': 'application/json'}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)
            try:
                core.start()
                payload = dict(config, remote_report_dir=config['remote_dir'], port=receiver.getsockname()[1],
                    model_port=core.command_port, seconds=12, poll_ms=1, max_late_steps=1,
                    trigger='EVENT' if event_mode else 'MANUAL', event='takeoff' if event_mode else None, acknowledge=True,
                    external={'bind': config['source'], 'port': 0, 'key_path': remote_key,
                              'client_id': 'file-test', 'transport': transport, 'acknowledge': True})
                run_id = request('/api/video/ssh-file-runs', payload)['ssh_file_run_id']
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    run = request('/api/video/ssh-file-runs/' + run_id)
                    if run.get('trigger_listener'):
                        break
                    self.assertEqual(run['state'], 'RUNNING', run)
                    time.sleep(0.1)
                else:
                    self.fail('外部触发监听未就绪')
                address = run['trigger_listener']['address']
                self.assertEqual(run['trigger_listener']['run_id'], trial_id)
                receiver.settimeout(0.3)
                with self.assertRaises(socket.timeout):
                    receiver.recv(2048)
                def trigger(key_file):
                    command = [sys.executable, '-m', 'video_injection.external_trigger',
                        '--host', address[0], '--port', str(address[1]), '--key', str(key_file),
                        '--client', 'file-test', '--run-id', trial_id, '--transport', transport]
                    if event_mode:
                        command.extend(('--event', 'takeoff'))
                    return subprocess.run(command, capture_output=True, text=True, timeout=5)
                bad = trigger(bad_key)
                self.assertNotEqual(bad.returncode, 0)
                self.assertEqual(json.loads(bad.stdout)['response_unverified']['status'], 'REJECTED')
                good = request('/api/video/ssh-file-runs/' + run_id + '/trigger', {})
                self.assertEqual(good['response_unverified']['status'], 'TRIGGERED')
                receiver.settimeout(5)
                while not receiver.recv(2048)[1] & 0x80:
                    pass
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    run = request('/api/video/ssh-file-runs/' + run_id)
                    if run['state'] not in ('RUNNING', 'STOPPING', 'COLLECTING'):
                        break
                    time.sleep(0.1)
                self.assertEqual(run['state'], 'COMPLETED', run)
                self.assertEqual(run['sender_report'], 'SAVED', run)
                report = request('/api/video/ssh-file-reports/' + run_id + '/sender')
                statuses = [item['response']['status'] for item in report['events'] if item['kind'] == 'EXTERNAL_{}_TRIGGER'.format(transport.upper())]
                self.assertEqual(statuses, ['REJECTED', 'TRIGGERED'])
                self.assertEqual(report['summary']['frames_sent'], 1)
            finally:
                server.close()
                thread.join(timeout=5)
                core.close()

    def test_file_model_contract_checks_real_core_without_vehicle_specific_state(self):
        contract = ROOT / 'artifacts/z_mission/model/hil_contract.json'
        with tempfile.TemporaryDirectory(prefix='hil-file-model-contract-') as directory:
            root = Path(directory)
            core = LocalCcore(ROOT / 'artifacts/z_mission/bin/quadrotor_hil_rt', contract,
                              fixture(ROOT / 'docs/interfaces/baseline', 3), root)
            try:
                core.start()
                clock = CcoreModelClock(('127.0.0.1', core.command_port))
                name, revision, reported, expected = inspect_model_contract(clock, contract)
                self.assertEqual(name, 'quadrotor_hil')
                self.assertGreaterEqual(revision, 0)
                self.assertEqual(reported or expected, expected)
                if reported is None:
                    with self.assertRaisesRegex(ValueError, '未报告'):
                        inspect_model_contract(clock, contract, require_digest=True)
                else:
                    self.assertEqual(inspect_model_contract(clock, contract, require_digest=True)[2], expected)
                changed = root / 'wrong.json'
                contents = json.loads(contract.read_text())
                contents['model_name'] = 'different_model'
                changed.write_text(json.dumps(contents), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, '模型名称'):
                    inspect_model_contract(clock, changed)
                contents['model_name'] = name
                contents['execution']['step_s'] = 0.002
                changed.write_text(json.dumps(contents), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, '步长'):
                    inspect_model_contract(clock, changed)
            finally:
                core.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_SSH_FILE_CONFIG"), "需要注入机隔离测试目录和策略")
    def test_actual_ssh_file_reaches_algorithm_and_compares_observation(self):
        config = json.loads(os.environ["HIL_TEST_SSH_FILE_CONFIG"])
        long_policy = os.environ.get("HIL_TEST_SSH_FILE_LONG_POLICY")
        if long_policy:
            config["policy"] = long_policy
        work_dir = os.environ.get("HIL_TEST_WORK_DIR")
        directory_context = nullcontext(work_dir) if work_dir else tempfile.TemporaryDirectory(prefix="hil-ssh-file-algorithm-")
        with directory_context as directory:
            root = Path(directory)
            core = LocalCcore(Path(os.environ.get("HIL_TEST_CCORE_EXECUTABLE", ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt")),
                              ROOT / "artifacts/z_mission/model/hil_contract.json",
                              fixture(ROOT / "docs/interfaces/baseline", 3), root)
            processor = ('tests.video_algorithm_fixture:mean_luma_with_model_observation'
                         if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1'
                         else 'tests.video_algorithm_fixture:mean_luma')
            server = VideoManagementServer(root / "catalog.sqlite", algorithm_processor=processor)
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)
            def wait(path, expected, timeout=30):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    result = request(path)
                    if result["state"] in expected:
                        return result
                    if result["state"] in ("FAILED", "COMPLETED", "STOPPED"):
                        self.fail("运行提前结束：" + str(result))
                    time.sleep(0.1)
                self.fail("运行等待超时：" + path)
            try:
                core.start()
                if os.environ.get("HIL_TEST_REQUIRE_REALTIME") == "1":
                    self.assertEqual(os.sched_getscheduler(core.process.pid), os.SCHED_FIFO,
                                     "候选核心未使用实时 FIFO 调度，不启动网络试验")
                    status = Path("/proc/{}/status".format(core.process.pid)).read_text(encoding="utf-8")
                    locked = next((line for line in status.splitlines() if line.startswith("VmLck:")), "")
                    self.assertTrue(locked and int(locked.split()[1]) > 0,
                                    "候选核心未锁定内存，不启动网络试验")
                target = request("/api/video/target-runs", {"bind": config["destination"], "port": 0,
                    "run_id": "SSH-FILE-CONTINUOUS" if long_policy else "SSH-FILE-NETWORK",
                    "seconds": 30, "decoder": "native57", "acknowledge": True})["target_run_id"]
                listening = wait("/api/video/target-runs/" + target, {"LISTENING"})
                payload = dict(config, remote_report_dir=config["remote_dir"], port=listening["bind"][1],
                               model_port=core.command_port, seconds=5,
                               poll_ms=float(os.environ.get("HIL_TEST_SSH_POLL_MS", "1")),
                               max_late_steps=1 if long_policy else 0,
                               trigger="MANUAL", event=None, acknowledge=True)
                if os.environ.get("HIL_TEST_CLOCK_ONLY") == "1":
                    payload["clock_only"] = True
                if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1':
                    payload['include_model_observation'] = True
                sender = request("/api/video/ssh-file-runs", payload)["ssh_file_run_id"]
                sent = wait("/api/video/ssh-file-runs/" + sender, {"COMPLETED"})
                self.assertEqual(sent["sender_report"], "SAVED", sent)
                records_path = root / "video_target_runs" / target / "algorithm.jsonl"
                deadline = time.monotonic() + 10
                while (not records_path.is_file() or not records_path.stat().st_size
                       or (long_policy and len(records_path.read_bytes().splitlines()) < sent["sender_summary"]["frames_sent"])):
                    if long_policy and time.monotonic() >= deadline and records_path.is_file() and records_path.stat().st_size:
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                request("/api/video/target-runs/" + target + "/stop", {})
                wait("/api/video/target-runs/" + target, {"COMPLETED"})
                result = request("/api/video/live-comparisons", {"ssh_file_report_id": sender, "target_report_id": target})
                comparison = request("/api/video/live-comparisons/" + result["comparison_id"])
                if long_policy:
                    self.assertGreater(comparison["sent"], 1)
                    self.assertGreater(comparison["processed"], 1)
                    self.assertEqual(comparison["model_observation_unmatched"], 0)
                    if comparison["sender_late_or_not_ready"] or comparison["receiver_dropped_frames"]:
                        self.assertEqual(result["status"], "INCOMPLETE_OR_MISMATCH")
                else:
                    self.assertEqual(result["status"], "OBSERVED_RECORDS_MATCH")
                    self.assertEqual((comparison["sent"], comparison["processed"], comparison["model_observation_unmatched"]), (1, 1, 0))
                self.assertEqual(comparison["time_synchronization"], "NOT_VERIFIED")
                if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1':
                    self.assertEqual(comparison['ssh_state_observations_checked'], comparison['processed'])
                    self.assertEqual(comparison['ssh_state_observation_unmatched'], 0)
                    self.assertEqual(result['ssh_state_observations_checked'], comparison['processed'])
                    self.assertEqual(result['ssh_state_observation_unmatched'], 0)
                sender_data = request("/api/video/ssh-file-reports/" + sender + "/sender")
                receiver_data = request("/api/video/target-reports/" + target + "/receiver")
                records = [json.loads(line) for line in records_path.read_text(encoding="utf-8").splitlines()]
                if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1':
                    self.assertEqual(records[0]['processor_result']['observed_model_step'],
                                     records[0]['metadata']['ssh_model_observation']['model_step'])
                bad = copy.deepcopy(sender_data)
                next(event for event in bad["events"] if event["kind"] == "MODEL_STATUS_OBSERVED")["receipt_utf8"] += " "
                with self.assertRaises(ValueError):
                    compare_algorithm(bad, receiver_data, records)
                dropped = copy.deepcopy(sender_data)
                dropped["summary"]["frames_late_dropped"] = 1
                self.assertEqual(compare_algorithm(dropped, receiver_data, records)["status"], "INCOMPLETE_OR_MISMATCH")
                if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1':
                    altered_records, altered_sender, altered_receiver = copy.deepcopy((records, sender_data, receiver_data))
                    old_hash = altered_records[0]['sei_json_sha256']
                    altered_records[0]['metadata']['ssh_model_observation']['state']['model_step'] += 1
                    _, new_hash = encode_metadata(altered_records[0]['metadata'])
                    altered_records[0]['sei_json_sha256'] = new_hash
                    for event in altered_sender['events']:
                        if event.get('sei_json_sha256') == old_hash:
                            event['sei_json_sha256'] = new_hash
                    for frame in altered_receiver['frames']:
                        if frame.get('sei_json_sha256') == old_hash:
                            frame['sei_json_sha256'] = new_hash
                    mismatch = compare_algorithm(altered_sender, altered_receiver, altered_records)
                    self.assertEqual(mismatch['ssh_state_observation_unmatched'], 1)
                    self.assertEqual(mismatch['status'], 'INCOMPLETE_OR_MISMATCH')
                evidence = os.environ.get("HIL_TEST_OUTPUT_DIR")
                if evidence:
                    output = Path(evidence)
                    sources = {"sender.json": root / "video_ssh_file_runs" / sender / "sender.json",
                               "receiver.json": root / "video_target_runs" / target / "receiver.json",
                               "algorithm.jsonl": records_path,
                               "comparison.json": root / "video_live_comparisons" / (result["comparison_id"] + ".json")}
                    for name, path in sources.items():
                        with path.open("rb") as original, (output / name).open("xb") as saved:
                            shutil.copyfileobj(original, saved)
                print("文件模型观察至算法逐帧对照：{}；发送 {} 帧，处理 {} 帧；远端报告 {}".format(
                    comparison["status"], comparison["sent"], comparison["processed"], sent["remote_report"]), flush=True)
            finally:
                server.close()
                thread.join(timeout=5)
                core.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_SSH_FILE_CONFIG"), "需要注入机隔离测试目录和策略")
    def test_actual_management_starts_remote_file_and_retrieves_report(self):
        config = json.loads(os.environ["HIL_TEST_SSH_FILE_CONFIG"])
        with tempfile.TemporaryDirectory(prefix="hil-ssh-file-web-") as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            root = Path(directory)
            udp.bind((config["destination"], 0))
            udp.settimeout(10)
            core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt",
                              ROOT / "artifacts/z_mission/model/hil_contract.json",
                              fixture(ROOT / "docs/interfaces/baseline", 3), root)
            base = os.environ.get("HIL_TEST_DEPLOYED_MANAGEMENT")
            server = thread = None
            if base is None:
                server = VideoManagementServer(root / "catalog.sqlite")
                thread = server.serve_in_thread()
                base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                    return json.load(response)
            try:
                core.start()
                payload = dict(config, remote_report_dir=config["remote_dir"], port=udp.getsockname()[1],
                               model_port=core.command_port, seconds=5, poll_ms=1, max_late_steps=0,
                               trigger="MANUAL", event=None, acknowledge=False)
                if os.environ.get('HIL_TEST_FILE_CONTRACT') == '1':
                    payload['model_contract'] = str(ROOT / 'artifacts/z_mission/model/hil_contract.json')
                    payload['require_contract_digest'] = False
                if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1':
                    payload['include_model_observation'] = True
                with self.assertRaises(HTTPError) as error:
                    request("/api/video/ssh-file-runs", payload)
                self.assertEqual(error.exception.code, 400)
                payload["acknowledge"] = True
                if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1':
                    payload['clock_only'] = True
                    with self.assertRaises(HTTPError) as error:
                        request('/api/video/ssh-file-runs', payload)
                    self.assertEqual(error.exception.code, 400)
                    payload['clock_only'] = False
                if os.environ.get('HIL_TEST_FILE_CONTRACT') == '1':
                    saved_contract = payload['model_contract']
                    payload['model_contract'] = None
                    payload['require_contract_digest'] = True
                    with self.assertRaises(HTTPError) as error:
                        request('/api/video/ssh-file-runs', payload)
                    self.assertEqual(error.exception.code, 400)
                    payload['model_contract'] = saved_contract
                    payload['require_contract_digest'] = False
                run_id = request("/api/video/ssh-file-runs", payload)["ssh_file_run_id"]
                deadline = time.monotonic() + 35
                while True:
                    result = request("/api/video/ssh-file-runs/" + run_id)
                    if result["state"] not in ("RUNNING", "STOPPING", "COLLECTING"):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.1)
                self.assertEqual(result["state"], "COMPLETED", result)
                if os.environ.get('HIL_TEST_FILE_CONTRACT') == '1':
                    self.assertEqual(result['model_contract'], payload['model_contract'])
                    self.assertIn('文件视频模型契约：quadrotor_hil', result['output'])
                self.assertEqual(result["sender_report"], "SAVED", result)
                self.assertEqual(result["sender_summary"]["frames_sent"], 1)
                report = request("/api/video/ssh-file-reports/" + run_id + "/sender")
                self.assertEqual(report["model_time_source"], "SSH_CCORE_STATUS_UNQUALIFIED")
                listing = request("/api/video/ssh-file-reports?run_id=SSH-FILE-NETWORK")
                self.assertIn(run_id, [item["report_id"] for item in listing])
                packets = []
                while not packets or not packets[-1][1] & 0x80:
                    packets.append(udp.recv(2048))
                metadata = extract_metadata(reassemble_h264(packets))[0]["metadata"]
                self.assertEqual(metadata["model_time_source"], "SSH_CCORE_STATUS_UNQUALIFIED")
                self.assertFalse(metadata["synchronization_qualified"])
                if os.environ.get('HIL_TEST_FILE_OBSERVATION') == '1':
                    observation = metadata['ssh_model_observation']
                    self.assertEqual(observation['source'], 'SSH_CCORE_STATUS_UNQUALIFIED')
                    self.assertFalse(observation['synchronization_qualified'])
                    self.assertEqual(observation['planned_model_step'], metadata['model_step'])
                    self.assertEqual(observation['state']['model_step'], observation['model_step'])
                    receipts = [event for event in report['events'] if event['kind'] == 'MODEL_STATUS_OBSERVED'
                                and event['receipt_sha256'] == observation['receipt_sha256']]
                    self.assertEqual(len(receipts), 1)
                    self.assertEqual(json.loads(receipts[0]['receipt_utf8'])['fields']['model_state'], observation['state'])
                print("管理页面接口完成真实文件跨机联调，注入机报告 {}".format(result["remote_report"]), flush=True)
            finally:
                if server is not None:
                    server.close()
                    thread.join(timeout=5)
                core.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_SSH_FILE_LONG_POLICY"), "需要注入机隔离连续视频策略")
    def test_actual_ssh_continuous_diagnostic_reports_misses(self):
        config = json.loads(os.environ["HIL_TEST_SSH_FILE_CONFIG"])
        remote_report = config["remote_dir"] + "/continuous-" + uuid.uuid4().hex + ".json"
        with tempfile.TemporaryDirectory(prefix="hil-ssh-file-continuous-") as directory:
            root = Path(directory)
            core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt",
                              ROOT / "artifacts/z_mission/model/hil_contract.json",
                              fixture(ROOT / "docs/interfaces/baseline", 3), root)
            probe = None
            try:
                core.start()
                probe = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
                    "--bind", config["destination"], "--port", "0", "--seconds", "8",
                    "--report", str(root / "probe.json"), "--inspect-sei"),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([probe.stdout], [], [], 10)[0])
                port = json.loads(probe.stdout.readline())["port"]
                command = [sys.executable, "-m", "video_injection.ssh_ccore_file_cli"]
                for key in ("ssh_target", "control_socket", "remote_dir", "remote_python", "remote_db",
                            "source", "destination", "interface"):
                    command.extend(("--" + key.replace("_", "-"), config[key]))
                command.extend(("--policy", os.environ["HIL_TEST_SSH_FILE_LONG_POLICY"], "--remote-report", remote_report,
                                "--model-port", str(core.command_port), "--port", str(port), "--seconds", "4",
                                "--max-late-steps", "1", "--manual", "--acknowledge-network"))
                result = subprocess.run(command, capture_output=True, text=True, timeout=40)
                _, error = probe.communicate(timeout=15)
                self.assertEqual(probe.returncode, 0, error)
                raw = subprocess.check_output(("ssh", "-S", config["control_socket"], "-o", "BatchMode=yes",
                                               config["ssh_target"], "cat", remote_report), timeout=10)
                sender = json.loads(raw)
                observed = json.loads((root / "probe.json").read_text(encoding="utf-8"))
                comparison = compare(sender, observed)
                self.assertGreater(sender["summary"]["frames_sent"], 0, result.stderr)
                self.assertEqual(sender["model_time_source"], "SSH_CCORE_STATUS_UNQUALIFIED")
                self.assertEqual(sum(comparison["counts"].values()), sender["summary"]["frames_sent"])
                print("连续诊断：进程退出 {}，状态 {}，摘要 {}，探针对照 {}；报告 {}".format(
                    result.returncode, sender["state"], sender["summary"], comparison["counts"], remote_report), flush=True)
            finally:
                if probe is not None and probe.poll() is None:
                    probe.terminate()
                    probe.communicate(timeout=5)
                core.close()

    def test_observation_disconnect_faults_and_keeps_report(self):
        links = json.loads(subprocess.check_output(("ip", "-j", "-4", "addr", "show", "up"), text=True))
        addresses = [(link["ifname"], info["local"]) for link in links for info in link.get("addr_info", [])
                     if info.get("scope") == "global"]
        if not addresses:
            self.skipTest("需要本机非回环 IPv4")
        interface, address = addresses[0]
        with tempfile.TemporaryDirectory(prefix="hil-ssh-file-disconnect-") as directory:
            root = Path(directory)
            video, database, report = root / "video.mp4", root / "catalog.sqlite", root / "report.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:size=64x64:rate=30",
                            "-frames:v", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)),
                           capture_output=True, check=True, timeout=30)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="DISCONNECT", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            mismatch = subprocess.run((sys.executable, "-m", "video_injection.ssh_file_receiver_cli",
                "--db", str(database), "--policy", policy, "--destination", address, "--source", address,
                "--interface", interface, "--port", "5004", "--report", str(report)),
                capture_output=True, text=True, timeout=10)
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertIn("触发方式或事件与注入机策略不一致", mismatch.stderr)
            self.assertFalse(report.exists())
            process = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.ssh_file_receiver_cli",
                "--db", str(database), "--policy", policy, "--destination", address, "--source", address,
                "--interface", interface, "--port", "5004", "--report", str(report), "--manual"),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 15)[0])
                self.assertEqual(json.loads(process.stdout.readline()), {"kind": "NEED_STATUS"})
                process.stdin.close()
                process.wait(timeout=10)
                self.assertNotEqual(process.returncode, 0)
                result = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(result["state"], "FAULT")
                self.assertEqual(result["summary"]["frames_sent"], 0)
                self.assertTrue(any(event["kind"] == "CLOCK_UNSYNC" for event in result["events"]))
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                for pipe in (process.stdin, process.stdout, process.stderr):
                    if pipe and not pipe.closed:
                        pipe.close()

    @unittest.skipUnless(os.environ.get("HIL_TEST_SSH_FILE_CONFIG"), "需要注入机隔离测试目录和策略")
    def test_actual_ssh_model_observation_drives_remote_file(self):
        config = json.loads(os.environ["HIL_TEST_SSH_FILE_CONFIG"])
        remote_report = config["remote_dir"] + "/trial-" + uuid.uuid4().hex + ".json"
        with tempfile.TemporaryDirectory(prefix="hil-ssh-file-network-") as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            root = Path(directory)
            udp.bind((config["destination"], 0))
            udp.settimeout(10)
            core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt",
                              ROOT / "artifacts/z_mission/model/hil_contract.json",
                              fixture(ROOT / "docs/interfaces/baseline", 3), root)
            try:
                core.start()
                command = [sys.executable, "-m", "video_injection.ssh_ccore_file_cli"]
                for key in ("ssh_target", "control_socket", "remote_dir", "remote_python", "remote_db", "policy",
                            "source", "destination", "interface"):
                    command.extend(("--" + key.replace("_", "-"), config[key]))
                command.extend(("--remote-report", remote_report, "--model-port", str(core.command_port),
                                "--port", str(udp.getsockname()[1]), "--seconds", "5", "--manual", "--acknowledge-network"))
                result = subprocess.run(command, capture_output=True, text=True, timeout=35)
                self.assertEqual(result.returncode, 0, result.stderr)
                packets = []
                while not packets or not packets[-1][1] & 0x80:
                    packets.append(udp.recv(2048))
                metadata = extract_metadata(reassemble_h264(packets))[0]["metadata"]
                self.assertEqual(metadata["run_id"], "SSH-FILE-NETWORK")
                self.assertNotIn("flight_state", metadata)
                self.assertEqual(metadata["model_time_source"], "SSH_CCORE_STATUS_UNQUALIFIED")
                self.assertFalse(metadata["synchronization_qualified"])
                raw = subprocess.check_output(("ssh", "-S", config["control_socket"], "-o", "BatchMode=yes",
                                               config["ssh_target"], "cat", remote_report), timeout=10)
                report = json.loads(raw)
                self.assertEqual(report["model_time_source"], "SSH_CCORE_STATUS_UNQUALIFIED")
                self.assertEqual(report["summary"]["frames_sent"], 1)
                sent = next(e for e in report["events"] if e["kind"] == "NETWORK_UDP_SENT")
                observed = next(e for e in report["events"] if e["kind"] == "MODEL_STATUS_OBSERVED")
                self.assertEqual(sent["model_receipt_sha256"], observed["receipt_sha256"])
                self.assertEqual(sent["model_step"], observed["model_step"])
                self.assertEqual(sent["sei_json_sha256"], extract_metadata(reassemble_h264(packets))[0]["json_sha256"])
                print("真实模型状态驱动注入机文件帧；远端报告 {}".format(remote_report), flush=True)
            finally:
                core.close()

    def test_real_model_drives_file_and_sei_without_claiming_flight_state(self):
        links = json.loads(subprocess.check_output(("ip", "-j", "-4", "addr", "show", "up"), text=True))
        addresses = [(link["ifname"], info["local"]) for link in links for info in link.get("addr_info", [])
                     if info.get("scope") == "global"]
        if not addresses:
            self.skipTest("需要本机非回环 IPv4")
        interface, address = addresses[0]
        with tempfile.TemporaryDirectory(prefix="hil-ssh-file-") as directory, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            root = Path(directory)
            video, database, report = root / "video.mp4", root / "catalog.sqlite", root / "report.json"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:size=64x64:rate=30",
                            "-frames:v", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)),
                           capture_output=True, check=True, timeout=30)
            with VideoCatalog(database) as catalog:
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="SSH-FILE", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            udp.bind((address, 0))
            udp.settimeout(10)
            core = LocalCcore(ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt",
                              ROOT / "artifacts/z_mission/model/hil_contract.json",
                              fixture(ROOT / "docs/interfaces/baseline", 3), root)
            process = None
            try:
                core.start()
                process = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.ssh_file_receiver_cli",
                    "--db", str(database), "--policy", policy, "--destination", address, "--source", address,
                    "--interface", interface, "--port", str(udp.getsockname()[1]), "--report", str(report), "--manual"),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
                diagnostics = io.StringIO()
                with redirect_stderr(diagnostics):
                    code = drive_receiver(CcoreModelClock(("127.0.0.1", core.command_port)), process, seconds=5, poll_ms=1)
                timing = json.loads(diagnostics.getvalue())
                self.assertEqual(timing["kind"], "MODEL_POLL_DIAGNOSTICS")
                self.assertGreater(timing["samples"], 0)
                self.assertLessEqual(timing["request_cycle_samples"], timing["samples"])
                if timing["request_cycle_samples"]:
                    self.assertGreater(timing["request_cycle_mean_ns"], 0)
                    self.assertGreaterEqual(timing["request_cycle_max_ns"], timing["request_cycle_mean_ns"])
                else:
                    self.assertIsNone(timing["request_cycle_mean_ns"])
                error = process.stderr.read()
                self.assertEqual(code, 0, error)
                packets = []
                while not packets or not packets[-1][1] & 0x80:
                    packets.append(udp.recv(2048))
                metadata = extract_metadata(reassemble_h264(packets))[0]["metadata"]
                self.assertEqual(metadata["run_id"], "SSH-FILE")
                self.assertNotIn("flight_state", metadata)
                self.assertEqual(metadata["model_time_source"], "SSH_CCORE_STATUS_UNQUALIFIED")
                self.assertFalse(metadata["synchronization_qualified"])
                result = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(result["model_time_source"], "SSH_CCORE_STATUS_UNQUALIFIED")
                self.assertEqual(result["summary"]["frames_sent"], 1)
                self.assertEqual(result["hardware_sync"], "NOT_VERIFIED")
                self.assertTrue(any(event["kind"] == "MODEL_STATUS_OBSERVED" for event in result["events"]))
            finally:
                if process is not None:
                    if process.poll() is None:
                        process.terminate()
                    process.wait(timeout=5)
                    for pipe in (process.stdin, process.stdout, process.stderr):
                        if pipe and not pipe.closed:
                            pipe.close()
                core.close()


if __name__ == "__main__":
    unittest.main()
