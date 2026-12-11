"""在模型运算机上启动视频接收与可信算法，保存同一次运行的报告。"""

import argparse
from collections import Counter
from contextlib import ExitStack
import ipaddress
import json
from pathlib import Path
import signal
import subprocess
import sys

from .ccore_algorithm_cli import _listen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True, help="接收视频的本机 IPv4")
    parser.add_argument("--port", required=True, type=int, help="RTP 端口，0 自动分配")
    parser.add_argument("--run-id", required=True, help="与发送策略一致的试验 ID")
    parser.add_argument("--processor", required=True, help="可信算法函数，模块:函数")
    parser.add_argument("--seconds", required=True, type=float, help="接收时长，最多 3500 秒")
    parser.add_argument("--decoder", choices=("process", "native57"), default="process")
    parser.add_argument("--queue-frames", type=int, choices=range(1, 9), default=1)
    parser.add_argument("--backup-source", help="可选备用 RTP 发送源 IPv4")
    results = parser.add_mutually_exclusive_group()
    results.add_argument("--result-sink", help="可选可信结果适配函数，模块:函数")
    results.add_argument("--result-port", type=int, help="可选本机模型侧结果接收端口")
    parser.add_argument("--output", type=Path, required=True, help="新建报告目录")
    args = parser.parse_args()
    try:
        if (ipaddress.ip_address(args.bind).version != 4 or not 0 <= args.port <= 65535
                or not args.run_id.strip() or not args.processor.strip() or not 0 < args.seconds <= 3500
                or (args.result_port is not None and not 1 <= args.result_port <= 65535)):
            raise ValueError("地址、端口、试验 ID、算法或运行时长无效")
        args.output.mkdir(parents=True, exist_ok=False)
        consumer = receiver = None
        def stop(_signum, _frame):
            if receiver is None:
                raise RuntimeError("接收进程启动时收到停止请求")
            if receiver.poll() is None:
                receiver.terminate()
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        with ExitStack() as files:
            algorithm_error = files.enter_context((args.output / "algorithm.stderr.log").open("x", encoding="utf-8"))
            receiver_error = files.enter_context((args.output / "receiver.stderr.log").open("x", encoding="utf-8"))
            try:
                command = [sys.executable, "-u", "-m", "video_injection.algorithm_consumer_cli",
                           "--bind", "127.0.0.1", "--port", "0", "--run-id", args.run_id,
                           "--processor", args.processor, "--until-eof", "--timeout", str(args.seconds + 20),
                           "--report", str(args.output / "algorithm.jsonl")]
                if args.result_sink is not None:
                    command.extend(("--result-sink", args.result_sink))
                if args.result_port is not None:
                    command.extend(("--result-port", str(args.result_port)))
                consumer = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=algorithm_error, text=True,
                                            start_new_session=True)
                sink = _listen(consumer, "目标算法")
                command = [sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", args.bind,
                           "--port", str(args.port), "--sink-host", sink[0], "--sink-port", str(sink[1]),
                           "--run-id", args.run_id, "--seconds", str(args.seconds), "--decoder", args.decoder,
                           "--queue-frames", str(args.queue_frames),
                           "--report", str(args.output / "receiver.json")]
                if args.backup_source is not None:
                    command.extend(("--backup-source", args.backup_source))
                receiver = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=receiver_error, text=True,
                                            start_new_session=True)
                address = _listen(receiver, "视频接收端")
                print(json.dumps({"status": "LISTENING", "bind": address, "run_id": args.run_id}), flush=True)
                receiver.communicate(timeout=args.seconds + 10)
                consumer.communicate(timeout=10)
                if receiver.returncode or consumer.returncode:
                    raise RuntimeError("接收或算法进程失败，请查看报告目录中的错误日志")
            finally:
                for process in (receiver, consumer):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        process.communicate(timeout=5)
        receiver_report = json.loads((args.output / "receiver.json").read_text(encoding="utf-8"))
        records = [json.loads(line) for line in (args.output / "algorithm.jsonl").read_text(encoding="utf-8").splitlines()]
        delivered = Counter(frame["sei_json_sha256"] for frame in receiver_report["frames"]
                            if frame["status"] == "PEER_BYTES_ACKNOWLEDGED")
        processed = Counter(record["sei_json_sha256"] for record in records)
        summary = {"format": "HIL_VIDEO_TARGET_ALGORITHM_V1", "run_id": args.run_id,
                   "bind": receiver_report["bind"], "rtp_source": receiver_report["rtp_source"],
                   "decoder": args.decoder, "processor": args.processor,
                   "received_and_acknowledged": sum(delivered.values()), "processed": len(records),
                   "matched_sei": sum((delivered & processed).values()),
                   "receiver_dropped_frames": receiver_report["dropped_frames"],
                   "end_reason": receiver_report["end_reason"],
                   "result_sink_calls_returned": sum(r.get("result_sink_status") == "CALL_RETURNED" for r in records),
                   "result_peer_acknowledged": sum(r.get("result_sink_status") == "PEER_ACKNOWLEDGED" for r in records),
                   "status": "RECEIVED_FRAMES_PROCESSED" if delivered and delivered == processed
                             and not receiver_report["dropped_frames"] else "INCOMPLETE",
                   "sender_completeness": "NOT_VERIFIED", "hardware_sync": "NOT_VERIFIED",
                   "algorithm_correctness": "NOT_VERIFIED", "model_application": "NOT_VERIFIED"}
        with (args.output / "summary.json").open("x", encoding="utf-8") as output:
            json.dump(summary, output, ensure_ascii=False, indent=2)
            output.write("\n")
        print(json.dumps(summary, ensure_ascii=False))
        return 0 if summary["status"] == "RECEIVED_FRAMES_PROCESSED" else 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, "目标算法接入失败：{}\n".format(exc))


if __name__ == "__main__":
    sys.exit(main())
