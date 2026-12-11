"""Gazebo 相机诊断状态的入口校验与规范化。"""

import math


def normalize_sample(sample, stamp, entity):
    if sample.get("entity") != entity:
        raise ValueError("Gazebo 相机状态实体不匹配")
    if sample.get("history_match") is not True:
        return None
    if sample["image_sec"] * 1_000_000_000 + sample["image_nsec"] != stamp or \
            sample["history_sec"] * 1_000_000_000 + sample["history_nsec"] != stamp:
        raise ValueError("Gazebo 状态与图像时间不一致")
    values = []
    for key, size in (("history_position", 3), ("history_orientation_wxyz", 4),
                      ("history_linear_world", 3), ("history_angular_world", 3)):
        vector = sample[key]
        if type(vector) is not list or len(vector) != size or any(
                type(value) not in (int, float) or not math.isfinite(value) for value in vector):
            raise ValueError("Gazebo 相机状态数值无效")
        values.extend(vector)
    result = {"source": "GAZEBO_WORLD_UPDATE_END_DIAGNOSTIC", "entity": entity,
              "frame": "GAZEBO_WORLD", "frame_sim_time_ns": stamp, "state_sim_time_ns": stamp,
              "state": values, "synchronization_qualified": False}
    if "model_failed" in sample:
        if sample["model_failed"] is not True or sample.get("model_valid") is not False:
            raise ValueError("Gazebo 隔离模型故障标志无效")
        result["model_failed"] = True
    if "source_epoch" in sample:
        if type(sample["source_epoch"]) is not int or sample["source_epoch"] < 0:
            raise ValueError("Gazebo 状态代次无效")
        result["source_epoch"] = sample["source_epoch"]
    render_keys = ("camera_render_position", "camera_render_orientation_wxyz",
                   "render_pose_position_error_m", "render_pose_angle_error_rad")
    if any(key in sample for key in render_keys):
        if not all(key in sample for key in render_keys):
            raise ValueError("Gazebo 渲染位姿核验字段不完整")
        rpos, rori = sample["camera_render_position"], sample["camera_render_orientation_wxyz"]
        perr, aerr = sample["render_pose_position_error_m"], sample["render_pose_angle_error_rad"]
        if (type(rpos) is not list or len(rpos) != 3 or any(type(v) not in (int, float) or not math.isfinite(v) for v in rpos)
                or type(rori) is not list or len(rori) != 4 or any(type(v) not in (int, float) or not math.isfinite(v) for v in rori)
                or type(perr) not in (int, float) or not math.isfinite(perr) or perr < 0
                or type(aerr) not in (int, float) or not math.isfinite(aerr) or aerr < 0):
            raise ValueError("Gazebo 渲染位姿核验数值无效")
        result["render_pose"] = {"position": rpos, "orientation_wxyz": rori,
                                 "position_error_m": perr, "angle_error_rad": aerr}
    if sample.get("model_valid") is True:
        name, schema, step, origin, model_state = (sample[key] for key in
            ("model_name", "model_schema", "model_step", "model_origin_ns", "model_state"))
        if (type(name) is not str or not name or type(schema) is not str or not schema
                or type(step) is not int or step < 1 or type(origin) is not int or origin < 0
                or origin + step * 1_000_000 != stamp or type(model_state) is not list
                or not 1 <= len(model_state) <= 32 or any(type(v) not in (int, float) or not math.isfinite(v) for v in model_state)):
            raise ValueError("Gazebo 隔离模型状态或步号无效")
        result["model"] = {"name": name, "schema": schema, "step": step, "origin_ns": origin,
                           "state": model_state, "source": "GAZEBO_LOCKSTEP_ADAPTER_DIAGNOSTIC"}
        if "model_input_schema" in sample or "model_input_sequence" in sample or "model_input_applied_step" in sample:
            if not {"model_input_schema", "model_input_sequence", "model_input_applied_step"} <= set(sample):
                raise ValueError("Gazebo 状态插件输入标识不完整，请使用兼容版本")
            input_schema, sequence, applied = (sample["model_input_schema"], sample["model_input_sequence"],
                                                sample["model_input_applied_step"])
            if (type(input_schema) is not str or not input_schema or type(sequence) is not int or sequence < 0
                    or type(applied) is not int or not 0 <= applied <= step or ((sequence == 0) != (applied == 0))):
                raise ValueError("Gazebo 隔离模型输入标识无效")
            result["model"].update(input_schema=input_schema, input_sequence=sequence, input_applied_step=applied)
    return result
