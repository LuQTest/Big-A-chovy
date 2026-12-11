#!/usr/bin/env python3
"""eastmoney_registry.py — 东财端点请求契约注册表 + 统一请求预算与错误分类器。

职责边界：
1. 从 eastmoney_endpoints.json 加载端点请求契约（域名池、路径、固定参数、必要头、
   探针参数、核心/可选标记）。字段语义、单位转换、业务解析仍留在各自 Python 模块。
2. 维护全局线程安全的东财请求预算（EastmoneyRequestBudget）：
   - 统一计入整轮实际发出的东财请求（首页、补页、补页重试、切换代理重试、探针、资金流、指数板块等）。
   - 按细分类（by_category）与端点名（by_endpoint）记账，避免大量请求堆在 other。
   - 可选记录耗时汇总与按类别/端点的错误分桶，便于 90 秒慢轨下测真实负载。
   - 收到 HTTP 429 时解析 Retry-After（支持秒数或 HTTP-date），进入跨 worker 全局冷却期，
     冷却期内所有 worker 立即停止追加新请求。
   - 按错误类别统计：disconnect / timeout / http_403 / http_429 / http_other / json_parse / em_rc。
"""

from __future__ import annotations

from datetime import timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_PLACEHOLDER_VALUES = {"", "-", "--", "none", "null", "nan"}
_CODE_RE = re.compile(r"^[0-9A-Za-z]{4,12}$")
_KLINE_TRANSPORT_FAILURE_LIMIT = 6


def validate_security_identity(row: Any) -> Optional[Tuple[str, str]]:
    """Shared validator for Eastmoney (f13, f12) security identity.

    Rejects missing values, placeholders ('-', '--', 'null'), non-numeric market IDs,
    and malformed security codes. Used by both market pagination and core endpoint probes.
    """
    if not isinstance(row, dict):
        return None
    raw_code = row.get("f12")
    raw_mkt = row.get("f13")
    if raw_code is None or raw_mkt is None or isinstance(raw_mkt, bool):
        return None
    code = str(raw_code).strip()
    mkt = str(raw_mkt).strip()
    if code.lower() in _PLACEHOLDER_VALUES or mkt.lower() in _PLACEHOLDER_VALUES:
        return None
    if not _CODE_RE.fullmatch(code):
        return None
    if not mkt.isdigit():
        return None
    return (mkt, code)


REGISTRY_PATH = Path(__file__).resolve().parent / "eastmoney_endpoints.json"

_REGISTRY_LOCK = threading.Lock()
_REGISTRY_CACHE: Optional[Dict[str, Any]] = None


def load_registry(*, reload: bool = False) -> Dict[str, Any]:
    global _REGISTRY_CACHE
    with _REGISTRY_LOCK:
        if _REGISTRY_CACHE is None or reload:
            _REGISTRY_CACHE = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        return _REGISTRY_CACHE


def default_ut() -> str:
    return str(load_registry().get("default_ut") or "7eea3edcaed734bea9cbfc24409ed989")


def default_headers() -> Dict[str, str]:
    raw = load_registry().get("default_headers") or {}
    return {str(k): str(v) for k, v in raw.items()}


def get_endpoint(name: str) -> Dict[str, Any]:
    endpoints = load_registry().get("endpoints") or {}
    if name not in endpoints:
        raise KeyError(f"未注册的东财端点: {name}")
    return dict(endpoints[name])


def list_endpoints() -> Dict[str, Dict[str, Any]]:
    endpoints = load_registry().get("endpoints") or {}
    return {str(k): dict(v) for k, v in endpoints.items()}


def endpoint_urls(name: str) -> List[str]:
    ep = get_endpoint(name)
    path = str(ep.get("path") or "")
    hosts = ep.get("hosts") or []
    return [f"{str(host).rstrip('/')}{path}" for host in hosts]


def endpoint_headers(name: str) -> Dict[str, str]:
    ep = get_endpoint(name)
    headers = default_headers()
    for k, v in (ep.get("headers") or {}).items():
        headers[str(k)] = str(v)
    return headers


