"""The new view reuses the fast batch and never edits formal screening data."""
import copy
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import fast_track as ft


class FocusFundFeedTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 10, 10, 0, tzinfo=ft.TZ)
        self.enabled = True
        self.formal = {"capital_rank": [{"code": "000001"}]}
        self.runner = ft.FastTrackRunner(
            get_formal_result=lambda: self.formal,
            get_holdings=lambda: [],
            get_manual_focus=lambda: [],
            is_enabled=lambda: self.enabled,
            is_trading_hours_fn=lambda: True,
        )

    def sample(self, seconds, amount, *, source=None, error=None, price=12):
        moment = self.start + timedelta(seconds=seconds)
        at = self.start + timedelta(seconds=seconds if source is None else source)
        rows = [{"f13": 0, "f12": "000001", "f2": price, "f62": amount, "f124": at.timestamp(),
                 "f5": 100, "f6": 120000}]
        with patch.object(ft, "fetch_fast_quotes", return_value=([] if error else rows, error)) as fetch:
            self.runner.run_once(now=moment)
            fetch.assert_called_once()
        return self.runner.fund_snapshot(now=moment)["replay"]["frames"][0]

    def test_two_short_windows_share_the_existing_batch(self):
        formal_before = copy.deepcopy(self.formal)
        for tick in range(6):
            frame = self.sample(tick * 12, tick * 10000)
        windows = frame["data"]["rows"][0]["windows"]
        self.assertEqual(windows[30], {"net": 30000, "span_seconds": 36})
        self.assertEqual(windows[60], {"net": 50000, "span_seconds": 60})
        self.assertEqual(self.formal, formal_before)

    def test_duplicate_and_failed_updates_do_not_publish_short_windows(self):
        self.sample(0, 10000)
        frame = self.sample(12, 99999, source=0)
        self.assertEqual(frame["state"], "waiting")
        self.assertIsNone(frame["data"])
        frame = self.sample(24, 0, error="429")
        self.assertEqual(frame, {"state": "unavailable", "data": None})
        recovered = self.sample(36, 40000)
        self.assertEqual(recovered["data"]["rows"][0]["windows"][30],
                         {"net": 30000, "span_seconds": 36})

    def test_closed_stale_and_disabled_views_have_no_data(self):
        self.sample(0, 10000)
        for at, enabled, state in ((self.start + timedelta(seconds=31), True, "waiting"),
                                    (self.start.replace(hour=12), True, "closed"),
                                    (self.start, False, "disabled")):
            with self.subTest(state=state):
                self.enabled = enabled
                frame = self.runner.fund_snapshot(now=at)["replay"]["frames"][0]
                self.assertEqual(frame, {"state": state, "data": None})

    def test_price_position_tracks_recent_flow_while_price_falls(self):
        first = self.sample(0, 10000, price=12.30)["data"]["rows"][0]["observation"]
        self.assertEqual(first, {"position": "高于均价"})
        inflow = self.sample(12, 40000, price=12.01)["data"]["rows"][0]["observation"]
        self.assertEqual(inflow, {"position": "均价附近", "flow": "净流入", "span": 12,
                                  "retreat": True, "net": 30000})
        outflow = self.sample(24, 5000, price=11.98)["data"]["rows"][0]["observation"]
        self.assertEqual(outflow, {"position": "低于均价", "flow": "净流出", "span": 12,
                                   "retreat": True, "net": -35000})
        later = self.sample(60, 50000, price=12.02)["data"]["rows"][0]["observation"]
        self.assertEqual(later, {"position": "高于均价"})

    def test_pilot_uses_only_six_symbols_and_the_primary_route(self):
        self.runner.pilot = True
        self.formal["capital_rank"] = [{"code": f"{i:06d}"} for i in range(1, 11)]
        with patch.object(ft, "fetch_fast_quotes", return_value=([], "403")) as fetch:
            with patch.object(ft.reg.GLOBAL_EM_BUDGET, "snapshot",
                              return_value={"errors_by_category": {"fast_track": {"http_403": 1}}}):
                self.runner.run_once(now=self.start)
        self.assertEqual(fetch.call_args.args[0], [f"{i:06d}" for i in range(1, 7)])
        self.assertTrue(fetch.call_args.kwargs["primary_only"])
        self.assertTrue(fetch.call_args.kwargs["fetch_json_fn"].keywords["direct_only"])
        self.assertTrue(self.runner._pilot_paused)

    def test_fifteen_second_trial_has_eight_slots_and_reverts_at_expiry(self):
        self.runner.pilot = True
        self.runner.pilot_trial_until = 100
        with patch.object(ft.time, "monotonic", return_value=99):
            self.assertEqual(self.runner._sampling_profile(), (15, 8))
            for second in (0, 15, 30, 45, 60):
                frame = self.sample(second, second * 10000)
            windows = frame["data"]["rows"][0]["windows"]
            self.assertEqual(windows[30]["span_seconds"], 30)
            self.assertEqual(windows[60]["span_seconds"], 60)
        with patch.object(ft.time, "monotonic", return_value=100):
            self.assertEqual(self.runner._sampling_profile(), (12, 6))

    def test_funds_quotas_are_independent_and_deduplicate_before_request(self):
        self.runner._get_fund_watchlist = lambda: [f"{i:06d}" for i in range(8, 25)]
        self.formal["capital_rank"] = [{"code": f"{i:06d}"} for i in range(1, 11)]
        with patch.object(ft, "fetch_fast_quotes", return_value=([], None)) as fetch:
            result = self.runner.run_once(now=self.start)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], [f"{i:06d}" for i in range(1, 23)])
        self.assertEqual(result["interval_seconds"], 15)
        summary = self.runner.fund_snapshot(now=self.start)
        self.assertEqual(summary["focus_codes"], [f"{i:06d}" for i in range(1, 9)])
        self.assertIn("000022", summary["requested_codes"])
        self.assertNotIn("000023", summary["requested_codes"])

    def test_new_watchlist_stock_displays_when_batch_quote_clock_is_unchanged(self):
        watchlist = []
        self.runner._get_fund_watchlist = lambda: watchlist
        self.sample(0, 10000)
        watchlist.append("601628")
        rows = [
            {"f13": 0, "f12": "000001", "f2": 99, "f62": 99999, "f124": self.start.timestamp()},
            {"f13": 1, "f12": "601628", "f2": 19, "f62": 12000, "f124": self.start.timestamp()},
        ]
        moment = self.start + timedelta(seconds=15)
        with patch.object(ft, "fetch_fast_quotes", return_value=(rows, None)) as fetch:
            self.runner.run_once(now=moment)
        fetch.assert_called_once()
        self.assertIn("601628", fetch.call_args.args[0])
        frame = self.runner.fund_snapshot(now=moment)["replay"]["frames"][0]
        self.assertEqual(frame["state"], "complete")
        existing, added = frame["data"]["rows"]
        self.assertEqual((existing["price"], existing["main"], len(existing["history"])), (12, 10000, 1))
        self.assertEqual((added["code"], added["price"]), ("601628", 19))
        self.assertIsNone(added["windows"][30])
        self.assertIsNone(added["windows"][60])


if __name__ == "__main__":
    unittest.main()
