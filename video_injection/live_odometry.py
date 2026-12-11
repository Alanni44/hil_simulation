"""实时源里程计观察缓存；只做时间匹配，不变换坐标或认证同步。"""

from collections import deque
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class OdometryObservation:
    epoch: int
    sim_time_ns: int
    source_topic: str
    pose_frame: str
    twist_frame: str
    position: tuple
    orientation_xyzw: tuple
    linear_velocity: tuple
    angular_velocity: tuple

    def __post_init__(self):
        if (type(self.epoch) is not int or self.epoch < 0 or type(self.sim_time_ns) is not int or self.sim_time_ns < 0
                or any(type(value) is not str or not value for value in
                       (self.source_topic, self.pose_frame, self.twist_frame))):
            raise ValueError("里程计代次、时间和坐标系必须明确")
        for values, size in ((self.position, 3), (self.orientation_xyzw, 4),
                             (self.linear_velocity, 3), (self.angular_velocity, 3)):
            if type(values) is not tuple or len(values) != size or any(
                    type(value) not in (int, float) or not math.isfinite(value) for value in values):
                raise ValueError("里程计位姿或速度无效")


class OdometryCache:
    """保留最近 128 条观察；只选同代次、不晚于图像的最近状态。"""

    def __init__(self, *, max_age_ns=0):
        if type(max_age_ns) is not int or not 0 <= max_age_ns <= 1_000_000_000:
            raise ValueError("里程计最大帧龄须在 0 到 1 秒之间")
        self.max_age_ns = max_age_ns
        self._items = deque(maxlen=128)

    def add(self, observation):
        self._items.append(observation)

    def match(self, epoch, frame_time_ns):
        candidates = (item for item in self._items if item.epoch == epoch and item.sim_time_ns <= frame_time_ns)
        observation = max(candidates, key=lambda item: item.sim_time_ns, default=None)
        if observation is None or frame_time_ns - observation.sim_time_ns > self.max_age_ns:
            return None
        age = frame_time_ns - observation.sim_time_ns
        return {"source": "ROS_ODOMETRY", "source_topic": observation.source_topic,
                "epoch": observation.epoch, "sim_time_ns": observation.sim_time_ns, "age_ns": age,
                "match": "EXACT" if age == 0 else "PREVIOUS_WITHIN_LIMIT",
                "pose_frame": observation.pose_frame, "twist_frame": observation.twist_frame,
                "position": observation.position, "orientation_xyzw": observation.orientation_xyzw,
                "linear_velocity": observation.linear_velocity, "angular_velocity": observation.angular_velocity,
                "synchronization_qualified": False}