def endpoint_params(name: str, extra: Optional[Dict[str, Any]] = None, *, include_probe: bool = False) -> Dict[str, Any]:
    ep = get_endpoint(name)
    params: Dict[str, Any] = {}
    if ep.get("use_default_ut"):
        params["ut"] = str(ep.get("ut") or default_ut())
    elif "ut" in ep and ep["ut"]:
        params["ut"] = str(ep["ut"])
    for k, v in (ep.get("fixed_params") or {}).items():
        params[str(k)] = v
    if include_probe:
        for k, v in (ep.get("probe_params") or {}).items():
            params[str(k)] = v
    if extra:
        params.update(extra)
    return params



# 未在注册表单独命名、但筛选链路会打到的东财路径。
_EXTRA_PATH_ENDPOINTS = {
    "/api/qt/stock/kline/get": "kline",
}

# 端点 → 默认预算类别；显式 budget_category / _BudgetCategoryScope 优先。
_ENDPOINT_DEFAULT_CATEGORY = {
    "clist_startup": "market_startup",
    "ulist": "indices",
    "fflow_kline": "fflow_minute",
    "fflow_daykline": "fflow_daily",
    "anotice": "announcement",
    "trends2": "trends2",
    "sentiment_limit_up": "sentiment",
    "sentiment_broken": "sentiment",
    "sentiment_limit_down": "sentiment",
    "theme_slist": "theme_slist",
    "kline": "kline",
}


def infer_endpoint_name(url: str) -> str:
    """从 URL 路径反查注册表端点名；未命中时返回 unknown/<path>。"""
    raw = str(url or "").strip()
    if not raw:
        return "unknown"
    try:
        from urllib.parse import urlparse
        path = urlparse(raw).path or ""
    except Exception:
        path = raw
    path = path.rstrip("/") or "/"
    for name, spec in list_endpoints().items():
        ep_path = str((spec or {}).get("path") or "").rstrip("/")
        if ep_path and path == ep_path:
            return name
    extra = _EXTRA_PATH_ENDPOINTS.get(path)
    if extra:
        return extra
    # 保留末两段路径便于盘中定位未登记出口
    parts = [p for p in path.split("/") if p]
    tail = "/".join(parts[-2:]) if parts else path
    return f"unknown/{tail}" if tail else "unknown"


def infer_budget_category(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    explicit: Optional[str] = None,
) -> Tuple[str, str]:
    """返回 (category, endpoint_name)。

    优先级：非空显式类别（且不是占位 other）> 端点默认映射 > clist 的 fs 启发式 > other。
    """
    endpoint = infer_endpoint_name(url)
    if explicit and str(explicit).strip() and str(explicit).strip() != "other":
        return str(explicit).strip(), endpoint
    mapped = _ENDPOINT_DEFAULT_CATEGORY.get(endpoint)
    if mapped:
        return mapped, endpoint
    if endpoint in {"clist", "clist_startup"}:
        fs = str((params or {}).get("fs") or "")
        if "m:90" in fs:
            return "sector_board", endpoint
        # 无显式 scope 的普通 clist 仍标成 clist，避免再掉进 other
        return "clist", endpoint
    return "other", endpoint


def _bump_nested(counter: Dict[str, Dict[str, int]], outer: str, inner: str) -> None:
    key = outer or "other"
    bucket = counter.setdefault(key, {})
    bucket[inner] = bucket.get(inner, 0) + 1


def _latency_bucket() -> Dict[str, float]:
    return {"count": 0, "total_ms": 0.0, "max_ms": 0.0}


def _record_latency(store: Dict[str, Dict[str, float]], key: str, elapsed_ms: float) -> None:
    name = key or "other"
    bucket = store.get(name)
    if bucket is None:
        bucket = _latency_bucket()
        store[name] = bucket
    bucket["count"] += 1
    bucket["total_ms"] += elapsed_ms
    if elapsed_ms > bucket["max_ms"]:
        bucket["max_ms"] = elapsed_ms


def _latency_snapshot(store: Dict[str, Dict[str, float]]) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    for key, bucket in store.items():
        count = int(bucket.get("count") or 0)
        total = float(bucket.get("total_ms") or 0.0)
        out[key] = {
            "count": count,
            "total_ms": round(total, 2),
            "max_ms": round(float(bucket.get("max_ms") or 0.0), 2),
            "avg_ms": round(total / count, 2) if count else 0.0,
        }
    return out


