"""基于现有场景创建独立的 Gazebo 相机状态/模型诊断场景，不覆盖文件。"""

import argparse
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCENE = ROOT / "models/gazebo_video_scene/hil_city.sdf"


def prepare_scene(source, output, plugin, *, entity, sensor, model_adapter=None, initial_input=None,
                  camera_width=None, camera_height=None):
    source, output, plugin = Path(source), Path(output), Path(plugin)
    if not source.is_file() or not plugin.is_absolute() or not plugin.is_file():
        raise ValueError("源场景必须存在，插件必须为已存在的绝对路径")
    if not entity.strip() or not sensor.strip():
        raise ValueError("实体和相机传感器名称不能为空")
    if model_adapter is not None:
        model_adapter = Path(model_adapter)
        if not model_adapter.is_absolute() or not model_adapter.is_file():
            raise ValueError("模型适配器必须为已存在的绝对路径")
    if initial_input is not None:
        if model_adapter is None or not 1 <= len(initial_input) <= 32 or any(not math.isfinite(value) for value in initial_input):
            raise ValueError("初始输入须与模型适配器同时提供，且为 1–32 个有限数值")
    tree = ET.parse(source)
    matches = [model for model in tree.getroot().iter("model") if model.get("name") == entity]
    if len(matches) != 1:
        raise ValueError("场景中须恰有一个指定实体")
    cameras = [item for item in matches[0].iter("sensor") if item.get("name") == sensor and item.get("type") == "camera"]
    if len(cameras) != 1:
        raise ValueError("实体中须恰有一个指定相机传感器")
    if any(item.get("name") == "hil_camera_state_diagnostic" for item in cameras[0].findall("plugin")):
        raise ValueError("场景已包含同名诊断插件")
    if camera_width is not None or camera_height is not None:
        if (camera_width is None or camera_height is None or not 2 <= camera_width <= 8192
                or camera_width % 2 or not 2 <= camera_height <= 8192 or camera_height % 2):
            raise ValueError("相机宽高须同时指定且为 2–8192 的偶数")
        img_node = cameras[0].find("camera/image")
        if img_node is not None:
            w_node, h_node = img_node.find("width"), img_node.find("height")
            if w_node is not None and h_node is not None:
                w_node.text = str(camera_width)
                h_node.text = str(camera_height)
    node = ET.SubElement(cameras[0], "plugin", {"name": "hil_camera_state_diagnostic", "filename": plugin.name})
    ET.SubElement(node, "entity").text = entity
    if model_adapter is not None:
        ET.SubElement(node, "model_adapter").text = str(model_adapter)
    if initial_input is not None:
        ET.SubElement(node, "model_input").text = " ".join(format(value, ".17g") for value in initial_input)
    with output.open("xb") as target:
        tree.write(target, encoding="utf-8", xml_declaration=True)
    return {"world": str(output.resolve()), "plugin_dir": str(plugin.parent), "entity": entity,
            "sensor": sensor, "model_adapter": None if model_adapter is None else str(model_adapter),
            "initial_input": initial_input, "scope": "ISOLATED_DIAGNOSTIC_NOT_FORMAL_MODEL"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SCENE)
    parser.add_argument("--output", type=Path, required=True, help="新建 SDF 路径")
    parser.add_argument("--plugin", type=Path, required=True, help="已构建插件绝对路径")
    parser.add_argument("--entity", default="camera_carrier")
    parser.add_argument("--sensor", default="forward_camera")
    parser.add_argument("--model-adapter", type=Path)
    parser.add_argument("--initial-input", type=float, nargs="+", help="模型适配器定义的输入向量")
    parser.add_argument("--camera-width", type=int, help="可选：覆盖临时场景相机宽度（如 1920）")
    parser.add_argument("--camera-height", type=int, help="可选：覆盖临时场景相机高度（如 1080）")
    args = parser.parse_args()
    try:
        result = prepare_scene(args.source, args.output, args.plugin, entity=args.entity, sensor=args.sensor,
                               model_adapter=args.model_adapter, initial_input=args.initial_input,
                               camera_width=args.camera_width, camera_height=args.camera_height)
    except (OSError, ValueError, ET.ParseError) as exc:
        parser.exit(1, "隔离场景准备失败：{}\n".format(exc))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
