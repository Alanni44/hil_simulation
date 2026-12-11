"""根据仿真步号选择视频帧；不访问物理设备。"""

from bisect import bisect_right
from dataclasses import dataclass

from .resources import VideoAsset


@dataclass(frozen=True)
class FrameDecision:
    frame_index: int
    due_step: int
    pts_us: int
    cycle: int
    dropped_before: int


class VideoScheduler:
    """按视频 PTS 和 1 ms 模型步号调度；默认只发计划步，允许显式放宽一步。"""

    def __init__(self, asset: VideoAsset, *, loop=False, frame_duration_us=None, max_late_steps=0):
        if not isinstance(asset, VideoAsset) or not asset.frames:
            raise ValueError("需要已检查的视频资源")
        if type(loop) is not bool:
            raise ValueError("循环设置必须是布尔值")
        if loop and (type(frame_duration_us) is not int or frame_duration_us <= 0):
            raise ValueError("循环播放必须指定最后一帧持续时间")
        if type(max_late_steps) is not int or max_late_steps not in (0, 1):
            raise ValueError("允许迟到步数只能为 0 或 1")
        self.asset = asset
        self.loop = loop
        self.max_late_steps = max_late_steps
        self._times = tuple(frame.pts_us for frame in asset.frames)
        self._duration_us = self._times[-1] + frame_duration_us if loop else None
        self.state = "READY"
        self.dropped_frames = 0
        self.last_dropped_range = None
        self._next = 0
        self._last_step = None
        self._trigger_step = None

    def start(self, trigger_step):
        if self.state != "READY":
            raise ValueError("只有就绪状态可以启动")
        if type(trigger_step) is not int or trigger_step < 0:
            raise ValueError("触发步号必须为非负整数")
        self._trigger_step = trigger_step
        self._last_step = trigger_step
        self.state = "RUNNING"

    def pause(self, model_step=None):
        if self.state != "RUNNING":
            raise ValueError("只有运行状态可以暂停")
        if model_step is not None:
            if type(model_step) is not int or model_step < self._last_step:
                raise ValueError("暂停步号不能回退")
            self._last_step = model_step
        self.state = "PAUSED"

    def resume(self, model_step):
        if self.state != "PAUSED":
            raise ValueError("只有暂停状态可以恢复")
        if type(model_step) is not int or model_step != self._last_step:
            self.state = "FAULT"
            raise ValueError("暂停期间模型步号发生变化，需要重新建立同步")
        self.state = "RUNNING"

    def stop(self):
        if self.state not in ("RUNNING", "PAUSED", "FAULT"):
            raise ValueError("当前状态不能停止")
        self.state = "STOPPED"

    @property
    def next_due_step(self):
        """返回下一帧的计划步号，不推进调度或估计模型时间。"""
        if self.state != "RUNNING":
            raise ValueError("只有运行状态具有下一帧计划步号")
        cycle, index = divmod(self._next, len(self._times))
        pts_us = self._times[index] + (cycle * self._duration_us if self.loop else 0)
        return self._trigger_step + (pts_us + 500) // 1000

    def advance(self, model_step):
        if self.state != "RUNNING":
            raise ValueError("只有运行状态可以调度")
        if type(model_step) is not int or model_step < self._last_step:
            self.state = "FAULT"
            raise ValueError("模型步号回退或无效，需要重新建立同步")
        self._last_step = model_step
        self.last_dropped_range = None
        # 到当前步为止，四舍五入后可到期的最大 PTS。
        max_pts = (model_step - self._trigger_step) * 1000 + 499
        count = len(self._times)
        if self.loop:
            cycle, offset = divmod(max_pts, self._duration_us)
            end = cycle * count + bisect_right(self._times, offset)
        else:
            end = bisect_right(self._times, max_pts)
        if end <= self._next:
            return None
        last = end - 1
        cycle, frame_index = divmod(last, count)
        pts_us = self._times[frame_index] + (cycle * self._duration_us if self.loop else 0)
        due_step = self._trigger_step + (pts_us + 500) // 1000
        accepted = model_step - due_step <= self.max_late_steps
        missed = end - self._next - accepted
        if missed:
            self.last_dropped_range = (self._frame_identity(self._next),
                                       self._frame_identity(self._next + missed - 1))
        self.dropped_frames += missed
        self._next = end
        if not self.loop and end == count:
            self.state = "STOPPED"
        if not accepted:
            return None
        return FrameDecision(frame_index, due_step, pts_us, cycle, missed)

    def _frame_identity(self, sequence):
        cycle, index = divmod(sequence, len(self._times))
        pts_us = self._times[index] + (cycle * self._duration_us if self.loop else 0)
        return {"frame_index": index, "cycle": cycle, "pts_us": pts_us,
                "due_step": self._trigger_step + (pts_us + 500) // 1000,
                "pixels_sha256": self.asset.frames[index].pixels_sha256}
