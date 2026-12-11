"""模型侧非实时结果通道草案；确认由接收进程明确发送。"""

import json
import socket
import struct


MAX_RESULT_BYTES = 65536


def _read_exact(connection, length):
    result = bytearray()
    while len(result) < length:
        part = connection.recv(length - len(result))
        if not part:
            raise ConnectionError("结果通道连接已关闭")
        result.extend(part)
    return bytes(result)


def _read_json(connection):
    length = struct.unpack("!I", _read_exact(connection, 4))[0]
    if not 1 <= length <= MAX_RESULT_BYTES:
        raise ValueError("结果通道消息长度无效")
    return json.loads(_read_exact(connection, length).decode("utf-8"))


def _write_json(connection, value):
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if not 1 <= len(payload) <= MAX_RESULT_BYTES:
        raise ValueError("结果通道消息超过 64 KiB")
    connection.sendall(struct.pack("!I", len(payload)) + payload)


def _identity(record):
    return {"run_id": record["run_id"], "frame_index": record["frame_index"],
            "sei_json_sha256": record["sei_json_sha256"]}


def receive_result(connection):
    """读取一条结果；调用方决定是否、如何应用并明确发送确认。"""
    record = _read_json(connection)
    if record.get("format") != "HIL_VIDEO_ALGORITHM_RESULT_V1":
        raise ValueError("不支持的算法结果格式")
    _identity(record)
    return record


def acknowledge_result(connection, record):
    """确认特定结果；应用含义由接收方的模型适配器决定。"""
    _write_json(connection, {"format": "HIL_VIDEO_RESULT_ACK_V1", **_identity(record)})


def deliver_result(record, port, *, timeout=2):
    """向本机指定 TCP 端口提交结果，等待与帧对应的接收方确认。"""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as connection:
        connection.settimeout(timeout)
        _write_json(connection, record)
        response = _read_json(connection)
    if response != {"format": "HIL_VIDEO_RESULT_ACK_V1", **_identity(record)}:
        raise ValueError("结果接收方确认与本帧不匹配")
