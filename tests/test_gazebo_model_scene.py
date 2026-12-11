"""隔离场景生成，不修改源文件、不覆盖已有文件。"""

from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from scripts.prepare_gazebo_model_scene import DEFAULT_SCENE, prepare_scene


class GazeboModelSceneTests(unittest.TestCase):
    def test_new_scene_uses_explicit_adapter_and_does_not_overwrite(self):
        before = DEFAULT_SCENE.read_bytes()
        with tempfile.TemporaryDirectory(prefix="hil-scene-prepare-") as directory:
            root = Path(directory)
            plugin, adapter = root / "plugin.so", root / "model.so"
            plugin.touch(); adapter.touch()
            output = root / "world.sdf"
            result = prepare_scene(DEFAULT_SCENE, output, plugin, entity="camera_carrier", sensor="forward_camera",
                                   model_adapter=adapter, initial_input=[0.1, 0.2])
            self.assertEqual(result["scope"], "ISOLATED_DIAGNOSTIC_NOT_FORMAL_MODEL")
            camera = ET.parse(output).getroot().find(".//model[@name='camera_carrier']/link/sensor[@name='forward_camera']")
            added = camera.find("plugin[@name='hil_camera_state_diagnostic']")
            self.assertEqual(added.get("filename"), "plugin.so")
            self.assertEqual(added.findtext("model_adapter"), str(adapter))
            self.assertEqual([float(value) for value in added.findtext("model_input").split()], [0.1, 0.2])
            content = output.read_bytes()
            with self.assertRaises(FileExistsError):
                prepare_scene(DEFAULT_SCENE, output, plugin, entity="camera_carrier", sensor="forward_camera")
            self.assertEqual(output.read_bytes(), content)
            with self.assertRaises(ValueError):
                prepare_scene(DEFAULT_SCENE, root / "bad.sdf", plugin, entity="missing", sensor="forward_camera")
        self.assertEqual(DEFAULT_SCENE.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
