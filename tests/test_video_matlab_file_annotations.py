"""实际文件视频经过缩放、编码和 Simulink 标注解析。"""

import json
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.compare_delivery import compare_delivery
from video_injection.software_run import SoftwareVideoRun


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("matlab"), "需要 MATLAB 和 Simulink")
class MatlabFileAnnotationsTests(unittest.TestCase):
    def test_letterboxed_file_annotations_reach_simulink(self):
        with tempfile.TemporaryDirectory(prefix="hil-file-annotation-") as directory:
            root = Path(directory)
            video = root / "source.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=black:size=640x480:rate=30", "-frames:v", "1", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), capture_output=True, check=True, timeout=30)
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                sink_port = reserve.getsockname()[1]
            ready, result = root / "ready", root / "result.json"
            command = ("try, addpath('{}'); test_hil_video_simulink_stream({},'{}','{}',false,true,64,8192); "
                       "exit(0); catch e, disp(getReport(e,'extended')); exit(1); end").format(
                           ROOT / "matlab_scripts", sink_port, ready, result)
            matlab = receiver = None
            try:
                with VideoCatalog(root / "catalog.sqlite") as catalog:
                    asset = catalog.register(video, operator="试验员")
                    catalog.add_annotation(asset, 0, label="文件目标", phase="巡航", operator="试验员",
                                           details={"bounding_box": {"x": 100, "y": 50, "width": 100, "height": 100}})
                    for index in range(39):
                        catalog.add_annotation(asset, 0, label="附加目标{}".format(index), phase="巡航",
                                               operator="试验员", details={})
                    policy = catalog.add_policy(asset, run_id="R1", model_version="M", scene_version="S",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                    matlab = subprocess.Popen(("matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r", command),
                                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                    deadline = time.monotonic() + 90
                    while not ready.exists():
                        if matlab.poll() is not None:
                            self.fail("Simulink 未就绪：" + matlab.communicate(timeout=5)[0])
                        if time.monotonic() > deadline:
                            self.fail("Simulink 就绪超时")
                        time.sleep(0.1)
                    time.sleep(1)
                    receiver = subprocess.Popen((sys.executable, "-u", "-m", "video_injection.target_receiver_cli",
                        "--bind", "127.0.0.1", "--port", "0", "--sink-host", "127.0.0.1", "--sink-port", str(sink_port),
                        "--run-id", "R1", "--seconds", "5", "--decoder", "native57", "--report", str(root / "receiver.json")),
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
                    listening = json.loads(receiver.stdout.readline())
                    with SoftwareVideoRun(catalog, policy, tuple(listening["bind"])) as run:
                        self.assertTrue(run.prepare(timeout=10))
                        run.advance(1000, manual_trigger=True)
                        sender_report = run.export_report(root / "sender.json")
                    output, _ = matlab.communicate(timeout=30)
                    self.assertEqual(matlab.returncode, 0, output)
                    data = json.loads(result.read_text(encoding="utf-8"))
                    self.assertEqual(data["annotation_status"], 3)
                    self.assertEqual(data["annotation_count"], 40)
                    self.assertEqual(data["annotation_first_label"], "文件目标")
                    self.assertTrue(data["annotation_first_box_valid"])
                    self.assertEqual(data["annotation_first_box"], [310, 75, 150, 150])
                    self.assertFalse(data["state_valid"])
                    _, error = receiver.communicate(timeout=15)
                    self.assertEqual(receiver.returncode, 0, error)
                    report = json.loads((root / "receiver.json").read_text())
                    self.assertEqual(report["frames"][0]["status"], "PEER_BYTES_ACKNOWLEDGED")
                    comparison = compare_delivery(sender_report, report)
                    self.assertEqual(comparison["status"], "OBSERVED_DELIVERY_RECORDS_MATCH")
                    self.assertEqual((comparison["sent"], comparison["receiver_acknowledged"]), (1, 1))
                    self.assertEqual(comparison["algorithm_consumption"], "NOT_VERIFIED")
                    self.assertEqual(comparison["model_application"], "NOT_VERIFIED")
            finally:
                if receiver is not None:
                    if receiver.poll() is None:
                        receiver.terminate()
                    receiver.communicate(timeout=10)
                if matlab is not None and matlab.poll() is None:
                    matlab.terminate()
                    matlab.communicate(timeout=10)
