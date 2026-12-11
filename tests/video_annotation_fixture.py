"""仅供测试的外部标注提供者；目标框不代表真实场景物体。"""


def annotate(_stamp_ns, _rgb):
    return [{"label": "测试标注", "bounding_box": {"x": 10, "y": 20, "width": 30, "height": 40}}]


def annotate_with_log(stamp_ns, rgb):
    print("标注提供者测试日志")
    return annotate(stamp_ns, rgb)
