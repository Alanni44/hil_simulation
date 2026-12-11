"""Gazebo Classic 原生图像读取；时间戳只属于 Gazebo 仿真时间域。"""

import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import select
import struct
import subprocess
import time

from .live_annotations import MAX_ANNOTATION_BYTES, annotation_bytes
from .gazebo_sampled_schema import normalize_sample


LAUNCHER = Path(__file__).resolve().parents[1] / "scripts/gazebo_video_scene.sh"
HEADER = struct.Struct("!7I")
END_OF_STREAM = HEADER.pack(0, 0, 0, 0, 0, 0, 0)
PAUSED_HEARTBEAT = HEADER.pack(0, 0, 0, 0, 0, 0, 1)
MODEL_OBSERVATION = HEADER.pack(0, 0, 0, 0, 0, 0, 2)
FRAME_ANNOTATIONS = HEADER.pack(0, 0, 0, 0, 0, 0, 3)
CAMERA_GEOMETRY = HEADER.pack(0, 0, 0, 0, 0, 0, 4)
GAZEBO_SAMPLED_STATE = HEADER.pack(0, 0, 0, 0, 0, 0, 5)
GAZEBO_SAMPLED_EPOCH_SUPPORTED = True
GAZEBO_SAMPLED_MODEL_SUPPORTED = True
GAZEBO_SAMPLED_MODEL_INPUT_SUPPORTED = True
GAZEBO_SAMPLED_MODEL_INPUT_STEP_SUPPORTED = True
MAX_OBSERVATION_BYTES = 8192
WIDTH, HEIGHT = 1280, 720
PIXEL_FORMAT_RGB8 = 3
PIXEL_FORMAT_YUV420P = 100


def camera_geometry(width, height, stamp, *, output_width=WIDTH, output_height=HEIGHT):
    """记录像素变换；不包含相机标定参数。"""
    scale = min(output_width / width, output_height / height)
    scaled_width = max(1, round(width * scale))
    scaled_height = max(1, round(height * scale))
    return {"frame_gazebo_time_ns": stamp, "source_width": width, "source_height": height,
            "scaled_width": scaled_width, "scaled_height": scaled_height,
            "pad_left": (output_width - scaled_width) // 2, "pad_top": (output_height - scaled_height) // 2,
            "output_width": output_width, "output_height": output_height}


class FrameStreamPaused(Exception):
    """暂未取得帧或发送端观察到模型暂停；不证明仿真时钟状态。"""


