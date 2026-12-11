"""以真实生成的原始帧验证实时源仿真时间选择，不视为 Gazebo 联调。"""

import subprocess
import unittest

from video_injection.live_source import LiveFrame, LiveFrameSelector


class LiveFrameSelectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                              "testsrc2=size=1280x720:rate=60", "-frames:v", "5", "-pix_fmt", "yuv420p",
                              "-f", "rawvideo", "pipe:1"), capture_output=True, check=True, timeout=30).stdout
        size = 1280 * 720 * 3 // 2
        cls.frames = [raw[index:index + size] for index in range(0, len(raw), size)]
        if len(cls.frames) != 5 or any(len(frame) != size for frame in cls.frames):
            raise AssertionError("测试视频帧数量或长度不正确")

    def test_selects_by_sim_time_skips_slots_and_pauses(self):
        selector = LiveFrameSelector()
        selector.observe_clock(epoch=7, sim_time_ns=0, state="RUNNING")
        first = selector.offer(LiveFrame(7, 0, 0, self.frames[0]))
        self.assertEqual((first.slot, first.nominal_sim_time_ns, first.skipped_slots), (0, 0, 0))
        self.assertIsNone(selector.offer(LiveFrame(7, 0, 0, self.frames[0])))
        self.assertEqual(selector.last_drop_reason, "FRAME_INDEX_NOT_NEW")
        selector.observe_clock(epoch=7, sim_time_ns=16_666_667, state="RUNNING")
        self.assertIsNone(selector.offer(LiveFrame(7, 1, 16_666_667, self.frames[1])))
        self.assertEqual(selector.last_drop_reason, "OUTSIDE_TARGET_SLOT")
        selector.observe_clock(epoch=7, sim_time_ns=33_333_333, state="RUNNING")
        second = selector.offer(LiveFrame(7, 2, 33_333_333, self.frames[2]))
        self.assertEqual((second.slot, second.phase_offset_ns, second.skipped_slots), (1, 0, 0))
        selector.observe_clock(epoch=7, sim_time_ns=100_000_000, state="RUNNING")
        later = selector.offer(LiveFrame(7, 3, 100_000_000, self.frames[3]))
        self.assertEqual((later.slot, later.skipped_slots), (3, 1))
        selector.observe_clock(epoch=7, sim_time_ns=100_000_000, state="PAUSED")
        self.assertIsNone(selector.offer(LiveFrame(7, 4, 100_000_000, self.frames[4])))
        self.assertEqual(selector.last_drop_reason, "PAUSED")
        selector.observe_clock(epoch=7, sim_time_ns=100_000_000, state="RUNNING")
        selector.observe_clock(epoch=7, sim_time_ns=133_333_333, state="RUNNING")
        resumed = selector.offer(LiveFrame(7, 4, 133_333_333, self.frames[4]))
        self.assertEqual((resumed.slot, resumed.skipped_slots), (4, 0))

    def test_wait_new_caps_rate_and_restarts_on_new_epoch(self):
        selector = LiveFrameSelector(fps=30, selection_policy='WAIT_NEW')
        for index, stamp in enumerate((0, 16_666_667, 33_333_333, 50_000_000, 66_666_667)):
            selector.observe_clock(epoch=1, sim_time_ns=stamp, state='RUNNING')
            decision = selector.offer(LiveFrame(1, index, stamp, self.frames[index]))
            self.assertEqual(decision is not None, index in (0, 2, 4))
            if decision is not None:
                self.assertEqual(decision.nominal_sim_time_ns, stamp)
        selector.observe_clock(epoch=2, sim_time_ns=0, state='RUNNING')
        self.assertIsNotNone(selector.offer(LiveFrame(2, 0, 0, self.frames[0])))

    def test_rejects_stale_future_and_late_target_without_replaying(self):
        selector = LiveFrameSelector()
        selector.observe_clock(epoch=1, sim_time_ns=0, state="RUNNING")
        selector.offer(LiveFrame(1, 0, 0, self.frames[0]))
        selector.observe_clock(epoch=1, sim_time_ns=35_000_000, state="RUNNING")
        self.assertIsNone(selector.offer(LiveFrame(1, 1, 34_000_000, self.frames[1])))
        self.assertEqual(selector.last_drop_reason, "MODEL_PAST_TARGET_SLOT")
        selector.observe_clock(epoch=1, sim_time_ns=70_000_000, state="RUNNING")
        self.assertIsNone(selector.offer(LiveFrame(1, 2, 68_000_000, self.frames[2])))
        self.assertEqual(selector.last_drop_reason, "FRAME_STALE")
        self.assertIsNone(selector.offer(LiveFrame(1, 3, 71_000_000, self.frames[3])))
        self.assertEqual(selector.last_drop_reason, "FRAME_AHEAD_OF_CLOCK")
        self.assertEqual(selector.dropped_frames, 3)

    def test_regression_epoch_change_and_paused_clock_move_invalidate_selector(self):
        for change in ("epoch", "regression", "pause_move", "frame_regression"):
            with self.subTest(change=change):
                selector = LiveFrameSelector()
                selector.observe_clock(epoch=1, sim_time_ns=100_000_000, state="RUNNING")
                selector.offer(LiveFrame(1, 0, 100_000_000, self.frames[0]))
                if change == "pause_move":
                    selector.observe_clock(epoch=1, sim_time_ns=100_000_000, state="PAUSED")
                with self.assertRaises(ValueError):
                    if change == "epoch":
                        selector.observe_clock(epoch=0, sim_time_ns=101_000_000, state="RUNNING")
                    elif change == "regression":
                        selector.observe_clock(epoch=1, sim_time_ns=99_000_000, state="RUNNING")
                    elif change == "pause_move":
                        selector.observe_clock(epoch=1, sim_time_ns=101_000_000, state="RUNNING")
                    else:
                        selector.offer(LiveFrame(1, 1, 99_000_000, self.frames[1]))
                self.assertEqual(selector.state, "FAULT")
                with self.assertRaises(ValueError):
                    selector.observe_clock(epoch=1, sim_time_ns=100_000_000, state="RUNNING")

    def test_explicit_new_epoch_resets_frame_and_time_baselines(self):
        selector = LiveFrameSelector()
        selector.observe_clock(epoch=1, sim_time_ns=100_000_000, state="RUNNING")
        selector.offer(LiveFrame(1, 8, 100_000_000, self.frames[0]))
        selector.observe_clock(epoch=2, sim_time_ns=0, state="RUNNING")
        self.assertIsNone(selector.offer(LiveFrame(1, 9, 100_000_000, self.frames[1])))
        self.assertEqual(selector.last_drop_reason, "EPOCH_MISMATCH")
        new = selector.offer(LiveFrame(2, 0, 0, self.frames[2]))
        self.assertEqual((new.slot, new.nominal_sim_time_ns), (0, 0))

    def test_nonzero_clock_origin_and_25fps_are_not_wall_clock_driven(self):
        selector = LiveFrameSelector(fps=25)
        selector.observe_clock(epoch=2, sim_time_ns=8_000_000_000, state="RUNNING")
        first = selector.offer(LiveFrame(2, 10, 8_000_000_000, self.frames[0]))
        selector.observe_clock(epoch=2, sim_time_ns=8_040_000_000, state="RUNNING")
        second = selector.offer(LiveFrame(2, 11, 8_040_000_000, self.frames[1]))
        self.assertEqual((first.slot, second.slot, second.nominal_sim_time_ns), (0, 1, 8_040_000_000))
        selector.observe_clock(epoch=2, sim_time_ns=8_040_000_000, state="STOPPED")
        with self.assertRaises(ValueError):
            selector.offer(LiveFrame(2, 12, 8_040_000_000, self.frames[2]))


if __name__ == "__main__":
    unittest.main()
