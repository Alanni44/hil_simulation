"""目标框坐标与实际缩放补边图像的对应关系。"""

from pathlib import Path
import socket
import subprocess
import tempfile
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.annotation_geometry import inspect_geometry
from video_injection.decode import decode_frame
from video_injection.rtp_probe import reassemble_h264
from video_injection.sei import extract_metadata
from video_injection.software_run import SoftwareVideoRun


class AnnotationGeometryTests(unittest.TestCase):
    def test_rotated_video_does_not_get_guessed_coordinates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, rotated = root / "source.mp4", root / "rotated.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=black:size=640x480:rate=30", "-frames:v", "1", "-c:v", "libx264", str(source)),
                           check=True, capture_output=True)
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-i", str(source), "-c", "copy", "-metadata:s:v:0",
                            "rotate=90", str(rotated)), check=True, capture_output=True)
            with VideoCatalog(root / "catalog.sqlite") as catalog:
                asset_id = catalog.register(rotated, operator="试验员")
                self.assertEqual(inspect_geometry(catalog.load_asset(asset_id))["status"], "UNAVAILABLE_ROTATION")

    def test_source_box_maps_to_actual_letterboxed_frame_and_sei(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "box.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=black:size=640x480:rate=30", "-vf", "drawbox=x=100:y=50:w=100:h=100:color=white:t=100",
                            "-frames:v", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)),
                           check=True, capture_output=True)
            with VideoCatalog(root / "catalog.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(3)
                asset_id = catalog.register(source, operator="试验员")
                catalog.add_annotation(asset_id, 0, label="目标", phase="巡航", operator="试验员",
                                       details={"bounding_box": {"x": 100, "y": 50, "width": 100, "height": 100}})
                policy = catalog.add_policy(asset_id, run_id="R1", model_version="M", scene_version="S",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                asset = catalog.load_asset(asset_id)
                decoded = decode_frame(asset, 0)
                self.assertGreater(decoded.pixels[150 * 1280 + 385], 200)
                self.assertLess(decoded.pixels[150 * 1280 + 300], 40)
                with SoftwareVideoRun(catalog, policy, receiver.getsockname()) as run:
                    self.assertTrue(run.prepare(timeout=5))
                    run.advance(1000, manual_trigger=True)
                    packets = []
                    while not packets or not packets[-1][1] & 0x80:
                        packets.append(receiver.recv(2048))
                    metadata = extract_metadata(reassemble_h264(packets))[0]["metadata"]
                    annotation = metadata["annotations"][0]
                    self.assertEqual(annotation["bounding_box_coordinate_space"], "SOURCE_PIXELS")
                    self.assertEqual(annotation["details"]["bounding_box"],
                                     {"x": 100, "y": 50, "width": 100, "height": 100})
                    self.assertEqual(annotation["output_bounding_box"],
                                     {"x": 310, "y": 75, "width": 150, "height": 150})
                    self.assertEqual(metadata["annotation_geometry"]["status"], "MAPPED")
                    self.assertEqual(metadata["annotation_geometry"]["offset_x"], 160)


if __name__ == "__main__":
    unittest.main()
