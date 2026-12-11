"""读取 Gazebo 实体世界位姿；不是 C 飞行模型状态或同步保证。"""

import json
import math
import os
from pathlib import Path
import select
import subprocess
import time


LAUNCHER = Path(__file__).resolve().parents[1] / "scripts/gazebo_video_scene.sh"


class GazeboPoseReader:
    """原生 PosesStamped 流；使用时间回退推断本读取器的源代次。"""

    def __init__(self, topic, entity):
        if not topic or not entity:
            raise ValueError("Gazebo 位姿话题和实体不能为空")
        self.topic, self.entity = topic, entity
        self.process = subprocess.Popen(["bash", str(LAUNCHER), "read-pose", topic, entity], stdout=subprocess.PIPE)
        self.buffer = bytearray()
        self.last_time_ns = None
        self.epoch = 0

    def read(self, timeout=10):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                raise TimeoutError("等待 Gazebo 位姿超时")
            data = os.read(self.process.stdout.fileno(), 4096)
            if not data:
                raise RuntimeError("Gazebo 位姿读取进程已退出")
            self.buffer.extend(data)
            if len(self.buffer) > 65536:
                raise ValueError("Gazebo 位姿数据超过缓冲上限")
        raw, _, rest = self.buffer.partition(b"\n")
        self.buffer = bytearray(rest)
        data = json.loads(raw)
        sec, nsec = data["sec"], data["nsec"]
        position, orientation = data["position"], data["orientation_wxyz"]
        if type(position) is not list or len(position) != 3 or type(orientation) is not list or len(orientation) != 4:
            raise ValueError("Gazebo 位姿分量无效")
        values = position + orientation
        if (type(sec) is not int or sec < 0 or type(nsec) is not int or not 0 <= nsec < 1_000_000_000
                or len(values) != 7 or any(type(value) not in (int, float) or not math.isfinite(value) for value in values)):
            raise ValueError("Gazebo 位姿时间或数值无效")
        timestamp = sec * 1_000_000_000 + nsec
        if self.last_time_ns is not None and timestamp < self.last_time_ns:
            self.epoch += 1
        self.last_time_ns = timestamp
        return {"source": "GAZEBO_POSES_STAMPED", "topic": self.topic, "entity": self.entity,
                "frame": "GAZEBO_WORLD", "epoch": self.epoch, "sim_time_ns": timestamp,
                "state": values, "synchronization_qualified": False}

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
