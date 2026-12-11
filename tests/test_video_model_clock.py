"""在独立启动的真实 C 模型上检查只读视频时间观察。"""

from pathlib import Path
import json
import socket
import subprocess
import tempfile
import threading
import time
import unittest

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from video_injection.model_clock import CcoreModelClock, ModelClockError


ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE = ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt"
MODEL_CONTRACT = ROOT / "artifacts/z_mission/model/hil_contract.json"


class VideoClockRejectionTests(unittest.TestCase):
    def test_inconsistent_time_is_rejected_with_actual_values(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
            peer.bind(("127.0.0.1", 0))
            peer.settimeout(5)
            def respond():
                data, address = peer.recvfrom(65536)
                request = json.loads(data)
                reply = {"request_id": request["request_id"], "accepted": True,
                         "fields": {"sequence": 4331, "sim_time_s": 4.330000549316187,
                                    "lifecycle": "RUNNING", "model_revision": 1,
                                    "model_state": {"model_step": 4331}}}
                peer.sendto(json.dumps(reply).encode("utf-8"), address)
            thread = threading.Thread(target=respond)
            thread.start()
            try:
                with self.assertRaisesRegex(ModelClockError, "sequence=4331.*sim_time_s=4.330000549316187"):
                    CcoreModelClock(peer.getsockname()).read()
            finally:
                thread.join(timeout=5)


@unittest.skipUnless(EXECUTABLE.is_file() and MODEL_CONTRACT.is_file(), "本机生成 C 模型不可用")
class VideoModelClockTests(unittest.TestCase):
    def test_snapshot_retry_after_locked_reset_boundary(self):
        generated = ROOT / "artifacts/z_mission/logs/generated/quadrotor_hil_ert_rtw"
        if not (generated / "model_rt_bridge.h").is_file():
            self.skipTest("四旋翼生成代码不可用")
        with tempfile.TemporaryDirectory() as directory:
            source = ROOT / "c_core/src"
            executable = Path(directory) / "retry-harness"
            model_sources = [generated / name for name in ("quadrotor_hil.c", "rtGetInf.c", "rtGetNaN.c", "rt_nonfinite.c")]
            core_sources = [source / name for name in ("fixed_wing_v3_tcp.c", "mission_controller.c",
                            "model_rt_wrapper.c", "local_udp.c", "hal_stub.c", "realtime.c", "control_arbiter.c")]
            subprocess.run(["gcc", "-O2", "-pthread", "-I" + str(generated), "-I" + str(source),
                            "-DMODEL_RT_BRIDGE_HEADER=model_rt_bridge.h", str(ROOT / "tests/video_snapshot_retry_harness.c"),
                            *map(str, model_sources + core_sources), "-lm", "-lrt", "-ljson-c", "-o", str(executable)],
                           check=True, capture_output=True, timeout=60)
            subprocess.run([str(executable)], check=True, timeout=3)

    def test_clock_only_candidate_from_actual_core(self):
        generated = ROOT / "artifacts/z_mission/logs/generated/quadrotor_hil_ert_rtw"
        if not (generated / "model_rt_bridge.h").is_file():
            self.skipTest("四旋翼生成代码不可用")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = ROOT / "c_core/src"
            model_sources = [generated / name for name in ("quadrotor_hil.c", "rtGetInf.c", "rtGetNaN.c", "rt_nonfinite.c")]
            core_sources = [source / name for name in ("main_rt.c", "fixed_wing_v3_tcp.c", "mission_controller.c",
                            "model_rt_wrapper.c", "local_udp.c", "hal_stub.c", "realtime.c", "control_arbiter.c")]
            executable = root / "candidate"
            subprocess.run(["gcc", "-O2", "-pthread", "-I" + str(generated), "-I" + str(source),
                            "-DMODEL_RT_BRIDGE_HEADER=model_rt_bridge.h", *map(str, model_sources + core_sources),
                            "-lm", "-lrt", "-ljson-c", "-o", str(executable)], check=True, capture_output=True, timeout=60)
            core = LocalCcore(executable, MODEL_CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), root)
            try:
                core.start()
                clock = CcoreModelClock(("127.0.0.1", core.command_port), clock_only=True)
                sample = clock.read()
                fields = json.loads(sample.receipt)["fields"]
                self.assertEqual(fields["model_state_scope"], "CLOCK_STEP_ONLY")
                self.assertEqual(sample.model_state, {"model_step": sample.model_step})
                self.assertEqual(sample.lifecycle, "RUNNING")
                self.assertFalse(sample.synchronization_qualified)
                full = CcoreModelClock(("127.0.0.1", core.command_port))
                self.assertIn("position", full.read().model_state)
                for _ in range(200):
                    sample = clock.read()
                    self.assertAlmostEqual(sample.sim_time_s, sample.model_step / 1000, places=6)
                reset = core.client.exchange({"request_id": "video-snapshot-reset", "cmd": "reset", "params": {}})
                self.assertTrue(reset["accepted"], reset)
                after_reset = CcoreModelClock(("127.0.0.1", core.command_port), clock_only=True).read()
                self.assertEqual(after_reset.model_step, 0)
                self.assertEqual(after_reset.lifecycle, "CONFIGURED")
            finally:
                core.close()

    def test_read_only_observation_from_actual_running_core(self):
        with tempfile.TemporaryDirectory() as directory:
            core = LocalCcore(EXECUTABLE, MODEL_CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3),
                              Path(directory))
            try:
                core.start()
                clock = CcoreModelClock(("127.0.0.1", core.command_port))
                first = clock.read()
                time.sleep(0.02)
                second = clock.read()
                self.assertEqual(first.lifecycle, "RUNNING")
                self.assertGreater(second.model_step, first.model_step)
                self.assertAlmostEqual(second.sim_time_s, second.model_step / 1000, places=6)
                self.assertGreaterEqual(second.round_trip_ns, 0)
                self.assertFalse(second.synchronization_qualified)
                self.assertEqual(json.loads(second.receipt)["fields"]["sequence"], second.model_step)
            finally:
                core.close()
            with self.assertRaises(ModelClockError):
                clock.read()


if __name__ == "__main__":
    unittest.main()
