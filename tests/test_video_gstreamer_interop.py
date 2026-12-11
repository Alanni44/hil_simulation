"""真实 RTP 与 GStreamer 解包、解码互通；不涉及同步验收。"""

import hashlib
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest

from video_injection.decode import DecodedFrame
from video_injection.encode import encode_h264_frame
from video_injection.rtp import H264RtpPacketizer, RtpUdpSender
from video_injection.sei import extract_metadata, insert_metadata


@unittest.skipUnless(shutil.which("gst-launch-1.0") and shutil.which("gst-inspect-1.0"), "缺少 GStreamer")
class GstreamerInteropTests(unittest.TestCase):
    def test_project_rtp_h264_and_sei_reach_gstreamer(self):
        for plugin in ("udpsrc", "rtph264depay", "avdec_h264", "tee", "queue", "filesink"):
            if subprocess.run(("gst-inspect-1.0", plugin), stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode:
                self.skipTest("缺少 GStreamer 插件 " + plugin)
        with tempfile.TemporaryDirectory(prefix="hil-gst-interop-") as directory:
            compressed = Path(directory) / "received.h264"
            raw = Path(directory) / "decoded.yuv"
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            command = ["gst-launch-1.0", "-q", "-e", "udpsrc", "address=127.0.0.1", "port=" + str(port),
                       "caps=application/x-rtp,media=video,encoding-name=H264,payload=96,clock-rate=90000",
                       "!", "rtph264depay", "!", "video/x-h264,stream-format=byte-stream,alignment=au",
                       "!", "tee", "name=t", "t.", "!", "queue", "!", "filesink", "location=" + str(compressed),
                       "t.", "!", "queue", "!", "avdec_h264", "!", "video/x-raw,format=I420",
                       "!", "filesink", "location=" + str(raw)]
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                # udpsrc 在接收前需要建立管线；文件由 filesink 在启动时创建。
                deadline = time.monotonic() + 5
                while not compressed.exists() or not raw.exists():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        self.fail("GStreamer 管线未就绪")
                    time.sleep(0.02)
                pixels = bytes([80]) * (1280 * 720) + bytes([128]) * (1280 * 720 // 2)
                frame = DecodedFrame("0" * 64, 0, 0, 1280, 720, "yuv420p", hashlib.sha256(pixels).hexdigest(), pixels)
                encoded = encode_h264_frame(frame)
                packetizer = H264RtpPacketizer(ssrc=123)
                with RtpUdpSender(("127.0.0.1", port)) as sender:
                    for index in range(6):
                        metadata = {"schema": "HIL_VIDEO_SEI_V1", "run_id": "GST-INTEROP",
                                    "frame_index": index, "model_step": index * 40}
                        access_unit, _ = insert_metadata(encoded, metadata)
                        sender.send(packetizer.packetize(access_unit, model_step=index * 40))
                        time.sleep(0.05)
                time.sleep(0.5)
                process.send_signal(signal.SIGINT)
                _, error = process.communicate(timeout=10)
                # gst-launch 在 SIGINT 后发送 EOS；部分版本仍以 2 返回。
                self.assertIn(process.returncode, (0, 2), error.decode(errors="replace"))
                metadata = extract_metadata(compressed.read_bytes())
                self.assertEqual([item["metadata"]["frame_index"] for item in metadata], list(range(6)))
                self.assertEqual(raw.stat().st_size, 6 * len(pixels))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=5)
