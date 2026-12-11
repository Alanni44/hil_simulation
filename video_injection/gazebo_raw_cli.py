"""把 Gazebo 原生 RGB 帧写入标准输出，供受控传输通道使用。"""

import argparse
from contextlib import ExitStack, redirect_stdout
import hashlib
import importlib
import ipaddress
import json
import os
import socket
import subprocess
import sys
import time

from .gazebo_camera import (CAMERA_GEOMETRY, END_OF_STREAM, FRAME_ANNOTATIONS, GAZEBO_SAMPLED_STATE, LAUNCHER, MODEL_OBSERVATION, PAUSED_HEARTBEAT, PIXEL_FORMAT_RGB8, PIXEL_FORMAT_YUV420P, FrameStreamPaused, GazeboCamera,
                            HEADER, HEIGHT, MAX_OBSERVATION_BYTES, RgbToYuv420, WIDTH)
from .gazebo_sampled_state import GazeboSampledStateReader
from .live_annotations import annotation_bytes
from .model_clock import CcoreModelClock
from .gazebo_pose_cli import inspect_model


class ModelFrameGate:
    """用实际 C 核心状态门控新帧；不建立图像与模型时间的同步。"""

    def __init__(self, port, *, contract=None, require_contract_digest=False, expected_contract_sha256=None):
        if contract is None and require_contract_digest:
            raise ValueError("严格摘要检查需要模型契约")
        if contract is not None:
            profile, self.clock, initial, self.model_name, self.revision = inspect_model(
                port, contract, require_contract_digest=require_contract_digest)
            if expected_contract_sha256 is not None and profile.contract_sha256 != expected_contract_sha256:
                raise ValueError("视频门控契约与位姿桥启动契约摘要不一致")
            self.contract_binding = ("自报摘要匹配 " + profile.contract_sha256 if initial.model_contract_sha256
                                     else "模型未报告摘要，契约内容未验证 " + profile.contract_sha256)
        else:
            self.clock = CcoreModelClock(("127.0.0.1", port))
            self.model_name, self.revision = self.clock.configuration()
            initial = self.clock.read()
            self.contract_binding = "未指定契约"
        if initial.model_revision != self.revision:
            raise ValueError("模型配置版本发生变化")
        self.contract_sha256 = initial.model_contract_sha256
        self.paused_frames = 0
        self.last_observation = None

    def allow(self):
        sample = self.clock.read()
        if sample.model_revision != self.revision or sample.model_contract_sha256 != self.contract_sha256:
            raise RuntimeError("模型版本或构建契约发生变化")
        if sample.lifecycle == "PAUSED":
            self.paused_frames += 1
            return False
        if sample.lifecycle != "RUNNING":
            raise RuntimeError("模型未运行：" + sample.lifecycle)
        self.last_observation = sample
        return True


