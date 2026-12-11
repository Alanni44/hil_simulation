"""用同机 C 模型状态观察驱动本机视频回环，不认证跨机同步。"""

import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from .catalog import VideoCatalog
from .external_trigger import ExternalTriggerServer
from .model_clock import CcoreModelClock, ModelClockError
from .software_run import SoftwareVideoRun


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="已有视频目录")
    parser.add_argument("--policy", required=True, help="视频策略 ID")
    parser.add_argument("--model-port", required=True, type=int, help="同机 C 核心状态端口")
    parser.add_argument("--port", required=True, type=int, help="本机 UDP 接收端口")
    parser.add_argument("--output-interface", help="可选：显式指定本机 UDP 单播出口网卡")
    parser.add_argument("--seconds", required=True, type=float, help="最长观察时长，最多 3600 秒")
    parser.add_argument("--poll-ms", type=float, default=1, help="状态请求之间的等待时间，默认 1 毫秒")
    parser.add_argument("--max-late-steps", type=int, choices=(0, 1), default=0,
                        help="允许观察步号比计划步号迟到 0 或 1 步；默认不允许")
    parser.add_argument("--report", required=True, type=Path, help="新建报告路径，不覆盖")
    parser.add_argument("--manual", action="store_true", help="模型运行时触发手动策略")
    parser.add_argument("--event", help="模型运行时提供的模拟事件")
    parser.add_argument("--trigger-bind", help="显式启用外部触发的 IPv4 监听地址")
    parser.add_argument("--trigger-port", type=int, help="外部触发监听端口；0 表示自动选择")
    parser.add_argument("--trigger-key", type=Path, help="至少 32 字节的共享密钥文件")
    parser.add_argument("--trigger-client", help="允许的客户端身份")
    parser.add_argument("--trigger-transport", choices=("udp", "tcp"), default="udp")
    parser.add_argument("--enable-external-stop", action="store_true", help="允许外部停止视频试验，不停止模型")
    args = parser.parse_args()
    if not args.db.is_file() or args.report.exists():
        parser.error("视频目录不存在或报告已存在")
    if not 0 < args.seconds <= 3600 or not 0.1 <= args.poll_ms <= 1000:
        parser.error("观察时间或轮询间隔无效")
    trigger_options = (args.trigger_bind, args.trigger_port, args.trigger_key, args.trigger_client)
    if any(value is not None for value in trigger_options) and any(value is None for value in trigger_options):
        parser.error("外部触发需要同时指定监听地址、端口、密钥和客户端")
    if args.trigger_port is not None and not 0 <= args.trigger_port <= 65535:
        parser.error("外部触发端口无效")
    if args.enable_external_stop and args.trigger_bind is None:
        parser.error("外部停止需要先配置外部触发监听和密钥")
    if args.trigger_bind is not None and (args.manual or args.event is not None):
        parser.error("外部触发不能与启动即触发参数同时使用")
    try:
        clock = CcoreModelClock(("127.0.0.1", args.model_port))
        with VideoCatalog(args.db) as catalog:
            run = SoftwareVideoRun(catalog, args.policy, ("127.0.0.1", args.port),
                                   output_interface=args.output_interface, max_late_steps=args.max_late_steps)
            try:
                with run, ExitStack() as resources:
                    if not run.prepare(timeout=10):
                        run.state = "FAULT"
                        run._record("PREPARATION_TIMEOUT", None)
                        raise RuntimeError("视频首帧未在准备时限内就绪")
                    trigger_server = None
                    stop_requested = False
                    def external_stop(action):
                        nonlocal stop_requested
                        if action != "STOP" or run.state not in ("ARMED", "RUNNING", "PAUSED"):
                            raise ValueError("当前状态不允许该控制动作")
                        stop_requested = True
                        return "STOP_REQUESTED"
                    if args.trigger_bind is not None:
                        trigger_server = resources.enter_context(ExternalTriggerServer(
                            (args.trigger_bind, args.trigger_port), key=args.trigger_key.read_bytes(),
                            client_id=args.trigger_client, run_id=run.policy["run_id"],
                            transport=args.trigger_transport,
                            control_handler=external_stop if args.enable_external_stop else None))
                        print(json.dumps({"external_trigger": "LISTENING", "address": trigger_server.address,
                                          "transport": args.trigger_transport}), flush=True)
                    deadline = time.monotonic() + args.seconds
                    revision = None
                    while not stop_requested and time.monotonic() < deadline and run.state in ("ARMED", "RUNNING", "PAUSED"):
                        try:
                            sample = clock.read()
                        except ModelClockError as exc:
                            run.invalidate_clock("CLOCK_UNSYNC", None)
                            run._record("MODEL_STATUS_ERROR", None, detail=str(exc))
                            raise
                        before = len(run.events)
                        try:
                            if revision is not None and sample.model_revision != revision:
                                run._record("MODEL_REVISION_CHANGED", sample.model_step,
                                            previous_revision=revision, revision=sample.model_revision)
                                run.invalidate_clock("MODEL_RESET", sample.model_step)
                            elif sample.lifecycle == "PAUSED":
                                if run.state == "RUNNING":
                                    run.pause(sample.model_step)
                                if trigger_server is not None:
                                    trigger_server.poll(run, sample.model_step, allow_trigger=False)
                            elif sample.lifecycle == "RUNNING":
                                if run.state == "PAUSED":
                                    run.resume(sample.model_step)
                                if trigger_server is not None:
                                    trigger_server.poll(run, sample.model_step, model_observation=sample)
                                if not stop_requested and run.state in ("ARMED", "RUNNING"):
                                    run.advance(sample.model_step, manual_trigger=args.manual, event=args.event,
                                                model_observation=sample)
                            else:
                                run.invalidate_clock("CLOCK_UNSYNC", sample.model_step)
                            revision = sample.model_revision
                        finally:
                            if len(run.events) != before:
                                receipt_hash = hashlib.sha256(sample.receipt).hexdigest()
                                for event in run.events[before:]:
                                    event["model_receipt_sha256"] = receipt_hash
                                run._record("MODEL_STATUS_OBSERVED", sample.model_step,
                                            sim_time_s=sample.sim_time_s, lifecycle=sample.lifecycle,
                                            model_revision=sample.model_revision,
                                            model_contract_sha256=sample.model_contract_sha256,
                                            request_started_ns=sample.request_started_ns,
                                            response_received_ns=sample.response_received_ns,
                                            receipt_sha256=receipt_hash,
                                            receipt_utf8=sample.receipt.decode("utf-8"),
                                            synchronization_qualified=False)
                        if not stop_requested and run.state in ("ARMED", "RUNNING", "PAUSED"):
                            time.sleep(args.poll_ms / 1000)
                    if run.state == "FAULT":
                        raise RuntimeError("模型状态不连续或视频调度故障")
            finally:
                report = run.export_report(args.report, model_time_source="LOCAL_CCORE_STATUS_UNQUALIFIED")
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, "模型状态回环试验失败：{}\n".format(exc))
    print(json.dumps({"state": report["state"], "report": str(args.report),
                      "hardware_sync": "NOT_VERIFIED", "target_consumption": "NOT_VERIFIED"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
