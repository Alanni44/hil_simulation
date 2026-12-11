"""实时 RGB 帧的外部标注约定；提供者结果不是经验证的真值。"""

import json


MAX_ANNOTATION_BYTES = 4096


def annotation_bytes(source, stamp, rgb_sha256, items):
    """校验提供者结果，绑定原始帧后序列化。"""
    if type(items) is not list or len(items) > 32:
        raise ValueError("实时标注须为不超过 32 项的列表")
    for item in items:
        if (type(item) is not dict or not {"label"} <= set(item) or set(item) - {"label", "bounding_box"}
                or type(item["label"]) is not str or not item["label"].strip()):
            raise ValueError("实时标注项须包含名称，可选目标框")
        if "bounding_box" in item:
            box = item["bounding_box"]
            if (type(box) is not dict or set(box) != {"x", "y", "width", "height"}
                    or any(type(value) is not int for value in box.values())
                    or box["x"] < 0 or box["y"] < 0 or box["width"] <= 0 or box["height"] <= 0
                    or box["x"] + box["width"] > 1280 or box["y"] + box["height"] > 720):
                raise ValueError("实时目标框须位于 1280×720 原始图像内")
    payload = {"source": source, "frame_gazebo_time_ns": stamp, "rgb_sha256": rgb_sha256, "items": items}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > MAX_ANNOTATION_BYTES:
        raise ValueError("实时标注超过 4096 字节")
    return raw
