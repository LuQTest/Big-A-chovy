"""K 线缓存 TTL 行为测试。

2026-09-26 修正的回归点：TTL 计时器原先用"整份缓存的保存时间"，而保存函数每轮筛选结束
都会被调用，于是计时器被不断重置、缓存整天不过期——注释承诺的 30 分钟刷新从未生效。
本文件锁定"按条目计时"的正确行为。
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import realtime_engine as engine

RESULT = ([{"date": "2026-09-24", "open": 1.0, "close": 2.0}], "tencent_qfq")


class KlineCacheTtlTests(unittest.TestCase):
    def setUp(self):
        engine._kline_cache = {}
        engine._kline_cache_date = engine._today()
        engine._kline_fetch_count = 0
        engine._kline_cache_hit_count = 0
        self._wait_patch = patch.object(engine._rate_limiter, "wait", lambda: None)
        self._wait_patch.start()
        self.addCleanup(self._wait_patch.stop)
        # 缓存是模块级状态：测试结束必须清空，否则会污染其他测试（如 K 线取数用例命中缓存）
        self.addCleanup(self._reset_cache)

    @staticmethod
    def _reset_cache():
        engine._kline_cache = {}
        engine._kline_cache_date = ""

    def _entry(self, age_seconds: float):
        return {"fetched_at": time.time() - age_seconds, "data": RESULT}

    # ---------- 命中与过期 ----------
    def test_fresh_entry_is_served_without_fetch(self):
        engine._kline_cache["600519"] = self._entry(60)
        with patch.object(engine, "_original_fetch_kline") as fetch:
            got = engine._cached_fetch_kline("600519")
        fetch.assert_not_called()
        self.assertEqual(got, RESULT)

    def test_entry_beyond_ttl_is_refetched(self):
        engine._kline_cache["600519"] = self._entry(engine.KLINE_CACHE_TTL + 10)
        with patch.object(engine, "_original_fetch_kline", return_value=RESULT) as fetch:
            got = engine._cached_fetch_kline("600519")
        fetch.assert_called_once()
        self.assertEqual(got, RESULT)

    def test_refetch_updates_entry_timestamp(self):
        engine._kline_cache["600519"] = self._entry(engine.KLINE_CACHE_TTL + 10)
        with patch.object(engine, "_original_fetch_kline", return_value=RESULT):
            engine._cached_fetch_kline("600519")
        self.assertTrue(engine._is_entry_fresh(engine._kline_cache["600519"]))

    def test_fresh_entry_is_served_without_fetch_even_without_dated_file(self):
        """回归：缓存文件不存在（或非当日）时，本进程写入的条目仍必须能命中。

        2026-09-27 修正：原先 `_is_entry_fresh` 还要求 `_kline_cache_date == today`，
        而该变量只在载入同日文件时才被设置 → 新进程里缓存永不命中，看板每轮重拉全部 K 线。
        """
        engine._kline_cache_date = ""      # 模拟"没有同日缓存文件"的进程状态
        with patch.object(engine, "_original_fetch_kline", return_value=RESULT) as fetch:
            first = engine._cached_fetch_kline("600519")
            second = engine._cached_fetch_kline("600519")
            third = engine._cached_fetch_kline("600519")
        self.assertEqual(first, RESULT)
        self.assertEqual(second, RESULT)
        self.assertEqual(third, RESULT)
        self.assertEqual(fetch.call_count, 1, "同一只在 TTL 内只应取数一次")
        self.assertEqual(engine._kline_cache_hit_count, 2)

    # ---------- 回归点：保存不得刷新 TTL ----------
    def test_saving_does_not_refresh_entry_ttl(self):
        engine._kline_cache["600519"] = self._entry(engine.KLINE_CACHE_TTL + 10)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".kline_cache.json"
            with patch.object(engine, "KLINE_CACHE_FILE", path):
                engine._save_kline_cache()
        self.assertFalse(engine._is_entry_fresh(engine._kline_cache["600519"]))

    def test_fresh_entries_count_reflects_ttl(self):
        engine._kline_cache["600519"] = self._entry(60)
        engine._kline_cache["000859"] = self._entry(engine.KLINE_CACHE_TTL + 10)
        self.assertEqual(engine._fresh_entry_count(), 1)

    # ---------- 文件读写 ----------
    def test_legacy_cache_file_loads_but_is_stale(self):
        """旧格式（整条即结果）按文件时间补 fetched_at，保存时间过久即视为过期。"""
        legacy = {
            "date": engine._today(),
            "timestamp": time.time() - engine.KLINE_CACHE_TTL - 10,
            "data": {"600519": RESULT},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".kline_cache.json"
            path.write_text(json.dumps(legacy), encoding="utf-8")
            with patch.object(engine, "KLINE_CACHE_FILE", path):
                engine._load_kline_cache()
                self.assertIn("600519", engine._kline_cache)
                self.assertFalse(engine._is_entry_fresh(engine._kline_cache["600519"]))
                with patch.object(engine, "_original_fetch_kline", return_value=RESULT) as fetch:
                    engine._cached_fetch_kline("600519")
                fetch.assert_called_once()

    def test_new_format_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".kline_cache.json"
            with patch.object(engine, "KLINE_CACHE_FILE", path):
                engine._kline_cache["600519"] = self._entry(30)
                engine._save_kline_cache()
                engine._kline_cache = {}
                engine._kline_cache_date = ""
                engine._load_kline_cache()
        self.assertTrue(engine._is_entry_fresh(engine._kline_cache.get("600519")))

    def test_cross_day_cache_file_is_discarded(self):
        stale = {"date": "2026-01-01", "timestamp": time.time(), "data": {"600519": RESULT}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".kline_cache.json"
            path.write_text(json.dumps(stale), encoding="utf-8")
            with patch.object(engine, "KLINE_CACHE_FILE", path):
                engine._load_kline_cache()
        self.assertEqual(engine._kline_cache, {})


class KlineCacheTtlJitterTests(unittest.TestCase):
    """2026-12-08：同批写入的日 K 条目在 30 分钟后同一轮集中过期（13:57 一轮 296 次未命中）。

    按 code 的确定性抖动把有效 TTL 压到 [1800-600, 1800]，同批条目应在约 10 分钟内错开过期；
    且任何条目都不得比原来的 30 分钟更晚过期（不放松新鲜度）。
    """

    def setUp(self):
        engine._kline_cache = {}
        engine._kline_cache_date = engine._today()
        engine._kline_fetch_count = 0
        engine._kline_cache_hit_count = 0
        self._wait_patch = patch.object(engine._rate_limiter, "wait", lambda: None)
        self._wait_patch.start()
        self.addCleanup(self._wait_patch.stop)
        self.addCleanup(self._reset_cache)

    @staticmethod
    def _reset_cache():
        engine._kline_cache = {}
        engine._kline_cache_date = ""

    @staticmethod
    def _codes(n=600):
        return [f"{600000 + i:06d}" for i in range(n)]

    def test_ttl_is_deterministic_and_within_window(self):
        lo = engine.KLINE_CACHE_TTL - engine.KLINE_CACHE_TTL_JITTER
        hi = engine.KLINE_CACHE_TTL
        for code in self._codes(200):
            ttl = engine._kline_ttl_for_code(code)
            self.assertEqual(ttl, engine._kline_ttl_for_code(code))
            self.assertGreaterEqual(ttl, lo)
            self.assertLessEqual(ttl, hi, "抖动只能缩短，不得越过 30 分钟上限")

    def test_ttl_stable_across_processes_with_different_hash_seeds(self):
        import os
        import subprocess
        script = (
            "import sys; sys.path.insert(0, %r); import realtime_engine as e;"
            "print(e._kline_ttl_for_code('600519'), e._kline_ttl_for_code('000859'))"
            % str(__import__("pathlib").Path(engine.__file__).resolve().parent)
        )
        outs = []
        for seed in ("1", "2"):
            env = dict(os.environ, PYTHONHASHSEED=seed)
            outs.append(subprocess.run(
                [sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True
            ).stdout.strip())
        self.assertEqual(outs[0], outs[1])

    def test_same_batch_does_not_expire_in_one_round(self):
        """同批 fetched_at 的 600 只：按 90 秒一轮推进，单轮新过期的比例必须远小于整批。"""
        base = 1_000_000.0
        codes = self._codes(600)
        for code in codes:
            engine._kline_cache[code] = {"fetched_at": base, "data": RESULT}
        ttls = {c: engine._kline_ttl_for_code(c) for c in codes}
        # 按 90 秒（慢轨周期）分轮统计每轮新过期数
        per_round = {}
        for c in codes:
            rnd = int(ttls[c] // 90)
            per_round[rnd] = per_round.get(rnd, 0) + 1
        self.assertGreaterEqual(len(per_round), 5, "应分布到多个 90 秒轮次")
        self.assertLess(max(per_round.values()), len(codes) * 0.30, "单轮过期不应超过整批三成")
        # 20 分钟时全部仍新鲜；30 分钟零 1 秒后全部过期
        with patch.object(engine.time, "time", return_value=base + 1199):
            self.assertTrue(all(engine._is_entry_fresh(engine._kline_cache[c], c) for c in codes))
        with patch.object(engine.time, "time", return_value=base + engine.KLINE_CACHE_TTL + 1):
            self.assertFalse(any(engine._is_entry_fresh(engine._kline_cache[c], c) for c in codes))

    def test_expired_entry_is_refetched_by_cached_fetch(self):
        code = "600519"
        ttl = engine._kline_ttl_for_code(code)
        engine._kline_cache[code] = {"fetched_at": time.time() - ttl - 5, "data": RESULT}
        with patch.object(engine, "_original_fetch_kline", return_value=RESULT) as fetch:
            engine._cached_fetch_kline(code)
        fetch.assert_called_once()
        self.assertEqual(engine._kline_fetch_count, 1)

    def test_entry_within_its_ttl_is_hit(self):
        code = "600519"
        ttl = engine._kline_ttl_for_code(code)
        engine._kline_cache[code] = {"fetched_at": time.time() - ttl + 30, "data": RESULT}
        with patch.object(engine, "_original_fetch_kline", return_value=RESULT) as fetch:
            got = engine._cached_fetch_kline(code)
        fetch.assert_not_called()
        self.assertEqual(got, RESULT)


if __name__ == "__main__":
    unittest.main()
