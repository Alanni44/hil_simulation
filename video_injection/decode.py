"""按展示帧号离线解码，为注入链路准备实际像素。"""

from dataclasses import dataclass
import hashlib
from pathlib import Path

from .resources import VideoAsset, VideoResourceError, _run


@dataclass(frozen=True)
class DecodedFrame:
    resource_sha256: str
    frame_index: int
    pts_us: int
    width: int
    height: int
    pixel_format: str
    pixels_sha256: str
    pixels: bytes


def verify_asset(asset: VideoAsset):
    """在打开解码流前核对资源是否与已检查的索引一致。"""
    if not isinstance(asset, VideoAsset):
        raise VideoResourceError("需要已检查的视频资源")
    digest = hashlib.sha256()
    try:
        with asset.path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise VideoResourceError("视频资源不可读取") from exc
    if digest.hexdigest() != asset.sha256:
        raise VideoResourceError("视频资源已变化，请重新检查并生成帧索引")


def decode_frame(asset: VideoAsset, frame_index: int, *, ffmpeg=Path("/usr/bin/ffmpeg"), timeout=120):
    """解码一帧为 1280×720 YUV420P，等比例缩放并补黑边。

    本函数用于离线准备和检查，每次调用都会启动解码器，不提供实时发送保证。
    """
    verify_asset(asset)
    if type(frame_index) is not int or not 0 <= frame_index < len(asset.frames):
        raise VideoResourceError("帧号超出视频帧索引范围")
    filters = ("select=eq(n\\,{})".format(frame_index)
               + ",scale=1280:720:force_original_aspect_ratio=decrease"
               + ",pad=1280:720:(ow-iw)/2:(oh-ih)/2,format=yuv420p")
    pixels = _run((str(ffmpeg), "-v", "error", "-xerror", "-nostdin", "-i", str(asset.path),
                   "-map", "0:v:0", "-vf", filters, "-frames:v", "1", "-vsync", "0",
                   "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"), timeout)
    if len(pixels) != 1280 * 720 * 3 // 2:
        raise VideoResourceError("解码帧像素数据长度不符合输出格式")
    digest = hashlib.sha256(pixels).hexdigest()
    expected = asset.frames[frame_index].pixels_sha256
    if expected is not None and digest != expected:
        raise VideoResourceError("解码帧哈希与登记索引不一致")
    return DecodedFrame(asset.sha256, frame_index, asset.frames[frame_index].pts_us,
                        1280, 720, "yuv420p", digest, pixels)
