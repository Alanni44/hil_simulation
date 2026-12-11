"""视频资源目录命令行入口。"""

import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from .catalog import VideoCatalog
from .malware import ClamAVScanner
from .resources import VideoResourceError


def _run_module(module, argv):
    res = subprocess.run([sys.executable, "-m", module, *argv], capture_output=True, text=True)
    if res.returncode != 0:
        raise ValueError("{} 失败：{}".format(module, (res.stderr or res.stdout).strip()))


def _auto_ingest(args, catalog, scanner):
    source = Path(args.source).resolve()
    if not source.is_file():
        raise ValueError("源视频文件不存在：{}".format(source))
    kind = args.source_kind
    if kind == "auto":
        ext = source.suffix.lower()
        kind = {".mp4": "mp4", ".h264": "h264", ".264": "h264", ".h265": "hevc", ".hevc": "hevc"}.get(ext)
        if kind is None:
            raise ValueError("无法从扩展名推断类型，请显式指定 --source-kind (mp4|h264|hevc|raw)")
    work_dir = Path(args.work_dir).resolve() if args.work_dir else (Path(args.db).resolve().parent / "video_ingested")
    work_dir.mkdir(parents=True, exist_ok=True)
    stamp = "{}-{}".format(source.stem, time.strftime("%Y%m%d-%H%M%S"))
    stage_mp4 = source
    if kind == "raw":
        if not all((args.pixel_format, args.src_width, args.src_height, args.src_fps)):
            raise ValueError("RAW 导入须同时指定 --pixel-format、--src-width、--src-height 和 --src-fps")
        stage_mp4 = work_dir / (stamp + "-raw.mp4")
        _run_module("video_injection.raw_import_cli", [
            str(source), str(stage_mp4), "--manifest", str(work_dir / (stamp + "-raw.json")),
            "--width", str(args.src_width), "--height", str(args.src_height),
            "--pixel-format", args.pixel_format, "--fps", str(args.src_fps),
        ])
    elif kind in ("h264", "hevc"):
        if not args.src_fps:
            raise ValueError("裸码流导入须指定声明帧率 --src-fps")
        stage_mp4 = work_dir / (stamp + "-" + kind + ".mp4")
        _run_module("video_injection.elementary_import_cli", [
            str(source), str(stage_mp4), "--codec", kind, "--fps", str(args.src_fps),
            "--manifest", str(work_dir / (stamp + "-" + kind + ".json")),
        ])
    norm_mp4 = work_dir / (stamp + "-norm.mp4")
    norm_manifest = work_dir / (stamp + "-norm.json")
    _run_module("video_injection.normalize_cli", [
        str(stage_mp4), str(norm_mp4), "--manifest", str(norm_manifest),
        "--fps", str(args.target_fps), "--width", str(args.target_width), "--height", str(args.target_height),
    ])
    asset_id = catalog.register(norm_mp4, operator=args.operator, scanner=scanner)
    return {
        "asset_id": asset_id,
        "source_kind": kind,
        "source_path": str(source),
        "normalized_path": str(norm_mp4),
        "manifest_path": str(norm_manifest),
        "target_fps": str(args.target_fps),
        "target_size": [args.target_width, args.target_height],
    }


