"""用实际伪终端字节流验证视频同步草案，不视为实体 RS422 验收。"""

import os
import termios
import time
import tty
import unittest

from video_injection.rs422_draft import DualSyncMonitor, SerialDraftPort, SyncFdReader, SyncFrame, SyncFrameStream, decode_frame, encode_frame, wire_budget


class VideoRs422DraftTests(unittest.TestCase):
    def test_v2_stream_preserves_flight_state_and_uses_larger_wire_budget(self):
        first = SyncFrame(7, 10, 10_000_000, "RUNNING", tuple(float(i) for i in range(13)))
        encoded = encode_frame(first)
        self.assertEqual(len(encoded), 136)
        self.assertEqual(decode_frame(encoded), first)
        self.assertEqual(wire_budget(921600, 1000, frame_bytes=136)["ideal_capacity"], "INSUFFICIENT")
        self.assertEqual(wire_budget(230400, 10000, frame_bytes=136)["ideal_capacity"], "NECESSARY_CONDITION_MET")
        legacy = SyncFrame(7, 11, 11_000_000, "PAUSED")
        stream = SyncFrameStream()
        self.assertEqual(stream.feed(encoded[:50]), [])
        self.assertEqual(stream.feed(encoded[50:] + encode_frame(legacy)), [first, legacy])

    def test_8n1_wire_budget_is_only_a_necessary_condition(self):
        self.assertEqual(wire_budget(115200, 1000)["ideal_serialization_ns"], 2_777_778)
        self.assertEqual(wire_budget(230400, 1000)["ideal_capacity"], "INSUFFICIENT")
        self.assertEqual(wire_budget(460800, 1000)["ideal_serialization_ns"], 694_445)
        self.assertEqual(wire_budget(921600, 1000)["ideal_serialization_ns"], 347_223)
        self.assertEqual(wire_budget(921600, 1000)["ideal_capacity"], "NECESSARY_CONDITION_MET")
        self.assertEqual(wire_budget(921600)["ideal_capacity"], "NOT_EVALUATED")
        self.assertEqual(wire_budget(921600, 1000)["hardware_sync"], "NOT_VERIFIED")
        with self.assertRaises(ValueError):
            wire_budget(115200, 0)

    def test_supported_high_baud_configures_and_restores_pty(self):
        rates = [rate for rate in (460800, 921600) if hasattr(termios, "B" + str(rate))]
        if not rates:
            self.skipTest("当前系统未提供草案高速波特率常量")
        master, slave = os.openpty()
        try:
            original = termios.tcgetattr(slave)
            for rate in rates:
                with self.subTest(baud=rate):
                    with SerialDraftPort(os.ttyname(slave), baud=rate) as port:
                        speed = getattr(termios, "B" + str(rate))
                        self.assertEqual(termios.tcgetattr(slave)[4:6], [speed, speed])
                        frame = SyncFrame(1, 10, 10_000_000, "RUNNING")
                        os.write(master, encode_frame(frame))
                        self.assertEqual(port.reader.read(2)[0].frame, frame)
                    self.assertEqual(termios.tcgetattr(slave), original)
        finally:
            os.close(master)
            os.close(slave)

    def test_explicit_serial_open_configures_and_restores_pty(self):
        master, slave = os.openpty()
        try:
            original = termios.tcgetattr(slave)
            path = os.ttyname(slave)
            with SerialDraftPort(path, baud=115200) as port:
                configured = termios.tcgetattr(slave)
                self.assertEqual(configured[4:6], [termios.B115200, termios.B115200])
                self.assertEqual(configured[2] & termios.CSIZE, termios.CS8)
                self.assertFalse(configured[2] & (termios.PARENB | termios.CSTOPB | termios.CRTSCTS))
                frame = SyncFrame(3, 42, 42_000_000, "RUNNING")
                os.write(master, encode_frame(frame))
                self.assertEqual(port.reader.read(2)[0].frame, frame)
                opened_fd = port.fd
            self.assertEqual(termios.tcgetattr(slave), original)
            with self.assertRaises(OSError):
                os.fstat(opened_fd)
            with self.assertRaises(ValueError):
                SerialDraftPort("/不存在的路径", baud=123)
        finally:
            os.close(master)
            os.close(slave)

    def test_pty_partial_corrupt_and_recovered_frames(self):
        master, slave = os.openpty()
        try:
            tty.setraw(slave)
            reader = SyncFdReader(slave)
            first = SyncFrame(epoch=7, model_step=1234, sim_time_ns=1_234_000_000, state="RUNNING")
            second = SyncFrame(epoch=7, model_step=1234, sim_time_ns=1_234_000_000, state="PAUSED")
            first_bytes = encode_frame(first)
            self.assertEqual(len(first_bytes), 32)
            self.assertEqual(first_bytes[:8], b"VIS1\x01\x01\x00\x20")
            self.assertEqual(decode_frame(first_bytes), first)
            self.assertEqual(reader.read(0), [])
            os.write(master, first_bytes[:9])
            self.assertEqual(reader.read(2), [])
            os.write(master, first_bytes[9:])
            observations = reader.read(2)
            self.assertEqual([item.frame for item in observations], [first])
            self.assertGreater(observations[0].received_monotonic_ns, 0)
            self.assertFalse(observations[0].synchronization_qualified)
            corrupt = bytearray(first_bytes)
            corrupt[-1] ^= 1
            os.write(master, b"HIV1" + bytes(corrupt) + encode_frame(second))
            recovered = reader.read(2)
            self.assertEqual([item.frame for item in recovered], [second])
            self.assertEqual(reader.parser.invalid_frames, 1)
            with self.assertRaises(ValueError):
                decode_frame(bytes(corrupt))
        finally:
            os.close(master)
            os.close(slave)

    def test_two_pty_links_are_independent(self):
        ports = [os.openpty(), os.openpty()]
        try:
            for _, slave in ports:
                tty.setraw(slave)
            readers = [SyncFdReader(slave) for _, slave in ports]
            frames = [SyncFrame(2, 10, 10_000_000, "RUNNING"), SyncFrame(3, 0, 0, "PAUSED")]
            for (master, _), frame in zip(ports, frames):
                os.write(master, encode_frame(frame))
            observations = [reader.read(2)[0] for reader in readers]
            self.assertEqual([item.frame for item in observations], frames)
            monitor = DualSyncMonitor(max_age_ns=100_000_000)
            self.assertEqual(monitor.snapshot(time.monotonic_ns())["links"]["primary"]["status"], "NO_DATA")
            self.assertIsNone(monitor.update("primary", observations[0]))
            self.assertIsNone(monitor.update("secondary", observations[1]))
            comparison = monitor.snapshot(time.monotonic_ns())
            self.assertFalse(comparison["comparison"]["same_epoch"])
            self.assertIsNone(comparison["comparison"]["step_difference"])
            self.assertFalse(comparison["synchronization_qualified"])
            os.write(ports[1][0], encode_frame(SyncFrame(2, 9, 9_000_000, "RUNNING")))
            self.assertEqual(monitor.update("secondary", readers[1].read(2)[0]), "EPOCH_CHANGED")
            self.assertEqual(monitor.snapshot(time.monotonic_ns())["comparison"]["step_difference"], 1)
            time.sleep(0.15)
            os.write(ports[0][0], encode_frame(SyncFrame(2, 11, 11_000_000, "RUNNING")))
            monitor.update("primary", readers[0].read(2)[0])
            status = monitor.snapshot(time.monotonic_ns())
            self.assertEqual(status["links"]["primary"]["status"], "FRESH")
            self.assertEqual(status["links"]["secondary"]["status"], "STALE")
            self.assertIsNone(status["comparison"])
            os.write(ports[0][0], encode_frame(SyncFrame(2, 10, 10_000_000, "RUNNING")))
            self.assertEqual(monitor.update("primary", readers[0].read(2)[0]), "STEP_REGRESSION")
            with self.assertRaises(ValueError):
                encode_frame(SyncFrame(1, 10, 999, "RUNNING"))
        finally:
            for master, slave in ports:
                os.close(master)
                os.close(slave)


if __name__ == "__main__":
    unittest.main()
