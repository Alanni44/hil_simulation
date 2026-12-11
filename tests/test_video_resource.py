import hashlib
from dataclasses import replace
from decimal import Decimal
import os
from pathlib import Path
import subprocess
import json
import sys
import tempfile
import time
import unittest

from video_injection.resources import VideoResourceError, inspect_mp4
from video_injection.scheduler import VideoScheduler
from video_injection.decode import decode_frame
from video_injection.prefetch import VideoPrefetch
from video_injection.playback import VideoPlayback
from video_injection.encoded_prefetch import EncodedVideoPlayback


class VideoResourceTests(unittest.TestCase):
    def test_missing_relative_video_reports_working_directory_in_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run((sys.executable, "-m", "video_injection", "视频文件.mp4"),
                                    cwd=directory, capture_output=True, text=True,
                                    env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("视频文件不存在：视频文件.mp4", result.stderr)
            self.assertIn(directory, result.stderr)
            self.assertIn("相对路径", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_missing_video_with_scanner_reports_working_directory_before_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            command = (sys.executable, "-m", "video_injection.catalog_cli", "--db", str(Path(directory) / "catalog.sqlite"),
                       "register", "视频文件.mp4", "--operator", "试验员", "--clamav-executable", "/bin/false",
                       "--clamav-db", directory)
            result = subprocess.run(command, cwd=directory, capture_output=True, text=True,
                                    env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("视频文件不存在：视频文件.mp4", result.stderr)
            self.assertIn(directory, result.stderr)
            self.assertIn("相对路径", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_closing_full_looping_prefetch_stops_real_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=30", "-frames:v", "4", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            playback = EncodedVideoPlayback(inspect_mp4(source), loop=True, capacity=2)
            try:
                self.assertTrue(playback.prepare(timeout=5))
                deadline = time.monotonic() + 5
                while playback._queue.qsize() < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(playback._queue.qsize(), 2)
            finally:
                playback.close()
            self.assertFalse(playback._thread.is_alive())
            self.assertIsNotNone(playback._encoder._process.poll())
            self.assertIsNotNone(playback._decoder._process.poll())
            self.assertTrue(playback._queue.empty())

    def test_real_mp4_is_decoded_and_indexed_in_display_order(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc=size=64x64:rate=30", "-frames:v", "4", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(path)), check=True, capture_output=True)
            asset = inspect_mp4(path)
            with self.assertRaisesRegex(VideoResourceError, "超时"):
                inspect_mp4(path, timeout=0.000001)
            self.assertEqual(asset.sha256, hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual((asset.codec, asset.width, asset.height, asset.pixel_format),
                             ("h264", 64, 64, "yuv420p"))
            self.assertEqual(asset.average_frame_rate, "30/1")
            probe = subprocess.run(("/usr/bin/ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                    "stream=duration", "-of", "json", str(path)), check=True, capture_output=True, text=True)
            self.assertEqual(asset.duration_us, int(Decimal(json.loads(probe.stdout)["streams"][0]["duration"]) * 1_000_000))
            self.assertEqual([frame.index for frame in asset.frames], [0, 1, 2, 3])
            self.assertEqual([frame.pts_us for frame in asset.frames], [0, 33333, 66667, 100000])
            self.assertTrue(asset.frames[0].keyframe)
            command = subprocess.run((sys.executable, "-m", "video_injection", str(path)),
                                     check=True, capture_output=True, text=True)
            self.assertEqual(json.loads(command.stdout)["sha256"], asset.sha256)
            decoded = decode_frame(asset, 1)
            self.assertEqual((decoded.frame_index, decoded.pts_us, decoded.width, decoded.height,
                              decoded.pixel_format), (1, 33333, 1280, 720, "yuv420p"))
            self.assertEqual(len(decoded.pixels), 1280 * 720 * 3 // 2)
            self.assertEqual(decoded.pixels_sha256, hashlib.sha256(decoded.pixels).hexdigest())
            self.assertEqual(decoded.pixels_sha256, asset.frames[1].pixels_sha256)
            self.assertEqual(len(asset.frames[0].pixels_sha256), 64)
            wrong_first = replace(asset.frames[0], pixels_sha256="0" * 64)
            wrong_index = replace(asset, frames=(wrong_first,) + asset.frames[1:])
            with self.assertRaisesRegex(VideoResourceError, "帧哈希"):
                decode_frame(wrong_index, 0)
            with VideoPrefetch(wrong_index) as prefetch:
                with self.assertRaisesRegex(VideoResourceError, "帧哈希"):
                    prefetch.take(0, timeout=5)
            legacy_index = replace(asset, frames=tuple(replace(frame, pixels_sha256=None) for frame in asset.frames))
            self.assertEqual(decode_frame(legacy_index, 1).pixels_sha256, decoded.pixels_sha256)
            self.assertNotEqual(decoded.pixels_sha256, decode_frame(asset, 3).pixels_sha256)
            with VideoPrefetch(asset, capacity=2) as prefetch:
                first = prefetch.take(0, timeout=5)
                self.assertEqual(first.pixels_sha256, decode_frame(asset, 0).pixels_sha256)
                second = prefetch.take(1, timeout=5)
                self.assertEqual(second.pixels_sha256, decoded.pixels_sha256)
                last = prefetch.take(3, timeout=5)
                self.assertEqual(last.pixels_sha256, decode_frame(asset, 3).pixels_sha256)
                with self.assertRaises(ValueError):
                    prefetch.take(2)
            with VideoPrefetch(asset, ffmpeg=Path("/bin/false")) as prefetch:
                with self.assertRaises(VideoResourceError):
                    prefetch.take(0, timeout=1)
            with VideoPlayback(asset, capacity=2) as playback:
                playback.start(1000)
                item = playback.advance(1000, wait_timeout=5)
                self.assertEqual((item.decision.due_step, item.frame.frame_index), (1000, 0))
                item = playback.advance(1067, wait_timeout=5)
                self.assertEqual((item.decision.dropped_before, item.frame.frame_index), (1, 2))
                self.assertEqual(item.frame.pixels_sha256, decode_frame(asset, 2).pixels_sha256)
                self.assertEqual(playback.scheduler.dropped_frames, 1)
            with VideoPlayback(asset, ffmpeg=Path("/bin/false")) as playback:
                playback.start(1000)
                with self.assertRaises(VideoResourceError):
                    playback.advance(1000, wait_timeout=1)
                self.assertEqual(playback.scheduler.state, "FAULT")
            with self.assertRaises(VideoResourceError):
                decode_frame(asset, 4)
            command = subprocess.run((sys.executable, "-m", "video_injection", str(path), "--frame", "1"),
                                     check=True, capture_output=True, text=True)
            self.assertEqual(json.loads(command.stdout)["decoded_frame"]["pixels_sha256"], decoded.pixels_sha256)
            scheduler = VideoScheduler(asset, loop=True, frame_duration_us=33333)
            scheduler.start(1000)
            self.assertEqual(scheduler.next_due_step, 1000)
            self.assertEqual(scheduler.advance(1000).frame_index, 0)
            self.assertEqual(scheduler.next_due_step, 1033)
            self.assertEqual(scheduler.advance(1033).frame_index, 1)
            result = scheduler.advance(1133)
            self.assertEqual((result.frame_index, result.cycle, result.dropped_before), (0, 1, 2))
            self.assertEqual(scheduler.next_due_step, 1167)
            scheduler.pause()
            scheduler.resume(1133)
            self.assertEqual(scheduler.advance(1167).frame_index, 1)
            scheduler.pause()
            with self.assertRaises(ValueError):
                scheduler.resume(1200)
            self.assertEqual(scheduler.state, "FAULT")
            path.write_bytes(path.read_bytes() + b"changed")
            with self.assertRaisesRegex(VideoResourceError, "视频资源已变化"):
                decode_frame(asset, 0)

    def test_invalid_mp4_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.mp4"
            path.write_bytes(b"not a video")
            with self.assertRaises(VideoResourceError):
                inspect_mp4(path)


if __name__ == "__main__":
    unittest.main()
