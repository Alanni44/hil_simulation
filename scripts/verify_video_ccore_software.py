#!/usr/bin/env python3
"""本机 C 模型、视频回环和接收探针联调；不代表实体 HIL 验收。"""

import argparse
import hashlib
import json
from pathlib import Path
import select
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from scripts.verify_l013_rt_load import parse_rt_stats, process_snapshot
from video_injection.catalog import VideoCatalog


def run(video, output, seconds, poll_ms, inspect_sei=False, max_late_steps=0):
    if not 0 < seconds <= 60:
        raise ValueError("本机诊断时长须大于零且不超过 60 秒")
    if not 0.1 <= poll_ms <= 1000:
        raise ValueError("状态请求等待间隔须为 0.1 至 1000 毫秒")
    output.mkdir(parents=True, exist_ok=False)
    executable = ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt"
    contract = ROOT / "artifacts/z_mission/model/hil_contract.json"
    core = LocalCcore(executable, contract, fixture(ROOT / "docs/interfaces/baseline", 3), output)
    probe = None
    try:
        core.start()
        database = output / "catalog.sqlite"
        with VideoCatalog(database) as catalog:
            asset = catalog.register(video, operator="ccore-software-diagnostic")
            policy = catalog.add_policy(asset, run_id="ccore-software-diagnostic", model_version="local-generated-c",
                                        scene_version="diagnostic", trigger_kind="MANUAL", trigger_value=None,
                                        loop=True, operator="ccore-software-diagnostic")
        received, sent, comparison = output / "receiver.json", output / "sender.json", output / "comparison.json"
        probe_command = [sys.executable, "-u", "-m", "video_injection.receiver_probe_cli", "--bind",
                         "127.0.0.1", "--port", "0", "--seconds", str(seconds + 5), "--report",
                         str(received), "--decode-first"]
        if inspect_sei:
            probe_command.append("--inspect-sei")
        probe = subprocess.Popen(probe_command, cwd=ROOT, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        if not select.select([probe.stdout], [], [], 10)[0]:
            raise RuntimeError("接收探针未在时限内启动")
        listening = json.loads(probe.stdout.readline())
        if listening.get("status") != "LISTENING":
            raise RuntimeError("接收探针没有返回监听状态")
        command = (sys.executable, "-m", "video_injection.ccore_software_cli", "--db", str(database), "--policy",
                   policy, "--model-port", str(core.command_port), "--port", str(listening["port"]), "--seconds",
                   str(seconds), "--poll-ms", str(poll_ms), "--max-late-steps", str(max_late_steps),
                   "--manual", "--report", str(sent))
        model_before = process_snapshot(core.process.pid)
        sender_started_ns = time.monotonic_ns()
        sender_result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=seconds + 30)
        sender_finished_ns = time.monotonic_ns()
        model_after = process_snapshot(core.process.pid)
        _, probe_error = probe.communicate(timeout=seconds + 30)
        if probe.returncode:
            raise RuntimeError("接收探针失败：{}".format(probe_error.strip()))
        if not sent.is_file():
            raise RuntimeError("视频进程未生成报告：{}".format(sender_result.stderr.strip()))
        compared = subprocess.run((sys.executable, "-m", "video_injection.compare_probe_cli", "--sender", str(sent),
                                   "--receiver", str(received), "--output", str(comparison)), cwd=ROOT,
                                  capture_output=True, text=True, timeout=30)
        if compared.returncode:
            raise RuntimeError("收发报告对照失败：{}".format(compared.stderr.strip()))
        sender = json.loads(sent.read_text(encoding="utf-8"))
        receiver = json.loads(received.read_text(encoding="utf-8"))
        matched = json.loads(comparison.read_text(encoding="utf-8"))
        observations = {event["receipt_sha256"]: event for event in sender["events"]
                        if event["kind"] == "MODEL_STATUS_OBSERVED"}
        frames = [event for event in sender["events"] if event["kind"] == "LOCAL_UDP_SENT"]
        associated = 0
        for frame in frames:
            observation = observations.get(frame.get("model_receipt_sha256"))
            if observation is not None:
                raw = observation["receipt_utf8"].encode("utf-8")
                if (hashlib.sha256(raw).hexdigest() == observation["receipt_sha256"]
                        and json.loads(raw)["fields"]["sequence"] == frame["model_step"]):
                    associated += 1
        core.close()
        model_log = output / "ccore-runtime.log"
        result = {"format": "HIL_VIDEO_CCORE_SOFTWARE_DIAGNOSTIC_V1",
                  "scope": "LOCAL_CCORE_NONRT_ALLOWED_AND_UDP_LOOPBACK", "model_time_source": sender["model_time_source"],
                  "requested_seconds": seconds, "poll_wait_ms": poll_ms, "resource_sha256": asset,
                  "max_late_steps": max_late_steps,
                  "model_executable_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
                  "model_contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest(),
                  "model_log_sha256": hashlib.sha256(model_log.read_bytes()).hexdigest(),
                  "model_realtime_stats": parse_rt_stats(model_log),
                  "model_realtime_stats_scope": "WHOLE_PROCESS_INCLUDING_PREPARATION_AND_POSTRUN",
                  "model_process_before_sender": model_before, "model_process_after_sender": model_after,
                  "sender_process_start_ns": sender_started_ns, "sender_process_end_ns": sender_finished_ns,
                  "sender_exit_code": sender_result.returncode, "sender_error": sender_result.stderr.strip(),
                  "run_state": sender["state"], "summary": sender["summary"],
                  "frames_with_matching_model_receipt": associated,
                  "probe_packets": receiver["packets"], "probe_decode": receiver["decode"]["status"],
                  "probe_sei_status": receiver["sei"]["status"],
                  "probe_sei_frame_inspection": receiver["sei_frame_inspection"],
                  "comparison_counts": matched["counts"],
                  "comparison_content_match": sum(frame["rtp_content"] == "MATCH" for frame in matched["frames"]),
                  "comparison_sei_match": sum(frame["probe_sei"] == "MATCH" for frame in matched["frames"]),
                  "hardware_sync": "NOT_VERIFIED", "target_consumption": "NOT_VERIFIED",
                  "model_period_qualification": "NOT_VERIFIED"}
        with (output / "result.json").open("x", encoding="utf-8") as result_file:
            json.dump(result, result_file, ensure_ascii=False, indent=2)
            result_file.write("\n")
        return result
    finally:
        if probe is not None and probe.poll() is None:
            probe.terminate()
            probe.wait(timeout=5)
        core.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True, type=Path, help="已有 MP4")
    parser.add_argument("--output", required=True, type=Path, help="新建诊断目录")
    parser.add_argument("--seconds", type=float, default=10, help="视频观察时长，最多 60 秒")
    parser.add_argument("--poll-ms", type=float, default=1, help="状态请求间的等待时间，默认 1 毫秒")
    parser.add_argument("--max-late-steps", type=int, choices=(0, 1), default=0,
                        help="软件联调允许迟到的步数；不代表同步合格")
    parser.add_argument("--inspect-sei", action="store_true", help="在接收探针中逐帧检查 SEI")
    args = parser.parse_args()
    try:
        result = run(args.video.resolve(strict=True), args.output.resolve(), args.seconds, args.poll_ms,
                     args.inspect_sei, args.max_late_steps)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, "本机模型视频诊断失败：{}\n".format(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["sender_exit_code"] else 0


if __name__ == "__main__":
    sys.exit(main())
