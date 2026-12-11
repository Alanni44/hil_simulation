"""使用模拟模型时钟运行已有策略，可显式指定网络联调输出。"""

import argparse
from contextlib import ExitStack
import gc
import json
import os
from pathlib import Path
import select
import sqlite3
import sys
import time

from .catalog import VideoCatalog
from .external_trigger import ExternalTriggerServer
from .resources import VideoResourceError
from .software_run import SoftwareVideoRun


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="已有视频目录数据库")
    parser.add_argument("--policy", required=True, help="目录中的策略 ID")
    parser.add_argument("--port", required=True, type=int, help="UDP 接收端口")
    parser.add_argument("--network-destination", help="网络联调目标 IPv4，须同时指定源地址和网卡")
    parser.add_argument("--network-source", help="网络联调本机 IPv4 源地址")
    parser.add_argument("--output-interface", help="可选：显式指定本机 UDP 单播出口网卡")
    parser.add_argument("--report", required=True, type=Path, help="新建报告路径，不覆盖已有文件")
    parser.add_argument("--seconds", type=float, default=1, help="模拟运行时间，最多 3600 秒")
    parser.add_argument("--start-step", type=int, default=0, help="模拟起始模型步号")
    parser.add_argument("--manual", action="store_true", help="在起始步触发手动策略")
    parser.add_argument("--event", help="在起始步发送模拟事件")
    parser.add_argument("--control-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--trigger-bind", help="显式启用外部触发，监听的 IPv4 地址")
    parser.add_argument("--trigger-port", type=int, help="外部触发监听端口；0 表示自动选择")
    parser.add_argument("--trigger-key", type=Path, help="至少 32 字节的共享密钥文件，原始字节格式")
    parser.add_argument("--trigger-client", help="允许的客户端身份")
    parser.add_argument("--trigger-transport", choices=("udp", "tcp"), default="udp", help="触发传输方式")
    parser.add_argument("--enable-external-control", action="store_true", help="允许已认证的外部暂停、恢复和停止软件试验")
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("视频目录数据库不存在")
    if args.report.exists():
        parser.error("报告已存在，请指定新路径")
    if not 0 < args.seconds <= 3600 or args.start_step < 0:
        parser.error("运行时间须大于零且不超过 3600 秒，起始步号须非负")
    trigger_options = (args.trigger_bind, args.trigger_port, args.trigger_key, args.trigger_client)
    if any(value is not None for value in trigger_options) and any(value is None for value in trigger_options):
        parser.error("外部触发需要同时指定监听地址、端口、密钥和客户端")
    if args.trigger_port is not None and not 0 <= args.trigger_port <= 65535:
        parser.error("外部触发端口无效")
    if args.enable_external_control and args.trigger_bind is None:
        parser.error("外部控制需要先配置外部触发监听和密钥")
    if (args.network_destination is None) != (args.network_source is None):
        parser.error("网络联调须同时指定目标 IPv4、源 IPv4 和出口网卡")
    pending = b""
    def controls():
        nonlocal pending
        if args.control_stdin and select.select([sys.stdin], [], [], 0)[0]:
            chunk = os.read(sys.stdin.fileno(), 4096)
            if not chunk:
                return ["STOP"]
            pending += chunk
        lines = pending.split(b"\n")
        pending = lines.pop()
        return [line.decode("ascii") for line in lines]

    def notify(state):
        if args.control_stdin:
            print(json.dumps({"control_state": state}), flush=True)

    try:
        with VideoCatalog(args.db) as catalog:
            run = SoftwareVideoRun(catalog, args.policy, (args.network_destination or "127.0.0.1", args.port),
                                   network_source=args.network_source, output_interface=args.output_interface)
            try:
                with run, ExitStack() as resources:
                    notify("PREPARING")
                    deadline = time.monotonic() + 10
                    stop_requested = False
                    while not (stop_requested := "STOP" in controls()) and not run.prepare(timeout=0.1):
                        if time.monotonic() >= deadline:
                            break
                    if run.state != "ARMED" and not stop_requested:
                        raise RuntimeError("视频首帧未在准备时限内就绪")
                    trigger_server = None
                    def external_control(action):
                        nonlocal start, paused_at, stop_requested
                        if action == "PAUSE" and run.state == "RUNNING":
                            run.pause(previous)
                            paused_at = time.monotonic_ns()
                            return "PAUSED"
                        if action == "RESUME" and run.state == "PAUSED":
                            start += time.monotonic_ns() - paused_at
                            run.resume(previous)
                            paused_at = None
                            return "RESUMED"
                        if action == "STOP" and run.state in ("ARMED", "RUNNING", "PAUSED"):
                            stop_requested = True
                            return "STOP_REQUESTED"
                        raise ValueError("当前状态不允许该控制动作")
                    if args.trigger_bind is not None and not stop_requested:
                        trigger_server = resources.enter_context(ExternalTriggerServer(
                            (args.trigger_bind, args.trigger_port), key=args.trigger_key.read_bytes(),
                            client_id=args.trigger_client, run_id=run.policy["run_id"],
                            transport=args.trigger_transport,
                            control_handler=external_control if args.enable_external_control else None))
                        print(json.dumps({"external_trigger": "LISTENING", "address": trigger_server.address,
                                          "transport": args.trigger_transport}), flush=True)
                    start = time.monotonic_ns()
                    previous_gc = gc.get_threshold()
                    gc.set_threshold(50000, 50, 50)
                    try:
                        if not stop_requested:
                            run.advance(args.start_step, manual_trigger=args.manual, event=args.event)
                        previous = args.start_step
                        notify(run.state)
                        paused_at = None
                        while not stop_requested and run.state in ("ARMED", "RUNNING", "PAUSED"):
                            actions = controls()
                            if "STOP" in actions:
                                break
                            if "PAUSE" in actions and run.state == "RUNNING":
                                run.pause()
                                paused_at = time.monotonic_ns()
                                notify("PAUSED")
                            if "RESUME" in actions and run.state == "PAUSED":
                                start += time.monotonic_ns() - paused_at
                                run.resume(previous)
                                notify("RUNNING")
                            if trigger_server is not None:
                                step = (previous if run.state == "PAUSED" else
                                        args.start_step + (time.monotonic_ns() - start) // 1_000_000)
                                old_state = run.state
                                trigger_server.poll(run, step)
                                if run.state != old_state:
                                    notify(run.state)
                                if stop_requested:
                                    break
                                if run.state not in ("ARMED", "RUNNING", "PAUSED"):
                                    break
                            if run.state == "PAUSED":
                                time.sleep(0.01)
                                continue
                            elapsed = time.monotonic_ns() - start
                            if elapsed >= args.seconds * 1_000_000_000:
                                break
                            step = args.start_step + elapsed // 1_000_000
                            manual = "TRIGGER" in actions and run.state == "ARMED"
                            events = ([json.loads(action[6:]) for action in actions if action.startswith("EVENT ")]
                                      if run.state == "ARMED" else [])
                            if step > previous or manual or events:
                                old_state = run.state
                                if manual:
                                    run._record("SIMULATED_MANUAL_TRIGGER", step)
                                    run.advance(step, manual_trigger=True)
                                for event in events:
                                    if run.state != "ARMED":
                                        break
                                    run._record("SIMULATED_EVENT", step, event=event)
                                    run.advance(step, event=event)
                                if not manual and not events:
                                    run.advance(step)
                                previous = step
                                if run.state != old_state:
                                    notify(run.state)
                            else:
                                next_ns = start + (previous + 1 - args.start_step) * 1_000_000
                                rem = (next_ns - time.monotonic_ns()) / 1e9
                                if rem > 0.00025:
                                    time.sleep(rem - 0.00015)
                        if run.state == "FAULT":
                            raise RuntimeError("连续未按时输出，试验已进入故障状态")
                    finally:
                        gc.set_threshold(*previous_gc)
            finally:
                report = run.export_report(args.report, model_time_source="HOST_MONOTONIC_SIMULATION")
    except (OSError, ValueError, RuntimeError, sqlite3.Error, VideoResourceError) as exc:
        parser.exit(1, "视频软件联调失败：{}\n".format(exc))
    print(json.dumps({"state": report["state"], "report": str(args.report),
                      "model_clock": "HOST_MONOTONIC_SIMULATION",
                      "hardware_sync": "NOT_VERIFIED", "target_consumption": "NOT_VERIFIED"},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
