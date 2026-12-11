"""按显式格式将 RAW 文件转换为可登记的 MP4，保留来源记录。"""

import argparse
from dataclasses import replace
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import subprocess

from .malware import ClamAVScanner
from .resources import VideoResourceError, assess_30fps_steps, inspect_mp4, missing_video_error


def convert_raw(source, output, manifest_path, *, width, height, pixel_format, fps, scanner=None):
    """转换并检查 RAW，返回来源记录及已检查输出；失败时保留可能的部分文件。"""
    source, output, manifest_path = Path(source), Path(output), Path(manifest_path)
    if output.suffix.lower() != ".mp4" or manifest_path.suffix.lower() != ".json":
        raise ValueError("输出必须是 .mp4，来源记录必须是 .json")
    if output.exists() or manifest_path.exists():
        raise ValueError("输出或来源记录已存在，请选择新路径")
    if (type(width) is not int or type(height) is not int or not 2 <= width <= 8192
            or not 2 <= height <= 8192 or width % 2 or height % 2):
        raise ValueError("宽高须为 2 至 8192 的偶数")
    if pixel_format not in ("yuv420p", "rgb24", "bgr24"):
        raise ValueError("不支持的 RAW 像素格式")
    try:
        fps = Fraction(fps)
    except (ValueError, ZeroDivisionError):
        raise ValueError("帧率须为整数或分数") from None
    if not 1 <= fps <= 120:
        raise ValueError("帧率须为 1 至 120 fps")
    try:
        source = source.resolve(strict=True)
    except FileNotFoundError as exc:
        raise missing_video_error(source) from exc
    if not source.is_file():
        raise VideoResourceError("RAW 资源必须是文件")
    frame_bytes = width * height * 3
    if pixel_format == "yuv420p":
        frame_bytes //= 2
    size = source.stat().st_size
    if not size or size % frame_bytes:
        raise VideoResourceError("RAW 文件大小不是所声明格式的完整帧整数倍")
    source_scan = None if scanner is None else scanner.scan(source)
    source_hash = hashlib.sha256()
    frame_hashes = []
    with source.open("rb") as file:
        for _ in range(size // frame_bytes):
            frame = file.read(frame_bytes)
            source_hash.update(frame)
            frame_hashes.append(hashlib.sha256(frame).hexdigest())
    fps_text = "{}/{}".format(fps.numerator, fps.denominator)
    result = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-nostdin", "-n",
                             "-f", "rawvideo", "-pixel_format", pixel_format,
                             "-video_size", "{}x{}".format(width, height), "-framerate", fps_text,
                             "-i", str(source), "-an", "-vsync", "0", "-c:v", "libx264", "-preset",
                             "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                             str(output)), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise VideoResourceError("RAW 转换失败：" + result.stderr.decode("utf-8", "replace").strip())
    output_scan = None if scanner is None else scanner.scan(output.resolve(strict=True))
    output_asset = inspect_mp4(output)
    if output_scan is not None:
        output_asset = replace(output_asset, malware_scan="NO_THREAT_FOUND_BY_CLAMAV", malware_scan_details=output_scan)
    if len(output_asset.frames) != len(frame_hashes):
        raise VideoResourceError("转换后的帧数与源 RAW 不一致")
    mappings = []
    for index, frame in enumerate(output_asset.frames):
        numerator = index * 1_000_000 * fps.denominator
        expected_pts = (numerator * 2 + fps.numerator) // (2 * fps.numerator)
        if abs(frame.pts_us - expected_pts) > 1:
            raise VideoResourceError("转换后的帧时间与声明帧率不一致")
        mappings.append({"frame_index": index, "source_byte_offset": index * frame_bytes,
                         "source_frame_sha256": frame_hashes[index], "output_pts_us": frame.pts_us,
                         "output_canonical_pixels_sha256": frame.pixels_sha256})
    manifest = {"format": "HIL_VIDEO_RAW_IMPORT_V1",
                "source": {"path": str(source), "sha256": source_hash.hexdigest(), "size_bytes": size,
                           "width": width, "height": height, "pixel_format": pixel_format,
                           "fps": fps_text, "frame_bytes": frame_bytes, "frames": len(frame_hashes),
                           "malware_scan": "NO_THREAT_FOUND_BY_CLAMAV" if source_scan else "NOT_PERFORMED_BY_MODULE",
                           "malware_scan_details": source_scan},
                "output": {"path": str(output_asset.path), "sha256": output_asset.sha256, "frames": len(output_asset.frames),
                           "source_30fps_step_check": assess_30fps_steps(output_asset),
                           "malware_scan": output_asset.malware_scan, "malware_scan_details": output_scan},
                "transform": "RAW_TO_H264_MP4_YUV420P_CRF18", "lossy": True,
                "frame_mapping": "INPUT_ORDER_EXPECTED_COUNT_AND_PTS_CHECKED",
                "mapping_content_validation": "NOT_VERIFIED_LOSSY", "annotations": "NOT_COPIED",
                "frames": mappings, "scope": "OFFLINE_PREPARATION_ONLY"}
    with manifest_path.open("x", encoding="utf-8") as file:
        json.dump(manifest, file, ensure_ascii=False, indent=2)
        file.write("\n")
    return manifest, output_asset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="已有 RAW 文件，不会修改")
    parser.add_argument("output", type=Path, help="新建 MP4，不覆盖")
    parser.add_argument("--manifest", required=True, type=Path, help="新建来源记录 JSON，不覆盖")
    parser.add_argument("--width", required=True, type=int, help="源宽度，偶数像素")
    parser.add_argument("--height", required=True, type=int, help="源高度，偶数像素")
    parser.add_argument("--pixel-format", required=True, choices=("yuv420p", "rgb24", "bgr24"))
    parser.add_argument("--fps", required=True, help="源帧率，整数或分数，例如 25 或 30000/1001")
    parser.add_argument("--clamav-executable", help="可选扫描器程序路径")
    parser.add_argument("--clamav-db", help="与扫描器配套的病毒库路径")
    args = parser.parse_args()
    if bool(args.clamav_executable) != bool(args.clamav_db):
        parser.error("必须同时指定 ClamAV 程序与病毒库")
    try:
        scanner = ClamAVScanner(args.clamav_executable, args.clamav_db) if args.clamav_executable else None
        _, output = convert_raw(args.source, args.output, args.manifest, width=args.width, height=args.height,
                                pixel_format=args.pixel_format, fps=args.fps, scanner=scanner)
    except (OSError, ValueError) as exc:
        parser.exit(1, "RAW 导入失败：{}\n".format(exc))
    print(json.dumps({"output": str(output.path), "asset_sha256": output.sha256,
                      "frames": len(output.frames), "manifest": str(args.manifest.resolve())}, ensure_ascii=False))


if __name__ == "__main__":
    main()
