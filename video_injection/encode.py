"""单帧 H.264 编码，用于软件链路联调。"""

from pathlib import Path

from .decode import DecodedFrame
def encode_h264_frame(frame: DecodedFrame, *, ffmpeg=Path("/usr/bin/ffmpeg"), timeout=120):
    """编码为带 SPS/PPS 的独立 IDR；不提供连续视频码率或实时性保证。"""
    if not isinstance(frame, DecodedFrame):
        raise ValueError("需要已解码视频帧")
    if ((frame.width, frame.height, frame.pixel_format) != (1280, 720, "yuv420p")
            or len(frame.pixels) != 1280 * 720 * 3 // 2):
        raise ValueError("视频帧格式或像素长度不符合编码输入")
    from subprocess import PIPE, run, TimeoutExpired
    try:
        result = run((str(ffmpeg), "-v", "error", "-xerror", "-nostdin", "-f", "rawvideo",
                      "-pix_fmt", "yuv420p", "-s", "1280x720", "-r", "30", "-i", "pipe:0",
                      "-frames:v", "1", "-c:v", "libx264", "-preset", "ultrafast",
                      "-tune", "zerolatency", "-x264-params", "keyint=1:repeat-headers=1",
                      "-f", "h264", "pipe:1"), input=frame.pixels, stdout=PIPE, stderr=PIPE,
                     timeout=timeout, check=False)
    except (OSError, TimeoutExpired) as exc:
        raise ValueError("H.264 编码程序不可用或超时") from exc
    if result.returncode or not result.stdout:
        raise ValueError("H.264 编码失败：" + result.stderr.decode("utf-8", "replace")[-2000:])
    return result.stdout
