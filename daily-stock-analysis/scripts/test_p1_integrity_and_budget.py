"""P1 回归测试：分页去重完整性、请求预算与 429 跨 worker 冷却、线程独占 Session、
分段独立计时、端点注册表 --check-all 及情绪/日频资金/概念列表业务响应验收。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import a_share_daily_screen as scr
import eastmoney_registry as reg
import network_path as np
from tools.data_sources.contracts import ResultStatus
from tools.data_sources.http import HTTPClientError, HTTPResponse
from tools.data_sources.sentiment import EastmoneySentimentSource
from tools.data_sources.context import ContextSource
from tools.data_sources.cache import JsonCache


def _mk_row(code: str, name: str = "测试股", change: float = 4.2, price: float = 10.5, f124: int = 1796608800) -> dict:
    return {
        "f12": code,
        "f13": 0 if code.startswith(("00", "30")) else 1,
        "f14": name,
        "f2": price,
        "f3": change,
        "f4": 0.42,
        "f5": 150000,
        "f6": 3.5e8,
        "f7": 4.8,
        "f8": 6.5,
        "f10": 1.9,
        "f15": price * 1.005,
        "f16": price * 0.985,
        "f17": price * 0.99,
        "f18": price / (1 + change / 100.0),
        "f20": 8e9,
        "f21": 6e9,
        "f100": "电网设备",
        "f124": f124,
        "f62": 4.2e7,
        "f184": 12.0,
        "f66": 3.1e7,
        "f69": 8.9,
        "f72": 1.1e7,
        "f75": 3.1,
    }


class TestPaginationIntegrityAndFlowBaseline(unittest.TestCase):
    def setUp(self):
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)
        scr.MARKET_WARNINGS.clear()

    def test_duplicate_row_masking_missing_stock_marks_incomplete_and_skips_flow_save(self):
        """总行数对得上时，重复掩盖漏股也必须判为不完整并保留旧资金基准。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            flow_file = Path(tmpdir) / "flow_snapshot.json"
            wl_file = Path(tmpdir) / "watchlist_breakout_state.json"
            inter_file = Path(tmpdir) / "intersection_state.json"
            # 预设一份旧基准，验证本轮不完整不会覆盖/追加它
            seed_flow = {"date": "2026-12-07", "snapshots": {"000001": [{"ts": 1796608200, "main_net": 1.0e7}]}}
            flow_file.write_text(json.dumps(seed_flow), encoding="utf-8")

            with patch.object(scr, "fetch_indices", return_value=[]), \
                 patch.object(scr, "fetch_sector_indices", return_value=[]), \
                 patch.object(scr, "fill_flow_increments_from_fflow", return_value=0), \
                 patch.object(scr, "FLOW_SNAPSHOT_PATH", flow_file), \
                 patch.object(scr, "WATCHLIST_BREAKOUT_STATE_PATH", wl_file), \
                 patch.object(scr, "INTERSECTION_STATE_FILE", inter_file), \
                 patch.object(scr.time, "sleep", return_value=None):
                # 用 total=102（第1页100条唯一，第2页2条其中1条重复第1页首条）测试真实 fetch_market 逻辑
                p1_rows = [_mk_row(f"{i:06d}", f"股{i}", change=4.0 if i <= 2 else -1.0) for i in range(1, 101)]
                p2_rows = [_mk_row("000001", "股1", change=4.0), _mk_row("000101", "股101", change=-1.0)]

                def fake_fetch_json_real_pages(url, params, timeout=6, retries=0, *, deadline=None, budget_category="other"):
                    pn = int(params.get("pn", 1))
                    if pn == 1:
                        return {"rc": 0, "data": {"total": 102, "diff": p1_rows}}
                    if pn == 2:
                        return {"rc": 0, "data": {"total": 102, "diff": p2_rows}}
                    return {"rc": 0, "data": {"total": 102, "diff": []}}

                with patch.object(scr, "fetch_json", side_effect=fake_fetch_json_real_pages):
                    fake_kline = [
                        {"date": f"2026-10-{d:02d}", "open": 9.8, "close": 10.0, "high": 10.1, "low": 9.7, "vol": 100000}
                        for d in range(1, 30)
                    ]
                    res = scr.run_screening_core(
                        scr.ScreeningParams(modes=["strict"], skip_announcements=True, workers=2),
                        hooks=scr.ScreeningHooks(fetch_kline_fn=lambda code, limit=90: (fake_kline, "mock")),
                    )

            status = res["market_fetch_status"]
            self.assertIs(status["complete"], False)
            self.assertEqual(status["retrieved_rows"], 102)
            self.assertEqual(status["unique_rows"], 101)
            self.assertEqual(status["duplicate_count"], 1)
            self.assertTrue(any("重复" in r or "唯一证券数不足" in r for r in status["integrity_reasons"]))

            # 关闭宽度与共振
            self.assertTrue(res["breadth"]["degraded"])
            self.assertFalse(res["breadth"]["resonance_usable"])

            # 阻止产生新正式资格
            self.assertEqual(res["market_context"]["market_mode"], "CASH")
            for row in res.get("intersection_states") or []:
                self.assertFalse(row.get("new_open_eligible", False))

            # 不把这批残缺数据写入正式 5/15 分钟资金基准
            self.assertFalse(res["flow_history_saved"])
            after_flow = json.loads(flow_file.read_text(encoding="utf-8"))
            self.assertEqual(after_flow, seed_flow)

            # 分段独立计时字段齐全
            timings = res["meta"]["stage_timings"]
            for key in (
                "market_pagination", "indices_and_boards", "kline_enrich",
                "flow_baseline", "pool_build", "low_open_wash",
                "announcements", "post_processing", "other_overhead", "total",
            ):
                self.assertIn(key, timings)
                self.assertGreaterEqual(timings[key], 0.0)
            self.assertEqual(res["meta"]["eastmoney_budget"]["max_requests"], scr.EM_MAX_REQUESTS_PER_ROUND)

    def test_four_bad_pagination_edge_cases_preserve_old_flow_baseline(self):
        """P1.5 验收：缺 f12、缺 f13、补页缺 total、末页多一行，四种情况均判不完整且旧资金基准保持原样。"""
        base_p1 = [_mk_row(f"{i:06d}", f"股{i}", change=4.0 if i <= 2 else -1.0) for i in range(1, 101)]
        good_p2 = [_mk_row("000101", "股101", change=-1.0), _mk_row("000102", "股102", change=-1.0)]

        cases = [
            (
                "missing_f12",
                102,
                base_p1,
                [{"f13": 0, "f14": "无代码", "f2": 10.0, "f3": 1.0}, good_p2[1]],
                102,
            ),
            (
                "missing_f13",
                102,
                base_p1,
                [{k: v for k, v in good_p2[0].items() if k != "f13"}, good_p2[1]],
                102,
            ),
            (
                "placeholder_identity",
                102,
                base_p1,
                [{**good_p2[0], "f12": "-", "f13": "-"}, good_p2[1]],
                102,
            ),
            (
                "missing_total_on_page2",
                102,
                base_p1,
                good_p2,
                None,
            ),
            (
                "extra_row_on_last_page",
                102,
                base_p1,
                good_p2 + [_mk_row("000103", "多一行", change=-1.0)],
                102,
            ),
        ]

        fake_kline = [
            {"date": f"2026-10-{d:02d}", "open": 9.8, "close": 10.0, "high": 10.1, "low": 9.7, "vol": 100000}
            for d in range(1, 30)
        ]

        for label, total_val, p1_rows, p2_rows, p2_total in cases:
            with self.subTest(case=label):
                reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)
                scr.MARKET_WARNINGS.clear()
                with tempfile.TemporaryDirectory() as tmpdir:
                    flow_file = Path(tmpdir) / "flow_snapshot.json"
                    wl_file = Path(tmpdir) / "watchlist_breakout_state.json"
                    inter_file = Path(tmpdir) / "intersection_state.json"
                    seed_flow = {"date": "2026-12-08", "snapshots": {"000001": [{"ts": 1796608200, "main_net": 1.0e7}]}}
                    flow_file.write_text(json.dumps(seed_flow), encoding="utf-8")

                    def fake_fetch(url, params, timeout=6, retries=0, *, deadline=None):
                        pn = int(params.get("pn", 1))
                        if pn == 1:
                            return {"rc": 0, "data": {"total": total_val, "diff": p1_rows}}
                        if pn == 2:
                            d = {"diff": p2_rows}
                            if p2_total is not None:
                                d["total"] = p2_total
                            return {"rc": 0, "data": d}
                        return {"rc": 0, "data": {"total": total_val, "diff": []}}

                    with patch.object(scr, "fetch_json", side_effect=fake_fetch), \
                         patch.object(scr, "fetch_indices", return_value=[]), \
                         patch.object(scr, "fetch_sector_indices", return_value=[]), \
                         patch.object(scr, "fill_flow_increments_from_fflow", return_value=0), \
                         patch.object(scr, "FLOW_SNAPSHOT_PATH", flow_file), \
                         patch.object(scr, "WATCHLIST_BREAKOUT_STATE_PATH", wl_file), \
                         patch.object(scr, "INTERSECTION_STATE_FILE", inter_file), \
                         patch.object(scr.time, "sleep", return_value=None):
                        res = scr.run_screening_core(
                            scr.ScreeningParams(modes=["strict"], skip_announcements=True, workers=2),
                            hooks=scr.ScreeningHooks(fetch_kline_fn=lambda code, limit=90: (fake_kline, "mock")),
                        )

                    self.assertIs(res["market_fetch_status"]["complete"], False, f"{label} 必须判不完整")
                    self.assertTrue(res["breadth"]["degraded"])
                    self.assertFalse(res["breadth"]["resonance_usable"])
                    self.assertEqual(res["market_context"]["market_mode"], "CASH")
                    self.assertFalse(res["flow_history_saved"])
                    self.assertEqual(json.loads(flow_file.read_text(encoding="utf-8")), seed_flow)


