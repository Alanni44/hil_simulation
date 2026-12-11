"""真实 C 模型状态经双伪终端发送草案同步帧。"""

import hashlib
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import termios
import tty
import unittest

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from scripts.verify_l004_model_boundary import Core, configuration, configure_and_start
from video_injection.catalog import VideoCatalog
from video_injection.model_state_profile import Motion13Profile
from video_injection.rtp_probe import reassemble_h264
from video_injection.rs422_draft import SyncFdReader, SyncFrameStream, encode_frame
from video_injection.rs422_playback_draft import DraftSyncPlayback
from video_injection.sei import extract_metadata
from video_injection.software_run import SoftwareVideoRun


ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE = ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt"
MODEL_CONTRACT = ROOT / "artifacts/z_mission/model/hil_contract.json"
FIXED_DIR = ROOT / "artifacts/generic_models/fixed_wing"
FIXED_CODE = FIXED_DIR / "logs/generated/fixed_wing_hil_ert_rtw"


@unittest.skipUnless(EXECUTABLE.is_file() and MODEL_CONTRACT.is_file(), "本机生成 C 模型不可用")
class CcoreRs422Tests(unittest.TestCase):
    def test_incompatible_contract_cannot_enable_v2(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contract.json"
            for change in ("unit", "frame", "step", "missing"):
                contract = json.loads(MODEL_CONTRACT.read_text(encoding="utf-8"))
                if change == "unit":
                    contract["state"]["units"]["north_m"] = "ft"
                elif change == "frame":
                    contract["state"]["frame"] = "ENU"
                elif change == "step":
                    contract["execution"]["step_s"] = 0.002
                else:
                    del contract["state"]["outputs"]["north_m"]
                path.write_text(json.dumps(contract), encoding="utf-8")
                with self.subTest(change=change), self.assertRaises(ValueError):
                    Motion13Profile.load(path)

    @unittest.skipUnless((FIXED_CODE / "model_rt_bridge.h").is_file(), "固定翼生成代码不可用")
    def test_fixed_wing_contract_and_generated_model_drive_v2(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / "fixed_wing_hil_rt"
            source_dir = ROOT / "c_core/src"
            model_sources = [FIXED_CODE / name for name in ("fixed_wing_hil.c", "rtGetInf.c", "rtGetNaN.c", "rt_nonfinite.c")]
            core_sources = [source_dir / name for name in ("main_rt.c", "fixed_wing_v3_tcp.c", "mission_controller.c",
                            "model_rt_wrapper.c", "local_udp.c", "hal_stub.c", "realtime.c", "control_arbiter.c")]
            subprocess.run(["gcc", "-O2", "-pthread", "-I" + str(FIXED_CODE), "-I" + str(source_dir),
                            "-DMODEL_RT_BRIDGE_HEADER=model_rt_bridge.h", *map(str, model_sources + core_sources),
                            "-lm", "-lrt", "-ljson-c", "-o", str(executable)], check=True, capture_output=True, timeout=60)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserved:
                reserved.bind(("127.0.0.1", 0))
                command_port = reserved.getsockname()[1]
            ports = [os.openpty(), os.openpty()]
            environment = dict(os.environ, HIL_ALLOW_NONRT="1", HIL_UDP_CMD_PORT=str(command_port),
                               HIL_UDP_STATUS_PORT="0", HIL_UDP_SENSOR_PORT="0", HIL_V3_TCP_PORT="0")
            process = subprocess.Popen([str(executable)], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                core = Core(("127.0.0.1", command_port))
                import time
                deadline = time.monotonic() + 3
                while True:
                    try:
                        if core.status().get("accepted"):
                            break
                    except (OSError, TimeoutError):
                        if process.poll() is not None or time.monotonic() >= deadline:
                            self.fail("固定翼 C 核心未启动")
                contract_path = FIXED_DIR / "hil_contract.json"
                contract = json.loads(contract_path.read_text(encoding="utf-8"))
                configure_and_start(core, configuration("fixed_wing_hil", contract, fixture(ROOT / "docs/interfaces/baseline", 3)))
                command = [sys.executable, "-m", "video_injection.ccore_rs422_draft_cli", "--model-port", str(command_port),
                           "--primary", os.ttyname(ports[0][1]), "--secondary", os.ttyname(ports[1][1]), "--baud", "115200",
                           "--epoch", "8", "--poll-ms", "100", "--seconds", "0.2", "--flight-state"]
                report = root / "fixed.jsonl"
                result = subprocess.run(command + ["--contract", str(MODEL_CONTRACT), "--report", str(report)],
                                        capture_output=True, text=True, timeout=15)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("模型契约名称", result.stderr)
                self.assertFalse(report.exists())
                result = subprocess.run(command + ["--contract", str(contract_path), "--report", str(report)],
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                frames = []
                for master, _ in ports:
                    self.assertTrue(select.select([master], [], [], 2)[0])
                    frames.append(SyncFrameStream().feed(os.read(master, 4096)))
                self.assertTrue(frames[0])
                self.assertEqual(frames[0], frames[1])
                self.assertEqual(len(frames[0][0].flight_state), 13)
                start = json.loads(report.read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(start["model_profile"]["model_name"], "fixed_wing_hil")
                self.assertEqual(start["model_profile"]["vehicle_kind"], "fixed_wing")
                self.assertEqual(start["model_profile"]["contract_content_binding"], "NOT_VERIFIED")
                sample = next(json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()
                              if json.loads(line)["kind"] == "MODEL_OBSERVATION")
                model_state = json.loads(sample["receipt_utf8"])["fields"]["model_state"]
                self.assertEqual(frames[0][0].flight_state[:3], tuple(model_state["position"][key]
                                                                      for key in ("north_m", "east_m", "down_m")))
            finally:
                process.terminate()
                process.wait(timeout=5)
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)

    def test_real_core_observations_are_sent_to_both_draft_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core = LocalCcore(EXECUTABLE, MODEL_CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), root)
            ports = [os.openpty(), os.openpty()]
            try:
                original = [termios.tcgetattr(slave) for _, slave in ports]
                core.start()
                report = root / "sync.jsonl"
                result = subprocess.run(
                    (sys.executable, "-m", "video_injection.ccore_rs422_draft_cli", "--model-port", str(core.command_port),
                     "--primary", os.ttyname(ports[0][1]), "--secondary", os.ttyname(ports[1][1]),
                     "--baud", "115200", "--epoch", "7", "--poll-ms", "100", "--seconds", "0.5", "--flight-state",
                     "--contract", str(MODEL_CONTRACT),
                     "--report", str(report)), capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                observations = []
                for master, _ in ports:
                    self.assertTrue(select.select([master], [], [], 2)[0])
                    observations.append(SyncFrameStream().feed(os.read(master, 4096)))
                self.assertTrue(observations[0])
                self.assertEqual(observations[0], observations[1])
                events = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
                started = next(item for item in events if item["kind"] == "STARTED")
                self.assertEqual(started["serial_mode"], "ASYNC_8N1")
                self.assertEqual(started["synchronous_rs422_adapter"], "NOT_IMPLEMENTED")
                samples = [item for item in events if item["kind"] == "MODEL_OBSERVATION"]
                self.assertEqual(len(samples), len(observations[0]))
                for frame, sample in zip(observations[0], samples):
                    receipt = sample["receipt_utf8"].encode("utf-8")
                    self.assertEqual(hashlib.sha256(receipt).hexdigest(), sample["receipt_sha256"])
                    self.assertEqual(json.loads(receipt)["fields"]["sequence"], frame.model_step)
                    self.assertEqual((frame.epoch, frame.state), (7, "RUNNING"))
                    self.assertEqual(len(frame.flight_state), 13)
                self.assertEqual([event["kind"] for event in events].count("DRIVER_WRITE"), 2 * len(samples))
                self.assertEqual([termios.tcgetattr(slave) for _, slave in ports], original)
                source = root / "source.mp4"
                subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                "color=red:size=64x64:rate=30", "-frames:v", "1", "-c:v", "libx264",
                                "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
                with VideoCatalog(root / "catalog.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(3)
                    asset = catalog.register(source, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                    with SoftwareVideoRun(catalog, policy, receiver.getsockname()) as run:
                        self.assertTrue(run.prepare(timeout=5))
                        bridge = DraftSyncPlayback(run, expected_flight_state=True)
                        master, slave = os.openpty()
                        try:
                            tty.setraw(slave)
                            os.write(master, encode_frame(observations[0][0]))
                            observation = SyncFdReader(slave).read(2)[0]
                            bridge.apply(observation, manual_trigger=True)
                            packets = []
                            while not packets or not packets[-1][1] & 0x80:
                                packets.append(receiver.recv(2048))
                            metadata = extract_metadata(reassemble_h264(packets))[0]["metadata"]
                            flight = metadata["flight_state"]
                            state = json.loads(samples[0]["receipt_utf8"])["fields"]["model_state"]
                            self.assertEqual(flight["source"], "RS422_DRAFT_CCORE_V2")
                            self.assertEqual(flight["model_step"], metadata["model_step"])
                            self.assertEqual(flight["snapshot"]["position"], state["position"])
                            self.assertEqual(flight["snapshot"]["orientation"], state["orientation"])
                            self.assertEqual(flight["frame_sha256"], hashlib.sha256(encode_frame(observations[0][0])).hexdigest())
                        finally:
                            os.close(master)
                            os.close(slave)
            finally:
                core.close()
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)


if __name__ == "__main__":
    unittest.main()
