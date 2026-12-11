"""对实际运行环境执行只读检查，不模拟目标设备。"""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.request import urlopen

from video_injection.management_http import VideoManagementServer


ROOT = Path(__file__).resolve().parents[1]


class VideoTargetPreflightTests(unittest.TestCase):
    def test_management_exposes_actual_local_read_only_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            server = VideoManagementServer(Path(directory) / "catalog.sqlite")
            thread = server.serve_in_thread()
            try:
                url = "http://{}:{}/api/video/target-preflight".format(*server.address)
                with urlopen(url, timeout=40) as response:
                    report = json.load(response)
                self.assertEqual(report["format"], "HIL_VIDEO_TARGET_PREFLIGHT_V1")
                self.assertIn("lo", [item["name"] for item in report["network_interface_details"]])
                self.assertIsInstance(report["pnp_serial_candidates"], list)
            finally:
                server.close()
                thread.join(timeout=5)

    def test_reports_actual_interpreter_and_installed_capabilities(self):
        result = subprocess.run((sys.executable, str(ROOT / "scripts/video_target_preflight.py")),
                                capture_output=True, text=True, check=True, timeout=30)
        report = json.loads(result.stdout)
        self.assertEqual(report["format"], "HIL_VIDEO_TARGET_PREFLIGHT_V1")
        self.assertEqual(report["python"]["executable"], sys.executable)
        self.assertEqual(report["basic_requirements"]["python_3_10_or_newer"], sys.version_info >= (3, 10))
        self.assertEqual(report["basic_status"], "CHECKS_PASSED" if all(report["basic_requirements"].values())
                         else "REQUIRES_ATTENTION")
        self.assertIn("lo", report["network_interfaces"])
        self.assertEqual({item["name"] for item in report["network_interface_details"]}, set(report["network_interfaces"]))
        for candidate in report["pnp_serial_candidates"]:
            self.assertTrue(set(candidate["ids"]) & {"PNP0500", "PNP0501"})
            self.assertTrue(all(device.startswith("/dev/") for device in candidate["tty_devices"]))
        self.assertTrue(any("未打开同步板卡" in item for item in report["limits"]))


if __name__ == "__main__":
    unittest.main()
