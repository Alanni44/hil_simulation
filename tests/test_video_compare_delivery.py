"""使用已有真实双机报告验证仅接收字节确认的对照。"""

import copy
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from urllib.request import Request, urlopen

from video_injection.compare_delivery import compare_delivery
from video_injection.management_http import VideoManagementServer


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "artifacts/ssh-file-observation-yrXrFf/light-clock-OPOJ8M"
SENDER = EVIDENCE / "video_ssh_file_runs/0547d70c847344bb9b437c448dbf1358/sender.json"
RECEIVER = EVIDENCE / "video_target_runs/67904c3f7f9d4f48a0024f46d5ae1cf8/receiver.json"


@unittest.skipUnless(SENDER.is_file() and RECEIVER.is_file(), "缺少真实双机记录")
class DeliveryComparisonTests(unittest.TestCase):
    def test_actual_reports_and_simulink_style_api_without_algorithm_file(self):
        sender = json.loads(SENDER.read_text(encoding="utf-8"))
        receiver = json.loads(RECEIVER.read_text(encoding="utf-8"))
        report = compare_delivery(sender, receiver)
        self.assertEqual((report["sent"], report["matched"], report["sender_late_or_not_ready"]), (59, 59, 1))
        self.assertEqual(report["status"], "INCOMPLETE_OR_MISMATCH")
        self.assertEqual(report["source_playback_completeness"], "NOT_VERIFIED")
        with_count = copy.deepcopy(sender)
        with_count["source_frame_count"] = 60
        self.assertEqual(compare_delivery(with_count, receiver)["source_playback_completeness"], "RECORDED_INCOMPLETE")
        self.assertEqual(report["algorithm_consumption"], "NOT_VERIFIED")
        missing = copy.deepcopy(receiver)
        missing["frames"].pop()
        self.assertEqual(compare_delivery(sender, missing)["sender_unmatched"], 1)
        different = copy.deepcopy(receiver)
        different["run_id"] = "other"
        with self.assertRaises(ValueError):
            compare_delivery(sender, different)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sender_id, target_id = "a" * 32, "b" * 32
            sender_dir = root / "video_ssh_file_runs" / sender_id
            target_dir = root / "video_target_runs" / target_id
            sender_dir.mkdir(parents=True)
            target_dir.mkdir(parents=True)
            shutil.copyfile(SENDER, sender_dir / "sender.json")
            shutil.copyfile(RECEIVER, target_dir / "receiver.json")
            server = VideoManagementServer(root / "catalog.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            try:
                payload = json.dumps({"ssh_file_report_id": sender_id, "target_report_id": target_id,
                                      "comparison_mode": "DELIVERY"}).encode("utf-8")
                request = Request(base + "/api/video/live-comparisons", data=payload,
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=10) as response:
                    result = json.load(response)
                self.assertEqual(result["receiver_acknowledged"], 59)
                with urlopen(base + "/api/video/live-comparisons/" + result["comparison_id"], timeout=10) as response:
                    saved = json.load(response)
                self.assertNotIn("algorithm", saved["input_sha256"])
                self.assertEqual(saved["model_application"], "NOT_VERIFIED")
                with urlopen(base + "/api/video/live-comparisons?run_id=SSH-FILE-CONTINUOUS", timeout=10) as response:
                    self.assertEqual(json.load(response)[0]["comparison_mode"], "DELIVERY")
            finally:
                server.close()
                thread.join(timeout=5)