def main():
    parser = argparse.ArgumentParser(description="管理图像注入的视频资源、标注和策略")
    parser.add_argument("--db", required=True, help="独立的视频目录 SQLite 文件")
    actions = parser.add_subparsers(dest="action", required=True)
    register = actions.add_parser("register", help="检查并登记本地 MP4")
    register.add_argument("video")
    register.add_argument("--operator", required=True)
    register.add_argument("--clamav-executable", help="可选 ClamAV 可执行文件路径")
    register.add_argument("--clamav-db", help="与扫描器配套的病毒库路径")
    ingest = actions.add_parser("ingest", help="一站式自动预处理（H.264/H.265/RAW/帧率缩放）并登记入库")
    ingest.add_argument("source", help="源文件路径")
    ingest.add_argument("--source-kind", choices=("auto", "mp4", "h264", "hevc", "raw"), default="auto")
    ingest.add_argument("--pixel-format", choices=("yuv420p", "rgb24", "bgr24"), help="RAW 像素格式")
    ingest.add_argument("--src-width", type=int, help="RAW 源宽")
    ingest.add_argument("--src-height", type=int, help="RAW 源高")
    ingest.add_argument("--src-fps", help="RAW 或裸码流声明帧率，如 25 或 30")
    ingest.add_argument("--target-fps", default="30", help="规范目标帧率，默认 30（25 可严格对齐 250 Hz）")
    ingest.add_argument("--target-width", type=int, default=1920, help="目标宽，默认 1920（兼容 1280）")
    ingest.add_argument("--target-height", type=int, default=1080, help="目标高，默认 1080（兼容 720）")
    ingest.add_argument("--work-dir", help="可选预处理输出目录，默认位于数据库旁 video_ingested/")
    ingest.add_argument("--operator", required=True)
    ingest.add_argument("--clamav-executable", help="可选 ClamAV 可执行文件路径")
    ingest.add_argument("--clamav-db", help="与扫描器配套的病毒库路径")
    actions.add_parser("assets", help="列出资源")
    relink = actions.add_parser("relink", help="将资源显式关联到哈希相同的新路径")
    relink.add_argument("asset_id")
    relink.add_argument("video")
    relink.add_argument("--operator", required=True)
    history = actions.add_parser("path-history", help="列出资源路径变更记录")
    history.add_argument("asset_id")
    annotation = actions.add_parser("annotate", help="添加帧标注")
    annotation.add_argument("asset_id")
    annotation.add_argument("frame", type=int)
    annotation.add_argument("--label", required=True)
    annotation.add_argument("--phase", required=True)
    annotation.add_argument("--details", default="{}", help="标注详情 JSON 对象")
    annotation.add_argument("--operator", required=True)
    annotations = actions.add_parser("annotations", help="列出资源标注")
    annotations.add_argument("asset_id")
    policy = actions.add_parser("policy", help="登记注入策略")
    policy.add_argument("asset_id")
    policy.add_argument("--run", required=True)
    policy.add_argument("--model", required=True)
    policy.add_argument("--scene", required=True)
    policy.add_argument("--trigger", choices=("MANUAL", "MODEL_STEP", "EVENT"), required=True)
    policy.add_argument("--step", type=int)
    policy.add_argument("--event")
    policy.add_argument("--loop", action="store_true")
    policy.add_argument("--operator", required=True)
    policies = actions.add_parser("policies", help="按试验 ID 列出策略")
    policies.add_argument("run_id")
    args = parser.parse_args()
    try:
        with VideoCatalog(args.db) as catalog:
            if args.action == "register":
                if bool(args.clamav_executable) != bool(args.clamav_db):
                    raise ValueError("必须同时指定 ClamAV 程序与病毒库")
                scanner = ClamAVScanner(args.clamav_executable, args.clamav_db) if args.clamav_executable else None
                result = {"asset_id": catalog.register(args.video, operator=args.operator, scanner=scanner)}
            elif args.action == "ingest":
                if bool(args.clamav_executable) != bool(args.clamav_db):
                    raise ValueError("必须同时指定 ClamAV 程序与病毒库")
                scanner = ClamAVScanner(args.clamav_executable, args.clamav_db) if args.clamav_executable else None
                result = _auto_ingest(args, catalog, scanner)
            elif args.action == "assets":
                result = catalog.list_assets()
            elif args.action == "relink":
                catalog.relink_asset(args.asset_id, args.video, operator=args.operator)
                result = {"asset_id": args.asset_id, "path_history": catalog.asset_path_history(args.asset_id)}
            elif args.action == "path-history":
                result = catalog.asset_path_history(args.asset_id)
            elif args.action == "annotate":
                result = {"annotation_id": catalog.add_annotation(args.asset_id, args.frame, label=args.label,
                          phase=args.phase, details=json.loads(args.details), operator=args.operator)}
            elif args.action == "annotations":
                result = catalog.annotations(args.asset_id)
            elif args.action == "policy":
                if (args.trigger == "MODEL_STEP" and args.event is not None
                        or args.trigger == "EVENT" and args.step is not None
                        or args.trigger == "MANUAL" and (args.step is not None or args.event is not None)):
                    raise ValueError("触发类型与触发参数不匹配")
                value = args.step if args.trigger == "MODEL_STEP" else args.event if args.trigger == "EVENT" else None
                result = {"policy_id": catalog.add_policy(args.asset_id, run_id=args.run, model_version=args.model,
                          scene_version=args.scene, trigger_kind=args.trigger, trigger_value=value,
                          loop=args.loop, operator=args.operator)}
            else:
                result = catalog.policies(args.run_id)
    except (ValueError, OSError, sqlite3.Error, VideoResourceError) as exc:
        parser.exit(1, "视频目录操作失败：{}\n".format(exc))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
