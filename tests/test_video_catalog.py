"""用实际 MP4 和 SQLite 验证视频准备数据可持久化并重新加载。"""

from pathlib import Path
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.decode import decode_frame
from video_injection.resources import VideoResourceError
from video_injection.scheduler import VideoScheduler


class VideoCatalogTests(unittest.TestCase):
    def test_moved_resource_relinks_only_identical_bytes_and_records_audit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original, moved, wrong, database = root / "original.mp4", root / "moved.mp4", root / "wrong.mp4", root / "catalog.sqlite"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(original)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset_id = catalog.register(original, operator="登记人")
                annotation = catalog.add_annotation(asset_id, 1, label="目标", phase="巡航", details={}, operator="登记人")
                policy = catalog.add_policy(asset_id, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="登记人")
            with sqlite3.connect(database) as db:
                db.execute("DROP TABLE asset_path_history")
                db.execute("PRAGMA user_version=2")
            original.rename(moved)
            wrong.write_bytes(b"different")
            with VideoCatalog(database) as catalog:
                with self.assertRaises(VideoResourceError):
                    catalog.load_asset(asset_id)
                with self.assertRaises(VideoResourceError):
                    catalog.relink_asset(asset_id, wrong, operator="维护人")
                self.assertEqual(catalog.asset_path_history(asset_id), [])
                self.assertEqual(catalog.list_assets()[0]["path"], str(original))
            command = (sys.executable, "-m", "video_injection.catalog_cli", "--db", str(database), "relink",
                       asset_id, str(moved), "--operator", "维护人")
            result = subprocess.run(command, check=True, capture_output=True, text=True)
            history = json.loads(result.stdout)["path_history"]
            self.assertEqual((history[0]["old_path"], history[0]["new_path"], history[0]["operator"]),
                             (str(original), str(moved), "维护人"))
            with VideoCatalog(database) as catalog:
                self.assertEqual(catalog.load_asset(asset_id).path, moved)
                self.assertEqual(catalog.get_policy(policy)["asset_id"], asset_id)
                self.assertEqual(catalog.policy_annotations(policy)[0]["annotation_id"], annotation)
            with sqlite3.connect(database) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_resource_annotation_policy_and_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "input.mp4"
            database = root / "catalog.sqlite"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc=size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset_id = catalog.register(video, operator="试验员")
                self.assertEqual(catalog.register(video, operator="试验员"), asset_id)
                self.assertEqual(len(catalog.list_assets()), 1)
                annotation_id = catalog.add_annotation(asset_id, 1, label="目标出现", phase="巡航",
                                                       details={"target_id": "T1"}, operator="试验员")
                policy_id = catalog.add_policy(asset_id, run_id="RUN-1", model_version="M1", scene_version="S1",
                                               trigger_kind="MODEL_STEP", trigger_value=1000,
                                               loop=False, operator="试验员")
                catalog.add_annotation(asset_id, 2, label="策略后新增", phase="返航", details={}, operator="试验员")
                with self.assertRaises(ValueError):
                    catalog.add_annotation(asset_id, 3, label="错帧", phase="巡航", details={}, operator="试验员")
                with self.assertRaises(ValueError):
                    catalog.add_policy(asset_id, run_id="RUN-1", model_version="M1", scene_version="S1",
                                       trigger_kind="MODEL_STEP", trigger_value=True, loop=False, operator="试验员")
            with VideoCatalog(database) as catalog:
                asset = catalog.load_asset(asset_id)
                self.assertEqual(len(asset.frames), 3)
                self.assertEqual((asset.average_frame_rate, asset.duration_us), ("30/1", 100000))
                self.assertEqual(decode_frame(asset, 1).pts_us, 33333)
                self.assertEqual(catalog.annotations(asset_id)[0]["annotation_id"], annotation_id)
                self.assertEqual(catalog.annotations(asset_id)[0]["details"], {"target_id": "T1"})
                self.assertEqual([item["annotation_id"] for item in catalog.policy_annotations(policy_id)], [annotation_id])
                policy = catalog.get_policy(policy_id)
                serialized = json.dumps(catalog.policy_annotations(policy_id), ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":"), allow_nan=False).encode("utf-8")
                self.assertEqual(policy["annotation_snapshot_sha256"], hashlib.sha256(serialized).hexdigest())
                self.assertEqual((policy["trigger_kind"], policy["trigger_value"]), ("MODEL_STEP", 1000))
                scheduler = VideoScheduler(asset)
                scheduler.start(policy["trigger_value"])
                self.assertEqual(scheduler.advance(1000).frame_index, 0)
                self.assertEqual(len(catalog.policies("RUN-1")), 1)
                video.write_bytes(video.read_bytes() + b"changed")
                with self.assertRaises(VideoResourceError):
                    catalog.load_asset(asset_id)

            result = subprocess.run((sys.executable, "-m", "video_injection.catalog_cli", "--db", str(database),
                                     "policies", "RUN-1"), check=True, text=True, capture_output=True)
            self.assertEqual(json.loads(result.stdout)[0]["policy_id"], policy_id)

    def test_v1_catalog_migrates_without_fabricating_old_policy_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, database = root / "input.mp4", root / "catalog.sqlite"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "1", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            with VideoCatalog(database) as catalog:
                asset_id = catalog.register(video, operator="试验员")
                old_policy = catalog.add_policy(asset_id, run_id="R1", model_version="M1", scene_version="S1",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
            with sqlite3.connect(database) as db:
                db.execute("DROP TABLE policy_annotation_snapshots")
                db.execute("DROP TABLE asset_path_history")
                db.execute("PRAGMA user_version = 1")
            with VideoCatalog(database) as catalog:
                self.assertEqual(catalog.get_policy(old_policy)["run_id"], "R1")
                self.assertIsNone(catalog.get_policy(old_policy)["annotation_snapshot_sha256"])
                self.assertIsNone(catalog.policy_annotations(old_policy))
                self.assertEqual(catalog.load_asset(asset_id).sha256, asset_id)
                new_policy = catalog.add_policy(asset_id, run_id="R2", model_version="M1", scene_version="S1",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                self.assertEqual(catalog.policy_annotations(new_policy), [])
            with sqlite3.connect(database) as db:
                metadata = json.loads(db.execute("SELECT metadata FROM video_assets WHERE asset_id=?", (asset_id,)).fetchone()[0])
                metadata.pop("average_frame_rate")
                metadata.pop("duration_us")
                old_metadata = json.dumps(metadata, ensure_ascii=False)
                db.execute("UPDATE video_assets SET metadata=? WHERE asset_id=?", (old_metadata, asset_id))
            with VideoCatalog(database) as catalog:
                legacy = catalog.load_asset(asset_id)
                self.assertIsNone(legacy.average_frame_rate)
                self.assertIsNone(legacy.duration_us)
            with sqlite3.connect(database) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
                self.assertEqual(db.execute("SELECT metadata FROM video_assets WHERE asset_id=?", (asset_id,)).fetchone()[0], old_metadata)

    def test_existing_unrelated_database_is_not_modified(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "other.sqlite"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE important (value TEXT)")
                db.execute("INSERT INTO important VALUES ('keep')")
            with self.assertRaises(ValueError):
                VideoCatalog(path)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT value FROM important").fetchone()[0], "keep")
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
