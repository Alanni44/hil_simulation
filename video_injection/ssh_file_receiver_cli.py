"""注入机诊断端：以 SSH 传入的模型观察步号驱动文件回放，不认证同步。"""

import argparse
import hashlib
import json
import math
from pathlib import Path
import select
import sqlite3
import sys
import time

from .catalog import VideoCatalog
from .external_trigger import ExternalTriggerServer
from .model_clock import RemoteModelObservation
from .software_run import SoftwareVideoRun


def receive_status(timeout=3):
    if not select.select([sys.stdin], [], [], timeout)[0]:
        raise RuntimeError("模型观察通道超时")
    line = sys.stdin.buffer.readline(65537)
    if not line:
        raise RuntimeError("模型观察通道断开")
    if len(line) > 65536 or not line.endswith(b"\n"):
        raise ValueError("模型观察消息过长或不完整")
    item = json.loads(line)
    if item == {"kind": "END"}:
        return None
    if type(item) is not dict or set(item) != {"kind", "receipt_utf8", "receipt_sha256"} or item["kind"] != "STATUS":
        raise ValueError("模型观察消息格式无效")
    if type(item["receipt_utf8"]) is not str or type(item["receipt_sha256"]) is not str:
        raise ValueError("模型观察回执或摘要格式无效")
    raw = item["receipt_utf8"].encode("utf-8")
    if hashlib.sha256(raw).hexdigest() != item["receipt_sha256"]:
        raise ValueError("模型观察回执摘要不匹配")
    receipt = json.loads(raw)
    fields = receipt["fields"]
    step, sim, lifecycle, revision = fields["sequence"], fields["sim_time_s"], fields["lifecycle"], fields["model_revision"]
    if (receipt["accepted"] is not True or type(step) is not int or step < 0
            or type(sim) not in (int, float) or not math.isfinite(sim) or abs(sim - step * 0.001) > 0.000001
            or lifecycle not in ("RUNNING", "PAUSED") or type(revision) is not int or revision < 0
            or type(fields["model_state"]["model_step"]) is not int or fields["model_state"]["model_step"] != step):
        raise ValueError("模型观察回执状态或 1 ms 时间不一致")
    return step, lifecycle, revision, item["receipt_sha256"], item["receipt_utf8"], fields


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--policy", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--interface", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--max-late-steps", type=int, choices=(0, 1), default=0)
    parser.add_argument("--include-model-observation", action="store_true", help="在视频 SEI 中携带未经同步认证的模型状态")
    parser.add_argument("--trigger-bind")
    parser.add_argument("--trigger-port", type=int)
    parser.add_argument("--trigger-key", type=Path)
    parser.add_argument("--trigger-client")
    parser.add_argument("--trigger-transport", choices=("udp", "tcp"), default="udp")
    parser.add_argument("--expected-event", help="外部事件触发时核对策略中的事件名称")
    trigger = parser.add_mutually_exclusive_group()
    trigger.add_argument("--manual", action="store_true")
    trigger.add_argument("--event")
    args = parser.parse_args()
    if not args.db.is_file() or args.report.exists():
        parser.error("视频目录不存在或报告已存在")
    options = (args.trigger_bind, args.trigger_port, args.trigger_key, args.trigger_client)
    external = any(value is not None for value in options)
    if ((external and (any(value is None for value in options) or not 0 <= args.trigger_port <= 65535))
            or (external and (args.manual or args.event is not None))
            or (args.expected_event is not None and not external)):
        parser.error("外部触发需要完整监听配置，不能与启动即触发同时使用")
    run = None
    trigger_server = None
    status = 1
    try:
        with VideoCatalog(args.db) as catalog:
            policy = catalog.get_policy(args.policy)
            requested = ("EVENT" if args.expected_event is not None else "MANUAL") if external else (
                "MANUAL" if args.manual else ("EVENT" if args.event is not None else "MODEL_STEP"))
            requested_event = args.expected_event if external else args.event
            if policy["trigger_kind"] != requested or (requested == "EVENT" and policy["trigger_value"] != requested_event):
                raise ValueError("请求的触发方式或事件与注入机策略不一致")
            run = SoftwareVideoRun(catalog, args.policy, (args.destination, args.port), network_source=args.source,
                                   output_interface=args.interface, max_late_steps=args.max_late_steps,
                                   clock_provenance="SSH_CCORE_STATUS_UNQUALIFIED")
            if not run.prepare(timeout=10):
                raise RuntimeError("视频首帧未在准备时限内就绪")
            if external:
                trigger_server = ExternalTriggerServer((args.trigger_bind, args.trigger_port),
                    key=args.trigger_key.read_bytes(), client_id=args.trigger_client,
                    run_id=policy["run_id"], transport=args.trigger_transport)
                print(json.dumps({"kind": "TRIGGER_LISTENING", "address": trigger_server.address,
                                  "transport": args.trigger_transport, "run_id": policy["run_id"]}),
                      file=sys.stderr, flush=True)
            revision = previous_step = previous_lifecycle = None
            while run.state in ("ARMED", "RUNNING", "PAUSED"):
                print('{"kind":"NEED_STATUS"}', flush=True)
                sample = receive_status()
                if sample is None:
                    break
                step, lifecycle, sample_revision, digest, receipt, fields = sample
                observation = None
                if args.include_model_observation:
                    if fields.get("model_state_scope") == "CLOCK_STEP_ONLY":
                        raise ValueError("轻量时钟不提供完整模型状态，不能随帧携带")
                    observation = RemoteModelObservation(step, lifecycle, sample_revision, digest, fields["model_state"])
                if revision is not None and (sample_revision != revision or step < previous_step):
                    run.invalidate_clock("MODEL_RESET" if sample_revision != revision else "CLOCK_REGRESSION", step)
                    raise RuntimeError("模型版本变化或步号回退")
                if previous_lifecycle == "PAUSED" and lifecycle == "PAUSED" and step != previous_step:
                    run.invalidate_clock("CLOCK_MOVED_WHILE_PAUSED", step)
                    raise RuntimeError("暂停期间模型步号发生变化")
                before = len(run.events)
                if lifecycle == "PAUSED":
                    if run.state == "RUNNING":
                        run.pause(step)
                    if trigger_server is not None:
                        trigger_server.poll(run, step, allow_trigger=False)
                else:
                    if run.state == "PAUSED":
                        run.resume(step)
                    if trigger_server is not None:
                        trigger_server.poll(run, step, model_observation=observation)
                    if run.state in ("ARMED", "RUNNING"):
                        # 不把跨机观察状态冒充本机、同步的飞参。
                        run.advance(step, manual_trigger=args.manual, event=args.event, model_observation=observation)
                if len(run.events) != before:
                    for event in run.events[before:]:
                        event["model_receipt_sha256"] = digest
                    run._record("MODEL_STATUS_OBSERVED", step, model_revision=sample_revision,
                                lifecycle=lifecycle, receipt_sha256=digest, receipt_utf8=receipt,
                                synchronization_qualified=False)
                revision, previous_step, previous_lifecycle = sample_revision, step, lifecycle
            if run.state == "FAULT":
                raise RuntimeError("模型观察或视频调度故障")
        print('{"kind":"DONE"}', flush=True)
        status = 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as exc:
        if run is not None and run.state in ("PREPARING", "ARMED", "RUNNING", "PAUSED"):
            run.invalidate_clock("CLOCK_UNSYNC", None)
        print("文件视频 SSH 模型观察联调失败：{}".format(exc), file=sys.stderr)
    finally:
        if trigger_server is not None:
            trigger_server.close()
        if run is not None:
            run.close()
            try:
                run.export_report(args.report, model_time_source="SSH_CCORE_STATUS_UNQUALIFIED")
            except (OSError, ValueError) as exc:
                print("保存报告失败：{}".format(exc), file=sys.stderr)
                status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