def parse_retry_after(value: Optional[str], *, now: Optional[float] = None, default_seconds: float = 30.0) -> float:
    """Parse HTTP Retry-After header (RFC 6585 / RFC 9110): delta-seconds or HTTP-date."""
    if value is None:
        return max(1.0, float(default_seconds))
    text = str(value).strip()
    if not text:
        return max(1.0, float(default_seconds))
    try:
        secs = float(text)
        if secs > 0:
            return secs
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_ts = time.time() if now is None else now
        delta = dt.timestamp() - now_ts
        if delta > 0:
            return delta
    except Exception:
        pass
    return max(1.0, float(default_seconds))


class EastmoneyRateLimited(RuntimeError):
    """Raised when Eastmoney returned 429 Retry-After and cooldown is active."""

    def __init__(self, remaining_seconds: float, reason: str = ""):
        self.remaining_seconds = max(0.0, float(remaining_seconds))
        self.reason = reason or f"东财 429 限流冷却中（剩余 {self.remaining_seconds:.1f}s）"
        super().__init__(self.reason)


class EastmoneyBudgetExceeded(RuntimeError):
    """Raised when a screening round exceeds its configured Eastmoney request budget."""

    def __init__(self, issued: int, limit: int, category: str = "", *, reason: str = ""):
        self.issued = issued
        self.limit = limit
        self.category = category
        super().__init__(reason or f"东财单轮请求预算已耗尽（已发 {issued}/{limit}，类别={category or 'default'}）")