class TestRequestBudgetAndRetryAfter(unittest.TestCase):
    def setUp(self):
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)

    def test_kline_outage_does_not_starve_fast_track(self):
        import fast_track

        budget = reg.EastmoneyRequestBudget()
        budget.reset(max_requests=400, fast_track_reserve=8)
        codes = [f"600{i:03d}" for i in range(20)]
        response = Mock(status_code=200)
        response.json.return_value = {"rc": 0, "data": {
            "diff": [{"f13": 1, "f12": code} for code in codes],
        }}
        direct = Mock(proxies={})
        proxy = Mock(proxies={})

        def get(url, **kwargs):
            if "push2his" in url:
                raise ConnectionError("RemoteDisconnected")
            return response

        direct.get.side_effect = get
        proxy.get.side_effect = get
        fetch_json = scr.fetch_json

        def fetch(url, params, **kwargs):
            if url == scr.SINA_KLINE_URL:
                return []
            return fetch_json(url, params, **kwargs)

        def enrich_without_kline(code):
            with self.assertRaisesRegex(RuntimeError, "all kline sources failed"):
                scr.enrich(_mk_row(code))

        with patch.object(reg, "GLOBAL_EM_BUDGET", budget), \
             patch.object(scr, "_tencent_kline_ready", return_value=False), \
             patch.object(scr, "_get_thread_session", return_value=direct), \
             patch.object(scr, "_reset_thread_session"), \
             patch.object(scr, "_HOST_FAILURES", {}), \
             patch.object(scr, "_mark_host_failed"), \
             patch.object(scr, "NETWORK_MODE", "auto"), \
             patch.object(scr, "fetch_json", side_effect=fetch), \
             patch.object(np, "ordered_sessions", return_value=[("直连", direct), ("代理", proxy)]):
            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(enrich_without_kline, (f"601{i:03d}" for i in range(27))))

            kline_calls = direct.get.call_count
            self.assertGreaterEqual(kline_calls, 6)
            self.assertLessEqual(kline_calls, 11)  # 六次失败加至多五个同批在途请求
            proxy.get.assert_not_called()
            limited = budget.snapshot()
            self.assertEqual(limited["by_endpoint"]["kline"], kline_calls)
            self.assertEqual(limited["errors_by_endpoint"]["kline"]["disconnect"], kline_calls)

            for _ in range(392 - kline_calls):
                budget.acquire("market_page")
            with self.assertRaises(reg.EastmoneyBudgetExceeded):
                budget.acquire("market_page")
            for _ in range(8):
                quotes, error = fast_track.fetch_fast_quotes(codes, primary_only=True)
                self.assertIsNone(error)
                self.assertEqual(len(quotes), 20)
            self.assertEqual(budget.snapshot()["issued_total"], 400)
            with self.assertRaises(reg.EastmoneyBudgetExceeded):
                budget.acquire("fast_track")
            budget.record_429("25")
            budget.reset(max_requests=400, fast_track_reserve=8, clear_cooldown=False)
            with self.assertRaises(reg.EastmoneyRateLimited):
                budget.acquire("fast_track")

    def test_budget_counts_startup_page_probe_and_proxy_retry(self):
        """验收口径 2a：首页、补页、探针和切换代理后的重试全部计入整轮请求预算。"""
        class FakeResp:
            def __init__(self, status=200, payload=None, headers=None):
                self.status_code = status
                self._payload = payload or {"rc": 0, "data": {"total": 1, "diff": []}}
                self.headers = headers or {}

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def json(self):
                return self._payload

        class FailThenPassSession:
            def __init__(self, fail=False):
                self.fail = fail
                self.proxies = {}

            def get(self, *args, **kwargs):
                if self.fail:
                    raise ConnectionError("RemoteDisconnected")
                return FakeResp()

            def close(self):
                pass

        # 1. 探针计入 probe
        with patch.object(np, "_session_for", return_value=FailThenPassSession(fail=False)):
            np._probe_requests(None)
        snap_after_probe = reg.GLOBAL_EM_BUDGET.snapshot()
        self.assertEqual(snap_after_probe["by_category"].get("probe"), len(np.PROBE_ENDPOINTS))

        # 2. fetch_json 直连失败切代理重试：直连记 market_startup，代理记 proxy_retry
        s_direct = FailThenPassSession(fail=True)
        s_proxy = FailThenPassSession(fail=False)
        fake_requests = type("FakeReqMod", (), {"Session": FailThenPassSession})()
        with patch.object(scr, "requests", fake_requests), \
             patch.object(scr, "NETWORK_MODE", "auto"), \
             patch.object(np, "ordered_sessions", return_value=[("直连", s_direct), ("代理127.0.0.1:7890", s_proxy)]):
            scr.fetch_json("https://push2.eastmoney.com/webguest/api/qt/clist/get", {"pn": 1}, budget_category="market_startup")

        snap = reg.GLOBAL_EM_BUDGET.snapshot()
        self.assertEqual(snap["by_category"].get("market_startup"), 1)
        self.assertEqual(snap["by_category"].get("proxy_retry"), 1)
        self.assertEqual(snap["errors"].get("disconnect"), 1)
        self.assertEqual(snap["issued_total"], len(np.PROBE_ENDPOINTS) + 2)

    def test_429_retry_after_stops_other_workers_immediately(self):
        """验收口径 2b：模拟 429 + Retry-After，冷却期间其他并发 worker 必须停止追加请求。"""
        actual_http_calls = 0
        calls_lock = threading.Lock()
        first_hit_429 = threading.Event()

        class RateLimitResp:
            status_code = 429
            headers = {"Retry-After": "25"}

            def raise_for_status(self):
                raise RuntimeError("429 Too Many Requests")

        class FakeSession:
            proxies = {}

            def get(self, *args, **kwargs):
                nonlocal actual_http_calls
                with calls_lock:
                    actual_http_calls += 1
                first_hit_429.set()
                return RateLimitResp()

            def close(self):
                pass

        worker_errors = []

        def worker_a():
            try:
                scr.fetch_json("https://push2.eastmoney.com/webguest/api/qt/clist/get", {"pn": 1}, budget_category="market_page")
            except reg.EastmoneyRateLimited as exc:
                worker_errors.append(("A", exc))

        def worker_b():
            first_hit_429.wait(timeout=3.0)
            time.sleep(0.05)  # 确保 A 已写入 Retry-After 冷却期
            try:
                scr.fetch_json("https://push2.eastmoney.com/webguest/api/qt/clist/get", {"pn": 2}, budget_category="market_page")
            except reg.EastmoneyRateLimited as exc:
                worker_errors.append(("B", exc))

        fake_requests = type("FakeReqMod", (), {"Session": FakeSession})()
        with patch.object(scr, "requests", fake_requests), \
             patch.object(scr, "NETWORK_MODE", "direct"), \
             patch.object(scr, "REQUESTS_DIRECT_SESSION", FakeSession()):
            ta = threading.Thread(target=worker_a)
            tb = threading.Thread(target=worker_b)
            ta.start()
            tb.start()
            ta.join(timeout=5.0)
            tb.join(timeout=5.0)

        self.assertEqual(actual_http_calls, 1, "429 冷却期内 worker B 不得再发出真实 HTTP 请求")
        self.assertEqual(len(worker_errors), 2)
        snap = reg.GLOBAL_EM_BUDGET.snapshot()
        self.assertTrue(snap["cooldown_active"])
        self.assertGreaterEqual(snap["blocked_in_cooldown"], 1)
        self.assertEqual(snap["errors"].get("http_429"), 1)

    def test_thread_local_session_isolation_for_direct_and_proxy(self):
        """验证直连与代理 Session 均按线程独占，一个线程 reset 不影响其他线程。"""
        class DummySession:
            def __init__(self):
                self.trust_env = True
                self.proxies = {}
                self.closed = False

            def close(self):
                self.closed = True

        fake_requests = type("FakeReqMod", (), {"Session": DummySession})()
        ids = {}
        barrier = threading.Barrier(2)

        def run_worker(name):
            s_dir = np._session_for(None)
            s_prx = np._session_for("http://127.0.0.1:7890")
            ids[name] = (id(s_dir), id(s_prx))
            barrier.wait(timeout=3.0)
            if name == "w1":
                np.reset_thread_session("http://127.0.0.1:7890")
                ids["w1_after"] = id(np._session_for("http://127.0.0.1:7890"))
            barrier.wait(timeout=3.0)
            if name == "w2":
                ids["w2_after"] = id(np._session_for("http://127.0.0.1:7890"))

        with patch.object(np, "requests", fake_requests):
            t1 = threading.Thread(target=run_worker, args=("w1",))
            t2 = threading.Thread(target=run_worker, args=("w2",))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        self.assertNotEqual(ids["w1"][0], ids["w2"][0])
        self.assertNotEqual(ids["w1"][1], ids["w2"][1])
        self.assertNotEqual(ids["w1"][1], ids["w1_after"])
        self.assertEqual(ids["w2"][1], ids["w2_after"])


