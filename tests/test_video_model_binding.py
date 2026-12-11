"""通过真实 HTTP 服务和现有不同机型契约检查接入配置。"""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from video_injection.management_http import VideoManagementServer


ROOT = Path(__file__).resolve().parents[1]


class ModelBindingTests(unittest.TestCase):
    def test_configures_existing_models_and_rejects_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            server = VideoManagementServer(Path(directory) / "video.sqlite")
            thread = server.serve_in_thread()
            url = "http://{}:{}/api/video/model-binding-check".format(*server.address)

            def check(binding):
                request = Request(url, data=json.dumps(binding).encode(), headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=5) as response:
                    return json.load(response)

            try:
                configs = (("quadrotor_hil", ROOT / "artifacts/z_mission/model/hil_contract.json", "multirotor"),
                           ("fixed_wing_hil", ROOT / "artifacts/generic_models/fixed_wing/hil_contract.json", "fixed_wing"))
                for name, contract, kind in configs:
                    binding = {"format": "HIL_VIDEO_MODEL_BINDING_V1", "model_name": name,
                               "contract": str(contract), "model_port": 9997, "entity": "camera_carrier",
                               "origin_enu_m": [-166, -166, 24], "camera_topic": "/gazebo/example/camera/image"}
                    result = check(binding)
                    self.assertEqual(result["model_name"], name)
                    self.assertEqual(result["vehicle_kind"], kind)
                    self.assertEqual(result["contract_sha256"], hashlib.sha256(contract.read_bytes()).hexdigest())
                    self.assertEqual(result["runtime_model"], "NOT_CHECKED")
                    self.assertEqual(result["camera"], "NOT_CHECKED")
                    self.assertFalse(result["synchronization_qualified"])
                    for bad in (dict(binding, model_name="other"), dict(binding, model_port=0),
                                dict(binding, camera_topic="relative"), dict(binding, origin_enu_m=[0, 1])):
                        with self.assertRaises(HTTPError) as error:
                            check(bad)
                        self.assertEqual(error.exception.code, 400)
            finally:
                server.close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
