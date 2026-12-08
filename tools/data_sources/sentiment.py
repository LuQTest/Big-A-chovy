"""Market-wide sentiment evidence, kept separate from screening permissions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import time
from typing import Any

from .cache import JsonCache, coalesced_fetch, result_cache_value, result_from_cache
from .contracts import Result, ResultStatus, result_empty, result_error, result_ok
from .http import HTTPClient, HTTPClientError
from .symbols import validate_ymd


SENTIMENT_SOURCE = "eastmoney_sentiment_pools"
SENTIMENT_BASE = "https://push2ex.eastmoney.com"
_REGISTRY_JSON = Path(__file__).resolve().parents[2] / "daily-stock-analysis" / "scripts" / "eastmoney_endpoints.json"
_DEFAULT_SENTIMENT_UT = "7eea3edcaed734bea9cbfc24409ed989"
_POOL_REGISTRY_KEYS = {
    "limit_up": "sentiment_limit_up",
    "broken": "sentiment_broken",
    "limit_down": "sentiment_limit_down",
}


def _load_sentiment_endpoint_contracts() -> tuple[dict[str, str], dict[str, dict[str, Any]], dict[str, dict[str, str]]]:
    urls = {
        "limit_up": f"{SENTIMENT_BASE}/getTopicZTPool",
        "broken": f"{SENTIMENT_BASE}/getTopicZBPool",
        "limit_down": f"{SENTIMENT_BASE}/getTopicDTPool",
    }
    params: dict[str, dict[str, Any]] = {
        k: {"ut": _DEFAULT_SENTIMENT_UT, "dpt": "wz.ztzt", "Pageindex": "0",
            "sort": "fund:asc" if k == "limit_down" else "fbt:asc"}
        for k in urls
    }
    headers: dict[str, dict[str, str]] = {k: {"Referer": "https://quote.eastmoney.com/"} for k in urls}
    try:
        if _REGISTRY_JSON.exists():
            reg = json.loads(_REGISTRY_JSON.read_text(encoding="utf-8"))
            default_ut = str(reg.get("default_ut") or _DEFAULT_SENTIMENT_UT)
            endpoints = reg.get("endpoints") or {}
            for kind, reg_key in _POOL_REGISTRY_KEYS.items():
                ep = endpoints.get(reg_key)
                if not isinstance(ep, Mapping):
                    continue
                hosts = ep.get("hosts") or []
                path = str(ep.get("path") or "")
                if hosts and path:
                    urls[kind] = f"{str(hosts[0]).rstrip('/')}{path}"
                ep_params: dict[str, Any] = {}
                if ep.get("use_default_ut"):
                    ep_params["ut"] = str(ep.get("ut") or default_ut)
                elif ep.get("ut"):
                    ep_params["ut"] = str(ep["ut"])
                for pk, pv in (ep.get("fixed_params") or {}).items():
                    ep_params[str(pk)] = pv
                if ep_params:
                    params[kind] = ep_params
                ep_headers = {str(hk): str(hv) for hk, hv in (ep.get("headers") or {}).items()}
                if ep_headers:
                    headers[kind] = ep_headers
    except Exception:
        pass
    return urls, params, headers


POOL_URLS, _POOL_FIXED_PARAMS, _POOL_HEADERS = _load_sentiment_endpoint_contracts()
BEIJING = timezone(timedelta(hours=8))


def _number(value: Any) -> float | None:
    if value in (None, "", "-", "--"):
        return None
    try:
        parsed = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _flag(value: Any) -> bool | None:
    if value in (True, 1, "1", "true", "True", "Y", "是"):
        return True
    if value in (False, 0, "0", "false", "False", "N", "否"):
        return False
    return None


def _limit_pct(code: str, name: str) -> float:
    if "ST" in name.upper() or "*ST" in name.upper():
        return 5.0
    if code.startswith(("300", "301", "688", "689")):
        return 20.0
    if code.startswith(("4", "8", "92")):
        return 30.0
    return 10.0


def normalize_pool_row(row: Mapping[str, Any], *, pool_kind: str, data_date: str | None = None) -> dict[str, Any]:
    code = str(row.get("code") or row.get("SECURITY_CODE") or row.get("f12") or row.get("c") or "").strip()
    name = str(row.get("name") or row.get("SECURITY_NAME_ABBR") or row.get("f14") or row.get("n") or "").strip()
    change = _number(row.get("change_pct") if "change_pct" in row else row.get("f3") if "f3" in row else row.get("zdp"))
    current = _number(row.get("price") if "price" in row else row.get("f2"))
    previous = _number(row.get("pre_close") if "pre_close" in row else row.get("f60"))
    high = _number(row.get("high") if "high" in row else row.get("f15"))
    low = _number(row.get("low") if "low" in row else row.get("f16"))
    limit = _number(row.get("limit_pct")) or _limit_pct(code, name)
    explicit_up = _flag(row.get("is_limit_up"))
    explicit_down = _flag(row.get("is_limit_down"))
    touched = _flag(row.get("touched_limit"))
    if touched is None and high is not None and previous and previous > 0:
        touched = high >= previous * (1.0 + limit / 100.0) - max(0.01, previous * 0.0005)
    if explicit_up is None:
        explicit_up = pool_kind == "limit_up" or change is not None and change >= limit - 0.05
    if explicit_down is None:
        explicit_down = pool_kind == "limit_down" or change is not None and change <= -limit + 0.05
    output = {
        "code": code,
        "name": name,
        "change_pct": change,
        "price": current,
        "pre_close": previous,
        "high": high,
        "low": low,
        "limit_pct": limit,
        "pool_kind": pool_kind,
        "is_limit_up": bool(explicit_up),
        "is_limit_down": bool(explicit_down),
        "touched_limit": bool(touched) if touched is not None else None,
        "yesterday_limit_up": _flag(row.get("yesterday_limit_up") if "yesterday_limit_up" in row else row.get("prev_limit_up")),
        "streak": _number(row.get("streak") if "streak" in row else row.get("lbc")),
        "data_date": data_date or row.get("data_date"),
        "raw": dict(row),
    }
    return output


def _pool_list_and_meta(payload: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], dict[str, Any]]:
    if not isinstance(payload, Mapping):
        raise ValueError("情绪接口响应不是对象")
    has_rc = "rc" in payload
    if has_rc:
        rc = payload.get("rc")
        if rc not in (0, "0"):
            raise ValueError(f"情绪接口业务错误(rc={rc})")
    data = payload.get("data")
    # Only explicit rc == 0 (or "0") with data is None represents a legitimate empty pool.
    if data is None and has_rc:
        return [], {"total_count": 0, "truncated": False, "empty_pool": True}
    if isinstance(data, list):
        rows = [item for item in data if isinstance(item, Mapping)]
        return rows, {"total_count": len(rows), "truncated": False, "empty_pool": len(rows) == 0}
    if isinstance(data, Mapping):
        tc_raw = data.get("tc")
        tc = int(tc_raw) if isinstance(tc_raw, int) else None
        for key in ("pool", "diff", "list", "rows"):
            value = data.get(key)
            if isinstance(value, list):
                rows = [item for item in value if isinstance(item, Mapping)]
                truncated = tc is not None and tc > len(rows)
                return rows, {
                    "total_count": tc if tc is not None else len(rows),
                    "truncated": truncated,
                    "empty_pool": len(rows) == 0 and not truncated,
                }
        # A valid response can explicitly contain an empty pool or tc=0.
        if any(key in data for key in ("pool", "diff", "list", "rows")) or tc == 0:
            return [], {"total_count": tc or 0, "truncated": False, "empty_pool": True}
    for key in ("pool", "diff", "list", "rows"):
        value = payload.get(key)
        if isinstance(value, list):
            rows = [item for item in value if isinstance(item, Mapping)]
            return rows, {"total_count": len(rows), "truncated": False, "empty_pool": len(rows) == 0}
    raise ValueError("情绪接口响应缺少涨跌停池字段")


def _pool_list(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    rows, _meta = _pool_list_and_meta(payload)
    return rows


def parse_sentiment_pool_payload_with_meta(
    payload: Mapping[str, Any], *, pool_kind: str, data_date: str | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if pool_kind not in {"limit_up", "broken", "limit_down"}:
        raise ValueError(f"未知情绪池类型: {pool_kind}")
    raw_rows, meta = _pool_list_and_meta(payload)
    return [normalize_pool_row(row, pool_kind=pool_kind, data_date=data_date) for row in raw_rows], meta


def parse_sentiment_pool_payload(payload: Mapping[str, Any], *, pool_kind: str, data_date: str | None = None) -> list[dict[str, Any]]:
    rows, _meta = parse_sentiment_pool_payload_with_meta(payload, pool_kind=pool_kind, data_date=data_date)
    return rows


def calculate_market_sentiment(rows: Sequence[Mapping[str, Any]], *, as_of: str | None = None, scope: str = "provided_rows", source: str = "calculated") -> dict[str, Any]:
    """Calculate transparent metrics from supplied rows without a score."""
    normalized = [normalize_pool_row(row, pool_kind=str(row.get("pool_kind") or "market"), data_date=row.get("data_date")) if "is_limit_up" not in row else dict(row) for row in rows if isinstance(row, Mapping)]
    valid = [row for row in normalized if isinstance(row.get("change_pct"), (int, float))]
    zt = sum(1 for row in normalized if row.get("is_limit_up"))
    dt = sum(1 for row in normalized if row.get("is_limit_down"))
    touched = sum(1 for row in normalized if row.get("touched_limit"))
    broken = sum(1 for row in normalized if row.get("pool_kind") == "broken" or row.get("touched_limit") and not row.get("is_limit_up"))
    denominator = zt + broken
    changes = [float(row["change_pct"]) for row in valid]
    streaks = [float(row["streak"]) for row in normalized if isinstance(row.get("streak"), (int, float))]
    yesterday = [row for row in normalized if row.get("yesterday_limit_up") is True]
    progressed = sum(1 for row in yesterday if row.get("is_limit_up"))
    today_change = [float(row["change_pct"]) for row in yesterday if isinstance(row.get("change_pct"), (int, float))]
    ladder: dict[str, int] = {}
    for streak in streaks:
        label = str(int(streak)) if float(streak).is_integer() else str(streak)
        ladder[label] = ladder.get(label, 0) + 1
    return {
        "scope": scope,
        "as_of": as_of,
        "source": source,
        "row_count": len(normalized),
        "valid_change_count": len(valid),
        "missing_change_count": len(normalized) - len(valid),
        "advancing_count": sum(1 for value in changes if value > 0),
        "declining_count": sum(1 for value in changes if value < 0),
        "flat_count": sum(1 for value in changes if value == 0),
        "limit_up_count": zt,
        "limit_down_count": dt,
        "touched_limit_count": touched,
        "broken_count": broken,
        "break_rate": round(broken / denominator * 100.0, 2) if denominator else None,
        "max_streak": max(streaks) if streaks else None,
        "ladder": ladder,
        "yesterday_limit_up_count": len(yesterday),
        "yesterday_limit_up_today_limit_up_count": progressed,
        "promotion_rate": round(progressed / len(yesterday) * 100.0, 2) if yesterday else None,
        "yesterday_limit_up_today_average_change_pct": round(sum(today_change) / len(today_change), 2) if today_change else None,
        "coverage": {
            "scope": scope,
            "denominator": len(normalized),
            "is_full_market": scope == "full_market",
            "note": "仅统计传入范围；接口失败或覆盖不足不等同于全市场空池",
        },
        "metric_definitions": {
            "break_rate": "炸板数 / (涨停数 + 炸板数)；分母为0时为null",
            "promotion_rate": "昨日涨停且今日仍涨停 / 有昨日涨停标记的样本；没有样本时为null",
            "limit_rule": "ST 5%，创业板/科创板20%，北交所30%，其余主板10%；优先使用源标记",
        },
    }


class EastmoneySentimentSource:
    """Low-frequency pool fetcher; failed pools are reported independently."""

    def __init__(self, client: HTTPClient | None = None, *, cache: JsonCache | None = None, cache_ttl: int = 90, request_timeout: float = 10.0):
        self.client = client or HTTPClient()
        self.cache = cache or JsonCache("eastmoney_sentiment")
        self.cache_ttl = max(30, int(cache_ttl))
        self.request_timeout = max(0.5, float(request_timeout))

    @coalesced_fetch("sentiment")
    def fetch(self, data_date: str | None = None, *, force: bool = False, page_size: int = 1000, deadline: float | None = None) -> Result:
        if data_date is None:
            data_date = datetime.now(BEIJING).date().isoformat()
        try:
            data_date = validate_ymd(data_date)
        except ValueError as exc:
            return result_error(ResultStatus.UNSUPPORTED, source=SENTIMENT_SOURCE, source_url=SENTIMENT_BASE, code="invalid_date", message=str(exc))
        key = self.cache.key({"date": data_date, "page_size": page_size})
        if not force:
            cached = self.cache.get(key, ttl=self.cache_ttl)
            restored = result_from_cache(cached.value, default_source=SENTIMENT_SOURCE, default_source_url=SENTIMENT_BASE) if cached else None
            if restored is not None:
                return restored
        pools: dict[str, list[dict[str, Any]]] = {}
        pool_meta: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        truncations: list[str] = []
        urls: dict[str, str] = {}
        for pool_kind, url in POOL_URLS.items():
            try:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                timeout = self.request_timeout
                if deadline is not None:
                    timeout = min(timeout, max(0.1, deadline - time.monotonic()))
                req_params = {
                    **_POOL_FIXED_PARAMS[pool_kind],
                    "pagesize": str(page_size),
                    "date": data_date.replace("-", ""),
                }
                req_headers = dict(_POOL_HEADERS.get(pool_kind, {"Referer": "https://quote.eastmoney.com/"}))
                response = self.client.get(url, params=req_params, headers=req_headers, timeout=timeout, retries=1)
                if deadline is not None and time.monotonic() >= deadline:
                    break
                parsed_rows, meta = parse_sentiment_pool_payload_with_meta(response.json(), pool_kind=pool_kind, data_date=data_date)
                pools[pool_kind] = parsed_rows
                pool_meta[pool_kind] = meta
                if meta.get("truncated"):
                    truncations.append(f"{pool_kind}:truncated:{len(parsed_rows)}/{meta.get('total_count')}")
                urls[pool_kind] = response.url
            except HTTPClientError as exc:
                errors.append(f"{pool_kind}:{exc.code}")
            except (TypeError, ValueError, KeyError) as exc:
                errors.append(f"{pool_kind}:malformed:{exc}")
        if deadline is not None and time.monotonic() >= deadline:
            return result_error(ResultStatus.UNAVAILABLE, source=SENTIMENT_SOURCE, source_url=SENTIMENT_BASE, code="background_budget_exceeded", message="情绪查询超过背景预算", warnings=errors or ["情绪查询已限时"], retryable=True, data_date=data_date)
        if not pools:
            failure = result_error(ResultStatus.UNAVAILABLE, source=SENTIMENT_SOURCE, source_url=SENTIMENT_BASE, code="all_pools_failed", message="涨停/炸板/跌停池均不可用", warnings=errors, retryable=True, data_date=data_date)
            self.cache.set(key, result_cache_value(failure), ttl=min(self.cache_ttl, 30), data_date=data_date)
            return failure
        combined = [row for rows in pools.values() for row in rows]
        # A stock can appear in more than one source list; retain pool_kind in
        # the evidence rows but calculate distinct counts by code where useful.
        metrics = calculate_market_sentiment(combined, as_of=datetime.now(BEIJING).isoformat(timespec="seconds"), scope="eastmoney_pools", source=SENTIMENT_SOURCE)
        pool_status: dict[str, str] = {}
        for kind in POOL_URLS:
            if kind not in pools:
                pool_status[kind] = "unavailable"
            elif pool_meta.get(kind, {}).get("truncated"):
                pool_status[kind] = "truncated"
            else:
                pool_status[kind] = "ok"
        all_warnings = errors + truncations
        data = {"pools": pools, "metrics": metrics, "pool_status": pool_status, "pool_meta": pool_meta}
        if errors or truncations:
            status = ResultStatus.PARTIAL
        elif not combined and all(pool_meta.get(k, {}).get("empty_pool") for k in POOL_URLS):
            status = ResultStatus.EMPTY
        else:
            status = ResultStatus.OK
        result = Result(status=status, data=data, source=SENTIMENT_SOURCE, source_url=SENTIMENT_BASE, data_date=data_date, as_of=metrics["as_of"], freshness="fresh", warnings=all_warnings, cache={"hit": False}, request_count=self.client.request_count)
        self.cache.set(key, result_cache_value(result), ttl=self.cache_ttl, data_date=data_date)
        return result
