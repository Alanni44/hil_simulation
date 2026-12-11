"""真实候选核心的时钟负载诊断；非实时结果不得当作实时合格。"""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = ROOT / "artifacts/ssh-file-observation-yrXrFf/snapshot-retry-r7Sfiu/candidate"


@unittest.skipUnless(CANDIDATE.is_file(), "缺少隔离候选核心")
class ClockLoadDiagnosticTests(unittest.TestCase):
    def test_actual_candidate_records_realtime_qualification(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "result"
            completed = subprocess.run((sys.executable, "-m", "scripts.measure_video_clock_realtime",
                "--executable", str(CANDIDATE), "--output", str(output), "--seconds", "0.5",
                "--clock-only", "--allow-nonrt"), cwd=ROOT, capture_output=True, text=True, timeout=20)
            report = json.loads((output / "result.json").read_text(encoding="utf-8"))
            self.assertGreater(report["samples"], 0, completed.stdout + completed.stderr)
            self.assertEqual(report["model_name"], "quadrotor_hil")
            self.assertEqual(report["production_realtime_acceptance"], "NOT_VERIFIED")
            self.assertEqual(report["hardware_sync"], "NOT_VERIFIED")
            if report["core_stats"]["non_realtime"]:
                self.assertEqual(report["status"], "NOT_QUALIFIED")
                self.assertNotEqual(completed.returncode, 0)


FIXED = ROOT / "artifacts/generic_models/fixed_wing"
GENERATED = FIXED / "logs/generated/fixed_wing_hil_ert_rtw"


@unittest.skipUnless(shutil.which("gcc") and (GENERATED / "model_rt_bridge.h").is_file(), "缺少固定翼生成代码或编译器")
class FixedWingClockLoadDiagnosticTests(unittest.TestCase):
    def test_actual_fixed_wing_uses_selected_contract(self):
        source = ROOT / "c_core/src"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / "fixed_wing_hil_rt"
            model_files = [GENERATED / name for name in ("fixed_wing_hil.c", "rtGetInf.c", "rtGetNaN.c", "rt_nonfinite.c")]
            core_files = [source / name for name in ("main_rt.c", "fixed_wing_v3_tcp.c", "mission_controller.c",
                          "model_rt_wrapper.c", "local_udp.c", "hal_stub.c", "realtime.c", "control_arbiter.c")]
            subprocess.run(["gcc", "-O2", "-pthread", "-I" + str(GENERATED), "-I" + str(source),
                            "-DMODEL_RT_BRIDGE_HEADER=model_rt_bridge.h", *map(str, model_files + core_files),
                            "-lm", "-lrt", "-ljson-c", "-o", str(executable)], check=True, capture_output=True, timeout=60)
            output = root / "diagnostic"
            completed = subprocess.run((sys.executable, "-m", "scripts.measure_video_clock_realtime",
                "--executable", str(executable), "--contract", str(FIXED / "hil_contract.json"),
                "--output", str(output), "--seconds", "0.5", "--allow-nonrt"),
                cwd=ROOT, capture_output=True, text=True, timeout=20)
            report = json.loads((output / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(report["model_name"], "fixed_wing_hil")
            self.assertEqual(report["errors"], [], completed.stdout + completed.stderr)
            self.assertGreater(report["samples"], 0)
            self.assertEqual(report["hardware_sync"], "NOT_VERIFIED")
            self.assertEqual(report["production_realtime_acceptance"], "NOT_VERIFIED")