def write_all(fd, data):
    remaining = memoryview(data)
    while remaining:
        remaining = remaining[os.write(fd, remaining):]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topic", default="/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image")
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--model-port", type=int, help="可选：本机 C 核心只读状态端口，按运行状态门控新帧")
    parser.add_argument("--model-contract", help="可选：模型机契约 JSON，核验视频门控模型身份")
    parser.add_argument("--require-model-contract-digest", action="store_true", help="拒绝模型未报告契约摘要")
    parser.add_argument("--expected-model-contract-sha256", help="可选：位姿桥启动时的契约 SHA-256")
    parser.add_argument("--annotation-provider", help="可选可信标注函数，模块:函数；在本机逐帧执行")
    parser.add_argument("--camera-geometry", action="store_true", help="发送逐帧缩放信息；接收端必须支持该扩展")
    parser.add_argument("--sampled-state-topic", help="可选：Gazebo 相机状态诊断插件话题")
    parser.add_argument("--sampled-state-entity", help="插件对应的实体名称")
    parser.add_argument("--paired-state-topic", help="可选：同消息图像与状态的 Gazebo 诊断话题")
    parser.add_argument("--sampled-state-model", action="store_true", help="同时携带隔离仿真步模型状态")
    parser.add_argument("--output-tcp-host", help="可选：直接通过 TCP 发送原始帧流到注入机隔离网口 IPv4")
    parser.add_argument("--output-tcp-port", type=int, help="可选：注入机直连 TCP 端口")
    parser.add_argument("--width", type=int, default=WIDTH, help="目标输出宽度，默认 1280，可选 1920")
    parser.add_argument("--height", type=int, default=HEIGHT, help="目标输出高度，默认 720，可选 1080")
    parser.add_argument("--output-pixel-format", choices=("rgb24", "yuv420p"), default="rgb24",
                        help="原始帧传输像素格式，1080p 跨机建议 yuv420p 减半带宽")
    args = parser.parse_args()
    if not 0 < args.seconds <= 3600 or not 2 <= args.width <= 8192 or args.width % 2 or not 2 <= args.height <= 8192 or args.height % 2:
        parser.error("时长或目标宽高无效")
    tcp_out = (args.output_tcp_host is not None) or (args.output_tcp_port is not None)
    if tcp_out and (args.output_tcp_host is None or args.output_tcp_port is None or not 1 <= args.output_tcp_port <= 65535):
        parser.error("直连 TCP 输出须同时指定目标 IPv4 和有效端口")
    if args.output_tcp_host is not None and ipaddress.ip_address(args.output_tcp_host).version != 4:
        parser.error("直连 TCP 目标地址须为 IPv4")
    if ((args.model_contract and args.model_port is None) or
            ((args.require_model_contract_digest or args.expected_model_contract_sha256) and not args.model_contract)):
        parser.error("模型契约需要模型端口；严格摘要检查需要模型契约")
    if args.paired_state_topic and args.sampled_state_topic:
        parser.error("成对话题与分离状态话题不能同时使用")
    has_state = args.sampled_state_topic is not None or args.paired_state_topic is not None
    if has_state != (args.sampled_state_entity is not None):
        parser.error("相机状态话题与实体须同时提供")
    if args.sampled_state_model and not has_state:
        parser.error("模型状态需要相机状态话题")
    try:
        provider = None
        if args.annotation_provider:
            module, separator, name = args.annotation_provider.partition(":")
            if not separator or not module or not name:
                raise ValueError("标注函数须使用模块:函数格式")
            with redirect_stdout(sys.stderr):
                provider = getattr(importlib.import_module(module), name)
            if not callable(provider):
                raise ValueError("标注提供者不可调用")
        gate = (ModelFrameGate(args.model_port, contract=args.model_contract,
                               require_contract_digest=args.require_model_contract_digest,
                               expected_contract_sha256=args.expected_model_contract_sha256)
                if args.model_port is not None else None)
        if gate is not None:
            print("模型状态门控：{}，版本 {}，{}；不认证图像时间同步".format(
                gate.model_name, gate.revision, gate.contract_binding), file=sys.stderr)
        with ExitStack() as stack:
            if tcp_out:
                tcp_sock = stack.enter_context(socket.create_connection((args.output_tcp_host, args.output_tcp_port), timeout=15.0))
                tcp_sock.settimeout(None)
                tcp_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
                out_fd = tcp_sock.fileno()
            else:
                out_fd = sys.stdout.fileno()
            camera = stack.enter_context(GazeboCamera(args.paired_state_topic or args.topic,
                                                      paired_entity=args.sampled_state_entity if args.paired_state_topic else None,
                                                      width=args.width, height=args.height))
            yuv_converter = (stack.enter_context(RgbToYuv420(args.width, args.height))
                             if args.output_pixel_format == "yuv420p" else None)
            state_reader = (stack.enter_context(GazeboSampledStateReader(args.sampled_state_topic, args.sampled_state_entity))
                            if args.sampled_state_topic is not None else None)
            first_frame = None
            if has_state:
                prepare_deadline = time.monotonic() + 15
                while state_reader is not None and time.monotonic() < prepare_deadline and not state_reader.wait_ready(timeout=1):
                    write_all(out_fd, PAUSED_HEARTBEAT)
                if state_reader is not None and state_reader.pending is None:
                    try:
                        status = subprocess.run(["bash", str(LAUNCHER), "topic", "-i", args.sampled_state_topic],
                                                capture_output=True, text=True, timeout=5)
                        detail = status.stdout.strip()[-1000:] or status.stderr.strip()[-1000:]
                    except (OSError, subprocess.SubprocessError) as exc:
                        detail = str(exc)
                    raise RuntimeError("Gazebo 相机状态准备超时；读取进程状态 {}；话题 {}".format(
                        state_reader.process.poll(), detail))
                while time.monotonic() < prepare_deadline:
                    try:
                        first_frame = camera.frame(idle_timeout=1)
                        break
                    except FrameStreamPaused:
                        write_all(out_fd, PAUSED_HEARTBEAT)
                if first_frame is None:
                    try:
                        status = subprocess.run(["bash", str(LAUNCHER), "topic", "-i", args.paired_state_topic or args.topic],
                                                capture_output=True, text=True, timeout=5)
                        detail = status.stdout.strip()[-1000:] or status.stderr.strip()[-1000:]
                    except (OSError, subprocess.SubprocessError) as exc:
                        detail = str(exc)
                    raise RuntimeError("Gazebo 相机准备超时，15 秒内未收到首帧；读取进程状态 {}；话题 {}".format(
                        camera.process.poll(), detail))
            deadline = time.monotonic() + args.seconds
            count = 0
            unmatched = 0
            last_stamp = None
            last_source_epoch = None
            last_pause_notice = None
            while time.monotonic() < deadline:
                try:
                    if first_frame is None:
                        stamp, image = camera.frame(idle_timeout=1)
                    else:
                        stamp, image = first_frame
                        first_frame = None
                except FrameStreamPaused:
                    write_all(out_fd, PAUSED_HEARTBEAT)
                    continue
                frame_read_ns = time.monotonic_ns()
                source_epoch = (camera.sampled_state.get("source_epoch") if args.paired_state_topic and
                                camera.sampled_state is not None else None)
                if last_source_epoch is not None and source_epoch is not None and source_epoch < last_source_epoch:
                    unmatched += 1
                    continue
                epoch_changed = (source_epoch is not None and last_source_epoch is not None and source_epoch > last_source_epoch)
                if has_state and last_stamp is not None and stamp < last_stamp and not epoch_changed:
                    if state_reader is None or not state_reader.on_frame_time_regression():
                        raise RuntimeError("图像时间回退且无可靠的新代次，须重新启动相机状态关联")
                if source_epoch is not None:
                    last_source_epoch = source_epoch
                last_stamp = stamp
                if gate is not None and not gate.allow():
                    now = time.monotonic()
                    if last_pause_notice is None or now - last_pause_notice >= 1:
                        write_all(out_fd, PAUSED_HEARTBEAT)
                        last_pause_notice = now
                    continue
                last_pause_notice = None
                sampled_state = (camera.sampled_state if args.paired_state_topic else
                                 state_reader.match(stamp) if state_reader is not None else None)
                if has_state and sampled_state is None:
                    unmatched += 1
                    continue
                if sampled_state is not None:
                    model_failed = sampled_state.pop("model_failed", False)
                    if args.sampled_state_model and model_failed:
                        raise RuntimeError("Gazebo 隔离模型状态异常，模型关联已停止；请检查模型和 Gazebo 日志")
                    if args.sampled_state_model and "model" not in sampled_state:
                        unmatched += 1
                        continue
                    if not args.sampled_state_model:
                        sampled_state.pop("model", None)
                if args.camera_geometry:
                    raw = json.dumps(camera.geometry, separators=(",", ":"), allow_nan=False).encode("utf-8")
                    write_all(out_fd, CAMERA_GEOMETRY)
                    write_all(out_fd, len(raw).to_bytes(4, "big"))
                    write_all(out_fd, raw)
                if gate is not None:
                    sample = gate.last_observation
                    observation = {"association": "AFTER_FRAME_READ_NOT_SYNCHRONIZED",
                                   "frame_gazebo_time_ns": stamp, "frame_read_monotonic_ns": frame_read_ns,
                                   "request_started_monotonic_ns": sample.request_started_ns,
                                   "response_received_monotonic_ns": sample.response_received_ns,
                                   "model_name": gate.model_name, "model_step": sample.model_step,
                                   "model_revision": sample.model_revision, "receipt_sha256": hashlib.sha256(sample.receipt).hexdigest(),
                                   "receipt_utf8": sample.receipt.decode("utf-8"), "synchronization_qualified": False}
                    raw = json.dumps(observation, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
                    if len(raw) > MAX_OBSERVATION_BYTES:
                        raise ValueError("模型观察数据超过帧流长度上限")
                    write_all(out_fd, MODEL_OBSERVATION)
                    write_all(out_fd, len(raw).to_bytes(4, "big"))
                    write_all(out_fd, raw)
                if sampled_state is not None:
                    raw = json.dumps(sampled_state, separators=(",", ":"), allow_nan=False).encode("utf-8")
                    write_all(out_fd, GAZEBO_SAMPLED_STATE)
                    write_all(out_fd, len(raw).to_bytes(4, "big"))
                    write_all(out_fd, raw)
                if provider is not None:
                    try:
                        with redirect_stdout(sys.stderr):
                            items = provider(stamp, image)
                    except Exception as exc:
                        raise RuntimeError("实时标注提供者失败：{}".format(exc)) from exc
                    raw = annotation_bytes(args.annotation_provider, stamp, hashlib.sha256(image).hexdigest(), items)
                    write_all(out_fd, FRAME_ANNOTATIONS)
                    write_all(out_fd, len(raw).to_bytes(4, "big"))
                    write_all(out_fd, raw)
                if yuv_converter is not None:
                    payload = yuv_converter.convert(image)
                    header = HEADER.pack(stamp // 1_000_000_000, stamp % 1_000_000_000,
                                         args.width, args.height, args.width, PIXEL_FORMAT_YUV420P, len(payload))
                else:
                    payload = image
                    header = HEADER.pack(stamp // 1_000_000_000, stamp % 1_000_000_000,
                                         args.width, args.height, args.width * 3, PIXEL_FORMAT_RGB8, len(payload))
                write_all(out_fd, header)
                write_all(out_fd, payload)
                count += 1
            if not count:
                raise RuntimeError("未取得可发送的 Gazebo 帧（最后图像时间：{}，状态未匹配：{}，状态匹配统计：{}）".format(
                    last_stamp, unmatched, None if state_reader is None else state_reader.match_stats))
            write_all(out_fd, END_OF_STREAM)
            print("已传输 {} 帧 Gazebo 原始图像，模型暂停门控丢弃 {} 帧，状态未匹配 {} 帧".format(
                count, 0 if gate is None else gate.paused_frames, unmatched), file=sys.stderr)
    except (OSError, EOFError, ValueError, RuntimeError, ImportError, AttributeError) as exc:
        print("Gazebo 原始帧传输失败：{}".format(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
