"""新构建的固定翼 C 核心报告真实构建契约摘要。"""

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

from scripts.verify_l004_model_boundary import Core, configuration, configure_and_start
from scripts.verify_l007_canplayer_session_vcan import fixture
from video_injection.model_clock import CcoreModelClock
from video_injection.ssh_ccore_file_cli import inspect_model_contract


ROOT = Path(__file__).resolve().parents[1]
FIXED = ROOT / "artifacts/generic_models/fixed_wing"


@unittest.skipUnless(shutil.which("matlab") and shutil.which("gcc") and (FIXED / "fixed_wing_hil.slx").is_file(),
                     "缺少 MATLAB、GCC 或固定翼模型")
class ContractBindingTests(unittest.TestCase):
    def test_build_digest_is_reported_and_rejects_same_name_changed_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task, result = root / "task.json", root / "result.json"
            contract_path = FIXED / "hil_contract.json"
            task.write_text(json.dumps({"model_name": "fixed_wing_hil", "slx_path": str(FIXED / "fixed_wing_hil.slx"),
                                        "contract_path": str(contract_path), "output_dir": str(root / "build"),
                                        "executable_dir": str(root / "bin"), "matlab_version": "R2018b",
                                        "package_root": str(FIXED), "dependency_paths": []}), encoding="utf-8")
            command = "try; addpath('{}'); build_script('{}','{}'); catch e; disp(getReport(e)); exit(1); end; exit(0)".format(
                ROOT / "matlab_scripts", task, result)
            built = subprocess.run(("matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r", command),
                                   capture_output=True, text=True, timeout=180)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            build_result = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(build_result["code"], 0, built.stdout + "\n" + build_result["message"])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserved:
                reserved.bind(("127.0.0.1", 0))
                command_port = reserved.getsockname()[1]
            ports = [os.openpty(), os.openpty()]
            environment = dict(os.environ, HIL_ALLOW_NONRT="1", HIL_UDP_CMD_PORT=str(command_port),
                               HIL_UDP_STATUS_PORT="0", HIL_UDP_SENSOR_PORT="0", HIL_V3_TCP_PORT="0")
            process = subprocess.Popen([build_result["exe_path"]], env=environment,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
                            self.fail("固定翼核心未启动")
                contract = json.loads(contract_path.read_text(encoding="utf-8"))
                configure_and_start(core, configuration("fixed_wing_hil", contract, fixture(ROOT / "docs/interfaces/baseline", 3)))
                expected_sha = hashlib.sha256(contract_path.read_bytes()).hexdigest()
                self.assertEqual(CcoreModelClock(("127.0.0.1", command_port)).read().model_contract_sha256, expected_sha)
                other = root / "other-contract.json"
                other.write_text(json.dumps({**contract, "test_description": "different bytes"}), encoding="utf-8")
                matched_clock = CcoreModelClock(("127.0.0.1", command_port))
                self.assertEqual(inspect_model_contract(matched_clock, contract_path, require_digest=True)[2], expected_sha)
                with self.assertRaisesRegex(ValueError, "契约摘要"):
                    inspect_model_contract(matched_clock, other, require_digest=True)
                report = root / "report.jsonl"
                cli = [sys.executable, "-m", "video_injection.ccore_rs422_draft_cli", "--model-port", str(command_port),
                       "--primary", os.ttyname(ports[0][1]), "--secondary", os.ttyname(ports[1][1]), "--baud", "115200",
                       "--epoch", "1", "--poll-ms", "100", "--seconds", "0.2", "--flight-state", "--report", str(report)]
                mismatch = subprocess.run(cli + ["--contract", str(other)], capture_output=True, text=True, timeout=15)
                self.assertNotEqual(mismatch.returncode, 0)
                self.assertIn("契约摘要", mismatch.stderr)
                self.assertFalse(report.exists())
                matched = subprocess.run(cli + ["--contract", str(contract_path)], capture_output=True, text=True, timeout=15)
                self.assertEqual(matched.returncode, 0, matched.stderr)
                start = json.loads(report.read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(start["model_profile"]["contract_content_binding"], "MATCHES_REPORTED_BUILD_DIGEST")
                self.assertEqual(start["model_profile"]["contract_sha256"], expected_sha)
                if os.environ.get("HIL_TEST_GAZEBO") == "1":
                    from video_injection.gazebo_pose_cli import run
                    with self.assertRaisesRegex(ValueError, "契约摘要不匹配"):
                        run(command_port, other, (-166, -166, 30), 0.2, 1, "camera_carrier", require_contract_digest=True)
                    output = io.StringIO()
                    with redirect_stdout(output):
                        run(command_port, contract_path, (-166, -166, 30), 0.2, 2, "camera_carrier", require_contract_digest=True)
                    self.assertIn("摘要校验：匹配", output.getvalue())
                    lines = [line for line in output.getvalue().splitlines() if "已发布 ENU 位姿" in line]
                    self.assertGreater(len(lines), 1)
                    last = [float(value) for value in lines[-1].split("已发布 ENU 位姿 ", 1)[1].split()]
                    pose = subprocess.run(("bash", str(ROOT / "scripts/gazebo_video_scene.sh"), "model", "-m",
                                           "camera_carrier", "-p"), capture_output=True, text=True, timeout=5, check=True)
                    for expected, actual in zip(last, map(float, pose.stdout.split())):
                        self.assertAlmostEqual(expected, actual, delta=0.03)
                    print("固定翼标准构建契约摘要 {} 匹配；同名改动契约被拒绝；Gazebo 载体已跟随".format(expected_sha), flush=True)
            finally:
                process.terminate()
                process.wait(timeout=5)
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)


if __name__ == "__main__":
    unittest.main()
