"""经 SSH 将本机真实模型观察步号送到注入机文件回放；不认证跨机同步。"""

import argparse
import hashlib
import ipaddress
import json
from pathlib import Path, PurePosixPath
import re
import select
import shlex
import signal
import subprocess
import sys
import time

from .model_clock import CcoreModelClock


def _interrupt(_signum, _frame):
    raise KeyboardInterrupt


def inspect_model_contract(clock, path, *, require_digest=False):
    """只核对模型名称、1 ms 步长及自报摘要，不假定飞行器或状态格式。"""
    raw = Path(path).read_bytes()
    contract = json.loads(raw)
    try:
        name = contract['model_name']
        step = contract['execution']['step_s']
    except (KeyError, TypeError) as exc:
        raise ValueError('模型契约缺少名称或步长') from exc
    if type(name) is not str or not name.strip() or step != 0.001:
        raise ValueError('模型契约名称无效或步长不是 1 ms')
    expected = hashlib.sha256(raw).hexdigest()
    actual_name, revision = clock.configuration()
    sample = clock.read()
    if actual_name != name or sample.model_revision != revision:
        raise ValueError('模型名称或配置版本与契约不一致')
    if require_digest and sample.model_contract_sha256 is None:
        raise ValueError('模型未报告构建契约摘要，严格模式拒绝启动')
    if sample.model_contract_sha256 is not None and sample.model_contract_sha256 != expected:
        raise ValueError('模型构建契约摘要不匹配')
    return name, revision, sample.model_contract_sha256, expected


