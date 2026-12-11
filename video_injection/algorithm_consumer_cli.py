"""目标端 Python 算法接入：逐帧调用用户函数并记录结果。"""

import argparse
from contextlib import redirect_stdout
from copy import deepcopy
import importlib
import ipaddress
import json
from pathlib import Path
import socket
import sys
import time

from .target_receiver_cli import acknowledge_frame, receive_frame
from .result_channel import deliver_result


def _load_callable(spec, label):
    module_name, separator, function_name = spec.partition(":")
    if not separator or not module_name or not function_name:
        raise ValueError(label + "须为 Python模块:函数名")
    function = getattr(importlib.import_module(module_name), function_name)
    if not callable(function):
        raise ValueError(label + "不可调用")
    return function


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True, help="目标端本机 IPv4 监听地址")
    parser.add_argument("--port", required=True, type=int, help="TCP 监听端口，0 自动分配")
    parser.add_argument("--run-id", required=True, help="预期试验 ID")
    parser.add_argument("--processor", required=True, help="用户处理函数，格式为 Python模块:函数名")
    result_mode = parser.add_mutually_exclusive_group()
    result_mode.add_argument("--result-sink", help="可选：可信模型侧结果适配函数，格式为 Python模块:函数名")
    result_mode.add_argument("--result-port", type=int, help="可选：模型侧结果接收进程的本机 TCP 端口")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--frames", type=int, help="本次处理帧数")
    mode.add_argument("--until-eof", action="store_true", help="持续处理至接收适配器关闭连接")
    parser.add_argument("--timeout", type=float, default=30, help="接受连接及单次读取超时秒数")
    parser.add_argument("--report", required=True, type=Path, help="新建逐帧 JSONL 报告")
    args = parser.parse_args()
    try:
        address = ipaddress.ip_address(args.bind)
        if (address.version != 4 or not 0 <= args.port <= 65535 or not args.run_id.strip()
                or (args.frames is not None and args.frames < 1) or not 0 < args.timeout <= 3600
                or (args.result_port is not None and not 1 <= args.result_port <= 65535)):
            raise ValueError("监听地址、端口、试验 ID、帧数或超时无效")
        # 标准输出用于父进程读取状态，用户算法的普通输出写入错误日志。
        with redirect_stdout(sys.stderr):
            processor = _load_callable(args.processor, "处理函数")
            result_sink = _load_callable(args.result_sink, "结果适配函数") if args.result_sink else None
        with args.report.open("x", encoding="utf-8") as report, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind((str(address), args.port))
            server.listen(1)
            server.settimeout(args.timeout)
            print(json.dumps({"status": "LISTENING", "bind": server.getsockname()}), flush=True)
            connection, peer = server.accept()
            with connection:
                connection.settimeout(args.timeout)
                processed = 0
                while args.frames is None or processed < args.frames:
                    try:
                        header, pixels = receive_frame(connection, allow_eof=args.until_eof)
                    except EOFError:
                        if not processed:
                            raise ValueError("接收会话结束，未处理任何帧")
                        break
                    metadata = header["metadata"]
                    if (metadata.get("run_id") != args.run_id or header.get("pixel_format") != "yuv420p"
                            or header.get("width") != 1280 or header.get("height") != 720):
                        raise ValueError("帧试验 ID 或图像格式不匹配")
                    started = time.monotonic_ns()
                    with redirect_stdout(sys.stderr):
                        result = processor(deepcopy(header), pixels)
                    finished = time.monotonic_ns()
                    record = {"format": "HIL_VIDEO_ALGORITHM_RESULT_V1", "run_id": args.run_id,
                              "processor": args.processor, "frame_index": metadata["frame_index"],
                              "rtp_timestamp": header["rtp_timestamp"],
                              "decoded_pixels_sha256": header["decoded_pixels_sha256"],
                              "sei_json_sha256": header.get("sei_json_sha256"),
                              "metadata": metadata, "processor_result": result,
                              "processing_started_monotonic_ns": started,
                              "processing_finished_monotonic_ns": finished,
                              "peer": list(peer), "synchronization_qualified": False}
                    # 在调用可能有外部作用的适配器之前确认算法结果可记录。
                    json.dumps(record, ensure_ascii=False, allow_nan=False)
                    if result_sink is not None:
                        with redirect_stdout(sys.stderr):
                            sink_response = result_sink(deepcopy(record))
                        record["result_sink"] = args.result_sink
                        record["result_sink_status"] = "CALL_RETURNED"
                        record["result_sink_response"] = sink_response
                    elif args.result_port is not None:
                        deliver_result(record, args.result_port)
                        record["result_sink"] = "LOCAL_TCP:{}".format(args.result_port)
                        record["result_sink_status"] = "PEER_ACKNOWLEDGED"
                    report.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
                    report.flush()
                    acknowledge_frame(connection, header)
                    processed += 1
                print(json.dumps({"status": "FINISHED", "frames_processed": processed}), flush=True)
    except Exception as exc:
        print("目标算法接入失败：{}".format(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
