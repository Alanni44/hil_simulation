"""H.264 帧级标注 SEI 草案，接收端协议尚未冻结。"""

import hashlib
import json

from .rtp import _nal_units
from .annotation_geometry import output_box


UUID = bytes.fromhex("86cda0fc2dd141718697b9ec9fefe13b")
SCHEMA = "HIL_VIDEO_SEI_V1"
MAX_JSON_BYTES = 16 * 1024


def frame_metadata(asset, policy, *, frame_index, pts_us, pixels_sha256, model_step,
                   annotations, annotation_source, cycle=0, stream_pts_us=None, annotation_geometry=None):
    """生成与该帧及策略快照对应的标注信息。"""
    selected = [{key: item[key] for key in ("annotation_id", "label", "phase", "details")}
                for item in annotations if item["frame_index"] == frame_index]
    for item in selected:
        if "bounding_box" in item["details"]:
            item["bounding_box_coordinate_space"] = "SOURCE_PIXELS"
            if annotation_geometry is not None and annotation_geometry["status"] == "MAPPED":
                item["output_bounding_box"] = output_box(item["details"]["bounding_box"], annotation_geometry)
    result = {"schema": SCHEMA, "run_id": policy["run_id"], "policy_id": policy["policy_id"],
            "resource_sha256": asset.sha256, "annotation_snapshot_sha256": policy["annotation_snapshot_sha256"],
            "declared_model_version": policy["model_version"], "declared_scene_version": policy["scene_version"],
            "annotation_source": annotation_source, "frame_index": frame_index,
            "pts_us": pts_us, "pixels_sha256": pixels_sha256, "cycle": cycle,
            "stream_pts_us": pts_us if stream_pts_us is None else stream_pts_us,
            "model_step": model_step, "annotations": selected}
    if annotation_geometry is not None:
        result["annotation_geometry"] = annotation_geometry
    return result


def _escape_rbsp(raw):
    if b"\x00\x00" not in raw:
        return raw
    escaped = bytearray()
    zeros = 0
    for value in raw:
        if zeros == 2 and value <= 3:
            escaped.append(3)
            zeros = 0
        escaped.append(value)
        zeros = zeros + 1 if value == 0 else 0
    return bytes(escaped)


def _unescape_rbsp(raw):
    result = bytearray()
    zeros = 0
    for index, value in enumerate(raw):
        if zeros == 2 and value == 3 and index + 1 < len(raw) and raw[index + 1] <= 3:
            zeros = 0
            continue
        result.append(value)
        zeros = zeros + 1 if value == 0 else 0
    return bytes(result)


def _length_bytes(value):
    return b"\xff" * (value // 255) + bytes((value % 255,))


def encode_metadata(metadata):
    """编码一个 Annex B SEI NAL，并返回 JSON 摘要。"""
    payload = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    if len(payload) > MAX_JSON_BYTES:
        raise ValueError("单帧 SEI 标注 JSON 超过 16 KiB，未发送")
    data = UUID + payload + b"\x00"
    sei_nal = b"\x06" + _escape_rbsp(b"\x05" + _length_bytes(len(data)) + data + b"\x80")
    return b"\x00\x00\x00\x01" + sei_nal, hashlib.sha256(payload).hexdigest()


def insert_metadata(access_unit, metadata):
    """在首个图像 NAL 之前插入未注册用户数据 SEI，返回新访问单元及 JSON 摘要。"""
    encoded, digest = encode_metadata(metadata)
    nals = _nal_units(access_unit)
    first_vcl = next((index for index, nal in enumerate(nals) if 1 <= nal[0] & 31 <= 5), None)
    if first_vcl is None:
        raise ValueError("H.264 访问单元没有图像 NAL")
    nals.insert(first_vcl, encoded[4:])
    return b"".join(b"\x00\x00\x00\x01" + nal for nal in nals), digest


def _read_length(data, offset):
    value = 0
    while offset < len(data) and data[offset] == 255:
        value += 255
        offset += 1
    if offset == len(data):
        raise ValueError("SEI 字段长度不完整")
    return value + data[offset], offset + 1


def extract_metadata(access_unit, *, include_json=False):
    """提取本项目 UUID 的 SEI JSON；其他生产商的 SEI 保持忽略。"""
    result = []
    for nal in _nal_units(access_unit):
        if nal[0] & 31 != 6:
            continue
        rbsp = _unescape_rbsp(nal[1:])
        offset = 0
        while offset < len(rbsp) and rbsp[offset:] != b"\x80":
            kind, offset = _read_length(rbsp, offset)
            size, offset = _read_length(rbsp, offset)
            if offset + size > len(rbsp):
                raise ValueError("SEI 数据不完整")
            data = rbsp[offset:offset + size]
            offset += size
            if kind == 5 and data.startswith(UUID):
                if not data.endswith(b"\x00"):
                    raise ValueError("SEI 标注缺少结束字节")
                payload = data[len(UUID):-1]
                if len(payload) > MAX_JSON_BYTES:
                    raise ValueError("单帧 SEI 标注 JSON 超过 16 KiB")
                raw_json = payload.decode("utf-8")
                item = {"metadata": json.loads(raw_json), "json_sha256": hashlib.sha256(payload).hexdigest()}
                if include_json:
                    item["json_utf8"] = raw_json
                result.append(item)
    return result