class FrameInput:
    """从文件描述符读取带 Gazebo 仿真时间的原始帧。"""

    def __init__(self, fd, *, normalize_camera=False, paired_entity=None, width=WIDTH, height=HEIGHT):
        self.fd = fd
        self.target_width = width
        self.target_height = height
        self.model_observation = None
        self.annotations = None
        self.geometry = None
        self.sampled_state = None
        self.pixel_format = PIXEL_FORMAT_RGB8
        self.normalize_camera = normalize_camera
        self.paired_entity = paired_entity
        self._rgb_scaler = None

    def _read(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.fd], [], [], remaining)[0]:
                raise TimeoutError("等待 Gazebo 图像超时")
            chunk = os.read(self.fd, min(size - len(data), 256 * 1024))
            if not chunk:
                raise RuntimeError("Gazebo 图像流意外中断，未收到结束标记" if not data
                                   else "Gazebo 图像帧不完整")
            data.extend(chunk)
        return bytes(data)

    def frame(self, timeout=10):
        deadline = time.monotonic() + timeout
        self.model_observation = None
        self.annotations = None
        self.geometry = None
        self.sampled_state = None
        header = self._read(HEADER.size, deadline)
        if header == CAMERA_GEOMETRY:
            length = int.from_bytes(self._read(4, deadline), "big")
            if not 0 < length <= 1024:
                raise ValueError("相机几何信息长度无效")
            try:
                geometry = json.loads(self._read(length, deadline).decode("utf-8"))
                width, height, stamp = geometry["source_width"], geometry["source_height"], geometry["frame_gazebo_time_ns"]
                if (type(width) is not int or type(height) is not int or type(stamp) is not int
                        or not 1 <= width <= 8192 or not 1 <= height <= 8192 or stamp < 0
                        or geometry != camera_geometry(width, height, stamp)):
                    raise ValueError("相机几何信息无效")
            except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("相机几何信息无效") from exc
            self.geometry = geometry
            header = self._read(HEADER.size, deadline)
        if header == MODEL_OBSERVATION:
            length = int.from_bytes(self._read(4, deadline), "big")
            if not 0 < length <= MAX_OBSERVATION_BYTES:
                raise ValueError("模型观察数据长度无效")
            try:
                observation = json.loads(self._read(length, deadline).decode("utf-8"))
                receipt_bytes = observation["receipt_utf8"].encode("utf-8")
                receipt = json.loads(receipt_bytes)
                if (observation["association"] != "AFTER_FRAME_READ_NOT_SYNCHRONIZED"
                        or observation["synchronization_qualified"] is not False
                        or type(observation["frame_gazebo_time_ns"]) is not int
                        or hashlib.sha256(receipt_bytes).hexdigest() != observation["receipt_sha256"]
                        or receipt["accepted"] is not True or receipt["fields"]["lifecycle"] != "RUNNING"
                        or receipt["fields"]["sequence"] != observation["model_step"]
                        or receipt["fields"]["model_revision"] != observation["model_revision"]
                        or not (observation["frame_read_monotonic_ns"] <= observation["request_started_monotonic_ns"]
                                <= observation["response_received_monotonic_ns"])):
                    raise ValueError("模型观察内容不一致")
            except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("模型观察内容无效") from exc
            self.model_observation = observation
            header = self._read(HEADER.size, deadline)
        if header == GAZEBO_SAMPLED_STATE:
            length = int.from_bytes(self._read(4, deadline), "big")
            if not 0 < length <= 4096:
                raise ValueError("Gazebo 相机状态长度无效")
            try:
                state = json.loads(self._read(length, deadline).decode("utf-8"))
                required = {"source", "entity", "frame", "frame_sim_time_ns", "state_sim_time_ns", "state", "synchronization_qualified"}
                if (not required <= set(state) or set(state) - required - {"model", "source_epoch", "render_pose"}
                        or ("source_epoch" in state and (type(state["source_epoch"]) is not int or state["source_epoch"] < 0))
                        or state["source"] != "GAZEBO_WORLD_UPDATE_END_DIAGNOSTIC" or state["frame"] != "GAZEBO_WORLD"
                        or type(state["entity"]) is not str or not state["entity"]
                        or type(state["frame_sim_time_ns"]) is not int or state["frame_sim_time_ns"] < 0
                        or state["state_sim_time_ns"] != state["frame_sim_time_ns"]
                        or state["synchronization_qualified"] is not False or type(state["state"]) is not list
                        or len(state["state"]) != 13 or any(type(v) not in (int, float) or not math.isfinite(v) for v in state["state"])):
                    raise ValueError("Gazebo 相机状态无效")
                if "render_pose" in state:
                    rp = state["render_pose"]
                    if (type(rp) is not dict or set(rp) != {"position", "orientation_wxyz", "position_error_m", "angle_error_rad"}
                            or type(rp["position"]) is not list or len(rp["position"]) != 3
                            or any(type(v) not in (int, float) or not math.isfinite(v) for v in rp["position"])
                            or type(rp["orientation_wxyz"]) is not list or len(rp["orientation_wxyz"]) != 4
                            or any(type(v) not in (int, float) or not math.isfinite(v) for v in rp["orientation_wxyz"])
                            or type(rp["position_error_m"]) not in (int, float) or not math.isfinite(rp["position_error_m"]) or rp["position_error_m"] < 0
                            or type(rp["angle_error_rad"]) not in (int, float) or not math.isfinite(rp["angle_error_rad"]) or rp["angle_error_rad"] < 0):
                        raise ValueError("Gazebo 渲染位姿核验无效")
                if "model" in state:
                    model = state["model"]
                    model_fields = {"name", "schema", "step", "origin_ns", "state", "source"}
                    if (type(model) is not dict or not model_fields <= set(model)
                            or set(model) - model_fields - {"input_schema", "input_sequence", "input_applied_step"}
                            or (bool(set(model) & {"input_schema", "input_sequence", "input_applied_step"}) and
                                not {"input_schema", "input_sequence", "input_applied_step"} <= set(model))
                            or ("input_schema" in model and
                                (type(model["input_schema"]) is not str or not model["input_schema"]
                                 or type(model["input_sequence"]) is not int or model["input_sequence"] < 0
                                 or type(model["input_applied_step"]) is not int or model["input_applied_step"] < 0
                                 or model["input_applied_step"] > model["step"]
                                 or ((model["input_sequence"] == 0) != (model["input_applied_step"] == 0))))
                            or model["source"] != "GAZEBO_LOCKSTEP_ADAPTER_DIAGNOSTIC"
                            or type(model["name"]) is not str or not model["name"]
                            or type(model["schema"]) is not str or not model["schema"]
                            or type(model["step"]) is not int or model["step"] < 1
                            or type(model["origin_ns"]) is not int or model["origin_ns"] < 0
                            or model["origin_ns"] + model["step"] * 1_000_000 != state["frame_sim_time_ns"]
                            or type(model["state"]) is not list or not 1 <= len(model["state"]) <= 32
                            or any(type(v) not in (int, float) or not math.isfinite(v) for v in model["state"])):
                        raise ValueError("Gazebo 隔离模型状态无效")
            except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Gazebo 相机状态无效") from exc
            self.sampled_state = state
            header = self._read(HEADER.size, deadline)
        if header == FRAME_ANNOTATIONS:
            length = int.from_bytes(self._read(4, deadline), "big")
            if not 0 < length <= MAX_ANNOTATION_BYTES:
                raise ValueError("实时标注数据长度无效")
            try:
                annotation = json.loads(self._read(length, deadline).decode("utf-8"))
                if (type(annotation) is not dict or set(annotation) != {"source", "frame_gazebo_time_ns", "rgb_sha256", "items"}
                        or type(annotation["source"]) is not str or not annotation["source"].strip()
                        or type(annotation["frame_gazebo_time_ns"]) is not int
                        or type(annotation["rgb_sha256"]) is not str):
                    raise ValueError("实时标注帧标识无效")
                annotation_bytes(annotation["source"], annotation["frame_gazebo_time_ns"], annotation["rgb_sha256"], annotation["items"])
            except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("实时标注内容无效") from exc
            self.annotations = annotation
            header = self._read(HEADER.size, deadline)
        if header == END_OF_STREAM:
            if self.model_observation is not None or self.annotations is not None or self.geometry is not None or self.sampled_state is not None:
                raise ValueError("帧元数据后缺少图像帧")
            raise EOFError("Gazebo 图像流正常结束")
        if header == PAUSED_HEARTBEAT:
            if self.model_observation is not None or self.annotations is not None or self.geometry is not None or self.sampled_state is not None:
                raise ValueError("帧元数据后缺少图像帧")
            raise FrameStreamPaused()
        sec, nsec, width, height, step, pixel_format, length = HEADER.unpack(header)
        if pixel_format == PIXEL_FORMAT_RGB8:
            pixel_bytes = width * height * 3
            expected_step = width * 3
        elif pixel_format == PIXEL_FORMAT_YUV420P and width % 2 == 0 and height % 2 == 0 and self.paired_entity is None:
            pixel_bytes = width * height * 3 // 2
            expected_step = width
        else:
            raise ValueError("Gazebo 图像必须是紧密排列的 RGB8 或 YUV420P，宽高为 1–8192")
        expected_length = length == pixel_bytes if self.paired_entity is None else pixel_bytes + 4 < length <= pixel_bytes + 4100
        if (nsec >= 1_000_000_000 or not 1 <= width <= 8192 or not 1 <= height <= 8192
                or step != expected_step or not expected_length):
            raise ValueError("Gazebo 图像必须是紧密排列的 RGB8 或 YUV420P，宽高为 1–8192")
        if not self.normalize_camera and (width, height) != (self.target_width, self.target_height):
            raise ValueError("传输帧必须是 {}×{} 图像".format(self.target_width, self.target_height))
        if pixel_format == PIXEL_FORMAT_YUV420P and (width, height) != (self.target_width, self.target_height):
            raise ValueError("YUV420P 传输帧尺寸必须与目标尺寸一致")
        self.pixel_format = pixel_format
        stamp = sec * 1_000_000_000 + nsec
        if self.geometry is not None and self.geometry["frame_gazebo_time_ns"] != stamp:
            raise ValueError("相机几何信息与图像时间不一致")
        if self.model_observation is not None and self.model_observation["frame_gazebo_time_ns"] != stamp:
            raise ValueError("模型观察与图像标识不一致")
        if self.sampled_state is not None and self.sampled_state["frame_sim_time_ns"] != stamp:
            raise ValueError("Gazebo 相机状态与图像时间不一致")
        if self.paired_entity is not None:
            state_length = int.from_bytes(self._read(4, deadline), "big")
            if not 0 < state_length <= 4096 or length != pixel_bytes + 4 + state_length:
                raise ValueError("Gazebo 成对图像元数据长度无效")
            try:
                raw_sample = json.loads(self._read(state_length, deadline).decode("utf-8"))
                self.sampled_state = normalize_sample(raw_sample, stamp, self.paired_entity)
            except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Gazebo 成对图像元数据无效") from exc
            if self.sampled_state is None:
                raise ValueError("Gazebo 成对图像缺少同时间状态")
        pixels = self._read(pixel_bytes, deadline)
        if self.annotations is not None and (self.annotations["frame_gazebo_time_ns"] != stamp
                or self.annotations["rgb_sha256"] != hashlib.sha256(pixels).hexdigest()):
            raise ValueError("实时标注与原始帧时间或摘要不一致")
        if pixel_format == PIXEL_FORMAT_RGB8 and (width, height) != (self.target_width, self.target_height):
            if self._rgb_scaler is None or (self._rgb_scaler.width, self._rgb_scaler.height) != (width, height):
                if self._rgb_scaler is not None:
                    self._rgb_scaler.close()
                self._rgb_scaler = RgbToRgb(width, height, output_width=self.target_width, output_height=self.target_height)
            pixels = self._rgb_scaler.convert(pixels)
        if self.normalize_camera:
            self.geometry = camera_geometry(width, height, stamp, output_width=self.target_width, output_height=self.target_height)
        return stamp, pixels


