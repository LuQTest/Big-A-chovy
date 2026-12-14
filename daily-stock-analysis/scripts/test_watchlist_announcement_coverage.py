"""Announcement checks for newly selected and carried-over watchlist stocks."""

import unittest
from unittest.mock import patch

import a_share_daily_screen as screen
import testing_fixtures as fx


def watchlist_row(code):
    return {
        "code": code, "name": "测试", "score": 90, "trigger": 12.0,
        "buy_zone": "11.8-12.1", "invalid": 11.6, "no_chase": ">12.3不追",
        "industry": "半导体", "structure": "突破前观察", "reason": "合成",
    }


class WatchlistAnnouncementCoverageTests(unittest.TestCase):
    def run_screen(self, skip_announcements=False):
        current, carried, unavailable = "600301", "600302", "600303"
        prices = [fx.make_enriched(code, "测试", price=12.1) for code in (current, carried, unavailable)]
        prior = {
            "date": "2026-10-02",
            "items": {
                code: {"code": code, "trigger_price": 12.0, "no_chase": ">12.3不追"}
                for code in (carried, unavailable)
            },
        }
        env = fx.SyntheticEnvironment(
            prices, risk_by_code={current: "clean", carried: "avoid"}, breakout_state=prior,
        )
        with env.active(), patch.object(screen, "build_watchlist", return_value=[watchlist_row(current)]), \
                patch.object(screen, "low_open_wash_rows", return_value=[]):
            result = screen.run_screening_core(
                screen.ScreeningParams(
                    modes=frozenset({"watchlist"}), workers=1, top=50,
                    skip_announcements=skip_announcements,
                ),
                screen.ScreeningHooks(),
            )
        return result

    def test_current_and_carried_stocks_receive_risk_results(self):
        result = self.run_screen()
        rows = {row["code"]: row for row in result["watchlist"]}
        self.assertEqual(rows["600301"]["risk_status"], "clean")
        self.assertEqual(rows["600302"]["risk_status"], "avoid")
        self.assertEqual(rows["600302"]["breakout_phase"], "INVALID")
        self.assertEqual(rows["600303"]["risk_status"], "unknown")
        self.assertEqual(rows["600303"]["breakout_phase"], "WATCHING")
        self.assertEqual(result["announcement_cached_count"], 2)
        self.assertEqual(result["announcement_requested_count"], 1)

    def test_skipping_announcement_checks_keeps_carried_stocks_unknown(self):
        result = self.run_screen(skip_announcements=True)
        rows = {row["code"]: row for row in result["watchlist"]}
        self.assertEqual(rows["600302"]["risk_status"], "unknown")
        self.assertEqual(rows["600302"]["breakout_phase"], "WATCHING")


if __name__ == "__main__":
    unittest.main()
