"""用已有策略执行一次本机收发自检，不代表实体注入或验收。"""

import argparse
import json
from pathlib import Path
import select
import subprocess
import sys
import time

from .catalog import VideoCatalog
from .compare_probe_cli import compare


def run_check(database, policy_id, seconds, directory):
    if type(seconds) not in (int, float) or not 0 < seconds <= 5:
        raise ValueError("一键自检时间必须大于零且不超过 5 秒")
    with VideoCatalog(database) as catalog:
        policy = catalog.get_policy(policy_id)
    directory = Path(directory)
    directory.mkdir(exist_ok=False)
    sender_path, receiver_path = directory / "sender.json", directory / "receiver.json"
    probe = subprocess.Popen(
        (sys.executable, "-u", "-m", "video_injection.receiver_probe_cli", "--bind", "127.0.0.1", "--port", "0",
         "--seconds", "60", "--report", str(receiver_path), "--decode-first", "--inspect-sei", "--control-stdin"),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        if not select.select([probe.stdout], [], [], 10)[0]:
            raise RuntimeError("本机接收探针未在时限内启动")
        ready = json.loads(probe.stdout.readline())
        if ready.get("status") != "LISTENING":
            raise RuntimeError("本机接收探针启动失败")
        start_step = policy["trigger_value"] if policy["trigger_kind"] == "MODEL_STEP" else 0
        command = [sys.executable, "-m", "video_injection.software_cli", "--db", str(database),
                   "--policy", policy_id, "--port", str(ready["port"]), "--report", str(sender_path),
                   "--seconds", str(seconds), "--start-step", str(start_step)]
        if policy["trigger_kind"] == "MANUAL":
            command.append("--manual")
        elif policy["trigger_kind"] == "EVENT":
            command.extend(("--event", policy["trigger_value"]))
        sender = subprocess.run(command, capture_output=True, text=True, timeout=35)
        time.sleep(0.1)  # 给本机接收线程处理已经发送的数据报。
        _, probe_error = probe.communicate(input="STOP\n", timeout=25)
        if probe.returncode:
            raise RuntimeError("本机接收探针失败：" + probe_error.strip())
        if not sender_path.is_file():
            raise RuntimeError("发送试验未生成报告：" + sender.stderr.strip())
        sent = json.loads(sender_path.read_text(encoding="utf-8"))
        received = json.loads(receiver_path.read_text(encoding="utf-8"))
        comparison = compare(sent, received)
        with (directory / "comparison.json").open("x", encoding="utf-8") as output:
            json.dump(comparison, output, ensure_ascii=False, indent=2)
            output.write("\n")
        frames = comparison["frames"]
        matched = sum(item["status"] == "PACKET_BOUNDARIES_MATCH" and item["rtp_content"] == "MATCH"
                      and item["probe_sei"] == "MATCH" for item in frames)
        summary = {"format": "HIL_VIDEO_LOOPBACK_CHECK_V1", "created_utc": sent["created_utc"], "policy_id": policy_id,
                   "status": "MATCHED" if sender.returncode == 0 and frames and matched == len(frames)
                   and received["decode"]["status"] == "PROBE_DECODED" else "INCOMPLETE",
                   "sender_exit_code": sender.returncode, "sender_error": sender.stderr.strip() or None,
                   "frames_sent": len(frames), "frames_matched": matched,
                   "sender_summary": sent.get("summary"), "probe_decode": received["decode"]["status"],
                   "hardware_sync": "NOT_VERIFIED", "target_consumption": "NOT_VERIFIED"}
        with (directory / "result.json").open("x", encoding="utf-8") as output:
            json.dump(summary, output, ensure_ascii=False, indent=2)
            output.write("\n")
        return summary
    finally:
        if probe.poll() is None:
            probe.terminate()
            try:
                probe.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                probe.kill()
                probe.communicate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--policy", required=True)
    parser.add_argument("--seconds", type=float, default=1)
    parser.add_argument("--output", type=Path, required=True, help="尚不存在的报告目录")
    args = parser.parse_args()
    try:
        if not args.db.is_file():
            raise ValueError("视频目录数据库不存在")
        result = run_check(args.db, args.policy, args.seconds, args.output)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, "本机自检失败：{}\n".format(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "MATCHED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
