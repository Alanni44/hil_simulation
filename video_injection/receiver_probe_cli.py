"""被动记录一条 RTP/H.264 流的收包边界，不证明解码或算法消费。"""

import argparse
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import time

from .rtp_probe import RtpFrameTracker, reassemble_h264
from .sei import extract_metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True, help="明确指定本机 IPv4 监听地址")
    parser.add_argument("--port", type=int, required=True, help="UDP 端口，0 表示由系统分配")
    parser.add_argument("--seconds", type=float, required=True, help="观察时长，最多 3600 秒")
    parser.add_argument("--report", type=Path, required=True, help="新建 JSON 记录，不覆盖")
    parser.add_argument("--decode-first", action="store_true", help="观察结束后尝试重组并解码首帧")
    parser.add_argument("--inspect-sei", action="store_true", help="逐帧提取项目 SEI；增加接收负载与报告大小")
    parser.add_argument("--control-stdin", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        address = ipaddress.ip_address(args.bind)
    except ValueError:
        parser.error("监听地址必须为 IPv4")
    if address.version != 4 or not 0 <= args.port <= 65535 or not 0 < args.seconds <= 3600:
        parser.error("监听地址、端口或观察时长无效")
    try:
        with args.report.open("x", encoding="utf-8") as output:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind((str(address), args.port))
                host, port = receiver.getsockname()
                print(json.dumps({"status": "LISTENING", "bind": host, "port": port}), flush=True)
                tracker = RtpFrameTracker(capture_first=args.decode_first, inspect_sei=args.inspect_sei)
                start = time.monotonic_ns()
                deadline = start + int(args.seconds * 1_000_000_000)
                source, ssrc, invalid, foreign, packets = None, None, 0, 0, 0
                pending_control = b""
                while (remaining := (deadline - time.monotonic_ns()) / 1_000_000_000) > 0:
                    readers = [receiver, sys.stdin] if args.control_stdin else [receiver]
                    ready = select.select(readers, [], [], min(0.1, remaining))[0]
                    if args.control_stdin and sys.stdin in ready:
                        chunk = os.read(sys.stdin.fileno(), 4096)
                        pending_control += chunk
                        if not chunk or b"STOP\n" in pending_control:
                            break
                    if receiver not in ready:
                        continue
                    packet, sender = receiver.recvfrom(65535)
                    if len(packet) < 13 or packet[0] != 0x80 or packet[1] & 0x7f != 96:
                        invalid += 1
                        continue
                    packet_ssrc = struct.unpack_from("!I", packet, 8)[0]
                    if source is None:
                        source, ssrc = sender, packet_ssrc
                    if sender != source or packet_ssrc != ssrc:
                        foreign += 1
                        continue
                    tracker.feed(packet, time.monotonic_ns())
                    packets += 1
                observation_end = time.monotonic_ns()
                tracker.finish()
                decode = {"status": "NOT_REQUESTED"}
                sei = {"status": "NOT_REQUESTED"}
                if args.decode_first:
                    if not tracker.frames or not tracker.frames[0]["marker_received"] or tracker.frames[0]["internal_gaps"]:
                        decode = {"status": "SKIPPED_INCOMPLETE_OR_ABSENT"}
                        sei = {"status": "SKIPPED_INCOMPLETE_OR_ABSENT"}
                    else:
                        decode_started = time.monotonic_ns()
                        try:
                            access_unit = reassemble_h264(tracker.capture_packets)
                            if args.inspect_sei:
                                sei = {**tracker.frames[0]["sei"], "rtp_timestamp": tracker.capture_timestamp}
                            else:
                                try:
                                    items = extract_metadata(access_unit)
                                    sei = {"status": "FOUND" if items else "NOT_FOUND",
                                           "rtp_timestamp": tracker.capture_timestamp, "items": items}
                                except ValueError as exc:
                                    sei = {"status": "INVALID", "rtp_timestamp": tracker.capture_timestamp,
                                           "error": str(exc)}
                            decoded = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i", "pipe:0",
                                                      "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
                                                     input=access_unit, capture_output=True, check=True, timeout=20)
                            if len(decoded.stdout) != 1280 * 720 * 3 // 2:
                                raise ValueError("解码帧尺寸不是 1280×720 YUV420P")
                            decode = {"status": "PROBE_DECODED", "rtp_timestamp": tracker.capture_timestamp,
                                      "decoded_pixels_sha256": hashlib.sha256(decoded.stdout).hexdigest(),
                                      "format": "1280x720_YUV420P",
                                      "packet_boundaries": "NOT_VERIFIED_WITHOUT_SENDER_RECORD"}
                        except (OSError, ValueError, subprocess.SubprocessError) as exc:
                            decode = {"status": "PROBE_DECODE_FAILED", "error": str(exc)}
                            if sei["status"] == "NOT_REQUESTED":
                                sei = {"status": "UNAVAILABLE", "error": str(exc)}
                        decode["local_monotonic_start_ns"] = decode_started
                        decode["local_monotonic_end_ns"] = time.monotonic_ns()
                report = {"format": "HIL_VIDEO_RTP_RECEIVER_PROBE_V1",
                          "created_utc": datetime.now(timezone.utc).isoformat(),
                          "bind": {"host": host, "port": port},
                          "source": None if source is None else {"host": source[0], "port": source[1], "ssrc": ssrc},
                          "requested_seconds": args.seconds, "local_monotonic_start_ns": start,
                          "local_monotonic_end_ns": observation_end, "packets": packets,
                          "invalid_packets": invalid, "other_stream_packets": foreign,
                          "frames": tracker.frames, "sequence_gaps": tracker.gaps,
                          "sei_frame_inspection": "ALL_OBSERVED_FRAMES" if args.inspect_sei else "NOT_REQUESTED",
                          "frame_boundary_completeness": "NOT_VERIFIED_WITHOUT_SENDER_RECORD",
                          "decode": decode, "sei": sei, "target_consumption": "NOT_VERIFIED",
                          "hardware_sync": "NOT_VERIFIED"}
                json.dump(report, output, ensure_ascii=False, indent=2)
                output.write("\n")
    except OSError as exc:
        parser.exit(1, "RTP 接收探针失败：{}\n".format(exc))
    print(json.dumps({"status": "FINISHED", "report": str(args.report), "packets": packets}))


if __name__ == "__main__":
    main()
