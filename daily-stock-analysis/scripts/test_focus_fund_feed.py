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

    def sample(self, seconds, amount, *, source=None, error=None, price=12, change=None):
        moment = self.start + timedelta(seconds=seconds)
        at = self.start + timedelta(seconds=seconds if source is None else source)
        rows = [{"f13": 0, "f12": "000001", "f2": price, "f3": change, "f62": amount, "f124": at.timestamp(),
                 "f5": 100, "f6": 120000}]
        with patch.object(ft, "fetch_fast_quotes", return_value=([] if error else rows, error)) as fetch:
            self.runner.run_once(now=moment)
            fetch.assert_called_once()
        return self.runner.fund_snapshot(now=moment)["replay"]["frames"][0]

    def test_fast_track_preserves_each_quote_day_change(self):
        for seconds, value in ((0, 2.35), (12, -1.2), (24, None)):
            with self.subTest(value=value):
                frame = self.sample(seconds, seconds * 10000, change=value)
                self.assertEqual(frame["data"]["rows"][0]["change"], value)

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

    @patch.object(ft, "dynamic_focus_data", return_value=([f"{i:06d}" for i in range(1, 9)], {}))
    def test_funds_quotas_are_independent_and_deduplicate_before_request(self, dynamic):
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

    @patch.object(ft, "dynamic_focus_data", return_value=(["000001"], {}))
    def test_new_watchlist_stock_displays_when_batch_quote_clock_is_unchanged(self, dynamic):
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


    def test_dynamic_rank_ignores_fixed_lists_and_preserves_watchlist(self):
        import tempfile
        from pathlib import Path
        self.runner._get_fund_watchlist = lambda: ["000009", "600001"]
        self.runner._get_holdings = self.runner._get_manual_focus = lambda: self.fail("fixed list read")
        self.formal["watchlist"] = [{"code":"600002"}]
        def frame(t, multiplier):
            at = self.start.timestamp() + t
            rows = [dict(code=f"{i:06d}", key=f"0.{i:06d}", at=at, price=10, vwap=10, main=(i-1)*multiplier)
                    for i in range(1,10)]
            return ft.json.dumps(dict(received_at=at, boards=["main"], total=len(rows), complete=True, quotes=rows))+"\n"
        with tempfile.TemporaryDirectory() as tmp, patch("fund_dashboard.capture_directory",return_value=Path(tmp)):
            path = Path(tmp)/"20261210.jsonl"
            path.write_text(frame(-180,0)+frame(0,1))
            with patch.object(ft,"fetch_fast_quotes",return_value=([],None)) as fetch:
                self.runner.run_once(now=self.start)
                self.assertEqual(fetch.call_args.args[0],[f"{i:06d}" for i in range(9,1,-1)]+["600001"])
            self.assertEqual(ft.dynamic_focus_data(self.start+timedelta(seconds=181))[0],[])
            path.write_text(frame(-180,0)+frame(0,-1))
            self.assertEqual(ft.dynamic_focus_data(self.start)[0],[])
            path.write_text(frame(0,1))
            self.assertEqual(ft.dynamic_focus_data(self.start)[0],[])


    def test_first_batch_slow_baseline_and_fast_takeover(self):
        self.runner._get_fund_watchlist = lambda: ["000002"]
        at = self.start.timestamp()
        history = {k: [(at-180, 12000), (at-270, 1000)] for k in ("0.000001", "0.000002")}
        with patch.object(ft, "dynamic_focus_data", return_value=(["000001"], history)):
            for tick in range(21):
                moment = self.start + timedelta(seconds=tick*15)
                quotes = [dict(f12=c, f13=0, f2=10, f62=10000+tick, f124=moment.timestamp())
                          for c in ("000001","000002")]
                with patch.object(ft, "fetch_fast_quotes", return_value=(quotes, None)) as fetch:
                    self.runner.run_once(now=moment)
                    fetch.assert_called_once()
                rows = self.runner.fund_snapshot(now=moment)["replay"]["frames"][0]["data"]["rows"]
                self.assertEqual(len(rows), 2)
                for row in rows:
                    w = row["windows"]
                    if tick == 0:
                        self.assertIsNone(w[30])
                        self.assertIsNone(w[60])
                        self.assertEqual(w[180]["net"], -2000)
                        self.assertEqual(w[300], dict(net=9000, span_seconds=270, baseline_source="slow"))
                        self.assertEqual(len(row["history"]), 1)
                    if tick == 12:
                        self.assertEqual(w[180], dict(net=12, span_seconds=180))
                    if tick == 20:
                        self.assertEqual(w[300], dict(net=20, span_seconds=300))

    def test_no_false_fallback(self):
        t = self.start.timestamp()
        row = dict(key="0.000001", at=t, main=0, windows={180:None,300:None})
        ft.fill_slow_windows(row, {"1.000001":[(t-180,1)], "0.000001":[(t-230,9),(t-300,None)]})
        self.assertEqual(row["windows"], {180:None,300:None})


if __name__ == "__main__":
    unittest.main()
