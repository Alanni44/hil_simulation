"""伪终端草案帧驱动真实视频和本机 UDP；不作为实体同步证据。"""

import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import tty
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.rs422_draft import SyncFdReader, SyncFrame, encode_frame
from video_injection.rs422_playback_draft import DraftSyncPlayback, DualDraftFdPump, DualDraftSyncPlayback
from video_injection.rtp_probe import reassemble_h264
from video_injection.sei import extract_metadata
from video_injection.software_run import SoftwareVideoRun


class DraftSyncPlaybackTests(unittest.TestCase):
    def test_active_running_batch_uses_latest_observation_without_hiding_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "4", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            ports = [os.openpty(), os.openpty()]
            try:
                for _, slave in ports:
                    tty.setraw(slave)
                with VideoCatalog(root / "catalog.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(3)
                    asset = catalog.register(video, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                    with SoftwareVideoRun(catalog, policy, receiver.getsockname(), max_late_steps=1) as run:
                        self.assertTrue(run.prepare(timeout=5))
                        dual = DualDraftSyncPlayback(run, max_age_ns=2_000_000_000)
                        pump = DualDraftFdPump(dual, primary_fd=ports[0][1], secondary_fd=ports[1][1])
                        def frame(step, state="RUNNING"):
                            return encode_frame(SyncFrame(7, step, step * 1_000_000, state))
                        def receive():
                            packets = []
                            while not packets or not packets[-1][1] & 0x80:
                                packets.append(receiver.recv(2048))
                            return extract_metadata(reassemble_h264(packets))[0]["metadata"]
                        os.write(ports[0][0], frame(1000))
                        pump.step(1, manual_trigger=True)
                        receive()
                        os.write(ports[0][0], frame(1033) + frame(1034))
                        pump.step(1, wait_timeout=5)
                        metadata = receive()
                        self.assertEqual((metadata["model_step"], metadata["observed_model_step"]), (1033, 1034))
                        merged = next(event for event in run.events if event["kind"] == "DRAFT_BATCH_COALESCED")
                        self.assertEqual((merged["skipped_observations"], merged["first_observed_step"],
                                          merged["last_observed_step"]), (1, 1033, 1034))
                        os.write(ports[0][0], frame(1034, "PAUSED") + frame(1034))
                        pump.step(1)
                        self.assertEqual(run.state, "RUNNING")
                        self.assertEqual([event["kind"] for event in run.events if event["kind"] in ("PAUSED", "RESUMED")],
                                         ["PAUSED", "RESUMED"])
            finally:
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)

    def test_fd_pump_wait_is_bounded_by_observation_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "2", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            ports = [os.openpty(), os.openpty()]
            try:
                for _, slave in ports:
                    tty.setraw(slave)
                with VideoCatalog(root / "catalog.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    asset = catalog.register(video, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                    with SoftwareVideoRun(catalog, policy, receiver.getsockname()) as run:
                        self.assertTrue(run.prepare(timeout=5))
                        dual = DualDraftSyncPlayback(run, max_age_ns=500_000_000)
                        pump = DualDraftFdPump(dual, primary_fd=ports[0][1], secondary_fd=ports[1][1])
                        os.write(ports[0][0], encode_frame(SyncFrame(1, 0, 0, "RUNNING")))
                        self.assertEqual(len(pump.step(1, manual_trigger=True)), 1)
                        self.assertEqual(pump.step(2), [])
                        self.assertEqual(run.state, "FAULT")
                        self.assertEqual(run.events[-1]["kind"], "CLOCK_UNSYNC")
                        observed = next(event for event in run.events if event["kind"] == "DRAFT_SYNC_OBSERVED")
                        fault_delay = run.events[-1]["local_monotonic_ns"] - observed["received_monotonic_ns"]
                        self.assertGreaterEqual(fault_delay, 500_000_000)
                        self.assertLess(fault_delay, 1_500_000_000)
            finally:
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)

    def test_fd_pump_uses_live_standby_when_active_pty_closes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=30", "-frames:v", "4", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            ports = [list(os.openpty()), list(os.openpty())]
            try:
                for _, slave in ports:
                    tty.setraw(slave)
                with VideoCatalog(root / "catalog.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(3)
                    asset = catalog.register(video, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                    with SoftwareVideoRun(catalog, policy, receiver.getsockname(), max_late_steps=1) as run:
                        self.assertTrue(run.prepare(timeout=5))
                        dual = DualDraftSyncPlayback(run, max_age_ns=2_000_000_000)
                        pump = DualDraftFdPump(dual, primary_fd=ports[0][1], secondary_fd=ports[1][1])
                        os.write(ports[0][0], encode_frame(SyncFrame(7, 1000, 1_000_000_000, "RUNNING")))
                        self.assertEqual(pump.step(2, manual_trigger=True)[0].frame.frame_index, 0)
                        while not (receiver.recv(2048)[1] & 0x80):
                            pass
                        os.write(ports[1][0], encode_frame(SyncFrame(7, 1033, 1_033_000_000, "RUNNING")) +
                                 encode_frame(SyncFrame(7, 1034, 1_034_000_000, "RUNNING")))
                        self.assertEqual(pump.step(2), [])
                        os.close(ports[0][0])
                        ports[0][0] = None
                        self.assertEqual(pump.step(2, wait_timeout=5)[0].frame.frame_index, 1)
                        self.assertEqual(dual.active, "secondary")
                        merged = next(event for event in run.events if event["kind"] == "DRAFT_BATCH_COALESCED")
                        self.assertEqual((merged["channel"], merged["last_observed_step"]), ("secondary", 1034))
                        while not (receiver.recv(2048)[1] & 0x80):
                            pass
                        os.close(ports[1][0])
                        ports[1][0] = None
                        self.assertEqual(pump.step(2), [])
                        self.assertEqual(run.state, "FAULT")
                        self.assertEqual(run.events[-1]["kind"], "CLOCK_UNSYNC")
                        self.assertEqual(sum(event["kind"] == "DRAFT_LINK_IO_CLOSED" for event in run.events), 2)
            finally:
                for master, slave in ports:
                    if master is not None:
                        os.close(master)
                    os.close(slave)

    def test_two_pty_links_failover_then_both_expire(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=30", "-frames:v", "4", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            ports = [os.openpty(), os.openpty()]
            try:
                for _, slave in ports:
                    tty.setraw(slave)
                readers = [SyncFdReader(slave) for _, slave in ports]

                def observe(index, epoch, step):
                    os.write(ports[index][0], encode_frame(SyncFrame(epoch, step, step * 1_000_000, "RUNNING")))
                    return readers[index].read(2)[0]

                with VideoCatalog(root / "catalog.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(3)
                    asset = catalog.register(video, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                    with SoftwareVideoRun(catalog, policy, receiver.getsockname()) as run:
                        self.assertTrue(run.prepare(timeout=5))
                        dual = DualDraftSyncPlayback(run, max_age_ns=100_000_000)
                        self.assertEqual(dual.observe("primary", observe(0, 7, 1000), manual_trigger=True).frame.frame_index, 0)
                        while not (receiver.recv(2048)[1] & 0x80):
                            pass
                        self.assertIsNone(dual.observe("secondary", observe(1, 7, 1000)))
                        time.sleep(0.15)
                        self.assertEqual(dual.observe("secondary", observe(1, 7, 1033), wait_timeout=5).frame.frame_index, 1)
                        self.assertEqual(dual.active, "secondary")
                        while not (receiver.recv(2048)[1] & 0x80):
                            pass
                        dual.observe("primary", observe(0, 7, 1033))
                        self.assertEqual(dual.active, "secondary")
                        self.assertEqual(sum(event["kind"] == "LOCAL_UDP_SENT" for event in run.events), 2)
                        time.sleep(0.15)
                        dual.poll(time.monotonic_ns())
                        self.assertEqual(run.state, "FAULT")
                        self.assertEqual(run.events[-1]["kind"], "CLOCK_UNSYNC")
                        self.assertEqual(sum(event["kind"] == "DRAFT_LINK_SWITCHED" for event in run.events), 1)
                        report = dual.bridge.export_report(root / "dual.json")
                        self.assertEqual(report["model_time_source"], "RS422_DRAFT_UNQUALIFIED")
                        self.assertEqual(report["hardware_sync"], "NOT_VERIFIED")
                    with SoftwareVideoRun(catalog, policy, receiver.getsockname()) as run:
                        self.assertTrue(run.prepare(timeout=5))
                        dual = DualDraftSyncPlayback(run, max_age_ns=100_000_000)
                        dual.observe("primary", observe(0, 7, 1000), manual_trigger=True)
                        while not (receiver.recv(2048)[1] & 0x80):
                            pass
                        time.sleep(0.15)
                        dual.observe("secondary", observe(1, 8, 0))
                        self.assertEqual(run.state, "FAULT")
                        self.assertEqual(run.events[-1]["kind"], "MODEL_RESET")
                        self.assertFalse(any(event["kind"] == "DRAFT_LINK_SWITCHED" for event in run.events))
                        self.assertEqual(dual.active, "primary")
            finally:
                for master, slave in ports:
                    os.close(master)
                    os.close(slave)

    def test_pty_observations_drive_pause_resume_and_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x64:rate=30", "-frames:v", "4", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            master, slave = os.openpty()
            try:
                tty.setraw(slave)
                reader = SyncFdReader(slave)

                def observe(epoch, step, state):
                    os.write(master, encode_frame(SyncFrame(epoch, step, step * 1_000_000, state)))
                    return reader.read(2)[0]

                with VideoCatalog(root / "catalog.sqlite") as catalog, \
                        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    receiver.settimeout(3)
                    asset = catalog.register(video, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                    with SoftwareVideoRun(catalog, policy, receiver.getsockname()) as run:
                        self.assertTrue(run.prepare(timeout=5))
                        bridge = DraftSyncPlayback(run)
                        selected = bridge.apply(observe(7, 1000, "RUNNING"), manual_trigger=True, wait_timeout=5)
                        self.assertEqual(selected.frame.frame_index, 0)
                        while not (receiver.recv(2048)[1] & 0x80):
                            pass
                        bridge.apply(observe(7, 1033, "PAUSED"))
                        self.assertEqual(run.state, "PAUSED")
                        self.assertEqual(run.events[-1]["model_step"], 1033)
                        receiver.settimeout(0.2)
                        with self.assertRaises(socket.timeout):
                            receiver.recv(2048)
                        receiver.settimeout(3)
                        resumed = bridge.apply(observe(7, 1033, "RUNNING"), wait_timeout=5)
                        self.assertEqual(run.state, "RUNNING")
                        self.assertEqual(resumed.frame.frame_index, 1)
                        while not (receiver.recv(2048)[1] & 0x80):
                            pass
                        bridge.apply(observe(8, 0, "RUNNING"))
                        self.assertEqual(run.state, "FAULT")
                        self.assertEqual(run.events[-1]["kind"], "MODEL_RESET")
                        receiver.settimeout(0.2)
                        with self.assertRaises(socket.timeout):
                            receiver.recv(2048)
                        report = bridge.export_report(root / "draft.json")
                        self.assertEqual(report["model_time_source"], "RS422_DRAFT_UNQUALIFIED")
                        self.assertEqual(report["hardware_sync"], "NOT_VERIFIED")
                        self.assertTrue(all(event["synchronization_qualified"] is False for event in report["events"]
                                            if event["kind"] == "DRAFT_SYNC_OBSERVED"))
            finally:
                os.close(master)
                os.close(slave)

    def test_regression_and_paused_step_change_invalidate_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "2", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            master, slave = os.openpty()
            try:
                tty.setraw(slave)
                reader = SyncFdReader(slave)
                with VideoCatalog(root / "catalog.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                    receiver.bind(("127.0.0.1", 0))
                    asset = catalog.register(video, operator="试验员")
                    policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                                trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                    for frames, expected in (([(100, "RUNNING"), (99, "RUNNING")], "CLOCK_REGRESSION"),
                                             ([(100, "RUNNING"), (105, "PAUSED"), (106, "PAUSED")],
                                              "CLOCK_MOVED_WHILE_PAUSED")):
                        with self.subTest(expected=expected), SoftwareVideoRun(catalog, policy, receiver.getsockname()) as run:
                            self.assertTrue(run.prepare(timeout=5))
                            bridge = DraftSyncPlayback(run)
                            for index, (step, state) in enumerate(frames):
                                os.write(master, encode_frame(SyncFrame(1, step, step * 1_000_000, state)))
                                bridge.apply(reader.read(2)[0], manual_trigger=index == 0)
                            self.assertEqual(run.state, "FAULT")
                            self.assertEqual(run.events[-1]["kind"], expected)
                            with self.assertRaises(ValueError):
                                run.advance(200)
            finally:
                os.close(master)
                os.close(slave)

    def test_explicit_link_expiry_stops_armed_software_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "2", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            with VideoCatalog(root / "catalog.sqlite") as catalog, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                asset = catalog.register(video, operator="试验员")
                policy = catalog.add_policy(asset, run_id="R1", model_version="M1", scene_version="S1",
                                            trigger_kind="MANUAL", trigger_value=None, loop=False, operator="试验员")
                with SoftwareVideoRun(catalog, policy, receiver.getsockname()) as run:
                    self.assertTrue(run.prepare(timeout=5))
                    bridge = DraftSyncPlayback(run)
                    bridge.link_expired()
                    self.assertEqual(run.state, "FAULT")
                    self.assertEqual(run.events[-1]["kind"], "CLOCK_UNSYNC")
                    with self.assertRaises(ValueError):
                        run.advance(0, manual_trigger=True)


if __name__ == "__main__":
    unittest.main()
