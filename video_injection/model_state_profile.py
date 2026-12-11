"""依据模型契约选择当前 RS422 V2 支持的公共运动状态配置。"""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path


_FIELDS = (("north_m", "m", "position"), ("east_m", "m", "position"), ("down_m", "m", "position"),
           ("vn_mps", "m/s", None), ("ve_mps", "m/s", None), ("vd_mps", "m/s", None),
           ("q_w", "1", "orientation"), ("q_x", "1", "orientation"),
           ("q_y", "1", "orientation"), ("q_z", "1", "orientation"),
           ("p_radps", "rad/s", None), ("q_radps", "rad/s", None), ("r_radps", "rad/s", None))


@dataclass(frozen=True)
class Motion13Profile:
    """C 核心 State132 投影；契约的 outputs 是生成模型字段，而非状态 JSON 路径。"""

    model_name: str
    vehicle_kind: str | None
    contract_sha256: str

    @classmethod
    def load(cls, path):
        raw = Path(path).read_bytes()
        contract = json.loads(raw)
        try:
            name = contract["model_name"]
            state = contract["state"]
            outputs, units = state["outputs"], state["units"]
            if (type(name) is not str or not name.strip() or state["frame"] != "NED"
                    or state["orientation"] != "FRD_TO_NED_QUATERNION"
                    or contract["execution"]["step_s"] != 0.001):
                raise ValueError("模型契约与 V2 运动状态的坐标系、姿态或 1 ms 步长不兼容")
            for field, unit, _ in _FIELDS:
                if type(outputs[field]) is not str or not outputs[field].strip() or units[field] != unit:
                    raise ValueError("模型契约缺少 V2 字段或单位不兼容：" + field)
        except (KeyError, TypeError) as exc:
            raise ValueError("模型契约缺少 V2 状态声明") from exc
        return cls(name, contract.get("vehicle_kind"), hashlib.sha256(raw).hexdigest())

    def project(self, model_state):
        """提取 C 核心已映射的公共状态；不填补缺失字段或转换坐标。"""
        return tuple((model_state[group] if group else model_state)[field] for field, _, group in _FIELDS)
