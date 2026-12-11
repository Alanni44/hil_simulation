"""离线检查视频资源并生成展示顺序的帧索引。"""

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import subprocess


class VideoResourceError(ValueError):
    """资源不能用于当前离线准备流程。"""


def missing_video_error(path):
    return VideoResourceError("视频文件不存在：{}。请填写实际文件路径；相对路径以当前工作目录 {} 为起点".format(
        path, Path.cwd()))


@dataclass(frozen=True)
class VideoFrameIndex:
    index: int
    pts_us: int
    keyframe: bool
    duration_us: int = None
    pixels_sha256: str = None


@dataclass(frozen=True)
class VideoAsset:
    path: Path
    sha256: str
    size_bytes: int
    codec: str
    width: int
    height: int
    pixel_format: str
    frames: tuple
    average_frame_rate: str = None
    duration_us: int = None
    malware_scan: str = "NOT_PERFORMED_BY_MODULE"
    malware_scan_details: dict = None


def assess_30fps_steps(asset):
    """比较源帧的 1ms 步号与 30 fps 基线，不判断实时发送能力。"""
    if len(asset.frames) < 2:
        return {"status": "INSUFFICIENT_FRAMES", "first_mismatch": None}
    for frame in asset.frames:
        actual = (frame.pts_us + 500) // 1000
        expected = (frame.index * 1000 + 15) // 30
        if actual != expected:
            return {"status": "DIFFERENT", "first_mismatch": {"frame_index": frame.index,
                    "actual_step_offset": actual, "expected_step_offset": expected}}
    return {"status": "MATCHES_OBSERVED_STEPS", "first_mismatch": None}


def _run(argv, timeout):
    try:
        result = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VideoResourceError("视频检查程序不可用或执行超时") from exc
    if result.returncode:
        raise VideoResourceError("视频检查失败：" + result.stderr.decode("utf-8", "replace")[-2000:])
    return result.stdout


def inspect_mp4(path, *, ffprobe=Path("/usr/bin/ffprobe"), ffmpeg=Path("/usr/bin/ffmpeg"), timeout=None):
    """读取真实 MP4 的视频流和帧时间，检查完整解码并返回资源哈希。

    帧号按显示顺序从零编号，PTS 相对第一帧；索引不宣称注入或目标端消费。
    """
    try:
        path = Path(path).resolve(strict=True)
    except FileNotFoundError as exc:
        raise missing_video_error(path) from exc
    if not path.is_file():
        raise VideoResourceError("视频资源必须是文件")
    probe = _run((str(ffprobe), "-v", "error", "-select_streams", "v:0", "-show_streams",
                  "-show_format", "-show_frames", "-show_entries",
                  "format=format_name:stream=codec_name,width,height,pix_fmt,avg_frame_rate,duration:"
                  "frame=best_effort_timestamp_time,pkt_duration_time,key_frame", "-of", "json", str(path)),
                 120 if timeout is None else timeout)
    try:
        data = json.loads(probe)
        stream = data["streams"][0]
        if "mp4" not in data["format"]["format_name"].split(",") or stream["codec_name"] not in ("h264", "hevc"):
            raise VideoResourceError("仅支持 MP4 容器内的 H.264/H.265 视频")
        raw_frames = data["frames"]
        if not raw_frames:
            raise VideoResourceError("视频没有可解码帧")
        times = [Decimal(frame["best_effort_timestamp_time"]) for frame in raw_frames]
        if any(not value.is_finite() for value in times):
            raise VideoResourceError("视频帧时间戳无效")
        origin = times[0]
        frames = []
        for index, (time, frame) in enumerate(zip(times, raw_frames)):
            duration = frame.get("pkt_duration_time")
            duration_us = None if duration is None else int((Decimal(duration) * 1_000_000).to_integral_value(
                rounding=ROUND_HALF_UP))
            if duration_us is not None and duration_us <= 0:
                raise VideoResourceError("视频帧时长无效")
            frames.append(VideoFrameIndex(index, int(((time - origin) * 1_000_000).to_integral_value(
                rounding=ROUND_HALF_UP)), bool(frame["key_frame"]), duration_us))
        frames = tuple(frames)
        if any(later.pts_us <= earlier.pts_us for earlier, later in zip(frames, frames[1:])):
            raise VideoResourceError("视频帧时间戳必须严格递增")
        width, height, pixel_format = stream["width"], stream["height"], stream["pix_fmt"]
        average_frame_rate = stream.get("avg_frame_rate")
        if average_frame_rate in (None, "0/0"):
            average_frame_rate = None
        duration = stream.get("duration")
        duration_us = None if duration in (None, "N/A") else int((Decimal(duration) * 1_000_000).to_integral_value(
            rounding=ROUND_HALF_UP))
    except (KeyError, IndexError, TypeError, ValueError, InvalidOperation) as exc:
        if isinstance(exc, VideoResourceError):
            raise
        raise VideoResourceError("视频元数据不完整或无效") from exc

    hash_timeout = 120 + len(frames) * 0.05 if timeout is None else timeout
    framehash = _run((str(ffmpeg), "-v", "error", "-xerror", "-nostdin", "-i", str(path),
                      "-map", "0:v:0", "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,"
                      "pad=1280:720:(ow-iw)/2:(oh-ih)/2,format=yuv420p", "-vsync", "0",
                      "-f", "framehash", "-hash", "sha256", "-"), hash_timeout)
    hashes = [line.rsplit(b",", 1)[-1].strip().decode("ascii")
              for line in framehash.splitlines() if line and not line.startswith(b"#")]
    if len(hashes) != len(frames) or any(len(value) != 64 for value in hashes):
        raise VideoResourceError("解码帧数或帧哈希与视频索引不一致")
    frames = tuple(replace(frame, pixels_sha256=value) for frame, value in zip(frames, hashes))
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return VideoAsset(path, digest.hexdigest(), path.stat().st_size, stream["codec_name"],
                      width, height, pixel_format, frames, average_frame_rate, duration_us)
