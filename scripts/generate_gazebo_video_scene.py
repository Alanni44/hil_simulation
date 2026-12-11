#!/usr/bin/env python3
"""生成离线可复现的 Gazebo Classic 城市视觉联调场景。"""

import argparse
import math
from pathlib import Path
import xml.etree.ElementTree as ET


def add(parent, tag, value=None, **attributes):
    element = ET.SubElement(parent, tag, attributes)
    if value is not None:
        element.text = str(value)
    return element


def vector(values):
    return " ".join(format(value, ".6g") for value in values)


def shape(link, name, size, pose, color, *, collision=False):
    visual = add(link, "visual", name=name)
    add(visual, "pose", vector(pose))
    geometry = add(visual, "geometry")
    box = add(geometry, "box")
    add(box, "size", vector(size))
    material = add(visual, "material")
    add(material, "ambient", vector(color))
    add(material, "diffuse", vector(color))
    if collision:
        collider = add(link, "collision", name=name + "_collision")
        add(collider, "pose", vector(pose))
        geometry = add(collider, "geometry")
        add(add(geometry, "box"), "size", vector(size))


def static_model(world, name):
    model = add(world, "model", name=name)
    add(model, "static", "true")
    return add(model, "link", name="geometry")


def scene(*, ros2_camera=False, shadows=True):
    root = ET.Element("sdf", {"version": "1.6"})
    world = add(root, "world", name="hil_city")
    if ros2_camera:
        state = add(world, "plugin", name="hil_ros2_state", filename="libgazebo_ros_state.so")
        ros = add(state, "ros")
        add(ros, "namespace", "/hil")
        add(state, "update_rate", "100")
    physics = add(world, "physics", name="default_physics", type="ode")
    add(physics, "max_step_size", "0.001")
    add(physics, "real_time_update_rate", "1000")
    add(world, "gravity", "0 0 -9.81")
    environment = add(world, "scene")
    add(environment, "ambient", "0.45 0.45 0.45 1")
    add(environment, "background", "0.62 0.76 0.9 1")
    add(environment, "shadows", "true" if shadows else "false")
    sun = add(world, "light", name="sun", type="directional")
    add(sun, "pose", "0 0 120 0 0 0")
    add(sun, "cast_shadows", "true" if shadows else "false")
    add(sun, "diffuse", "0.9 0.9 0.85 1")
    add(sun, "specular", "0.1 0.1 0.1 1")
    add(sun, "direction", "-0.5 0.2 -0.84")
    attenuation = add(sun, "attenuation")
    for key, value in (("range", 1000), ("constant", 0.9), ("linear", 0.01), ("quadratic", 0.001)):
        add(attenuation, key, value)

    terrain = static_model(world, "terrain")
    shape(terrain, "ground", (400, 400, 0.2), (0, 0, -0.1, 0, 0, 0), (0.28, 0.36, 0.23, 1), collision=True)
    roads = static_model(world, "road_network")
    for index, center in enumerate(range(-144, 145, 48)):
        shape(roads, "east_west_{}".format(index), (360, 12, 0.02), (0, center, 0.011, 0, 0, 0), (0.18, 0.18, 0.2, 1))
        shape(roads, "north_south_{}".format(index), (12, 360, 0.025), (center, 0, 0.014, 0, 0, 0), (0.18, 0.18, 0.2, 1))
        for marker, pos in enumerate(range(-164, 165, 8)):
            shape(roads, "ew_line_{}_{}".format(index, marker), (3, 0.18, 0.01), (pos, center, 0.032, 0, 0, 0), (0.95, 0.88, 0.55, 1))
            shape(roads, "ns_line_{}_{}".format(index, marker), (0.18, 3, 0.01), (center, pos, 0.034, 0, 0, 0), (0.95, 0.88, 0.55, 1))

    city = static_model(world, "city_buildings")
    colors = ((0.63, 0.62, 0.56, 1), (0.52, 0.59, 0.65, 1), (0.68, 0.54, 0.45, 1), (0.72, 0.69, 0.62, 1))
    for row, y in enumerate(range(-120, 121, 48)):
        for column, x in enumerate(range(-120, 121, 48)):
            for unit, offset in enumerate((-8, 8)):
                height = 8 + ((row * 19 + column * 11 + unit * 7) % 7) * 4
                name = "building_{}_{}_{}".format(row, column, unit)
                shape(city, name, (13, 27, height), (x + offset, y, height / 2, 0, 0, 0),
                      colors[(row + column + unit) % len(colors)], collision=True)
                shape(city, name + "_roof", (13.5, 27.5, 0.35), (x + offset, y, height + 0.2, 0, 0, 0), (0.25, 0.27, 0.28, 1))

    landmarks = static_model(world, "landmarks")
    shape(landmarks, "landing_pad", (22, 22, 0.04), (-168, -168, 0.03, 0, 0, 0), (0.14, 0.14, 0.14, 1))
    for i, (x, y, width, length) in enumerate(((-173, -168, 1, 12), (-163, -168, 1, 12), (-168, -168, 11, 1))):
        shape(landmarks, "landing_h_{}".format(i), (width, length, 0.02), (x, y, 0.06, 0, 0, 0), (0.95, 0.95, 0.9, 1))
    for i, (x, y) in enumerate(((-156, -144), (-144, -156), (0, -96), (48, 0), (96, 96), (144, -48))):
        shape(landmarks, "barrier_{}".format(i), (6, 1.5, 1.5), (x, y, 0.75, 0, 0, 0), (0.9, 0.3, 0.08, 1), collision=True)
        shape(landmarks, "barrier_stripe_{}".format(i), (6.02, 0.03, 0.25), (x, y - 0.765, 1.0, 0, 0, 0), (0.95, 0.95, 0.95, 1))
    for i, (x, y, z) in enumerate(((-120, -96, 2.2), (-24, -48, 2.2), (72, 48, 2.2), (120, 96, 2.2))):
        shape(landmarks, "target_{}".format(i), (0.3, 3, 3), (x, y, z, 0, 0, 0), (0.95, 0.95, 0.95, 1), collision=True)
        shape(landmarks, "target_center_{}".format(i), (0.05, 1.2, 1.2), (x - 0.18, y, z, 0, 0, 0), (0.8, 0.05, 0.05, 1))

    vegetation = static_model(world, "vegetation")
    for i in range(30):
        x = -178 + (i % 10) * 39
        y = -182 + (i // 10) * 178
        shape(vegetation, "trunk_{}".format(i), (0.8, 0.8, 4), (x, y, 2, 0, 0, 0), (0.35, 0.22, 0.12, 1), collision=True)
        shape(vegetation, "canopy_{}".format(i), (4, 4, 4), (x, y, 5, 0, 0, 0), (0.15 + 0.02 * (i % 4), 0.38, 0.14, 1))

    # 摄像机载体仅是可移动的无动力测试载体，不代表任何飞行器动力学。
    carrier = add(world, "model", name="camera_carrier")
    add(carrier, "static", "false")
    add(carrier, "pose", vector((-166, -166, 24, 0, 0, math.pi / 4)))
    link = add(carrier, "link", name="camera_mount")
    add(link, "gravity", "false")
    add(link, "kinematic", "true")
    inertial = add(link, "inertial")
    add(inertial, "mass", "1")
    inertia = add(inertial, "inertia")
    for key, value in (("ixx", 0.1), ("iyy", 0.1), ("izz", 0.1), ("ixy", 0), ("ixz", 0), ("iyz", 0)):
        add(inertia, key, value)
    shape(link, "body", (1.2, 0.7, 0.2), (0, 0, 0, 0, 0, 0), (0.08, 0.1, 0.12, 1))
    sensor = add(link, "sensor", name="forward_camera", type="camera")
    add(sensor, "pose", "0.65 0 0 0 0.35 0")
    add(sensor, "always_on", "true")
    add(sensor, "update_rate", "30")
    add(sensor, "visualize", "false")
    if ros2_camera:
        plugin = add(sensor, "plugin", name="hil_ros2_camera", filename="libgazebo_ros_camera.so")
        ros = add(plugin, "ros")
        add(ros, "namespace", "/hil")
        add(plugin, "camera_name", "camera")
        add(plugin, "frame_name", "hil_camera_optical")
    camera = add(sensor, "camera", name="forward")
    add(camera, "horizontal_fov", "1.3962634")
    camera_image = add(camera, "image")
    add(camera_image, "width", "1280")
    add(camera_image, "height", "720")
    add(camera_image, "format", "R8G8B8")
    clip = add(camera, "clip")
    add(clip, "near", "0.1")
    add(clip, "far", "350")
    return root


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="新建 SDF 文件；不会覆盖现有文件")
    parser.add_argument("--ros2-camera", action="store_true", help="加入 Gazebo Classic ROS 2 相机插件")
    parser.add_argument("--no-shadows", action="store_true", help="关闭阴影，保留场景物体和相机参数")
    parser.add_argument("--replace-generated", action="store_true", help="重新生成时显式覆盖输出文件")
    args = parser.parse_args()
    root = scene(ros2_camera=args.ros2_camera, shadows=not args.no_shadows)
    ET.indent(root, space="  ")
    with args.output.open("wb" if args.replace_generated else "xb") as output:
        ET.ElementTree(root).write(output, encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    main()
