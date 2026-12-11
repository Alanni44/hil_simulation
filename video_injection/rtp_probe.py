"""按 RTP 时间戳记录本机接收的报文，不声称解码或目标端消费。"""

import hashlib
import struct

from .sei import extract_metadata


def rtp_packets_sha256(packets):
    """按顺序哈希每个 RTP 数据报的两字节长度和完整内容。"""
    digest = hashlib.sha256()
    for packet in packets:
        digest.update(len(packet).to_bytes(2, "big"))
        digest.update(packet)
    return digest.hexdigest()


class RtpFrameTracker:
    """记录单路 RTP 收包边界；需结合发送记录才能判断首尾是否缺失。"""

    def __init__(self, *, capture_first=False, inspect_sei=False):
        self.frames = []
        self.gaps = []
        self._current = None
        self._digest = None
        self._previous = None
        self._capture_first = capture_first
        self._inspect_sei = inspect_sei
        self._frame_packets = []
        self.capture_timestamp = None
        self.capture_packets = []

    def feed(self, packet, received_ns):
        if len(packet) < 12 or packet[0] != 0x80:
            raise ValueError("需要无扩展头的 RTP 报文")
        sequence, timestamp = struct.unpack_from("!HI", packet, 2)
        if self._capture_first:
            if self.capture_timestamp is None:
                self.capture_timestamp = timestamp
            if timestamp == self.capture_timestamp:
                self.capture_packets.append(packet)
            else:
                self._capture_first = False
        gap = self._previous is not None and sequence != (self._previous + 1) & 0xffff
        if gap:
            self.gaps.append({"previous": self._previous, "received": sequence})
        self._previous = sequence
        if self._current is not None and self._current["rtp_timestamp"] != timestamp:
            self._finish_current()
        if self._current is None:
            self._current = {"rtp_timestamp": timestamp, "first_sequence": sequence,
                             "last_sequence": sequence, "packets": 0, "internal_gaps": 0,
                             "marker_received": False, "received_monotonic_ns": None}
            self._digest = hashlib.sha256()
        elif gap:
            self._current["internal_gaps"] += 1
        self._current["last_sequence"] = sequence
        self._current["packets"] += 1
        if self._inspect_sei:
            self._frame_packets.append(packet)
        self._digest.update(len(packet).to_bytes(2, "big"))
        self._digest.update(packet)
        if packet[1] & 0x80:
            self._current["marker_received"] = True
            self._current["received_monotonic_ns"] = received_ns
            self._finish_current()

    def _finish_current(self):
        self._current["rtp_datagrams_sha256"] = self._digest.hexdigest()
        if self._inspect_sei:
            if not self._current["marker_received"] or self._current["internal_gaps"]:
                sei = {"status": "SKIPPED_INCOMPLETE"}
            else:
                try:
                    items = extract_metadata(reassemble_h264(self._frame_packets))
                    sei = {"status": "FOUND" if items else "NOT_FOUND", "items": items}
                except ValueError as exc:
                    sei = {"status": "INVALID", "error": str(exc)}
            self._current["sei"] = sei
            self._frame_packets = []
        self.frames.append(self._current)
        self._current = None
        self._digest = None

    def finish(self):
        if self._current is not None:
            self._finish_current()


def received_completely(sent, received):
    """核对本机发送记录和收到的 RTP 边界，不验证编码有效性。"""
    return (received is not None and received["marker_received"] and received["internal_gaps"] == 0
            and received["first_sequence"] == sent["first_sequence"]
            and received["last_sequence"] == sent["last_sequence"]
            and received["packets"] == sent["packets"])


def reassemble_h264(packets):
    """将单帧单 NAL、STAP-A、FU-A 的 RTP 负载重组为 Annex B 码流。"""
    output = bytearray()
    fragment = False
    for packet in packets:
        payload = packet[12:]
        if not payload:
            raise ValueError("RTP 视频负载为空")
        kind = payload[0] & 31
        if 1 <= kind <= 23 and not fragment:
            output += b"\x00\x00\x00\x01" + payload
        elif kind == 24 and not fragment:
            cursor = 1
            while cursor < len(payload):
                if cursor + 2 > len(payload):
                    raise ValueError("STAP-A 长度不完整")
                size = int.from_bytes(payload[cursor:cursor + 2], "big")
                cursor += 2
                if size == 0 or cursor + size > len(payload):
                    raise ValueError("STAP-A NAL 长度无效")
                output += b"\x00\x00\x00\x01" + payload[cursor:cursor + size]
                cursor += size
        elif kind == 28 and len(payload) >= 3:
            start, end = bool(payload[1] & 0x80), bool(payload[1] & 0x40)
            if start:
                if fragment:
                    raise ValueError("FU-A 片段重复开始")
                output += b"\x00\x00\x00\x01" + bytes([(payload[0] & 0xe0) | (payload[1] & 31)])
                fragment = True
            if not fragment:
                raise ValueError("FU-A 缺少起始片段")
            output += payload[2:]
            if end:
                fragment = False
        else:
            raise ValueError("不支持或无效的 H.264 RTP 负载")
    if fragment or not output:
        raise ValueError("H.264 帧不完整")
    return bytes(output)