class TestEndpointContractsAndBusinessResponses(unittest.TestCase):
    def test_sentiment_three_pools_valid_empty_failed_and_truncated(self):
        """验收口径 3a：情绪三池分别覆盖有效数据、合法空池、失败和截断。"""
        def make_src(fake_get):
            class FakeClient:
                request_count = 0

                def get(self, url, **kwargs):
                    self.request_count += 1
                    return fake_get(url, kwargs)

            return EastmoneySentimentSource(
                client=FakeClient(),
                cache=JsonCache(f"test_sent_{time.time_ns()}", path=Path(tempfile.mkdtemp()) / "c.json"),
            )

        # 1. 有效数据（三池正常）
        def ok_get(url, kwargs):
            self.assertEqual(kwargs["params"]["Pageindex"], "0")
            self.assertEqual(kwargs["params"]["ut"], "7eea3edcaed734bea9cbfc24409ed989")
            self.assertEqual(kwargs["params"]["sort"], "fund:asc" if url.endswith("getTopicDTPool") else "fbt:asc")
            body = {"rc": 0, "data": {"tc": 1, "pool": [{"c": "000001", "n": "甲", "zdp": 10.0}]}}
            return HTTPResponse(status=200, url=url, body=json.dumps(body).encode("utf-8"), headers={})

        res_ok = make_src(ok_get).fetch("2026-12-07", force=True)
        self.assertEqual(res_ok.status, ResultStatus.OK)
        self.assertEqual(res_ok.data["pool_status"], {"limit_up": "ok", "broken": "ok", "limit_down": "ok"})

        # 2. 合法空池（rc=0, data=None 或 pool=[]）→ EMPTY 而非 UNAVAILABLE
        def empty_get(url, kwargs):
            if "ZTPool" in url:
                body = {"rc": 0, "data": None}
            else:
                body = {"rc": 0, "data": {"tc": 0, "pool": []}}
            return HTTPResponse(status=200, url=url, body=json.dumps(body).encode("utf-8"), headers={})

        res_empty = make_src(empty_get).fetch("2026-12-07", force=True)
        self.assertEqual(res_empty.status, ResultStatus.EMPTY)
        self.assertEqual(res_empty.data["pool_status"], {"limit_up": "ok", "broken": "ok", "limit_down": "ok"})
        self.assertTrue(all(res_empty.data["pool_meta"][k]["empty_pool"] for k in ("limit_up", "broken", "limit_down")))

        # 3. 截断（tc=51 但只回 2 条）→ PARTIAL + truncated 标记
        def trunc_get(url, kwargs):
            if "ZTPool" in url:
                body = {"rc": 0, "data": {"tc": 51, "pool": [{"c": "000001", "n": "甲", "zdp": 10.0}, {"c": "000002", "n": "乙", "zdp": 10.0}]}}
            else:
                body = {"rc": 0, "data": {"tc": 0, "pool": []}}
            return HTTPResponse(status=200, url=url, body=json.dumps(body).encode("utf-8"), headers={})

        res_trunc = make_src(trunc_get).fetch("2026-12-07", force=True)
        self.assertEqual(res_trunc.status, ResultStatus.PARTIAL)
        self.assertEqual(res_trunc.data["pool_status"]["limit_up"], "truncated")
        self.assertTrue(any("limit_up:truncated:2/51" in w for w in res_trunc.warnings))

        # 4. 业务失败（rc=205 与 rc=None）→ UNAVAILABLE（不误当合法空池）
        for bad_rc in (205, None):
            def fail_get(url, kwargs, _rc=bad_rc):
                body = {"rc": _rc, "data": None}
                return HTTPResponse(status=200, url=url, body=json.dumps(body).encode("utf-8"), headers={})

            res_fail = make_src(fail_get).fetch("2026-12-07", force=True)
            self.assertEqual(res_fail.status, ResultStatus.UNAVAILABLE)
            self.assertTrue(any(f"rc={bad_rc}" in w for w in res_fail.warnings))

    def test_optional_fflow_daily_and_themes_explicit_degradation(self):
        """验收口径 3b：日频资金与概念列表失败时明确降级；日频端点断连后短时共享降级不重复发请求。"""
        scr._LOW_OPEN_DAILY_FLOW_DEGRADED_UNTIL = 0.0
        scr._LOW_OPEN_DAILY_FLOW_CACHE.clear()
        calls = {"n": 0}

        def disconnect_fetch(*args, **kwargs):
            calls["n"] += 1
            raise ConnectionError("RemoteDisconnected")

        with patch.object(scr, "fetch_json", side_effect=disconnect_fetch), \
             patch.object(scr, "_pace_flow_minute_request", return_value=None):
            res_daily1 = scr.fetch_daily_main_flow_history("000001", "2026-12-08", allow_request=True)
            res_daily2 = scr.fetch_daily_main_flow_history("000002", "2026-12-08", allow_request=True)
        self.assertEqual(res_daily1["status"], "unavailable")
        self.assertEqual(res_daily2["status"], "unavailable")
        self.assertEqual(calls["n"], 1, "日频端点断连后应进入短时共享降级，后续候选不再重复请求")
        scr._LOW_OPEN_DAILY_FLOW_DEGRADED_UNTIL = 0.0

        class Fake404Client:
            request_count = 1

            def get(self, url, **kwargs):
                raise HTTPClientError("HTTP 404 Not Found", code="http_404", status=404)

        ctx_src = ContextSource(
            client=Fake404Client(),
            cache=JsonCache(f"test_ctx_{time.time_ns()}", path=Path(tempfile.mkdtemp()) / "c.json"),
        )
        res_theme = ctx_src.fetch("000001", topic="themes", force=True)
        self.assertEqual(res_theme.status, ResultStatus.UNAVAILABLE)
        self.assertTrue(any("行业共振" in w for w in res_theme.warnings))

    def test_check_all_distinguishes_critical_fail_and_optional_degraded(self):
        """验收口径 3c：--check-all 能区分核心端点失败(CRITICAL_FAIL)与可选端点降级(OPTIONAL_DEGRADED)，且拒绝空壳响应。"""
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)

        class FakeResp:
            def __init__(self, status=200, payload=None, headers=None):
                self.status_code = status
                self._payload = payload
                self.headers = headers or {}

            def json(self):
                return self._payload

        def make_session(fail_critical: bool, fail_optional: bool, empty_shell: bool = False, missing_f13: bool = False):
            class FakeSess:
                def get(self, url, **kwargs):
                    if "clist/get" in url:
                        if fail_critical:
                            return FakeResp(503, {})
                        if empty_shell:
                            return FakeResp(200, {"rc": 0, "data": {}})
                        row = {"f12": "000001"} if missing_f13 else {"f12": "000001", "f13": 0}
                        return FakeResp(200, {"rc": 0, "data": {"total": 1, "diff": [row]}})
                    if "ulist.np/get" in url:
                        if empty_shell:
                            return FakeResp(200, {"rc": 0, "data": {}})
                        row = {"f12": "000001"} if missing_f13 else {"f12": "000001", "f13": 0}
                        return FakeResp(200, {"rc": 0, "data": {"diff": [row]}})
                    if "fflow/kline/get" in url:
                        if empty_shell:
                            return FakeResp(200, {"rc": 0, "data": {}})
                        return FakeResp(200, {"rc": 0, "data": {"klines": []}})
                    if "trends2/get" in url:
                        if empty_shell:
                            return FakeResp(200, {"rc": 0, "data": {}})
                        return FakeResp(200, {"rc": 0, "data": {"trends": []}})
                    if "slist/get" in url and fail_optional:
                        return FakeResp(404, {})
                    if "ann" in url:
                        return FakeResp(200, {"data": {"list": []}})
                    if "push2ex" in url:
                        return FakeResp(200, {"rc": 0, "data": {"tc": 0, "pool": []}})
                    return FakeResp(200, {"rc": 0, "data": {"total": 1}})
            return FakeSess()

        # 仅可选端点降级 → OPTIONAL_DEGRADED
        with patch.object(np, "_session_for", return_value=make_session(fail_critical=False, fail_optional=True)):
            rep_opt = np.check_all_endpoints(date_compact="20261208")
        self.assertEqual(rep_opt["overall"], "OPTIONAL_DEGRADED")
        self.assertEqual(rep_opt["critical_failed"], [])
        self.assertIn("theme_slist", rep_opt["optional_degraded"])

        # 核心端点失败 → CRITICAL_FAIL
        with patch.object(np, "_session_for", return_value=make_session(fail_critical=True, fail_optional=False)):
            rep_crit = np.check_all_endpoints(date_compact="20261208")
        self.assertEqual(rep_crit["overall"], "CRITICAL_FAIL")
        self.assertIn("clist", rep_crit["critical_failed"])

        # 空壳响应 {"rc":0,"data":{}} → 核心探针全部拦截失败
        with patch.object(np, "_session_for", return_value=make_session(fail_critical=False, fail_optional=False, empty_shell=True)):
            rep_shell = np.check_all_endpoints(date_compact="20261208")
        self.assertEqual(rep_shell["overall"], "CRITICAL_FAIL")
        for core_ep in ("clist", "clist_startup", "ulist", "fflow_kline", "trends2"):
            self.assertIn(core_ep, rep_shell["critical_failed"])

        # 缺 f13 的 clist/ulist 探针响应同样拦截失败
        with patch.object(np, "_session_for", return_value=make_session(fail_critical=False, fail_optional=False, missing_f13=True)):
            rep_nof13 = np.check_all_endpoints(date_compact="20261208")
        self.assertEqual(rep_nof13["overall"], "CRITICAL_FAIL")
        for core_ep in ("clist", "clist_startup", "ulist"):
            self.assertIn(core_ep, rep_nof13["critical_failed"])

    def test_low_open_wash_deadline_bounds_dual_route_timeout(self):
        """P1.5 验收：低开洗盘将同一 deadline 透传到自动路径与双路径请求，单股双路径超时不突破阶段上限。"""
        scr._LOW_OPEN_DAILY_FLOW_DEGRADED_UNTIL = 0.0
        scr._LOW_OPEN_DAILY_FLOW_CACHE.clear()
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)
        seen_timeouts = []

        class SlowTimeoutSession:
            proxies = {}

            def get(self, url, params=None, headers=None, timeout=6, verify=True):
                seen_timeouts.append(float(timeout))
                # 按传入的剩余 timeout 休眠后抛超时，模拟直连/代理双路径均耗尽超时
                time.sleep(min(float(timeout), 0.25))
                raise TimeoutError(f"timed out after {timeout:.2f}s")

            def close(self):
                pass

        fake_requests = type("FakeReqMod", (), {"Session": SlowTimeoutSession})()
        cand = scr.Enriched(
            code="000001", name="甲", price=10.2, change=2.0, turnover=5.0, amount=3e8,
            volume_ratio=1.5, high=10.3, low=9.7, open=9.7, prev_close=10.0,
            total_mv=1e10, float_mv=8e9, industry="银行", timestamp=1796608800,
            volume=100000, kdate="2026-12-08", k_source="mock", adj_close=10.2,
            ma5=9.9, ma10=9.8, ma20=9.7, prev_ma5=9.85, prev_ma10=9.75, prev_ma20=9.65,
            five_ret=0.05, dist60=0.02, ma20_dist=0.05, high_pull=0.5, cur_to_high=0.5,
            vol_vs_avg5=1.3, vwap=10.0, vwap_state="均价线上方", prior_high=10.5, prior_low=9.5,
            main_net=2e7, main_pct=6.0, super_net=1.5e7, super_pct=4.5, big_net=5e6, big_pct=1.5,
            mid_net=0.0, mid_pct=0.0, small_net=0.0, small_pct=0.0,
            price_above_vwap=True,
        )

        t0 = time.monotonic()
        with patch.object(scr, "requests", fake_requests), \
             patch.object(scr, "NETWORK_MODE", "auto"), \
             patch.object(scr, "_pace_flow_minute_request", return_value=None), \
             patch.object(np, "ordered_sessions", return_value=[("直连", SlowTimeoutSession()), ("代理127.0.0.1:7890", SlowTimeoutSession())]):
            rows = scr.low_open_wash_rows([cand], expected_date="2026-12-08", max_seconds=0.35)
        elapsed = time.monotonic() - t0

        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["wash_qualified"])
        self.assertEqual(rows[0]["persistent_flow_status"], "20日历史数据不可用，未通过")
        self.assertTrue(seen_timeouts)
        self.assertTrue(all(t <= 0.36 for t in seen_timeouts), f"单次请求 timeout 超过阶段剩余上限: {seen_timeouts}")
        self.assertLess(elapsed, 0.8, f"双路径超时突破了阶段上限: {elapsed:.2f}s")
        scr._LOW_OPEN_DAILY_FLOW_DEGRADED_UNTIL = 0.0

    def test_cold_cache_probe_threads_stop_after_deadline(self):
        """P1.5 签收：冷缓存 + 慢响应场景，调用方到点返回后，后台探针线程不得再发出新请求。"""
        np.invalidate(force=True)
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)
        call_times = []
        call_lock = threading.Lock()

        class SlowProbeSess:
            def get(self, url, params=None, headers=None, timeout=3.0, verify=True):
                with call_lock:
                    call_times.append(time.monotonic())
                # 模拟首请求慢于剩余 deadline
                time.sleep(max(0.05, min(float(timeout), 0.15)))
                raise TimeoutError("slow probe")

        fake_requests = type("FakeReqMod", (), {"Session": SlowProbeSess})()
        deadline = time.monotonic() + 0.12
        with patch.object(np, "requests", fake_requests), \
             patch.object(np, "candidate_paths", return_value=[("直连", None)]), \
             patch.object(np, "_session_for", return_value=SlowProbeSess()):
            paths = np.best_paths(deadline=deadline, reason="cold_deadline_test")
        # 等待足够时间，确认后台探针线程不会在 deadline 后继续发第 2/3 个端点请求
        time.sleep(0.25)

        self.assertEqual(paths, [])
        with call_lock:
            after_deadline = [t for t in call_times if t > deadline + 0.02]
        self.assertEqual(len(after_deadline), 0, f"到点后后台探针仍发出了新请求: {after_deadline}")
        self.assertEqual(len(call_times), 1, f"冷缓存超时后应只发出 1 次首端点请求，实际 {len(call_times)} 次")

    def test_check_all_stops_immediately_on_429_retry_after(self):
        """P1.5 验收：--check-all 首个请求收到 429 + Retry-After 后立即停止追加，其余标 SKIPPED_COOLDOWN。"""
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)
        http_calls = {"n": 0}

        class RateLimitSess:
            def get(self, url, **kwargs):
                http_calls["n"] += 1
                resp = type("R", (), {"status_code": 429, "headers": {"Retry-After": "30"}})()
                return resp

        with patch.object(np, "_session_for", return_value=RateLimitSess()):
            rep = np.check_all_endpoints(date_compact="20261208")

        self.assertEqual(http_calls["n"], 1, "--check-all 收到 429 后不得继续发请求")
        self.assertEqual(rep["overall"], "CRITICAL_FAIL")
        self.assertGreaterEqual(len(rep["skipped_cooldown"]), 10)
        statuses = {item["name"]: item["status"] for item in rep["endpoints"]}
        self.assertEqual(statuses["clist"], "RATE_LIMITED")
        self.assertEqual(statuses["ulist"], "SKIPPED_COOLDOWN")
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)

    def test_concurrent_cache_miss_coalesces_probes_and_optional_failure_does_not_invalidate(self):
        """P1.5 验收：并发缓存未命中合并为单次探测；可选端点持续断连不清空测速缓存。"""
        np.invalidate(force=True)
        probe_calls = {"n": 0}
        barrier = threading.Barrier(2)

        def slow_probe(*, deadline=None):
            probe_calls["n"] += 1
            time.sleep(0.08)
            return [{"label": "直连", "proxy": None, "latency_ms": 100.0, "score": 100.0, "degraded": [], "endpoints": {}}]

        results = []

        def worker():
            barrier.wait(timeout=3.0)
            results.append(np.best_paths(reason="concurrent_test"))

        with patch.object(np, "probe_paths", side_effect=slow_probe):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        self.assertEqual(probe_calls["n"], 1, "并发缓存未命中必须合并成 1 次探测")
        self.assertEqual(len(results), 2)

        # 可选端点 fflow/daykline 持续断连不得清空全局测速缓存
        class AlwaysFailSess:
            proxies = {}

            def get(self, *args, **kwargs):
                raise ConnectionError("RemoteDisconnected")

            def close(self):
                pass

        fake_requests = type("FakeReqMod", (), {"Session": AlwaysFailSess})()
        with patch.object(scr, "requests", fake_requests), \
             patch.object(scr, "NETWORK_MODE", "direct"), \
             patch.object(scr, "REQUESTS_DIRECT_SESSION", AlwaysFailSess()), \
             patch.object(np, "invalidate", wraps=np.invalidate) as spy_inv:
            for _ in range(5):
                with self.assertRaises(scr.NetworkUnavailable):
                    scr.fetch_json("https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get", {"secid": "0.000001"})
            self.assertEqual(spy_inv.call_count, 0, "可选端点失败不得清空全局测速缓存")

    def test_fallback_source_failures_do_not_invalidate_path_cache(self):
        """日 K 兜底链（腾讯 / 东财 push2his / 新浪）失败不得清空东财路径测速缓存；核心 clist 失败仍清。"""
        class AlwaysFailSess:
            proxies = {}

            def get(self, *args, **kwargs):
                raise ConnectionError("RemoteDisconnected")

            def close(self):
                pass

        def seed_cache():
            np.invalidate(force=True)
            np._cached_paths = [{"label": "直连", "proxy": None, "latency_ms": 100.0,
                                 "score": 100.0, "degraded": [], "endpoints": {}}]
            np._cached_ok = True
            np._cached_at = time.time()
            np._last_invalidate_at = 0.0

        fake_requests = type("FakeReqMod", (), {"Session": AlwaysFailSess})()
        fallback_urls = [
            scr.TENCENT_KLINE_URLS[0],
            scr.EM_KLINE_URLS[0],
            scr.SINA_KLINE_URL,
        ]
        with patch.object(scr, "requests", fake_requests), \
             patch.object(scr, "NETWORK_MODE", "direct"), \
             patch.object(scr, "REQUESTS_DIRECT_SESSION", AlwaysFailSess()):
            for url in fallback_urls:
                seed_cache()
                with self.assertRaises(scr.NetworkUnavailable):
                    scr.fetch_json(url, {}, retries=0)
                self.assertIsNotNone(np._cached_paths, f"兜底源失败不得清空测速缓存: {url}")
            seed_cache()
            with self.assertRaises(scr.NetworkUnavailable):
                scr.fetch_json(scr.CLIST_URLS[0], {}, retries=0)
            self.assertIsNone(np._cached_paths, "核心东财 clist 全部路径失败仍应清缓存以便重选路径")




