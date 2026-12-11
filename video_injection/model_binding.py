"""为现有 C 核心与 Gazebo 视频工作流解析可复用的模型接入配置。"""

import math
from pathlib import Path

from .model_state_profile import Motion13Profile


def inspect_binding(data):
    """校验模型契约与配置；不读取运行模型，也不启动或移动任何设备。"""
    fields = {"format", "model_name", "contract", "model_port", "entity", "origin_enu_m", "camera_topic"}
    if type(data) is not dict or set(data) != fields or data["format"] != "HIL_VIDEO_MODEL_BINDING_V1":
        raise ValueError("模型接入配置的格式或字段无效")
    if (any(type(data[key]) is not str or not data[key].strip()
            for key in ("model_name", "contract", "entity", "camera_topic"))
            or not Path(data["contract"]).is_absolute()
            or not data["camera_topic"].startswith("/")
            or type(data["model_port"]) is not int or not 1 <= data["model_port"] <= 65535
            or type(data["origin_enu_m"]) is not list or len(data["origin_enu_m"]) != 3
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in data["origin_enu_m"])):
        raise ValueError("模型名称、契约路径、端口、载体、原点或相机话题无效")
    profile = Motion13Profile.load(data["contract"])
    if profile.model_name != data["model_name"]:
        raise ValueError("配置中的模型名称与契约不一致")
    return {**data, "vehicle_kind": profile.vehicle_kind, "contract_sha256": profile.contract_sha256,
            "clock_step_s": 0.001, "state_frame": "NED", "orientation": "FRD_TO_NED_QUATERNION",
            "runtime_model": "NOT_CHECKED", "camera": "NOT_CHECKED", "synchronization_qualified": False}
