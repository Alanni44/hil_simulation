"""只读 C 模型并向两路异步 8N1 串口发送草案；不是同步 RS422 板卡驱动。"""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import sys
import termios
import time

from .model_clock import CcoreModelClock, ModelClockError
from .model_state_profile import Motion13Profile
from .rs422_draft import STATE_FRAME_LENGTH, SerialDraftPort, SyncFrame, encode_frame, wire_budget


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-port", required=True, type=int, help="本机 C 模型状态端口")
    parser.add_argument("--primary", required=True, help="草案主路串口设备")
    parser.add_argument("--secondary", required=True, help="草案备用路串口设备")
    parser.add_argument("--baud", required=True, type=int, help="两路共用 8N1 波特率")
    parser.add_argument("--epoch", required=True, type=int, help="本次试验由操作者指定的无符号 32 位代次")
    parser.add_argument("--flight-state", action="store_true", help="发送 V2 帧，携带 13 项模型状态；对端须支持 V2")
    parser.add_argument("--contract", type=Path, help="V2 飞参必需：与运行模型对应的契约 JSON")
    parser.add_argument("--poll-ms", required=True, type=float, help="状态请求之间的最短等待时间")
    parser.add_argument("--seconds", required=True, type=float, help="最长运行时间")
    parser.add_argument("--report", required=True, type=Path, help="新建 JSONL 报告，不覆盖")
    args = parser.parse_args()
    if not 0 <= args.epoch <= 0xffffffff or not 0.1 <= args.poll_ms <= 1000 or not 0 < args.seconds <= 3600:
        parser.error("代次、轮询间隔或运行时长无效")
    if (args.contract is None) != (not args.flight_state):
        parser.error("V2 飞参须同时指定 --flight-state 与 --contract")
    try:
        profile = Motion13Profile.load(args.contract) if args.flight_state else None
        budget = wire_budget(args.baud, int(args.poll_ms * 1000),
                             frame_bytes=STATE_FRAME_LENGTH if args.flight_state else 32)
        if budget["ideal_capacity"] == "INSUFFICIENT":
            raise ValueError("草案帧理想串行时间超过最短发送间隔")
        if os.path.samefile(args.primary, args.secondary):
            raise ValueError("主路和备用路不能是同一设备")
        clock = CcoreModelClock(("127.0.0.1", args.model_port))
        if profile is not None:
            configured_model, configured_revision = clock.configuration()
            if configured_model != profile.model_name:
                raise ValueError("模型契约名称与 C 核心已应用模型不一致")
            initial = clock.read()
            if initial.model_revision != configured_revision:
                raise ValueError("模型配置版本发生变化")
            if initial.model_contract_sha256 is not None and initial.model_contract_sha256 != profile.contract_sha256:
                raise ValueError("模型契约摘要与 C 核心构建时契约不一致")
        with args.report.open("x", encoding="utf-8") as report:
            def record(event):
                report.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
                report.flush()
            try:
                with ExitStack() as stack:
                    ports = [("primary", stack.enter_context(SerialDraftPort(args.primary, baud=args.baud, direction="output"))),
                             ("secondary", stack.enter_context(SerialDraftPort(args.secondary, baud=args.baud, direction="output")))]
                    record({"kind": "STARTED", "epoch": args.epoch, "primary": args.primary,
                            "secondary": args.secondary, "wire_budget": budget, "synchronization_qualified": False,
                            "serial_mode": "ASYNC_8N1", "synchronous_rs422_adapter": "NOT_IMPLEMENTED",
                            "model_profile": None if profile is None else {"model_name": profile.model_name,
                                "vehicle_kind": profile.vehicle_kind, "contract_sha256": profile.contract_sha256,
                                "model_revision": configured_revision,
                                "contract_content_binding": "MATCHES_REPORTED_BUILD_DIGEST" if initial.model_contract_sha256
                                else "NOT_VERIFIED"}})
                    print(json.dumps({"status": "SENDING_DRAFT", "synchronization_qualified": False}), flush=True)
                    deadline = time.monotonic() + args.seconds
                    revision = configured_revision if profile is not None else None
                    while time.monotonic() < deadline:
                        sample = clock.read()
                        if sample.lifecycle not in ("RUNNING", "PAUSED"):
                            raise RuntimeError("模型不处于 RUNNING 或 PAUSED，停止发送")
                        if revision is not None and sample.model_revision != revision:
                            raise RuntimeError("模型版本发生变化，停止旧代次发送")
                        if profile is not None and sample.model_contract_sha256 != initial.model_contract_sha256:
                            raise RuntimeError("模型构建契约摘要发生变化，停止旧代次发送")
                        revision = sample.model_revision
                        values = profile.project(sample.model_state) if profile is not None else None
                        frame = encode_frame(SyncFrame(args.epoch, sample.model_step,
                                                       sample.model_step * 1_000_000, sample.lifecycle, values))
                        receipt_sha = hashlib.sha256(sample.receipt).hexdigest()
                        record({"kind": "MODEL_OBSERVATION", "model_step": sample.model_step,
                                "lifecycle": sample.lifecycle, "model_revision": revision,
                                "request_started_ns": sample.request_started_ns,
                                "response_received_ns": sample.response_received_ns,
                                "receipt_sha256": receipt_sha, "receipt_utf8": sample.receipt.decode("utf-8")})
                        for name, port in ports:
                            port.write_frame(frame, timeout=0.2)
                            record({"kind": "DRIVER_WRITE", "channel": name, "model_step": sample.model_step,
                                    "lifecycle": sample.lifecycle, "receipt_sha256": receipt_sha,
                                    "write_finished_ns": time.monotonic_ns(), "bytes": len(frame)})
                        time.sleep(args.poll_ms / 1000)
                record({"kind": "STOPPED", "synchronization_qualified": False})
            except Exception as exc:
                record({"kind": "FAULT", "detail": str(exc), "synchronization_qualified": False})
                raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, ModelClockError, termios.error) as exc:
        print("模型侧串口草案发送失败：{}".format(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
