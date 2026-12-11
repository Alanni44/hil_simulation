#!/usr/bin/env python3
"""测量视频软件链路的本机时序，不代替模型时钟或硬件验收。"""

import argparse
import hashlib
import json
import math
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from video_injection.catalog import VideoCatalog
from video_injection.decode import decode_frame
from video_injection.software_run import SoftwareVideoRun
from video_injection.rtp_probe import RtpFrameTracker, received_completely, reassemble_h264


def measure(video, *, duration_s, switch_interval_ms=None, decode_first=False, inject_step_jump=None):
    if type(duration_s) not in (int, float) or not 0 < duration_s <= 3600:
        raise ValueError("测试时长必须大于零且不超过 3600 秒")
    if switch_interval_ms is not None and (type(switch_interval_ms) not in (int, float)
                                           or not 0.01 <= switch_interval_ms <= 100):
        raise ValueError("线程切换间隔必须为 0.01 至 100 毫秒")
    if inject_step_jump is not None and (type(inject_step_jump) is not int or not 1 <= inject_step_jump <= 1_000_000):
        raise ValueError("模拟步号跳变量必须为 1 至 1000000")
    previous_interval = sys.getswitchinterval()
    try:
        if switch_interval_ms is not None:
            sys.setswitchinterval(switch_interval_ms / 1000)
        return _measure(video, duration_s=duration_s, decode_first=decode_first, inject_step_jump=inject_step_jump)
    finally:
        sys.setswitchinterval(previous_interval)


