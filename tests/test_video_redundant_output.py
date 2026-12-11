"""两路实际 UDP 发包及模拟载波变化的主备逻辑；不代表实体双网卡验收。"""

import json
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from video_injection.catalog import VideoCatalog
from video_injection.software_run import SoftwareVideoRun


class RedundantOutputTests(unittest.TestCase):
    def test_carrier_switch_sends_real_video_packets_on_backup(self):
        interfaces = json.loads(subprocess.run(("ip", "-j", "-4", "addr", "show"), check=True,
                                               capture_output=True, text=True).stdout)
        candidates = [(interface["ifname"], address["local"]) for interface in interfaces
                      if interface["ifname"] != "lo" and "UP" in interface["flags"]
                      for address in interface.get("addr_info", []) if address.get("scope") == "global"]
        if not candidates:
            self.skipTest("没有可用的非回环 IPv4")
        interface, local_ip = candidates[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            with VideoCatalog(root / "catalog.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as primary, \
                    socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as backup:
                primary.bind((local_ip, 0))
                backup.bind((local_ip, 0))
                primary.settimeout(3)
                backup.settimeout(3)
                asset = catalog.register(source, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                carriers = {"lo": True, interface: True}
                def link(name):
                    return {"name": name, "linux_link_type": 1, "carrier": carriers[name]}
                with patch("video_injection.rtp.observe_interface", side_effect=link):
                    with SoftwareVideoRun(catalog, policy, primary.getsockname(), network_source=local_ip,
                                          output_interface="lo", backup_destination=backup.getsockname(),
                                          backup_source=local_ip, backup_interface=interface) as run:
                        self.assertTrue(run.prepare(timeout=5))
                        run.advance(1000, manual_trigger=True)
                        self.assertGreater(len(primary.recv(2048)), 12)
                        carriers["lo"] = False
                        run.advance(1033, wait_timeout=5)
                        self.assertGreater(len(backup.recv(2048)), 12)
                        self.assertEqual(run._sender.active, "backup")
                        switch = next(event for event in run.events if event["kind"] == "NETWORK_LINK_SWITCHED")
                        self.assertEqual((switch["previous_channel"], switch["active_channel"]), ("primary", "backup"))
                        carriers[interface] = False
                        with self.assertRaises(OSError):
                            run.advance(1067, wait_timeout=5)
                        self.assertEqual(run.state, "FAULT")
                        report = run.export_report(root / "report.json")
                        sent = [event for event in report["events"] if event["kind"] == "NETWORK_UDP_SENT"]
                        self.assertEqual([event["network_channel"] for event in sent], ["primary", "backup"])
                        self.assertEqual(report["backup"]["interface"], interface)
                        self.assertEqual(report["hardware_sync"], "NOT_VERIFIED")


if __name__ == "__main__":
    unittest.main()
