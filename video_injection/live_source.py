"""实时图像源的仿真时间选帧核心，不包含 Gazebo 驱动或网络发送。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class LiveFrame:
    epoch: int
    frame_index: int
    sim_time_ns: int
    pixels: bytes
    odometry: dict | None = None
    odometry_status: str = "NOT_CONFIGURED"
    model_observation: dict | None = None
    annotations: dict | None = None
    camera_geometry: dict | None = None
    gazebo_sampled_state: dict | None = None


@dataclass(frozen=True)
class LiveFrameDecision:
    frame: LiveFrame
    slot: int
    nominal_sim_time_ns: int
    observed_model_time_ns: int
    phase_offset_ns: int
    skipped_slots: int


class LiveFrameSelector:
    """单调用方按已观察仿真时间选帧；不估计未来时间或认证同步。"""

    def __init__(self, *, fps=30, max_age_ns=1_000_000, phase_tolerance_ns=1_000_000, selection_policy="STRICT_SLOT",
                 width=1280, height=720):
        if type(fps) is not int or not 1 <= fps <= 120:
            raise ValueError("目标帧率必须为 1 至 120 的整数")
        if type(max_age_ns) is not int or max_age_ns < 0 or type(phase_tolerance_ns) is not int or phase_tolerance_ns < 0:
            raise ValueError("帧时效和相位容差必须为非负整数纳秒")
        if selection_policy not in ("STRICT_SLOT", "WAIT_NEW"):
            raise ValueError("不支持的实时选帧策略")
        if any(type(value) is not int or not 2 <= value <= 8192 or value % 2 for value in (width, height)):
            raise ValueError("YUV420P 实时源宽高必须是 2–8192 的偶数")
        self.width, self.height = width, height
        self.fps, self.max_age_ns, self.phase_tolerance_ns = fps, max_age_ns, phase_tolerance_ns
        self.selection_policy = selection_policy
        self.state = "READY"
        self.epoch = None
        self.model_time_ns = None
        self._base_ns = None
        self._last_slot = -1
        self._last_frame_index = -1
        self._last_frame_time_ns = None
        self._last_sent_time_ns = None
        self.last_drop_reason = None
        self.dropped_frames = 0

    def _fault(self, reason):
        self.state = "FAULT"
        raise ValueError(reason)

    def observe_clock(self, *, epoch, sim_time_ns, state):
        """消费模型时钟；明确递增代次时重置选帧基准。"""
        if (type(epoch) is not int or epoch < 0 or type(sim_time_ns) is not int or sim_time_ns < 0
                or state not in ("RUNNING", "PAUSED", "STOPPED")):
            raise ValueError("模型代次、仿真时间或状态无效")
        if self.state in ("FAULT", "STOPPED"):
            raise ValueError("选择器已结束或故障")
        reset = self.epoch is not None and epoch > self.epoch
        if self.epoch is not None and epoch < self.epoch:
            self._fault("模型代次回退，须重新建立实时源")
        if not reset and self.model_time_ns is not None and sim_time_ns < self.model_time_ns:
            self._fault("模型仿真时间回退，须重新建立实时源")
        if not reset and self.state == "PAUSED" and sim_time_ns != self.model_time_ns:
            self._fault("暂停期间模型时间变化，须重新建立实时源")
        if reset:
            self._base_ns = None
            self._last_slot = -1
            self._last_frame_index = -1
            self._last_frame_time_ns = None
            self._last_sent_time_ns = None
            self.last_drop_reason = None
        self.epoch, self.model_time_ns = epoch, sim_time_ns
        self.state = state

    def _drop(self, reason):
        self.last_drop_reason = reason
        self.dropped_frames += 1
        return None

    def offer(self, frame):
        """返回匹配目标时隙的新帧；不缓存、不重复最后一帧。"""
        if (not isinstance(frame, LiveFrame) or type(frame.epoch) is not int or frame.epoch < 0
                or type(frame.frame_index) is not int or frame.frame_index < 0
                or type(frame.sim_time_ns) is not int or frame.sim_time_ns < 0
                or type(frame.pixels) is not bytes or len(frame.pixels) != self.width * self.height * 3 // 2):
            raise ValueError("需要带代次和仿真时间、符合会话尺寸的 YUV420P 帧")
        if self.state not in ("RUNNING", "PAUSED"):
            raise ValueError("模型时钟尚未就绪或选择器已结束")
        if frame.epoch != self.epoch:
            return self._drop("EPOCH_MISMATCH")
        if self.state == "PAUSED":
            return self._drop("PAUSED")
        if frame.frame_index <= self._last_frame_index:
            return self._drop("FRAME_INDEX_NOT_NEW")
        if self._last_frame_time_ns is not None and frame.sim_time_ns < self._last_frame_time_ns:
            self._fault("实时源帧时间回退，须重新建立实时源")
        self._last_frame_index, self._last_frame_time_ns = frame.frame_index, frame.sim_time_ns
        if frame.sim_time_ns > self.model_time_ns:
            return self._drop("FRAME_AHEAD_OF_CLOCK")
        if self.model_time_ns - frame.sim_time_ns > self.max_age_ns:
            return self._drop("FRAME_STALE")
        if self.selection_policy == "WAIT_NEW":
            if self._last_sent_time_ns is not None:
                elapsed = frame.sim_time_ns - self._last_sent_time_ns
                # 纳秒时间戳四舍五入，允许不足半纳秒的量化误差。
                periods = (elapsed * self.fps + self.fps // 2) // 1_000_000_000
                if periods < 1:
                    return self._drop("BEFORE_NEXT_SEND_INTERVAL")
                skipped = max(0, periods - 1)
            else:
                skipped = 0
            self._last_sent_time_ns = frame.sim_time_ns
            self._last_slot += skipped + 1
            self.last_drop_reason = None
            return LiveFrameDecision(frame, self._last_slot, frame.sim_time_ns, self.model_time_ns, 0, skipped)
        if self._base_ns is None:
            self._base_ns = frame.sim_time_ns
        delta = frame.sim_time_ns - self._base_ns
        slot = (delta * self.fps + 500_000_000) // 1_000_000_000
        nominal = self._base_ns + (slot * 1_000_000_000 + self.fps // 2) // self.fps
        if abs(frame.sim_time_ns - nominal) > self.phase_tolerance_ns:
            return self._drop("OUTSIDE_TARGET_SLOT")
        if self.model_time_ns - nominal > self.phase_tolerance_ns:
            return self._drop("MODEL_PAST_TARGET_SLOT")
        if slot <= self._last_slot:
            return self._drop("SLOT_ALREADY_SENT")
        skipped = slot - self._last_slot - 1
        self._last_slot = slot
        self.last_drop_reason = None
        return LiveFrameDecision(frame, slot, nominal, self.model_time_ns,
                                 frame.sim_time_ns - nominal, skipped)
