"""检查文件视频算法报告关联及不一致时的结论。"""

import copy
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from urllib.request import Request, urlopen

from video_injection.compare_algorithm_cli import compare
from video_injection.compare_delivery import compare_delivery
from video_injection.management_http import VideoManagementServer
from video_injection.sei import encode_metadata


class AlgorithmComparisonTests(unittest.TestCase):
    def test_management_compare_and_query_real_record_files(self):
        source = Path(__file__).resolve().parents[1] / "artifacts/gazebo-observation-network-8Nal7A"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sender_id, target_id = "a" * 32, "b" * 32
            sender_dir = root / "video_gazebo_runs" / sender_id
            target_dir = root / "video_target_runs" / target_id
            sender_dir.mkdir(parents=True)
            target_dir.mkdir(parents=True)
            incomplete_dir = root / "video_target_runs" / ("c" * 32)
            incomplete_dir.mkdir()
            (incomplete_dir / "receiver.json").touch()
            shutil.copyfile(source / "sender.json", sender_dir / "sender.json")
            for name in ("receiver.json", "algorithm.jsonl", "summary.json"):
                shutil.copyfile(source / "target" / name, target_dir / name)
            server = VideoManagementServer(root / "video.sqlite")
            thread = server.serve_in_thread()
            base = "http://{}:{}".format(*server.address)
            def request(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode()
                headers = {} if body is None else {"Content-Type": "application/json"}
                with urlopen(Request(base + path, data=body, headers=headers), timeout=5) as response:
                    return json.load(response)
            try:
                targets = request("/api/video/target-reports?run_id=model-observation-demo")
                self.assertEqual(targets[0]["target_report_id"], target_id)
                result = request("/api/video/live-comparisons", {"gazebo_report_id": sender_id, "target_report_id": target_id})
                self.assertEqual(result["status"], "OBSERVED_RECORDS_MATCH")
                report = request("/api/video/live-comparisons/" + result["comparison_id"])
                self.assertEqual((report["sent"], report["processed"]), (25, 25))
                self.assertEqual(report["time_synchronization"], "NOT_VERIFIED")
                listing = request("/api/video/live-comparisons?run_id=model-observation-demo")
                self.assertEqual(listing[0]["comparison_id"], result["comparison_id"])
            finally:
                server.close()
                thread.join(timeout=5)

    def test_actual_live_reports_and_missing_or_changed_records(self):
        root = Path(__file__).resolve().parents[1] / "artifacts/gazebo-observation-network-8Nal7A"
        sender = json.loads((root / "sender.json").read_text(encoding="utf-8"))
        receiver = json.loads((root / "target/receiver.json").read_text(encoding="utf-8"))
        records = [json.loads(line) for line in (root / "target/algorithm.jsonl").read_text(encoding="utf-8").splitlines()]
        matched = compare(sender, receiver, records)
        self.assertEqual(matched["status"], "OBSERVED_RECORDS_MATCH")
        self.assertEqual((matched["sent"], matched["processed"]), (25, 25))
        observed = copy.deepcopy(sender)
        observed["events"].extend([
            {"kind": "FRAME_DROPPED", "reason": "SLOT_ALREADY_SENT"},
            {"kind": "FRAME_DROPPED", "reason": "FRAME_STALE"},
            {"kind": "LIVE_FRAME_GATED"},
        ])
        comparison = compare(observed, receiver, records)
        self.assertEqual(comparison["live_frame_accounting"]["selection_drop_reasons"]["SLOT_ALREADY_SENT"],
                         matched["live_frame_accounting"]["selection_drop_reasons"].get("SLOT_ALREADY_SENT", 0) + 1)
        self.assertEqual(comparison["live_frame_accounting"]["selection_drop_reasons"]["FRAME_STALE"], 1)
        self.assertEqual(comparison["live_frame_accounting"]["gated_frames"], 1)
        self.assertEqual(comparison["source_frames_dropped"], 2 + matched["source_frames_dropped"])
        self.assertEqual(comparison["status"], "OBSERVED_RECORDS_MATCH")
        delivery = compare_delivery(observed, receiver)
        self.assertEqual(delivery["live_frame_accounting"], comparison["live_frame_accounting"])
        sent_events = [event for event in observed["events"] if event["kind"] in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT")]
        for event in sent_events:
            event["skipped_slots"] = 0
        sent_events[-1]["skipped_slots"] = 2
        self.assertEqual(compare(observed, receiver, records)["live_frame_accounting"]["recorded_skipped_target_slots"], 2)
        del sent_events[-1]["skipped_slots"]
        self.assertIsNone(compare(observed, receiver, records)["live_frame_accounting"]["recorded_skipped_target_slots"])
        self.assertEqual(compare(sender, receiver, records[:-1])["status"], "INCOMPLETE_OR_MISMATCH")
        changed = copy.deepcopy(records)
        changed[0]["metadata"]["model_observation"]["receipt_utf8"] += " "
        with self.assertRaises(ValueError):
            compare(sender, receiver, changed)
        receiver["dropped_frames"] = 1
        self.assertEqual(compare(sender, receiver, records)["status"], "INCOMPLETE_OR_MISMATCH")

    def test_match_then_missing_frame_and_modified_metadata(self):
        metadata = {"schema": "HIL_VIDEO_SEI_V1", "run_id": "R", "policy_id": "P",
                    "resource_sha256": "resource", "annotation_snapshot_sha256": "annotations",
                    "frame_index": 2, "model_step": 33, "cycle": 0, "pts_us": 33000,
                    "pixels_sha256": "source-pixels"}
        digest = encode_metadata(metadata)[1]
        sender = {"format": "HIL_VIDEO_SOFTWARE_RUN_V1", "state": "COMPLETED", "policy": {"run_id": "R", "policy_id": "P"},
                  "resource_sha256": "resource", "summary": {"frames_late_dropped": 0, "frames_not_ready": 0},
                  "events": [{"kind": "NETWORK_UDP_SENT", "sei_json_sha256": digest, "frame_index": 2,
                              "due_step": 33, "cycle": 0, "pixels_sha256": "source-pixels", "rtp_ssrc": 7}]}
        receiver = {"format": "HIL_VIDEO_TARGET_RECEIVER_V1", "run_id": "R", "rtp_source": {"ssrc": 7},
                    "dropped_frames": 0, "frames": [{"status": "PEER_BYTES_ACKNOWLEDGED", "sei_json_sha256": digest,
                                                     "frame_index": 2, "rtp_timestamp": 2970,
                                                     "decoded_pixels_sha256": "decoded"}]}
        record = {"format": "HIL_VIDEO_ALGORITHM_RESULT_V1", "run_id": "R", "metadata": metadata,
                  "frame_index": 2, "rtp_timestamp": 2970, "decoded_pixels_sha256": "decoded",
                  "sei_json_sha256": digest}
        self.assertEqual(compare(sender, receiver, [record])["status"], "OBSERVED_RECORDS_MATCH")
        self.assertEqual(compare(sender, receiver, [record])["source_playback_completeness"], "NOT_VERIFIED")
        sender["source_frame_count"] = 3
        sender["policy"]["loop"] = False
        sender["summary"]["frames_sent"] = 1
        self.assertEqual(compare(sender, receiver, [record])["source_playback_completeness"], "RECORDED_INCOMPLETE")
        missing = compare(sender, receiver, [])
        self.assertEqual((missing["status"], missing["sender_unmatched"]), ("INCOMPLETE_OR_MISMATCH", 1))
        sender["state"] = "FAULT"
        self.assertEqual(compare(sender, receiver, [record])["status"], "INCOMPLETE_OR_MISMATCH")
        metadata["model_step"] = 34
        with self.assertRaises(ValueError):
            compare(sender, receiver, [record])


if __name__ == "__main__":
    unittest.main()
