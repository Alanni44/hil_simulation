"""Gazebo 实时图像到 RTP 的非同步软件联调入口。"""

import argparse
from contextlib import nullcontext
import ipaddress
import json
from pathlib import Path
import socket
import sys
import time

from .gazebo_camera import FrameInput, FrameStreamPaused, GazeboCamera, HEIGHT, PIXEL_FORMAT_YUV420P, RgbToYuv420, WIDTH
from .live_source import LiveFrame
from .live_software_run import SoftwareLiveVideoRun
from .external_trigger import ExternalTriggerServer

GAZEBO_SINGLE_TRIGGER_SUPPORTED = True
GAZEBO_WAIT_NEW_SUPPORTED = True
GAZEBO_EXTERNAL_STOP_SUPPORTED = True
GAZEBO_TCP_INGEST_SUPPORTED = True


class GazeboLiveTriggerGate:
    """在串行帧循环中将外部触发映射为实时源门控。"""

    def __init__(self, run, kind, value):
        self.run = run
        self.policy = {"trigger_kind": kind, "trigger_value": value}
        self.triggered = False
        self.operator_paused = False
        self.stop_requested = False
        self.suppressed_frames = 0

    def control(self, action):
        if self.stop_requested:
            raise ValueError("当前运行正在停止")
        if action == "PAUSE" and self.triggered and not self.operator_paused:
            self.operator_paused = True
            self.run._record("LIVE_CONTROL_PAUSED")
            return "PAUSED"
        if action == "RESUME" and self.operator_paused:
            self.operator_paused = False
            self.run._record("LIVE_CONTROL_RESUMED", suppressed_frames=self.suppressed_frames)
            self.suppressed_frames = 0
            return "RESUMED"
        if action == "STOP":
            self.stop_requested = True
            self.run._record("LIVE_CONTROL_STOP_REQUESTED", suppressed_frames=self.suppressed_frames)
            return "STOP_REQUESTED"
        raise ValueError("当前运行不接受该控制动作")

    @property
    def state(self):
        return "ARMED" if not self.triggered and self.run.state == "RUNNING" else self.run.state

    def advance(self, sim_time_ns, *, manual_trigger=False, event=None, model_observation=None):
        self.triggered = True
        self.run._record("LIVE_TRIGGERED", model_sim_time_ns=sim_time_ns,
                         trigger_kind=self.policy["trigger_kind"], trigger_value=event)

    def _record(self, kind, sim_time_ns, **fields):
        self.run._record(kind, model_sim_time_ns=sim_time_ns, **fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topic", default="/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image")
    parser.add_argument("--input-stdin", action="store_true", help="从标准输入读取原生帧格式，可经 SSH 接收")
    parser.add_argument("--input-tcp-bind", help="在指定隔离网口 IPv4 监听直连 TCP 原始帧流")
    parser.add_argument("--input-tcp-port", type=int, help="直连 TCP 监听端口，0 自动分配")
    parser.add_argument("--input-tcp-peer", help="可选：限制直连 TCP 来源 IPv4")
    parser.add_argument("--port", type=int, required=True, help="RTP 接收端口")
    parser.add_argument("--network-destination", help="现场联调目标 IPv4")
    parser.add_argument("--network-source", help="本机源 IPv4")
    parser.add_argument("--output-interface", help="出口网卡")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--fps", type=int, default=30, help="选帧目标频率，非实际帧率")
    parser.add_argument("--width", type=int, default=WIDTH, help="目标编码宽度，默认 1280，可选 1920")
    parser.add_argument("--height", type=int, default=HEIGHT, help="目标编码高度，默认 720，可选 1080")
    parser.add_argument("--selection-policy", choices=("STRICT_SLOT", "WAIT_NEW"), default="STRICT_SLOT",
                        help="严格时隙或限频等待新帧")
    parser.add_argument("--report", type=Path, required=True, help="新建报告，不覆盖")
    parser.add_argument("--trigger-bind", help="启用外部触发的 IPv4 监听地址")
    parser.add_argument("--trigger-port", type=int, help="外部触发端口，0 自动分配")
    parser.add_argument("--trigger-key", type=Path, help="共享密钥文件")
    parser.add_argument("--trigger-client", help="允许的客户端 ID")
    parser.add_argument("--trigger-kind", choices=("MANUAL", "EVENT"), help="触发方式")
    parser.add_argument("--trigger-value", help="事件名称")
    parser.add_argument("--trigger-transport", choices=("udp", "tcp"), default="udp")
    parser.add_argument("--enable-external-control", action="store_true", help="允许认证客户端暂停、恢复或停止视频发送")
    parser.add_argument("--single-frame-per-trigger", action="store_true", help="每次手动触发仅发送一帧，然后重新等待触发")
    args = parser.parse_args()
    if (not 1 <= args.port <= 65535 or not 0 < args.seconds <= 3600 or not 1 <= args.fps <= 120
            or not 2 <= args.width <= 8192 or args.width % 2 or not 2 <= args.height <= 8192 or args.height % 2):
        parser.error("端口、时长、目标帧率或宽高无效")
    tcp_ingest = (args.input_tcp_bind is not None) or (args.input_tcp_port is not None)
    if tcp_ingest and args.input_stdin:
        parser.error("--input-stdin 与 --input-tcp-bind 不能同时使用")
    if tcp_ingest and (args.input_tcp_bind is None or args.input_tcp_port is None or not 0 <= args.input_tcp_port <= 65535):
        parser.error("直连 TCP 接入须同时指定有效监听 IPv4 和端口")
    if args.input_tcp_bind is not None and ipaddress.ip_address(args.input_tcp_bind).version != 4:
        parser.error("直连 TCP 监听地址须为 IPv4")
    if args.input_tcp_peer is not None:
        if not tcp_ingest or ipaddress.ip_address(args.input_tcp_peer).version != 4:
            parser.error("直连 TCP 来源白名单须配合 --input-tcp-bind 使用且为 IPv4")
    if args.report.exists():
        parser.error("报告已存在，请指定新路径")
    network = (args.network_destination, args.network_source, args.output_interface)
    if any(value is not None for value in network) and any(value is None for value in network):
        parser.error("现场联调须同时指定目标地址、源地址和出口网卡")
    trigger_options = (args.trigger_bind, args.trigger_port, args.trigger_key, args.trigger_client, args.trigger_kind)
    if any(value is not None for value in trigger_options) and any(value is None for value in trigger_options):
        parser.error("外部触发须同时指定监听地址、端口、密钥、客户端和触发类型")
    if args.trigger_port is not None and not 0 <= args.trigger_port <= 65535:
        parser.error("触发端口无效")
    if ((args.trigger_kind == "EVENT" and (args.trigger_value is None or not args.trigger_value.strip()))
            or (args.trigger_kind != "EVENT" and args.trigger_value is not None)):
        parser.error("仅事件触发需要事件名称")
    if args.enable_external_control and args.trigger_bind is None:
        parser.error("启用外部控制须同时配置触发监听")
    if args.single_frame_per_trigger and args.trigger_kind != "MANUAL":
        parser.error("逐帧触发需要配置手动触发监听")
    run = None
    trigger_server = None
    result = 0
    try:
        run = SoftwareLiveVideoRun((args.network_destination or "127.0.0.1", args.port), source_id="gazebo:" + args.topic,
                                   run_id=args.run_id, fps=args.fps, clock_source="GAZEBO_SIM_TIME_NOT_MODEL",
                                   diagnostic_frame_gaps=True, network_source=args.network_source,
                                   output_interface=args.output_interface, selection_policy=args.selection_policy,
                                   width=args.width, height=args.height)
        gate = None
        if args.trigger_bind is not None:
            gate = GazeboLiveTriggerGate(run, args.trigger_kind, args.trigger_value)
            trigger_server = ExternalTriggerServer((args.trigger_bind, args.trigger_port), key=args.trigger_key.read_bytes(),
                                                   client_id=args.trigger_client, run_id=args.run_id,
                                                   transport=args.trigger_transport,
                                                   control_handler=gate.control if args.enable_external_control else None)
            print(json.dumps({"external_trigger": "LISTENING", "address": trigger_server.address,
                              "transport": args.trigger_transport}), flush=True)
        tcp_conn = None
        if tcp_ingest:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((args.input_tcp_bind, args.input_tcp_port))
                listener.listen(1)
                listener.settimeout(30.0)
                print(json.dumps({"tcp_ingest": "LISTENING", "address": list(listener.getsockname())}), flush=True)
                while True:
                    conn, peer = listener.accept()
                    if args.input_tcp_peer is not None and peer[0] != args.input_tcp_peer:
                        conn.close()
                        continue
                    conn.settimeout(None)
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
                    tcp_conn = conn
                    break
        use_stream_input = args.input_stdin or tcp_ingest
        source = (nullcontext(FrameInput(tcp_conn.fileno(), width=args.width, height=args.height)) if tcp_ingest else
                  nullcontext(FrameInput(sys.stdin.fileno(), width=args.width, height=args.height)) if args.input_stdin else
                  GazeboCamera(args.topic, width=args.width, height=args.height))
        try:
          with source as camera, RgbToYuv420(args.width, args.height) as converter:
            deadline = time.monotonic() + args.seconds
            index = 0
            epoch = 0
            stream_ended = False
            source_paused = False
            last_frame_time = None
            source_epoch = None
            while time.monotonic() < deadline:
                try:
                    stamp, rgb = (camera.frame() if use_stream_input else camera.frame(idle_timeout=1))
                except FrameStreamPaused:
                    if not source_paused:
                        if last_frame_time is not None:
                            run.observe_clock(epoch=epoch, sim_time_ns=last_frame_time, state="PAUSED")
                        run._record("SOURCE_PAUSED", source="SOURCE_IDLE_OR_MODEL_GATE_UNQUALIFIED")
                        source_paused = True
                    if trigger_server is not None:
                        trigger_server.poll(gate, last_frame_time or 0, allow_trigger=False)
                        if gate.stop_requested:
                            break
                    continue
                except EOFError:
                    if use_stream_input:
                        stream_ended = True
                        break
                    raise RuntimeError("Gazebo 图像读取进程意外退出")
                if source_paused:
                    if last_frame_time is not None:
                        run.observe_clock(epoch=epoch, sim_time_ns=last_frame_time, state="RUNNING")
                    run._record("SOURCE_RESUMED", source="SOURCE_IDLE_OR_MODEL_GATE_UNQUALIFIED")
                    source_paused = False
                frame_source_epoch = None if camera.sampled_state is None else camera.sampled_state.get("source_epoch")
                if source_epoch is not None and frame_source_epoch is None:
                    raise RuntimeError("Gazebo 图像状态代次丢失")
                if frame_source_epoch is not None and source_epoch is not None and frame_source_epoch < source_epoch:
                    raise RuntimeError("Gazebo 图像状态代次回退")
                epoch_changed = (frame_source_epoch is not None and source_epoch is not None and frame_source_epoch > source_epoch)
                if (frame_source_epoch is not None and source_epoch is not None and not epoch_changed and
                        last_frame_time is not None and stamp < last_frame_time):
                    raise RuntimeError("同一 Gazebo 图像状态代次内时间回退")
                if epoch_changed or (last_frame_time is not None and stamp < last_frame_time):
                    epoch += 1
                    if gate is not None:
                        gate.triggered = False
                    kind = ("GAZEBO_FRAME_TIME_REGRESSION" if last_frame_time is not None and stamp < last_frame_time
                            else "GAZEBO_SOURCE_EPOCH_CHANGED")
                    run._record(kind, association="SOURCE_ONLY_RESET_NOT_VERIFIED",
                                previous_sim_time_ns=last_frame_time, frame_sim_time_ns=stamp, new_epoch=epoch)
                if frame_source_epoch is not None:
                    source_epoch = frame_source_epoch
                run.observe_clock(epoch=epoch, sim_time_ns=stamp, state="RUNNING")
                if trigger_server is not None:
                    trigger_server.poll(gate, stamp, allow_trigger=not gate.operator_paused)
                    if gate.stop_requested:
                        break
                    if gate.operator_paused:
                        gate.suppressed_frames += 1
                        index += 1
                        last_frame_time = stamp
                        continue
                    if not gate.triggered:
                        run._record("LIVE_FRAME_GATED", frame_index=index, frame_sim_time_ns=stamp)
                        index += 1
                        last_frame_time = stamp
                        continue
                yuv_pixels = rgb if camera.pixel_format == PIXEL_FORMAT_YUV420P else converter.convert(rgb)
                sent = run.offer(LiveFrame(epoch, index, stamp, yuv_pixels,
                                    model_observation=camera.model_observation, annotations=camera.annotations,
                                    camera_geometry=camera.geometry, gazebo_sampled_state=camera.sampled_state))
                if sent is not None and args.single_frame_per_trigger:
                    gate.triggered = False
                    run._record("LIVE_SINGLE_FRAME_COMPLETE", frame_index=index, frame_sim_time_ns=stamp)
                index += 1
                last_frame_time = stamp
        finally:
            if tcp_conn is not None:
                tcp_conn.close()
        stopped_by_control = gate is not None and gate.stop_requested
        if use_stream_input and not stream_ended and not stopped_by_control:
            raise RuntimeError("接收时长已到，未收到图像流结束标记")
        if not stopped_by_control and not any(event["kind"] in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT") for event in run.events):
            raise RuntimeError("未发送任何视频帧")
        print("读取 Gazebo 图像 {} 帧；未使用模型时钟".format(index), flush=True)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as exc:
        print("Gazebo 实时图像联调失败：{}".format(exc), file=sys.stderr)
        if run is not None and run.state not in ("FAULT", "STOPPED"):
            run._fault("Gazebo 实时图像联调失败：" + str(exc))
        result = 1
    finally:
        if trigger_server is not None:
            trigger_server.close()
            if gate.operator_paused:
                run._record("LIVE_CONTROL_PAUSED_AT_END", suppressed_frames=gate.suppressed_frames)
        if run is not None:
            run.close()
            try:
                run.export_report(args.report)
            except OSError as exc:
                print("保存报告失败：{}".format(exc), file=sys.stderr)
                result = 1
    return result


if __name__ == "__main__":
    sys.exit(main())