class TestBudgetCategorySplitFromOther(unittest.TestCase):
    """handoff 第一步：把 former other 拆到可定位类别/端点，并暴露耗时与错误分桶。"""

    def setUp(self):
        reg.GLOBAL_EM_BUDGET.reset(clear_cooldown=True)

    def test_infer_budget_category_and_endpoint_from_url_params(self):
        cases = [
            (
                "https://push2.eastmoney.com/webguest/api/qt/clist/get",
                {"fs": "m:90+t:2", "pn": 1},
                None,
                "sector_board",
                "clist",
            ),
            (
                "https://push2.eastmoney.com/webguest/api/qt/ulist.np/get",
                {"secids": "1.000001"},
                None,
                "indices",
                "ulist",
            ),
            (
                "https://np-anotice-stock.eastmoney.com/api/security/ann",
                {"stock_list": "000001"},
                None,
                "announcement",
                "anotice",
            ),
            (
                "https://push2.eastmoney.com/webguest/api/qt/stock/fflow/kline/get",
                {"secid": "1.600000"},
                None,
                "fflow_minute",
                "fflow_kline",
            ),
            (
                "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                {"secid": "1.600000"},
                None,
                "kline",
                "kline",
            ),
            (
                "https://push2.eastmoney.com/webguest/api/qt/clist/get",
                {"pn": 2, "fs": "m:0+t:6"},
                "market_page",
                "market_page",
                "clist",
            ),
        ]
        for url, params, explicit, exp_cat, exp_ep in cases:
            cat, ep = reg.infer_budget_category(url, params, explicit=explicit)
            self.assertEqual((cat, ep), (exp_cat, exp_ep), msg=url)

    def test_fetch_json_splits_former_other_into_categories_and_endpoints(self):
        """无显式 scope 时，公告/板块/资金分钟/日K 不得再计入 other。"""

        class FakeResp:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {"rc": 0, "data": {"total": 1, "diff": [], "klines": []}}

        class FakeSession:
            proxies = {}

            def get(self, *args, **kwargs):
                time.sleep(0.001)
                return FakeResp()

            def close(self):
                pass

        urls = [
            ("https://np-anotice-stock.eastmoney.com/api/security/ann", {"stock_list": "000001"}, "announcement", "anotice"),
            ("https://push2.eastmoney.com/webguest/api/qt/clist/get", {"fs": "m:90+t:2", "pn": 1, "pz": 100}, "sector_board", "clist"),
            ("https://push2.eastmoney.com/webguest/api/qt/stock/fflow/kline/get", {"secid": "1.600000"}, "fflow_minute", "fflow_kline"),
            ("https://push2his.eastmoney.com/api/qt/stock/kline/get", {"secid": "1.600000", "klt": 101}, "kline", "kline"),
            ("https://push2.eastmoney.com/webguest/api/qt/ulist.np/get", {"secids": "1.000001"}, "indices", "ulist"),
        ]
        fake_requests = type("FakeReqMod", (), {"Session": FakeSession})()
        with patch.object(scr, "requests", fake_requests), \
             patch.object(scr, "NETWORK_MODE", "direct"), \
             patch.object(scr, "REQUESTS_DIRECT_SESSION", FakeSession()), \
             patch.object(scr, "_get_thread_session", return_value=FakeSession()):
            for url, params, _, _ in urls:
                scr.fetch_json(url, params)

        snap = reg.GLOBAL_EM_BUDGET.snapshot()
        self.assertNotIn("other", snap["by_category"])
        for _, _, cat, ep in urls:
            self.assertEqual(snap["by_category"].get(cat), 1, msg=cat)
            self.assertEqual(snap["by_endpoint"].get(ep), 1, msg=ep)
            self.assertGreaterEqual(snap["latency_ms"]["by_category"].get(cat, {}).get("count", 0), 1)
            self.assertGreaterEqual(snap["latency_ms"]["by_endpoint"].get(ep, {}).get("count", 0), 1)
        self.assertEqual(snap["issued_total"], len(urls))

    def test_fetch_json_records_errors_by_category_and_endpoint(self):
        class BoomSession:
            proxies = {}

            def get(self, *args, **kwargs):
                raise ConnectionError("RemoteDisconnected: peer closed")

            def close(self):
                pass

        fake_requests = type("FakeReqMod", (), {"Session": BoomSession})()
        with patch.object(scr, "requests", fake_requests), \
             patch.object(scr, "NETWORK_MODE", "direct"), \
             patch.object(scr, "REQUESTS_DIRECT_SESSION", BoomSession()), \
             patch.object(scr, "_get_thread_session", return_value=BoomSession()), \
             patch.object(np, "invalidate"):
            with self.assertRaises(scr.NetworkUnavailable):
                with scr._BudgetCategoryScope("announcement"):
                    scr.fetch_json(
                        "https://np-anotice-stock.eastmoney.com/api/security/ann",
                        {"stock_list": "000001"},
                    )

        snap = reg.GLOBAL_EM_BUDGET.snapshot()
        self.assertEqual(snap["by_category"].get("announcement"), 1)
        self.assertEqual(snap["by_endpoint"].get("anotice"), 1)
        self.assertEqual(snap["errors"].get("disconnect"), 1)
        self.assertEqual(snap["errors_by_category"]["announcement"].get("disconnect"), 1)
        self.assertEqual(snap["errors_by_endpoint"]["anotice"].get("disconnect"), 1)

    def test_existing_market_and_probe_categories_still_counted(self):
        """保留 market_startup / market_page / probe；proxy_retry 仍单独记账。"""

        class FakeResp:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {"rc": 0, "data": {"total": 1, "diff": []}}

        class FailThenPassSession:
            def __init__(self, fail=False):
                self.fail = fail
                self.proxies = {}

            def get(self, *args, **kwargs):
                if self.fail:
                    raise ConnectionError("RemoteDisconnected")
                return FakeResp()

            def close(self):
                pass

        with patch.object(np, "_session_for", return_value=FailThenPassSession(fail=False)):
            np._probe_requests(None)
        snap_probe = reg.GLOBAL_EM_BUDGET.snapshot()
        self.assertEqual(snap_probe["by_category"].get("probe"), len(np.PROBE_ENDPOINTS))
        for name, _, _ in np.PROBE_ENDPOINTS:
            self.assertGreaterEqual(snap_probe["by_endpoint"].get(str(name), 0), 1)

        s_direct = FailThenPassSession(fail=True)
        s_proxy = FailThenPassSession(fail=False)
        fake_requests = type("FakeReqMod", (), {"Session": FailThenPassSession})()
        with patch.object(scr, "requests", fake_requests), \
             patch.object(scr, "NETWORK_MODE", "auto"), \
             patch.object(np, "ordered_sessions", return_value=[("直连", s_direct), ("代理127.0.0.1:7890", s_proxy)]):
            scr.fetch_json(
                "https://push2.eastmoney.com/webguest/api/qt/clist/get",
                {"pn": 1},
                budget_category="market_startup",
            )
        snap = reg.GLOBAL_EM_BUDGET.snapshot()
        self.assertEqual(snap["by_category"].get("market_startup"), 1)
        self.assertEqual(snap["by_category"].get("proxy_retry"), 1)
        self.assertEqual(snap["by_endpoint"].get("clist"), 2)
        self.assertEqual(snap["errors_by_category"].get("market_startup", {}).get("disconnect"), 1)


if __name__ == "__main__":
    unittest.main()
