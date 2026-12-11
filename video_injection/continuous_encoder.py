"""持续 H.264 编码与 RTP 分包，供视频注入的软件执行层使用。"""

import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import time

from .decode import DecodedFrame
from .rtp import H264RtpPacketizer
from .rtp_probe import reassemble_h264


class VideoEncoderError(RuntimeError):
    """编码器或其本机 RTP 输出失败。"""


class ContinuousH264Encoder:
    """一个 FFmpeg 进程持续编码；逐帧同步调用，不应放在 1ms 实时线程。

    FFmpeg 的 RTP 输出经本机 UDP 接收。每次输入一帧并收齐其 marker 后，
    用对应模型步号重写 RTP 时间戳；本机丢包和超时会终止当前编码会话。
    """

    def __init__(self, *, ffmpeg=Path("/usr/bin/ffmpeg"), timeout=5, max_datagram=1200, intra_only=False,
                 width=1280, height=720):
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("编码超时时间必须为正")
        if type(max_datagram) is not int or not 256 <= max_datagram <= 65507:
            raise ValueError("RTP 最大报文长度无效")
        if type(intra_only) is not bool:
            raise ValueError("帧内编码选项必须是布尔值")
        if any(type(value) is not int or not 2 <= value <= 8192 or value % 2 for value in (width, height)):
            raise ValueError("YUV420P 编码宽高必须是 2–8192 的偶数")
        self.width, self.height = width, height
        self.timeout, self.max_datagram = timeout, max_datagram
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        self._socket.bind(("127.0.0.1", 0))
        port = self._socket.getsockname()[1]
        self._closed = False
        self._failed = False
        self._sequence = None
        self._last_step = None
        self._packetizer = None
        self._internal_datagram = 60000
        hd_plus = width * height > 1280 * 720
        enc_threads = "2" if hd_plus else "1"
        enc_bitrate = "18M" if hd_plus else "12M"
        enc_bufsize = "800k" if hd_plus else "400k"
        try:
            self._process = subprocess.Popen(
                (str(ffmpeg), "-v", "error", "-xerror", "-nostdin", "-f", "rawvideo",
                 "-pix_fmt", "yuv420p", "-s", "{}x{}".format(width, height), "-r", "30", "-i", "pipe:0",
                 "-an", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                 "-threads", enc_threads, "-b:v", enc_bitrate, "-maxrate", enc_bitrate, "-bufsize", enc_bufsize,
                 "-g", "1" if intra_only else "30", "-bf", "0",
                 "-x264-params", "repeat-headers=1:scenecut=0", "-payload_type", "96",
                 "-rtpflags", "skip_rtcp", "-f", "rtp",
                 "rtp://127.0.0.1:{}?pkt_size={}".format(port, self._internal_datagram)),
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                bufsize=0)
            os.set_blocking(self._process.stdin.fileno(), False)
        except OSError as exc:
            self._socket.close()
            raise VideoEncoderError("无法启动持续编码器") from exc

    def encode(self, frame, *, model_step):
        if self._closed or self._failed:
            raise VideoEncoderError("编码会话不可用")
        if not isinstance(frame, DecodedFrame) or (frame.width, frame.height, frame.pixel_format) != (self.width, self.height, "yuv420p") or len(frame.pixels) != self.width * self.height * 3 // 2:
            raise ValueError("视频帧尺寸或像素格式与编码会话不一致")
        if type(model_step) is not int or model_step < 0 or (self._last_step is not None and model_step <= self._last_step):
            raise ValueError("模型步号必须严格递增")
        deadline = time.monotonic() + self.timeout
        try:
            view = memoryview(frame.pixels)
            while view:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [self._process.stdin], [], remaining)[1]:
                    raise VideoEncoderError("编码器写入超时")
                count = os.write(self._process.stdin.fileno(), view)
                view = view[count:]
            packets = []
            internal_timestamp = None
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VideoEncoderError("编码器 RTP 输出超时")
                self._socket.settimeout(remaining)
                raw = self._socket.recv(self._internal_datagram + 1)
                if len(raw) < 13 or len(raw) > self._internal_datagram or raw[0] != 0x80 or raw[1] & 0x7f != 96:
                    raise VideoEncoderError("编码器返回无效 RTP 报文")
                sequence, timestamp = struct.unpack_from("!HI", raw, 2)
                if self._sequence is not None and sequence != ((self._sequence + 1) & 0xffff):
                    raise VideoEncoderError("编码器本机 RTP 报文丢失或乱序")
                if internal_timestamp is not None and timestamp != internal_timestamp:
                    raise VideoEncoderError("一帧内的 RTP 时间戳不一致")
                self._sequence, internal_timestamp = sequence, timestamp
                packets.append(raw)
                if raw[1] & 0x80:
                    if self._packetizer is None:
                        ssrc = struct.unpack_from("!I", packets[0], 8)[0]
                        self._packetizer = H264RtpPacketizer(ssrc=ssrc, max_datagram=self.max_datagram)
                    output = self._packetizer.packetize(reassemble_h264(packets), model_step=model_step)
                    self._last_step = model_step
                    return output
        except (OSError, ValueError, VideoEncoderError) as exc:
            self._failed = True
            raise VideoEncoderError("持续编码失败：{}".format(exc)) from exc

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._process.stdin.close()
        try:
            self._process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            self._process.terminate()
            try:
                self._process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        self._socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
