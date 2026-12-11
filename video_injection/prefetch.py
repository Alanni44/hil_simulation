"""以单个解码进程持续读取视频，并限制已解码帧的缓存量。"""

import hashlib
from pathlib import Path
import queue
import subprocess
import threading

from .decode import DecodedFrame, verify_asset
from .resources import VideoResourceError


FRAME_SIZE = 1280 * 720 * 3 // 2


class VideoPrefetch:
    """单消费者帧缓存；不发送视频或提供实时性、时钟同步保证。"""

    def __init__(self, asset, *, capacity=4, loop=False, ffmpeg=Path("/usr/bin/ffmpeg")):
        if type(capacity) is not int or not 1 <= capacity <= 32:
            raise ValueError("缓存帧数须为 1 至 32")
        if type(loop) is not bool:
            raise ValueError("循环设置必须是布尔值")
        verify_asset(asset)
        self.asset = asset
        self.loop = loop
        self._queue = queue.Queue(maxsize=capacity)
        self._stop = threading.Event()
        self._done = threading.Event()
        self._error = None
        self._held = None
        self._last_requested = (-1, -1)
        self._closed = False
        self._process_lock = threading.Lock()
        self._ffmpeg = ffmpeg
        self._process = None
        self._start_process()
        self._thread = threading.Thread(target=self._decode, name="video-prefetch", daemon=True)
        self._thread.start()

    def _start_process(self):
        with self._process_lock:
            if self._stop.is_set():
                return None
            try:
                self._process = subprocess.Popen(
                    (str(self._ffmpeg), "-v", "error", "-xerror", "-nostdin", "-i", str(self.asset.path),
                     "-map", "0:v:0", "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,"
                     "pad=1280:720:(ow-iw)/2:(oh-ih)/2,format=yuv420p", "-vsync", "0",
                     "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"),
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError as exc:
                raise VideoResourceError("无法启动视频解码程序") from exc
            return self._process

    def _decode(self):
        try:
            cycle = 0
            process = self._process
            while not self._stop.is_set():
                for metadata in self.asset.frames:
                    chunks = []
                    remaining = FRAME_SIZE
                    while remaining and not self._stop.is_set():
                        chunk = process.stdout.read(remaining)
                        if not chunk:
                            raise VideoResourceError("视频解码提前结束或帧数据不完整")
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    if self._stop.is_set():
                        return
                    pixels = b"".join(chunks)
                    digest = hashlib.sha256(pixels).hexdigest()
                    if metadata.pixels_sha256 is not None and digest != metadata.pixels_sha256:
                        raise VideoResourceError("解码帧哈希与登记索引不一致")
                    frame = DecodedFrame(self.asset.sha256, metadata.index, metadata.pts_us,
                                         1280, 720, "yuv420p", digest, pixels)
                    while not self._stop.is_set():
                        try:
                            self._queue.put((cycle, frame), timeout=0.1)
                            break
                        except queue.Full:
                            continue
                if self._stop.is_set():
                    return
                if process.stdout.read(1):
                    raise VideoResourceError("视频解码帧数超过已检查索引")
                if process.wait() != 0 and not self._stop.is_set():
                    raise VideoResourceError("视频解码程序执行失败")
                process.stdout.close()
                if not self.loop:
                    return
                cycle += 1
                process = self._start_process()
                if process is None:
                    return
        except (OSError, VideoResourceError) as exc:
            if not self._stop.is_set():
                self._error = VideoResourceError(str(exc))
                if self._process.poll() is None:
                    self._process.terminate()
        finally:
            self._done.set()

    @property
    def buffered_frames(self):
        return self._queue.qsize() + (self._held is not None)

    def prepare(self, *, timeout=0):
        """等待首帧并保留在缓存中，供第一次调度读取。"""
        if self._last_requested not in ((-1, -1), (0, 0)):
            raise ValueError("播放开始后不能重新准备首帧")
        if self._held is not None:
            return self._held[0] == 0 and self._held[1].frame_index == 0
        frame = self.take(0, timeout=timeout)
        if frame is None:
            return False
        self._held = (0, frame)
        return True

    def take(self, frame_index, *, cycle=0, timeout=0):
        """取指定帧，丢弃较旧帧；未预取到时返回 None，绝不返回其他帧。"""
        if self._closed:
            raise VideoResourceError("视频预取已关闭")
        if type(frame_index) is not int or not 0 <= frame_index < len(self.asset.frames):
            raise ValueError("帧号超出索引范围")
        if type(cycle) is not int or cycle < 0 or (not self.loop and cycle != 0):
            raise ValueError("视频循环序号无效")
        if (cycle, frame_index) < self._last_requested:
            raise ValueError("预取只支持按展示顺序读取")
        if not isinstance(timeout, (int, float)) or timeout < 0:
            raise ValueError("等待时间必须非负")
        self._last_requested = (cycle, frame_index)
        while True:
            entry = self._held
            if entry is None:
                try:
                    entry = self._queue.get(timeout=timeout)
                except queue.Empty:
                    if self._done.is_set() and self._error is not None:
                        raise self._error
                    return None
            self._held = None
            frame_cycle, frame = entry
            if (frame_cycle, frame.frame_index) == (cycle, frame_index):
                return frame
            if (frame_cycle, frame.frame_index) > (cycle, frame_index):
                self._held = entry
                return None

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        with self._process_lock:
            process = self._process
            if process.poll() is None:
                process.terminate()
        try:
            process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        self._thread.join(timeout=3)
        process.stdout.close()
        if self._thread.is_alive():
            raise VideoResourceError("视频预取线程未能停止")
        self._held = None
        while not self._queue.empty():
            self._queue.get_nowait()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
