"""基于本机实际 Linux 接口验证视频链路只读观察。"""

import json
import socket
import subprocess
import sys
import unittest

from video_injection.network_links import observe_interface, observe_pair


class VideoNetworkLinkTests(unittest.TestCase):
    def test_actual_loopback_is_not_ethernet_and_does_not_prove_acceptance(self):
        link = observe_interface("lo")
        self.assertEqual(link["ifindex"], socket.if_nametoindex("lo"))
        self.assertEqual(link["linux_link_type"], 772)
        self.assertEqual(link["assessment"], "NOT_ETHERNET")
        self.assertIsNone(link["reported_speed_mbps"])
        with self.assertRaises(ValueError):
            observe_pair("lo", "lo")
        with self.assertRaises(ValueError):
            observe_interface("no-such-video-interface")

    def test_cli_reads_two_real_interfaces_without_claiming_physical_acceptance(self):
        other = next((name for _, name in socket.if_nameindex() if name != "lo"), None)
        if other is None:
            self.skipTest("当前系统没有第二个可观察接口")
        command = (sys.executable, "-m", "video_injection.network_links", "--primary", "lo", "--secondary", other)
        completed = subprocess.run(command, capture_output=True, text=True, timeout=5, check=True)
        report = json.loads(completed.stdout)
        self.assertEqual(report["interfaces"]["primary"]["assessment"], "NOT_ETHERNET")
        self.assertEqual(report["interfaces"]["secondary"]["ifindex"], socket.if_nametoindex(other))
        self.assertEqual(report["physical_interface"], "NOT_VERIFIED")
        self.assertEqual(report["target_consumption"], "NOT_VERIFIED")
        self.assertEqual(report["hardware_acceptance"], "NOT_VERIFIED")
        invalid = subprocess.run(command[:-1] + ("lo",), capture_output=True, text=True, timeout=5)
        self.assertNotEqual(invalid.returncode, 0)


if __name__ == "__main__":
    unittest.main()
