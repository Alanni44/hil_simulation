"""为管理页面生成真实视频帧预览。"""

from pathlib import Path
import subprocess

from .decode import decode_frame
from .resources import VideoResourceError


def preview_jpeg(asset, frame_index, *, ffmpeg=Path("/usr/bin/ffmpeg"), timeout=120):
    frame = decode_frame(asset, frame_index, ffmpeg=ffmpeg, timeout=timeout)
    try:
        result = subprocess.run((str(ffmpeg), "-v", "error", "-xerror", "-nostdin", "-f", "rawvideo",
                                 "-pix_fmt", "yuv420p", "-s", "1280x720", "-i", "pipe:0",
                                 "-frames:v", "1", "-vf", "scale=640:360", "-q:v", "3",
                                 "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"),
                                input=frame.pixels, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VideoResourceError("视频预览生成失败") from exc
    if result.returncode or not result.stdout.startswith(b"\xff\xd8"):
        raise VideoResourceError("视频预览生成失败")
    return result.stdout
