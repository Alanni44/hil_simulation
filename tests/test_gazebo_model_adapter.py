"""实际生成模型适配器的 ABI 与运动输出测试。"""

import ctypes
import math
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ModelSample(ctypes.Structure):
    _fields_ = [("pose", ctypes.c_double * 7), ("state", ctypes.c_double * 32), ("state_size", ctypes.c_uint32)]


class GazeboModelAdapterTests(unittest.TestCase):
    def test_generated_fixed_wing_runs_through_generic_adapter(self):
        generated = ROOT / 'artifacts/generic_models/fixed_wing/logs/generated/fixed_wing_hil_ert_rtw'
        if not generated.is_dir():
            self.skipTest('缺少固定翼 Simulink 生成模型')
        with tempfile.TemporaryDirectory(prefix='hil-gazebo-fixed-adapter-') as directory:
            library = Path(directory) / 'adapter.so'
            subprocess.run(('bash', str(ROOT / 'scripts/build_gazebo_fixed_wing_adapter.sh'), str(library)),
                           check=True, capture_output=True, timeout=30)
            model = ctypes.CDLL(str(library))
            model.hil_gazebo_adapter_abi.restype = ctypes.c_uint32
            model.hil_gazebo_model_name.restype = ctypes.c_char_p
            model.hil_gazebo_state_schema.restype = ctypes.c_char_p
            model.hil_gazebo_input_schema.restype = ctypes.c_char_p
            model.hil_gazebo_input_size.restype = ctypes.c_uint32
            model.hil_gazebo_model_set_input.argtypes = [ctypes.POINTER(ctypes.c_double), ctypes.c_uint32]
            model.hil_gazebo_model_step.argtypes = [ctypes.POINTER(ModelSample)]
            self.assertEqual(model.hil_gazebo_adapter_abi(), 2)
            self.assertEqual(model.hil_gazebo_model_name(), b'fixed_wing_hil')
            self.assertEqual(model.hil_gazebo_state_schema(), b'NED_FRD_MOTION13_V1')
            self.assertEqual(model.hil_gazebo_input_schema(), b'FIXED_WING_AXIS_COMMAND_4_V1')
            self.assertEqual(model.hil_gazebo_input_size(), 4)
            self.assertEqual(model.hil_gazebo_model_initialize(), 0)
            try:
                self.assertNotEqual(model.hil_gazebo_model_set_input((ctypes.c_double * 4)(-0.1, 0, 0, 0), 4), 0)
                self.assertNotEqual(model.hil_gazebo_model_set_input((ctypes.c_double * 4)(0.5, 0, 1.1, 0), 4), 0)
                self.assertEqual(model.hil_gazebo_model_set_input((ctypes.c_double * 4)(0.8, 0, 0, 0), 4), 0)
                sample = ModelSample()
                for _ in range(3000):
                    self.assertEqual(model.hil_gazebo_model_step(ctypes.byref(sample)), 0)
                self.assertEqual(sample.state_size, 13)
                self.assertTrue(all(math.isfinite(x) for x in sample.state[:13]))
                self.assertGreater(abs(sample.state[0]), 0.1)
                self.assertAlmostEqual(sample.pose[0], -166 + sample.state[1])
                self.assertAlmostEqual(sample.pose[1], -166 + sample.state[0])
                self.assertAlmostEqual(sample.pose[2], 24 - sample.state[2])
                self.assertAlmostEqual(sum(value * value for value in sample.pose[3:7]), 1, places=6)
            finally:
                model.hil_gazebo_model_terminate()

    def test_generated_quadrotor_runs_through_generic_adapter(self):
        generated = ROOT / "artifacts/linux_target/l010-external-candidate-20261116T213624/generated/quadrotor_hil_ert_rtw"
        if not generated.is_dir():
            self.skipTest("缺少 Simulink 生成模型")
        with tempfile.TemporaryDirectory(prefix="hil-gazebo-model-adapter-") as directory:
            library = Path(directory) / "adapter.so"
            subprocess.run(("bash", str(ROOT / "scripts/build_gazebo_quadrotor_adapter.sh"), str(library)),
                           check=True, capture_output=True, timeout=30)
            model = ctypes.CDLL(str(library))
            model.hil_gazebo_adapter_abi.restype = ctypes.c_uint32
            model.hil_gazebo_model_name.restype = ctypes.c_char_p
            model.hil_gazebo_state_schema.restype = ctypes.c_char_p
            model.hil_gazebo_input_schema.restype = ctypes.c_char_p
            model.hil_gazebo_input_size.restype = ctypes.c_uint32
            model.hil_gazebo_model_set_input.argtypes = [ctypes.POINTER(ctypes.c_double), ctypes.c_uint32]
            model.hil_gazebo_model_step.argtypes = [ctypes.POINTER(ModelSample)]
            self.assertEqual(model.hil_gazebo_adapter_abi(), 2)
            self.assertEqual(model.hil_gazebo_model_name(), b"quadrotor_hil")
            self.assertEqual(model.hil_gazebo_state_schema(), b"NED_FRD_MOTION13_V1")
            self.assertEqual(model.hil_gazebo_input_schema(), b"MOTOR_COMMAND_4_V1")
            self.assertEqual(model.hil_gazebo_input_size(), 4)
            self.assertEqual(model.hil_gazebo_model_initialize(), 0)
            try:
                sample = ModelSample()
                invalid = (ctypes.c_double * 4)(1, 1, 1, 2)
                self.assertNotEqual(model.hil_gazebo_model_set_input(invalid, 4), 0)
                commands = (ctypes.c_double * 4)(1, 1, 1, 1)
                self.assertEqual(model.hil_gazebo_model_set_input(commands, 4), 0)
                for _ in range(3000):
                    self.assertEqual(model.hil_gazebo_model_step(ctypes.byref(sample)), 0)
                self.assertEqual(sample.state_size, 13)
                self.assertTrue(all(math.isfinite(x) for x in sample.state[:13]))
                self.assertLess(sample.state[2], -0.1)
                self.assertAlmostEqual(sample.pose[0], -166 + sample.state[1])
                self.assertAlmostEqual(sample.pose[1], -166 + sample.state[0])
                self.assertAlmostEqual(sample.pose[2], 24 - sample.state[2])
                self.assertAlmostEqual(sum(value * value for value in sample.pose[3:7]), 1, places=6)
            finally:
                model.hil_gazebo_model_terminate()


if __name__ == "__main__":
    unittest.main()