def _measure(video, *, duration_s, decode_first, inject_step_jump):
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.settimeout(0.1)
    stop = threading.Event()
    tracker = RtpFrameTracker(capture_first=decode_first)

    def receive():
        while not stop.is_set():
            try:
                packet = receiver.recv(65535)
            except socket.timeout:
                continue
            received_ns = time.monotonic_ns()
            tracker.feed(packet, received_ns)

    thread = threading.Thread(target=receive, name="video-timing-receiver", daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="hil-video-timing-") as temporary:
            with VideoCatalog(Path(temporary) / "catalog.sqlite") as catalog:
                asset_id = catalog.register(video, operator="software-timing")
                policy = catalog.add_policy(asset_id, run_id="software-timing", model_version="diagnostic",
                                            scene_version="diagnostic", trigger_kind="MANUAL",
                                            trigger_value=None, loop=True, operator="software-timing")
                with SoftwareVideoRun(catalog, policy, receiver.getsockname()) as run:
                    asset = run.asset
                    if not run.prepare(timeout=10):
                        raise RuntimeError("视频首帧未在准备时限内就绪")
                    start_ns = time.monotonic_ns()
                    run_error = None
                    try:
                        run.advance(1000, manual_trigger=True)
                        if inject_step_jump is not None and run.state == "RUNNING":
                            run.advance(1000 + inject_step_jump)
                        while inject_step_jump is None and run.state == "RUNNING":
                            deadline_ns = start_ns + int(duration_s * 1_000_000_000)
                            due_ns = start_ns + (run.next_due_step - 1000) * 1_000_000
                            wait_ns = min(due_ns, deadline_ns) - time.monotonic_ns()
                            if wait_ns > 0:
                                time.sleep(wait_ns / 1_000_000_000)
                            elapsed_ns = time.monotonic_ns() - start_ns
                            if elapsed_ns >= duration_s * 1_000_000_000:
                                break
                            current_step = 1000 + elapsed_ns // 1_000_000
                            run.advance(current_step)
                    except (OSError, ValueError, RuntimeError) as exc:
                        if run.state != "FAULT":
                            raise
                        run_error = str(exc)
                    actual_duration_s = (time.monotonic_ns() - start_ns) / 1_000_000_000
                    events = list(run.events)
                    final_state = run.state
                    time.sleep(0.2)
    finally:
        stop.set()
        thread.join(timeout=2)
        receiver.close()
        tracker.finish()
    sent = [event for event in events if event["kind"] == "LOCAL_UDP_SENT"]
    by_timestamp = {item["rtp_timestamp"]: item for item in tracker.frames}
    evidence = []
    for event in sent:
        timestamp = (event["due_step"] * 90) & 0xffffffff
        received = by_timestamp.get(timestamp)
        target_ns = start_ns + (event["due_step"] - 1000) * 1_000_000
        boundaries_match = received_completely(event, received)
        evidence.append({"frame_index": event["frame_index"], "cycle": event["cycle"],
                         "model_step": event["model_step"], "due_step": event["due_step"],
                         "packets_sent": event["packets"],
                         "packets_received": None if received is None else received["packets"],
                         "rtp_receive_complete": boundaries_match,
                         "rtp_content_match": (event["rtp_datagrams_sha256"] == received["rtp_datagrams_sha256"])
                                              if boundaries_match else None,
                         "first_sequence_sent": event["first_sequence"], "last_sequence_sent": event["last_sequence"],
                         "first_sequence_received": None if received is None else received["first_sequence"],
                         "last_sequence_received": None if received is None else received["last_sequence"],
                         "target_monotonic_ns": target_ns,
                         "advance_started_ns": event["advance_started_ns"],
                         "send_started_ns": event["send_started_ns"],
                         "send_start_delay_ms": (event["send_started_ns"] - target_ns) / 1_000_000,
                         "send_finished_ns": event.get("send_finished_ns", event["local_monotonic_ns"]),
                         "received_monotonic_ns": None if received is None else received["received_monotonic_ns"],
                         "receive_delay_ms": None if received is None or received["received_monotonic_ns"] is None else
                         (received["received_monotonic_ns"] - target_ns) / 1_000_000})
    segments = {}
    for name, start, end in (("advance_delay", "target_monotonic_ns", "advance_started_ns"),
                             ("prepare_send", "advance_started_ns", "send_started_ns"),
                             ("send_call", "send_started_ns", "send_finished_ns"),
                             ("receive_after_send", "send_finished_ns", "received_monotonic_ns")):
        values = [(frame[end] - frame[start]) / 1_000_000 for frame in evidence if frame[end] is not None]
        segments[name] = {"count": len(values), "mean_ms": sum(values) / len(values) if values else None,
                          "max_ms": max(values) if values else None}
    delays = [item["receive_delay_ms"] for item in evidence if item["receive_delay_ms"] is not None]
    send_delays = [item["send_start_delay_ms"] for item in evidence]
    bytes_sent = sum(event["bytes_sent"] for event in sent)
    decode_evidence = {"status": "NOT_REQUESTED"}
    if decode_first:
        first = sent[0] if sent else None
        timestamp = None if first is None else (first["due_step"] * 90) & 0xffffffff
        received = by_timestamp.get(timestamp)
        if timestamp != tracker.capture_timestamp or not received_completely(first, received):
            decode_evidence = {"status": "SKIPPED_INCOMPLETE_RTP"}
        else:
            try:
                access_unit = reassemble_h264(tracker.capture_packets)
                decoded = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i", "pipe:0",
                                          "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
                                         input=access_unit, capture_output=True, check=True, timeout=20)
                if len(decoded.stdout) != 1280 * 720 * 3 // 2:
                    raise ValueError("解码帧尺寸不符合 1280×720 YUV420P")
                decode_evidence = {"status": "LOCAL_DECODED", "frame_index": first["frame_index"],
                                   "due_step": first["due_step"], "decoded_pixels_sha256": hashlib.sha256(decoded.stdout).hexdigest(),
                                   "source_pixels_sha256": first["pixels_sha256"], "lossy_encoding": True}
                try:
                    reference = decode_frame(asset, first["frame_index"])
                    if reference.pixels_sha256 != first["pixels_sha256"]:
                        raise ValueError("参考帧与发送前帧的哈希不一致")
                    luma_size = 1280 * 720
                    mse = sum((a - b) ** 2 for a, b in zip(reference.pixels[:luma_size],
                                                          decoded.stdout[:luma_size])) / luma_size
                    decode_evidence.update({"quality_status": "MEASURED", "luma_mse": mse,
                                            "luma_psnr_db": None if mse == 0 else 10 * math.log10(255 ** 2 / mse),
                                            "luma_peak": 255, "luma_identical": mse == 0})
                except (OSError, ValueError, RuntimeError) as exc:
                    decode_evidence.update({"quality_status": "UNAVAILABLE", "quality_error": str(exc)})
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                decode_evidence = {"status": "LOCAL_DECODE_FAILED", "error": str(exc)}
    return {"format": "HIL_VIDEO_SOFTWARE_TIMING_V1", "scope": "LOCAL_LOOPBACK_DIAGNOSTIC",
            "model_time_source": "HOST_MONOTONIC_SIMULATION", "hardware_sync": "NOT_VERIFIED",
            "model_driver": "HOST_MONOTONIC_FRAME_DEADLINE",
            "target_consumption": "NOT_VERIFIED", "resource_sha256": asset_id,
            "duration_s": duration_s, "actual_duration_s": actual_duration_s,
            "simulated_step_jump": inject_step_jump, "run_state_before_stop": final_state, "run_error": run_error,
            "python_switch_interval_ms": sys.getswitchinterval() * 1000,
            "frames_sent": len(sent), "frames_received": sum(item["marker_received"] for item in tracker.frames),
            "frames_received_complete": sum(item["rtp_receive_complete"] for item in evidence),
            "frames_content_match": sum(item["rtp_content_match"] is True for item in evidence),
            "frames_content_differ": sum(item["rtp_content_match"] is False for item in evidence),
            "first_frame_decode": decode_evidence,
            "rtp_sequence_gaps": tracker.gaps,
            "rtp_bytes_sent": bytes_sent, "average_rtp_mbps": bytes_sent * 8 / actual_duration_s / 1_000_000,
            "frame_not_ready": sum(1 for event in events if event["kind"] == "FRAME_NOT_READY"),
            "late_frames_dropped": sum(event["count"] for event in events if event["kind"] == "LATE_FRAMES_DROPPED"),
            "max_receive_delay_ms": max(delays) if delays else None,
            "max_send_start_delay_ms": max(send_delays) if send_delays else None,
            "frames_send_start_over_1ms": sum(delay > 1 for delay in send_delays),
            "frames_over_1ms": sum(delay > 1 for delay in delays), "segments": segments,
            "frames": evidence, "events": events}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="新建 JSON 报告，禁止覆盖")
    parser.add_argument("--seconds", type=float, default=1)
    parser.add_argument("--switch-interval-ms", type=float, help="仅在本次测量中设置 Python 线程切换间隔")
    parser.add_argument("--decode-first", action="store_true", help="离线重组并解码首帧本机收到的 RTP")
    parser.add_argument("--inject-step-jump", type=int, help="首帧后注入一次模拟步号跳变并结束诊断")
    args = parser.parse_args()
    try:
        result = measure(args.video, duration_s=args.seconds, switch_interval_ms=args.switch_interval_ms,
                         decode_first=args.decode_first, inject_step_jump=args.inject_step_jump)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(result, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, "软件时序测量失败：{}\n".format(exc))
    print(json.dumps({key: value for key, value in result.items() if key not in ("frames", "events")},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
