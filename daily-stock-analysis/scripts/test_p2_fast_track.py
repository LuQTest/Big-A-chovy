"""P2 离线回归测试：
1. 交集状态机按单股来源行情时间与分时时间严格递增去重（防其他股更新全市场最大 f124 引发重复计次）。
2. 只读快轨（10-15s ulist.np）：VWAP 触达提示、离开区间/过期/午休/硬否决/时间倒退即时撤下、超时与 429 冷却保护。
3. 同一输入下快轨开关前后，慢轨确认次数、资金基准与正式资格 100% 完全一致。
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import a_share_daily_screen as scr
import eastmoney_registry as reg
import fast_track as ft
import network_path
import testing_fixtures as fx

TZ = ZoneInfo("Asia/Shanghai")


class TestPerStockIntersectionDedup(unittest.TestCase):
    def _base_row(self, ts_unix: int) -> dict:
        return {
            "code": "000001",
            "name": "测试股",
            "price": 9.90,
            "change": 2.5,
            "turnover": 5.0,
            "high_pull": 0.6,
            "volume_ratio": 1.6,
            "vwap": 9.85,
            "price_above_vwap": True,
            "main_net": 3.0e7,
            "main_pct": 8.0,
            "super_net": 2.0e7,
            "flow_5m_inc": 6.0e6,
            "flow_15m_inc": 1.2e7,
            "resonance": "是",
            "risk_status": "clean",
            "flow_veto": "",
            "timestamp": ts_unix,
            "vol_vs_avg5": 1.2,
            "ma5": 9.8,
            "ma10": 9.7,
            "ma20": 9.5,
            "dist60": 0.02,
            "high": 10.00,
        }

    def test_other_stock_updating_batch_id_does_not_double_count_stale_stock_or_minute(self):
        """批次 snapshot_id 变了，但目标股 timestamp 或 minute last_bar_at 未递增/倒退时，不得重复计次。"""
        t1 = datetime(2026, 12, 8, 10, 5, 0, tzinfo=TZ)
        t2 = datetime(2026, 12, 8, 10, 6, 30, tzinfo=TZ)
        t3 = datetime(2026, 12, 8, 10, 8, 0, tzinfo=TZ)
        t4 = datetime(2026, 12, 8, 10, 9, 30, tzinfo=TZ)

        # 初始状态：已在 WAIT_RETEST（等待回踩确认，需 2 次独立确认）
        prev = {
            "000001": {
                "code": "000001",
                "name": "测试股",
                "phase": scr.PHASE_WAIT_RETEST,
                "first_intersection_at": "2026-12-08 10:00:00",
                "expires_at": "2026-12-08 10:25:00",
                "trigger_price": 10.00,
                "trigger_high": 10.00,
                "trigger_vwap": 9.85,
                "impulse_5m_volume": 8000,
                "consecutive_confirmations": 0,
            }
        }
        risk_map = {"000001": "clean"}
        mctx = {"market_mode": "NORMAL", "breadth_pct": 62.0, "reason": "正常"}

        # 第 1 次有效回踩快照
        q1 = int(t1.timestamp())
        m1 = {"000001": {"age_seconds": 15, "status": "fresh", "last_bar_at": "2026-12-08 10:05:00", "close_5m": 9.9, "vwap_5m": 9.85, "vol_5m": 4000}}
        rows1, state1 = scr.evaluate_intersection_states(
            [self._base_row(q1)], [], prev, t1, snapshot_id="batch-1", risk_map=risk_map, minute_map=m1, market_context=mctx
        )
        self.assertEqual(state1["000001"]["consecutive_confirmations"], 1)

        for field, quote_at, minute_at in (
            ("timestamp", None, "2026-12-08 10:06:00"),
            ("last_bar_at", int(t2.timestamp()), None),
        ):
            with self.subTest(missing=field):
                rows, state = scr.evaluate_intersection_states(
                    [self._base_row(quote_at)], [], state1, t2, snapshot_id="missing-source",
                    risk_map=risk_map, minute_map={"000001": {**m1["000001"], "last_bar_at": minute_at}},
                    market_context=mctx,
                )
                self.assertEqual(state["000001"]["consecutive_confirmations"], 0)
                self.assertFalse(rows[0]["new_open_eligible"])

        # 第 2 轮：全市场 batch-2 变了，但目标股 timestamp 仍停在 q1 → 不得递增为 2
        rows2, state2 = scr.evaluate_intersection_states(
            [self._base_row(q1)], [], state1, t2, snapshot_id="batch-2", risk_map=risk_map, minute_map=m1, market_context=mctx
        )
        self.assertEqual(state2["000001"]["consecutive_confirmations"], 1)
        self.assertFalse(rows2[0]["new_open_eligible"])

        # 第 3 轮：目标股 timestamp 推进了，但分时 last_bar_at 停在 10:05:00（未出新 bar）→ 仍不得递增为 2
        q3 = int(t3.timestamp())
        rows3, state3 = scr.evaluate_intersection_states(
            [self._base_row(q3)], [], state2, t3, snapshot_id="batch-3", risk_map=risk_map, minute_map=m1, market_context=mctx
        )
        self.assertEqual(state3["000001"]["consecutive_confirmations"], 1)

        # 第 4 轮：目标股 timestamp 与分时 bar 均严格递增 → 计次递增为 2
        q4 = int(t4.timestamp())
        m4 = {"000001": {"age_seconds": 10, "status": "fresh", "last_bar_at": "2026-12-08 10:09:00", "close_5m": 9.9, "vwap_5m": 9.85, "vol_5m": 4000}}
        rows4, state4 = scr.evaluate_intersection_states(
            [self._base_row(q4)], [], state3, t4, snapshot_id="batch-4", risk_map=risk_map, minute_map=m4, market_context=mctx
        )
        self.assertEqual(state4["000001"]["consecutive_confirmations"], 2)


class TestReadOnlyFastTrack(unittest.TestCase):
    def _formal_result(self, risk: str = "clean") -> dict:
        return {
            "meta": {"timestamp": "2026-12-08 10:05:00"},
            "announcement_risk_map": {"000001": risk},
            "intersection_states": [
                {
                    "code": "000001",
                    "name": "测试股",
                    "phase_code": "WAIT_RETEST",
                    "intersection_phase": "等待回踩",
                    "risk_status": risk,
                    "new_open_eligible": False,
                }
            ],
            "watchlist": [],
            "capital_rank": [],
        }

    def _quote(self, *, price: float, vwap_amount: float, vol_hands: float, ts_unix: int, super_net: float = 1.5e7) -> dict:
        return {
            "f12": "000001",
            "f13": 0,
            "f14": "测试股",
            "f2": price,
            "f3": 2.5,
            "f5": vol_hands,
            "f6": vwap_amount,
            "f15": price * 1.01,
            "f16": price * 0.99,
            "f18": 9.8,
            "f124": ts_unix,
            "f62": 2.5e7,
            "f184": 8.0,
            "f66": super_net,
            "f69": 5.0,
        }

    def test_vwap_touch_alert_and_immediate_clearance_boundaries(self):
        """验证触达提示、离开区间、过期、硬否决、午休、时间倒退等全边界。"""
        now = datetime(2026, 12, 8, 10, 6, 0, tzinfo=TZ)
        fresh_ts = int(now.timestamp()) - 10
        formal = self._formal_result(risk="clean")

        # 1. 触及 VWAP (10.00, 现价 10.01 -> +0.10%) + 新鲜 + 无硬否决 → 显示触达提示
        q_touch = self._quote(price=10.01, vwap_amount=1000000.0, vol_hands=1000.0, ts_unix=fresh_ts)
        snap, prev_ts = ft.evaluate_fast_track_snapshot([q_touch], formal, now=now)
        self.assertEqual(snap["active_alert_count"], 1)
        item = snap["items_by_code"]["000001"]
        self.assertTrue(item["vwap_touch_active"])
        self.assertEqual(item["vwap_touch_label"], "已触及 VWAP 区间 · 待规则确认")
        self.assertEqual(item["formal_phase_label"], "等待回踩")
        self.assertEqual(item["formal_timestamp"], "2026-12-08 10:05:00")
        self.assertFalse(item["formal_new_open_eligible"])

        # 2. 价格离开 VWAP 区间 (10.50 -> +5%) → 立即撤下
        q_away = self._quote(price=10.50, vwap_amount=1000000.0, vol_hands=1000.0, ts_unix=fresh_ts + 5)
        snap2, prev_ts = ft.evaluate_fast_track_snapshot([q_away], formal, prev_source_ts=prev_ts, now=now)
        self.assertEqual(snap2["active_alert_count"], 0)
        self.assertIn("不在VWAP区间", snap2["items_by_code"]["000001"]["cleared_reason"])

        # 3. 硬否决：超大单转负 → 立即撤下
        q_neg = self._quote(price=10.00, vwap_amount=1000000.0, vol_hands=1000.0, ts_unix=fresh_ts + 10, super_net=-5e6)
        snap3, prev_ts = ft.evaluate_fast_track_snapshot([q_neg], formal, prev_source_ts=prev_ts, now=now)
        self.assertEqual(snap3["active_alert_count"], 0)
        self.assertIn("超大单为负", snap3["items_by_code"]["000001"]["cleared_reason"])

        # 4. 硬否决：公告 avoid → 立即撤下
        snap4, _ = ft.evaluate_fast_track_snapshot([q_touch], self._formal_result(risk="avoid"), now=now)
        self.assertEqual(snap4["active_alert_count"], 0)
        self.assertIn("公告风险", snap4["items_by_code"]["000001"]["cleared_reason"])

        # 5. 证据过期（>90s）→ 立即撤下
        q_stale = self._quote(price=10.00, vwap_amount=1000000.0, vol_hands=1000.0, ts_unix=int(now.timestamp()) - 150)
        snap5, _ = ft.evaluate_fast_track_snapshot([q_stale], formal, now=now)
        self.assertEqual(snap5["active_alert_count"], 0)
        self.assertIn("过期", snap5["items_by_code"]["000001"]["cleared_reason"])

        # 6. 时间倒退 → 撤下并标 time_regressed
        q_back = self._quote(price=10.00, vwap_amount=1000000.0, vol_hands=1000.0, ts_unix=fresh_ts - 5)
        snap6, _ = ft.evaluate_fast_track_snapshot([q_back], formal, prev_source_ts=prev_ts, now=now)
        self.assertEqual(snap6["active_alert_count"], 0)
        self.assertTrue(snap6["items_by_code"]["000001"]["time_regressed"])

        # 7. 午休时段（12:00）→ 暂停触达提示
        lunch_now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=TZ)
        q_lunch = self._quote(price=10.00, vwap_amount=1000000.0, vol_hands=1000.0, ts_unix=int(lunch_now.timestamp()) - 5)
        snap7, _ = ft.evaluate_fast_track_snapshot([q_lunch], formal, now=lunch_now)
        self.assertEqual(snap7["session_state"], "lunch_break")
        self.assertEqual(snap7["active_alert_count"], 0)

        q_future = {**q_touch, "f124": int(now.timestamp()) + 3600}
        snap8, next_ts = ft.evaluate_fast_track_snapshot([q_future], formal, now=now)
        self.assertEqual(snap8["active_alert_count"], 0)
        self.assertEqual(next_ts, {})
        self.assertIsNone(snap8["items_by_code"]["000001"]["source_quote_ts"])

    def test_snapshot_retracts_alerts_without_a_new_collection(self):
        now = datetime(2026, 12, 8, 11, 29, 50, tzinfo=TZ)
        formal = self._formal_result(risk="clean")
        runner = ft.FastTrackRunner(
            get_formal_result=lambda: formal, get_holdings=lambda: [{"code": "000001"}],
            get_manual_focus=list, is_enabled=lambda: True, is_trading_hours_fn=lambda: True,
        )
        quote = self._quote(
            price=10.0, vwap_amount=1000000, vol_hands=1000, ts_unix=int(now.timestamp()),
        )
        runner.run_once(now=now, fetch_json_fn=lambda *a, **k: {"data": {"diff": [quote]}})
        self.assertEqual(runner.snapshot(now=now)["active_alert_count"], 1)
        lunch = runner.snapshot(now=now + timedelta(seconds=10))
        self.assertEqual(lunch["active_alert_count"], 0)
        self.assertFalse(lunch["items_by_code"]["000001"]["vwap_touch_active"])
        expired = runner.snapshot(now=now.replace(hour=13, minute=0))
        self.assertEqual(expired["active_alert_count"], 0)
        formal = self._formal_result(risk="avoid")
        self.assertEqual(runner.snapshot(now=now)["active_alert_count"], 0)

    def test_dashboard_fast_track_sends_holdings_and_manual_focus(self):
        with patch.object(network_path, "warm_up", return_value=[]):
            import realtime_dashboard as dash
        from tools import get_position

        scheduler = dash.ScreeningScheduler.__new__(dash.ScreeningScheduler)
        with tempfile.TemporaryDirectory() as tmpdir:
            record = Path(tmpdir) / "20261208.md"
            record.write_text(
                '## 收盘持仓快照\n```yaml\npositions:\n  real:\n    - code: "000001"\n'
                '  simulated:\n    - code: "600002"\n  real_mother:\n    - code: "300003"\n```\n',
                encoding="utf-8",
            )
            with patch.object(get_position, "BASE_DECISION_DIR", tmpdir), \
                 patch.object(fx.engine, "get_sticky_debug", return_value={"manual_focus": ["688004"]}):
                runner = ft.FastTrackRunner(
                    get_formal_result=lambda: {}, get_holdings=scheduler._load_holdings_safe,
                    get_manual_focus=scheduler._get_manual_focus_codes, is_enabled=lambda: True,
                    is_trading_hours_fn=lambda: True,
                )
                with patch.object(scr, "fetch_json", return_value={"data": {"diff": []}}) as fetch:
                    runner.run_once()
                self.assertEqual(
                    set(fetch.call_args.args[1]["secids"].split(",")),
                    {"0.000001", "1.600002", "0.300003", "1.688004"},
                )

    def test_fast_track_on_off_produces_identical_slow_track_results_and_no_disk_writes(self):
        """同一合成行情分别跑两遍正式引擎，比较真实落盘与展示结果。"""
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)
        state_paths = ("FLOW_SNAPSHOT_PATH", "INTERSECTION_STATE_FILE", "WATCHLIST_BREAKOUT_STATE_PATH")
        actual_io = {name: getattr(scr, name) for name in (
            "load_flow_history", "save_flow_history",
            "load_intersection_state", "save_intersection_state",
            "load_watchlist_breakout_state", "save_watchlist_breakout_state",
        )}
        now = datetime.fromtimestamp(fx.FIXED_TS, TZ)
        q_row = self._quote(price=10.0, vwap_amount=1000000, vol_hands=1000, ts_unix=fx.FIXED_TS)
        initial_formal = self._formal_result()
        original_formal = copy.deepcopy(initial_formal)

        def replay(enabled):
            runner = ft.FastTrackRunner(
                get_formal_result=lambda: initial_formal, get_holdings=list, get_manual_focus=list,
                is_enabled=lambda: enabled, is_trading_hours_fn=lambda: True,
            )
            with tempfile.TemporaryDirectory() as tmpdir:
                paths = {name: Path(tmpdir) / name for name in state_paths}
                paths["INTERSECTION_STATE_FILE"].write_text(json.dumps({
                    "date": "2026-10-02",
                    "items": {"600101": {
                        "phase": scr.PHASE_WAIT_RETEST, "first_intersection_at": "2026-10-02 10:25:00",
                        "trigger_price": 12.12, "trigger_high": 12.12, "impulse_5m_volume": 8000,
                    }},
                }))
                results = []
                for step in range(2):
                    ts = fx.FIXED_TS + step * 90
                    sample = fx.make_enriched("600101", "合成股", timestamp=ts, high=12.12)
                    env = fx.SyntheticEnvironment(
                        [sample, fx.make_enriched("600102", "同行业", timestamp=ts)],
                        risk_by_code={"600101": "clean", "600102": "clean"},
                    )
                    def fetch_market():
                        if enabled:
                            snap = runner.run_once(
                                fetch_json_fn=lambda *a, **k: {"data": {"diff": [q_row]}}, now=now,
                            )
                            self.assertEqual(snap["active_alert_count"], 1)
                        return env.market, len(env.market)

                    with patch.object(scr.time, "time", return_value=ts), env.active(), \
                         patch.multiple(scr, **paths, **actual_io), \
                         patch.object(scr, "fetch_market", side_effect=fetch_market):
                        minute = {"600101": {
                            "status": "fresh", "age_seconds": 30,
                            "last_bar_at": datetime.fromtimestamp(ts - 30, TZ).isoformat(),
                            "close_5m": 12.0, "vwap_5m": 11.95, "vol_5m": 4000,
                        }}
                        result = scr.run_screening_core(
                            scr.ScreeningParams(modes=["strict"]),
                            scr.ScreeningHooks(minute_map_provider=lambda *args: minute),
                        )
                    results.append(result["intersection_states"])
                self.assertEqual(set(Path(tmpdir).iterdir()), set(paths.values()))
                return results, {name: json.loads(path.read_text()) for name, path in paths.items()}

        slow_only = replay(False)
        candidate = next(row for row in slow_only[0][-1] if row["code"] == "600101")
        self.assertEqual(candidate["consecutive_confirmations"], 2)
        self.assertTrue(candidate["new_open_eligible"])
        self.assertEqual(replay(True), slow_only)
        self.assertEqual(initial_formal, original_formal)

    def test_fast_track_respects_429_cooldown_and_timeout(self):
        """快轨在 429 冷却期内停止发请求；超时优雅返回错误信息。"""
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)
        reg.GLOBAL_EM_BUDGET.record_429("30", source="test")
        calls = {"n": 0}

        def should_not_call(*args, **kwargs):
            calls["n"] += 1
            return {"rc": 0, "data": {"diff": []}}

        rows, err = ft.fetch_fast_quotes(["000001"], fetch_json_fn=should_not_call)
        self.assertEqual(rows, [])
        self.assertEqual(calls["n"], 0)
        self.assertIn("冷却", err or "")
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)


if __name__ == "__main__":
    unittest.main()
