"""隔离运行候选 C 模型，观察视频时钟查询负载下的核心调度；不验收硬件。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time

from scripts.verify_l004_model_boundary import Core, configuration, configure_and_start
from scripts.verify_l007_canplayer_session_vcan import fixture
from video_injection.model_clock import CcoreModelClock, ModelClockError


ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(("127.0.0.1", 0))
        return peer.getsockname()[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", type=Path, required=True, help="独立候选核心，不替换现场程序")
    parser.add_argument("--contract", type=Path, default=ROOT / "artifacts/z_mission/model/hil_contract.json")
    parser.add_argument("--output", type=Path, required=True, help="必须不存在的新证据目录")
    parser.add_argument("--seconds", type=float, default=5)
    parser.add_argument("--poll-ms", type=float, default=1)
    parser.add_argument("--clock-only", action="store_true")
    parser.add_argument("--allow-nonrt", action="store_true", help="仅非实时诊断；结果不能用于实时验收")
    args = parser.parse_args()
    if not args.executable.is_file() or not args.contract.is_file() or not 0 < args.seconds <= 60 or not 0.1 <= args.poll_ms <= 1000:
        parser.error("候选程序、契约、时长或查询间隔无效")
    args.output.mkdir(parents=True, exist_ok=False)
    log_path = args.output / "ccore-runtime.log"
    ports = [free_port() for _ in range(4)]
    environment = dict(os.environ, HIL_UDP_CMD_PORT=str(ports[0]), HIL_UDP_STATUS_PORT=str(ports[1]),
                       HIL_UDP_SENSOR_PORT=str(ports[2]), HIL_V3_TCP_PORT=str(ports[3]))
    environment.pop("HIL_ALLOW_NONRT", None)
    if args.allow_nonrt:
        environment["HIL_ALLOW_NONRT"] = "1"
    process = None
    errors, samples, total_ns, maximum_ns = [], 0, 0, 0
    model_name = None
    try:
        contract = json.loads(args.contract.read_text(encoding="utf-8"))
        if not isinstance(contract, dict) or not isinstance(contract.get("model_name"), str) or not contract["model_name"].strip():
            raise ValueError("模型契约必须包含非空 model_name")
        model_name = contract["model_name"]
        with log_path.open("xb") as log:
            process = subprocess.Popen([str(args.executable.resolve())], cwd=str(ROOT), env=environment,
                                       stdout=log, stderr=subprocess.STDOUT)
        client = Core(("127.0.0.1", ports[0]))
        deadline = time.monotonic() + 5
        while True:
            if process.poll() is not None:
                raise RuntimeError("候选核心启动失败；请检查核心日志及实时权限")
            try:
                if client.status().get("accepted"):
                    break
            except (OSError, TimeoutError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("候选核心就绪超时")
        configure_and_start(client, configuration(model_name, contract, fixture(ROOT / "docs/interfaces/baseline", 3)))
        clock = CcoreModelClock(("127.0.0.1", ports[0]), clock_only=args.clock_only)
        deadline = time.monotonic() + args.seconds
        while time.monotonic() < deadline:
            try:
                sample = clock.read()
                samples += 1
                total_ns += sample.round_trip_ns
                maximum_ns = max(maximum_ns, sample.round_trip_ns)
            except ModelClockError as exc:
                errors.append(str(exc))
                break
            time.sleep(args.poll_ms / 1000)
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        errors.append(str(exc))
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    stats = re.findall(r"\[HIL\] realtime samples=(\d+) p99_abs_lateness_ns=(\d+) max_abs_lateness_ns=(\d+) over_250us=(\d+) non_realtime=(\d+)", log_text)
    numbers = [int(value) for value in stats[-1]] if stats else None
    report = {"format": "HIL_VIDEO_CLOCK_LOAD_DIAGNOSTIC_V1", "executable": str(args.executable.resolve()),
              "executable_sha256": hashlib.sha256(args.executable.read_bytes()).hexdigest(),
              "model_name": model_name,
              "duration_s_requested": args.seconds, "poll_ms": args.poll_ms, "clock_only": args.clock_only,
              "samples": samples, "query_mean_ns": total_ns // samples if samples else None,
              "query_max_ns": maximum_ns if samples else None, "errors": errors,
              "core_stats": None if numbers is None else dict(zip(("samples", "p99_abs_lateness_ns",
                  "max_abs_lateness_ns", "over_250us", "non_realtime"), numbers)),
              "status": "DIAGNOSTIC_ONLY" if not errors and numbers and numbers[-1] == 0 else "NOT_QUALIFIED",
              "hardware_sync": "NOT_VERIFIED", "end_to_end_video": "NOT_VERIFIED",
              "production_realtime_acceptance": "NOT_VERIFIED"}
    with (args.output / "result.json").open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
        output.write("\n")
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["status"] == "DIAGNOSTIC_ONLY" else 1


if __name__ == "__main__":
    raise SystemExit(main())