class GazeboCamera(FrameInput):
    def __init__(self, topic, *, paired_entity=None, width=WIDTH, height=HEIGHT):
        read_fd, write_fd = os.pipe()
        try:
            self.process = subprocess.Popen(["bash", str(LAUNCHER), "camera", topic, str(write_fd)],
                                            pass_fds=(write_fd,), stdout=subprocess.DEVNULL)
        except Exception:
            os.close(read_fd)
            raise
        finally:
            os.close(write_fd)
        super().__init__(read_fd, normalize_camera=True, paired_entity=paired_entity, width=width, height=height)
        self._last_stamp = None
        self._last_progress = time.monotonic()

    def frame(self, timeout=10, *, idle_timeout=None):
        # 只在读取帧头之前检测空闲，避免超时后丢弃已读取的半帧。
        if idle_timeout is None:
            return super().frame(timeout=timeout)
        while True:
            if not select.select([self.fd], [], [], idle_timeout)[0]:
                self._last_progress = time.monotonic()
                raise FrameStreamPaused()
            stamp, pixels = super().frame(timeout=timeout)
            now = time.monotonic()
            identity = (stamp, None if self.sampled_state is None else self.sampled_state.get("source_epoch"))
            if identity != self._last_stamp:
                self._last_stamp, self._last_progress = identity, now
                return stamp, pixels
            if now - self._last_progress >= idle_timeout:
                self._last_progress = now
                raise FrameStreamPaused()

    def close(self):
        os.close(self.fd)
        if self._rgb_scaler is not None:
            self._rgb_scaler.close()
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class RgbToRgb:
    """等比例缩放至传输规格并补黑边，标注发生在缩放之后。"""

    def __init__(self, width, height, *, output_width=WIDTH, output_height=HEIGHT):
        self.width, self.height = width, height
        self.target_width, self.target_height = output_width, output_height
        geometry = camera_geometry(width, height, 0, output_width=output_width, output_height=output_height)
        self.output_width, self.output_height = geometry["scaled_width"], geometry["scaled_height"]
        self.offset_x, self.offset_y = geometry["pad_left"], geometry["pad_top"]
        self.lib = ctypes.CDLL("libswscale.so.4")
        byte_ptr = ctypes.POINTER(ctypes.c_uint8)
        self.lib.sws_getContext.restype = ctypes.c_void_p
        self.lib.sws_getContext.argtypes = [ctypes.c_int] * 7 + [ctypes.c_void_p] * 3
        self.lib.sws_scale.restype = ctypes.c_int
        self.lib.sws_scale.argtypes = [ctypes.c_void_p, ctypes.POINTER(byte_ptr), ctypes.POINTER(ctypes.c_int),
                                       ctypes.c_int, ctypes.c_int, ctypes.POINTER(byte_ptr), ctypes.POINTER(ctypes.c_int)]
        self.lib.sws_freeContext.argtypes = [ctypes.c_void_p]
        self.context = self.lib.sws_getContext(width, height, 2, self.output_width, self.output_height, 2, 2, None, None, None)
        if not self.context:
            raise RuntimeError("无法创建 RGB 缩放器")

    def convert(self, rgb):
        byte_ptr = ctypes.POINTER(ctypes.c_uint8)
        source = (ctypes.c_uint8 * len(rgb)).from_buffer_copy(rgb)
        output = (ctypes.c_uint8 * (self.target_width * self.target_height * 3))()
        source_planes = (byte_ptr * 4)(ctypes.cast(source, byte_ptr), None, None, None)
        offset = (self.offset_y * self.target_width + self.offset_x) * 3
        dest_planes = (byte_ptr * 4)(ctypes.cast(ctypes.byref(output, offset), byte_ptr), None, None, None)
        source_stride = (ctypes.c_int * 4)(self.width * 3, 0, 0, 0)
        dest_stride = (ctypes.c_int * 4)(self.target_width * 3, 0, 0, 0)
        if self.lib.sws_scale(self.context, source_planes, source_stride, 0, self.height,
                              dest_planes, dest_stride) != self.output_height:
            raise RuntimeError("RGB 缩放失败")
        return bytes(output)

    def close(self):
        self.lib.sws_freeContext(self.context)


