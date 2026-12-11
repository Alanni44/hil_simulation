"""验证实际生成的视觉场景结构；不代替 Gazebo 运行验证。"""

from pathlib import Path
import unittest
import xml.etree.ElementTree as ET

from scripts.generate_gazebo_video_scene import scene


ROOT = Path(__file__).resolve().parents[1]


class GazeboVideoSceneTests(unittest.TestCase):
    def test_no_shadow_scene_changes_only_shadow_settings(self):
        original, variant = scene(), scene(shadows=False)
        for root in (original, variant):
            world = root.find("world")
            world.find("scene").remove(world.find("scene/shadows"))
            world.find("light").remove(world.find("light/cast_shadows"))
        self.assertEqual(ET.tostring(original), ET.tostring(variant))

    def test_generated_scenes_match_source_and_are_self_contained(self):
        for filename, ros2, shadows in (("hil_city.sdf", False, True), ("hil_city_ros2.sdf", True, True),
                                        ("hil_city_no_shadows.sdf", False, False)):
            with self.subTest(filename=filename):
                root = ET.parse(ROOT / "models/gazebo_video_scene" / filename).getroot()
                expected = scene(ros2_camera=ros2, shadows=shadows)
                ET.indent(expected, space="  ")
                self.assertEqual(ET.tostring(root), ET.tostring(expected))
                self.assertEqual(root.attrib["version"], "1.6")
                self.assertFalse(root.findall(".//include"))
                self.assertFalse(root.findall(".//uri"))
                world = root.find("world")
                models = world.findall("model")
                self.assertEqual(len(models), len({m.attrib["name"] for m in models}))
                for link in root.findall(".//link"):
                    for tag in ("visual", "collision", "sensor"):
                        names = [item.attrib["name"] for item in link.findall(tag)]
                        self.assertEqual(len(names), len(set(names)))
                self.assertGreaterEqual(len(root.findall(".//collision")), 100)
                self.assertGreaterEqual(len(root.findall(".//visual")), 800)
                carrier = world.find("model[@name='camera_carrier']")
                self.assertEqual(carrier.findtext("static"), "false")
                sensor = carrier.find("./link/sensor[@type='camera']")
                self.assertEqual(sensor.findtext("update_rate"), "30")
                self.assertEqual(sensor.findtext("camera/image/width"), "1280")
                self.assertEqual(sensor.findtext("camera/image/height"), "720")
                self.assertEqual(sensor.findtext("camera/image/format"), "R8G8B8")
                self.assertEqual(sensor.find("plugin") is not None, ros2)
                self.assertEqual(world.find("plugin") is not None, ros2)
                self.assertEqual(world.findtext("scene/shadows"), "true" if shadows else "false")
                self.assertEqual(world.findtext("light/cast_shadows"), "true" if shadows else "false")


if __name__ == "__main__":
    unittest.main()
