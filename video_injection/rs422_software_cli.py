"""异步 8N1 串口草案与 UDP 视频联调；不是同步 RS422 板卡驱动。"""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import sqlite3
import sys
import termios
import time

from .catalog import VideoCatalog
from .external_trigger import ExternalTriggerServer
from .rs422_draft import FRAME_LENGTH, STATE_FRAME_LENGTH, SerialDraftPort, wire_budget
from .rs422_playback_draft import DualDraftFdPump, DualDraftSyncPlayback
from .software_run import SoftwareVideoRun


class _StopRequested(Exception):
    pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="已有视频目录")
    parser.add_argument("--policy", required=True, help="视频策略 ID")
    parser.add_argument("--primary", required=True, help="显式指定草案主路串口")
    parser.add_argument("--secondary", required=True, help="显式指定草案备用串口")
    parser.add_argument("--baud", required=True, type=int, help="两路共用的草案波特率，8N1、无流控")
    parser.add_argument("--frame-period-us", type=int, help="可选：对端声明的同步帧周期，单位微秒")
    parser.add_argument("--sync-format", choices=("v1", "v2"), default="v1", help="V2 含 13 项飞参，须与发送端一致")
    parser.add_argument("--max-late-steps", type=int, choices=(0, 1), default=0,
                        help="显式允许计划步后最多 1 步发送；默认 0 严格匹配")
    parser.add_argument("--timeout-ms", required=True, type=int, help="草案观察超时，不是实体失锁门限")
    parser.add_argument("--initial-timeout-ms", required=True, type=int, help="等待首个草案观察的时限")
    parser.add_argument("--seconds", required=True, type=float, help="本次软件试验最长墙钟时长")
    parser.add_argument("--port", required=True, type=int, help="本机 UDP 接收端口")
    parser.add_argument("--output-interface", help="可选：显式指定本机 UDP 单播出口网卡")
    parser.add_argument("--network-destination", help="现场联调目标 IPv4；须同时指定源地址和出口网卡")
    parser.add_argument("--network-source", help="现场联调本机源 IPv4；须同时指定目标和出口网卡")
    parser.add_argument("--backup-destination", help="备用视频目标 IPv4")
    parser.add_argument("--backup-port", type=int, help="备用视频目标 UDP 端口")
    parser.add_argument("--backup-source", help="备用网卡本机源 IPv4")
    parser.add_argument("--backup-interface", help="备用视频出口网卡")
    parser.add_argument("--report", required=True, type=Path, help="新建报告路径，不覆盖已有报告")
    parser.add_argument("--operator", help="可选：启动联调的操作人")
    parser.add_argument("--control-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--manual", action="store_true", help="对手动策略提供触发")
    parser.add_argument("--event", help="对事件策略提供的模拟事件")
    parser.add_argument("--trigger-bind", help="显式启用外部触发的 IPv4 监听地址")
    parser.add_argument("--trigger-port", type=int, help="外部触发监听端口；0 表示自动选择")
    parser.add_argument("--trigger-key", type=Path, help="至少 32 字节的共享密钥文件")
    parser.add_argument("--trigger-client", help="允许的客户端身份")
    parser.add_argument("--trigger-transport", choices=("udp", "tcp"), default="udp")
    args = parser.parse_args()
    if (args.network_destination is None) != (args.network_source is None):
        parser.error("现场联调须同时指定 --network-destination 和 --network-source")
    if args.network_destination is not None and not args.output_interface:
        parser.error("现场联调须显式指定 --output-interface")
    backup_options = (args.backup_destination, args.backup_port, args.backup_source, args.backup_interface)
    if any(value is not None for value in backup_options) and (any(value is None for value in backup_options)
                                                                or args.network_destination is None):
        parser.error("主备联调须完整指定两路地址、端口和网卡")
    if not args.db.is_file():
        parser.error("视频目录不存在")
    if args.report.exists():
        parser.error("报告已存在，请指定新路径")
    if not 0 < args.seconds <= 3600 or not 0 < args.timeout_ms <= 3_600_000 or not 0 < args.initial_timeout_ms <= 3_600_000:
        parser.error("试验时间或观察超时无效")
    trigger_options = (args.trigger_bind, args.trigger_port, args.trigger_key, args.trigger_client)
    if any(value is not None for value in trigger_options) and any(value is None for value in trigger_options):
        parser.error("外部触发需要同时指定监听地址、端口、密钥和客户端")
    if args.trigger_port is not None and not 0 <= args.trigger_port <= 65535:
        parser.error("外部触发端口无效")
    if args.trigger_bind is not None and (args.manual or args.event is not None):
        parser.error("外部触发不能与启动即触发参数同时使用")
    if args.operator is not None and not args.operator.strip():
        parser.error("操作人不能为空")
    def check_stop():
        if args.control_stdin and select.select([sys.stdin], [], [], 0)[0]:
            data = os.read(sys.stdin.fileno(), 4096)
            if not data or b"STOP\n" in data:
                raise _StopRequested()
    try:
        budget = wire_budget(args.baud, args.frame_period_us,
                             frame_bytes=STATE_FRAME_LENGTH if args.sync_format == "v2" else FRAME_LENGTH)
    except ValueError as exc:
        parser.error(str(exc))
    if budget["ideal_capacity"] == "INSUFFICIENT":
        parser.error("草案帧在该波特率下的理想串行时间超过声明周期，不能持续承载")
    try:
        if os.path.samefile(args.primary, args.secondary):
            raise ValueError("主路与备用路不能是同一设备")
        with VideoCatalog(args.db) as catalog:
            run = SoftwareVideoRun(catalog, args.policy, (args.network_destination or "127.0.0.1", args.port),
                                   output_interface=args.output_interface, network_source=args.network_source,
                                   max_late_steps=args.max_late_steps,
                                   backup_destination=None if args.backup_destination is None else
                                   (args.backup_destination, args.backup_port),
                                   backup_source=args.backup_source, backup_interface=args.backup_interface)
            try:
                with run:
                    try:
                        if args.operator is not None:
                            run._record("FIELD_OPERATOR", None, operator=args.operator)
                        deadline = time.monotonic() + 10
                        while True:
                            check_stop()
                            if run.prepare(timeout=0.1):
                                break
                            if time.monotonic() >= deadline:
                                raise RuntimeError("视频首帧未在准备时限内就绪")
                        check_stop()
                        with ExitStack() as stack:
                            primary = stack.enter_context(SerialDraftPort(args.primary, baud=args.baud))
                            secondary = stack.enter_context(SerialDraftPort(args.secondary, baud=args.baud))
                            trigger_server = None
                            if args.trigger_bind is not None:
                                trigger_server = stack.enter_context(ExternalTriggerServer(
                                    (args.trigger_bind, args.trigger_port), key=args.trigger_key.read_bytes(),
                                    client_id=args.trigger_client, run_id=run.policy["run_id"],
                                    transport=args.trigger_transport))
                            run._record("DRAFT_SERIAL_CONFIG", None, primary=args.primary, secondary=args.secondary,
                                        baud=args.baud, timeout_ms=args.timeout_ms,
                                        initial_timeout_ms=args.initial_timeout_ms, wire_budget=budget,
                                        serial_mode="ASYNC_8N1", synchronous_rs422_adapter="NOT_IMPLEMENTED",
                                        synchronization_qualified=False)
                            dual = DualDraftSyncPlayback(run, max_age_ns=args.timeout_ms * 1_000_000,
                                                         expected_flight_state=args.sync_format == "v2")
                            pump = DualDraftFdPump(dual, primary_fd=primary.fd, secondary_fd=secondary.fd)
                            start = time.monotonic()
                            ready = {"status": "WAITING_DRAFT_SYNC", "hardware_sync": "NOT_VERIFIED"}
                            if trigger_server is not None:
                                ready["external_trigger"] = {"address": trigger_server.address,
                                                             "transport": args.trigger_transport}
                            print(json.dumps(ready), flush=True)
                            while run.state in ("ARMED", "RUNNING", "PAUSED"):
                                check_stop()
                                elapsed = time.monotonic() - start
                                if elapsed >= args.seconds:
                                    break
                                if dual.active is None and elapsed >= args.initial_timeout_ms / 1000:
                                    dual.bridge.link_expired()
                                    break
                                pump.step(min(0.05, args.seconds - elapsed), manual_trigger=args.manual, event=args.event,
                                          external_trigger=trigger_server)
                            if run.state == "FAULT":
                                raise RuntimeError("草案联调进入故障状态")
                    except _StopRequested:
                        pass
                    except (OSError, termios.error, ValueError, RuntimeError) as exc:
                        if run.state in ("PREPARING", "ARMED", "RUNNING", "PAUSED"):
                            run.invalidate_clock("CLOCK_UNSYNC", None)
                        run._record("DRAFT_INTERFACE_ERROR", None, detail=str(exc))
                        raise
            finally:
                run.export_report(args.report, model_time_source="RS422_DRAFT_UNQUALIFIED")
    except (OSError, termios.error, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, "草案串口软件联调失败：{}\n".format(exc))
    print(json.dumps({"state": run.state, "report": str(args.report),
                      "hardware_sync": "NOT_VERIFIED", "target_consumption": "NOT_VERIFIED"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
