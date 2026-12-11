"""独立视频注入 RS422 同步帧草案；尚未与实体接口冻结。"""

from dataclasses import dataclass
import math
import os
import select
import struct
import termios
import time
import tty
import zlib


MAGIC = b"VIS1"
VERSION = 1
FRAME_LENGTH = 32
STATE_FRAME_LENGTH = 136
_BODY = struct.Struct(">4sBBHIQQ")
_FLIGHT = struct.Struct(">13d")
_CRC = struct.Struct(">I")
_STATE_TO_WIRE = {"RUNNING": 1, "PAUSED": 2}
_WIRE_TO_STATE = {value: key for key, value in _STATE_TO_WIRE.items()}
_BAUD_RATES = {rate: getattr(termios, "B" + str(rate))
               for rate in (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)
               if hasattr(termios, "B" + str(rate))}


@dataclass(frozen=True)
class SyncFrame:
    epoch: int
    model_step: int
    sim_time_ns: int
    state: str
    flight_state: tuple | None = None


@dataclass(frozen=True)
class SyncObservation:
    frame: SyncFrame
    received_monotonic_ns: int

    @property
    def synchronization_qualified(self):
        # 普通串口读取完成时刻不提供跨设备时钟误差的测量。
        return False


def wire_budget(baud, period_us=None, *, frame_bytes=FRAME_LENGTH):
    """计算草案帧按 8N1 串行发送的理想下限。"""
    if type(baud) is not int or baud <= 0:
        raise ValueError("波特率必须为正整数")
    if period_us is not None and (type(period_us) is not int or period_us <= 0):
        raise ValueError("同步帧发送周期必须为正整数微秒")
    if frame_bytes not in (FRAME_LENGTH, STATE_FRAME_LENGTH):
        raise ValueError("未知草案帧长度")
    bits = frame_bytes * 10
    wire_ns = (bits * 1_000_000_000 + baud - 1) // baud
    capacity = ("NOT_EVALUATED" if period_us is None else
                "INSUFFICIENT" if wire_ns > period_us * 1000 else "NECESSARY_CONDITION_MET")
    return {"frame_bytes": frame_bytes, "bits_per_byte": 10, "baud": baud,
            "ideal_serialization_ns": wire_ns, "declared_period_us": period_us,
            "ideal_capacity": capacity, "hardware_sync": "NOT_VERIFIED"}


def encode_frame(frame):
    """编码草案帧；模型步长为 1 ms，复位时由发送方更换 epoch。"""
    if (type(frame.epoch) is not int or not 0 <= frame.epoch <= 0xffffffff
            or type(frame.model_step) is not int or not 0 <= frame.model_step <= 0xffffffffffffffff
            or type(frame.sim_time_ns) is not int or not 0 <= frame.sim_time_ns <= 0xffffffffffffffff
            or frame.sim_time_ns != frame.model_step * 1_000_000 or frame.state not in _STATE_TO_WIRE):
        raise ValueError("同步帧字段或模型时间无效")
    values = frame.flight_state
    if values is not None and (len(values) != 13 or not all(math.isfinite(value) for value in values)):
        raise ValueError("飞行状态须包含 13 个有限数值")
    length = FRAME_LENGTH if values is None else STATE_FRAME_LENGTH
    body = _BODY.pack(MAGIC if values is None else b"VIS2", VERSION if values is None else 2,
                      _STATE_TO_WIRE[frame.state], length, frame.epoch, frame.model_step, frame.sim_time_ns)
    if values is not None:
        body += _FLIGHT.pack(*values)
    return body + _CRC.pack(zlib.crc32(body))


def decode_frame(data):
    """校验一帧草案数据；返回内容不表示同步精度合格。"""
    if len(data) not in (FRAME_LENGTH, STATE_FRAME_LENGTH):
        raise ValueError("同步帧长度无效")
    body = data[:-4]
    magic, version, state, length, epoch, step, sim_time = _BODY.unpack(body[:_BODY.size])
    if ((magic, version, length) not in ((MAGIC, VERSION, FRAME_LENGTH), (b"VIS2", 2, STATE_FRAME_LENGTH))
            or len(data) != length or state not in _WIRE_TO_STATE
            or _CRC.unpack(data[-4:])[0] != zlib.crc32(body) or sim_time != step * 1_000_000):
        raise ValueError("同步帧格式、校验或模型时间无效")
    values = None if length == FRAME_LENGTH else _FLIGHT.unpack(body[_BODY.size:])
    if values is not None and not all(math.isfinite(value) for value in values):
        raise ValueError("同步帧飞行状态无效")
    return SyncFrame(epoch, step, sim_time, _WIRE_TO_STATE[state], values)


