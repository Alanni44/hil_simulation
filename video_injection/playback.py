"""将模型步号调度与独立视频解码缓存连接。"""

from dataclasses import dataclass
from pathlib import Path

from .prefetch import VideoPrefetch
from .resources import VideoResourceError
from .scheduler import FrameDecision, VideoScheduler


@dataclass(frozen=True)
class PlaybackFrame:
    decision: FrameDecision
    frame: object


class VideoPlayback:
    """视频播放的软件路径，不提供同步、传输或目标端消费证明。"""

    def __init__(self, asset, *, capacity=4, loop=False, ffmpeg=Path("/usr/bin/ffmpeg")):
        duration = asset.frames[-1].duration_us if loop else None
        self.scheduler = VideoScheduler(asset, loop=loop, frame_duration_us=duration)
        self.prefetch = VideoPrefetch(asset, capacity=capacity, loop=loop, ffmpeg=ffmpeg)
        self.unavailable_frames = 0
        self.last_decision = None

    def prepare(self, *, timeout=0):
        if self.scheduler.state != "READY":
            raise ValueError("播放开始后不能重新准备首帧")
        return self.prefetch.prepare(timeout=timeout)

    def start(self, trigger_step):
        self.scheduler.start(trigger_step)

    def pause(self):
        self.scheduler.pause()

    def resume(self, model_step):
        self.scheduler.resume(model_step)

    def advance(self, model_step, *, wait_timeout=0):
        """按模型步号取就绪帧；默认不等待解码，超时帧被明确记录。"""
        decision = self.scheduler.advance(model_step)
        self.last_decision = decision
        if decision is None:
            return None
        try:
            frame = self.prefetch.take(decision.frame_index, cycle=decision.cycle, timeout=wait_timeout)
        except VideoResourceError:
            self.scheduler.state = "FAULT"
            raise
        if frame is None:
            self.unavailable_frames += 1
            return None
        return PlaybackFrame(decision, frame)

    def close(self):
        self.prefetch.close()
        if self.scheduler.state in ("RUNNING", "PAUSED", "FAULT"):
            self.scheduler.stop()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
