import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from fund_flow_windows import BEIJING
from fund_market_replay import append_capture, build_replay, quote


class FundMarketReplayTests(unittest.TestCase):
    start = datetime(2026, 12, 9, 10, 0, tzinfo=BEIJING).timestamp()

    def frame(self, offset, net, *, complete=True, source_offset=None, boards=("main",)):
        at = self.start + offset
        return {
            "received_at": at, "complete": complete, "total": 1, "boards": boards,
            "quotes": [quote({
                "f12": "600001", "f13": 1, "f62": net,
                "f124": at if source_offset is None else self.start + source_offset,
                "f2": 11, "f5": 100, "f6": 105000,
            })],
        }

    def test_90_second_history_stale_fallback_and_approximate_spans(self):
        frames = [self.frame(offset, net) for offset, net in
                  [(0, 100000), (90, 200000), (180, 340000), (270, 280000)]]
        frames.append(self.frame(360, 99999999, complete=False))
        frames.append(self.frame(450, 300000))
        _first, _second, _third, complete, stale, recovered = build_replay(frames)["frames"]
        row = complete["data"]["rows"][0]
        self.assertEqual(row["vwap"], 10.5)
        self.assertEqual(row["windows"], {
            30: None, 60: None, 180: {"net": 80000, "span_seconds": 180},
            300: {"net": 180000, "span_seconds": 270},
        })
        self.assertEqual(row["history"][-1]["net"], -60000)
        self.assertEqual(stale["state"], "incomplete")
        self.assertEqual(stale["data"], complete["data"])
        row = recovered["data"]["rows"][0]
        self.assertEqual(row["history"][-1]["span"], 180)
        self.assertEqual(row["history"][-1]["net"], 20000)

    def test_repeated_and_reversed_source_time_do_not_enter_history(self):
        frames = [self.frame(0, 4), self.frame(90, 100, source_offset=0),
                  self.frame(180, 100, source_offset=-1), self.frame(270, 5)]
        _, repeat, reversal, recovered = build_replay(frames)["frames"]
        self.assertEqual(repeat["state"], "unchanged")
        self.assertEqual(reversal["state"], "unchanged")
        points = recovered["data"]["rows"][0]["history"]
        self.assertEqual([point["net"] for point in points], [None, 1])

    def test_scope_change_and_lunch_discard_old_context(self):
        new_scope = self.frame(90, 900, complete=False, boards=("main", "chinext"))
        afternoon = self.frame(3 * 3600, 1200, complete=False, boards=("main", "chinext"))
        results = build_replay([self.frame(0, 10), new_scope, afternoon])["frames"]
        self.assertIsNone(results[1]["data"])
        self.assertIsNone(results[2]["data"])

    def test_capture_contains_only_requested_boards_and_strips_other_fields(self):
        market = [
            {"f12": "600001", "f13": 1, "f124": self.start, "f62": "1200", "private": "discard"},
            {"f12": "300001", "f13": 0, "f124": self.start, "f62": 1350},
        ]
        with tempfile.TemporaryDirectory() as path:
            for source in ("eastmoney_push2", "sina_fallback"):
                append_capture(path, market, {"source": source, "complete": True}, 2, ("main",),
                               lambda code: "main" if code.startswith("60") else "chinext", self.start)
            capture = next(Path(path).glob("*.jsonl"))
            full, degraded = [json.loads(line) for line in capture.read_text().splitlines()]
        self.assertEqual([row["key"] for row in full["quotes"]], ["1.600001"])
        self.assertEqual(full["quotes"][0]["main"], 1200)
        self.assertNotIn("private", full["quotes"][0])
        self.assertEqual(degraded["quotes"], [])
        self.assertFalse(degraded["complete"])

    def test_day_change_uses_provider_value_and_missing_stays_missing(self):
        base = {"f12": "600001", "f13": 1, "f2": 11, "f5": 100, "f6": 105000}
        for value, expected in ((2.35, 2.35), ("-1.20", -1.2), (0, 0), ("-", None), (None, None)):
            with self.subTest(value=value):
                row = quote({**base, "f3": value})
                self.assertEqual(row["change"], expected)
                self.assertEqual(row["vwap"], 10.5)


if __name__ == "__main__":
    unittest.main()
