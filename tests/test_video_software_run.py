"""真实资源、策略、编码和 UDP 回环的软件试验。"""

from pathlib import Path
from dataclasses import replace
import copy
import json
import socket
import sqlite3
import struct
import subprocess
import tempfile
import unittest

from video_injection.catalog import VideoCatalog
from video_injection.rtp_probe import reassemble_h264
from video_injection.sei import extract_metadata
from video_injection.rs422_draft import SyncFrame, SyncObservation
from video_injection.software_run import SoftwareVideoRun
from video_injection.playback_completeness import recorded_file_playback


class SoftwareVideoRunTests(unittest.TestCase):
    def test_recorded_file_completeness_uses_actual_export_and_frame_sequence(self):
        policy = self.policy("MANUAL", None)
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.assertTrue(run.prepare(timeout=5))
            for index, step in enumerate((1000, 1033, 1067)):
                self.assertIsNotNone(run.advance(step, manual_trigger=index == 0, wait_timeout=5))
                self.receive_frame()
            self.assertEqual(run.state, "COMPLETED")
            report = run.export_report(self.root / "complete.json")
        self.assertEqual(report["source_frame_count"], 3)
        self.assertEqual(recorded_file_playback(report), "RECORDED_COMPLETE")
        missing = copy.deepcopy(report)
        missing["events"] = [event for event in missing["events"]
                             if not (event["kind"] == "LOCAL_UDP_SENT" and event["frame_index"] == 1)]
        self.assertEqual(recorded_file_playback(missing), "RECORDED_INCOMPLETE")
        stopped = copy.deepcopy(report)
        stopped["state"] = "STOPPED"
        self.assertEqual(recorded_file_playback(stopped), "RECORDED_INCOMPLETE")
        old = copy.deepcopy(report)
        del old["source_frame_count"]
        self.assertEqual(recorded_file_playback(old), "NOT_VERIFIED")
        looping = copy.deepcopy(report)
        looping["policy"]["loop"] = True
        self.assertEqual(recorded_file_playback(looping), "NOT_VERIFIED")

    def test_explicit_one_step_lateness_keeps_planned_and_observed_times_distinct(self):
        policy = self.policy("MANUAL", None)
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname(), max_late_steps=1) as run:
            self.assertTrue(run.prepare(timeout=5))
            def observation(step):
                return SyncObservation(SyncFrame(7, step, step * 1_000_000, "RUNNING", tuple(float(i) for i in range(13))), 1)
            run.advance(1000, manual_trigger=True, model_observation=observation(1000))
            self.receive_frame()
            self.assertIsNotNone(run.advance(1034, model_observation=observation(1034), wait_timeout=5))
            metadata = extract_metadata(reassemble_h264(self.receive_frame()))[0]["metadata"]
            self.assertEqual((metadata["model_step"], metadata["observed_model_step"],
                              metadata["observed_lateness_steps"]), (1033, 1034, 1))
            self.assertNotIn("flight_state", metadata)
            observed = metadata["observed_flight_state"]
            self.assertEqual((observed["model_step"], observed["planned_model_step"], observed["lateness_steps"]),
                             (1034, 1033, 1))
            self.assertFalse(observed["synchronization_qualified"])
            self.assertEqual(observed["snapshot"]["position"], {"north_m": 0.0, "east_m": 1.0, "down_m": 2.0})
            self.assertTrue(any(item["kind"] == "FLIGHT_STATE_STEP_MISMATCH" for item in run.events))
            self.assertIsNone(run.advance(1069, model_observation=observation(1069), wait_timeout=5))
            self.assertEqual(run.state, "COMPLETED")
            report = run.export_report(self.root / "late.json")
            self.assertEqual(report["summary"]["frames_sent"], 2)
            self.assertEqual(report["summary"]["frames_late_dropped"], 1)
            self.assertEqual(report["max_late_steps"], 1)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.root = root
        source = root / "video.mp4"
        subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc=size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                        "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
        self.database = root / "catalog.sqlite"
        self.catalog = VideoCatalog(self.database)
        self.asset_id = self.catalog.register(source, operator="试验员")
        self.receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.receiver.bind(("127.0.0.1", 0))
        self.receiver.settimeout(3)

    def tearDown(self):
        self.receiver.close()
        self.catalog.close()
        self.temporary.cleanup()

    def policy(self, kind, value, *, loop=False):
        return self.catalog.add_policy(self.asset_id, run_id="R1", model_version="M1", scene_version="S1",
                                       trigger_kind=kind, trigger_value=value, loop=loop, operator="试验员")

    def receive_frame(self):
        packets = []
        while True:
            packet = self.receiver.recv(2048)
            packets.append(packet)
            if packet[1] & 0x80:
                return packets

    def test_step_policy_triggers_and_records_actual_udp_with_dropped_frame(self):
        annotation_id = self.catalog.add_annotation(self.asset_id, 0, label="目标", phase="巡航",
                                                    details={"target_id": "T1"}, operator="试验员")
        policy = self.policy("MODEL_STEP", 1000)
        self.catalog.add_annotation(self.asset_id, 1, label="策略后新增", phase="巡航",
                                    details={}, operator="试验员")
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.catalog.add_annotation(self.asset_id, 1, label="后续标注", phase="巡航",
                                        details={}, operator="试验员")
            self.assertEqual(run.state, "PREPARING")
            with self.assertRaises(ValueError):
                run.advance(999)
            self.assertTrue(run.prepare(timeout=5))
            self.assertIsNone(run.advance(999))
            self.assertEqual(run.state, "ARMED")
            first = run.advance(1000)
            self.assertEqual(first.frame.frame_index, 0)
            packets = self.receive_frame()
            self.assertEqual([bytes(packet) for packet in first.packets], packets)
            first_sei = extract_metadata(reassemble_h264(packets))[0]
            self.assertEqual(first_sei["metadata"]["model_step"], 1000)
            self.assertEqual(first_sei["metadata"]["annotations"][0]["annotation_id"], annotation_id)
            self.assertTrue(all(struct.unpack_from("!I", packet, 4)[0] == 90000 for packet in packets))
            last = run.advance(1067, wait_timeout=5)
            self.assertEqual(last.frame.frame_index, 2)
            next_packets = self.receive_frame()
            self.assertEqual([bytes(packet) for packet in last.packets], next_packets)
            last_sei = extract_metadata(reassemble_h264(next_packets))[0]
            self.assertEqual(last_sei["metadata"]["frame_index"], 2)
            self.assertEqual(last_sei["metadata"]["model_step"], 1067)
            self.assertEqual(last_sei["metadata"]["annotations"], [])
            self.assertTrue(all(struct.unpack_from("!I", packet, 4)[0] == 96030 for packet in next_packets))
            self.assertEqual(struct.unpack_from("!H", next_packets[0], 2)[0],
                             (struct.unpack_from("!H", packets[-1], 2)[0] + 1) & 0xffff)
            annex_b = bytearray()
            for packet in next_packets:
                payload = packet[12:]
                kind = payload[0] & 31
                if kind == 28:
                    if payload[1] & 0x80:
                        annex_b += b"\x00\x00\x00\x01" + bytes([(payload[0] & 0xe0) | (payload[1] & 31)])
                    annex_b += payload[2:]
                elif kind == 24:
                    cursor = 1
                    while cursor < len(payload):
                        length = struct.unpack_from("!H", payload, cursor)[0]
                        cursor += 2
                        annex_b += b"\x00\x00\x00\x01" + payload[cursor:cursor + length]
                        cursor += length
                else:
                    annex_b += b"\x00\x00\x00\x01" + payload
            decoded = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i", "pipe:0",
                                      "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
                                     input=bytes(annex_b), capture_output=True, check=True, timeout=20)
            self.assertEqual(len(decoded.stdout), 1280 * 720 * 3 // 2)
            self.assertEqual(run.state, "COMPLETED")
            self.assertEqual([event["kind"] for event in run.events],
                             ["PREFETCH_READY", "TRIGGERED", "LOCAL_UDP_SENT", "LATE_FRAMES_DROPPED", "LOCAL_UDP_SENT", "COMPLETED"])
            sent = [event for event in run.events if event["kind"] == "LOCAL_UDP_SENT"]
            dropped = next(event for event in run.events if event["kind"] == "LATE_FRAMES_DROPPED")
            self.assertEqual(dropped["first_frame"], {"frame_index": 1, "cycle": 0, "pts_us": 33333,
                                                        "due_step": 1033, "pixels_sha256": run.asset.frames[1].pixels_sha256})
            self.assertEqual(dropped["first_frame"], dropped["last_frame"])
            self.assertEqual([event["frame_index"] for event in sent], [0, 2])
            self.assertEqual(sent[0]["resource_sha256"], self.asset_id)
            self.assertEqual(sent[0]["pixels_sha256"], run.asset.frames[0].pixels_sha256)
            self.assertEqual(sent[0]["sei_json_sha256"], first_sei["json_sha256"])
            self.assertEqual(sent[1]["sei_json_sha256"], last_sei["json_sha256"])
            report_path = self.root / "report.json"
            run.export_report(report_path)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["policy"]["policy_id"], policy)
            self.assertEqual(report["resource_sha256"], self.asset_id)
            self.assertEqual(report["malware_scan"], "NOT_PERFORMED_BY_MODULE")
            self.assertEqual(report["source_30fps_step_check"]["status"], "MATCHES_OBSERVED_STEPS")
            self.assertEqual([a["annotation_id"] for a in report["annotations_at_run_creation"]], [annotation_id])
            self.assertEqual(report["annotations_at_run_creation"][0]["frame_index"], 0)
            self.assertEqual(report["annotation_source"], "POLICY_SNAPSHOT")
            self.assertIsNotNone(report["policy"]["annotation_snapshot_sha256"])
            self.assertEqual(report["target_consumption"], "NOT_VERIFIED")
            self.assertEqual(report["summary"]["outcome"], "FINISHED_WITH_MISSES")
            self.assertEqual(report["summary"]["frames_sent"], 2)
            self.assertEqual(report["summary"]["frames_late_dropped"], 1)
            self.assertEqual(report["events"], run.events)
            with self.assertRaises(FileExistsError):
                run.export_report(report_path)

    def test_event_and_manual_triggers_wait_for_their_own_conditions(self):
        for kind, value in (("EVENT", "目标出现"), ("MANUAL", None)):
            with self.subTest(kind=kind):
                with SoftwareVideoRun(self.catalog, self.policy(kind, value), self.receiver.getsockname()) as run:
                    self.assertTrue(run.prepare(timeout=5))
                    self.assertIsNone(run.advance(200, event="其他", manual_trigger=kind == "EVENT"))
                    self.assertEqual(run.state, "ARMED")
                    result = run.advance(201, event=value if kind == "EVENT" else None,
                                         manual_trigger=kind == "MANUAL", wait_timeout=5)
                    self.assertEqual(result.frame.frame_index, 0)
                    self.receive_frame()
                    run.pause()
                    run.resume(201)
                    self.assertEqual(run.state, "RUNNING")

    def test_late_trigger_is_explicit(self):
        policy = self.policy("MODEL_STEP", 1000)
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.assertTrue(run.prepare(timeout=5))
            with self.assertRaisesRegex(ValueError, "错过"):
                run.advance(1001)
            self.assertEqual(run.state, "FAULT")
            self.assertEqual(run.events[-1]["kind"], "TRIGGER_MISSED")

    def test_legacy_policy_reports_current_annotations_as_legacy(self):
        policy = self.policy("MANUAL", None)
        with sqlite3.connect(self.database) as db:
            db.execute("DELETE FROM policy_annotation_snapshots WHERE policy_id=?", (policy,))
        annotation_id = self.catalog.add_annotation(self.asset_id, 0, label="当前标注", phase="巡航",
                                                    details={}, operator="试验员")
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.assertEqual(run.annotation_source, "LEGACY_RUN_CREATION")
            self.assertEqual([a["annotation_id"] for a in run.annotations], [annotation_id])
        report = run.export_report(self.root / "legacy.json")
        self.assertEqual(report["annotation_source"], "LEGACY_RUN_CREATION")
        self.assertIsNone(report["policy"]["annotation_snapshot_sha256"])

    def test_model_reset_discards_pending_frames_and_requires_new_run(self):
        policy = self.policy("MANUAL", None, loop=True)
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.assertTrue(run.prepare(timeout=5))
            self.assertIsNotNone(run.advance(100, manual_trigger=True))
            self.receive_frame()
            run.pause()
            run.model_reset()
            self.assertEqual(run.state, "FAULT")
            self.assertEqual(run.events[-1]["kind"], "MODEL_RESET")
            self.assertTrue(run._playback._queue.empty())
            self.assertTrue(run._playback._decoder._queue.empty())
            self.assertIsNone(run._playback._held)
            self.assertIsNone(run._playback._decoder._held)
            with self.assertRaises(ValueError):
                run.resume(100)
            with self.assertRaises(ValueError):
                run.advance(0, manual_trigger=True)
            self.receiver.settimeout(0.2)
            with self.assertRaises(socket.timeout):
                self.receiver.recv(2048)
            report = run.export_report(self.root / "reset.json")
            self.assertEqual(report["summary"]["outcome"], "FAULT")
        self.receiver.settimeout(3)
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as new_run:
            self.assertTrue(new_run.prepare(timeout=5))
            self.assertEqual(new_run.advance(0, manual_trigger=True).frame.frame_index, 0)
            self.receive_frame()

    def test_clock_discontinuity_immediately_discards_prefetch(self):
        policy = self.policy("MANUAL", None, loop=True)
        for paused, bad_step, event in ((False, 99, "CLOCK_REGRESSION"),
                                        (True, 101, "CLOCK_REGRESSION_OR_ADVANCE")):
            with self.subTest(paused=paused):
                with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
                    self.assertTrue(run.prepare(timeout=5))
                    self.assertIsNotNone(run.advance(100, manual_trigger=True))
                    self.receive_frame()
                    if paused:
                        run.pause()
                    with self.assertRaises(ValueError):
                        run.resume(bad_step) if paused else run.advance(bad_step)
                    self.assertEqual(run.state, "FAULT")
                    self.assertEqual(run.events[-1]["kind"], event)
                    self.assertEqual(run.events[-1]["previous_step"], 100)
                    self.assertFalse(run._playback._thread.is_alive())
                    self.assertFalse(run._playback._decoder._thread.is_alive())
                    self.assertTrue(run._playback._queue.empty())
                    self.assertTrue(run._playback._decoder._queue.empty())
                    with self.assertRaises(ValueError):
                        run.advance(100, manual_trigger=True)
                    self.receiver.settimeout(0.2)
                    with self.assertRaises(socket.timeout):
                        self.receiver.recv(2048)
                    self.receiver.settimeout(3)

    def test_three_consecutive_late_frames_stop_output(self):
        policy = self.policy("MODEL_STEP", 1000, loop=True)
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.assertTrue(run.prepare(timeout=5))
            self.assertIsNotNone(run.advance(1000))
            self.receive_frame()
            self.assertIsNone(run.advance(1133, wait_timeout=5))
            self.assertEqual(run.state, "FAULT")
            self.assertEqual(run.events[-1]["kind"], "CONSECUTIVE_FRAMES_MISSED")
            self.assertEqual(run.events[-1]["count"], 3)
            dropped = next(event for event in run.events if event["kind"] == "LATE_FRAMES_DROPPED")
            self.assertEqual((dropped["first_frame"]["cycle"], dropped["first_frame"]["frame_index"],
                              dropped["first_frame"]["due_step"]), (0, 1, 1033))
            self.assertEqual((dropped["last_frame"]["cycle"], dropped["last_frame"]["frame_index"],
                              dropped["last_frame"]["due_step"]), (1, 0, 1100))
            report = run.export_report(self.root / "missed.json")
            self.assertEqual(report["summary"]["outcome"], "FAULT")
            self.assertEqual(report["summary"]["frames_suppressed_at_fault"], 1)
            self.receiver.settimeout(0.2)
            with self.assertRaises(socket.timeout):
                self.receiver.recv(2048)
            with self.assertRaises(ValueError):
                run.advance(1167)

    def test_dropped_range_includes_final_late_frame_without_output(self):
        policy = self.policy("MODEL_STEP", 1000)
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.assertTrue(run.prepare(timeout=5))
            self.assertIsNotNone(run.advance(1000))
            self.receive_frame()
            self.assertIsNone(run.advance(1068))
            self.assertEqual(run.state, "COMPLETED")
            dropped = next(event for event in run.events if event["kind"] == "LATE_FRAMES_DROPPED")
            self.assertEqual(dropped["count"], 2)
            self.assertEqual((dropped["first_frame"]["frame_index"], dropped["first_frame"]["due_step"]), (1, 1033))
            self.assertEqual((dropped["last_frame"]["frame_index"], dropped["last_frame"]["due_step"]), (2, 1067))

    def test_partial_udp_failure_records_real_sent_datagram(self):
        policy = self.policy("MANUAL", None)
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.assertTrue(run.prepare(timeout=5))
            actual_advance = run._playback.advance

            def oversized_second_packet(*args, **kwargs):
                item = actual_advance(*args, **kwargs)
                return replace(item, packets=(item.packets[0], bytearray(b"x" * 65508)), first_vcl_packet=1)

            run._playback.advance = oversized_second_packet
            with self.assertRaises(OSError):
                run.advance(1000, manual_trigger=True)
            packet = self.receiver.recv(2048)
            sei_packet = self.receiver.recv(2048)
            self.assertEqual(run.state, "FAULT")
            event = next(event for event in run.events if event["kind"] == "LOCAL_UDP_PARTIAL_SEND")
            self.assertEqual((event["packets_sent"], event["packets_total"], event["bytes_sent"]),
                             (2, 3, len(packet) + len(sei_packet)))
            self.assertEqual(event["first_sequence"], struct.unpack_from("!H", packet, 2)[0])
            self.assertEqual(event["last_sequence"], struct.unpack_from("!H", sei_packet, 2)[0])
            self.assertEqual(run.export_report(self.root / "partial.json")["summary"]["frames_sent"], 0)

    def test_loop_replays_real_frames_and_keeps_rtp_model_time(self):
        annotation = self.catalog.add_annotation(self.asset_id, 0, label="L" * 1500, phase="巡航",
                                                 details={}, operator="试验员")
        policy = self.policy("MODEL_STEP", 1000, loop=True)
        hashes = []
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.assertTrue(run.prepare(timeout=5))
            for step, frame_index in ((1000, 0), (1033, 1), (1067, 2), (1100, 0), (1133, 1)):
                selected = run.advance(step, wait_timeout=5)
                self.assertEqual(selected.frame.frame_index, frame_index)
                packets = self.receive_frame()
                metadata = extract_metadata(reassemble_h264(packets))[0]["metadata"]
                self.assertEqual((metadata["frame_index"], metadata["model_step"]), (frame_index, step))
                self.assertEqual(metadata["cycle"], 0 if step < 1100 else 1)
                self.assertEqual(metadata["stream_pts_us"], selected.decision.pts_us)
                if frame_index == 0:
                    self.assertEqual(metadata["annotations"][0]["annotation_id"], annotation)
                    self.assertTrue(any((packet[12] & 31) == 28 and (packet[13] & 31) == 6 for packet in packets))
                self.assertTrue(all(struct.unpack_from("!I", packet, 4)[0] == step * 90 for packet in packets))
                hashes.append(selected.frame.pixels_sha256)
            self.assertEqual(hashes[0], hashes[3])
            self.assertEqual(hashes[1], hashes[4])
            self.assertEqual(run.state, "RUNNING")
            sent = [event for event in run.events if event["kind"] == "LOCAL_UDP_SENT"]
            self.assertEqual([event["cycle"] for event in sent], [0, 0, 0, 1, 1])
            self.assertEqual(sent[3]["pts_us"], 100000)

    def test_oversize_sei_is_rejected_before_preparation_or_send(self):
        self.catalog.add_annotation(self.asset_id, 1, label="x" * (16 * 1024), phase="巡航",
                                    details={}, operator="试验员")
        policy = self.policy("MANUAL", None)
        with self.assertRaisesRegex(ValueError, "超过 16 KiB"):
            SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname())
        self.receiver.settimeout(0.2)
        with self.assertRaises(socket.timeout):
            self.receiver.recv(2048)

    def test_loop_reinspects_old_catalog_without_mutating_it(self):
        with sqlite3.connect(self.database) as db:
            metadata = json.loads(db.execute("SELECT metadata FROM video_assets").fetchone()[0])
            for frame in metadata["frames"]:
                frame.pop("duration_us")
                frame.pop("pixels_sha256")
            previous = json.dumps(metadata, ensure_ascii=False)
            db.execute("UPDATE video_assets SET metadata=?", (previous,))
        policy = self.policy("MODEL_STEP", 1000, loop=True)
        with SoftwareVideoRun(self.catalog, policy, self.receiver.getsockname()) as run:
            self.assertTrue(run.prepare(timeout=5))
            self.assertIsNotNone(run.asset.frames[-1].duration_us)
            self.assertEqual(run.advance(1000, wait_timeout=5).frame.frame_index, 0)
            self.receive_frame()
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("SELECT metadata FROM video_assets").fetchone()[0], previous)


if __name__ == "__main__":
    unittest.main()
