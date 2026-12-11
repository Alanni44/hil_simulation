"""本机模型状态、文件视频和用户算法的端到端软件联调入口。"""

import argparse
from collections import Counter
from contextlib import ExitStack
import json
from pathlib import Path
import select
import signal
import subprocess
import sys

from .catalog import VideoCatalog


def _listen(process, label, *, status_key="status", address_key="bind", timeout=10):
    if not select.select([process.stdout], [], [], timeout)[0]:
        raise RuntimeError(label + "未在时限内就绪")
    line = process.stdout.readline()
    try:
        message = json.loads(line)
        if message[status_key] != "LISTENING":
            raise ValueError("状态不是 LISTENING")
        return message[address_key]
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(label + "启动失败，请查看错误日志") from exc


def run(db, policy_id, model_port, processor, seconds, poll_ms, output, *, decoder="process", max_late_steps=0,
        event=None, trigger_key=None, trigger_client=None, trigger_port=0, trigger_transport="udp", result_sink=None,
        result_port=None, enable_external_stop=False):
    if not db.is_file() or not 1 <= model_port <= 65535 or not 0 < seconds <= 60 or not 0.1 <= poll_ms <= 1000:
        raise ValueError("目录、模型端口、时长或轮询间隔无效")
    with VideoCatalog(db) as catalog:
        policy = catalog.get_policy(policy_id)
        external = trigger_key is not None or trigger_client is not None
        if enable_external_stop and not external:
            raise ValueError("外部停止需要外部触发密钥和客户端")
        if not external and (trigger_port != 0 or trigger_transport != "udp"):
            raise ValueError("指定外部触发端口或传输方式时必须提供密钥和客户端")
        if external:
            if trigger_key is None or not trigger_client or event is not None or policy["trigger_kind"] == "MODEL_STEP":
                raise ValueError("外部触发需要密钥和客户端，仅支持手动或事件策略，不能同时提供模拟事件")
            if not 0 <= trigger_port <= 65535:
                raise ValueError("外部触发端口无效")
            trigger_args = ["--trigger-bind", "127.0.0.1", "--trigger-port", str(trigger_port),
                            "--trigger-key", str(trigger_key), "--trigger-client", trigger_client,
                            "--trigger-transport", trigger_transport]
            if enable_external_stop:
                trigger_args.append("--enable-external-stop")
        elif policy["trigger_kind"] == "EVENT":
            if event != policy["trigger_value"]:
                raise ValueError("事件策略需要提供匹配的模拟事件")
            trigger_args = ["--event", event]
        else:
            if event is not None:
                raise ValueError("模拟事件只能用于事件策略")
            trigger_args = ["--manual"] if policy["trigger_kind"] == "MANUAL" else []
        catalog.load_asset(policy["asset_id"])
    output.mkdir(parents=True, exist_ok=False)
    consumer = receiver = sender = None
    with ExitStack() as files:
        consumer_error = files.enter_context((output / "algorithm.stderr.log").open("x", encoding="utf-8"))
        receiver_error = files.enter_context((output / "receiver.stderr.log").open("x", encoding="utf-8"))
        sender_error = files.enter_context((output / "sender.stderr.log").open("x", encoding="utf-8"))
        try:
            consumer_command = [sys.executable, "-u", "-m", "video_injection.algorithm_consumer_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--run-id", policy["run_id"], "--processor", processor, "--until-eof",
                 "--timeout", str(seconds + 30), "--report", str(output / "algorithm.jsonl")]
            if result_sink is not None:
                consumer_command.extend(("--result-sink", result_sink))
            if result_port is not None:
                consumer_command.extend(("--result-port", str(result_port)))
            consumer = subprocess.Popen(
                consumer_command,
                stdout=subprocess.PIPE, stderr=consumer_error, text=True)
            address = _listen(consumer, "目标算法")
            receiver = subprocess.Popen(
                (sys.executable, "-u", "-m", "video_injection.target_receiver_cli", "--bind", "127.0.0.1",
                 "--port", "0", "--sink-host", address[0], "--sink-port", str(address[1]),
                 "--run-id", policy["run_id"], "--seconds", str(seconds + 15), "--report",
                 str(output / "receiver.json"), "--decoder", decoder), stdout=subprocess.PIPE, stderr=receiver_error, text=True)
            address = _listen(receiver, "视频接收端")
            sender = subprocess.Popen(
                [sys.executable, "-m", "video_injection.ccore_software_cli", "--db", str(db), "--policy", policy_id,
                 "--model-port", str(model_port), "--port", str(address[1]), "--seconds", str(seconds),
                 "--poll-ms", str(poll_ms), "--max-late-steps", str(max_late_steps),
                 "--report", str(output / "sender.json")] + trigger_args,
                stdout=subprocess.PIPE if external else subprocess.DEVNULL, stderr=sender_error, text=True)
            if external:
                trigger_address = _listen(sender, "外部触发服务", status_key="external_trigger",
                                          address_key="address", timeout=15)
                print(json.dumps({"external_trigger": "LISTENING", "address": trigger_address,
                                  "transport": trigger_transport, "run_id": policy["run_id"]}), flush=True)
            sender.communicate(timeout=seconds + 20)
            if sender.returncode:
                raise RuntimeError("视频发送失败，请查看 sender.stderr.log 和 sender.json")
            receiver.communicate(timeout=seconds + 20)
            consumer.communicate(timeout=10)
            if receiver.returncode or consumer.returncode:
                raise RuntimeError("接收端或算法处理失败，请查看接收报告及错误日志")
        finally:
            for process in (sender, receiver, consumer):
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)
        sender_report = json.loads((output / "sender.json").read_text(encoding="utf-8"))
        receiver_report = json.loads((output / "receiver.json").read_text(encoding="utf-8"))
        results = [json.loads(line) for line in (output / "algorithm.jsonl").read_text(encoding="utf-8").splitlines()]
        sent = [event for event in sender_report["events"] if event["kind"] == "LOCAL_UDP_SENT"]
        sent_hashes = Counter(event["sei_json_sha256"] for event in sent)
        consumed_hashes = Counter(record["sei_json_sha256"] for record in results)
        matched = sum((sent_hashes & consumed_hashes).values())
        sender_summary = sender_report["summary"]
        source_complete = None if policy["loop"] else sender_report["state"] == "COMPLETED"
        complete = (bool(sent) and sent_hashes == consumed_hashes and receiver_report["dropped_frames"] == 0
                    and not sender_summary["frames_late_dropped"] and not sender_summary["frames_not_ready"]
                    and source_complete is not False)
        observed_states = [record["metadata"].get("flight_state") or record["metadata"].get("observed_flight_state", {})
                           for record in results]
        summary = {"format": "HIL_VIDEO_CCORE_ALGORITHM_SOFTWARE_V1", "created_utc": sender_report["created_utc"],
                   "run_id": policy["run_id"],
                   "policy_id": policy_id, "resource_sha256": policy["asset_id"], "processor": processor,
                   "result_sink": result_sink, "result_port": result_port,
                   "trigger_kind": policy["trigger_kind"], "simulated_event": event,
                   "trigger_source": "EXTERNAL_" + trigger_transport.upper() if external else "LOCAL_STARTUP_OR_STEP",
                   "decoder": receiver_report["decoder"], "max_late_steps": sender_report["max_late_steps"],
                   "declared_model_version": policy["model_version"], "declared_scene_version": policy["scene_version"],
                   "observed_model_revisions": list(dict.fromkeys(state.get("model_revision") for state in observed_states)),
                   "observed_model_contract_sha256": list(dict.fromkeys(
                       state.get("model_contract_sha256") for state in observed_states)),
                   "frames_with_exact_step_flight_state": sum("flight_state" in record["metadata"] for record in results),
                   "frames_with_late_observed_flight_state": sum("observed_flight_state" in record["metadata"] for record in results),
                   "frames_sent": len(sent), "frames_processed": len(results), "matched_sei": matched,
                   "result_sink_calls_returned": sum(record.get("result_sink_status") == "CALL_RETURNED"
                                                     for record in results),
                   "result_peer_acknowledged": sum(record.get("result_sink_status") == "PEER_ACKNOWLEDGED"
                                                   for record in results),
                   "source_playback_complete": source_complete,
                   "sender_state": sender_report["state"], "sender_summary": sender_report["summary"],
                   "receiver_dropped_frames": receiver_report["dropped_frames"],
                   "status": "ALL_SENT_FRAMES_PROCESSED" if complete else "INCOMPLETE",
                   "model_clock": "LOCAL_CCORE_STATUS_UNQUALIFIED", "hardware_sync": "NOT_VERIFIED",
                   "algorithm_correctness": "NOT_VERIFIED", "model_realtime": "NOT_VERIFIED"}
        with (output / "summary.json").open("x", encoding="utf-8") as report:
            json.dump(summary, report, ensure_ascii=False, indent=2)
            report.write("\n")
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="已有视频目录")
    parser.add_argument("--policy", required=True, help="视频策略 ID")
    parser.add_argument("--model-port", required=True, type=int, help="已运行的同机 C 模型管理端口")
    parser.add_argument("--processor", required=True, help="可信算法函数，模块名:函数名")
    result_mode = parser.add_mutually_exclusive_group()
    result_mode.add_argument("--result-sink", help="可选：可信模型侧结果适配函数，模块名:函数名")
    result_mode.add_argument("--result-port", type=int, help="可选：模型侧本机结果接收 TCP 端口")
    parser.add_argument("--seconds", type=float, default=5, help="最长发送时间，最多 60 秒")
    parser.add_argument("--poll-ms", type=float, default=1, help="模型状态轮询间隔")
    parser.add_argument("--decoder", choices=("process", "native57"), default="process",
                        help="逐帧 FFmpeg 子进程或持续 FFmpeg 3.x 解码库")
    parser.add_argument("--max-late-steps", type=int, choices=(0, 1), default=0,
                        help="允许观察步号比计划步号迟到 0 或 1 步；默认不允许")
    parser.add_argument("--event", help="用于事件策略的人工模拟事件，不是模型或外部真实事件")
    parser.add_argument("--trigger-key", type=Path, help="启用本机外部触发，至少 32 字节的密钥文件")
    parser.add_argument("--trigger-client", help="本机外部触发的客户端身份")
    parser.add_argument("--trigger-port", type=int, default=0, help="本机外部触发端口，0 自动分配")
    parser.add_argument("--trigger-transport", choices=("udp", "tcp"), default="udp")
    parser.add_argument("--enable-external-stop", action="store_true", help="允许外部停止视频发送，不停止模型")
    parser.add_argument("--output", required=True, type=Path, help="新建报告目录")
    args = parser.parse_args()
    def stop(_signum, _frame):
        raise RuntimeError("联调进程收到停止请求")
    signal.signal(signal.SIGTERM, stop)
    try:
        summary = run(args.db.resolve(), args.policy, args.model_port, args.processor, args.seconds,
                      args.poll_ms, args.output.resolve(), decoder=args.decoder, max_late_steps=args.max_late_steps,
                      event=args.event, trigger_key=args.trigger_key, trigger_client=args.trigger_client,
                      trigger_port=args.trigger_port, trigger_transport=args.trigger_transport, result_sink=args.result_sink,
                      result_port=args.result_port, enable_external_stop=args.enable_external_stop)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, "本机端到端联调失败：{}\n".format(exc))
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["status"] == "ALL_SENT_FRAMES_PROCESSED" else 1


if __name__ == "__main__":
    sys.exit(main())
