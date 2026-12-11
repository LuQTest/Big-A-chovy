import unittest
from datetime import datetime, timedelta

from fund_flow_windows import BEIJING, calculate_windows


class FundFlowWindowTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 9, 10, 10, tzinfo=BEIJING)

    def run_windows(self, rows, *, tolerance=6, age=30):
        points = [((self.now - timedelta(seconds=seconds)).timestamp(), net) for seconds, net in rows]
        return calculate_windows(
            points, as_of=self.now.timestamp(), max_age_seconds=age, tolerance_seconds=tolerance,
        )

    def test_windows_start_at_each_target_and_keep_negative_net(self):
        values = self.run_windows([(300, 80), (180, 120), (60, 250), (30, 210), (0, 200)])
        self.assertEqual({window: value["net"] for window, value in values.items()},
                         {30: -10, 60: -50, 180: 80, 300: 120})

    def test_sparse_slow_track_leaves_short_windows_empty(self):
        values = self.run_windows([(270, 80), (180, 120), (90, 230), (0, 200)], tolerance=33)
        self.assertIsNone(values[30])
        self.assertIsNone(values[60])
        self.assertEqual(values[180], {"net": 80, "span_seconds": 180})
        self.assertEqual(values[300], {"net": 120, "span_seconds": 270})

    def test_twelve_second_sampling_exposes_actual_span_for_thirty_seconds(self):
        values = self.run_windows([(36, 80), (24, 100), (12, 170), (0, 200)])
        self.assertEqual(values[30], {"net": 120, "span_seconds": 36})
        self.assertIsNone(self.run_windows([(48, 80), (12, 170), (0, 200)])[30])

    def test_duplicates_out_of_order_and_future_quotes_do_not_replace_data(self):
        values = self.run_windows([(60, 100), (30, 110), (30, 500), (42, 600), (0, 140), (-1, 999)])
        self.assertEqual(values[30]["net"], 30)
        self.assertEqual(values[60]["net"], 40)

    def test_missing_or_stale_latest_funds_clear_windows(self):
        for rows in ([(60, 100), (20, 130), (0, None)], [(100, 100), (40, 130)]):
            with self.subTest(rows=rows):
                self.assertTrue(all(value is None for value in self.run_windows(rows).values()))

    def test_afternoon_never_uses_morning_or_prior_day_baselines(self):
        self.now = self.now.replace(hour=13, minute=1)
        values = self.run_windows([(86400, 70), (5460, 80), (60, 90), (0, 100)])
        self.assertEqual(values[60]["net"], 10)
        self.assertIsNone(values[180])
        self.assertIsNone(values[300])


if __name__ == "__main__":
    unittest.main()
