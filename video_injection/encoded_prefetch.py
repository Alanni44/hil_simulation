"""在模型触发前预取并编码帧；不负责物理发送。"""

from dataclasses import dataclass
import queue
import threading

from .continuous_encoder import ContinuousH264Encoder, VideoEncoderError
from .prefetch import VideoPrefetch
from .resources import VideoResourceError
from .scheduler import VideoScheduler


@dataclass(frozen=True)
class EncodedPlaybackFrame:
    decision: object
    frame: object
    packets: tuple
    first_vcl_packet: int


class EncodedVideoPlayback:
    """预编码独立帧，迟到帧可丢弃而不破坏后续帧的解码参考。"""

    def __init__(self, asset, *, loop=False, capacity=4, max_late_steps=0):
        duration = asset.frames[-1].duration_us if loop else None
        self.scheduler = VideoScheduler(asset, loop=loop, frame_duration_us=duration, max_late_steps=max_late_steps)
        self._decoder = VideoPrefetch(asset, loop=loop, capacity=capacity)
        try:
            self._encoder = ContinuousH264Encoder(intra_only=True)
        except Exception:
            self._decoder.close()
            raise
        self.asset, self.loop = asset, loop
        self._queue = queue.Queue(maxsize=capacity)
        self._stop = threading.Event()
        self._done = threading.Event()
        self._error = None
        self._held = None
        self.unavailable_frames = 0
        self.last_decision = None
        self._thread = threading.Thread(target=self._run, name="video-encoded-prefetch", daemon=True)
        self._thread.start()

    def _run(self):
        cycle = 0
        serial = 0
        try:
            while not self._stop.is_set():
                for index in range(len(self.asset.frames)):
                    frame = None
                    while frame is None and not self._stop.is_set():
                        frame = self._decoder.take(index, cycle=cycle, timeout=0.1)
                    if self._stop.is_set():
                        return
                    packets = tuple(bytearray(packet) for packet in self._encoder.encode(frame, model_step=serial))
                    first_vcl = next((position for position, packet in enumerate(packets)
                                      if 1 <= ((packet[13] if packet[12] & 31 == 28 else packet[12]) & 31) <= 5), None)
                    if first_vcl is None:
                        raise ValueError("编码结果没有图像 RTP 负载")
                    serial += 1
                    while not self._stop.is_set():
                        try:
                            self._queue.put((cycle, frame, packets, first_vcl), timeout=0.1)
                            break
                        except queue.Full:
                            continue
                if not self.loop:
                    return
                cycle += 1
        except (OSError, ValueError, VideoResourceError, VideoEncoderError) as exc:
            if not self._stop.is_set():
                self._error = VideoResourceError("视频预编码失败：{}".format(exc))
        finally:
            self._done.set()

    def _take(self, cycle, index, timeout):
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
            key = (entry[0], entry[1].frame_index)
            if key == (cycle, index):
                return entry
            if key > (cycle, index):
                self._held = entry
                return None

    def prepare(self, *, timeout=0):
        if self.scheduler.state != "READY":
            raise ValueError("播放开始后不能重新准备首帧")
        if self._held is not None:
            return self._held[0] == 0 and self._held[1].frame_index == 0
        entry = self._take(0, 0, timeout)
        if entry is None:
            return False
        self._held = entry
        return True

    def start(self, trigger_step):
        self.scheduler.start(trigger_step)

    def pause(self, model_step=None):
        self.scheduler.pause(model_step)

    def resume(self, model_step):
        self.scheduler.resume(model_step)

    def advance(self, model_step, *, wait_timeout=0):
        decision = self.scheduler.advance(model_step)
        self.last_decision = decision
        if decision is None:
            return None
        try:
            entry = self._take(decision.cycle, decision.frame_index, wait_timeout)
        except VideoResourceError:
            self.scheduler.state = "FAULT"
            raise
        if entry is None:
            self.unavailable_frames += 1
            return None
        return EncodedPlaybackFrame(decision, entry[1], entry[2], entry[3])

    def close(self):
        self._stop.set()
        self._thread.join(timeout=6)
        self._decoder.close()
        self._encoder.close()
        if self._thread.is_alive():
            raise VideoResourceError("视频预编码线程未能停止")
        self._held = None
        while not self._queue.empty():
            self._queue.get_nowait()
        if self.scheduler.state in ("RUNNING", "PAUSED", "FAULT"):
            self.scheduler.stop()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
