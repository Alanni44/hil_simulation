"""阶段六异常状态机全覆盖回归测试（测真实实现，零业务 mock）。"""

import json
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.resources import VideoResourceError
from video_injection.rs422_draft import SyncFrame, SyncObservation
from video_injection.rs422_playback_draft import DraftSyncPlayback
from video_injection.software_run import SoftwareVideoRun


def _make_sample(path, *, seconds=1):
    subprocess.run((sys.executable, "-m", "video_injection.sample_cli", str(path), "--seconds", str(seconds)),
                   check=True, capture_output=True, timeout=30)


class Stage6FaultMatrixTests(unittest.TestCase):
    def test_1_corrupted_asset_and_hash_mismatch_rejected(self):
        with tempfile.TemporaryDirectory(prefix="hil-s6-hash-") as directory:
            root = Path(directory)
            bad = root / "not-a-video.mp4"
            bad.write_bytes(b"corrupted-video-bytes")
            mp4 = root / "ok.mp4"
            _make_sample(mp4, seconds=1)
            with VideoCatalog(root / "video.sqlite") as catalog:
                with self.assertRaises(VideoResourceError):
                    catalog.register(bad, operator="s6")
                asset_id = catalog.register(mp4, operator="s6")
                policy_id = catalog.add_policy(asset_id, run_id="S6-HASH", model_version="M1",
                                                  scene_version="S1", trigger_kind="MODEL_STEP",
                                                  trigger_value=0, loop=False, operator="s6")
                # 篡改源视频后拒绝准备启动
                mp4.write_bytes(mp4.read_bytes() + b"\x00")
                with self.assertRaises(VideoResourceError):
                    SoftwareVideoRun(catalog, policy_id, ("127.0.0.1", 5004))

    def test_2_single_late_frame_dropped_without_retransmit_and_continues(self):
        with tempfile.TemporaryDirectory(prefix="hil-s6-late-") as directory, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            root = Path(directory)
            mp4 = root / "ok.mp4"
            _make_sample(mp4, seconds=1)
            receiver.bind(("127.0.0.1", 0))
            port = receiver.getsockname()[1]
            with VideoCatalog(root / "video.sqlite") as catalog:
                asset_id = catalog.register(mp4, operator="s6")
                policy_id = catalog.add_policy(asset_id, run_id="S6-LATE", model_version="M1",
                                                  scene_version="S1", trigger_kind="MODEL_STEP",
                                                  trigger_value=0, loop=False, operator="s6")
                with SoftwareVideoRun(catalog, policy_id, ("127.0.0.1", port)) as run:
                    self.assertTrue(run.prepare(timeout=10))
                    # 准时发送第 0 帧 (step=0)
                    run.advance(0, wait_timeout=5)
                    # 跳过第 1 帧 (due_step=33)，直接推进到 step=35 -> 丢弃 1 帧但保持 RUNNING
                    run.advance(35, wait_timeout=5)
                    self.assertEqual(run.state, "RUNNING")
                    # 准时发送第 2 帧 (due_step=67) -> 正常恢复发送
                    run.advance(67, wait_timeout=5)
                    self.assertEqual(run.state, "RUNNING")
                report = run.export_report(root / "report.json")
                self.assertEqual(report["summary"]["frames_late_dropped"], 1)
                self.assertEqual(report["summary"]["frames_sent"], 2)

    def test_3_three_consecutive_missed_frames_enter_fault_and_suppress_output(self):
        with tempfile.TemporaryDirectory(prefix="hil-s6-fault3-") as directory, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            root = Path(directory)
            mp4 = root / "ok.mp4"
            _make_sample(mp4, seconds=1)
            receiver.bind(("127.0.0.1", 0))
            port = receiver.getsockname()[1]
            with VideoCatalog(root / "video.sqlite") as catalog:
                asset_id = catalog.register(mp4, operator="s6")
                policy_id = catalog.add_policy(asset_id, run_id="S6-FAULT3", model_version="M1",
                                                  scene_version="S1", trigger_kind="MODEL_STEP",
                                                  trigger_value=0, loop=False, operator="s6")
                with SoftwareVideoRun(catalog, policy_id, ("127.0.0.1", port)) as run:
                    self.assertTrue(run.prepare(timeout=10))
                    run.advance(0, wait_timeout=5)
                    # 一次性跳过第 1/2/3 帧 (due_step=33, 67, 100) -> 连续 3 帧未按时输出进入 FAULT
                    run.advance(105, wait_timeout=5)
                    self.assertEqual(run.state, "FAULT")
                    report = run.export_report(root / "report.json")
                    self.assertEqual(report["state"], "FAULT")
                    self.assertGreaterEqual(report["summary"]["frames_late_dropped"], 3)
                    self.assertEqual(report["summary"]["frames_sent"], 1)

    def test_4_sync_unsync_regression_and_paused_clock_move_stop_output(self):
        with tempfile.TemporaryDirectory(prefix="hil-s6-sync-") as directory, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            root = Path(directory)
            mp4 = root / "ok.mp4"
            _make_sample(mp4, seconds=1)
            receiver.bind(("127.0.0.1", 0))
            port = receiver.getsockname()[1]
            with VideoCatalog(root / "video.sqlite") as catalog:
                asset_id = catalog.register(mp4, operator="s6")
                policy_id = catalog.add_policy(asset_id, run_id="S6-SYNC", model_version="M1",
                                                  scene_version="S1", trigger_kind="MODEL_STEP",
                                                  trigger_value=0, loop=False, operator="s6")
                # (a) 同步失锁 CLOCK_UNSYNC
                with SoftwareVideoRun(catalog, policy_id, ("127.0.0.1", port)) as run:
                    self.assertTrue(run.prepare(timeout=10))
                    pb = DraftSyncPlayback(run)
                    pb.apply(SyncObservation(SyncFrame(epoch=1, model_step=0, sim_time_ns=0, state="RUNNING"), time.monotonic_ns()), wait_timeout=5)
                    pb.link_expired()
                    self.assertEqual(run.state, "FAULT")
                    self.assertIn("CLOCK_UNSYNC", [e["kind"] for e in run.events])
                # (b) 时钟回退 CLOCK_REGRESSION
                with SoftwareVideoRun(catalog, policy_id, ("127.0.0.1", port)) as run:
                    self.assertTrue(run.prepare(timeout=10))
                    pb = DraftSyncPlayback(run)
                    pb.apply(SyncObservation(SyncFrame(epoch=1, model_step=0, sim_time_ns=0, state="RUNNING"), time.monotonic_ns()), wait_timeout=5)
                    pb.apply(SyncObservation(SyncFrame(epoch=1, model_step=10, sim_time_ns=10_000_000, state="RUNNING"), time.monotonic_ns()), wait_timeout=5)
                    pb.apply(SyncObservation(SyncFrame(epoch=1, model_step=5, sim_time_ns=5_000_000, state="RUNNING"), time.monotonic_ns()), wait_timeout=5)
                    self.assertEqual(run.state, "FAULT")
                    self.assertIn("CLOCK_REGRESSION", [e["kind"] for e in run.events])
                # (c) 暂停期间时钟移动 CLOCK_MOVED_WHILE_PAUSED
                with SoftwareVideoRun(catalog, policy_id, ("127.0.0.1", port)) as run:
                    self.assertTrue(run.prepare(timeout=10))
                    pb = DraftSyncPlayback(run)
                    pb.apply(SyncObservation(SyncFrame(epoch=1, model_step=0, sim_time_ns=0, state="RUNNING"), time.monotonic_ns()), wait_timeout=5)
                    pb.apply(SyncObservation(SyncFrame(epoch=1, model_step=10, sim_time_ns=10_000_000, state="PAUSED"), time.monotonic_ns()), wait_timeout=5)
                    pb.apply(SyncObservation(SyncFrame(epoch=1, model_step=11, sim_time_ns=11_000_000, state="PAUSED"), time.monotonic_ns()), wait_timeout=5)
                    self.assertEqual(run.state, "FAULT")
                    self.assertIn("CLOCK_MOVED_WHILE_PAUSED", [e["kind"] for e in run.events])

    def test_5_model_reset_faults_old_run_and_forbids_resume(self):
        with tempfile.TemporaryDirectory(prefix="hil-s6-reset-") as directory, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            root = Path(directory)
            mp4 = root / "ok.mp4"
            _make_sample(mp4, seconds=1)
            receiver.bind(("127.0.0.1", 0))
            port = receiver.getsockname()[1]
            with VideoCatalog(root / "video.sqlite") as catalog:
                asset_id = catalog.register(mp4, operator="s6")
                policy_id = catalog.add_policy(asset_id, run_id="S6-RESET", model_version="M1",
                                                  scene_version="S1", trigger_kind="MODEL_STEP",
                                                  trigger_value=0, loop=False, operator="s6")
                with SoftwareVideoRun(catalog, policy_id, ("127.0.0.1", port)) as run:
                    self.assertTrue(run.prepare(timeout=10))
                    run.advance(0, wait_timeout=5)
                    run.model_reset()
                    self.assertEqual(run.state, "FAULT")
                    self.assertIn("MODEL_RESET", [e["kind"] for e in run.events])
                    with self.assertRaises(ValueError):
                        run.resume(0)

    def test_6_video_end_non_loop_stops_and_explicit_loop_wraps(self):
        with tempfile.TemporaryDirectory(prefix="hil-s6-end-") as directory, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            root = Path(directory)
            mp4 = root / "short.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=blue:size=1280x720:rate=30", "-frames:v", "3",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4)), check=True, timeout=20)
            receiver.bind(("127.0.0.1", 0))
            port = receiver.getsockname()[1]
            with VideoCatalog(root / "video.sqlite") as catalog:
                asset_id = catalog.register(mp4, operator="s6")
                # 非循环策略：3 帧播完后自动 STOPPED
                pol_once = catalog.add_policy(asset_id, run_id="S6-ONCE", model_version="M1",
                                                 scene_version="S1", trigger_kind="MODEL_STEP",
                                                 trigger_value=0, loop=False, operator="s6")
                with SoftwareVideoRun(catalog, pol_once, ("127.0.0.1", port)) as run:
                    self.assertTrue(run.prepare(timeout=10))
                    for step in (0, 33, 67):
                        run.advance(step, wait_timeout=5)
                    self.assertEqual(run.state, "COMPLETED")
                # 显式循环策略：跨周期继续发送第 4 帧（cycle=1）
                pol_loop = catalog.add_policy(asset_id, run_id="S6-LOOP", model_version="M1",
                                                 scene_version="S1", trigger_kind="MODEL_STEP",
                                                 trigger_value=0, loop=True, operator="s6")
                with SoftwareVideoRun(catalog, pol_loop, ("127.0.0.1", port)) as run:
                    self.assertTrue(run.prepare(timeout=10))
                    for step in (0, 33, 67, 100):
                        run.advance(step, wait_timeout=5)
                    self.assertEqual(run.state, "RUNNING")
                    cycles = [e["cycle"] for e in run.events if e["kind"] == "LOCAL_UDP_SENT"]
                    self.assertIn(1, cycles)

    def test_7_receiver_peer_disconnect_records_delivery_failed_without_blocking_sender(self):
        with tempfile.TemporaryDirectory(prefix="hil-s6-disc-") as directory, \
                socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sink_server:
            root = Path(directory)
            mp4 = root / "ok.mp4"
            _make_sample(mp4, seconds=1)
            sink_server.bind(("127.0.0.1", 0))
            sink_server.listen(1)
            sink_port = sink_server.getsockname()[1]
            recv_report = root / "receiver.json"
            receiver = subprocess.Popen((
                sys.executable, "-u", "-m", "video_injection.target_receiver_cli",
                "--bind", "127.0.0.1", "--port", "0", "--sink-host", "127.0.0.1",
                "--sink-port", str(sink_port), "--run-id", "S6-DISC", "--seconds", "10",
                "--decoder", "native57", "--report", str(recv_report),
            ), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                peer, _ = sink_server.accept()
                self.assertTrue(select.select([receiver.stdout], [], [], 10)[0])
                rtp_port = json.loads(receiver.stdout.readline())["bind"][1]
                # 模拟接收端离线/断开 TCP
                peer.close()
                with VideoCatalog(root / "video.sqlite") as catalog:
                    asset_id = catalog.register(mp4, operator="s6")
                    policy_id = catalog.add_policy(asset_id, run_id="S6-DISC", model_version="M1",
                                                      scene_version="S1", trigger_kind="MODEL_STEP",
                                                      trigger_value=0, loop=False, operator="s6")
                    with SoftwareVideoRun(catalog, policy_id, ("127.0.0.1", rtp_port)) as run:
                        self.assertTrue(run.prepare(timeout=10))
                        # 发送端正常发出帧，不被对端离线阻塞
                        run.advance(0, wait_timeout=5)
                        self.assertEqual(run.state, "RUNNING")
                receiver.communicate(timeout=15)
                rep = json.loads(recv_report.read_text(encoding="utf-8"))
                self.assertEqual(rep["end_reason"], "DELIVERY_FAILED")
                self.assertTrue(any(f["status"] == "DELIVERY_FAILED" for f in rep["frames"]))
            finally:
                if receiver.poll() is None:
                    receiver.terminate()
                    receiver.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