class RgbToYuv420:
    """使用系统 libswscale 进行 RGB24 到 YUV420P 的转换。"""

    def __init__(self, width=WIDTH, height=HEIGHT):
        self.width, self.height = width, height
        self.lib = ctypes.CDLL("libswscale.so.4")
        byte_ptr = ctypes.POINTER(ctypes.c_uint8)
        self.lib.sws_getContext.restype = ctypes.c_void_p
        self.lib.sws_getContext.argtypes = [ctypes.c_int] * 7 + [ctypes.c_void_p] * 3
        self.lib.sws_scale.restype = ctypes.c_int
        self.lib.sws_scale.argtypes = [ctypes.c_void_p, ctypes.POINTER(byte_ptr), ctypes.POINTER(ctypes.c_int),
                                       ctypes.c_int, ctypes.c_int, ctypes.POINTER(byte_ptr),
                                       ctypes.POINTER(ctypes.c_int)]
        self.lib.sws_freeContext.argtypes = [ctypes.c_void_p]
        self.context = self.lib.sws_getContext(width, height, 2, width, height, 0, 2, None, None, None)
        if not self.context:
            raise RuntimeError("无法创建图像格式转换器")

    def convert(self, rgb):
        size = self.width * self.height
        source = (ctypes.c_uint8 * (size * 3)).from_buffer_copy(rgb)
        output = (ctypes.c_uint8 * (size * 3 // 2))()
        byte_ptr = ctypes.POINTER(ctypes.c_uint8)
        source_planes = (byte_ptr * 4)(ctypes.cast(source, byte_ptr), None, None, None)
        dest_planes = (byte_ptr * 4)(ctypes.cast(output, byte_ptr),
                                     ctypes.cast(ctypes.byref(output, size), byte_ptr),
                                     ctypes.cast(ctypes.byref(output, size + size // 4), byte_ptr), None)
        source_stride = (ctypes.c_int * 4)(self.width * 3, 0, 0, 0)
        dest_stride = (ctypes.c_int * 4)(self.width, self.width // 2, self.width // 2, 0)
        if self.lib.sws_scale(self.context, source_planes, source_stride, 0, self.height,
                              dest_planes, dest_stride) != self.height:
            raise RuntimeError("图像转换失败")
        return bytes(output)

    def close(self):
        self.lib.sws_freeContext(self.context)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
