"""实际 MATLAB 接收端与视频适配器联调；不代表实时或算法消费验收。"""

import hashlib
import json
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import Request, urlopen

from video_injection.live_source import LiveFrame
from video_injection.live_odometry import OdometryCache, OdometryObservation
from video_injection.live_software_run import SoftwareLiveVideoRun
from video_injection.catalog import VideoCatalog
from video_injection.model_clock import CcoreModelClock
from video_injection.rs422_draft import SyncFrame, SyncObservation, decode_frame, encode_frame
from video_injection.rs422_playback_draft import DraftSyncPlayback
from video_injection.software_run import SoftwareVideoRun
from video_injection.management_http import VideoManagementServer
from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture


@unittest.skipUnless(shutil.which("matlab"), "未安装 MATLAB")
class MatlabReceiverTests(unittest.TestCase):
    def test_live_frame_join_in_matlab_and_simulink(self):
        project = Path(__file__).resolve().parents[1]
        command = ("try; addpath('{}'); test_hil_video_live_frame_join; "
                   "catch e; disp(getReport(e)); exit(1); end; exit(0)").format(project / 'matlab_scripts')
        result = subprocess.run(('matlab', '-nodisplay', '-nosplash', '-nodesktop', '-r', command),
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_live_state_aligner_in_matlab_and_simulink(self):
        project = Path(__file__).resolve().parents[1]
        command = ("try; addpath('{}'); test_hil_video_live_state_aligner; "
                   "catch e; disp(getReport(e)); exit(1); end; exit(0)").format(project / 'matlab_scripts')
        result = subprocess.run(('matlab', '-nodisplay', '-nosplash', '-nodesktop', '-r', command),
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_simulink_decodes_real_late_observation_over_rtp(self):
        from video_injection.continuous_encoder import ContinuousH264Encoder
        from video_injection.decode import decode_frame
        from video_injection.rtp import H264RtpPacketizer, RtpUdpSender
        from video_injection.rtp_probe import reassemble_h264
        from video_injection.sei import insert_metadata
        project = Path(__file__).resolve().parents[1]
        evidence = Path('/home/user/桌面/无人机视觉评估-mtVXfK/模型驱动航拍-vrm6_ao_')
        video = evidence.parent / 'VisDrone_0003.mp4'
        if not (evidence / 'run/algorithm.jsonl').is_file() or not video.is_file():
            self.skipTest('缺少真实航拍联调证据')
        rows = [json.loads(line) for line in (evidence / 'run/algorithm.jsonl').read_text(encoding='utf-8').splitlines()]
        metadata = next(item['metadata'] for item in rows if 'observed_flight_state' in item['metadata'])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with VideoCatalog(root / 'catalog.sqlite') as catalog:
                asset_id = catalog.register(video, operator='test')
                asset = catalog.load_asset(asset_id)
                frame = decode_frame(asset, metadata['frame_index'])
            self.assertEqual(frame.pixels_sha256, metadata['pixels_sha256'])
            with socket.socket() as reserve:
                reserve.bind(('127.0.0.1', 0))
                sink_port = reserve.getsockname()[1]
            ready, result = root / 'ready', root / 'result.json'
            command = ("try; addpath('{}'); test_hil_video_observed_stream({},'{}','{}','{}'); "
                       "catch e; disp(getReport(e)); exit(1); end; exit(0)").format(
                           project / 'matlab_scripts', sink_port, ready, result, metadata['run_id'])
            matlab = subprocess.Popen(('matlab', '-nodisplay', '-nosplash', '-nodesktop', '-r', command),
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            receiver = None
            try:
                deadline = time.monotonic() + 90
                while not ready.exists():
                    if matlab.poll() is not None or time.monotonic() > deadline:
                        self.fail('Simulink 未就绪：' + matlab.communicate(timeout=5)[0])
                    time.sleep(0.1)
                receiver = subprocess.Popen((sys.executable, '-u', '-m', 'video_injection.target_receiver_cli',
                    '--bind', '127.0.0.1', '--port', '0', '--sink-host', '127.0.0.1', '--sink-port', str(sink_port),
                    '--run-id', metadata['run_id'], '--seconds', '10', '--decoder', 'native57',
                    '--report', str(root / 'receiver.json')), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
                address = json.loads(receiver.stdout.readline())['bind']
                with ContinuousH264Encoder(intra_only=True) as encoder:
                    encoded = encoder.encode(frame, model_step=metadata['model_step'])
                access_unit, _ = insert_metadata(reassemble_h264(encoded), metadata)
                packets = H264RtpPacketizer(ssrc=123).packetize(access_unit, model_step=metadata['model_step'])
                with RtpUdpSender(tuple(address), bind=('127.0.0.1', 0)) as sender:
                    sender.send(packets)
                output, _ = matlab.communicate(timeout=60)
                self.assertEqual(matlab.returncode, 0, output)
                result = json.loads(result.read_text(encoding='utf-8'))
                obs = metadata['observed_flight_state']
                self.assertTrue(result['valid'])
                self.assertEqual((result['planned_step'], result['observed_step'], result['lateness_steps']),
                                 (obs['planned_model_step'], obs['model_step'], obs['lateness_steps']))
                self.assertEqual(result['state'][:3], [obs['snapshot']['position'][key]
                                                        for key in ('north_m', 'east_m', 'down_m')])
            finally:
                for process in (receiver, matlab):
                    if process is not None and process.poll() is None:
                        process.terminate()
                    if process is not None:
                        process.communicate(timeout=10)

    def test_matlab_decodes_actual_late_flight_observation(self):
        project = Path(__file__).resolve().parents[1]
        actual = Path('/home/user/桌面/无人机视觉评估-mtVXfK/模型驱动航拍-vrm6_ao_/run/algorithm.jsonl')
        if not actual.is_file():
            self.skipTest('缺少实际迟到状态记录')
        rows = [json.loads(line) for line in actual.read_text(encoding='utf-8').splitlines()]
        row = next(item for item in rows if 'observed_flight_state' in item['metadata'])
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / 'sei.json'
            data.write_text(json.dumps(row['metadata'], ensure_ascii=False), encoding='utf-8')
            script_dir = project / 'matlab_scripts'
            command = ("try; addpath('{}'); test_hil_video_observed_record('{}'); "
                       "catch e; disp(getReport(e)); exit(1); end; exit(0)").format(script_dir, data)
            result = subprocess.run(('matlab', '-nodisplay', '-nosplash', '-nodesktop', '-r', command),
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_real_matlab_receives_and_acknowledges_video_frame(self):
        self._run_receiver("test_hil_video_receiver")

    def test_running_simulink_model_receives_video_frame(self):
        self._run_receiver("test_hil_video_simulink_stream", use_management=True)

    def test_real_ccore_flight_state_reaches_matlab(self):
        root = Path(__file__).resolve().parents[1]
        if not (root / "artifacts/z_mission/bin/quadrotor_hil_rt").is_file():
            self.skipTest("本机 C 模型不可用")
        self._run_receiver("test_hil_video_receiver", use_ccore=True)

    def test_real_ccore_flight_state_reaches_running_simulink(self):
        root = Path(__file__).resolve().parents[1]
        if not (root / "artifacts/z_mission/bin/quadrotor_hil_rt").is_file():
            self.skipTest("本机 C 模型不可用")
        self._run_receiver("test_hil_video_simulink_stream", use_ccore=True)

    def test_simulink_receives_matched_live_odometry(self):
        self._run_receiver("test_hil_video_simulink_stream", use_odometry=True)

    def test_simulink_receives_rs422_v2_model_state(self):
        root = Path(__file__).resolve().parents[1]
        if not (root / "artifacts/z_mission/bin/quadrotor_hil_rt").is_file():
            self.skipTest("本机 C 模型不可用")
        self._run_receiver("test_hil_video_simulink_stream", use_rs422=True)

    def _run_receiver(self, entrypoint, use_ccore=False, use_odometry=False, use_rs422=False, use_management=False):
        pixels = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                 "color=red:size=1280x720:rate=30", "-frames:v", "1", "-pix_fmt", "yuv420p",
                                 "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ready, result, report = root / "ready", root / "result.json", root / "report.json"
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserve:
                reserve.bind(("127.0.0.1", 0))
                port = reserve.getsockname()[1]
            script_dir = Path(__file__).resolve().parents[1] / "matlab_scripts"
            command = ("try; addpath('{}'); {}({},'{}','{}',{}); "
                       "catch e; disp(getReport(e)); exit(1); end; exit(0)").format(
                           script_dir, entrypoint, port, ready, result, "true" if use_odometry else "false")
            matlab = subprocess.Popen(("matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r", command),
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            receiver = None
            core = None
            management = None
            try:
                deadline = time.monotonic() + 60
                while not ready.exists() and matlab.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not ready.exists():
                    if matlab.poll() is None:
                        matlab.terminate()
                    output, _ = matlab.communicate(timeout=10)
                    self.fail("MATLAB 未就绪：" + output)
                if entrypoint == "test_hil_video_simulink_stream":
                    time.sleep(1)
                if use_management:
                    management = VideoManagementServer(root / "catalog.sqlite")
                    management_thread = management.serve_in_thread()
                    base = "http://{}:{}".format(*management.address)
                    def request(path, payload=None):
                        body = None if payload is None else json.dumps(payload).encode("utf-8")
                        headers = {} if body is None else {"Content-Type": "application/json"}
                        with urlopen(Request(base + path, data=body, headers=headers), timeout=10) as response:
                            return json.load(response)
                    target_id = request("/api/video/target-runs", {"mode": "simulink", "sink_port": port,
                        "bind": "127.0.0.1", "port": 0, "run_id": "R1", "seconds": 4,
                        "decoder": "native57", "acknowledge": True, "warmup": True})["target_run_id"]
                    report = root / "video_target_runs" / target_id / "receiver.json"
                    deadline = time.monotonic() + 10
                    while True:
                        listening = request("/api/video/target-runs/" + target_id)
                        if listening["state"] == "LISTENING":
                            break
                        self.assertEqual(listening["state"], "PREPARING", listening)
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                else:
                    receiver = subprocess.Popen(
                        (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                         "--port", "0", "--sink-host", "127.0.0.1", "--sink-port", str(port), "--run-id", "R1",
                         "--seconds", "8" if use_ccore or use_rs422 else "2", "--report", str(report), "--decoder", "native57"),
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
                    listening = json.loads(receiver.stdout.readline())
                if use_ccore or use_rs422:
                    project = Path(__file__).resolve().parents[1]
                    video, database, sender_report = root / "source.mp4", root / "catalog.sqlite", root / "sender.json"
                    subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                    "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                                    "-pix_fmt", "yuv420p", str(video)), capture_output=True, check=True, timeout=30)
                    with VideoCatalog(database) as catalog:
                        asset = catalog.register(video, operator="试验员")
                        annotation_id = catalog.add_annotation(asset, 0, label="目标甲", phase="巡航",
                                                               details={"target_id": "T1"}, operator="试验员")
                        policy = catalog.add_policy(asset, run_id="R1", model_version="M", scene_version="S",
                                                    trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                    core = LocalCcore(project / "artifacts/z_mission/bin/quadrotor_hil_rt",
                                      project / "artifacts/z_mission/model/hil_contract.json",
                                      fixture(project / "docs/interfaces/baseline", 3), root)
                    core.start()
                    if use_rs422:
                        with VideoCatalog(database) as catalog, SoftwareVideoRun(catalog, policy, tuple(listening["bind"])) as run:
                            self.assertTrue(run.prepare(timeout=5))
                            sample = CcoreModelClock(("127.0.0.1", core.command_port)).read()
                            expected_state = sample.model_state
                            values = tuple(expected_state["position"][key] for key in ("north_m", "east_m", "down_m")) + \
                                tuple(expected_state[key] for key in ("vn_mps", "ve_mps", "vd_mps")) + \
                                tuple(expected_state["orientation"][key] for key in ("q_w", "q_x", "q_y", "q_z")) + \
                                tuple(expected_state[key] for key in ("p_radps", "q_radps", "r_radps"))
                            frame = SyncFrame(7, sample.model_step, sample.model_step * 1_000_000, "RUNNING", values)
                            observation = SyncObservation(decode_frame(encode_frame(frame)), time.monotonic_ns())
                            DraftSyncPlayback(run, expected_flight_state=True).apply(observation, manual_trigger=True)
                    else:
                        sender = subprocess.run((sys.executable, "-m", "video_injection.ccore_software_cli",
                                             "--db", str(database), "--policy", policy, "--model-port", str(core.command_port),
                                             "--port", str(listening["bind"][1]), "--seconds", "0.02", "--manual",
                                             "--report", str(sender_report)), capture_output=True, text=True, timeout=30)
                        self.assertEqual(sender.returncode, 0, sender.stderr)
                else:
                    odometry = None
                    if use_odometry:
                        cache = OdometryCache(max_age_ns=1_000_000)
                        cache.add(OdometryObservation(1, 7_999_500_000, "/odom", "world", "body",
                                                      (1.0, 2.0, 3.0), (0.1, 0.2, 0.3, 0.9),
                                                      (4.0, 5.0, 6.0), (0.4, 0.5, 0.6)))
                        odometry = cache.match(1, 8_000_000_000)
                    with SoftwareLiveVideoRun(tuple(listening["bind"]), source_id="camera", run_id="R1") as run:
                        run.observe_clock(epoch=1, sim_time_ns=8_000_000_000, state="RUNNING")
                        run.offer(LiveFrame(1, 0, 8_000_000_000, pixels, odometry,
                                            "MATCHED" if use_odometry else "NOT_CONFIGURED"))
                if use_management:
                    deadline = time.monotonic() + 15
                    while True:
                        state = request("/api/video/target-runs/" + target_id)
                        if state["state"] not in ("PREPARING", "LISTENING", "STOPPING"):
                            break
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                    self.assertEqual(state["state"], "COMPLETED", state)
                else:
                    _, error = receiver.communicate(timeout=15)
                matlab_output, _ = matlab.communicate(timeout=25)
                self.assertEqual(matlab.returncode, 0, matlab_output)
                if receiver is not None:
                    self.assertEqual(receiver.returncode, 0, error)
                data = json.loads(result.read_text(encoding="utf-8"))
                if use_rs422:
                    self.assertTrue(data["state_valid"])
                    self.assertEqual(data["state_source"], 3)
                    self.assertEqual(data["sim_time_ns"], expected_state["model_step"] * 1_000_000)
                    self.assertEqual(data["flight_state"][0:3], [expected_state["position"][key] for key in
                                                               ("north_m", "east_m", "down_m")])
                    self.assertEqual(json.loads(data["sei_json"])["flight_state"]["source"], "RS422_DRAFT_CCORE_V2")
                elif use_ccore:
                    sender_data = json.loads(sender_report.read_text(encoding="utf-8"))
                    sent = next(item for item in sender_data["events"] if item["kind"] == "LOCAL_UDP_SENT")
                    observed = next(item for item in sender_data["events"] if item["kind"] == "MODEL_STATUS_OBSERVED"
                                    and item["receipt_sha256"] == sent["model_receipt_sha256"])
                    state = json.loads(observed["receipt_utf8"])["fields"]["model_state"]
                    self.assertTrue(data["state_valid"])
                    self.assertEqual((data["state_source"], data["state_age_ns"]), (1, 0))
                    self.assertEqual(data["sim_time_ns"], state["model_step"] * 1_000_000)
                    self.assertEqual(data["flight_state"][0:3], [state["position"][key] for key in
                                                               ("north_m", "east_m", "down_m")])
                    self.assertEqual(data["flight_state"][6:10], [state["orientation"][key] for key in
                                                                 ("q_w", "q_x", "q_y", "q_z")])
                    sei = json.loads(data["sei_json"])
                    self.assertEqual(hashlib.sha256(data["sei_json"].encode("utf-8")).hexdigest(), sent["sei_json_sha256"])
                    self.assertEqual(sei["annotations"][0]["annotation_id"], annotation_id)
                    self.assertEqual(sei["annotations"][0]["label"], "目标甲")
                    self.assertEqual(sei["model_step"], state["model_step"])
                else:
                    self.assertEqual((data["frame_index"], data["sim_time_ns"], data["rtp_timestamp"]),
                                     (0, 8_000_000_000, 720000))
                    self.assertEqual(data["y_first"], pixels[0])
                    if use_odometry:
                        self.assertTrue(data["state_valid"])
                        self.assertEqual(data["state_source"], 2)
                        self.assertEqual(data["state_age_ns"], 500_000)
                        self.assertEqual(data["flight_state"], [1.0, 2.0, 3.0, 4.0, 5.0, 6.0,
                                                                0.9, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6])
                receiver_data = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(receiver_data["frames"][0]["status"], "PEER_BYTES_ACKNOWLEDGED")
                if use_management:
                    self.assertEqual(receiver_data["simulink_warmup"]["status"], "ACKNOWLEDGED")
                    self.assertEqual(len(receiver_data["frames"]), 1)
            finally:
                if management is not None:
                    management.close()
                    management_thread.join(timeout=5)
                if core is not None:
                    core.close()
                for process in (receiver, matlab):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        try:
                            process.communicate(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.communicate()


if __name__ == "__main__":
    unittest.main()
