"""按图像时间读取 Gazebo 相机采样诊断插件的实体状态。"""

import json
import os
import select
import subprocess
import time

from .gazebo_camera import LAUNCHER
from .gazebo_sampled_schema import normalize_sample


class GazeboSampledStateReader:
    """按图像时间匹配分离状态话题；带可靠 source_epoch 时支持跨重置清理缓存恢复，无代次时回退停止。"""

    def __init__(self, topic, entity):
        self.entity = entity
        self.process = subprocess.Popen(["bash", str(LAUNCHER), "read-sampled-state", topic], stdout=subprocess.PIPE)
        self.buffer = bytearray()
        self.pending = None
        self.last_stamp = None
        self.last_epoch = None
        self.last_matched_epoch = None
        self.min_epoch = 0
        self.match_stats = {"matched": 0, "timeout": 0, "state_ahead": 0, "history_missing": 0,
                            "epoch_resets": 0, "stale_epoch_dropped": 0,
                            "last_frame_ns": None, "last_state_ns": None}

    def on_frame_time_regression(self):
        """图像时间回退时，仅在状态流具备可靠 source_epoch 时清理旧缓存并要求新代次。"""
        base_epoch = self.last_matched_epoch if self.last_matched_epoch is not None else self.last_epoch
        if base_epoch is None:
            return False
        self.min_epoch = max(self.min_epoch, base_epoch + 1)
        if self.pending is not None:
            pending_epoch = self.pending[1].get("source_epoch")
            if pending_epoch is None or pending_epoch < self.min_epoch:
                self.pending = None
                self.match_stats["stale_epoch_dropped"] += 1
        return True

    def wait_ready(self, timeout=1):
        if self.pending is None:
            self.pending = self._read(time.monotonic() + timeout)
        return self.pending is not None

    def _read(self, deadline):
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                return None
            data = os.read(self.process.stdout.fileno(), 4096)
            if not data:
                raise RuntimeError("Gazebo 相机状态读取进程已退出")
            self.buffer.extend(data)
            if len(self.buffer) > 65536:
                raise ValueError("Gazebo 相机状态数据超过缓冲上限")
        line, _, rest = self.buffer.partition(b"\n")
        self.buffer = bytearray(rest)
        sample = json.loads(line)
        sec, nsec = sample["image_sec"], sample["image_nsec"]
        if type(sec) is not int or sec < 0 or type(nsec) is not int or not 0 <= nsec < 1_000_000_000:
            raise ValueError("Gazebo 相机状态时间无效")
        stamp = sec * 1_000_000_000 + nsec
        sample_epoch = sample.get("source_epoch")
        if sample_epoch is not None and (type(sample_epoch) is not int or sample_epoch < 0):
            raise ValueError("Gazebo 相机状态代次无效")
        if self.last_epoch is not None and sample_epoch is None:
            raise RuntimeError("相机状态代次丢失，须重新启动关联")
        if self.last_epoch is not None and sample_epoch < self.last_epoch:
            raise RuntimeError("相机状态代次回退，须重新启动关联")
        epoch_advanced = self.last_epoch is not None and sample_epoch > self.last_epoch
        if epoch_advanced:
            self.match_stats["epoch_resets"] += 1
        elif self.last_stamp is not None and stamp < self.last_stamp:
            raise RuntimeError("相机状态时间回退，须重新启动关联")
        if sample_epoch is not None:
            self.last_epoch = sample_epoch
        self.last_stamp = stamp
        return stamp, sample

    def match(self, stamp, timeout=0.5):
        deadline = time.monotonic() + timeout
        self.match_stats["last_frame_ns"] = stamp
        while True:
            item = self.pending
            self.pending = None
            if item is None:
                item = self._read(deadline)
            if item is None:
                self.match_stats["timeout"] += 1
                return None
            sample_time, sample = item
            sample_epoch = sample.get("source_epoch")
            if sample_epoch is not None and sample_epoch < self.min_epoch:
                self.match_stats["stale_epoch_dropped"] += 1
                continue
            self.match_stats["last_state_ns"] = sample_time
            if sample_time < stamp:
                continue
            if sample_time > stamp:
                self.pending = item
                self.match_stats["state_ahead"] += 1
                return None
            result = normalize_sample(sample, stamp, self.entity)
            if result is None:
                self.match_stats["history_missing"] += 1
                return None
            if sample_epoch is not None:
                self.last_matched_epoch = sample_epoch
                self.min_epoch = max(self.min_epoch, sample_epoch)
            self.match_stats["matched"] += 1
            return result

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
