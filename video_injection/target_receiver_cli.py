"""RTP/H.264 目标接收适配草案；交付和确认不证明算法消费或实时性。"""

import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
from pathlib import Path
import queue
import signal
import socket
import struct
import subprocess
import threading
import time

from .rtp_probe import reassemble_h264
from .rtp import _nal_units
from .sei import extract_metadata
from .native_decoder import NativeDecoder


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _read_exact(connection, size, *, allow_eof=False):
    result = bytearray()
    while len(result) < size:
        part = connection.recv(size - len(result))
        if not part:
            if allow_eof and not result:
                raise EOFError("接收会话已结束")
            raise ConnectionError("模型侧连接已关闭")
        result.extend(part)
    return bytes(result)


def receive_frame(connection, *, allow_eof=False, width=1280, height=720):
    """读取一帧；允许 EOF 时，仅帧边界的连接关闭视为会话结束。"""
    length = struct.unpack("!I", _read_exact(connection, 4, allow_eof=allow_eof))[0]
    if not 1 <= length <= 65536:
        raise ValueError("帧头长度无效")
    header = json.loads(_read_exact(connection, length).decode("utf-8"))
    if (header.get("format") not in ("HIL_VIDEO_TARGET_FRAME_V1", "HIL_VIDEO_TARGET_FRAME_V2")
            or (header.get("width"), header.get("height"), header.get("pixel_format")) != (width, height, "yuv420p")
            or header.get("pixel_bytes") != width * height * 3 // 2):
        raise ValueError("帧格式不匹配")
    if header["format"] == "HIL_VIDEO_TARGET_FRAME_V2":
        if type(header.get("sei_json_utf8")) is not str:
            raise ValueError("V2 帧缺少原始 SEI JSON")
        raw_sei = header["sei_json_utf8"].encode("utf-8")
        if (hashlib.sha256(raw_sei).hexdigest() != header.get("sei_json_sha256")
                or json.loads(raw_sei) != header.get("metadata")):
            raise ValueError("SEI 原始 JSON 与解析结果不一致")
    pixels = _read_exact(connection, header["pixel_bytes"])
    if hashlib.sha256(pixels).hexdigest() != header["decoded_pixels_sha256"]:
        raise ValueError("接收像素摘要不匹配")
    return header, pixels


def acknowledge_frame(connection, header):
    """模型侧确认已读取完整字节；不代表视觉算法已使用。"""
    payload = _json_bytes({"frame_index": header["metadata"]["frame_index"],
                           "rtp_timestamp": header["rtp_timestamp"],
                           "decoded_pixels_sha256": header["decoded_pixels_sha256"]})
    connection.sendall(struct.pack("!I", len(payload)) + payload)


def _warmup_simulink(connection, run_id, *, width=1280, height=720, settle_seconds=0.5, steady_threshold_ns=100_000_000, max_rounds=4):
    """预热 Simulink 接收块并确认已越过启动停顿进入低延迟稳态。"""
    pixels = bytes(width * height * 3 // 2)
    metadata = {"schema": "HIL_VIDEO_SEI_V1", "run_id": run_id, "frame_index": 0, "model_step": 0}
    raw_sei = _json_bytes(metadata)
    header = {"format": "HIL_VIDEO_TARGET_WARMUP_V1", "rtp_timestamp": 0, "metadata": metadata,
              "sei_json_sha256": hashlib.sha256(raw_sei).hexdigest(), "sei_json_utf8": raw_sei.decode("utf-8"),
              "pixel_format": "yuv420p", "width": width, "height": height, "pixel_bytes": len(pixels),
              "decoded_pixels_sha256": hashlib.sha256(pixels).hexdigest()}
    wire_header = _json_bytes(header)
    packet = struct.pack("!I", len(wire_header)) + wire_header + pixels
    expected_ack = {"kind": "WARMUP_ACK", "frame_index": 0, "rtp_timestamp": 0,
                    "decoded_pixels_sha256": header["decoded_pixels_sha256"]}
    started = time.monotonic_ns()
    round_durations_ns = []

    def send_once():
        round_started = time.monotonic_ns()
        connection.sendall(packet)
        length = struct.unpack("!I", _read_exact(connection, 4))[0]
        if not 1 <= length <= 4096:
            raise ValueError("预热确认长度无效")
        ack = json.loads(_read_exact(connection, length).decode("utf-8"))
        if ack != expected_ack:
            raise ValueError("接收块预热确认不匹配")
        duration = time.monotonic_ns() - round_started
        round_durations_ns.append(duration)
        return duration

    send_once()
    remaining = settle_seconds - (time.monotonic_ns() - started) / 1e9
    if remaining > 0:
        time.sleep(remaining)
    for _ in range(max_rounds - 1):
        if send_once() <= steady_threshold_ns:
            break
    return {"status": "ACKNOWLEDGED", "rounds": len(round_durations_ns),
            "round_durations_ns": round_durations_ns, "duration_ns": time.monotonic_ns() - started}


def _deliver(connection, packets, run_id, decoder, *, width=1280, height=720):
    access_unit = reassemble_h264(packets)
    if not {5, 7, 8}.issubset({nal[0] & 31 for nal in _nal_units(access_unit)}):
        raise ValueError("每帧必须包含 SPS、PPS 和 IDR 图像")
    items = extract_metadata(access_unit, include_json=True)
    if len(items) != 1:
        raise ValueError("每帧必须有且只有一条项目 SEI")
    metadata = items[0]["metadata"]
    if not isinstance(metadata, dict) or type(metadata.get("frame_index")) is not int:
        raise ValueError("SEI 帧标识无效")
    if metadata.get("run_id") != run_id:
        raise ValueError("SEI 试验 ID 与接收端不一致：发送端 {!r}，接收端 {!r}；请检查发送策略和接收配置".format(
            str(metadata.get("run_id"))[:128], run_id[:128]))
    timestamp = struct.unpack_from("!I", packets[0], 4)[0]
    if metadata.get("schema") == "HIL_VIDEO_SEI_V1":
        expected = (metadata["model_step"] * 90) & 0xffffffff
    elif metadata.get("schema") == "HIL_VIDEO_LIVE_SEI_V1":
        expected = ((metadata["frame_sim_time_ns"] * 90_000 + 500_000_000) // 1_000_000_000) & 0xffffffff
    else:
        raise ValueError("未知 SEI 版本")
    if timestamp != expected:
        raise ValueError("RTP 时间戳与 SEI 不匹配")
    decode_start_ns = time.monotonic_ns()
    if decoder is None:
        output = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i", "pipe:0",
                                 "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe", "pipe:1"),
                                input=access_unit, capture_output=True, check=True, timeout=5).stdout
        try:
            stream_header, frame_header, decoded = output.split(b"\n", 2)
        except ValueError as exc:
            raise ValueError("解码器未输出有效的 YUV4MPEG 帧") from exc
        fields = stream_header.split()
        if (not fields or fields[0] != b"YUV4MPEG2" or b"W%d" % width not in fields
                or b"H%d" % height not in fields or not any(field.startswith(b"C420") for field in fields)
                or frame_header.split()[:1] != [b"FRAME"]):
            raise ValueError("解码输出尺寸或像素格式与会话不一致")
    else:
        decoded = decoder.decode(access_unit)
    decode_end_ns = time.monotonic_ns()
    if len(decoded) != width * height * 3 // 2:
        raise ValueError("解码输出像素长度与会话尺寸不一致")
    header = {"format": "HIL_VIDEO_TARGET_FRAME_V2", "rtp_timestamp": timestamp, "metadata": metadata,
              "sei_json_sha256": items[0]["json_sha256"], "sei_json_utf8": items[0]["json_utf8"],
              "pixel_format": "yuv420p", "width": width,
              "height": height, "pixel_bytes": len(decoded), "decoded_pixels_sha256": hashlib.sha256(decoded).hexdigest(),
              "rtp_first_boundary": "NOT_VERIFIED"}
    wire_header = _json_bytes(header)
    if len(wire_header) > 65536:
        raise ValueError("模型侧帧头超过 64 KiB")
    delivery_start_ns = time.monotonic_ns()
    connection.sendall(struct.pack("!I", len(wire_header)) + wire_header + decoded)
    send_end_ns = time.monotonic_ns()
    ack_length = struct.unpack("!I", _read_exact(connection, 4))[0]
    if not 1 <= ack_length <= 4096:
        raise ValueError("模型侧确认长度无效")
    ack = json.loads(_read_exact(connection, ack_length).decode("utf-8"))
    expected_ack = {"frame_index": metadata["frame_index"], "rtp_timestamp": timestamp,
                    "decoded_pixels_sha256": header["decoded_pixels_sha256"]}
    if ack != expected_ack:
        raise ValueError("模型侧确认与交付帧不匹配")
    delivery_end_ns = time.monotonic_ns()
    return {"frame_index": metadata["frame_index"], "rtp_timestamp": timestamp,
            "sei_json_sha256": items[0]["json_sha256"], "decoded_pixels_sha256": header["decoded_pixels_sha256"],
            "decode_duration_ns": decode_end_ns - decode_start_ns,
            "delivery_send_duration_ns": send_end_ns - delivery_start_ns,
            "delivery_ack_wait_duration_ns": delivery_end_ns - send_end_ns,
            "delivery_ack_duration_ns": delivery_end_ns - delivery_start_ns,
            "status": "PEER_BYTES_ACKNOWLEDGED", "algorithm_consumption": "NOT_VERIFIED"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True, help="视频 RTP 本机 IPv4 监听地址")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--sink-host", required=True, help="模型侧 TCP 监听地址")
    parser.add_argument("--sink-port", type=int, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--seconds", type=float, required=True)
    parser.add_argument("--report", type=Path, required=True, help="独占创建报告")
    parser.add_argument("--decoder", choices=("process", "native57"), default="process",
                        help="单帧子进程或受限 FFmpeg 3.x 持续解码库")
    parser.add_argument("--width", type=int, default=1280, help="接收尺寸宽度，默认 1280")
    parser.add_argument("--height", type=int, default=720, help="接收尺寸高度，默认 720")
    parser.add_argument("--backup-source", help="可选：允许同一 SSRC 单向切换到该备用 IPv4")
    parser.add_argument("--simulink-warmup", action="store_true", help="对新版 Simulink 块预热后再开放 RTP")
    parser.add_argument("--progress", action="store_true", help="定期输出接收统计，调用方须持续读取标准输出")
    parser.add_argument("--queue-frames", type=int, choices=range(1, 9), default=1,
                        help="等待交付的压缩帧上限，1–8；缓冲增加会引入延迟")
    args = parser.parse_args()
    try:
        if any(not 2 <= value <= 8192 or value % 2 for value in (args.width, args.height)):
            raise ValueError("YUV420P 接收宽高必须是 2–8192 的偶数")
        if args.decoder == "process" and (args.width, args.height) != (1280, 720):
            raise ValueError("非默认尺寸需要 native57 解码器验证码流尺寸")
        address = ipaddress.ip_address(args.bind)
        sink_address = ipaddress.ip_address(args.sink_host)
        backup_address = None if args.backup_source is None else ipaddress.ip_address(args.backup_source)
        if (address.version != 4 or sink_address.version != 4 or not 0 <= args.port <= 65535
                or not 1 <= args.sink_port <= 65535 or not 0 < args.seconds <= 3600 or not args.run_id.strip()
                or (backup_address is not None and (backup_address.version != 4 or backup_address.is_multicast
                                                     or backup_address.is_unspecified))):
            raise ValueError("地址、端口、试验 ID 或运行时间无效")
        with args.report.open("x", encoding="utf-8") as output:
            with (NativeDecoder(width=args.width, height=args.height) if args.decoder == "native57" else nullcontext()) as decoder, \
                    socket.create_connection((str(sink_address), args.sink_port), timeout=3) as target, \
                    socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                target.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                target.settimeout(3)
                sink_peer = target.getpeername()
                warmup = _warmup_simulink(target, args.run_id, width=args.width, height=args.height) if args.simulink_warmup else None
                receiver.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
                receiver.bind((str(address), args.port))
                pending = queue.Queue(maxsize=args.queue_frames)
                events = []
                acknowledged = 0
                stop = threading.Event()
                stopped_by_signal = None
                def request_stop(signum, _frame):
                    nonlocal stopped_by_signal
                    stopped_by_signal = signum
                    stop.set()
                previous_handlers = {signum: signal.signal(signum, request_stop)
                                     for signum in (signal.SIGTERM, signal.SIGINT)}
                def consume():
                    nonlocal acknowledged
                    while not stop.is_set() or not pending.empty():
                        try:
                            queued_ns, packets = pending.get(timeout=0.05)
                        except queue.Empty:
                            continue
                        try:
                            queue_wait_ns = time.monotonic_ns() - queued_ns
                            event = _deliver(target, packets, args.run_id, decoder, width=args.width, height=args.height)
                            event["queue_wait_duration_ns"] = queue_wait_ns
                            events.append(event)
                            acknowledged += 1
                        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                            events.append({"status": "DELIVERY_FAILED", "error": str(exc)})
                            stop.set()
                            break
                        finally:
                            pending.task_done()
                worker = threading.Thread(target=consume, name="target-video-delivery")
                worker.start()
                print(json.dumps({"status": "LISTENING", "bind": receiver.getsockname()}), flush=True)
                source = None
                initial_source = None
                source_switches = []
                sequence = timestamp = None
                packets, damaged, dropped, packet_bytes = [], False, 0, 0
                drop_reasons = {"source_switch_incomplete": 0, "timestamp_incomplete": 0,
                                "damaged_or_oversize": 0, "delivery_queue_full": 0, "end_incomplete": 0}
                def drop(reason):
                    nonlocal dropped
                    dropped += 1
                    drop_reasons[reason] += 1
                deadline = time.monotonic() + args.seconds
                next_progress = time.monotonic() + 1
                try:
                    while not stop.is_set() and (remaining := deadline - time.monotonic()) > 0:
                        now = time.monotonic()
                        if args.progress and now >= next_progress:
                            print(json.dumps({"status": "RUNNING", "acknowledged": acknowledged,
                                              "dropped_frames": dropped, "drop_reasons": drop_reasons}), flush=True)
                            next_progress = now + 1
                        receiver.settimeout(min(remaining, 0.1))
                        try:
                            packet, peer = receiver.recvfrom(65535)
                        except socket.timeout:
                            continue
                        if len(packet) < 13 or packet[0] != 0x80 or packet[1] & 0x7f != 96:
                            continue
                        seq, stamp, ssrc = struct.unpack_from("!HII", packet, 2)
                        if source is None:
                            source = (peer, ssrc)
                            initial_source = source
                        if source != (peer, ssrc):
                            if (backup_address is None or source_switches or peer[0] != str(backup_address)
                                    or ssrc != source[1]):
                                continue
                            if packets:
                                drop("source_switch_incomplete")
                            packets, damaged, timestamp, packet_bytes = [], False, None, 0
                            source_switches.append({"previous": source[0], "active": peer,
                                                    "local_monotonic_ns": time.monotonic_ns()})
                            source = (peer, ssrc)
                        if timestamp is not None and stamp != timestamp:
                            if packets:
                                drop("timestamp_incomplete")
                            packets, damaged, packet_bytes = [], False, 0
                        if sequence is not None and seq != ((sequence + 1) & 0xffff):
                            damaged = True
                        sequence, timestamp = seq, stamp
                        packet_bytes += len(packet)
                        if packet_bytes > 4 * 1024 * 1024:
                            damaged = True
                        else:
                            packets.append(packet)
                        if packet[1] & 0x80:
                            if damaged:
                                drop("damaged_or_oversize")
                            else:
                                try:
                                    pending.put_nowait((time.monotonic_ns(), tuple(packets)))
                                except queue.Full:
                                    drop("delivery_queue_full")
                            packets, damaged, timestamp, packet_bytes = [], False, None, 0
                finally:
                    if packets:
                        drop("end_incomplete")
                    stop.set()
                    worker.join()
                    for signum, handler in previous_handlers.items():
                        signal.signal(signum, handler)
                report = {"format": "HIL_VIDEO_TARGET_RECEIVER_V1", "created_utc": datetime.now(timezone.utc).isoformat(),
                          "run_id": args.run_id, "decoder": args.decoder,
                          "width": args.width, "height": args.height,
                          "queue_frames": args.queue_frames,
                          "backup_source": None if backup_address is None else str(backup_address),
                          "simulink_warmup": warmup,
                          "bind": receiver.getsockname(), "sink": sink_peer,
                          "rtp_source": None if initial_source is None else {"host": initial_source[0][0],
                              "port": initial_source[0][1], "ssrc": initial_source[1]},
                          "rtp_source_switches": source_switches,
                          "dropped_frames": dropped, "drop_reasons": drop_reasons, "frames": events,
                          "end_reason": "STOP_REQUESTED" if stopped_by_signal is not None else
                                        "DELIVERY_FAILED" if any(event["status"] == "DELIVERY_FAILED" for event in events)
                                        else "TIME_LIMIT",
                          "target_algorithm_consumption": "NOT_VERIFIED", "hardware_sync": "NOT_VERIFIED"}
                json.dump(report, output, ensure_ascii=False, indent=2)
                output.write("\n")
                if any(event["status"] == "DELIVERY_FAILED" for event in events):
                    return 1
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, "目标接收适配失败：{}\n".format(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