def drive_receiver(clock, process, *, seconds, poll_ms, model_identity=None):
    """注入端准备好后逐次请求新状态；不预填队列、不预测未来步号。"""
    deadline = None
    count = repeated = skipped = max_step_gap = total_query_ns = max_query_ns = 0
    previous_step = None
    previous_request_ns = None
    cycle_count = total_cycle_ns = max_cycle_ns = 0
    while True:
        if not select.select([process.stdout], [], [], 15)[0]:
            raise RuntimeError("注入端准备或状态请求超时")
        line = process.stdout.readline()
        if not line:
            raise RuntimeError("注入端提前断开，请检查远端日志与报告")
        message = json.loads(line)
        if message == {"kind": "DONE"}:
            break
        if message != {"kind": "NEED_STATUS"}:
            raise ValueError("注入端状态请求无效")
        request_ns = time.monotonic_ns()
        if previous_request_ns is not None:
            cycle_ns = request_ns - previous_request_ns
            cycle_count += 1
            total_cycle_ns += cycle_ns
            max_cycle_ns = max(max_cycle_ns, cycle_ns)
        if deadline is None:
            deadline = time.monotonic() + seconds
        if time.monotonic() >= deadline:
            process.stdin.write('{"kind":"END"}\n')
            process.stdin.flush()
            continue
        previous_request_ns = request_ns
        sample = clock.read()
        if model_identity is not None and (sample.model_revision != model_identity[1] or
                                            sample.model_contract_sha256 != model_identity[2]):
            raise RuntimeError('模型配置版本或自报契约摘要发生变化，停止文件视频回放')
        count += 1
        total_query_ns += sample.round_trip_ns
        max_query_ns = max(max_query_ns, sample.round_trip_ns)
        if previous_step is not None:
            gap = sample.model_step - previous_step
            repeated += gap == 0
            skipped += gap > 1
            max_step_gap = max(max_step_gap, gap)
        previous_step = sample.model_step
        item = {"kind": "STATUS", "receipt_utf8": sample.receipt.decode("utf-8"),
                "receipt_sha256": hashlib.sha256(sample.receipt).hexdigest()}
        process.stdin.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
        process.stdin.flush()
        time.sleep(poll_ms / 1000)
    process.stdin.close()
    print(json.dumps({"kind": "MODEL_POLL_DIAGNOSTICS", "samples": count,
                      "repeated_steps": repeated, "step_gaps_over_one": skipped,
                      "max_step_gap": max_step_gap, "query_mean_ns": total_query_ns // count if count else None,
                      "query_max_ns": max_query_ns if count else None,
                      "request_cycle_samples": cycle_count,
                      "request_cycle_mean_ns": total_cycle_ns // cycle_count if cycle_count else None,
                      "request_cycle_max_ns": max_cycle_ns if cycle_count else None,
                      "request_cycle_scope": "LOCAL_OBSERVED_SSH_CYCLE_INCLUDES_WAIT_AND_REMOTE_PROCESSING",
                      "scope": "LOCAL_CCORE_QUERY_ONLY_NOT_CROSS_MACHINE_SYNCHRONIZATION"}),
          file=sys.stderr, flush=True)
    return process.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-target", required=True)
    parser.add_argument("--control-socket")
    parser.add_argument("--remote-dir", required=True)
    parser.add_argument("--remote-python", required=True)
    parser.add_argument("--remote-db", required=True)
    parser.add_argument("--remote-report", required=True)
    parser.add_argument("--policy", required=True)
    parser.add_argument("--model-port", type=int, required=True)
    parser.add_argument("--clock-only", action="store_true", help="使用支持该功能的候选核心轻量时钟查询")
    parser.add_argument("--include-model-observation", action="store_true", help="将模型状态观察加入未加密的视频 SEI")
    parser.add_argument("--model-contract", help="可选：本机模型契约 JSON 绝对路径")
    parser.add_argument("--require-contract-digest", action="store_true", help="要求模型报告匹配的契约摘要")
    parser.add_argument("--destination", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--interface", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--poll-ms", type=float, default=1)
    parser.add_argument("--max-late-steps", type=int, choices=(0, 1), default=0)
    parser.add_argument("--trigger-bind", help="可选：注入机外部触发监听 IPv4")
    parser.add_argument("--trigger-port", type=int)
    parser.add_argument("--trigger-key", help="注入机密钥文件绝对路径")
    parser.add_argument("--trigger-client")
    parser.add_argument("--trigger-transport", choices=("udp", "tcp"), default="udp")
    trigger = parser.add_mutually_exclusive_group()
    trigger.add_argument("--manual", action="store_true")
    trigger.add_argument("--event")
    parser.add_argument("--acknowledge-network", action="store_true", help="确认非同步诊断和未加密 RTP 网络发送")
    args = parser.parse_args()
    if (not args.acknowledge_network or not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", args.ssh_target)
            or not all(PurePosixPath(value).is_absolute() for value in
                       (args.remote_dir, args.remote_python, args.remote_db, args.remote_report))
            or not 1 <= args.port <= 65535 or not 0 < args.seconds <= 3600 or not 0.1 <= args.poll_ms <= 1000
            or not args.policy.strip() or not args.interface.strip()):
        parser.error("路径、网络参数、观察时长或确认标志无效")
    if ((args.model_contract is not None and not Path(args.model_contract).is_absolute()) or
            (args.require_contract_digest and not args.model_contract) or
            (args.clock_only and args.include_model_observation)):
        parser.error("模型契约须使用本机绝对路径；严格核验需要契约，轻量时钟不能携带完整模型状态")
    options = (args.trigger_bind, args.trigger_port, args.trigger_key, args.trigger_client)
    external = any(value is not None for value in options)
    if (external and (any(value is None for value in options) or not 0 <= args.trigger_port <= 65535
                      or not PurePosixPath(args.trigger_key).is_absolute() or not args.trigger_client.strip()
                      or args.manual)):
        parser.error("外部触发需要完整监听配置，不能与启动即手动触发同时使用")
    try:
        if any(ipaddress.ip_address(value).version != 4 for value in (args.source, args.destination)):
            raise ValueError("网络地址须为 IPv4")
        if external:
            address = ipaddress.ip_address(args.trigger_bind)
            if address.version != 4 or address.is_unspecified or address.is_multicast:
                raise ValueError("触发监听须指定具体 IPv4 地址")
        clock = CcoreModelClock(("127.0.0.1", args.model_port), clock_only=args.clock_only)
        identity = None
        if args.model_contract:
            identity = inspect_model_contract(clock, args.model_contract, require_digest=args.require_contract_digest)
            print("文件视频模型契约：{}，配置版本 {}，摘要{}；不认证同步".format(
                identity[0], identity[1], '匹配' if identity[2] else '未报告'), file=sys.stderr, flush=True)
        command = [args.remote_python, "-m", "video_injection.ssh_file_receiver_cli", "--db", args.remote_db,
                   "--policy", args.policy, "--destination", args.destination, "--source", args.source,
                   "--interface", args.interface, "--port", str(args.port), "--report", args.remote_report,
                   "--max-late-steps", str(args.max_late_steps)]
        if args.include_model_observation:
            command.append("--include-model-observation")
        if external:
            for key, value in (("--trigger-bind", args.trigger_bind), ("--trigger-port", args.trigger_port),
                               ("--trigger-key", args.trigger_key), ("--trigger-client", args.trigger_client),
                               ("--trigger-transport", args.trigger_transport)):
                command.extend((key, str(value)))
            if args.event is not None:
                command.extend(("--expected-event", args.event))
        elif args.manual:
            command.append("--manual")
        if not external and args.event is not None:
            command.extend(("--event", args.event))
        remote = "cd {} && exec {}".format(shlex.quote(args.remote_dir), shlex.join(command))
        ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
               "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"]
        if args.control_socket:
            ssh.extend(("-S", args.control_socket))
        ssh.extend((args.ssh_target, remote))
        print("仅非同步诊断：SSH 传递真实模型观察，RTP 未加密；远端报告：{}".format(args.remote_report),
              file=sys.stderr, flush=True)
        previous = signal.signal(signal.SIGTERM, _interrupt)
        process = None
        try:
            process = subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
            code = drive_receiver(clock, process, seconds=args.seconds, poll_ms=args.poll_ms, model_identity=identity)
            if code:
                raise RuntimeError("注入端退出码 {}".format(code))
        finally:
            if process is not None:
                if not process.stdin.closed:
                    process.stdin.close()
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                process.stdout.close()
            signal.signal(signal.SIGTERM, previous)
    except KeyboardInterrupt:
        print("已中断；远端进程和报告须核查", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print("文件视频跨机观察联调失败：{}".format(exc), file=sys.stderr)
        return 1
    print("两端已结束；不证明目标消费、模型时间同步或实时性。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
