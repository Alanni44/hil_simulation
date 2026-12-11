"""图像注入机的本地视频资源、帧标注和策略目录。"""

from dataclasses import asdict, replace
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import uuid

from .decode import verify_asset
from .resources import VideoAsset, VideoFrameIndex, inspect_mp4, missing_video_error


APPLICATION_ID = 0x48495643
SCHEMA_VERSION = 3


def _text(value, name):
    if type(value) is not str or not value.strip():
        raise ValueError("{}不能为空".format(name))
    return value


class VideoCatalog:
    """在调用方指定的独立 SQLite 文件保存准备数据，不创建运行或消费证据。"""

    def __init__(self, path):
        self._db = sqlite3.connect(str(path))
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            app_id = self._db.execute("PRAGMA application_id").fetchone()[0]
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            tables = self._db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if app_id == 0 and version == 0 and not tables:
                self._db.executescript("""
                    BEGIN;
                    CREATE TABLE video_assets (
                        asset_id TEXT PRIMARY KEY, path TEXT NOT NULL, metadata TEXT NOT NULL,
                        operator TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE video_annotations (
                        annotation_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES video_assets(asset_id),
                        frame_index INTEGER NOT NULL, label TEXT NOT NULL, phase TEXT NOT NULL,
                        details TEXT NOT NULL, operator TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE injection_policies (
                        policy_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES video_assets(asset_id),
                        run_id TEXT NOT NULL, model_version TEXT NOT NULL, scene_version TEXT NOT NULL,
                        trigger_kind TEXT NOT NULL, trigger_value TEXT NOT NULL, loop INTEGER NOT NULL,
                        operator TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE policy_annotation_snapshots (
                        policy_id TEXT PRIMARY KEY REFERENCES injection_policies(policy_id),
                        sha256 TEXT NOT NULL, annotations TEXT NOT NULL
                    );
                    CREATE TABLE asset_path_history (
                        id INTEGER PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES video_assets(asset_id),
                        old_path TEXT NOT NULL, new_path TEXT NOT NULL, operator TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    PRAGMA application_id = 1212765763;
                    PRAGMA user_version = 3;
                    COMMIT;
                """)
            elif app_id == APPLICATION_ID and version == 1:
                self._db.executescript("""
                    BEGIN;
                    CREATE TABLE policy_annotation_snapshots (
                        policy_id TEXT PRIMARY KEY REFERENCES injection_policies(policy_id),
                        sha256 TEXT NOT NULL, annotations TEXT NOT NULL
                    );
                    CREATE TABLE asset_path_history (
                        id INTEGER PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES video_assets(asset_id),
                        old_path TEXT NOT NULL, new_path TEXT NOT NULL, operator TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    PRAGMA user_version = 3;
                    COMMIT;
                """)
            elif app_id == APPLICATION_ID and version == 2:
                self._db.executescript("""
                    BEGIN;
                    CREATE TABLE asset_path_history (
                        id INTEGER PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES video_assets(asset_id),
                        old_path TEXT NOT NULL, new_path TEXT NOT NULL, operator TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    PRAGMA user_version = 3;
                    COMMIT;
                """)
            elif app_id != APPLICATION_ID or version != SCHEMA_VERSION:
                raise ValueError("数据库不是受支持的视频目录，未执行迁移")
        except Exception:
            self._db.close()
            raise

    def register(self, path, *, operator, scanner=None):
        operator = _text(operator, "操作人")
        scan_details = None
        if scanner is not None:
            try:
                scan_path = Path(path).resolve(strict=True)
            except FileNotFoundError as exc:
                raise missing_video_error(path) from exc
            scan_details = scanner.scan(scan_path)
        asset = inspect_mp4(path)
        if scan_details is not None:
            asset = replace(asset, malware_scan="NO_THREAT_FOUND_BY_CLAMAV", malware_scan_details=scan_details)
        return self._store_inspected(asset, operator)

    def _store_inspected(self, asset, operator):
        """保存本进程按配置扫描并完成格式检查的资源；调用方已校验操作人。"""
        metadata = asdict(asset)
        metadata["path"] = str(asset.path)
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO video_assets(asset_id,path,metadata,operator) VALUES(?,?,?,?)",
                             (asset.sha256, str(asset.path), json.dumps(metadata, ensure_ascii=False), operator))
        return asset.sha256

    def list_assets(self):
        rows = self._db.execute("SELECT asset_id,path,operator,created_at FROM video_assets ORDER BY rowid").fetchall()
        return [dict(row) for row in rows]

    def load_asset(self, asset_id):
        row = self._db.execute("SELECT metadata FROM video_assets WHERE asset_id=?", (asset_id,)).fetchone()
        if row is None:
            raise ValueError("视频资源不存在")
        value = json.loads(row["metadata"])
        value["path"] = Path(value["path"])
        value["frames"] = tuple(VideoFrameIndex(**frame) for frame in value["frames"])
        asset = VideoAsset(**value)
        verify_asset(asset)
        return asset

    def relink_asset(self, asset_id, path, *, operator):
        """显式更新同内容资源的位置，并保留原路径和操作人。"""
        operator = _text(operator, "操作人")
        row = self._db.execute("SELECT path,metadata FROM video_assets WHERE asset_id=?", (asset_id,)).fetchone()
        if row is None:
            raise ValueError("视频资源不存在")
        path = Path(path).resolve(strict=True)
        if str(path) == row["path"]:
            raise ValueError("新路径与原路径相同")
        value = json.loads(row["metadata"])
        candidate = {**value, "path": path,
                     "frames": tuple(VideoFrameIndex(**frame) for frame in value["frames"])}
        verify_asset(VideoAsset(**candidate))
        value["path"] = str(path)
        with self._db:
            self._db.execute("UPDATE video_assets SET path=?,metadata=? WHERE asset_id=?",
                             (str(path), json.dumps(value, ensure_ascii=False), asset_id))
            self._db.execute("INSERT INTO asset_path_history(asset_id,old_path,new_path,operator) VALUES(?,?,?,?)",
                             (asset_id, row["path"], str(path), operator))

    def asset_path_history(self, asset_id):
        rows = self._db.execute("SELECT old_path,new_path,operator,created_at FROM asset_path_history "
                                "WHERE asset_id=? ORDER BY id", (asset_id,)).fetchall()
        return [dict(row) for row in rows]

    def add_annotation(self, asset_id, frame_index, *, label, phase, details, operator):
        asset = self.load_asset(asset_id)
        if type(frame_index) is not int or not 0 <= frame_index < len(asset.frames):
            raise ValueError("标注帧号超出资源范围")
        label, phase, operator = _text(label, "标注"), _text(phase, "飞行阶段"), _text(operator, "操作人")
        if type(details) is not dict:
            raise ValueError("标注详情必须是对象")
        if "bounding_box" in details:
            box = details["bounding_box"]
            if (type(box) is not dict or set(box) != {"x", "y", "width", "height"}
                    or any(type(box[key]) is not int for key in box)
                    or box["x"] < 0 or box["y"] < 0 or box["width"] <= 0 or box["height"] <= 0
                    or box["x"] + box["width"] > asset.width or box["y"] + box["height"] > asset.height):
                raise ValueError("目标框必须使用原视频像素坐标且位于画面内")
        if "longitude" in details or "latitude" in details:
            if not all(key in details and type(details[key]) in (int, float) and math.isfinite(details[key])
                       for key in ("longitude", "latitude")):
                raise ValueError("经度和纬度须同时填写为有限数字")
            if not -180 <= details["longitude"] <= 180 or not -90 <= details["latitude"] <= 90:
                raise ValueError("经度须在 -180 至 180 度、纬度须在 -90 至 90 度")
        details_json = json.dumps(details, ensure_ascii=False, allow_nan=False)
        annotation_id = uuid.uuid4().hex
        with self._db:
            self._db.execute("INSERT INTO video_annotations(annotation_id,asset_id,frame_index,label,phase,details,operator) "
                             "VALUES(?,?,?,?,?,?,?)", (annotation_id, asset_id, frame_index, label, phase,
                                                        details_json, operator))
        return annotation_id

    def annotations(self, asset_id):
        rows = self._db.execute("SELECT * FROM video_annotations WHERE asset_id=? ORDER BY rowid", (asset_id,)).fetchall()
        result = []
        for row in rows:
            value = dict(row)
            value["details"] = json.loads(value["details"])
            result.append(value)
        return result

    def add_policy(self, asset_id, *, run_id, model_version, scene_version, trigger_kind,
                   trigger_value, loop, operator):
        self.load_asset(asset_id)
        run_id = _text(run_id, "试验 ID")
        model_version = _text(model_version, "模型版本")
        scene_version = _text(scene_version, "场景版本")
        operator = _text(operator, "操作人")
        if trigger_kind not in ("MANUAL", "MODEL_STEP", "EVENT"):
            raise ValueError("不支持的触发类型")
        if trigger_kind == "MODEL_STEP":
            if type(trigger_value) is not int or trigger_value < 0:
                raise ValueError("模型步号必须为非负整数")
        elif trigger_kind == "EVENT":
            _text(trigger_value, "触发事件")
        elif trigger_value is not None:
            raise ValueError("手动触发不能指定触发值")
        if type(loop) is not bool:
            raise ValueError("循环设置必须是布尔值")
        policy_id = uuid.uuid4().hex
        with self._db:
            self._db.execute("INSERT INTO injection_policies(policy_id,asset_id,run_id,model_version,scene_version,"
                             "trigger_kind,trigger_value,loop,operator) VALUES(?,?,?,?,?,?,?,?,?)",
                             (policy_id, asset_id, run_id, model_version, scene_version, trigger_kind,
                              json.dumps(trigger_value, ensure_ascii=False), int(loop), operator))
            snapshot = json.dumps(self.annotations(asset_id), ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":"), allow_nan=False)
            digest = hashlib.sha256(snapshot.encode("utf-8")).hexdigest()
            self._db.execute("INSERT INTO policy_annotation_snapshots(policy_id,sha256,annotations) VALUES(?,?,?)",
                             (policy_id, digest, snapshot))
        return policy_id

    def get_policy(self, policy_id):
        row = self._db.execute("SELECT * FROM injection_policies WHERE policy_id=?", (policy_id,)).fetchone()
        if row is None:
            raise ValueError("视频注入策略不存在")
        value = dict(row)
        value["trigger_value"] = json.loads(value["trigger_value"])
        value["loop"] = bool(value["loop"])
        snapshot = self._db.execute("SELECT sha256 FROM policy_annotation_snapshots WHERE policy_id=?",
                                    (policy_id,)).fetchone()
        value["annotation_snapshot_sha256"] = None if snapshot is None else snapshot["sha256"]
        return value

    def policy_annotations(self, policy_id):
        row = self._db.execute("SELECT annotations FROM policy_annotation_snapshots WHERE policy_id=?",
                               (policy_id,)).fetchone()
        return None if row is None else json.loads(row["annotations"])

    def policies(self, run_id):
        rows = self._db.execute("SELECT policy_id FROM injection_policies WHERE run_id=? ORDER BY rowid",
                                (run_id,)).fetchall()
        return [self.get_policy(row["policy_id"]) for row in rows]

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
