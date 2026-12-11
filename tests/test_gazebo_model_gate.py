"""在独立的真实 C 模型上验证 Gazebo 帧的模型状态门控。"""

from pathlib import Path
import tempfile
import time
import unittest

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from video_injection.gazebo_raw_cli import ModelFrameGate


ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE = ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt"
CONTRACT = ROOT / "artifacts/z_mission/model/hil_contract.json"


@unittest.skipUnless(EXECUTABLE.is_file() and CONTRACT.is_file(), "本机生成 C 模型不可用")
class GazeboModelGateTests(unittest.TestCase):
    def test_actual_model_contract_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            core = LocalCcore(EXECUTABLE, CONTRACT, fixture(ROOT / 'docs/interfaces/baseline', 3), Path(directory))
            try:
                core.start()
                gate = ModelFrameGate(core.command_port, contract=CONTRACT)
                self.assertTrue(gate.allow())
                with self.assertRaisesRegex(ValueError, '位姿桥启动契约摘要不一致'):
                    ModelFrameGate(core.command_port, contract=CONTRACT, expected_contract_sha256='0' * 64)
                with self.assertRaisesRegex(ValueError, '模型名称|契约摘要'):
                    ModelFrameGate(core.command_port, contract=ROOT / 'artifacts/generic_models/fixed_wing/hil_contract.json')
                if gate.contract_sha256 is None:
                    with self.assertRaisesRegex(ValueError, '严格模式'):
                        ModelFrameGate(core.command_port, contract=CONTRACT, require_contract_digest=True)
                with self.assertRaisesRegex(ValueError, '需要模型契约'):
                    ModelFrameGate(core.command_port, require_contract_digest=True)
            finally:
                core.close()

    def test_actual_model_pause_and_resume_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            core = LocalCcore(EXECUTABLE, CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), Path(directory))
            try:
                core.start()
                gate = ModelFrameGate(core.command_port)
                self.assertTrue(gate.allow())
                for command, expected in (("pause", "PAUSED"), ("resume", "RUNNING")):
                    reply = core.client.exchange({"request_id": "gate-" + command, "cmd": command, "params": {}})
                    self.assertTrue(reply["accepted"])
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        if gate.clock.read().lifecycle == expected:
                            break
                        time.sleep(0.01)
                    else:
                        self.fail("模型未进入 " + expected)
                    self.assertEqual(gate.allow(), expected == "RUNNING")
                self.assertEqual(gate.paused_frames, 1)
            finally:
                core.close()


if __name__ == "__main__":
    unittest.main()