class SyncFrameStream:
    """从分段字节流提取帧；错误候选帧后重新查找帧头。"""

    def __init__(self):
        self._buffer = bytearray()
        self.invalid_frames = 0

    def feed(self, data):
        self._buffer.extend(data)
        frames = []
        while True:
            starts = [i for i in (self._buffer.find(MAGIC), self._buffer.find(b"VIS2")) if i >= 0]
            start = min(starts) if starts else -1
            if start < 0:
                self._buffer = self._buffer[-(len(MAGIC) - 1):]
                break
            if start:
                del self._buffer[:start]
            length = FRAME_LENGTH if self._buffer[:4] == MAGIC else STATE_FRAME_LENGTH
            if len(self._buffer) < length:
                break
            try:
                frames.append(decode_frame(bytes(self._buffer[:length])))
            except ValueError:
                self.invalid_frames += 1
                del self._buffer[0]
            else:
                del self._buffer[:length]
        return frames


class SyncFdReader:
    """读取调用方已配置好的串口文件描述符，不修改设备参数或取得所有权。"""

    def __init__(self, fd):
        self.fd = fd
        self.parser = SyncFrameStream()

    def read(self, timeout):
        if not select.select([self.fd], [], [], timeout)[0]:
            return []
        data = os.read(self.fd, 4096)
        if not data:
            raise EOFError("同步链路已关闭")
        received_ns = time.monotonic_ns()
        return [SyncObservation(frame, received_ns) for frame in self.parser.feed(data)]


class SerialDraftPort:
    """显式打开草案串口，临时设置 8N1 并在关闭时恢复原设置。"""

    def __init__(self, path, *, baud, direction="input"):
        if type(baud) is not int or baud not in _BAUD_RATES:
            raise ValueError("不支持的串口波特率")
        if direction not in ("input", "output"):
            raise ValueError("串口方向必须为 input 或 output")
        self.fd = os.open(path, (os.O_RDONLY if direction == "input" else os.O_WRONLY) | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            self._original = termios.tcgetattr(self.fd)
            mode = termios.tcgetattr(self.fd)
            tty.cfmakeraw(mode)
            mode[2] &= ~(termios.CSIZE | termios.PARENB | termios.CSTOPB | termios.CRTSCTS)
            mode[2] |= termios.CS8 | termios.CLOCAL | termios.CREAD
            mode[4] = mode[5] = _BAUD_RATES[baud]
            termios.tcsetattr(self.fd, termios.TCSANOW, mode)
            self.reader = SyncFdReader(self.fd) if direction == "input" else None
        except Exception:
            os.close(self.fd)
            raise

    def write_frame(self, data, *, timeout):
        """将已编码帧写入串口驱动；返回不代表物理线路已发完。"""
        remaining = memoryview(data)
        deadline = time.monotonic() + timeout
        while remaining:
            wait = deadline - time.monotonic()
            if wait <= 0 or not select.select([], [self.fd], [], wait)[1]:
                raise TimeoutError("同步帧串口写入超时")
            remaining = remaining[os.write(self.fd, remaining):]

    def close(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, self._original)
            finally:
                os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class DualSyncMonitor:
    """比较两路最近观察；只统计新鲜度与差异，不作同步认证或链路切换。"""

    def __init__(self, *, max_age_ns):
        if type(max_age_ns) is not int or max_age_ns <= 0:
            raise ValueError("观察超时须为正整数纳秒")
        self.max_age_ns = max_age_ns
        self._latest = {"primary": None, "secondary": None}

    def update(self, channel, observation):
        if channel not in self._latest or not isinstance(observation, SyncObservation):
            raise ValueError("需要有效链路名称和同步观察")
        previous = self._latest[channel]
        self._latest[channel] = observation
        if previous is None:
            return None
        if observation.frame.epoch != previous.frame.epoch:
            return "EPOCH_CHANGED"
        if observation.frame.model_step < previous.frame.model_step:
            return "STEP_REGRESSION"
        return None

    def latest(self, channel):
        return self._latest[channel]

    def forget(self, channel):
        self._latest[channel] = None

    def snapshot(self, now_ns):
        links = {}
        for channel, observation in self._latest.items():
            if observation is None:
                links[channel] = {"status": "NO_DATA", "age_ns": None, "frame": None}
            else:
                age = now_ns - observation.received_monotonic_ns
                links[channel] = {"status": "FRESH" if age <= self.max_age_ns else "STALE",
                                  "age_ns": age, "frame": observation.frame}
        primary, secondary = links["primary"], links["secondary"]
        comparison = None
        if primary["status"] == secondary["status"] == "FRESH":
            first, second = primary["frame"], secondary["frame"]
            same_epoch = first.epoch == second.epoch
            comparison = {"same_epoch": same_epoch, "same_state": first.state == second.state,
                          "step_difference": first.model_step - second.model_step if same_epoch else None}
        return {"links": links, "comparison": comparison, "synchronization_qualified": False}
