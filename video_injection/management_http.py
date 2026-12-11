"""本机视频目录管理 HTTP 接口，不承担实时注入。"""

import argparse
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import ipaddress
import json
import math
from pathlib import Path, PurePosixPath
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import uuid
from urllib.parse import parse_qs, urlsplit

from .catalog import VideoCatalog
from .compare_algorithm_cli import compare
from .compare_delivery import compare_delivery
from .malware import ClamAVScanner
from .loopback_check import run_check
from .normalize_cli import parse_fps
from .preview import preview_jpeg
from .raw_import_cli import convert_raw
from .elementary_import_cli import import_elementary
from .resources import assess_30fps_steps
from .rtp import output_addresses
from .gazebo_pose_cli import inspect_model
from .model_clock import ModelClockError
from .model_binding import inspect_binding


PREFIX = "/api/video"
MAX_REQUEST_BYTES = 1024 * 1024
MAX_VIDEO_BYTES = 512 * 1024 * 1024
WEB_DIR = Path(__file__).resolve().parents[1] / "web"


def _invalid_number(_value):
    raise ValueError("JSON 不允许非有限数字")


class VideoManagementServer:
    """每次请求打开独立目录连接；默认仅供同机管理界面访问。"""

    def __init__(self, database, *, port=0, scanner=None, algorithm_processor=None,
                 algorithm_result_sink=None, algorithm_result_port=None, gazebo_annotation_provider=None):
        if (algorithm_result_sink is not None and algorithm_result_port is not None
                or (algorithm_result_sink is not None or algorithm_result_port is not None)
                and not algorithm_processor
                or algorithm_result_sink is not None and (not algorithm_result_sink.strip()
                                                           or ":" not in algorithm_result_sink)
                or algorithm_result_port is not None and not 1 <= algorithm_result_port <= 65535):
            raise ValueError("结果适配配置无效：须配置算法，结果函数和端口互斥，端口范围为 1–65535")
        if gazebo_annotation_provider is not None and (type(gazebo_annotation_provider) is not str
                or not all(part.strip() for part in gazebo_annotation_provider.split(":"))
                or gazebo_annotation_provider.count(":") != 1):
            raise ValueError("Gazebo 标注提供者须使用模块:函数格式")
        self.database = str(Path(database).resolve())
        self.scanner = scanner
        self.algorithm_processor = algorithm_processor
        self.algorithm_result_sink = algorithm_result_sink
        self.algorithm_result_port = algorithm_result_port
        self.gazebo_annotation_provider = gazebo_annotation_provider
        with VideoCatalog(self.database):
            pass
        self._started = False
        self._closed = False
        self._runs = {}
        self._processes = {}
        self._gazebo_controls = {}
        self._ssh_file_controls = {}
        self._runs_lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return

            def respond(self, status, value):
                body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
                self.respond_bytes(status, body, "application/json; charset=utf-8")

            def respond_bytes(self, status, body, content_type):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urlsplit(self.path)
                parts = parsed.path.strip("/").split("/")
                try:
                    if parsed.path == PREFIX + "/target-preflight":
                        script = WEB_DIR.parent / "scripts" / "video_target_preflight.py"
                        try:
                            completed = subprocess.run((sys.executable, "-B", str(script)), capture_output=True,
                                                       text=True, check=True, timeout=35)
                        except (OSError, subprocess.SubprocessError) as exc:
                            raise ValueError("硬件清单读取失败：{}".format(exc)) from exc
                        self.respond(200, json.loads(completed.stdout))
                        return
                    if parsed.path == PREFIX + "/ssh-file-reports":
                        query = parse_qs(parsed.query)
                        if len(query.get("run_id", [])) != 1:
                            raise ValueError("需要指定一个试验 ID")
                        result = []
                        for path in (Path(outer.database).parent / "video_ssh_file_runs").glob("*/summary.json"):
                            if not re.fullmatch(r"[0-9a-f]{32}", path.parent.name):
                                continue
                            try:
                                report = json.loads(path.read_text(encoding="utf-8"))
                            except (OSError, ValueError):
                                continue
                            if report.get("run_id") == query["run_id"][0]:
                                result.append(report)
                        self.respond(200, result)
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "ssh-file-reports"] and parts[4] in ("summary", "sender"):
                        if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                            raise ValueError("文件观察报告 ID 无效")
                        path = Path(outer.database).parent / "video_ssh_file_runs" / parts[3] / (parts[4] + ".json")
                        if not path.is_file():
                            self.respond(404, {"error": "报告不存在或尚未生成"})
                            return
                        self.respond_bytes(200, path.read_bytes(), "application/json; charset=utf-8")
                        return
                    if len(parts) == 4 and parts[:3] == ["api", "video", "ssh-file-runs"]:
                        with outer._runs_lock:
                            result = outer._runs.get(parts[3])
                            if result is None or result["scope"] != "SSH_CCORE_FILE_UNQUALIFIED":
                                self.respond(404, {"error": "文件观察运行不存在或服务已重启"})
                                return
                            result = dict(result)
                        self.respond(200, result)
                        return
                    if parsed.path == PREFIX + "/gazebo-config":
                        self.respond(200, {"annotation_provider": outer.gazebo_annotation_provider})
                        return
                    if parsed.path == PREFIX + "/target-reports":
                        query = parse_qs(parsed.query)
                        if len(query.get("run_id", [])) != 1:
                            raise ValueError("需要指定一个试验 ID")
                        result = []
                        for directory in (Path(outer.database).parent / "video_target_runs").glob("*"):
                            if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
                                continue
                            summary = directory / "summary.json"
                            receiver = directory / "receiver.json"
                            path = summary if summary.is_file() else receiver
                            if not path.is_file():
                                continue
                            try:
                                report = json.loads(path.read_text(encoding="utf-8"))
                            except (OSError, ValueError):
                                continue
                            if report.get("run_id") == query["run_id"][0]:
                                result.append({"target_report_id": directory.name,
                                               "mode": "algorithm" if summary.is_file() else "simulink",
                                               "status": report.get("status", "RECORDED")})
                        self.respond(200, result)
                        return
                    if parsed.path == PREFIX + "/live-comparisons":
                        query = parse_qs(parsed.query)
                        if len(query.get("run_id", [])) != 1:
                            raise ValueError("需要指定一个试验 ID")
                        result = []
                        for path in (Path(outer.database).parent / "video_live_comparisons").glob("*.json"):
                            if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
                                continue
                            try:
                                report = json.loads(path.read_text(encoding="utf-8"))
                            except (OSError, ValueError):
                                continue
                            if report["run_id"] == query["run_id"][0]:
                                result.append({"comparison_id": path.stem, "status": report["status"],
                                               "sent": report["sent"], "processed": report.get("processed"),
                                               "receiver_acknowledged": report.get("receiver_acknowledged"),
                                               "comparison_mode": "DELIVERY" if report.get("format") == "HIL_VIDEO_DELIVERY_COMPARISON_V1" else "ALGORITHM",
                                               "source_kind": report.get("source_kind", "GAZEBO")})
                        self.respond(200, result)
                        return
                    if len(parts) == 4 and parts[:3] == ["api", "video", "live-comparisons"]:
                        if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                            raise ValueError("对照报告 ID 无效")
                        path = Path(outer.database).parent / "video_live_comparisons" / (parts[3] + ".json")
                        if not path.is_file():
                            self.respond(404, {"error": "对照报告不存在"})
                            return
                        self.respond_bytes(200, path.read_bytes(), "application/json; charset=utf-8")
                        return
                    if parsed.path == PREFIX + "/gazebo-reports":
                        query = parse_qs(parsed.query)
                        if len(query.get("run_id", [])) != 1:
                            raise ValueError("需要指定一个试验 ID")
                        result = []
                        for path in (Path(outer.database).parent / "video_gazebo_runs").glob("*/summary.json"):
                            if not re.fullmatch(r"[0-9a-f]{32}", path.parent.name):
                                continue
                            try:
                                report = json.loads(path.read_text(encoding="utf-8"))
                            except (OSError, ValueError):
                                continue
                            if report["run_id"] == query["run_id"][0]:
                                result.append(report)
                        self.respond(200, result)
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "gazebo-reports"] and parts[4] in ("summary", "sender"):
                        if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                            raise ValueError("Gazebo 报告 ID 无效")
                        path = Path(outer.database).parent / "video_gazebo_runs" / parts[3] / (parts[4] + ".json")
                        if not path.is_file():
                            self.respond(404, {"error": "报告不存在或尚未生成"})
                            return
                        self.respond_bytes(200, path.read_bytes(), "application/json; charset=utf-8")
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "gazebo-pose-runs"] and parts[4] == "report":
                        if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                            raise ValueError("位姿桥记录 ID 无效")
                        path = Path(outer.database).parent / "video_pose_runs" / (parts[3] + ".jsonl")
                        if not path.is_file():
                            self.respond(404, {"error": "位姿桥报告不存在或尚未生成"})
                            return
                        self.respond_bytes(200, path.read_bytes(), "application/x-ndjson; charset=utf-8")
                        return
                    if len(parts) == 4 and parts[:3] == ["api", "video", "gazebo-pose-runs"]:
                        with outer._runs_lock:
                            result = outer._runs.get(parts[3])
                            if result is None or result["scope"] != "GAZEBO_POSE_DIAGNOSTIC":
                                self.respond(404, {"error": "位姿桥记录不存在或服务已重启"})
                                return
                            result = dict(result)
                        self.respond(200, result)
                        return
                    if len(parts) == 4 and parts[:3] == ["api", "video", "gazebo-runs"]:
                        with outer._runs_lock:
                            result = outer._runs.get(parts[3])
                            if result is None or result["scope"] != "GAZEBO_SSH_DIAGNOSTIC":
                                self.respond(404, {"error": "Gazebo 联调记录不存在或服务已重启"})
                                return
                            result = dict(result)
                        self.respond(200, result)
                        return
                    if parsed.path in ("/video", "/video_console.js"):
                        name, mime = (("video_console.html", "text/html; charset=utf-8") if parsed.path == "/video"
                                      else ("video_console.js", "text/javascript; charset=utf-8"))
                        self.respond_bytes(200, (WEB_DIR / name).read_bytes(), mime)
                        return
                    if len(parts) == 4 and parts[:3] == ["api", "video", "software-runs"]:
                        with outer._runs_lock:
                            result = outer._runs.get(parts[3])
                            if result is None or result["scope"] not in ("LOCAL_LOOPBACK_SIMULATION", "NETWORK_SIMULATION_UNQUALIFIED"):
                                self.respond(404, {"error": "软件联调记录不存在或服务已重启"})
                                return
                            result = dict(result)
                        self.respond(200, result)
                        return
                    if len(parts) == 4 and parts[:3] == ["api", "video", "field-runs"]:
                        with outer._runs_lock:
                            result = outer._runs.get(parts[3])
                            if result is None or result["scope"] != "RS422_DRAFT_FIELD_TRIAL":
                                self.respond(404, {"error": "现场联调记录不存在或服务已重启"})
                                return
                            result = dict(result)
                        self.respond(200, result)
                        return
                    if len(parts) == 4 and parts[:3] == ["api", "video", "algorithm-runs"]:
                        with outer._runs_lock:
                            result = outer._runs.get(parts[3])
                            if result is None or result["scope"] != "LOCAL_CCORE_ALGORITHM":
                                self.respond(404, {"error": "本机算法联调记录不存在或服务已重启"})
                                return
                            result = dict(result)
                        self.respond(200, result)
                        return
                    if len(parts) == 4 and parts[:3] == ["api", "video", "target-runs"]:
                        with outer._runs_lock:
                            result = outer._runs.get(parts[3])
                            if result is None or result["scope"] != "TARGET_ALGORITHM":
                                self.respond(404, {"error": "接收运行不存在或服务已重启"})
                                return
                            result = dict(result)
                        self.respond(200, result)
                        return
                    if (len(parts) == 5 and parts[:3] == ["api", "video", "target-reports"]
                            and parts[4] in ("summary", "receiver", "algorithm")):
                        if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                            raise ValueError("接收报告 ID 无效")
                        directory = Path(outer.database).parent / "video_target_runs" / parts[3]
                        path = directory / ("algorithm.jsonl" if parts[4] == "algorithm" else parts[4] + ".json")
                        if not path.is_file():
                            self.respond(404, {"error": "报告不存在或尚未生成"})
                            return
                        content_type = "application/x-ndjson" if parts[4] == "algorithm" else "application/json"
                        self.respond_bytes(200, path.read_bytes(), content_type + "; charset=utf-8")
                        return
                    with VideoCatalog(outer.database) as catalog:
                        if parsed.path == PREFIX + "/assets":
                            result = catalog.list_assets()
                        elif parsed.path == PREFIX + "/loopback-checks":
                            query = parse_qs(parsed.query)
                            if len(query.get("run_id", [])) != 1:
                                raise ValueError("需要指定一个试验 ID")
                            policy_ids = {policy["policy_id"] for policy in catalog.policies(query["run_id"][0])}
                            result = []
                            for directory in (Path(outer.database).parent / "video_loopback_checks").glob("*"):
                                if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
                                    continue
                                path = directory / "result.json"
                                if not path.is_file():
                                    continue
                                try:
                                    report = json.loads(path.read_text(encoding="utf-8"))
                                    if report["policy_id"] not in policy_ids:
                                        continue
                                    created = report.get("created_utc")
                                    if created is None and (directory / "sender.json").is_file():
                                        created = json.loads((directory / "sender.json").read_text(encoding="utf-8")).get("created_utc")
                                    result.append({"check_id": directory.name, "created_utc": created,
                                                   "status": report["status"], "frames_sent": report["frames_sent"],
                                                   "frames_matched": report["frames_matched"]})
                                except (OSError, ValueError, KeyError, TypeError):
                                    continue
                            result.sort(key=lambda item: item["created_utc"] or "", reverse=True)
                        elif parsed.path == PREFIX + "/algorithm-reports":
                            query = parse_qs(parsed.query)
                            if len(query.get("run_id", [])) != 1:
                                raise ValueError("需要指定一个试验 ID")
                            policy_ids = {policy["policy_id"] for policy in catalog.policies(query["run_id"][0])}
                            result = []
                            for directory in (Path(outer.database).parent / "video_algorithm_runs").glob("*"):
                                if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
                                    continue
                                path = directory / "summary.json"
                                if not path.is_file():
                                    continue
                                try:
                                    report = json.loads(path.read_text(encoding="utf-8"))
                                except (OSError, ValueError):
                                    continue
                                if report["policy_id"] in policy_ids:
                                    result.append({"report_id": directory.name, "created_utc": report.get("created_utc"),
                                                   "status": report["status"], "frames_sent": report["frames_sent"],
                                                   "frames_processed": report["frames_processed"]})
                            result.sort(key=lambda item: item["created_utc"] or "", reverse=True)
                        elif (len(parts) == 5 and parts[:3] == ["api", "video", "algorithm-reports"]
                              and parts[4] in ("summary", "sender", "receiver", "algorithm")):
                            if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                                raise ValueError("算法报告 ID 无效")
                            directory = Path(outer.database).parent / "video_algorithm_runs" / parts[3]
                            summary_path = directory / "summary.json"
                            path = directory / ("algorithm.jsonl" if parts[4] == "algorithm" else parts[4] + ".json")
                            if not summary_path.is_file() or not path.is_file():
                                self.respond(404, {"error": "算法报告不存在或未完成"})
                                return
                            catalog.get_policy(json.loads(summary_path.read_text(encoding="utf-8"))["policy_id"])
                            if parts[4] == "algorithm":
                                self.respond_bytes(200, path.read_bytes(), "application/x-ndjson; charset=utf-8")
                                return
                            result = json.loads(path.read_text(encoding="utf-8"))
                        elif (len(parts) == 5 and parts[:3] == ["api", "video", "loopback-checks"]
                              and parts[4] in ("result", "sender", "receiver", "comparison")):
                            if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                                raise ValueError("自检记录 ID 无效")
                            directory = Path(outer.database).parent / "video_loopback_checks" / parts[3]
                            result_path = directory / "result.json"
                            path = directory / (parts[4] + ".json")
                            if not result_path.is_file() or not path.is_file():
                                self.respond(404, {"error": "自检记录不存在或未完成"})
                                return
                            catalog.get_policy(json.loads(result_path.read_text(encoding="utf-8"))["policy_id"])
                            result = json.loads(path.read_text(encoding="utf-8"))
                        elif len(parts) == 4 and parts[:3] == ["api", "video", "normalizations"]:
                            if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                                raise ValueError("转换记录 ID 无效")
                            path = Path(outer.database).parent / "video_converted" / (parts[3] + ".json")
                            if not path.is_file():
                                self.respond(404, {"error": "转换记录不存在"})
                                return
                            result = json.loads(path.read_text(encoding="utf-8"))
                            asset_ids = {item["asset_id"] for item in catalog.list_assets()}
                            if result["source"]["sha256"] not in asset_ids or result["output"]["sha256"] not in asset_ids:
                                raise ValueError("转换记录不属于当前视频目录")
                        elif len(parts) == 4 and parts[:3] == ["api", "video", "raw-imports"]:
                            if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                                raise ValueError("RAW 来源记录 ID 无效")
                            path = Path(outer.database).parent / "video_raw_imports" / (parts[3] + ".json")
                            if not path.is_file():
                                self.respond(404, {"error": "RAW 来源记录不存在"})
                                return
                            result = json.loads(path.read_text(encoding="utf-8"))
                            if result["output"]["sha256"] not in {item["asset_id"] for item in catalog.list_assets()}:
                                raise ValueError("RAW 来源记录不属于当前视频目录")
                        elif len(parts) == 4 and parts[:3] == ["api", "video", "elementary-imports"]:
                            if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                                raise ValueError("裸码流来源记录 ID 无效")
                            path = Path(outer.database).parent / "video_elementary_imports" / (parts[3] + ".json")
                            if not path.is_file():
                                self.respond(404, {"error": "裸码流来源记录不存在"})
                                return
                            result = json.loads(path.read_text(encoding="utf-8"))
                            if result["output"]["sha256"] not in {item["asset_id"] for item in catalog.list_assets()}:
                                raise ValueError("裸码流来源记录不属于当前视频目录")
                        elif parsed.path == PREFIX + "/single-frames":
                            query = parse_qs(parsed.query)
                            if len(query.get("run_id", [])) != 1:
                                raise ValueError("需要指定一个试验 ID")
                            policy_ids = {policy["policy_id"] for policy in catalog.policies(query["run_id"][0])}
                            result = []
                            for path in (Path(outer.database).parent / "video_single_frames").glob("*.json"):
                                if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
                                    continue
                                report = json.loads(path.read_text(encoding="utf-8"))
                                if report["policy"]["policy_id"] in policy_ids:
                                    result.append({"report_id": path.stem, "created_utc": report["created_utc"],
                                                   "status": report["status"], "frame_index": report["frame_index"],
                                                   "model_step": report["model_step"]})
                            result.sort(key=lambda item: item["created_utc"], reverse=True)
                        elif len(parts) == 4 and parts[:3] == ["api", "video", "single-frames"]:
                            if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                                raise ValueError("单帧报告 ID 无效")
                            path = Path(outer.database).parent / "video_single_frames" / (parts[3] + ".json")
                            if not path.is_file():
                                self.respond(404, {"error": "单帧报告不存在"})
                                return
                            result = json.loads(path.read_text(encoding="utf-8"))
                            catalog.get_policy(result["policy"]["policy_id"])
                        elif parsed.path == PREFIX + "/software-reports":
                            query = parse_qs(parsed.query)
                            if len(query.get("run_id", [])) != 1:
                                raise ValueError("需要指定一个试验 ID")
                            policy_ids = {policy["policy_id"] for policy in catalog.policies(query["run_id"][0])}
                            result = []
                            for path in (Path(outer.database).parent / "video_runs").glob("*.json"):
                                if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
                                    continue
                                report = json.loads(path.read_text(encoding="utf-8"))
                                if report["policy"]["policy_id"] in policy_ids:
                                    result.append({"report_id": path.stem, "created_utc": report["created_utc"],
                                                   "state": report["state"], "policy_id": report["policy"]["policy_id"],
                                                   "summary": report.get("summary")})
                            result.sort(key=lambda item: item["created_utc"], reverse=True)
                        elif parsed.path == PREFIX + "/field-reports":
                            query = parse_qs(parsed.query)
                            if len(query.get("run_id", [])) != 1:
                                raise ValueError("需要指定一个试验 ID")
                            policy_ids = {policy["policy_id"] for policy in catalog.policies(query["run_id"][0])}
                            result = []
                            for path in (Path(outer.database).parent / "video_field_runs").glob("*.json"):
                                if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
                                    continue
                                report = json.loads(path.read_text(encoding="utf-8"))
                                if report["policy"]["policy_id"] in policy_ids:
                                    result.append({"report_id": path.stem, "created_utc": report["created_utc"],
                                                   "state": report["state"], "policy_id": report["policy"]["policy_id"],
                                                   "summary": report.get("summary"),
                                                   "transmission_scope": report["transmission_scope"]})
                            result.sort(key=lambda item: item["created_utc"], reverse=True)
                        elif len(parts) == 4 and parts[:3] == ["api", "video", "field-reports"]:
                            if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                                raise ValueError("现场报告 ID 无效")
                            path = Path(outer.database).parent / "video_field_runs" / (parts[3] + ".json")
                            if not path.is_file():
                                self.respond(404, {"error": "现场联调报告不存在"})
                                return
                            result = json.loads(path.read_text(encoding="utf-8"))
                            catalog.get_policy(result["policy"]["policy_id"])
                        elif len(parts) == 4 and parts[:3] == ["api", "video", "software-reports"]:
                            if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
                                raise ValueError("报告 ID 无效")
                            path = Path(outer.database).parent / "video_runs" / (parts[3] + ".json")
                            if not path.is_file():
                                self.respond(404, {"error": "软件报告不存在"})
                                return
                            result = json.loads(path.read_text(encoding="utf-8"))
                            catalog.get_policy(result["policy"]["policy_id"])
                        elif len(parts) == 4 and parts[:3] == ["api", "video", "assets"]:
                            asset = catalog.load_asset(parts[3])
                            result = asdict(asset)
                            result["path"] = str(asset.path)
                            result["source_30fps_step_check"] = assess_30fps_steps(asset)
                        elif len(parts) == 5 and parts[:3] == ["api", "video", "assets"] and parts[4] == "annotations":
                            result = catalog.annotations(parts[3])
                        elif len(parts) == 5 and parts[:3] == ["api", "video", "assets"] and parts[4] == "path-history":
                            result = catalog.asset_path_history(parts[3])
                        elif len(parts) == 7 and parts[:3] == ["api", "video", "assets"] and parts[4] == "frames" and parts[6] == "preview":
                            image = preview_jpeg(catalog.load_asset(parts[3]), int(parts[5]))
                            self.respond_bytes(200, image, "image/jpeg")
                            return
                        elif parsed.path == PREFIX + "/policies":
                            query = parse_qs(parsed.query)
                            if len(query.get("run_id", [])) != 1:
                                raise ValueError("需要指定一个试验 ID")
                            result = catalog.policies(query["run_id"][0])
                        else:
                            self.respond(404, {"error": "接口不存在"})
                            return
                    self.respond(200, result)
                except (BrokenPipeError, ConnectionResetError):
                    # 用户切换帧时浏览器可能取消仍在生成的预览。
                    return
                except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
                    self.respond(400, {"error": str(exc)})

            def do_POST(self):
                try:
                    parsed = urlsplit(self.path)
                    if parsed.path == PREFIX + "/uploads":
                        if self.headers.get_content_type() != "application/octet-stream":
                            self.respond(415, {"error": "上传内容必须是视频二进制数据"})
                            return
                        length = int(self.headers.get("Content-Length", "-1"))
                        if not 0 < length <= MAX_VIDEO_BYTES:
                            raise ValueError("视频大小必须大于零且不超过 512 MiB")
                        operators = parse_qs(parsed.query).get("operator", [])
                        if len(operators) != 1 or not operators[0].strip():
                            raise ValueError("需要指定操作人")
                        directory = Path(outer.database).resolve().parent / "video_uploads"
                        directory.mkdir(exist_ok=True)
                        path = directory / (uuid.uuid4().hex + ".mp4")
                        keep = False
                        try:
                            with path.open("xb") as output:
                                remaining = length
                                while remaining:
                                    chunk = self.rfile.read(min(remaining, 1024 * 1024))
                                    if not chunk:
                                        raise ValueError("视频上传不完整")
                                    output.write(chunk)
                                    remaining -= len(chunk)
                            with VideoCatalog(outer.database) as catalog:
                                asset_id = catalog.register(path, operator=operators[0], scanner=outer.scanner)
                                asset = catalog.load_asset(asset_id)
                                keep = asset.path == path
                            self.respond(201, {"asset_id": asset_id})
                        finally:
                            if not keep:
                                path.unlink(missing_ok=True)
                        return
                    if self.headers.get_content_type() != "application/json":
                        self.respond(415, {"error": "请求必须是 JSON"})
                        return
                    length = int(self.headers.get("Content-Length", "-1"))
                    if not 0 <= length <= MAX_REQUEST_BYTES:
                        raise ValueError("请求长度无效")
                    data = json.loads(self.rfile.read(length).decode("utf-8"), parse_constant=_invalid_number)
                    if type(data) is not dict:
                        raise ValueError("请求必须是 JSON 对象")
                    parts = urlsplit(self.path).path.strip("/").split("/")
                    if parts == ["api", "video", "remote-deployment"]:
                        if (set(data) != {"ssh_target", "control_socket"}
                                or any(type(data[key]) is not str for key in data)
                                or not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", data["ssh_target"])
                                or (data["control_socket"] and not Path(data["control_socket"]).is_absolute())):
                            raise ValueError("需要有效的 SSH 目标和可选的绝对路径控制套接字")
                        self.respond(200, outer.remote_deployment(data))
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "ssh-file-runs"] and parts[4] == "trigger":
                        if data:
                            raise ValueError("触发请求不需要参数")
                        self.respond(200, outer.trigger_ssh_file_run(parts[3]))
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "ssh-file-runs"] and parts[4] == "stop":
                        if data:
                            raise ValueError("停止请求不需要参数")
                        outer.stop_ssh_file_run(parts[3])
                        self.respond(202, {"state": "STOPPING"})
                        return
                    if parts == ["api", "video", "ssh-file-runs"]:
                        required = {"ssh_target", "control_socket", "remote_dir", "remote_python", "remote_db", "remote_report_dir",
                                    "policy", "source", "destination", "interface", "port", "model_port", "seconds", "poll_ms",
                                    "max_late_steps", "trigger", "event", "acknowledge"}
                        strings = ("ssh_target", "control_socket", "remote_dir", "remote_python", "remote_db", "remote_report_dir",
                                   "policy", "source", "destination", "interface", "trigger")
                        if (not required <= set(data) or set(data) - required - {"clock_only", "model_contract", "require_contract_digest", "external", "include_model_observation"}
                                or type(data.get("clock_only", False)) is not bool
                                or type(data.get("include_model_observation", False)) is not bool
                                or (data.get("clock_only", False) and data.get("include_model_observation", False))
                                or type(data.get("require_contract_digest", False)) is not bool
                                or (data.get("model_contract") is not None and
                                    (type(data["model_contract"]) is not str or not Path(data["model_contract"]).is_absolute()))
                                or (data.get("require_contract_digest", False) and not data.get("model_contract"))
                                or any(type(data[k]) is not str for k in strings)
                                or data["acknowledge"] is not True
                                or not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", data["ssh_target"])
                                or not re.fullmatch(r"[0-9a-f]{32}", data["policy"])
                                or not data["interface"].strip()
                                or not all(PurePosixPath(data[k]).is_absolute() for k in ("remote_dir", "remote_python", "remote_db", "remote_report_dir"))
                                or (data["control_socket"] and not Path(data["control_socket"]).is_absolute())
                                or any(type(data[k]) is not int or not 1 <= data[k] <= 65535 for k in ("port", "model_port"))
                                or type(data["seconds"]) not in (int, float) or not 0 < data["seconds"] <= 3600
                                or type(data["poll_ms"]) not in (int, float) or not 0.1 <= data["poll_ms"] <= 1000
                                or type(data["max_late_steps"]) is not int or data["max_late_steps"] not in (0, 1)
                                or data["trigger"] not in ("MANUAL", "EVENT", "MODEL_STEP")
                                or (data["trigger"] == "EVENT" and (type(data["event"]) is not str or not data["event"].strip()))
                                or (data["trigger"] != "EVENT" and data["event"] is not None)):
                            raise ValueError("文件观察参数无效或未确认网络影响")
                        external = data.get("external")
                        if external is not None:
                            if (type(external) is not dict or set(external) != {"bind", "port", "key_path", "client_id", "transport", "acknowledge"}
                                    or external["acknowledge"] is not True or data["trigger"] not in ("MANUAL", "EVENT")
                                    or type(external["bind"]) is not str or type(external["port"]) is not int
                                    or not 0 <= external["port"] <= 65535 or type(external["key_path"]) is not str
                                    or not PurePosixPath(external["key_path"]).is_absolute()
                                    or type(external["client_id"]) is not str or not external["client_id"].strip()
                                    or external["transport"] not in ("udp", "tcp")):
                                raise ValueError("文件视频外部触发配置无效或未确认监听影响")
                            address = ipaddress.ip_address(external["bind"])
                            if address.version != 4 or address.is_unspecified or address.is_multicast:
                                raise ValueError("触发监听须指定具体 IPv4 地址")
                        output_addresses((data["destination"], data["port"]), data["source"], data["interface"])
                        self.respond(201, {"ssh_file_run_id": outer.start_ssh_file_run(data)})
                        return
                    if parts == ["api", "video", "live-comparisons"]:
                        ids = {key: value for key, value in data.items() if key != "comparison_mode"}
                        mode = data.get("comparison_mode", "ALGORITHM")
                        if (set(ids) not in ({"gazebo_report_id", "target_report_id"}, {"ssh_file_report_id", "target_report_id"})
                                or mode not in ("ALGORITHM", "DELIVERY")
                                or any(type(value) is not str or not re.fullmatch(r"[0-9a-f]{32}", value)
                                       for value in ids.values())):
                            raise ValueError("须指定有效的发送和目标接收报告 ID")
                        root = Path(outer.database).parent
                        is_ssh_file = "ssh_file_report_id" in data
                        sender_path = (root / "video_ssh_file_runs" / data["ssh_file_report_id"] / "sender.json" if is_ssh_file
                                       else root / "video_gazebo_runs" / data["gazebo_report_id"] / "sender.json")
                        target = root / "video_target_runs" / data["target_report_id"]
                        raw_sender, raw_receiver = (path.read_bytes() for path in (sender_path, target / "receiver.json"))
                        sender = json.loads(raw_sender)
                        if is_ssh_file and sender.get("model_time_source") != "SSH_CCORE_STATUS_UNQUALIFIED":
                            raise ValueError("文件发送报告不是 SSH 模型观察诊断")
                        if not is_ssh_file and sender.get("format") != "HIL_VIDEO_LIVE_SOFTWARE_RUN_V1":
                            raise ValueError("Gazebo 发送报告格式不匹配")
                        if mode == "ALGORITHM":
                            raw_algorithm = (target / "algorithm.jsonl").read_bytes()
                            report = compare(sender, json.loads(raw_receiver), [json.loads(line) for line in raw_algorithm.splitlines()])
                        else:
                            report = compare_delivery(sender, json.loads(raw_receiver))
                        report["source_kind"] = "SSH_FILE" if is_ssh_file else "GAZEBO"
                        report["input_sha256"] = {"sender": hashlib.sha256(raw_sender).hexdigest(),
                                                  "receiver": hashlib.sha256(raw_receiver).hexdigest()}
                        if mode == "ALGORITHM":
                            report["input_sha256"]["algorithm"] = hashlib.sha256(raw_algorithm).hexdigest()
                        report["input_report_ids"] = ids
                        comparison_id = uuid.uuid4().hex
                        directory = root / "video_live_comparisons"
                        directory.mkdir(exist_ok=True)
                        with (directory / (comparison_id + ".json")).open("x", encoding="utf-8") as output:
                            json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
                        self.respond(201, {"comparison_id": comparison_id, "status": report["status"],
                                           "sent": report["sent"], "processed": report.get("processed"),
                                           "receiver_acknowledged": report.get("receiver_acknowledged"),
                                           "receiver_dropped_frames": report.get("receiver_dropped_frames"),
                                           "ssh_state_observations_checked": report.get("ssh_state_observations_checked"),
                                           "ssh_state_observation_unmatched": report.get("ssh_state_observation_unmatched"),
                                           "live_frame_accounting": report.get("live_frame_accounting"),
                                           "source_playback_completeness": report.get("source_playback_completeness", "NOT_VERIFIED")})
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "gazebo-pose-runs"] and parts[4] == "stop":
                        if data:
                            raise ValueError("停止请求不需要参数")
                        outer.stop_pose_run(parts[3])
                        self.respond(202, {"state": "STOPPING"})
                        return
                    if parts == ["api", "video", "model-binding-check"]:
                        self.respond(200, inspect_binding(data))
                        return
                    if parts == ["api", "video", "model-contract-check"]:
                        if (set(data) != {"model_port", "contract", "require_contract_digest"}
                                or type(data["model_port"]) is not int or not 1 <= data["model_port"] <= 65535
                                or type(data["contract"]) is not str or not Path(data["contract"]).is_absolute()
                                or type(data["require_contract_digest"]) is not bool):
                            raise ValueError("模型端口、契约绝对路径或摘要选项无效")
                        try:
                            profile, _, sample, name, revision = inspect_model(
                                data["model_port"], data["contract"], require_contract_digest=data["require_contract_digest"])
                        except ModelClockError as exc:
                            raise ValueError(str(exc)) from exc
                        self.respond(200, {"model_name": name, "vehicle_kind": profile.vehicle_kind,
                            "model_revision": revision, "contract_sha256": profile.contract_sha256,
                            "reported_contract_sha256": sample.model_contract_sha256,
                            "contract_binding": "MATCHES_REPORTED_DIGEST" if sample.model_contract_sha256 else "NOT_REPORTED",
                            "lifecycle": sample.lifecycle, "model_step": sample.model_step,
                            "model_sim_time_s": sample.sim_time_s, "round_trip_ns": sample.round_trip_ns,
                            "synchronization_qualified": False, "source_authenticity": "NOT_VERIFIED"})
                        return
                    if parts == ["api", "video", "gazebo-pose-runs"]:
                        required = {"model_port", "contract", "origin", "interval", "seconds", "entity", "acknowledge"}
                        if (set(data) not in (required, required | {"require_contract_digest"})
                                or data["acknowledge"] is not True
                                or type(data.get("require_contract_digest", False)) is not bool
                                or type(data["model_port"]) is not int or not 1 <= data["model_port"] <= 65535
                                or type(data["contract"]) is not str or not Path(data["contract"]).is_absolute()
                                or type(data["entity"]) is not str or not data["entity"].strip()
                                or type(data["origin"]) is not list or len(data["origin"]) != 3
                                or any(type(v) not in (int, float) or not math.isfinite(v) for v in data["origin"])
                                or type(data["interval"]) not in (int, float) or not 0.1 <= data["interval"] <= 10
                                or type(data["seconds"]) not in (int, float) or not 0 < data["seconds"] <= 3600):
                            raise ValueError("位姿桥参数无效或未确认载体移动影响")
                        self.respond(201, {"pose_run_id": outer.start_pose_run(data)})
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "gazebo-runs"] and parts[4] == "stop":
                        if data:
                            raise ValueError("停止请求不需要参数")
                        outer.stop_gazebo_run(parts[3])
                        self.respond(202, {"state": "STOPPING"})
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "gazebo-runs"] and parts[4] in ("trigger", "pause", "resume", "external-stop"):
                        if data:
                            raise ValueError("控制请求不需要参数")
                        action = "stop" if parts[4] == "external-stop" else parts[4]
                        self.respond(200, outer.control_gazebo_run(parts[3], action))
                        return
                    if parts == ["api", "video", "gazebo-runs"]:
                        required = {"ssh_target", "control_socket", "remote_dir", "remote_python", "destination",
                                    "source", "interface", "port", "run_id", "model_port", "topic", "seconds", "fps", "acknowledge"}
                        strings = ("ssh_target", "control_socket", "remote_dir", "remote_python", "destination", "source", "interface", "run_id", "topic")
                        if (not required <= set(data) or set(data) - required - {"camera_geometry", "external", "sampled_state", "selection_policy", "model_contract", "require_model_contract_digest", "pose_run_id", "width", "height", "direct_tcp"}
                                or type(data.get("camera_geometry", False)) is not bool
                                or type(data.get("direct_tcp", False)) is not bool
                                or ("width" in data) != ("height" in data)
                                or any(type(data.get(k, d)) is not int or not 2 <= data.get(k, d) <= 8192 or data.get(k, d) % 2
                                       for k, d in (("width", 1280), ("height", 720)))
                                or (data.get("pose_run_id") is not None and
                                    (type(data["pose_run_id"]) is not str or not re.fullmatch(r"[0-9a-f]{32}", data["pose_run_id"])))
                                or type(data.get("require_model_contract_digest", False)) is not bool
                                or (data.get("model_contract") is not None and
                                    (type(data["model_contract"]) is not str or not Path(data["model_contract"]).is_absolute()
                                     or data["model_port"] is None))
                                or (data.get("require_model_contract_digest", False) and not data.get("model_contract"))
                                or data.get("selection_policy", "STRICT_SLOT") not in ("STRICT_SLOT", "WAIT_NEW")
                                or any(type(data[k]) is not str for k in strings)
                                or data["acknowledge"] is not True
                                or not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", data["ssh_target"])
                                or not all(PurePosixPath(data[k]).is_absolute() for k in ("remote_dir", "remote_python"))
                                or (data["control_socket"] and not Path(data["control_socket"]).is_absolute())
                                or any(not data[k].strip() for k in ("interface", "run_id", "topic"))
                                or any(type(data[k]) is not int or not 1 <= data[k] <= 65535 for k in ("port",))
                                or (data["model_port"] is not None and (type(data["model_port"]) is not int or not 1 <= data["model_port"] <= 65535))
                                or type(data["fps"]) is not int or not 1 <= data["fps"] <= 120
                                or type(data["seconds"]) not in (int, float) or not 0 < data["seconds"] <= 3580):
                            raise ValueError("Gazebo 联调参数不完整、无效或未确认网络影响")
                        for key in ("source", "destination"):
                            if ipaddress.ip_address(data[key]).version != 4:
                                raise ValueError("源地址和目标地址须为 IPv4")
                        sampled = data.get("sampled_state")
                        if sampled is not None and (type(sampled) is not dict or not {"topic", "entity"} <= set(sampled)
                                or set(sampled) - {"topic", "entity", "include_model", "paired_topic"}
                                or type(sampled.get("include_model", False)) is not bool
                                or ("paired_topic" in sampled and (type(sampled["paired_topic"]) is not str or not sampled["paired_topic"].strip()))
                                or any(type(sampled[key]) is not str or not sampled[key].strip() for key in ("topic", "entity"))):
                            raise ValueError("Gazebo 诊断状态的话题和实体须同时提供")
                        external = data.get("external")
                        if external is not None:
                            if (type(external) is not dict or not
                                    {"bind", "port", "key_path", "client_id", "kind", "value", "transport", "acknowledge"} <= set(external)
                                    or set(external) - {"bind", "port", "key_path", "client_id", "kind", "value", "transport", "acknowledge", "enable_control", "single_frame_per_trigger"}
                                    or type(external.get("enable_control", False)) is not bool
                                    or type(external.get("single_frame_per_trigger", False)) is not bool
                                    or (external.get("single_frame_per_trigger", False) and external.get("kind") != "MANUAL")
                                    or external["acknowledge"] is not True or type(external["port"]) is not int
                                    or not 0 <= external["port"] <= 65535
                                    or type(external["bind"]) is not str
                                    or type(external["key_path"]) is not str
                                    or not PurePosixPath(external["key_path"]).is_absolute()
                                    or type(external["client_id"]) is not str or not external["client_id"].strip()
                                    or external["kind"] not in ("MANUAL", "EVENT")
                                    or external["transport"] not in ("udp", "tcp")
                                    or (external["kind"] == "EVENT" and
                                        (type(external["value"]) is not str or not external["value"].strip()))
                                    or (external["kind"] == "MANUAL" and external["value"] is not None)):
                                raise ValueError("Gazebo 外部触发参数无效或未确认监听影响")
                            address = ipaddress.ip_address(external["bind"])
                            if address.version != 4 or address.is_unspecified or address.is_multicast:
                                raise ValueError("触发监听须指定具体 IPv4 地址")
                        self.respond(201, {"gazebo_run_id": outer.start_gazebo_run(data)})
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "target-runs"] and parts[4] == "stop":
                        if data:
                            raise ValueError("停止请求不需要参数")
                        outer.stop_target_run(parts[3])
                        self.respond(202, {"state": "STOPPING"})
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "field-runs"] and parts[4] == "stop":
                        if data:
                            raise ValueError("停止请求不需要参数")
                        outer.stop_field_run(parts[3])
                        self.respond(202, {"state": "STOPPING"})
                        return
                    if len(parts) == 5 and parts[:3] == ["api", "video", "software-runs"] and parts[4] in ("stop", "pause", "resume", "trigger", "event"):
                        if parts[4] == "event":
                            if set(data) != {"event"} or type(data["event"]) is not str or not data["event"].strip():
                                raise ValueError("需要指定模拟事件名称")
                        elif data:
                            raise ValueError("控制请求不需要参数")
                        state = outer.control_software_run(parts[3], parts[4], event=data.get("event"))
                        self.respond(202, {"state": state})
                        return
                    with VideoCatalog(outer.database) as catalog:
                        if parts == ["api", "video", "assets"]:
                            if set(data) != {"path", "operator"}:
                                raise ValueError("资源登记需要 path 和 operator")
                            result = {"asset_id": catalog.register(data["path"], operator=data["operator"], scanner=outer.scanner)}
                        elif parts == ["api", "video", "raw-imports"]:
                            if (set(data) != {"path", "operator", "width", "height", "pixel_format", "fps"}
                                    or type(data["path"]) is not str or not data["path"].strip()
                                    or type(data["operator"]) is not str or not data["operator"].strip()
                                    or type(data["fps"]) is not str):
                                raise ValueError("RAW 导入参数不完整")
                            result = outer.import_raw(catalog, data)
                        elif parts == ["api", "video", "elementary-imports"]:
                            if (set(data) != {"path", "operator", "codec", "fps"}
                                    or any(type(data[key]) is not str or not data[key].strip() for key in data)):
                                raise ValueError("裸码流导入参数不完整")
                            result = outer.import_elementary(catalog, data)
                        elif len(parts) == 5 and parts[:3] == ["api", "video", "assets"] and parts[4] == "annotations":
                            if set(data) != {"frame_index", "label", "phase", "details", "operator"}:
                                raise ValueError("帧标注字段不完整")
                            result = {"annotation_id": catalog.add_annotation(parts[3], **data)}
                        elif len(parts) == 5 and parts[:3] == ["api", "video", "assets"] and parts[4] == "relink":
                            if set(data) != {"path", "operator"}:
                                raise ValueError("路径修复需要 path 和 operator")
                            catalog.relink_asset(parts[3], data["path"], operator=data["operator"])
                            result = {"asset_id": parts[3], "path_history": catalog.asset_path_history(parts[3])}
                        elif parts == ["api", "video", "assets", "ingest"]:
                            allowed = {"source", "operator", "source_kind", "pixel_format", "src_width", "src_height",
                                       "src_fps", "target_fps", "target_width", "target_height"}
                            if (not {"source", "operator"} <= set(data) or set(data) - allowed
                                    or type(data["source"]) is not str or not data["source"].strip()
                                    or type(data["operator"]) is not str or not data["operator"].strip()):
                                raise ValueError("一站式导入需要 source 和 operator")
                            cmd = [sys.executable, "-m", "video_injection.catalog_cli", "--db", str(outer.database),
                                   "ingest", data["source"], "--operator", data["operator"],
                                   "--source-kind", str(data.get("source_kind", "auto")),
                                   "--target-fps", str(data.get("target_fps", "30")),
                                   "--target-width", str(data.get("target_width", 1920)),
                                   "--target-height", str(data.get("target_height", 1080))]
                            for k, flag in (("pixel_format", "--pixel-format"), ("src_width", "--src-width"),
                                            ("src_height", "--src-height"), ("src_fps", "--src-fps")):
                                if data.get(k) is not None:
                                    cmd.extend((flag, str(data[k])))
                            proc = subprocess.run(cmd, cwd=str(WEB_DIR.parent), capture_output=True, text=True, timeout=180)
                            if proc.returncode != 0:
                                raise ValueError((proc.stderr or proc.stdout).strip())
                            result = json.loads(proc.stdout.strip())
                        elif len(parts) == 5 and parts[:3] == ["api", "video", "assets"] and parts[4] == "normalize":
                            if (not {"operator"} <= set(data) or set(data) - {"operator", "fps", "width", "height"}
                                    or type(data["operator"]) is not str or not data["operator"].strip()
                                    or type(data.get("fps", "30")) is not str
                                    or ("width" in data) != ("height" in data)
                                    or any(type(data.get(key, default)) is not int or not 2 <= data.get(key, default) <= 8192
                                           or data.get(key, default) % 2 for key, default in (("width", 1280), ("height", 720)))):
                                raise ValueError("离线转换需要操作人及有效的偶数宽高")
                            fps = parse_fps(data.get("fps", "30"))
                            asset = catalog.load_asset(parts[3])
                            if outer.scanner is not None:
                                outer.scanner.scan(asset.path)
                            result = outer.normalize_asset(catalog, asset, data["operator"], fps,
                                                           data.get("width", 1280), data.get("height", 720))
                        elif parts == ["api", "video", "policies"]:
                            if set(data) != {"asset_id", "run_id", "model_version", "scene_version", "trigger_kind",
                                             "trigger_value", "loop", "operator"}:
                                raise ValueError("注入策略字段不完整")
                            asset_id = data.pop("asset_id")
                            result = {"policy_id": catalog.add_policy(asset_id, **data)}
                        elif parts == ["api", "video", "software-runs"]:
                            required = {"policy_id", "port", "seconds", "start_step", "manual", "event"}
                            if not required <= set(data) or set(data) - required - {"network", "external"}:
                                raise ValueError("软件联调字段不完整")
                            policy = catalog.get_policy(data["policy_id"])
                            if (type(data["port"]) is not int or not 1 <= data["port"] <= 65535
                                    or type(data["seconds"]) not in (int, float) or not 0 < data["seconds"] <= 3600
                                    or type(data["start_step"]) is not int or data["start_step"] < 0
                                    or type(data["manual"]) is not bool
                                    or (data["event"] is not None and type(data["event"]) is not str)):
                                raise ValueError("软件联调参数无效")
                            network = data.get("network")
                            if network is not None:
                                if (type(network) is not dict or set(network) != {"destination", "source", "interface", "acknowledge"}
                                        or network["acknowledge"] is not True
                                        or any(type(network[key]) is not str or not network[key].strip()
                                               for key in ("destination", "source", "interface"))):
                                    raise ValueError("网络联调须填写目标、源地址和网卡并确认影响")
                                output_addresses((network["destination"], data["port"]), network["source"], network["interface"])
                            external = data.get("external")
                            if external is not None:
                                fields = {"bind", "port", "key_path", "client_id", "transport", "enable_control", "acknowledge"}
                                if (type(external) is not dict or set(external) != fields
                                        or any(type(external[key]) is not str or not external[key].strip()
                                               for key in ("bind", "key_path", "client_id"))
                                        or type(external["port"]) is not int or not 0 <= external["port"] <= 65535
                                        or external["transport"] not in ("udp", "tcp")
                                        or type(external["enable_control"]) is not bool
                                        or external["acknowledge"] is not True
                                        or not Path(external["key_path"]).is_absolute()
                                        or not Path(external["key_path"]).is_file()):
                                    raise ValueError("外部触发须完整配置监听地址、密钥文件、客户端并确认监听影响")
                                address = ipaddress.ip_address(external["bind"])
                                if address.version != 4 or address.is_unspecified or address.is_multicast:
                                    raise ValueError("外部触发须指定本机 IPv4 单播地址")
                            result = {"software_run_id": outer.start_software_run(data, policy["trigger_kind"])}
                        elif parts == ["api", "video", "algorithm-runs"]:
                            if outer.algorithm_processor is None:
                                raise ValueError("管理服务启动时未配置可信算法函数")
                            if set(data) != {"policy_id", "model_port", "seconds", "decoder", "max_late_steps", "event"}:
                                raise ValueError("本机算法联调参数不完整")
                            policy = catalog.get_policy(data["policy_id"])
                            if (type(data["model_port"]) is not int or not 1 <= data["model_port"] <= 65535
                                    or type(data["seconds"]) not in (int, float) or not 0 < data["seconds"] <= 60
                                    or data["decoder"] not in ("process", "native57")
                                    or type(data["max_late_steps"]) is not int or data["max_late_steps"] not in (0, 1)
                                    or (policy["trigger_kind"] == "EVENT" and data["event"] != policy["trigger_value"])
                                    or (policy["trigger_kind"] != "EVENT" and data["event"] is not None)):
                                raise ValueError("模型端口、时长、解码器或触发参数无效")
                            result = {"algorithm_run_id": outer.start_algorithm_run(data)}
                        elif parts == ["api", "video", "target-runs"]:
                            required = {"bind", "port", "run_id", "seconds", "decoder", "acknowledge"}
                            if (not required <= set(data) or set(data) - required - {"backup_source", "mode", "sink_port", "warmup", "queue_frames"}
                                    or type(data["bind"]) is not str or type(data["port"]) is not int
                                    or type(data["run_id"]) is not str or not data["run_id"].strip()
                                    or type(data["seconds"]) not in (int, float) or not 0 < data["seconds"] <= 3500
                                    or data["decoder"] not in ("process", "native57") or data["acknowledge"] is not True
                                    or (data.get("backup_source") is not None and type(data["backup_source"]) is not str)
                                    or type(data.get("warmup", False)) is not bool
                                    or type(data.get("queue_frames", 1)) is not int or not 1 <= data.get("queue_frames", 1) <= 8
                                    or not 0 <= data["port"] <= 65535):
                                raise ValueError("接收参数不完整或未确认监听影响")
                            mode = data.get("mode", "algorithm")
                            if mode not in ("algorithm", "simulink"):
                                raise ValueError("接收模式无效")
                            if mode == "algorithm" and (outer.algorithm_processor is None or data.get("sink_port") is not None):
                                raise ValueError("算法接收需要管理服务启动时配置可信算法，且不能指定 Simulink 端口")
                            if mode == "algorithm" and data.get("warmup", False):
                                raise ValueError("内部预热仅支持新版 Simulink 接收块")
                            if mode == "simulink" and (type(data.get("sink_port")) is not int
                                                       or not 1 <= data["sink_port"] <= 65535):
                                raise ValueError("须指定本机 Simulink TCP 接收端口")
                            address = ipaddress.ip_address(data["bind"])
                            if address.version != 4 or address.is_unspecified or address.is_multicast:
                                raise ValueError("须指定本机 IPv4 单播地址")
                            if data.get("backup_source") is not None:
                                backup = ipaddress.ip_address(data["backup_source"])
                                if backup.version != 4 or backup.is_unspecified or backup.is_multicast:
                                    raise ValueError("备用发送源须为 IPv4 单播地址")
                            result = {"target_run_id": outer.start_target_run(data)}
                        elif parts == ["api", "video", "field-runs"]:
                            required = {"policy_id", "primary", "secondary", "baud", "sync_format", "max_late_steps",
                                        "timeout_ms", "initial_timeout_ms", "seconds", "port", "network_destination",
                                        "network_source", "output_interface", "backup_destination", "backup_port",
                                        "backup_source", "backup_interface", "manual", "event", "operator", "acknowledge"}
                            if set(data) != required or data["acknowledge"] is not True:
                                raise ValueError("现场联调参数不完整或未确认设备影响")
                            policy = catalog.get_policy(data["policy_id"])
                            if (any(type(data[key]) is not str or not data[key].strip()
                                    for key in ("primary", "secondary", "operator"))
                                    or type(data["baud"]) is not int or data["baud"] <= 0
                                    or data["sync_format"] not in ("v1", "v2")
                                    or type(data["max_late_steps"]) is not int or data["max_late_steps"] not in (0, 1)
                                    or any(type(data[key]) is not int or not 0 < data[key] <= 3600000
                                           for key in ("timeout_ms", "initial_timeout_ms"))
                                    or type(data["seconds"]) not in (int, float) or not 0 < data["seconds"] <= 3600
                                    or type(data["port"]) is not int or not 1 <= data["port"] <= 65535
                                    or type(data["manual"]) is not bool
                                    or (data["event"] is not None and (type(data["event"]) is not str or not data["event"].strip()))):
                                raise ValueError("现场联调参数无效")
                            if ((data["manual"] and policy["trigger_kind"] != "MANUAL")
                                    or (data["event"] is not None and policy["trigger_kind"] != "EVENT")
                                    or (data["manual"] and data["event"] is not None)):
                                raise ValueError("启动触发类型与策略不匹配")
                            if ((policy["trigger_kind"] == "MANUAL" and not data["manual"])
                                    or (policy["trigger_kind"] == "EVENT" and data["event"] != policy["trigger_value"])):
                                raise ValueError("网页联调需要提供与策略匹配的启动触发；外部触发请使用命令行")
                            network = (data["network_destination"], data["network_source"], data["output_interface"])
                            backup = (data["backup_destination"], data["backup_port"], data["backup_source"], data["backup_interface"])
                            if any(value is not None for value in network):
                                if any(type(value) is not str or not value.strip() for value in network):
                                    raise ValueError("主路须完整指定目标、源地址和网卡")
                                output_addresses((network[0], data["port"]), network[1], network[2])
                            if any(value is not None for value in backup):
                                if (network[0] is None or any(type(backup[i]) is not str or not backup[i].strip() for i in (0, 2, 3))
                                        or type(backup[1]) is not int or not 1 <= backup[1] <= 65535):
                                    raise ValueError("备用路须完整指定目标、端口、源地址和网卡")
                                output_addresses((backup[0], backup[1]), backup[2], backup[3])
                                if backup[3] == network[2]:
                                    raise ValueError("主路与备用路网卡必须不同")
                            result = {"field_run_id": outer.start_field_run(data)}
                        elif parts == ["api", "video", "loopback-checks"]:
                            if set(data) != {"policy_id", "seconds"}:
                                raise ValueError("本机自检需要策略 ID 和秒数")
                            catalog.get_policy(data["policy_id"])
                            if type(data["seconds"]) not in (int, float) or not 0 < data["seconds"] <= 5:
                                raise ValueError("本机自检时间必须大于零且不超过 5 秒")
                            result = outer.loopback_check(data)
                        elif parts == ["api", "video", "single-frames"]:
                            if set(data) != {"asset_id", "policy_id", "frame", "model_step", "port"}:
                                raise ValueError("单帧联调字段不完整")
                            policy = catalog.get_policy(data["policy_id"])
                            if policy["asset_id"] != data["asset_id"] or policy["trigger_kind"] != "MANUAL":
                                raise ValueError("请选择与当前视频对应的手动策略")
                            if (type(data["frame"]) is not int or data["frame"] < 0
                                    or type(data["model_step"]) is not int or data["model_step"] < 0
                                    or type(data["port"]) is not int or not 1 <= data["port"] <= 65535):
                                raise ValueError("单帧联调参数无效")
                            result = outer.send_single_frame(data)
                        else:
                            self.respond(404, {"error": "接口不存在"})
                            return
                    self.respond(201, result)
                except (ValueError, TypeError, KeyError, UnicodeDecodeError, OSError, sqlite3.Error) as exc:
                    self.respond(400, {"error": str(exc)})

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)

    def remote_deployment(self, data):
        """只读查询指定主机正在运行的图像注入用户服务。"""
        command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
        if data["control_socket"]:
            command.extend(("-S", data["control_socket"]))
        query = ("set -e; systemctl --user show hil-video-injection-user.service "
                 "-p ActiveState -p MainPID -p WorkingDirectory; "
                 "pid=$(systemctl --user show hil-video-injection-user.service -p MainPID --value); "
                 "test \"$pid\" -gt 0; printf 'PythonExecutable='; readlink -f /proc/\"$pid\"/exe")
        try:
            result = subprocess.run(command + [data["ssh_target"], query], capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("查询注入机服务超时") from exc
        if result.returncode:
            raise ValueError("无法查询注入机服务：" + result.stderr.strip()[-500:])
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        directory, python = fields.get("WorkingDirectory", ""), fields.get("PythonExecutable", "")
        if (fields.get("ActiveState") != "active" or not PurePosixPath(directory).is_absolute()
                or not PurePosixPath(python).is_absolute()):
            raise ValueError("注入机服务未运行或未返回有效目录及解释器")
        return {"remote_dir": directory, "remote_python": python, "service": "hil-video-injection-user.service"}

    def start_ssh_file_run(self, data):
        run_id = uuid.uuid4().hex
        remote_report = str(PurePosixPath(data["remote_report_dir"]) / (run_id + ".json"))
        directory = Path(self.database).parent / "video_ssh_file_runs" / run_id
        directory.mkdir(parents=True)
        command = [sys.executable, "-m", "video_injection.ssh_ccore_file_cli"]
        for key in ("ssh_target", "remote_dir", "remote_python", "remote_db", "policy", "source", "destination",
                    "interface", "port", "model_port", "seconds", "poll_ms", "max_late_steps"):
            command.extend(("--" + key.replace("_", "-"), str(data[key])))
        command.extend(("--remote-report", remote_report, "--acknowledge-network"))
        if data.get("clock_only", False):
            command.append("--clock-only")
        if data.get("include_model_observation", False):
            command.append("--include-model-observation")
        if data.get("model_contract"):
            command.extend(("--model-contract", data["model_contract"]))
        if data.get("require_contract_digest", False):
            command.append("--require-contract-digest")
        if data["control_socket"]:
            command.extend(("--control-socket", data["control_socket"]))
        external = data.get("external")
        if external:
            for key, option in (("bind", "trigger-bind"), ("port", "trigger-port"), ("key_path", "trigger-key"),
                                ("client_id", "trigger-client"), ("transport", "trigger-transport")):
                command.extend(("--" + option, str(external[key])))
        if data["trigger"] == "MANUAL" and not external:
            command.append("--manual")
        elif data["trigger"] == "EVENT":
            command.extend(("--event", data["event"]))
        process = subprocess.Popen(command, cwd=str(WEB_DIR.parent), stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True)
        with self._runs_lock:
            self._runs[run_id] = {"state": "RUNNING", "scope": "SSH_CCORE_FILE_UNQUALIFIED", "remote_report": remote_report,
                                  "clock_only": data.get("clock_only", False), "model_contract": data.get("model_contract"),
                                  "require_contract_digest": data.get("require_contract_digest", False),
                                  "include_model_observation": data.get("include_model_observation", False)}
            self._processes[run_id] = process
            if external:
                self._ssh_file_controls[run_id] = {"external": dict(external), "ssh_target": data["ssh_target"],
                    "control_socket": data["control_socket"], "remote_dir": data["remote_dir"],
                    "remote_python": data["remote_python"], "trigger": data["trigger"], "event": data["event"]}

        def execute():
            output = ""
            for line in process.stdout:
                output = (output + line)[-12000:]
                with self._runs_lock:
                    run = self._runs[run_id]
                    run["output"] = output
                    try:
                        ready = json.loads(line)
                        if ready.get("kind") == "TRIGGER_LISTENING":
                            run["trigger_listener"] = {"address": ready["address"], "transport": ready["transport"],
                                                       "run_id": ready["run_id"]}
                    except (ValueError, AttributeError, KeyError, TypeError):
                        pass
            process.stdout.close()
            process.wait()
            with self._runs_lock:
                run = self._runs[run_id]
                stopped = run["state"] == "STOPPING"
                self._processes.pop(run_id, None)
                self._ssh_file_controls.pop(run_id, None)
                run.update(state="COLLECTING", output=output, returncode=process.returncode)
            fetch_status, fetch_error, trial_id, sender_summary = "FAILED", None, None, None
            ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
            if data["control_socket"]:
                ssh.extend(("-S", data["control_socket"]))
            ssh.extend((data["ssh_target"], "head -c 16777217 -- " + shlex.quote(remote_report)))
            try:
                fetched = subprocess.run(ssh, capture_output=True, timeout=15, check=True)
                if len(fetched.stdout) > 16777216:
                    raise ValueError("远端报告超过 16 MiB")
                report = json.loads(fetched.stdout)
                if (type(report) is not dict or report.get("format") != "HIL_VIDEO_SOFTWARE_RUN_V1"
                        or report.get("model_time_source") != "SSH_CCORE_STATUS_UNQUALIFIED"
                        or report["policy"]["policy_id"] != data["policy"]):
                    raise ValueError("远端报告格式、来源或策略不匹配")
                (directory / "sender.json").write_bytes(fetched.stdout)
                trial_id, sender_summary, fetch_status = report["policy"]["run_id"], report["summary"], "SAVED"
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                fetch_error = str(exc)
            summary = {"report_id": run_id, "run_id": trial_id, "policy_id": data["policy"],
                       "scope": "SSH_CCORE_FILE_UNQUALIFIED",
                       "state": "STOPPED" if stopped else ("COMPLETED" if process.returncode == 0 else "FAILED"),
                       "returncode": process.returncode, "remote_report": remote_report, "clock_only": data.get("clock_only", False),
                       "model_contract": data.get("model_contract"), "require_contract_digest": data.get("require_contract_digest", False),
                       "include_model_observation": data.get("include_model_observation", False),
                       "sender_report": fetch_status, "sender_report_error": fetch_error, "sender_summary": sender_summary,
                       "output": output}
            try:
                (directory / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError as exc:
                summary["local_save_error"] = str(exc)
            with self._runs_lock:
                self._runs[run_id].update(summary)

        threading.Thread(target=execute, name="video-ssh-file-run", daemon=True).start()
        return run_id

    def trigger_ssh_file_run(self, run_id):
        with self._runs_lock:
            process = self._processes.get(run_id)
            run = self._runs.get(run_id)
            config = self._ssh_file_controls.get(run_id)
            if process is None or process.poll() is not None or not config or run["state"] != "RUNNING":
                raise ValueError("文件联调不存在、已结束或未启用外部触发")
            listener = run.get("trigger_listener")
            if not listener:
                raise ValueError("注入机触发监听尚未就绪")
            listener = dict(listener)
        external = config["external"]
        remote = [config["remote_python"], "-m", "video_injection.external_trigger", "--host", listener["address"][0],
                  "--port", str(listener["address"][1]), "--key", external["key_path"], "--client", external["client_id"],
                  "--run-id", listener["run_id"], "--transport", external["transport"]]
        if config["trigger"] == "EVENT":
            remote.extend(("--event", config["event"]))
        command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
        if config["control_socket"]:
            command.extend(("-S", config["control_socket"]))
        command.extend((config["ssh_target"], "cd {} && exec {}".format(shlex.quote(config["remote_dir"]), shlex.join(remote))))
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("触发请求超时，动作是否执行未知，请先检查运行报告") from exc
        if result.returncode:
            detail = result.stderr.strip()[-1000:]
            if result.stdout.strip():
                detail += "；未认证响应：" + result.stdout.strip()[-1000:]
            raise ValueError("触发请求未确认，动作是否执行未知：" + detail)
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise ValueError("触发响应无效，动作是否执行未知") from exc

    def stop_ssh_file_run(self, run_id):
        with self._runs_lock:
            process = self._processes.get(run_id)
            run = self._runs.get(run_id)
            if process is None or process.poll() is not None or run["scope"] != "SSH_CCORE_FILE_UNQUALIFIED":
                raise ValueError("文件观察运行不存在或已结束")
            if run["state"] != "STOPPING":
                run["state"] = "STOPPING"
                process.terminate()

    def start_pose_run(self, data):
        run_id = uuid.uuid4().hex
        directory = Path(self.database).parent / "video_pose_runs"
        directory.mkdir(exist_ok=True)
        report = directory / (run_id + ".jsonl")
        command = [sys.executable, "-m", "video_injection.gazebo_pose_cli", "--model-port", str(data["model_port"]),
                   "--contract", data["contract"], "--origin", *(str(v) for v in data["origin"]),
                   "--interval", str(data["interval"]), "--seconds", str(data["seconds"]), "--entity", data["entity"],
                   "--report", str(report)]
        if data.get("require_contract_digest", False):
            command.append("--require-contract-digest")
        with self._runs_lock:
            if any(run["scope"] == "GAZEBO_POSE_DIAGNOSTIC" and run["entity"] == data["entity"]
                   and run["state"] in ("RUNNING", "STOPPING") for run in self._runs.values()):
                raise ValueError("该载体已有位姿桥运行或正在停止")
            process = subprocess.Popen(command, cwd=str(WEB_DIR.parent), stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True)
            self._runs[run_id] = {"state": "RUNNING", "scope": "GAZEBO_POSE_DIAGNOSTIC", "entity": data["entity"],
                                  "model_port": data["model_port"], "contract": data["contract"],
                                  "require_contract_digest": data.get("require_contract_digest", False)}
            self._processes[run_id] = process

        def execute():
            for line in process.stdout:
                with self._runs_lock:
                    run = self._runs[run_id]
                    run["output"] = (run.get("output", "") + line)[-12000:]
            process.stdout.close()
            process.wait()
            with self._runs_lock:
                run = self._runs[run_id]
                stopped = run["state"] == "STOPPING"
                run.update(state="STOPPED" if stopped else ("COMPLETED" if process.returncode == 0 else "FAILED"),
                           returncode=process.returncode, report_available=report.is_file())
                self._processes.pop(run_id, None)
                reason = "POSE_BRIDGE_COMPLETED" if process.returncode == 0 else "POSE_BRIDGE_FAILED"
                self._stop_videos_for_pose_locked(run_id, reason)

        threading.Thread(target=execute, name="video-gazebo-pose", daemon=True).start()
        return run_id

    def stop_pose_run(self, run_id):
        with self._runs_lock:
            process = self._processes.get(run_id)
            run = self._runs.get(run_id)
            if process is None or process.poll() is not None or run["scope"] != "GAZEBO_POSE_DIAGNOSTIC":
                raise ValueError("位姿桥不存在或已结束")
            if run["state"] != "STOPPING":
                run["state"] = "STOPPING"
                self._stop_videos_for_pose_locked(run_id, "POSE_BRIDGE_STOP_REQUESTED")
                process.send_signal(signal.SIGINT)

    def _stop_videos_for_pose_locked(self, pose_run_id, reason):
        """调用方持有运行锁；位姿桥结束后停止依赖该桥的视频。"""
        for run_id, run in self._runs.items():
            if (run.get("scope") != "GAZEBO_SSH_DIAGNOSTIC" or run.get("pose_run_id") != pose_run_id
                    or run["state"] != "RUNNING"):
                continue
            process = self._processes.get(run_id)
            if process is not None and process.poll() is None:
                run.update(state="STOPPING", stop_reason=reason)
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass

    def start_gazebo_run(self, data):
        data = dict(data)
        pose_run_id = data.get("pose_run_id")
        if pose_run_id:
            with self._runs_lock:
                pose = self._runs.get(pose_run_id)
                process = self._processes.get(pose_run_id)
                if (not pose or pose["scope"] != "GAZEBO_POSE_DIAGNOSTIC" or pose["state"] != "RUNNING"
                        or process is None or process.poll() is not None or "模型步" not in pose.get("output", "")):
                    raise ValueError("关联位姿桥不存在、尚未发布位姿或已经停止")
                pose = dict(pose)
            report_path = Path(self.database).parent / "video_pose_runs" / (pose_run_id + ".jsonl")
            try:
                with report_path.open(encoding="utf-8") as source:
                    start = json.loads(next(source))
                digest = start["contract_sha256"]
                if start["kind"] != "START" or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError("位姿桥启动报告无效")
            except (OSError, StopIteration, KeyError, TypeError, ValueError) as exc:
                raise ValueError("无法读取位姿桥启动契约摘要") from exc
            data["model_port"] = pose["model_port"]
            data["model_contract"] = pose["contract"]
            data["require_model_contract_digest"] = (data.get("require_model_contract_digest", False)
                                                       or pose["require_contract_digest"])
            data["expected_model_contract_sha256"] = digest
        run_id = uuid.uuid4().hex
        remote_report = str(PurePosixPath(data["remote_dir"]) / ("gazebo-report-" + run_id + ".json"))
        directory = Path(self.database).parent / "video_gazebo_runs" / run_id
        directory.mkdir(parents=True)
        command = [sys.executable, "-m", "video_injection.gazebo_ssh_cli"]
        for key in ("ssh_target", "remote_dir", "remote_python", "destination", "source", "interface",
                    "port", "run_id", "topic", "seconds", "fps"):
            command.extend(("--" + key.replace("_", "-"), str(data[key])))
        command.extend(("--remote-report", remote_report))
        if data.get("selection_policy", "STRICT_SLOT") == "WAIT_NEW":
            command.extend(("--selection-policy", "WAIT_NEW"))
        if "width" in data and "height" in data:
            command.extend(("--width", str(data["width"]), "--height", str(data["height"])))
        if data.get("direct_tcp", False):
            command.append("--direct-tcp")
        if data["control_socket"]:
            command.extend(("--control-socket", data["control_socket"]))
        if data["model_port"] is not None:
            command.extend(("--model-port", str(data["model_port"])))
        if data.get("model_contract"):
            command.extend(("--model-contract", data["model_contract"]))
        if data.get("require_model_contract_digest", False):
            command.append("--require-model-contract-digest")
        if data.get("expected_model_contract_sha256"):
            command.extend(("--expected-model-contract-sha256", data["expected_model_contract_sha256"]))
        if self.gazebo_annotation_provider is not None:
            command.extend(("--annotation-provider", self.gazebo_annotation_provider))
        if data.get("camera_geometry", False):
            command.append("--camera-geometry")
        if data.get("sampled_state") is not None:
            sampled = data["sampled_state"]
            command.extend((("--paired-state-topic", sampled["paired_topic"]) if "paired_topic" in sampled else
                            ("--sampled-state-topic", sampled["topic"])))
            command.extend(("--sampled-state-entity", sampled["entity"]))
            if data["sampled_state"].get("include_model", False):
                command.append("--sampled-state-model")
        external = data.get("external")
        if external is not None:
            for source, option in (("bind", "trigger-bind"), ("port", "trigger-port"), ("key_path", "trigger-key"),
                                   ("client_id", "trigger-client"), ("kind", "trigger-kind"), ("transport", "trigger-transport")):
                command.extend(("--" + option, str(external[source])))
            if external["value"] is not None:
                command.extend(("--trigger-value", external["value"]))
            if external.get("enable_control", False):
                command.append("--enable-external-control")
            if external.get("single_frame_per_trigger", False):
                command.append("--single-frame-per-trigger")
        with self._runs_lock:
            if pose_run_id:
                bridge = self._runs.get(pose_run_id)
                bridge_process = self._processes.get(pose_run_id)
                if not bridge or bridge["state"] != "RUNNING" or bridge_process is None or bridge_process.poll() is not None:
                    raise ValueError("关联位姿桥在视频启动前已停止")
            process = subprocess.Popen(command, cwd=str(WEB_DIR.parent), stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True)
            self._runs[run_id] = {"state": "RUNNING", "scope": "GAZEBO_SSH_DIAGNOSTIC",
                                  "remote_report": remote_report,
                                  "pose_run_id": pose_run_id,
                                  "trigger_control_enabled": bool(external and external.get("enable_control", False))}
            self._processes[run_id] = process
            if external is not None:
                self._gazebo_controls[run_id] = {"external": dict(external), "ssh_target": data["ssh_target"],
                    "control_socket": data["control_socket"], "remote_dir": data["remote_dir"],
                    "remote_python": data["remote_python"], "run_id": data["run_id"]}

        def execute():
            output = ""
            for line in process.stdout:
                output = (output + line)[-12000:]
                with self._runs_lock:
                    self._runs[run_id]["output"] = output
                try:
                    ready = json.loads(line)
                    if ready.get("external_trigger") == "LISTENING":
                        with self._runs_lock:
                            self._runs[run_id]["trigger_listener"] = {"address": ready["address"],
                                                                        "transport": ready["transport"]}
                except (ValueError, AttributeError, KeyError, TypeError):
                    pass
            process.stdout.close()
            process.wait()
            with self._runs_lock:
                run = self._runs[run_id]
                stopped = run["state"] == "STOPPING"
                stop_reason = run.get("stop_reason")
                self._processes.pop(run_id, None)
                self._gazebo_controls.pop(run_id, None)
                run.update(state="COLLECTING", output=output, returncode=process.returncode)
            fetch_status = "NOT_ATTEMPTED"
            fetch_error = None
            ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
            if data["control_socket"]:
                ssh.extend(("-S", data["control_socket"]))
            ssh.extend((data["ssh_target"], "head -c 16777217 -- " + shlex.quote(remote_report)))
            try:
                fetched = subprocess.run(ssh, capture_output=True, timeout=15, check=True)
                if len(fetched.stdout) > 16777216:
                    raise ValueError("远端报告超过 16 MiB")
                report = json.loads(fetched.stdout)
                if (type(report) is not dict or report.get("format") != "HIL_VIDEO_LIVE_SOFTWARE_RUN_V1"
                        or report.get("run_id") != data["run_id"]):
                    raise ValueError("远端报告格式或试验 ID 不匹配")
                (directory / "sender.json").write_bytes(fetched.stdout)
                fetch_status = "SAVED"
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                fetch_status = "FAILED"
                fetch_error = str(exc)
            summary = {"report_id": run_id, "run_id": data["run_id"], "scope": "GAZEBO_SSH_DIAGNOSTIC",
                       "state": "FAILED" if stop_reason else ("STOPPED" if stopped else ("COMPLETED" if process.returncode == 0 else "FAILED")),
                       "stop_reason": stop_reason,
                       "returncode": process.returncode, "remote_report": remote_report,
                       "model_contract": data.get("model_contract"),
                       "require_model_contract_digest": data.get("require_model_contract_digest", False),
                       "pose_run_id": pose_run_id, "expected_model_contract_sha256": data.get("expected_model_contract_sha256"),
                       "sender_report": fetch_status, "sender_report_error": fetch_error,
                       "output": output}
            try:
                (directory / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError as exc:
                summary["local_save_error"] = str(exc)
            with self._runs_lock:
                self._runs[run_id].update(summary)

        threading.Thread(target=execute, name="video-gazebo-run", daemon=True).start()
        return run_id

    def stop_gazebo_run(self, run_id):
        with self._runs_lock:
            process = self._processes.get(run_id)
            run = self._runs.get(run_id)
            if process is None or process.poll() is not None or run["scope"] != "GAZEBO_SSH_DIAGNOSTIC":
                raise ValueError("Gazebo 联调不存在或已结束")
            if run["state"] != "STOPPING":
                run["state"] = "STOPPING"
                process.terminate()

    def control_gazebo_run(self, run_id, action):
        with self._runs_lock:
            process = self._processes.get(run_id)
            config = self._gazebo_controls.get(run_id)
            run = self._runs.get(run_id)
            if process is None or process.poll() is not None or not config or run["state"] != "RUNNING":
                raise ValueError("Gazebo 联调不存在、已结束或未启用外部触发")
            listener = run.get("trigger_listener")
            if not listener:
                raise ValueError("注入机触发监听尚未就绪")
            external = config["external"]
            if action != "trigger" and not external.get("enable_control", False):
                raise ValueError("未启用外部暂停、恢复和停止")
            listener = dict(listener)
        remote = [config["remote_python"], "-m", "video_injection.external_trigger", "--host", listener["address"][0],
                  "--port", str(listener["address"][1]), "--key", external["key_path"], "--client", external["client_id"],
                  "--run-id", config["run_id"], "--transport", external["transport"]]
        if action == "trigger":
            if external["kind"] == "EVENT":
                remote.extend(("--event", external["value"]))
        else:
            remote.extend(("--action", action.upper()))
        command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
        if config["control_socket"]:
            command.extend(("-S", config["control_socket"]))
        command.extend((config["ssh_target"], "cd {} && exec {}".format(shlex.quote(config["remote_dir"]), shlex.join(remote))))
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("控制请求超时，动作是否执行未知，请先检查运行报告") from exc
        if result.returncode:
            detail = result.stderr.strip()[-1000:]
            if result.stdout.strip():
                detail += "；未认证响应：" + result.stdout.strip()[-1000:]
            raise ValueError("控制请求未确认，动作是否执行未知：" + detail)
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise ValueError("控制响应无效，动作是否执行未知") from exc

    def start_algorithm_run(self, data):
        run_id = uuid.uuid4().hex
        directory = Path(self.database).parent / "video_algorithm_runs"
        directory.mkdir(exist_ok=True)
        output = directory / run_id
        command = [sys.executable, "-m", "video_injection.ccore_algorithm_cli", "--db", self.database,
                   "--policy", data["policy_id"], "--model-port", str(data["model_port"]),
                   "--processor", self.algorithm_processor, "--seconds", str(data["seconds"]),
                   "--decoder", data["decoder"], "--max-late-steps", str(data["max_late_steps"]),
                   "--output", str(output)]
        if self.algorithm_result_sink is not None:
            command.extend(("--result-sink", self.algorithm_result_sink))
        if self.algorithm_result_port is not None:
            command.extend(("--result-port", str(self.algorithm_result_port)))
        if data["event"] is not None:
            command.extend(("--event", data["event"]))
        process = subprocess.Popen(command, cwd=str(WEB_DIR.parent), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with self._runs_lock:
            self._runs[run_id] = {"state": "RUNNING", "scope": "LOCAL_CCORE_ALGORITHM"}
            self._processes[run_id] = process

        def execute():
            _stdout, stderr = process.communicate()
            path = output / "summary.json"
            try:
                summary = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
                result = {"state": "COMPLETED" if process.returncode == 0 else "FAILED",
                          "scope": "LOCAL_CCORE_ALGORITHM", "summary": summary,
                          "error": stderr.strip() if process.returncode else None}
            except (OSError, ValueError) as exc:
                result = {"state": "FAILED", "scope": "LOCAL_CCORE_ALGORITHM", "summary": None, "error": str(exc)}
            with self._runs_lock:
                self._processes.pop(run_id, None)
                self._runs[run_id] = result

        threading.Thread(target=execute, name="video-algorithm-run", daemon=True).start()
        return run_id

    def start_target_run(self, data):
        run_id = uuid.uuid4().hex
        directory = Path(self.database).parent / "video_target_runs"
        directory.mkdir(exist_ok=True)
        output = directory / run_id
        mode = data.get("mode", "algorithm")
        if mode == "simulink":
            output.mkdir()
            command = [sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", data["bind"],
                       "--port", str(data["port"]), "--run-id", data["run_id"], "--sink-host", "127.0.0.1",
                       "--sink-port", str(data["sink_port"]), "--seconds", str(data["seconds"]),
                       "--decoder", data["decoder"], "--report", str(output / "receiver.json"), "--progress"]
        else:
            command = [sys.executable, "-u", "-m", "video_injection.target_algorithm_cli", "--bind", data["bind"],
                       "--port", str(data["port"]), "--run-id", data["run_id"], "--processor", self.algorithm_processor,
                       "--seconds", str(data["seconds"]), "--decoder", data["decoder"], "--output", str(output)]
        if data.get("backup_source") is not None:
            command.extend(("--backup-source", data["backup_source"]))
        command.extend(("--queue-frames", str(data.get("queue_frames", 1))))
        if data.get("warmup", False):
            command.append("--simulink-warmup")
        if mode == "algorithm" and self.algorithm_result_sink is not None:
            command.extend(("--result-sink", self.algorithm_result_sink))
        if mode == "algorithm" and self.algorithm_result_port is not None:
            command.extend(("--result-port", str(self.algorithm_result_port)))
        process = subprocess.Popen(command, cwd=str(WEB_DIR.parent), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with self._runs_lock:
            self._runs[run_id] = {"state": "PREPARING", "scope": "TARGET_ALGORITHM", "mode": mode, "bind": None}
            self._processes[run_id] = process

        def execute():
            for line in process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get("status") == "LISTENING":
                    with self._runs_lock:
                        if self._runs[run_id]["state"] == "PREPARING":
                            self._runs[run_id].update(state="LISTENING", bind=message["bind"])
                elif message.get("status") == "RUNNING":
                    with self._runs_lock:
                        self._runs[run_id]["progress"] = {"acknowledged": message["acknowledged"],
                                                          "dropped_frames": message["dropped_frames"],
                                                          "drop_reasons": message["drop_reasons"]}
            process.wait()
            stderr = process.stderr.read()
            process.stdout.close()
            process.stderr.close()
            path = output / "summary.json"
            try:
                summary = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
                receiver_path = output / "receiver.json"
                receiver = (json.loads(receiver_path.read_text(encoding="utf-8"))
                            if mode == "simulink" and receiver_path.is_file() else None)
                result = {"state": "COMPLETED" if process.returncode == 0 else "FAILED",
                          "scope": "TARGET_ALGORITHM", "mode": mode, "summary": summary, "receiver": receiver,
                          "error": stderr.strip() if process.returncode else None}
            except (OSError, ValueError) as exc:
                error = stderr.strip()
                result = {"state": "FAILED", "scope": "TARGET_ALGORITHM", "mode": mode, "summary": None,
                          "error": (error + "；" if error else "") + "报告读取失败：" + str(exc)}
            with self._runs_lock:
                self._processes.pop(run_id, None)
                self._runs[run_id] = result

        threading.Thread(target=execute, name="video-target-run", daemon=True).start()
        return run_id

    def stop_target_run(self, run_id):
        with self._runs_lock:
            process = self._processes.get(run_id)
            run = self._runs.get(run_id)
            if process is None or process.poll() is not None or run["scope"] != "TARGET_ALGORITHM":
                raise ValueError("接收运行不存在或已结束")
            if run["state"] != "STOPPING":
                process.terminate()
                run["state"] = "STOPPING"

    def start_software_run(self, data, trigger_kind):
        run_id = uuid.uuid4().hex
        directory = Path(self.database).parent / "video_runs"
        directory.mkdir(exist_ok=True)
        report_path = directory / (run_id + ".json")
        command = [sys.executable, "-m", "video_injection.software_cli", "--db", self.database,
                   "--policy", data["policy_id"], "--port", str(data["port"]), "--seconds", str(data["seconds"]),
                   "--start-step", str(data["start_step"]), "--report", str(report_path), "--control-stdin"]
        network = data.get("network")
        scope = "NETWORK_SIMULATION_UNQUALIFIED" if network else "LOCAL_LOOPBACK_SIMULATION"
        if network is not None:
            command.extend(("--network-destination", network["destination"], "--network-source", network["source"],
                            "--output-interface", network["interface"]))
        external = data.get("external")
        if external is not None:
            command.extend(("--trigger-bind", external["bind"], "--trigger-port", str(external["port"]),
                            "--trigger-key", external["key_path"], "--trigger-client", external["client_id"],
                            "--trigger-transport", external["transport"]))
            if external["enable_control"]:
                command.append("--enable-external-control")
        if data["manual"]:
            command.append("--manual")
        if data["event"] is not None:
            command.extend(("--event", data["event"]))
        process = subprocess.Popen(command, cwd=str(WEB_DIR.parent), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with self._runs_lock:
            self._runs[run_id] = {"state": "RUNNING", "report_path": str(report_path),
                                  "scope": scope,
                                  "control_state": "PREPARING",
                                  "trigger_kind": trigger_kind}
            self._processes[run_id] = process

        def execute():
            trigger_listener = None
            try:
                for line in process.stdout:
                    message = json.loads(line)
                    if "control_state" in message:
                        with self._runs_lock:
                            self._runs[run_id]["control_state"] = message["control_state"]
                    if message.get("external_trigger") == "LISTENING":
                        trigger_listener = {"address": message["address"], "transport": message["transport"],
                                            "control_enabled": external["enable_control"]}
                        with self._runs_lock:
                            self._runs[run_id]["trigger_listener"] = trigger_listener
                process.wait()
                stderr = process.stderr.read()
                process.stdout.close()
                process.stderr.close()
                process.stdin.close()
                report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else None
                result = {"state": "COMPLETED" if process.returncode == 0 else "FAILED",
                          "report_path": str(report_path) if report else None, "scope": scope,
                          "run_state": report["state"] if report else None,
                          "summary": report["summary"] if report else None,
                          "events": len(report["events"]) if report else 0,
                          "trigger_listener": trigger_listener,
                          "error": stderr.strip() if process.returncode else None}
            except (OSError, ValueError) as exc:
                result = {"state": "FAILED", "report_path": None, "scope": scope,
                          "error": str(exc)}
            with self._runs_lock:
                self._processes.pop(run_id, None)
                self._runs[run_id] = result

        threading.Thread(target=execute, name="video-software-run", daemon=True).start()
        return run_id

    def start_field_run(self, data):
        run_id = uuid.uuid4().hex
        directory = Path(self.database).parent / "video_field_runs"
        directory.mkdir(exist_ok=True)
        report_path = directory / (run_id + ".json")
        command = [sys.executable, "-m", "video_injection.rs422_software_cli", "--db", self.database,
                   "--policy", data["policy_id"], "--primary", data["primary"], "--secondary", data["secondary"],
                   "--baud", str(data["baud"]), "--sync-format", data["sync_format"],
                   "--max-late-steps", str(data["max_late_steps"]), "--timeout-ms", str(data["timeout_ms"]),
                   "--initial-timeout-ms", str(data["initial_timeout_ms"]), "--seconds", str(data["seconds"]),
                   "--port", str(data["port"]), "--operator", data["operator"], "--report", str(report_path),
                   "--control-stdin"]
        for key, option in (("network_destination", "--network-destination"), ("network_source", "--network-source"),
                            ("output_interface", "--output-interface"), ("backup_destination", "--backup-destination"),
                            ("backup_port", "--backup-port"), ("backup_source", "--backup-source"),
                            ("backup_interface", "--backup-interface"), ("event", "--event")):
            if data[key] is not None:
                command.extend((option, str(data[key])))
        if data["manual"]:
            command.append("--manual")
        process = subprocess.Popen(command, cwd=str(WEB_DIR.parent), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with self._runs_lock:
            self._runs[run_id] = {"state": "PREPARING", "report_path": str(report_path),
                                  "scope": "RS422_DRAFT_FIELD_TRIAL", "hardware_sync": "NOT_VERIFIED"}
            self._processes[run_id] = process

        def execute():
            try:
                for line in process.stdout:
                    message = json.loads(line)
                    if message.get("status") == "WAITING_DRAFT_SYNC":
                        with self._runs_lock:
                            if self._runs[run_id]["state"] != "STOPPING":
                                self._runs[run_id]["state"] = "WAITING_DRAFT_SYNC"
                process.wait()
                stderr = process.stderr.read()
                process.stdout.close()
                process.stderr.close()
                if not process.stdin.closed:
                    process.stdin.close()
                report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else None
                result = {"state": "COMPLETED" if process.returncode == 0 else "FAILED",
                          "report_path": str(report_path) if report else None, "scope": "RS422_DRAFT_FIELD_TRIAL",
                          "hardware_sync": "NOT_VERIFIED", "run_state": report["state"] if report else None,
                          "summary": report["summary"] if report else None,
                          "error": stderr.strip() if process.returncode else None}
            except (OSError, ValueError) as exc:
                result = {"state": "FAILED", "report_path": None, "scope": "RS422_DRAFT_FIELD_TRIAL",
                          "hardware_sync": "NOT_VERIFIED", "error": str(exc)}
            with self._runs_lock:
                self._processes.pop(run_id, None)
                self._runs[run_id] = result

        threading.Thread(target=execute, name="video-field-run", daemon=True).start()
        return run_id

    def stop_field_run(self, run_id):
        with self._runs_lock:
            process = self._processes.get(run_id)
            run = self._runs.get(run_id)
            if process is None or process.poll() is not None or run["scope"] != "RS422_DRAFT_FIELD_TRIAL":
                raise ValueError("现场联调不存在或已结束")
            if run["state"] != "STOPPING":
                process.stdin.write("STOP\n")
                process.stdin.flush()
                run["state"] = "STOPPING"

    def loopback_check(self, data):
        check_id = uuid.uuid4().hex
        parent = Path(self.database).parent / "video_loopback_checks"
        parent.mkdir(exist_ok=True)
        directory = parent / check_id
        try:
            result = run_check(self.database, data["policy_id"], data["seconds"], directory)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            return {"status": "FAILED", "error": str(exc), "check_id": check_id,
                    "partial_directory": str(directory)}
        return {"check_id": check_id, **result}

    def send_single_frame(self, data):
        report_id = uuid.uuid4().hex
        directory = Path(self.database).parent / "video_single_frames"
        directory.mkdir(exist_ok=True)
        report_path = directory / (report_id + ".json")
        command = [sys.executable, "-m", "video_injection.single_frame_cli", "--db", self.database,
                   "--policy", data["policy_id"], "--frame", str(data["frame"]),
                   "--model-step", str(data["model_step"]), "--port", str(data["port"]),
                   "--report", str(report_path)]
        completed = subprocess.run(command, cwd=str(WEB_DIR.parent), capture_output=True, text=True)
        if completed.returncode:
            return {"status": "FAILED", "error": completed.stderr.strip(),
                    "report_id": report_id if report_path.exists() else None}
        return {"status": "LOCAL_UDP_SENT", "report_id": report_id}

    def normalize_asset(self, catalog, asset, operator, fps, width=1280, height=720):
        conversion_id = uuid.uuid4().hex
        directory = Path(self.database).parent / "video_converted"
        directory.mkdir(exist_ok=True)
        output = directory / (conversion_id + ".mp4")
        manifest = directory / (conversion_id + ".json")
        command = [sys.executable, "-m", "video_injection.normalize_cli", str(asset.path), str(output),
                   "--manifest", str(manifest), "--fps", str(fps), "--width", str(width), "--height", str(height)]
        completed = subprocess.run(command, cwd=str(WEB_DIR.parent), capture_output=True, text=True)
        if completed.returncode:
            return {"status": "FAILED", "error": completed.stderr.strip(), "output_path": str(output)}
        try:
            asset_id = catalog.register(output, operator=operator, scanner=self.scanner)
        except (OSError, ValueError, sqlite3.Error) as exc:
            return {"status": "FAILED", "error": str(exc), "output_path": str(output), "manifest_path": str(manifest)}
        return {"status": "REGISTERED", "asset_id": asset_id, "conversion_id": conversion_id,
                "output_path": str(output)}

    def import_raw(self, catalog, data):
        conversion_id = uuid.uuid4().hex
        directory = Path(self.database).parent / "video_raw_imports"
        directory.mkdir(exist_ok=True)
        output = directory / (conversion_id + ".mp4")
        manifest = directory / (conversion_id + ".json")
        try:
            _, asset = convert_raw(data["path"], output, manifest, width=data["width"], height=data["height"],
                                   pixel_format=data["pixel_format"], fps=data["fps"], scanner=self.scanner)
            asset_id = catalog._store_inspected(asset, data["operator"])
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            return {"status": "FAILED", "error": str(exc), "output_path": str(output), "manifest_path": str(manifest)}
        return {"status": "REGISTERED", "asset_id": asset_id, "conversion_id": conversion_id,
                "output_path": str(output)}

    def import_elementary(self, catalog, data):
        conversion_id = uuid.uuid4().hex
        directory = Path(self.database).parent / "video_elementary_imports"
        directory.mkdir(exist_ok=True)
        output = directory / (conversion_id + ".mp4")
        manifest = directory / (conversion_id + ".json")
        try:
            _, asset = import_elementary(data["path"], output, manifest, codec=data["codec"], fps=data["fps"], scanner=self.scanner)
            asset_id = catalog._store_inspected(asset, data["operator"])
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            return {"status": "FAILED", "error": str(exc), "output_path": str(output), "manifest_path": str(manifest)}
        return {"status": "REGISTERED", "asset_id": asset_id, "conversion_id": conversion_id, "output_path": str(output)}

    def control_software_run(self, run_id, action, *, event=None):
        with self._runs_lock:
            process = self._processes.get(run_id)
            if process is None or process.poll() is not None:
                raise ValueError("软件联调不存在或已结束")
            run = self._runs[run_id]
            if run["scope"] not in ("LOCAL_LOOPBACK_SIMULATION", "NETWORK_SIMULATION_UNQUALIFIED"):
                raise ValueError("该运行不是模拟时钟联调")
            if action == "stop":
                if run["state"] != "STOPPING":
                    process.stdin.write("STOP\n")
                    process.stdin.flush()
                    run["state"] = "STOPPING"
                return "STOPPING"
            if action in ("trigger", "event"):
                expected_kind = "MANUAL" if action == "trigger" else "EVENT"
                if run["state"] != "RUNNING" or run["control_state"] != "ARMED" or run["trigger_kind"] != expected_kind:
                    raise ValueError("当前未等待对应类型的触发")
                command = "TRIGGER" if action == "trigger" else "EVENT " + json.dumps(event, ensure_ascii=True)
                process.stdin.write(command + "\n")
                process.stdin.flush()
                return "SUBMITTED"
            expected = "RUNNING" if action == "pause" else "PAUSED"
            if run["state"] != "RUNNING" or run["control_state"] != expected:
                raise ValueError("当前软件运行状态不能执行该操作")
            process.stdin.write(action.upper() + "\n")
            process.stdin.flush()
            run["control_state"] = "PAUSING" if action == "pause" else "RESUMING"
            return run["control_state"]

    @property
    def address(self):
        return self._server.server_address

    def serve_in_thread(self):
        if self._started or self._closed:
            raise RuntimeError("服务已启动或关闭")
        self._started = True
        thread = threading.Thread(target=self._server.serve_forever, name="video-management", daemon=True)
        thread.start()
        return thread

    def serve_forever(self):
        if self._started or self._closed:
            raise RuntimeError("服务已启动或关闭")
        self._started = True
        self._server.serve_forever()

    def close(self):
        if not self._closed:
            self._closed = True
            if self._started:
                self._server.shutdown()
            self._server.server_close()
            with self._runs_lock:
                processes = list(self._processes.items())
                for run_id, process in processes:
                    if self._runs[run_id]["scope"] == "GAZEBO_POSE_DIAGNOSTIC":
                        process.send_signal(signal.SIGINT)
                    elif self._runs[run_id]["scope"] in ("LOCAL_CCORE_ALGORITHM", "TARGET_ALGORITHM", "GAZEBO_SSH_DIAGNOSTIC", "SSH_CCORE_FILE_UNQUALIFIED"):
                        process.terminate()
                    else:
                        process.stdin.close()
            for _, process in processes:
                process.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser(description="运行本机视频资源管理接口")
    parser.add_argument("--db", required=True, help="独立视频目录 SQLite 文件")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--clamav-executable", help="可选 ClamAV 扫描器的绝对路径")
    parser.add_argument("--clamav-db", help="扫描器病毒库路径；不会自动更新")
    parser.add_argument("--algorithm-processor", help="可选：本机算法联调用可信 Python 模块:函数")
    parser.add_argument("--gazebo-annotation-provider", help="可选：本机 Gazebo 帧可信标注函数，模块:函数；将执行指定代码")
    result_mode = parser.add_mutually_exclusive_group()
    result_mode.add_argument("--algorithm-result-sink", help="可选：可信结果适配函数，模块:函数")
    result_mode.add_argument("--algorithm-result-port", type=int, help="可选：本机结果接收 TCP 端口")
    args = parser.parse_args()
    if bool(args.clamav_executable) != bool(args.clamav_db):
        parser.error("必须同时指定 ClamAV 程序与病毒库")
    try:
        scanner = ClamAVScanner(args.clamav_executable, args.clamav_db) if args.clamav_executable else None
    except OSError as exc:
        parser.error("无法读取扫描器或病毒库：{}".format(exc))
    try:
        server = VideoManagementServer(args.db, port=args.port, scanner=scanner,
                                       algorithm_processor=args.algorithm_processor,
                                       algorithm_result_sink=args.algorithm_result_sink,
                                       algorithm_result_port=args.algorithm_result_port,
                                       gazebo_annotation_provider=args.gazebo_annotation_provider)
    except ValueError as exc:
        parser.error(str(exc))
    def request_stop(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, request_stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # serve_forever 已退出，不需要在同一线程调用 shutdown。
        server._started = False
        server.close()


if __name__ == "__main__":
    main()
