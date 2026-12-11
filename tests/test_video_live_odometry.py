"""验证实时源时间戳匹配，不声称 ROS 或跨机同步。"""

import unittest

from video_injection.live_odometry import OdometryCache, OdometryObservation


class LiveOdometryTests(unittest.TestCase):
    def test_matches_only_past_same_epoch_with_explicit_age(self):
        cache = OdometryCache(max_age_ns=100)
        def sample(epoch, stamp):
            return OdometryObservation(epoch, stamp, "/odom", "world", "body", (1.0, 2.0, 3.0),
                                       (0.0, 0.0, 0.0, 1.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
        cache.add(sample(1, 1000))
        cache.add(sample(1, 1200))
        cache.add(sample(2, 1100))
        self.assertEqual(cache.match(1, 1100)["sim_time_ns"], 1000)
        self.assertEqual(cache.match(1, 1100)["age_ns"], 100)
        self.assertIsNone(cache.match(1, 1101))
        self.assertIsNone(cache.match(3, 1200))
        self.assertIsNone(cache.match(1, 999))
        self.assertEqual(cache.match(1, 1200)["match"], "EXACT")

    def test_rejects_nonfinite_observation(self):
        with self.assertRaises(ValueError):
            OdometryObservation(1, 0, "/odom", "world", "body", (float("nan"), 0.0, 0.0),
                                (0.0, 0.0, 0.0, 1.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