class EastmoneyRequestBudget:
    """Thread-safe round-level request budget, 429 Retry-After cooldown, and error classifier."""

    def __init__(self, default_cooldown_seconds: float = 30.0):
        self._lock = threading.Lock()
        self._default_cooldown = max(1.0, float(default_cooldown_seconds))
        self._max_requests: Optional[int] = None
        self._fast_track_reserve = 0
        self._issued_total: int = 0
        self._by_category: Dict[str, int] = {}
        self._by_endpoint: Dict[str, int] = {}
        self._errors: Dict[str, int] = {}
        self._errors_by_category: Dict[str, Dict[str, int]] = {}
        self._errors_by_endpoint: Dict[str, Dict[str, int]] = {}
        self._latency_by_category: Dict[str, Dict[str, float]] = {}
        self._latency_by_endpoint: Dict[str, Dict[str, float]] = {}
        self._rate_limit_until: float = 0.0
        self._rate_limit_reason: str = ""
        self._blocked_in_cooldown: int = 0

    def reset(
        self, *, max_requests: Optional[int] = None, clear_cooldown: bool = True,
        fast_track_reserve: int = 0,
    ) -> None:
        with self._lock:
            self._max_requests = max_requests
            self._fast_track_reserve = min(max(0, fast_track_reserve), max_requests or 0)
            self._issued_total = 0
            self._by_category = {}
            self._by_endpoint = {}
            self._errors = {}
            self._errors_by_category = {}
            self._errors_by_endpoint = {}
            self._latency_by_category = {}
            self._latency_by_endpoint = {}
            self._blocked_in_cooldown = 0
            if clear_cooldown:
                self._rate_limit_until = 0.0
                self._rate_limit_reason = ""

    def cooldown_remaining(self, *, now: Optional[float] = None) -> float:
        cur = time.monotonic() if now is None else now
        with self._lock:
            rem = self._rate_limit_until - cur
            return rem if rem > 0 else 0.0

    def acquire(
        self,
        category: str = "other",
        *,
        endpoint: str = "",
        now: Optional[float] = None,
    ) -> int:
        """Reserve one outgoing Eastmoney request slot.

        Raises EastmoneyRateLimited if global 429 Retry-After cooldown is active,
        or EastmoneyBudgetExceeded if max_requests is configured and reached.
        """
        cat = str(category or "other")
        ep = str(endpoint or "").strip() or "unknown"
        cur = time.monotonic() if now is None else now
        with self._lock:
            rem = self._rate_limit_until - cur
            if rem > 0:
                self._blocked_in_cooldown += 1
                raise EastmoneyRateLimited(rem, self._rate_limit_reason)
            if self._max_requests is not None and self._issued_total >= self._max_requests:
                raise EastmoneyBudgetExceeded(self._issued_total, self._max_requests, cat)
            if self._max_requests is not None and self._fast_track_reserve and cat != "fast_track":
                used_by_slow = self._issued_total - self._by_category.get("fast_track", 0)
                slow_limit = self._max_requests - self._fast_track_reserve
                if used_by_slow >= slow_limit:
                    raise EastmoneyBudgetExceeded(used_by_slow, slow_limit, cat)
            if ep == "kline" and self._max_requests is not None:
                errors = self._errors_by_endpoint.get("kline", {})
                failures = errors.get("disconnect", 0) + errors.get("timeout", 0)
                if failures >= _KLINE_TRANSPORT_FAILURE_LIMIT or errors.get("http_403", 0):
                    raise EastmoneyBudgetExceeded(
                        self._issued_total, self._max_requests, cat,
                        reason="东财日 K 本轮已暂停，改用其他日 K 来源",
                    )
            self._issued_total += 1
            self._by_category[cat] = self._by_category.get(cat, 0) + 1
            self._by_endpoint[ep] = self._by_endpoint.get(ep, 0) + 1
            return self._issued_total

    def record_429(
        self,
        retry_after: Optional[str] = None,
        *,
        source: str = "",
        now: Optional[float] = None,
    ) -> float:
        wait_s = parse_retry_after(retry_after, default_seconds=self._default_cooldown)
        cur = time.monotonic() if now is None else now
        with self._lock:
            self._errors["http_429"] = self._errors.get("http_429", 0) + 1
            until = cur + wait_s
            if until > self._rate_limit_until:
                self._rate_limit_until = until
                src = f"({source}) " if source else ""
                self._rate_limit_reason = f"东财 429 限流 {src}Retry-After={wait_s:.1f}s"
        return wait_s

    def record_error(
        self,
        kind: str,
        *,
        category: str = "",
        endpoint: str = "",
    ) -> None:
        label = str(kind or "http_other")
        with self._lock:
            self._errors[label] = self._errors.get(label, 0) + 1
            if category:
                _bump_nested(self._errors_by_category, str(category), label)
            if endpoint:
                _bump_nested(self._errors_by_endpoint, str(endpoint), label)

    def record_timing(
        self,
        elapsed_seconds: float,
        *,
        category: str = "",
        endpoint: str = "",
    ) -> None:
        try:
            elapsed_ms = max(0.0, float(elapsed_seconds) * 1000.0)
        except (TypeError, ValueError):
            return
        with self._lock:
            if category:
                _record_latency(self._latency_by_category, str(category), elapsed_ms)
            if endpoint:
                _record_latency(self._latency_by_endpoint, str(endpoint), elapsed_ms)

    def snapshot(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        cur = time.monotonic() if now is None else now
        with self._lock:
            rem = max(0.0, self._rate_limit_until - cur)
            return {
                "issued_total": self._issued_total,
                "max_requests": self._max_requests,
                "fast_track_reserved": self._fast_track_reserve,
                "by_category": dict(self._by_category),
                "by_endpoint": dict(self._by_endpoint),
                "errors": dict(self._errors),
                "errors_by_category": {k: dict(v) for k, v in self._errors_by_category.items()},
                "errors_by_endpoint": {k: dict(v) for k, v in self._errors_by_endpoint.items()},
                "latency_ms": {
                    "by_category": _latency_snapshot(self._latency_by_category),
                    "by_endpoint": _latency_snapshot(self._latency_by_endpoint),
                },
                "cooldown_active": rem > 0,
                "cooldown_remaining_seconds": round(rem, 2),
                "blocked_in_cooldown": self._blocked_in_cooldown,
            }


def classify_request_error(exc: Exception, *, status_code: Optional[int] = None) -> str:
    """Classify HTTP/transport errors into standardized diagnostic buckets."""
    if status_code == 429:
        return "http_429"
    if status_code == 403:
        return "http_403"
    if status_code is not None and status_code >= 400:
        return "http_other"
    text = f"{type(exc).__name__}: {exc}"
    if "429" in text:
        return "http_429"
    if "403" in text:
        return "http_403"
    if any(tok in text for tok in ("RemoteDisconnected", "ConnectionReset", "ConnectionAborted", "BrokenPipe", "Remote end closed")):
        return "disconnect"
    if any(tok in text for tok in ("Timeout", "timed out", "ReadTimeout", "ConnectTimeout")):
        return "timeout"
    if isinstance(exc, (json.JSONDecodeError, ValueError)) and "json" in text.lower():
        return "json_parse"
    return "http_other"


GLOBAL_EM_BUDGET = EastmoneyRequestBudget()
