import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import a_share_daily_screen as screen
import kline_history as history
import realtime_engine as engine
from state_commit import RoundCommit


PRIOR = "2026-12-11"
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=history.BEIJING)


def bar(day, close=10.0):
    return {"date": day, "open": 10.0, "high": 12.0, "low": 9.0, "close": close, "vol": 1000.0}


def bars():
    return [bar((date.fromisoformat(PRIOR) - timedelta(days=i)).isoformat()) for i in range(65, -1, -1)]


def normalized_quote():
    return screen.normalize_row({
        "f12": "600000", "f124": NOW.timestamp(), "f2": 11.0, "f3": 10.0, "f5": 1000,
        "f6": 1100000, "f8": 4, "f10": 1.5, "f15": 12.0, "f16": 9.0,
        "f17": 10.0, "f18": 10.0, "f21": 1.0e9,
    })


class KlineHistoryTests(unittest.TestCase):
    def test_completed_history_survives_restart_and_ignores_older_updates(self):
        local = bars()
        current = bar(NOW.date().isoformat())
        self.assertEqual(history.completed_bars((local + [current], "tencent_qfq"), PRIOR), local)
        self.assertEqual(history.completed_bars((local, "sina_daily"), PRIOR), [])
        with tempfile.TemporaryDirectory() as root:
            db = Path(root) / "kline_history.sqlite3"
            self.assertEqual(history.read_history(db), {})
            self.assertFalse(db.exists())
            history.save_history({"600000": local}, db)
            history.save_history({"600000": local[:-1]}, db)
            self.assertEqual(history.read_history(db), {"600000": local})

    def test_current_bar_requires_recent_quote_and_matching_previous_session_and_price(self):
        raw = normalized_quote()
        local = history.combine_history(bars(), raw, NOW, PRIOR)
        self.assertEqual(local[0][-1], bar(NOW.date().isoformat(), close=11))
        self.assertEqual(local[1], "local_qfq_snapshot")
        for quote, now, prior in (
            (dict(raw, prev_close=9.5), NOW, PRIOR),
            (raw, NOW, "2026-12-10"),
            (raw, NOW + timedelta(seconds=181), PRIOR),
            (dict(raw, timestamp=NOW.timestamp() + 1), NOW, PRIOR),
            (dict(raw, volume=0), NOW, PRIOR),
        ):
            self.assertIsNone(history.combine_history(bars(), quote, now, prior))

    def test_previous_session_skips_nontrading_days_and_fails_closed(self):
        calendar = SimpleNamespace(is_open=lambda day: SimpleNamespace(
            status="ok", data={"is_open": day.weekday() < 5},
        ))
        self.assertEqual(history.previous_session(NOW.date(), calendar), PRIOR)
        self.assertIsNone(history.previous_session(date(2026, 12, 13), calendar))
        unavailable = SimpleNamespace(is_open=lambda day: SimpleNamespace(status="unavailable"))
        self.assertIsNone(history.previous_session(NOW.date(), unavailable))

    def test_shadow_preserves_original_and_prefer_avoids_a_request_with_valid_history(self):
        raw = normalized_quote()
        provider = (bars() + [bar(NOW.date().isoformat(), close=11)], "tencent_qfq")
        with patch.object(history, "read_history", return_value={"600000": bars()}), \
             patch.object(history, "previous_session", return_value=PRIOR), \
             patch.object(engine, "_calendar"), \
             patch.object(engine, "datetime", wraps=datetime) as clock, \
             patch.object(history, "save_history") as save_history, \
             patch.object(engine, "_cached_fetch_kline", return_value=provider) as fetch:
            clock.now.return_value = NOW
            commit = RoundCommit("shadow")
            shadow, save, counts = engine._snapshot_kline_round("shadow", NOW, commit)
            self.assertIs(shadow(raw), provider)
            self.assertEqual(counts["match"], 1)
            save()
            self.assertTrue(commit.abort())
            save_history.assert_not_called()
            prefer, _, counts = engine._snapshot_kline_round("prefer", NOW, RoundCommit("prefer"))
            self.assertEqual(prefer(raw)[1], "local_qfq_snapshot")
            self.assertEqual(counts["local_used"], 1)
            fetch.assert_called_once()
            self.assertIs(prefer(dict(raw, prev_close=9.5)), provider)
            self.assertEqual(fetch.call_count, 2)
