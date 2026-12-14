#!/usr/bin/env python3
"""A-share daily screening helper for daily-stock-analysis.

This script fetches current A-share snapshots and daily K lines, then emits
structured Markdown or JSON for Codex/Hermes analysis. It is intentionally a
query and classification tool, not an auto-trading tool.
"""
from __future__ import annotations

import argparse
import concurrent.futures as futures
import csv
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
try:
    import requests
    requests.packages.urllib3.disable_warnings()
    REQUESTS_SESSION = requests.Session()
    REQUESTS_SESSION.trust_env = True
    REQUESTS_DIRECT_SESSION = requests.Session()
    REQUESTS_DIRECT_SESSION.trust_env = False
except Exception:  # keep stdlib fallback for minimal Python envs
    requests = None
    REQUESTS_SESSION = None
    REQUESTS_DIRECT_SESSION = None
_ORIG_REQUESTS_SESSION = REQUESTS_SESSION
_ORIG_REQUESTS_DIRECT_SESSION = REQUESTS_DIRECT_SESSION
_THREAD_HTTP_SESSIONS = threading.local()
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

EASTMONEY_UT = "bd1d9ddb04089700cf9c27f6f7426281"
SCRIPT_DIR = Path(__file__).resolve().parent
# The screener is also run directly as a script.  Add the project root before
# importing the shared executable-parameter registry so both direct execution
# and test/module imports use the same configuration.
PROJECT_ROOT = SCRIPT_DIR.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from tools.rule_config import RULE_CONFIG, get_rule_config, hhmm_to_minutes  # noqa: E402
from tools.data_sources.announcements import (  # noqa: E402
    classify_announcement_risk as _canonical_announcement_risk,
    extract_primary_announcement_container,
    extract_primary_announcement_total,
    fetch_announcement_evidence,
    validate_primary_announcement_page,
)
from tools.data_sources.cninfo import CNInfoAnnouncementSource  # noqa: E402
from tools.data_sources.background import build_market_background  # noqa: E402
from tools.data_sources.http import project_http_client  # noqa: E402

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import eastmoney_registry  # noqa: E402  东财端点注册表 + 全局请求预算/429冷却
import tencent_kline  # noqa: E402
import runtime_paths  # noqa: E402  运行状态路径唯一来源（A_SHARE_STATE_DIR 可定向到临时目录）
import state_commit  # noqa: E402  回合状态提交门（超时轮不得提交运行状态）
import tls_context  # noqa: E402  TLS 校验上下文唯一来源（默认校验证书）

EASTMONEY_UT = eastmoney_registry.default_ut()

RISK_CONFIG = RULE_CONFIG["risk"]
SCREENING_CONFIG = RULE_CONFIG["screening"]
EXECUTION_CONFIG = RULE_CONFIG["execution"]
RISK_STATUSES = RISK_CONFIG["statuses"]
RISK_CLEAN = RISK_STATUSES["clean"]
RISK_WATCH = RISK_STATUSES["watch_risk"]
RISK_AVOID = RISK_STATUSES["avoid"]
RISK_UNKNOWN = RISK_STATUSES["unknown"]
RISK_STATUS_VALUES = frozenset(RISK_STATUSES.values())
RISK_CHECKED_VALUES = frozenset({RISK_CLEAN, RISK_WATCH, RISK_AVOID})

TZ = ZoneInfo("Asia/Shanghai")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X) daily-stock-analysis/1.0"
# 默认做完整证书校验（实测所有行情主机证书链有效）。需要自签 CA 时配置
# A_SHARE_CA_BUNDLE 而不是关掉校验；证书失败按数据不可用处理。
SSL_CONTEXT = tls_context.build_context()
import network_path  # 多路径实测延迟择优（直连+候选代理端口），软件无关

# ── Per-host circuit breaker ──────────────────────────────────────────
# Maps hostname -> timestamp of last failure.  Hosts that failed within
# _HOST_COOLDOWN seconds are moved to the end of the URL list so the
# fetcher tries healthy hosts first.
_HOST_FAILURES: Dict[str, float] = {}
_HOST_COOLDOWN = 120  # seconds to keep a host deprioritised


def _rank_urls(urls: List[str]) -> List[str]:
    """Return *urls* sorted so that recently-failed hosts come last."""
    now = time.time()
    def _key(u: str) -> int:
        host = u.split("/")[2]
        fail_ts = _HOST_FAILURES.get(host, 0)
        return 0 if (now - fail_ts) > _HOST_COOLDOWN else 1
    return sorted(urls, key=_key)


def _mark_host_failed(url: str) -> None:
    host = url.split("/")[2]
    _HOST_FAILURES[host] = time.time()


def _mark_host_ok(url: str) -> None:
    host = url.split("/")[2]
    _HOST_FAILURES.pop(host, None)


# ── Persistent East Money cooldown ────────────────────────────────────
# When ALL hosts fail in a run, record the timestamp.  Subsequent runs
# within _EM_COOLDOWN seconds skip East Money entirely and go straight
# to the Sina fallback, saving ~30 s of wasted retry time.
_EM_COOLDOWN_FILE = runtime_paths.state_file(".em_cooldown")
# 指数退避：第1次封 120s → 第2次 300s → 第3次起 600s
_EM_COOLDOWN_BACKOFF = [120, 300, 600]

def _em_read_cooldown() -> Tuple[float, int]:
    """Return (timestamp, consecutive_failures) from cooldown file."""
    try:
        if _EM_COOLDOWN_FILE.exists():
            data = _EM_COOLDOWN_FILE.read_text().strip().split("\n")
            ts = float(data[0])
            count = int(data[1]) if len(data) > 1 else 1
            return ts, count
    except (ValueError, OSError):
        pass
    return 0.0, 0


def _em_in_cooldown() -> bool:
    ts, count = _em_read_cooldown()
    if ts == 0.0:
        return False
    idx = min(count - 1, len(_EM_COOLDOWN_BACKOFF) - 1)
    backoff = _EM_COOLDOWN_BACKOFF[idx]
    return (time.time() - ts) < backoff


def _em_set_cooldown() -> None:
    """Record a failed EM run with exponential backoff counter."""
    try:
        ts = time.time()
        _, prev_count = _em_read_cooldown()
        # If previous cooldown already expired, reset counter; else increment
        if prev_count > 0 and (ts - _em_read_cooldown()[0]) > _EM_COOLDOWN_BACKOFF[min(prev_count - 1, len(_EM_COOLDOWN_BACKOFF) - 1)]:
            count = 1  # previous ban expired, fresh start
        else:
            count = min(prev_count + 1, 99)
        _EM_COOLDOWN_FILE.write_text(f"{ts}\n{count}")
    except OSError:
        pass


def _em_clear_cooldown() -> None:
    """Remove cooldown file — call after a successful EM request."""
    try:
        _EM_COOLDOWN_FILE.unlink(missing_ok=True)
    except OSError:
        pass

# 2026-09-24: 当前网络路径下标准 clist/ulist 入口失败；push2、82/72/83.push2 的
# /webguest 入口返回有效数据。push2delay/webguest 未通过探测，因此不列为候选。
# 端点统一由 eastmoney_endpoints.json 注册表维护，避免多处硬编码遗漏。
CLIST_URLS = eastmoney_registry.endpoint_urls("clist")
# Keep startup discovery on the same webguest route used by subsequent pages.
CLIST_STARTUP_URLS = eastmoney_registry.endpoint_urls("clist_startup")
SINA_MARKET_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
SINA_PAGE_SIZE = 100
SINA_MAX_PAGES = 70
INDEX_URLS = eastmoney_registry.endpoint_urls("ulist")
# 腾讯日 K 主机列表收口在 tencent_kline 模块（引擎 / 看板 / 命令行工具共用一份），
# 单一来源避免"改一处漏三处"；WAF 实测记录见该模块 docstring。
TENCENT_KLINE_URLS = list(tencent_kline.TENCENT_KLINE_URLS)
TENCENT_KLINE_URL = TENCENT_KLINE_URLS[0]  # 兼容旧调用点
SINA_KLINE_URL = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
# 东财日 K（push2his）——第二档备源。2026-09-25 实测该路径被断而停用，2026-09-28 复测已恢复：
# 前复权（与腾讯同日收盘差 ≤0.2%）、含当日 bar，覆盖沪深主板/创业板/科创板/北交所。
# 与腾讯**非同厂商**，所以作为并列的第二档：2026-09-28 腾讯整链连续失败 47 分钟时，
# 若有这一档就不必整轮吃新浪不复权数据（实测池子被压掉约一半）。
EM_KLINE_URLS: Tuple[str, ...] = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://1.push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://82.push2his.eastmoney.com/api/qt/stock/kline/get",
)
EM_KLINE_URL = EM_KLINE_URLS[0]  # 兼容旧调用点与文档引用
# 东财 kline 的 fields2=f51..f61 列序与腾讯 qfqday 前 6 列一致（date,open,close,high,low,vol），
# 因此两档可共用 parse_k_rows，不必各写一个解析器。
EM_KLINE_FIELDS1 = "f1,f2,f3,f4,f5,f6"
EM_KLINE_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
# 当日 1 分钟累计资金流序列。本地快照够不着 5/15 分钟基准时用它兜底，
# 只走 push2 系主机的 /webguest 路由（push2his 无 /webguest，standards 路由已下线）。
EM_FFLOW_MINUTE_URLS = eastmoney_registry.endpoint_urls("fflow_kline")
# Historical daily capital flow is served by Eastmoney's daykline endpoint.
# Unlike the webguest intraday endpoint, push2his returns the date series.
EM_FFLOW_DAILY_URLS = eastmoney_registry.endpoint_urls("fflow_daykline")
LOW_OPEN_DAILY_FLOW_SESSIONS = 20
LOW_OPEN_DAILY_FLOW_MAX_CODES_PER_ROUND = 20
LOW_OPEN_DAILY_FLOW_CACHE_SECONDS = 12 * 60 * 60
ANNOUNCEMENT_URL = eastmoney_registry.endpoint_urls("anotice")[0]
MARKET_FETCH_MAX_SPAN_SECONDS = 120.0
EM_MAX_REQUESTS_PER_ROUND = 400
EM_FAST_TRACK_RESERVED_REQUESTS = 8
LOW_OPEN_DAILY_FLOW_ENDPOINT_DEGRADE_SECONDS = 120.0
LOW_OPEN_WASH_MAX_SECONDS = 8.0
_LOW_OPEN_DAILY_FLOW_DEGRADED_UNTIL: float = 0.0
_LOW_OPEN_DAILY_FLOW_DEGRADED_REASON: str = ""

CLIST_FIELDS = "f12,f13,f14,f2,f3,f4,f5,f6,f7,f8,f10,f15,f16,f17,f18,f20,f21,f100,f124,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87"
INDEX_SECIDS = "1.000001,0.399001,1.000300,0.399006"

DECISION_CASH = "cash"
DECISION_OBSERVE = "observe"
DECISION_LOW_ABSORB = "low_absorb_only"
DECISION_TRIAL = "trial_entry_allowed"
DECISION_AVOID = RISK_AVOID

TIER_STRICT = "strict"
TIER_HOPEFUL = "hopeful"
TIER_AVOID = RISK_AVOID

# 硬黑名单：框架明确记载的死亡螺旋/股灾级教训案例，无论资金面如何都不进入候选
# 新增教训需附带日期和根因，避免黑名单无限膨胀
HARD_BLACKLIST: Dict[str, str] = dict(RISK_CONFIG["hard_blacklist"])

# 软降权规则：以下条件任一满足 → 从低吸候选剔除（不标avoid，直接不出现）
# 1. 20日累计涨幅 ≥30% 且 近5日主力净占比持续<0（高位派发信号）
# 2. 硬黑名单命中
MARKET_WARNINGS: List[str] = []
MARKET_FETCH_STATUS: Dict[str, Any] = {
    "source": "eastmoney_push2",
    "complete": None,
    "expected_pages": 0,
    "received_pages": 0,
    "failed_pages": [],
    "provider_total": None,
    "retrieved_rows": 0,
}
NETWORK_MODE = "auto"
ANNOUNCEMENT_CACHE_FILE = runtime_paths.state_file(".announcement_risk_cache.json")
_ANNOUNCEMENT_RISK_CACHE: Optional[Dict[str, Dict[str, Any]]] = None
ANNOUNCEMENT_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
ANNOUNCEMENT_REQUEST_TIMEOUT_SECONDS = 4

# The raw dual-pool intersection remains an audit signal.  This second layer
# tracks whether that signal is new, confirmed, late, or actually eligible
# for a new position.  It never reads holdings.json or uses simulated trades.
INTERSECTION_STATE_FILE = runtime_paths.state_file("intersection_state.json")
INTERSECTION_CALIBRATION_FILE = SCRIPT_DIR / "intersection_calibration.json"
DEFAULT_INTERSECTION_CONFIG = get_rule_config()["intersection"]
INTERSECTION_CONFIG_VERSION = "default-v2"

# ── default-v2 状态机相位（英文为规范值，中文仅供展示）──────────────
PHASE_OBSERVING = "OBSERVING"
PHASE_PRE = "PRE_INTERSECTION"
PHASE_LATCHED = "INTERSECTION_LATCHED"
PHASE_WAIT_RETEST = "WAIT_RETEST"
PHASE_RETEST_READY = "RETEST_READY"
PHASE_ENTRY = "ENTRY_ELIGIBLE"
PHASE_LATE = "LATE_INTERSECTION"
PHASE_INVALID = "INVALID"
PHASE_EXPIRED = "EXPIRED"

PHASE_LABELS = {
    PHASE_OBSERVING: "观察中",
    PHASE_PRE: "准交集",
    PHASE_LATCHED: "首次交集",
    PHASE_WAIT_RETEST: "等待回踩",
    PHASE_RETEST_READY: "回踩确认",
    PHASE_ENTRY: "可新开仓",
    PHASE_LATE: "迟到交集",
    PHASE_INVALID: "失效",
    PHASE_EXPIRED: "已过期",
}

# 严格推进顺序：同一轮快照最多前进一级，禁止跳级
PHASE_ORDER = [
    PHASE_OBSERVING, PHASE_PRE, PHASE_LATCHED,
    PHASE_WAIT_RETEST, PHASE_RETEST_READY, PHASE_ENTRY,
]


class NetworkUnavailable(RuntimeError):
    """Raised when none of the configured network paths can fetch data."""

    def __init__(self, url: str, errors: Dict[str, str]):
        self.url = url
        self.errors = errors
        super().__init__(f"network unavailable: {url}")


def set_network_mode(mode: str) -> None:
    global NETWORK_MODE
    NETWORK_MODE = mode


def format_network_failure(error: NetworkUnavailable) -> str:
    lines = [
        "网络连接失败：无法连接行情服务，本次未生成新的筛选结果。",
        "已尝试的连接方式：",
    ]
    for label, detail in error.errors.items():
        lines.append(f"- {label}：{detail}")
    lines.extend([
        "已自动尝试独立备用行情源。若仍失败，可在浏览器确认行情页能否打开后重试；",
        "如直连受限，请在 daily-stock-analysis/scripts/proxy_ports.json 配置可用的本机 HTTP 代理端口后重试；",
    ])
    return "\n".join(lines)


def _system_proxy_url():
    """proxy 模式下从环境变量 / scutil 实时读代理地址（不固化，避免死代理拖累）。"""
    import subprocess
    p = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    if p:
        return p
    try:
        out = subprocess.run(["scutil", "--proxy"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            import re
            txt = out.stdout or ""
            m = re.search(r"HTTPSProxy\s*:\s*([\d.]+)", txt)
            pm = re.search(r"HTTPSPort\s*:\s*(\d+)", txt)
            if m and pm:
                return f"http://{m.group(1)}:{pm.group(1)}"
    except Exception:
        pass
    return ""


def build_url_opener(network_mode: str):
    handlers = [urllib.request.HTTPSHandler(context=SSL_CONTEXT)]
    if network_mode == "direct":
        handlers.append(urllib.request.ProxyHandler({}))
    elif network_mode == "proxy":
        ph = _system_proxy_url()
        handlers.append(urllib.request.ProxyHandler({"http": ph, "https": ph} if ph else {}))
    else:
        # auto：实测最快的路径（直连或某个候选代理端口），不依赖系统代理设置
        paths = network_path.best_paths()
        if paths:
            proxy = paths[0]["proxy"]
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
        else:
            ph = _system_proxy_url()
            handlers.append(urllib.request.ProxyHandler({"http": ph, "https": ph} if ph else {}))
    return urllib.request.build_opener(*handlers)

ANNOUNCEMENT_CONFIG = RISK_CONFIG["announcement"]
HARD_ANNOUNCEMENT_KEYWORDS = list(ANNOUNCEMENT_CONFIG["hard_keywords"])
WATCH_ANNOUNCEMENT_KEYWORDS = list(ANNOUNCEMENT_CONFIG["watch_keywords"])
ANNOUNCEMENT_IGNORE_KEYWORDS = list(ANNOUNCEMENT_CONFIG["ignore_keywords"])


def _get_thread_session(kind: str):
    """Return a thread-owned reusable requests.Session (preserving test monkeypatches)."""
    if requests is None:
        return None
    if kind == "direct":
        if REQUESTS_DIRECT_SESSION is not _ORIG_REQUESTS_DIRECT_SESSION:
            return REQUESTS_DIRECT_SESSION
    elif kind == "proxy":
        if REQUESTS_SESSION is not _ORIG_REQUESTS_SESSION:
            return REQUESTS_SESSION
    session_cls = getattr(requests, "Session", None)
    if not callable(session_cls):
        return REQUESTS_DIRECT_SESSION if kind == "direct" else REQUESTS_SESSION
    mapping = getattr(_THREAD_HTTP_SESSIONS, "sessions", None)
    if mapping is None:
        mapping = {}
        _THREAD_HTTP_SESSIONS.sessions = mapping
    sess = mapping.get(kind)
    if sess is None:
        sess = session_cls()
        sess.trust_env = (kind == "proxy")
        mapping[kind] = sess
    return sess


_BUDGET_CTX = threading.local()


class _BudgetCategoryScope:
    def __init__(self, category: str):
        self.category = category
        self._prev = None

    def __enter__(self):
        self._prev = getattr(_BUDGET_CTX, "category", None)
        _BUDGET_CTX.category = self.category
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._prev is None:
            if hasattr(_BUDGET_CTX, "category"):
                delattr(_BUDGET_CTX, "category")
        else:
            _BUDGET_CTX.category = self._prev
        return False


def _current_budget_category(explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    return str(getattr(_BUDGET_CTX, "category", None) or "other")


def _reset_thread_session(kind: str, session_obj: Any = None, proxy_url: Optional[str] = None) -> None:
    """Reset only the calling thread's own session after a disconnect."""
    if proxy_url is not None:
        network_path.reset_thread_session(proxy_url)
        return
    mapping = getattr(_THREAD_HTTP_SESSIONS, "sessions", None)
    if isinstance(mapping, dict) and mapping.get(kind) is session_obj:
        old = mapping.pop(kind, None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        return
    # Also reset network_path's thread-local direct/proxy session if matched.
    if session_obj is not None and session_obj not in (_ORIG_REQUESTS_DIRECT_SESSION, _ORIG_REQUESTS_SESSION):
        try:
            session_obj.close()
        except Exception:
            pass


def _is_eastmoney_url(url: str) -> bool:
    return "eastmoney.com" in (url or "").lower()


def fetch_json(
    url: str,
    params: Dict[str, Any],
    timeout: int = 6,
    retries: int = 0,
    *,
    deadline: float | None = None,
    budget_category: Optional[str] = None,
    direct_only: bool = False,
    max_routes: Optional[int] = None,
) -> Any:
    scoped = _current_budget_category(budget_category)
    effective_category, em_endpoint = eastmoney_registry.infer_budget_category(
        url, params, explicit=None if scoped == "other" else scoped
    )
    # 若线程 scope / 显式参数已给出细分类，保留之；否则用 URL/参数推断结果。
    if scoped != "other":
        effective_category = scoped
    errors: Dict[str, str] = {}
    independent_host = "sina.com.cn" in url
    is_em = _is_eastmoney_url(url)
    if requests is not None:
        direct_sess = _get_thread_session("direct")
        proxy_sess = _get_thread_session("proxy")
        if direct_only or NETWORK_MODE == "direct":
            sessions = [("直连", direct_sess)]
        elif NETWORK_MODE == "proxy":
            sessions = [("系统代理", proxy_sess)]
        elif independent_host:
            # 东财探测失败只说明东财不可用，不能因此把所有候选路径都从新浪
            # 备用源的探测/实际抓取中排除。
            sessions = network_path.ordered_independent_sessions(
                direct_sess,
                deadline=deadline,
            )
        else:
            # auto：实测所有路径（直连+各候选代理端口）延迟，最快优先，不依赖系统代理设置
            try:
                sessions = network_path.ordered_sessions(direct_sess, deadline=deadline)
            except TypeError:
                sessions = network_path.ordered_sessions(direct_sess)
        if max_routes is not None:
            sessions = sessions[:max_routes]

    for attempt in range(retries + 1):
        try:
            if requests is not None:
                headers = {
                    "User-Agent": UA,
                    "Referer": "https://finance.sina.com.cn/" if "sina.com.cn" in url else "https://quote.eastmoney.com/center/gridlist.html",
                    "Accept": "application/json,text/plain,*/*",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                }
                for route_idx, (label, session) in enumerate(sessions):
                    remaining = deadline - time.monotonic() if deadline is not None else timeout
                    if remaining <= 0:
                        errors[label] = "deadline exceeded"
                        break
                    if is_em:
                        cat = "proxy_retry" if route_idx > 0 else effective_category
                        eastmoney_registry.GLOBAL_EM_BUDGET.acquire(cat, endpoint=em_endpoint)
                    try:
                        t_req = time.perf_counter()
                        resp = session.get(url, params=params, headers=headers, timeout=min(timeout, remaining),
                                           verify=tls_context.requests_verify())
                        if is_em:
                            eastmoney_registry.GLOBAL_EM_BUDGET.record_timing(
                                time.perf_counter() - t_req,
                                category=("proxy_retry" if route_idx > 0 else effective_category),
                                endpoint=em_endpoint,
                            )
                        status_code = getattr(resp, "status_code", 200)
                        if status_code == 429:
                            if is_em:
                                hdrs = getattr(resp, "headers", None) or {}
                                wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                                    hdrs.get("Retry-After"), source=f"{label}:{url}"
                                )
                                raise eastmoney_registry.EastmoneyRateLimited(wait_s)
                        resp.raise_for_status()
                        try:
                            payload = resp.json()
                        except Exception as jexc:
                            if is_em:
                                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                                    "json_parse", category=effective_category, endpoint=em_endpoint
                                )
                            raise jexc
                        if is_em and isinstance(payload, dict) and payload.get("rc", 0) not in (0, "0", None):
                            eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                                "em_rc", category=effective_category, endpoint=em_endpoint
                            )
                        _mark_host_ok(url)
                        return payload
                    except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded):
                        raise
                    except Exception as exc:
                        detail = " ".join(str(exc).split())[:220]
                        errors[label] = f"{type(exc).__name__}: {detail}"
                        status_code = getattr(getattr(exc, "response", None), "status_code", None)
                        if is_em and status_code == 429:
                            hdrs = getattr(getattr(exc, "response", None), "headers", None) or {}
                            wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                                hdrs.get("Retry-After"), source=f"{label}:{url}"
                            )
                            raise eastmoney_registry.EastmoneyRateLimited(wait_s) from exc
                        if is_em:
                            kind = eastmoney_registry.classify_request_error(exc, status_code=status_code)
                            eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                                kind, category=effective_category, endpoint=em_endpoint
                            )
                        # RemoteDisconnected = stale pooled connection; reset ONLY current thread's session
                        if "RemoteDisconnected" in detail or "ConnectionReset" in detail:
                            sess_proxies = getattr(session, "proxies", None) or {}
                            p_url = sess_proxies.get("https") or sess_proxies.get("http")
                            _reset_thread_session("proxy" if label == "系统代理" else "direct", session, proxy_url=p_url)
                _mark_host_failed(url)
                raise NetworkUnavailable(url, errors)
            query = urllib.parse.urlencode(params)
            request_url = f"{url}?{query}"
            req = urllib.request.Request(request_url, headers={"User-Agent": UA})
            if independent_host and NETWORK_MODE == "auto":
                paths = network_path.independent_path_candidates(deadline=deadline)
                for label, proxy in paths:
                    remaining = deadline - time.monotonic() if deadline is not None else timeout
                    if remaining <= 0:
                        errors[label] = "deadline exceeded"
                        break
                    handlers = [urllib.request.HTTPSHandler(context=SSL_CONTEXT)]
                    handlers.append(urllib.request.ProxyHandler(
                        {"http": proxy, "https": proxy} if proxy else {}
                    ))
                    opener = urllib.request.build_opener(*handlers)
                    try:
                        with opener.open(req, timeout=min(timeout, remaining)) as resp:
                            data = resp.read().decode("utf-8", errors="replace")
                        result = json.loads(data)
                        _mark_host_ok(url)
                        return result
                    except Exception as exc:
                        errors[label] = f"{type(exc).__name__}: {' '.join(str(exc).split())[:220]}"
            else:
                if is_em:
                    eastmoney_registry.GLOBAL_EM_BUDGET.acquire(effective_category, endpoint=em_endpoint)
                opener = build_url_opener(NETWORK_MODE)
                remaining = deadline - time.monotonic() if deadline is not None else timeout
                if remaining <= 0:
                    raise TimeoutError("deadline exceeded")
                t_req = time.perf_counter()
                with opener.open(req, timeout=min(timeout, remaining)) as resp:
                    if getattr(resp, "status", 200) == 429 and is_em:
                        wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                            resp.headers.get("Retry-After") if resp.headers else None, source=url
                        )
                        raise eastmoney_registry.EastmoneyRateLimited(wait_s)
                    data = resp.read().decode("utf-8", errors="replace")
                if is_em:
                    eastmoney_registry.GLOBAL_EM_BUDGET.record_timing(
                        time.perf_counter() - t_req,
                        category=effective_category,
                        endpoint=em_endpoint,
                    )
                try:
                    result = json.loads(data)
                except Exception as jexc:
                    if is_em:
                        eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                            "json_parse", category=effective_category, endpoint=em_endpoint
                        )
                    raise jexc
                _mark_host_ok(url)
                return result
            _mark_host_failed(url)
            raise NetworkUnavailable(url, errors)
        except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded):
            raise
        except NetworkUnavailable:
            pass
        except urllib.error.HTTPError as exc:
            if is_em and exc.code == 429:
                wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                    exc.headers.get("Retry-After") if exc.headers else None, source=url
                )
                raise eastmoney_registry.EastmoneyRateLimited(wait_s) from exc
            if is_em:
                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                    "http_403" if exc.code == 403 else "http_other",
                    category=effective_category,
                    endpoint=em_endpoint,
                )
            detail = " ".join(str(exc).split())[:220]
            errors["直连" if NETWORK_MODE == "direct" else "系统代理"] = f"{type(exc).__name__}: {detail}"
        except Exception as exc:  # network providers are not fully stable
            if is_em:
                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                    eastmoney_registry.classify_request_error(exc),
                    category=effective_category,
                    endpoint=em_endpoint,
                )
            detail = " ".join(str(exc).split())[:220]
            errors["直连" if NETWORK_MODE == "direct" else "系统代理"] = f"{type(exc).__name__}: {detail}"
        if attempt < retries:
            time.sleep(0.5 * (attempt + 1))
    # 仅核心东财端点全部路径失败时才按限频规则丢弃全局测速缓存；
    # 可选端点（如 fflow_daykline / push2ex / slist）持续断连不得清空全局测速缓存，防止探针风暴。
    # 非东财源（腾讯/新浪日 K、巨潮公告等）失败与东财路径无关，同样不得清缓存。
    # 东财 push2his 日 K（category=kline）是「腾讯 → 东财 → 新浪」链的备源，
    # 该主机常断连但 push2 核心路径正常，不得据此重探。
    optional_url = (
        not is_em
        or effective_category in {"fflow_daily", "sentiment", "theme_slist", "kline"}
        or "fflow/daykline" in (url or "")
        or "push2ex.eastmoney.com" in (url or "")
        or "stock/slist/get" in (url or "")
    )
    if not optional_url:
        network_path.invalidate(reason=f"fetch_failed:{effective_category}", force=False)
    raise NetworkUnavailable(url, errors)


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not math.isnan(value)


def _flow_number(value: Any) -> float | int:
    """Normalize optional Eastmoney capital-flow fields.

    Eastmoney occasionally returns ``-``/``--`` instead of a number during
    the first minutes after the open. Keep missing flow fail-closed as zero,
    but never let the sentinel string leak into arithmetic.
    """
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return 0
        return value
    if value in (None, "", "-", "--"):
        return 0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0
    return 0 if math.isnan(parsed) else parsed


def _fmt(value: Any, nd: int = 2, default: str = "—") -> str:
    """None/NaN-safe numeric formatter for markdown tables.

    Avoids `unsupported format string passed to NoneType.__format__`
    crashes when an enriched row is missing price/volume_ratio/etc.
    """
    if isinstance(value, (int, float)) and not (isinstance(value, float) and math.isnan(value)):
        return f"{value:.{nd}f}"
    return default


def avg(values: Iterable[float]) -> float:
    vals = list(values)
    return sum(vals) / len(vals) if vals else float("nan")


def pct(value: float) -> str:
    return f"{_fmt(value, 2)}%"


def amount_yi(value: float) -> str:
    if not is_number(value):
        return "—"
    return f"{value / 100_000_000:.2f}亿"


def secid_for(code: str) -> str:
    return ("1." if code.startswith("6") else "0.") + code


def tencent_code(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def current_status(ts: datetime) -> str:
    if ts.weekday() >= 5:
        return "非交易日/最新快照"
    if ((ts.hour == 9 and ts.minute >= 30) or (10 <= ts.hour < 11) or (ts.hour == 11 and ts.minute <= 30) or (13 <= ts.hour < 15)):
        return "盘中"
    return "非交易时段/最新快照"


@dataclass
class Enriched:
    code: str
    name: str
    price: float
    change: float
    turnover: float
    amount: float
    volume_ratio: float
    high: float
    low: float
    open: float
    prev_close: float
    total_mv: float
    float_mv: float
    industry: str
    timestamp: int
    volume: float
    kdate: str
    k_source: str
    adj_close: float
    ma5: float
    ma10: float
    ma20: float
    prev_ma5: float
    prev_ma10: float
    prev_ma20: float
    five_ret: float
    dist60: float
    ma20_dist: float
    high_pull: float
    cur_to_high: float
    vol_vs_avg5: float
    vwap: float
    vwap_state: str
    prior_high: float
    prior_low: float
    # capital flow
    main_net: float = 0
    main_pct: float = 0
    super_net: float = 0
    super_pct: float = 0
    big_net: float = 0
    big_pct: float = 0
    mid_net: float = 0
    mid_pct: float = 0
    small_net: float = 0
    small_pct: float = 0
    flow_5m_inc: float = 0
    flow_15m_inc: float = 0
    # 增量基准来源："snapshot"=本地快照累积，"fflow"=东财当日累计分钟序列；空串=无基准
    flow_baseline_source: str = ""
    amount_5m_inc: float = 0
    volume_5m_inc: float = 0
    vol_ratio_vs_hist: float = 0
    vol_surge: bool = False
    price_above_vwap: bool = True
    flow_status: str = "数据不足"
    # 框架一票否决标记：超大单为负（禁止正式买入建议）。空串表示未触发。
    flow_veto: str = ""
    buy_ratio: float = float("nan")
    risk_status: str = RISK_UNKNOWN
    # 现价在当日区间的位置（0%=最低，100%=最高）；NaN=当日无振幅（如一字板）。
    # 只用于报告标注，不参与任何门槛判断（2026-09-26 加入）。
    range_pct: float = float("nan")


def normalize_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "code": str(row.get("f12", "")),
        "name": str(row.get("f14", "")),
        "price": row.get("f2"),
        "change": row.get("f3"),
        "change_abs": row.get("f4"),
        "volume": row.get("f5"),
        "amount": row.get("f6"),
        "amplitude": row.get("f7"),
        "turnover": row.get("f8"),
        "volume_ratio": row.get("f10"),
        "high": row.get("f15"),
        "low": row.get("f16"),
        "open": row.get("f17"),
        "prev_close": row.get("f18"),
        "total_mv": row.get("f20"),
        "float_mv": row.get("f21"),
        "industry": row.get("f100") or "-",
        "timestamp": row.get("f124") or 0,
        "main_net": _flow_number(row.get("f62")),
        "main_pct": _flow_number(row.get("f184")),
        "super_net": _flow_number(row.get("f66")),
        "super_pct": _flow_number(row.get("f69")),
        "big_net": _flow_number(row.get("f72")),
        "big_pct": _flow_number(row.get("f75")),
        "mid_net": _flow_number(row.get("f78")),
        "mid_pct": _flow_number(row.get("f81")),
        "small_net": _flow_number(row.get("f84")),
        "small_pct": _flow_number(row.get("f87")),
    }


# ── 交易板分类 ───────────────────────────────────────────────────────
# 取值与 dashboard_settings.BOARD_* 一致，但在此独立定义：筛选引擎与 CLI 都要用，
# 不该反向依赖看板配置模块。这里的“板”是交易板（上市板块），与按行业计算的
# 「板块共振」是两个概念。
BOARD_MAIN = "main"
BOARD_CHINEXT = "chinext"
BOARD_STAR = "star"
BOARD_UNKNOWN = "unknown"
BOARD_ORDER = (BOARD_MAIN, BOARD_CHINEXT, BOARD_STAR)
BOARD_LABELS = {
    BOARD_MAIN: "沪深主板",
    BOARD_CHINEXT: "创业板",
    BOARD_STAR: "科创板",
    BOARD_UNKNOWN: "未知板",
}


def board_of(code: Any) -> str:
    """按代码前缀判定交易板；不确定的一律 unknown，由调用方排除。

    沪深主板 60/00（含 001/002/003）、创业板 300/301、科创板 688/689。
    北交所（43/83/87/920 等）与其它代码暂不在选项内 → unknown。
    """
    text = str(code or "").strip()
    if text.startswith(("60", "00")):
        return BOARD_MAIN
    if text.startswith(("300", "301")):
        return BOARD_CHINEXT
    if text.startswith(("688", "689")):
        return BOARD_STAR
    return BOARD_UNKNOWN


def normalize_boards(boards: Any) -> List[str]:
    """把外部传入的交易板集合归一为固定顺序、去重、剔除未知值。

    非法输入（空、未知值、类型错误）一律回退 ``["main"]``：失败时取**最窄**范围，
    而不是悄悄放宽到全部交易板。
    """
    if isinstance(boards, str):
        boards = [boards]
    if not isinstance(boards, (list, tuple, set)):
        return [BOARD_MAIN]
    chosen = {str(item) for item in boards}
    ordered = [board for board in BOARD_ORDER if board in chosen]
    return ordered or [BOARD_MAIN]


def valid_board_row(row: Dict[str, Any], boards: Any = (BOARD_MAIN,)) -> bool:
    """所选交易板内、且字段齐全的非 ST/退市行情行。"""
    if board_of(row.get("f12")) not in set(normalize_boards(boards)):
        return False
    name = str(row.get("f14", ""))
    if "ST" in name.upper() or name.startswith("*") or "退" in name:
        return False
    required = ["f2", "f3", "f5", "f6", "f8", "f10", "f15", "f18", "f21"]
    # The independent backup does not expose a compatible real-time volume
    # ratio.  Keep its trend-observation data available, but never synthesize
    # a ratio for strict ultra-short or intersection buy signals.
    if row.get("_source") == "sina_fallback":
        required.remove("f10")
    return all(row.get(k) not in (None, "-") for k in required)


def valid_main_board(row: Dict[str, Any]) -> bool:
    """兼容旧调用点：等价于只筛沪深主板。"""
    return valid_board_row(row, (BOARD_MAIN,))


def is_a_share_row(row: Dict[str, Any]) -> bool:
    """Keep mixed clist products out of A-share breadth calculations."""
    return str(row.get("f12", "")).startswith(("60", "00", "30", "68"))


def get_market_fetch_status() -> Dict[str, Any]:
    """Return a copy so reports cannot accidentally mutate fetch evidence."""
    return {
        **MARKET_FETCH_STATUS,
        "failed_pages": list(MARKET_FETCH_STATUS.get("failed_pages") or []),
    }


def _sina_number(value: Any) -> Optional[float]:
    if value in (None, "", "-", "--"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_sina_row(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Map the independent Sina snapshot to the fields the screener knows.

    Sina does not provide Eastmoney's real-time volume ratio, capital-flow, or
    industry fields in this endpoint.  Those values intentionally remain
    missing instead of being guessed from unrelated data.
    """
    symbol = str(row.get("symbol") or "")
    code = str(row.get("code") or "")
    if symbol.startswith(("sh", "sz")):
        code = symbol[2:]
    if not code:
        return None

    price = _sina_number(row.get("trade"))
    prev_close = _sina_number(row.get("settlement"))
    high = _sina_number(row.get("high"))
    low = _sina_number(row.get("low"))
    open_price = _sina_number(row.get("open"))
    volume = _sina_number(row.get("volume"))
    amount = _sina_number(row.get("amount"))
    turnover = _sina_number(row.get("turnoverratio"))
    total_mv = _sina_number(row.get("mktcap"))
    float_mv = _sina_number(row.get("nmc"))
    change = _sina_number(row.get("changepercent"))
    if price is None or prev_close is None:
        return None

    return {
        "f12": code,
        "f14": str(row.get("name") or ""),
        "f2": price,
        "f3": change,
        "f4": _sina_number(row.get("pricechange")),
        # Sina volumes are shares while Eastmoney's f5 is hands.
        "f5": volume / 100 if volume is not None else None,
        "f6": amount,
        "f7": _sina_number(row.get("amplitude")),
        "f8": turnover,
        "f10": None,
        "f15": high,
        "f16": low,
        "f17": open_price,
        "f18": prev_close,
        "f20": total_mv * 10_000 if total_mv is not None else None,
        "f21": float_mv * 10_000 if float_mv is not None else None,
        "f100": "-",
        "f124": 0,
        "_source": "sina_fallback",
    }


def fetch_sina_market() -> Tuple[List[Dict[str, Any]], Optional[int]]:
    """Fetch a broad A-share fallback snapshot from Sina in bounded batches.

    There is no authoritative total in this endpoint.  The caller must treat
    this as a data-quality downgrade even when all pages appear available.
    """
    def _fetch_page(page: int) -> Tuple[int, List[Dict[str, Any]]]:
        data = fetch_json(SINA_MARKET_URL, {
            "page": page,
            "num": SINA_PAGE_SIZE,
            "sort": "symbol",
            "asc": 1,
            "node": "hs_a",
            "_s_r_a": "page",
        })
        if not isinstance(data, list):
            raise RuntimeError("新浪行情返回格式异常")
        return page, data

    raw_pages: Dict[int, List[Dict[str, Any]]] = {}
    first_error: Optional[Exception] = None
    reached_end = False
    for batch_start in range(1, SINA_MAX_PAGES + 1, 10):
        pages = list(range(batch_start, min(batch_start + 10, SINA_MAX_PAGES + 1)))
        with futures.ThreadPoolExecutor(max_workers=len(pages)) as pool:
            pending = {pool.submit(_fetch_page, page): page for page in pages}
            for future in futures.as_completed(pending):
                page = pending[future]
                try:
                    _, data = future.result()
                    raw_pages[page] = data
                except Exception as exc:
                    first_error = first_error or exc

        if not raw_pages and first_error is not None:
            raise first_error
        if any(len(raw_pages.get(page, [])) < SINA_PAGE_SIZE for page in pages):
            reached_end = True
            break

    if not raw_pages:
        raise first_error or RuntimeError("新浪备用行情未返回数据")

    rows: List[Dict[str, Any]] = []
    for page in sorted(raw_pages):
        for raw in raw_pages[page]:
            normalized = _normalize_sina_row(raw)
            if normalized is not None:
                rows.append(normalized)

    if not reached_end:
        MARKET_WARNINGS.append("新浪备用行情达到分页上限，当前仅为局部快照")
    return rows, len(rows)


def fetch_market() -> Tuple[List[Dict[str, Any]], Optional[int]]:
    """Fetch a verifiable market snapshot instead of silently accepting pages.

    Eastmoney returns clist data in the requested sort order.  A failed tail
    page therefore used to look like a valid all-riser market when ``fid=f3``
    was used.  We fetch in stable code order, retry missing pages with lower
    concurrency, and expose completion evidence to callers.
    """
    MARKET_FETCH_STATUS.update({
        "source": "eastmoney_push2",
        "complete": None,
        "expected_pages": 0,
        "received_pages": 0,
        "failed_pages": [],
        "provider_total": None,
        "retrieved_rows": 0,
    })
    rows: List[Dict[str, Any]] = []
    total: Optional[int] = None
    # Eastmoney's clist endpoint currently caps this route at 100 rows even
    # when a larger ``pz`` is requested.  Requesting the real cap keeps the
    # expected page count aligned with what the server actually returns.
    page_size = 100

    def _make_params(page: int) -> Dict[str, Any]:
        return {
            "pn": page, "pz": page_size, "po": 1, "np": 1,
            "ut": EASTMONEY_UT, "fltt": 2, "invt": 2, "fid": "f12",
            "fs": "m:1+t:2,m:0+t:6,m:0+t:80,m:1+t:23",  # 已去掉 m:0+t:81(北交所+新三板)：剔除场外层、减少约55%全市场拉取量
            "fields": CLIST_FIELDS,
        }

    fetch_started_at = time.monotonic()

    # --- page 1: discover total ------------------------------------------
    last_error: Optional[Exception] = None
    rate_limited_stop = False

    def _fetch_first_page() -> Optional[dict]:
        """首页决定全量，失败即坠入降级；每 host 重试 2 次抗击瞬时抖动。"""
        nonlocal last_error, rate_limited_stop
        for url in _rank_urls(CLIST_STARTUP_URLS):
            for attempt in range(2):
                try:
                    with _BudgetCategoryScope("market_startup"):
                        data = fetch_json(url, _make_params(1))
                    if data.get("data") is not None:
                        return data
                    break  # 该 host 返回空 data，换下一 host
                except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded) as exc:
                    last_error = exc
                    rate_limited_stop = True
                    return None
                except Exception as exc:
                    last_error = exc
                    if attempt == 0:
                        time.sleep(0.3)
        return None

    first_data = None
    in_cooldown = _em_in_cooldown()
    if in_cooldown:
        MARKET_WARNINGS.append("东方财富处于冷却期，但本次仍会尝试主源（若成功则自动恢复）")
    # 首页失败会直接坠入新浪降级并把池子清空，因此值得多试几轮。
    # cooldown 内试 2 轮，正常试 4 轮，每轮每 host 重试 2 次，轮间递增退避。
    max_rounds = 2 if in_cooldown else 4
    for startup_round in range(max_rounds):
        first_data = _fetch_first_page()
        if first_data is not None:
            _em_clear_cooldown()
            MARKET_WARNINGS.clear()  # cooldown/降级相关提示已不适用
            break
        if rate_limited_stop:
            MARKET_WARNINGS.append(f"东方财富触发限流/预算保护，停止首页重试：{last_error}")
            break
        if startup_round < max_rounds - 1:
            time.sleep(1.5 * (startup_round + 1))
    if first_data is None:
        _em_set_cooldown()
        try:
            fallback_rows, fallback_total = fetch_sina_market()
        except Exception:
            if isinstance(last_error, NetworkUnavailable):
                raise last_error
            raise RuntimeError(f"行情主源和备用源均失败：{last_error}")
        MARKET_FETCH_STATUS.update({
            "source": "sina_fallback",
            "complete": False,
            "expected_pages": 0,
            "received_pages": 0,
            "failed_pages": [],
            # This endpoint has no authoritative total.  Do not promote the
            # retrieved count into a fake provider total.
            "provider_total": None,
            "retrieved_rows": len(fallback_rows),
        })
        MARKET_WARNINGS.append(
            "东方财富实时列表不可用，已切换新浪备用行情；量比、主力资金和行业字段缺失，"
            "市场宽度、板块共振及严格超短/交集买点已禁用"
        )
        return fallback_rows, None

    _em_clear_cooldown()  # East Money is back; reset cooldown
    body = first_data.get("data") or {}
    diff = body.get("diff") or []
    total = body.get("total")
    MARKET_FETCH_STATUS["provider_total"] = total
    if diff:
        rows.extend(diff)

    if not isinstance(total, int) or total < 0:
        MARKET_FETCH_STATUS.update({
            "complete": False,
            "expected_pages": 1,
            "received_pages": 1 if diff else 0,
            "failed_pages": [] if diff else [1],
            "retrieved_rows": len(rows),
        })
        MARKET_WARNINGS.append("行情服务端未返回可校验总数，当前仅为局部快照；市场宽度和板块共振已禁用")
        return rows, total

    if not diff and total > 0:
        MARKET_FETCH_STATUS.update({
            "complete": False,
            "expected_pages": math.ceil(total / page_size),
            "received_pages": 0,
            "failed_pages": [1],
            "retrieved_rows": 0,
        })
        MARKET_WARNINGS.append("行情第一页为空，当前仅为局部快照；市场宽度和板块共振已禁用")
        return rows, total

    expected_pages = max(1, math.ceil(total / page_size))
    page_rows: Dict[int, List[Dict[str, Any]]] = {1: diff} if diff else {}
    page_totals: Dict[int, Optional[int]] = {1: total} if diff else {}
    page_stop_event = threading.Event()

    def _fetch_page(pn: int, *, is_retry: bool = False) -> Tuple[int, List[Dict[str, Any]], Optional[int]]:
        if page_stop_event.is_set() or eastmoney_registry.GLOBAL_EM_BUDGET.cooldown_remaining() > 0:
            page_stop_event.set()
            return pn, [], None
        # 随机抖动避免固定间隔被识别为爬虫
        time.sleep(random.uniform(0.3, 0.8))
        if page_stop_event.is_set() or eastmoney_registry.GLOBAL_EM_BUDGET.cooldown_remaining() > 0:
            page_stop_event.set()
            return pn, [], None
        category = "market_retry" if is_retry else "market_page"
        for url in _rank_urls(CLIST_URLS):
            # 单 host 失败重试一次，抗击瞬时抖动/限流（之前任一异常即跳下一 host）
            for attempt in range(2):
                if page_stop_event.is_set():
                    return pn, [], None
                try:
                    with _BudgetCategoryScope(category):
                        data = fetch_json(url, _make_params(pn))
                    body_p = data.get("data") or {}
                    bd = body_p.get("diff") or []
                    p_total = body_p.get("total")
                    if bd:
                        return pn, bd, p_total if isinstance(p_total, int) else None
                    break  # 该 host 返回空 diff，换下一个 host 试试
                except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded):
                    page_stop_event.set()
                    return pn, [], None
                except Exception:
                    if attempt == 0:
                        time.sleep(0.3)
        return pn, [], None

    def _collect_pages(pages: List[int], workers: int, *, is_retry: bool = False) -> List[int]:
        missing: List[int] = []
        if not pages:
            return missing
        if page_stop_event.is_set():
            return sorted(pages)
        with futures.ThreadPoolExecutor(max_workers=max(1, min(workers, len(pages)))) as pool:
            futs = {pool.submit(_fetch_page, pn, is_retry=is_retry): pn for pn in pages}
            for fut in futures.as_completed(futs):
                pn, bd, p_total = fut.result()
                if bd:
                    page_rows[pn] = bd
                    if p_total is not None:
                        page_totals[pn] = p_total
                else:
                    missing.append(pn)
        return sorted(missing)

    # Two concurrent workers cap burst rate below provider's threshold.
    # Three workers previously triggered persistent rate limiting (2026-08 batch).
    missing_pages = _collect_pages(list(range(2, expected_pages + 1)), workers=2, is_retry=False)
    # 失败页重试 5 轮（指数退避 0.5/1/2/4/8s），并发严格 ≤2，触发 429 冷却时立刻停止追加。
    for retry_round in range(5):
        if not missing_pages or page_stop_event.is_set():
            break
        time.sleep(0.5 * (2 ** retry_round))
        if page_stop_event.is_set():
            break
        retry_workers = 2 if retry_round < 2 else 1
        missing_pages = _collect_pages(missing_pages, workers=retry_workers, is_retry=True)

    raw_all_rows: List[Dict[str, Any]] = []
    for pn in sorted(page_rows):
        raw_all_rows.extend(page_rows[pn])

    seen_keys: set[Tuple[str, str]] = set()
    deduped_rows: List[Dict[str, Any]] = []
    duplicate_count = 0
    invalid_identity_rows = 0
    for row in raw_all_rows:
        key = eastmoney_registry.validate_security_identity(row)
        if key is None:
            invalid_identity_rows += 1
            continue
        if key in seen_keys:
            duplicate_count += 1
            continue
        seen_keys.add(key)
        deduped_rows.append(row)

    rows = deduped_rows
    received_pages = len(page_rows)
    expected_last_count = total - (expected_pages - 1) * page_size if total > 0 else 0
    page_size_mismatch_pages = sorted(
        pn for pn, bd in page_rows.items()
        if (pn < expected_pages and len(bd) != page_size)
        or (pn == expected_pages and len(bd) != expected_last_count)
    )
    short_pages = sorted(
        pn for pn, bd in page_rows.items()
        if pn < expected_pages and len(bd) < page_size
    )
    missing_total_pages = sorted(
        pn for pn in page_rows
        if pn not in page_totals or not isinstance(page_totals.get(pn), int) or int(page_totals[pn]) <= 0
    )
    total_mismatch_pages = sorted(
        pn for pn, pt in page_totals.items()
        if isinstance(pt, int) and pt != total
    )
    fetch_span_seconds = round(time.monotonic() - fetch_started_at, 2)
    span_exceeded = fetch_span_seconds > MARKET_FETCH_MAX_SPAN_SECONDS

    integrity_reasons: List[str] = []
    if missing_pages:
        integrity_reasons.append(f"缺失页{','.join(map(str, missing_pages))}")
    if received_pages != expected_pages:
        integrity_reasons.append(f"页数不齐({received_pages}/{expected_pages})")
    if invalid_identity_rows > 0:
        integrity_reasons.append(f"存在{invalid_identity_rows}条缺少有效(f13,f12)的坏行")
    if duplicate_count > 0:
        integrity_reasons.append(f"存在{duplicate_count}条重复证券")
    if len(rows) != total:
        integrity_reasons.append(f"唯一证券数与总数不符({len(rows)}/{total})")
    if page_size_mismatch_pages:
        integrity_reasons.append(f"分页条数不符预期(页{','.join(map(str, page_size_mismatch_pages))})")
    if missing_total_pages:
        integrity_reasons.append(f"分页缺少有效总数(页{','.join(map(str, missing_total_pages))})")
    if total_mismatch_pages:
        integrity_reasons.append(f"分页总数漂移(页{','.join(map(str, total_mismatch_pages))})")
    if span_exceeded:
        integrity_reasons.append(f"采集跨度过大({fetch_span_seconds:.1f}s>{MARKET_FETCH_MAX_SPAN_SECONDS:.0f}s)")

    complete = not integrity_reasons
    MARKET_FETCH_STATUS.update({
        "source": "eastmoney_push2",
        "complete": complete,
        "expected_pages": expected_pages,
        "received_pages": received_pages,
        "failed_pages": missing_pages,
        "provider_total": total,
        "retrieved_rows": len(raw_all_rows),
        "unique_rows": len(rows),
        "duplicate_count": duplicate_count,
        "invalid_identity_rows": invalid_identity_rows,
        "short_pages": short_pages,
        "page_size_mismatch_pages": page_size_mismatch_pages,
        "missing_total_pages": missing_total_pages,
        "total_mismatch_pages": total_mismatch_pages,
        "fetch_span_seconds": fetch_span_seconds,
        "integrity_reasons": integrity_reasons,
    })
    if not complete:
        failed_text = ",".join(map(str, missing_pages)) if missing_pages else "无"
        reason_text = "；".join(integrity_reasons)
        MARKET_WARNINGS.append(
            "行情全量快照不完整："
            f"应取 {expected_pages} 页，已取 {received_pages} 页，失败页 {failed_text}，"
            f"服务端 {total} 条 / 原始 {len(raw_all_rows)} 条 / 唯一 {len(rows)} 条"
            f"（{reason_text}）；当前仅为局部快照，"
            "市场宽度、板块共振及新正式资格已禁用"
        )

    # 密集分页请求后冷却，避免紧跟的指数/板块/K线请求触发东财限流
    if not page_stop_event.is_set():
        time.sleep(2.0 + random.uniform(0, 1.0))
    return rows, total


def fetch_indices() -> List[Dict[str, Any]]:
    params = {
        "fltt": 2,
        "invt": 2,
        "fields": "f12,f14,f2,f3,f4,f6,f104,f105,f106,f124",
        "secids": INDEX_SECIDS,
        "ut": EASTMONEY_UT,
    }
    for url in _rank_urls(INDEX_URLS):
        try:
            with _BudgetCategoryScope("indices"):
                data = fetch_json(url, params)
            _mark_host_ok(url)
            return (data.get("data") or {}).get("diff") or []
        except Exception:
            continue
    MARKET_WARNINGS.append("所有指数接口失败，指数数据缺失")
    return []


SECTOR_BOARD_PAGE_SIZE = 100
# 安全上限：total 异常时不至于无限翻页
SECTOR_BOARD_MAX_PAGES = 20
# 翻页排序键必须是**盘中不变**的字段。原用 f3（涨跌幅）实时排序：
# 2026-09-28 实测同一页隔 6 秒取两次只重合 92/100，首行代码都会变。5 页串行取数
# 期间板块在页间移动 → 有的板块被取到两次（去重后计数变少）、有的整轮漏掉。
# 上游页大小上限是 100（pz=600 仍只回 100 行），所以只能靠固定排序键消除漂移；
# f12（板块代码）实测两次取数 100/100 一致。
SECTOR_BOARD_SORT_FIELD = "f12"
SECTOR_BOARD_FIELDS = "f12,f14,f2,f3,f4,f8,f104,f105,f124,f62,f66"
# 板块列表的完整性状态（与 MARKET_FETCH_STATUS 同一用途，供报告与诊断读取）
SECTOR_BOARDS_STATUS: Dict[str, Any] = {
    "complete": None, "provider_total": None, "expected_pages": 0,
    "received_pages": 0, "failed_pages": [], "retrieved_rows": 0,
    "raw_rows": 0, "duplicate_rows": 0, "blank_code_rows": 0, "missing_rows": 0,
    "sort_field": SECTOR_BOARD_SORT_FIELD,
}


def _sector_board_params(page: int) -> Dict[str, Any]:
    return {
        "pn": page,
        "pz": SECTOR_BOARD_PAGE_SIZE,
        "po": 1,
        "np": 1,
        "fltt": 2,
        "invt": 2,
        "fid": SECTOR_BOARD_SORT_FIELD,
        "fs": "m:90+t:2",
        "fields": SECTOR_BOARD_FIELDS,
        "ut": EASTMONEY_UT,
    }


def _fetch_sector_page(page: int) -> Tuple[List[Dict[str, Any]], Optional[int]]:
    """取一页板块原始行，并返回服务端 total。所有主机都失败时抛异常。"""
    last_error: Optional[Exception] = None
    for url in _rank_urls(CLIST_URLS):
        try:
            with _BudgetCategoryScope("sector_board"):
                data = fetch_json(url, _sector_board_params(page))
        except Exception as exc:
            last_error = exc
            continue
        body = (data or {}).get("data") or {}
        return list(body.get("diff") or []), body.get("total")
    raise last_error or RuntimeError("板块分页取数失败")


def fetch_sector_indices() -> List[Dict[str, Any]]:
    """拉全部行业板块：按服务端 total 分页，失败页重试一次，并校验完整性。

    2026-09-27 修正（同类工具调研发现）：
    - 原实现固定最多 5 页且**不读 total**——板块数超过 500 时会被静默截断；
    - 某页在所有主机都失败时会直接 break，悄悄返回部分板块，调用方无从察觉。
    现在按 total 推算期望页数（带安全上限），失败页重试一次，并把「页数/行数是否符合预期」
    写进 `SECTOR_BOARDS_STATUS` 与报告警告——不完整必须可见，不能静默。

    2026-09-28 追加修正（盘中 total=496/实收 491 且无失败页）：
    - 翻页排序键从 f3（实时涨跌幅）改为 f12（板块代码），消除页间漂移；
    - 去重键从板块名改为板块代码——同名板块不会被互相顶掉，缺代码的行单独计数；
    - 完整性同时记录原始行数/重复行/缺失行，警告写清差异构成，避免下次只剩
      「实收 N」而看不出是重复、漂移还是真丢。
    """
    rows_by_page: Dict[int, List[Dict[str, Any]]] = {}
    SECTOR_BOARDS_STATUS["funds_complete"] = False
    totals = {}
    total: Optional[int] = None
    try:
        rows_by_page[1], total = _fetch_sector_page(1)
    except Exception:
        MARKET_WARNINGS.append("板块指数查询失败：首屏未取到，板块列表与板块指数区块将为空")
        SECTOR_BOARDS_STATUS.update({
            "complete": False, "provider_total": None, "expected_pages": 1,
            "received_pages": 0, "failed_pages": [1], "retrieved_rows": 0,
            "raw_rows": 0, "duplicate_rows": 0, "blank_code_rows": 0, "missing_rows": 0,
            "sort_field": SECTOR_BOARD_SORT_FIELD,
        })
        return []

    expected_pages = 1
    if is_number(total) and int(total) > 0:
        expected_pages = max(1, math.ceil(int(total) / SECTOR_BOARD_PAGE_SIZE))
        if expected_pages > SECTOR_BOARD_MAX_PAGES:
            MARKET_WARNINGS.append(
                f"板块 total={int(total)} 推算需 {expected_pages} 页，超过安全上限 "
                f"{SECTOR_BOARD_MAX_PAGES} 页；按上限取数并标记不完整"
            )
            expected_pages = SECTOR_BOARD_MAX_PAGES

    failed_pages: List[int] = []
    for page in range(2, expected_pages + 1):
        try:
            rows_by_page[page], totals[page] = _fetch_sector_page(page)
        except Exception:
            failed_pages.append(page)
    for page in list(failed_pages):     # 失败页重试一次，与全市场分页同样处理
        try:
            rows_by_page[page], totals[page] = _fetch_sector_page(page)
            failed_pages.remove(page)
        except Exception:
            continue

    all_boards: List[Dict[str, Any]] = []
    seen_codes: set = set()
    raw_rows = 0
    duplicate_rows = 0
    blank_code_rows = 0
    for page in sorted(rows_by_page):
        for b in rows_by_page[page]:
            raw_rows += 1
            code = str(b.get("f12") or "").strip()
            name = b.get("f14", "")
            if not code:
                # 代码是去重键，也是与自选/共振映射的键；缺代码的行不能算有效板块
                blank_code_rows += 1
                continue
            if code in seen_codes:
                duplicate_rows += 1
                continue
            seen_codes.add(code)
            all_boards.append({
                "code": code,
                "name": name,
                "price": b.get("f2"),
                "change": b.get("f3"),
                "turnover": b.get("f8"),
                "up_count": b.get("f104"),
                "down_count": b.get("f105"),
                "main": b.get("f62"), "large": b.get("f66"), "at": b.get("f124"),
            })

    provider_total = int(total) if is_number(total) else None
    missing_rows = max(0, provider_total - len(all_boards)) if provider_total is not None else 0
    complete = (not failed_pages) and (provider_total is None or len(all_boards) >= provider_total)
    SECTOR_BOARDS_STATUS["funds_complete"] = bool(
        complete and provider_total and len(all_boards) == raw_rows == provider_total
        and all(t == total for t in totals.values())
        and all(len(rows) == min(SECTOR_BOARD_PAGE_SIZE, provider_total - (page - 1) * SECTOR_BOARD_PAGE_SIZE)
                for page, rows in rows_by_page.items())
    )
    SECTOR_BOARDS_STATUS.update({
        "complete": complete,
        "provider_total": provider_total,
        "expected_pages": expected_pages,
        "received_pages": len(rows_by_page),
        "failed_pages": failed_pages,
        "retrieved_rows": len(all_boards),
        "raw_rows": raw_rows,
        "duplicate_rows": duplicate_rows,
        "blank_code_rows": blank_code_rows,
        "missing_rows": missing_rows,
        "sort_field": SECTOR_BOARD_SORT_FIELD,
    })
    if not complete:
        # 差异构成写清楚，否则下次只看到「实收 N」无法判断是漂移、重复还是真丢
        detail: List[str] = []
        if failed_pages:
            detail.append(f"失败页 {sorted(failed_pages)}")
        if missing_rows:
            detail.append(f"较 total 少 {missing_rows} 个")
        if duplicate_rows:
            detail.append(f"重复行 {duplicate_rows}")
        if blank_code_rows:
            detail.append(f"缺板块代码 {blank_code_rows} 行")
        MARKET_WARNINGS.append(
            f"板块列表不完整：服务端 total={provider_total if provider_total is not None else '未知'}，"
            f"实收 {len(all_boards)} 个板块（原始 {raw_rows} 行"
            + (f"；{'、'.join(detail)}" if detail else "")
            + "）；板块指数区块与双池交集的板块涨跌可能缺失，按不完整数据处理"
        )
    return all_boards


def collect_announcement_titles(obj: Any) -> List[str]:
    titles: List[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            lower = str(key).lower()
            if isinstance(value, str) and ("title" in lower or "announcement" in lower or "notice" in lower):
                title = value.strip()
                if title:
                    titles.append(title)
            else:
                titles.extend(collect_announcement_titles(value))
    elif isinstance(obj, list):
        for item in obj:
            titles.extend(collect_announcement_titles(item))
    seen = set()
    deduped = []
    for title in titles:
        if title not in seen:
            seen.add(title)
            deduped.append(title)
    return deduped


def _announcement_container(value: Any) -> tuple[list[Any], list[Any]] | None:
    """Find rows while retaining the original metadata at every envelope level."""
    return extract_primary_announcement_container(value)


def _announcement_business_failure(value: Any) -> str | None:
    """Reject an error envelope at any data/result nesting level."""
    if not isinstance(value, dict):
        return None
    if "error" in value and value.get("error") not in (None, "", False, 0):
        return f"error={value.get('error')!r}"
    if "success" in value and value.get("success") not in (True, 1, "1", "true", "True", "ok", "OK"):
        return f"success={value.get('success')!r}"
    if "code" in value and value.get("code") not in (None, "", 0, "0", 200, "200"):
        return f"code={value.get('code')!r}"
    if "data" in value and value.get("data") is None:
        return "data=null"
    for key in ("data", "result"):
        nested = value.get(key)
        if isinstance(nested, dict):
            failure = _announcement_business_failure(nested)
            if failure:
                return failure
    return None


def _has_announcement_container(value: Any) -> bool:
    """Return whether an announcement response contains a list-shaped payload.

    An HTTP 200 response is not enough evidence that Eastmoney returned a
    valid empty list.  The endpoint has returned business-error envelopes with
    ``data: null`` and empty objects; those must reach the CNINFO fallback.
    """
    return _announcement_container(value) is not None


def _announcement_row_title(row: Any) -> str:
    if isinstance(row, str):
        return row.strip()
    if not isinstance(row, dict):
        return ""
    for key in ("title", "announcementTitle", "noticeTitle", "notice_title", "art_title", "artTitle", "TITLE"):
        title = str(row.get(key) or "").strip()
        if title:
            return title
    return ""


def _announcement_total(metadata_layers: Any) -> Any:
    """Read only fields that mean total matches; ``count`` is page-local."""
    if isinstance(metadata_layers, dict):
        metadata_layers = [metadata_layers]
    return extract_primary_announcement_total(metadata_layers or [])


def _announcement_total_from_response(data: Any) -> Any:
    if isinstance(data, dict):
        found = _announcement_container(data)
        return _announcement_total(found[1] if found is not None else [data])
    return None


def _validate_announcement_page_count(rows: List[Any], total: Any, page_size: int) -> None:
    metadata = [] if total in (None, "") else [{"_provider_total": total}]
    validate_primary_announcement_page(rows, metadata, page_size)


def _validate_primary_announcement_response(data: Any, *, code: str, page_size: int) -> list[dict[str, Any]]:
    """Validate Eastmoney's business envelope before title extraction."""
    if isinstance(data, list):
        rows = data
        metadata_layers: list[Any] = []
    else:
        if not isinstance(data, dict):
            raise RuntimeError("东财公告响应不是对象")
        failure = _announcement_business_failure(data)
        if failure:
            raise RuntimeError(f"东财公告业务失败: {failure}")
        found = _announcement_container(data)
        if found is None:
            raise RuntimeError("东财公告响应缺少公告列表容器")
        rows, metadata_layers = found
    validate_primary_announcement_page(rows, metadata_layers, page_size)
    normalized: list[dict[str, Any]] = []
    for row in rows:
        title = _announcement_row_title(row)
        if not title:
            raise RuntimeError("东财公告非空页缺少可解析标题")
        if isinstance(row, dict):
            returned_code = str(next((row.get(key) for key in ("SECURITY_CODE", "securityCode", "stockCode", "secCode", "security_code") if row.get(key)), "")).strip()
            if returned_code and returned_code.split(".", 1)[0].zfill(6) != str(code).zfill(6):
                raise RuntimeError(f"东财公告返回其他证券: {returned_code}")
            normalized.append({**row, "title": title})
        else:
            normalized.append({"title": title})
    return normalized


def fetch_announcements(code: str, page_size: int = 8) -> List[str]:
    """Return announcement titles while preserving the existing risk API.

    Eastmoney remains the primary source because it is already part of the
    screening path.  A structurally valid empty response stays empty; network
    or schema failures try CNINFO.  If both sources fail an exception is
    raised so ``attach_announcement_risks`` keeps the last-known avoid or
    marks the stock unknown instead of upgrading it to clean.
    """
    def _primary() -> Dict[str, Any]:
        with _BudgetCategoryScope("announcement"):
            data = fetch_json(ANNOUNCEMENT_URL, {
                "sr": -1,
                "page_size": page_size,
                "page_index": 1,
                "ann_type": "A",
                "client_source": "web",
                "stock_list": code,
            }, timeout=ANNOUNCEMENT_REQUEST_TIMEOUT_SECONDS, retries=0)
        rows = _validate_primary_announcement_response(data, code=code, page_size=page_size)
        return {
            "rows": rows[:page_size],
            "source_url": ANNOUNCEMENT_URL,
            "_provider_total": _announcement_total_from_response(data),
            "_requested_page_size": page_size,
        }

    evidence = fetch_announcement_evidence(
        code,
        primary=_primary,
        fallback_factory=lambda: CNInfoAnnouncementSource(client=project_http_client()),
        page_size=page_size,
    )
    if evidence.status not in {"ok", "empty"}:
        error = evidence.error if isinstance(evidence.error, dict) else {}
        raise RuntimeError(error.get("message") or "公告源不可用")
    payload = evidence.data if isinstance(evidence.data, dict) else {}
    return [str(row.get("title")) for row in (payload.get("rows") or []) if isinstance(row, dict) and row.get("title")][:page_size]


def classify_announcement_risk(titles: List[str]) -> Dict[str, Any]:
    canonical = _canonical_announcement_risk(titles)
    return {key: canonical[key] for key in ("announcement_risk", "announcement_keywords", "announcement_titles")}


def _load_announcement_risk_cache() -> Dict[str, Dict[str, Any]]:
    global _ANNOUNCEMENT_RISK_CACHE
    if _ANNOUNCEMENT_RISK_CACHE is not None:
        return _ANNOUNCEMENT_RISK_CACHE
    try:
        payload = json.loads(ANNOUNCEMENT_CACHE_FILE.read_text(encoding="utf-8"))
        _ANNOUNCEMENT_RISK_CACHE = payload if isinstance(payload, dict) else {}
    except Exception:
        _ANNOUNCEMENT_RISK_CACHE = {}
    return _ANNOUNCEMENT_RISK_CACHE


def _save_announcement_risk_cache(cache: Dict[str, Dict[str, Any]]) -> None:
    try:
        # 原子写入：轮次被中断/进程被杀时不留下半截 JSON（读取侧会整体丢弃坏文件）。
        state_commit.atomic_write_text(
            ANNOUNCEMENT_CACHE_FILE, json.dumps(cache, ensure_ascii=False, indent=2)
        )
    except Exception:
        # A cache write failure must never turn a valid screening result into
        # a hard error. The in-memory cache still protects this run.
        pass


def _row_risk_status(row: Any) -> str:
    """Normalize announcement risk without treating missing as clean. Supports Dict and Enriched objects."""
    if row is None:
        return RISK_UNKNOWN
    if isinstance(row, dict):
        status = row.get("risk_status")
        if status in RISK_STATUS_VALUES:
            return status
        legacy = row.get("announcement_risk")
        if legacy in RISK_CHECKED_VALUES:
            return legacy
        return RISK_UNKNOWN
    status = getattr(row, "risk_status", None)
    if status in RISK_STATUS_VALUES:
        return status
    legacy = getattr(row, "announcement_risk", None)
    if legacy in RISK_CHECKED_VALUES:
        return legacy
    return RISK_UNKNOWN


def announcement_label(row: Dict[str, Any]) -> str:
    risk = _row_risk_status(row)
    keywords = row.get("announcement_keywords") or []
    if keywords:
        return f"{risk}({','.join(keywords[:3])})"
    if risk == RISK_UNKNOWN:
        return f"{RISK_UNKNOWN}(公告检查不可用)"
    return risk


# ── 公告风险政策（唯一语义，依据 选股框架.md「一、信号与建仓门禁」）──────────
# clean：正常；watch_risk：仅减分，不阻断正式资格；avoid/unknown：一票否决。
# 所有模块（双池交集状态机、准交集、观察池突破、资金排名、输出标签）都必须读这里，
# 不得各自把“非 clean”当成硬否决——那是把软风险和框架一票否决混为一谈。
RISK_HARD_VETO = frozenset({RISK_AVOID, RISK_UNKNOWN})


def risk_blocks_formal_qualification(risk: Any) -> bool:
    """avoid/unknown 一票否决；clean/watch_risk 不因“非 clean”被否决。"""
    return str(risk or RISK_UNKNOWN) in RISK_HARD_VETO


def risk_allows_state_qualification(risk: Any) -> bool:
    """状态资格（可否推进到 ENTRY_ELIGIBLE 等）只看是否触及一票否决。"""
    return not risk_blocks_formal_qualification(risk)


def risk_note_text(risk: Any) -> str:
    """人类可读风险标注：软风险与一票否决必须分开表述。"""
    status = str(risk or RISK_UNKNOWN)
    if status == RISK_CLEAN:
        return ""
    if status == RISK_WATCH:
        return f"公告{RISK_WATCH}（仅减分，非一票否决）"
    return f"公告风险否决({status})"


def append_risk_text(existing: str, extra: str) -> str:
    if not extra:
        return existing
    if not existing or existing == "无":
        return extra
    if extra in existing:
        return existing
    return f"{existing}/{extra}"


# 参与公告核验的栏目：公告查询范围 = 这些栏目里出现的全部代码（去重）。
# 不含 trend_diagnostics：那是仅供解释的近似命中行，不能把它变成一人一次请求。
ANNOUNCEMENT_SECTIONS = (
    "strict_ultra", "trend_observation", "strict_trend", "dual_pool",
    "capital_rank", "dual_pool_raw", "low_ultra", "low_trend", "watchlist",
    "pre_intersection",   # 准交集表必须与其它表读到同一份风险结果
    "negative_super_observations",  # 负超单观察行展示的公告状态须与其它表同源
)


def attach_announcement_risks(
    result: Dict[str, Any],
    page_size: int,
    workers: int,
    risk_cache: Optional[Dict[str, Dict[str, Any]]] = None,
    progress_callback: Optional[Callable[[int, int, str, str, str], None]] = None,
) -> List[str]:
    rows: List[Dict[str, Any]] = []
    # Diagnostics can contain the full pre-truncation ultra candidate set.
    # They are for explanation only, so they must not turn one checkbox into
    # one network request per near-miss stock. Check only visible/actionable
    # sections; matching diagnostic rows are annotated from this same map.
    for section in ANNOUNCEMENT_SECTIONS:
        rows.extend(result.get(section) or [])
    codes = sorted({str(r.get("code")) for r in rows if r.get("code")})
    result["announcement_total_count"] = len(codes)
    if not codes:
        result["announcement_check_available"] = True
        result["announcement_unknown_codes"] = []
        result["announcement_cached_count"] = 0
        result["announcement_requested_count"] = 0
        return []

    cache = risk_cache if risk_cache is not None else _load_announcement_risk_cache()
    ann_map: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []
    cache_changed = False
    now = time.time()
    pending_codes: List[str] = []
    for code in codes:
        cached = cache.get(code) or {}
        cached_status = cached.get("status")
        checked_at = cached.get("checked_at")
        try:
            cache_fresh = checked_at is not None and now - float(checked_at) <= ANNOUNCEMENT_CACHE_TTL_SECONDS
        except (TypeError, ValueError):
            cache_fresh = False
        if cache_fresh and cached_status in RISK_CHECKED_VALUES:
            ann_map[code] = {
                "announcement_risk": cached_status,
                "risk_status": cached_status,
                "announcement_keywords": cached.get("keywords") or [],
                "announcement_titles": cached.get("titles") or [],
                "announcement_check": "cached",
                "announcement_risk_source": "cache",
            }
        else:
            pending_codes.append(code)

    total = len(codes)
    completed = 0

    def report_progress(code: str, status: str, source: str) -> None:
        nonlocal completed
        completed += 1
        if progress_callback is not None:
            try:
                progress_callback(completed, total, code, status, source)
            except Exception:
                pass

    for code in codes:
        if code in ann_map:
            report_progress(code, ann_map[code]["risk_status"], "cache")

    with futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 12))) as pool:
        future_map = {pool.submit(fetch_announcements, code, page_size): code for code in pending_codes}
        for fut in futures.as_completed(future_map):
            code = future_map[fut]
            try:
                classified = classify_announcement_risk(fut.result())
                status = classified["announcement_risk"]
                ann_map[code] = {
                    **classified,
                    "risk_status": status,
                    "announcement_check": "checked",
                    "announcement_risk_source": "current",
                }
                cache[code] = {
                    "status": status,
                    "keywords": classified.get("announcement_keywords") or [],
                    "titles": classified.get("announcement_titles") or [],
                    "checked_at": time.time(),
                }
                cache_changed = True
                report_progress(code, status, "current")
            except Exception:
                errors.append(code)
                cached = cache.get(code) or {}
                cached_status = cached.get("status")
                # A stale last-known avoid is still safer than silently
                # downgrading a known risk to unknown when the source fails.
                # TTL controls re-query skipping, not risk erasure.
                if cached_status == RISK_AVOID:
                    ann_map[code] = {
                        "announcement_risk": RISK_AVOID,
                        "risk_status": RISK_AVOID,
                        "announcement_keywords": cached.get("keywords") or [],
                        "announcement_titles": cached.get("titles") or [],
                        "announcement_check": "unavailable",
                        "announcement_risk_source": "last-known",
                    }
                else:
                    ann_map[code] = {
                        "announcement_risk": RISK_UNKNOWN,
                        "risk_status": RISK_UNKNOWN,
                        "announcement_keywords": [],
                        "announcement_titles": [],
                        "announcement_check": "unavailable",
                        "announcement_risk_source": "last-known" if cached_status else "none",
                        "last_known_risk": cached_status or "",
                    }
                report_progress(code, ann_map[code]["risk_status"], ann_map[code]["announcement_risk_source"])

    result["announcement_cached_count"] = len(codes) - len(pending_codes)
    result["announcement_requested_count"] = len(pending_codes)

    # Visible diagnostics share the checked status when their code is also a
    # visible candidate; otherwise they remain unknown without causing I/O.
    rows_to_update = list(rows)
    for row in result.get("trend_diagnostics") or []:
        if str(row.get("code")) in ann_map:
            rows_to_update.append(row)

    for row in rows_to_update:
        info = ann_map.get(str(row.get("code")), {
            "announcement_risk": RISK_UNKNOWN,
            "risk_status": RISK_UNKNOWN,
            "announcement_keywords": [],
            "announcement_titles": [],
            "announcement_check": "unavailable",
            "announcement_risk_source": "none",
        })
        row.update(info)
        status = _row_risk_status(row)
        if status == RISK_AVOID:
            row["risk"] = append_risk_text(str(row.get("risk") or "无"), "公告硬风险")
            if row.get("class") in ("A", "B"):
                row["class"] = "C"
        elif status == RISK_WATCH:
            row["risk"] = append_risk_text(str(row.get("risk") or "无"), "公告观察风险")
        elif status == RISK_UNKNOWN:
            row["risk"] = append_risk_text(str(row.get("risk") or "无"), "公告检查不可用")
    # 统一按代码索引的公告风险映射：所有模块（含状态机）从这里读取，
    # 不得各自重新查询或重新解析。缺失一律 unknown（fail-closed）。
    result["announcement_risk_map"] = {
        code: info.get("risk_status", RISK_UNKNOWN) for code, info in ann_map.items()
    }
    result["announcement_errors"] = sorted(set(errors))
    result["announcement_check_available"] = not errors
    result["announcement_unknown_codes"] = sorted({
        str(row.get("code"))
        for row in rows
        if _row_risk_status(row) == RISK_UNKNOWN
    })
    if risk_cache is None and cache_changed:
        _save_announcement_risk_cache(cache)
    return errors


def apply_announcement_pool_gates(result: Dict[str, Any]) -> None:
    """Apply fail-closed announcement gates after every screening run."""
    unknown_codes = {
        str(row.get("code"))
        for section in (
            "strict_ultra", "trend_observation", "strict_trend", "dual_pool", "dual_pool_raw",
            "pre_intersection", "capital_rank", "trend_diagnostics", "low_ultra", "low_trend", "watchlist",
        )
        for row in (result.get(section) or [])
        if _row_risk_status(row) == RISK_UNKNOWN
    }
    result["announcement_unknown_codes"] = sorted(
        set(result.get("announcement_unknown_codes") or []) | unknown_codes
    )
    if result.get("announcement_errors"):
        result["announcement_check_available"] = False

    # Keep the raw ultra pool visible for auditability. Unknown and avoid
    # statuses are not allowed to upgrade into a tradeable recommendation.
    result["trend_observation"] = [
        row for row in (result.get("trend_observation") or [])
        if _row_risk_status(row) != RISK_AVOID
    ]
    for section in ("strict_trend", "dual_pool", "capital_rank"):
        result[section] = [
            row for row in (result.get(section) or [])
            if _row_risk_status(row) not in {RISK_AVOID, RISK_UNKNOWN}
        ]
    for section in ("low_ultra", "low_trend"):
        for row in result.get(section) or []:
            status = _row_risk_status(row)
            if status == RISK_AVOID:
                row["risk"] = append_risk_text(str(row.get("risk") or "无"), "公告硬风险")
                row["class"] = "C"
            elif status == RISK_UNKNOWN:
                row["risk"] = append_risk_text(str(row.get("risk") or "无"), "公告检查不可用")
                row["class"] = "C"
    for row in result.get("trend_diagnostics") or []:
        status = _row_risk_status(row)
        if status == RISK_AVOID:
            row["upgrade_status"] = "公告avoid，禁止升级"
        elif status == RISK_UNKNOWN:
            row["upgrade_status"] = "公告unknown，数据不足，禁止升级"


def parse_k_rows(rows: List[Any]) -> List[Dict[str, float]]:
    out: List[Dict[str, float]] = []
    for p in rows:
        if isinstance(p, str):
            parts = p.split(",")
        else:
            parts = p
        if len(parts) < 6:
            continue
        out.append({
            "date": str(parts[0]),
            "open": float(parts[1]),
            "close": float(parts[2]),
            "high": float(parts[3]),
            "low": float(parts[4]),
            "vol": float(parts[5]),
        })
    return out


def _parse_sina_kline(data: Any) -> List[Dict[str, float]]:
    """Parse Sina K-line response: list of {day, open, high, low, close, volume}."""
    rows: List[Dict[str, float]] = []
    if not isinstance(data, list):
        return rows
    for item in data:
        try:
            rows.append({
                "date": str(item.get("day") or item.get("date") or "")[:10],
                "close": float(item["close"]),
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "vol": float(item.get("volume", 0)),
            })
        except (KeyError, ValueError, TypeError):
            continue
    return rows


def _parse_tencent_qfq_kline(data: Any, symbol: str) -> List[Dict[str, float]]:
    """Parse Tencent's qfqday array into the screening K-line shape."""
    body = ((data or {}).get("data") or {}).get(symbol) or {}
    return parse_k_rows(body.get("qfqday") or [])


# ── 腾讯日 K 失败熔断 ────────────────────────────────────────────────
# 腾讯日 K（web.ifzq.gtimg.cn）会返回 WAF 拦截页而不是 JSON：2026-09-26 实测在代理与直连下
# 都返回 waf.tencent.com/501page.html，同一时间腾讯实时行情（qt.gtimg.cn）正常，
# 属于接口级拦截而非网络不通。若不做熔断，一轮 76 只候选会逐只重试并叠加多路径失败，
# 把一次拦截放大成上百次请求。连续失败达阈值即暂停该主机一段时间，期间直接走新浪降级源。
TENCENT_KLINE_FAIL_STREAK_LIMIT = 3
TENCENT_KLINE_COOLDOWN_SECONDS = 600.0
_tencent_kline_fail_streak = 0
_tencent_kline_blocked_until = 0.0
_sina_kline_fallback_warned = False


def _tencent_kline_ready() -> bool:
    return time.monotonic() >= _tencent_kline_blocked_until


def _note_tencent_kline_result(ok: bool) -> None:
    global _tencent_kline_fail_streak, _tencent_kline_blocked_until
    if ok:
        _tencent_kline_fail_streak = 0
        _tencent_kline_blocked_until = 0.0
        return
    _tencent_kline_fail_streak += 1
    if _tencent_kline_fail_streak >= TENCENT_KLINE_FAIL_STREAK_LIMIT:
        _tencent_kline_fail_streak = 0
        _tencent_kline_blocked_until = time.monotonic() + TENCENT_KLINE_COOLDOWN_SECONDS
        MARKET_WARNINGS.append(
            f"腾讯日 K 连续失败 {TENCENT_KLINE_FAIL_STREAK_LIMIT} 次，暂停 "
            f"{int(TENCENT_KLINE_COOLDOWN_SECONDS)} 秒（实测为 WAF 拦截页，非网络不通）；"
            "期间日 K 由新浪降级源提供，前复权口径可能不一致。"
        )


def _note_sina_kline_fallback() -> None:
    """新浪降级的一次性 stderr 提示（报告内的逐轮标注见 kline_source_summary）。"""
    global _sina_kline_fallback_warned
    if _sina_kline_fallback_warned:
        return
    _sina_kline_fallback_warned = True
    print("[kline] Sina fallback in use (unadjusted, may miss today's bar)", file=sys.stderr)


# ── 日 K 降级：口径自检与逐轮标注 ────────────────────────────────────
# 旧实现只在第一次落到新浪时往报告里塞一条警告（_sina_kline_fallback_warned 一次性），
# 2026-09-28 实测：连续 15 轮走新浪、107 份报告里只有 1 份带警告，频率被严重低估。
# 现在改为按轮汇总：每轮出报告时结算一次，并标注有多少只与前复权基准不一致。
KLINE_MIN_BARS = 65
# 同一交易日收盘与前复权基准的偏差上限；超过即视为复权口径不一致
KLINE_QFQ_DEVIATION_LIMIT = 0.01
# 前复权基准：code → (最新交易日, 收盘)。由腾讯/东财两档的成功结果维护，
# 供降级源比对——不复权价比前复权价低 1.4%~2.7%（2026-09-28 实测），必须显式指出。
_kline_reference: Dict[str, Tuple[str, float]] = {}
_kline_fallback_codes: set = set()
_kline_mismatch_codes: set = set()


def _record_kline_reference(code: str, bars: List[Dict[str, float]]) -> None:
    """用成功的前复权结果更新口径基准。"""
    if bars:
        _kline_reference[str(code)] = (str(bars[-1].get("date") or ""), float(bars[-1].get("close") or 0.0))


def _note_sina_fallback_code(code: str, bars: List[Dict[str, float]]) -> None:
    """登记一只走新浪降级的个股，并和基准比对日期/口径（用于逐轮标注）。"""
    _kline_fallback_codes.add(str(code))
    reference = _kline_reference.get(str(code))
    if not reference or not bars:
        return
    ref_date, ref_close = reference
    last = bars[-1]
    last_date = str(last.get("date") or "")
    last_close = float(last.get("close") or 0.0)
    date_mismatch = bool(ref_date) and last_date != ref_date
    deviation = abs(last_close / ref_close - 1) if ref_close else 0.0
    if date_mismatch or deviation > KLINE_QFQ_DEVIATION_LIMIT:
        _kline_mismatch_codes.add(str(code))


KLINE_SOURCE_LABELS = {
    "tencent_qfq": "腾讯前复权日K",
    "sina_daily": "新浪日K(可能不复权)",
    "eastmoney_qfq": "东财前复权日K",
    "local_qfq_snapshot": "本地前复权历史 + 盘中日K",
}


def kline_source_summary(enriched: List[Enriched]) -> str:
    """按本轮实际用到的日 K 来源生成报告标签，并逐轮结算降级标注。

    2026-09-26 修正：原先写死“腾讯/东方财富日K”，但腾讯被 WAF 拦截时会整轮降级到新浪、
    东财日 K 又已下线，写死的来源会与实际不符，掩盖均线口径变化。
    2026-09-28 追加：降级警告改为**逐轮**输出（旧实现每进程只报一次，导致 15 轮降级里
    只有 1 份报告带警告），并点名有多少只与前复权基准的日期/收盘不一致。
    """
    seen: List[str] = []
    for e in enriched:
        source = getattr(e, "k_source", "") or ""
        if source and source not in seen:
            seen.append(source)
    fallback_count = len(_kline_fallback_codes)
    if fallback_count:
        mismatch = len(_kline_mismatch_codes)
        detail = (
            f"，其中 {mismatch} 只与前复权基准的日期或收盘不一致"
            f"（偏差>{KLINE_QFQ_DEVIATION_LIMIT * 100:.0f}%；均线类判据不可比）"
            if mismatch else ""
        )
        MARKET_WARNINGS.append(
            f"日K降级：本轮 {fallback_count} 只来自新浪（不复权、可能缺当日 bar）{detail}；"
            "均线与趋势确认池口径需按 source 字段复核，勿与本轮之外的数据直接比较。"
        )
    _kline_fallback_codes.clear()
    _kline_mismatch_codes.clear()
    if not seen:
        return "日K来源未记录"
    return " + ".join(KLINE_SOURCE_LABELS.get(s, s) for s in seen)


def fetch_kline(code: str, limit: int = 90) -> Tuple[List[Dict[str, float]], str]:
    """取前复权日 K：腾讯（主）→ 东财（备，独立厂商）→ 新浪（末档，不复权，逐轮标注）。

    三档都要求根数达标；前两档成功即登记口径基准，新浪命中时与该基准比对日期与收盘，
    不一致的个股计入 _kline_mismatch_codes，由 kline_source_summary 逐轮报出，
    避免不复权数据静默进入均线类判据（超短池 adj_close>ma5、趋势确认池全部均线条件）。
    """
    min_bars = min(KLINE_MIN_BARS, limit)
    # 1. 腾讯 qfq daily bars（主源，多主机故障转移 + 失败熔断）。
    if _tencent_kline_ready():
        normalized = str(code).strip().lower()
        symbol = normalized if normalized.startswith(("sh", "sz")) else ("sh" if normalized.startswith(("6", "9")) else "sz") + normalized
        all_hosts_failed = True
        for url in _rank_urls(TENCENT_KLINE_URLS):
            try:
                data = fetch_json(url, {
                    "param": f"{symbol},day,,,{limit},qfq",
                }, timeout=5, retries=1)
            except Exception:
                _mark_host_failed(url)
                continue
            all_hosts_failed = False
            try:
                parsed = _parse_tencent_qfq_kline(data, symbol)
            except (AttributeError, TypeError, ValueError):
                # 上游形状异常（拦截页/结构变更）按该主机失败处理，继续下一档，不要整只崩掉
                parsed = []
            if len(parsed) >= min_bars:
                _mark_host_ok(url)
                _note_tencent_kline_result(True)
                _record_kline_reference(code, parsed)
                return parsed, "tencent_qfq"
            _mark_host_failed(url)
        # 全部主机不可达/被拦才计入熔断；主机可达但样本不足（如次新股）不算故障
        _note_tencent_kline_result(True if not all_hosts_failed else False)
    # 2. 东财 push2his 前复权（并列备源，与腾讯非同厂商）。列序与腾讯 qfqday 前 6 列一致，
    #    因此共用 parse_k_rows。2026-09-25 该路径曾被断而停用，09-28 复测恢复。
    # 每只股票最多试两个东财主机，每个主机只走一条路径且不重试。
    for url in _rank_urls(EM_KLINE_URLS)[:2]:
        try:
            with _BudgetCategoryScope("kline"):
                data = fetch_json(url, {
                    "secid": secid_for(code),
                    "klt": 101,          # 日线
                    "fqt": 1,            # 前复权
                    "lmt": limit,
                    "end": "20500101",
                    "fields1": EM_KLINE_FIELDS1,
                    "fields2": EM_KLINE_FIELDS2,
                }, timeout=5, max_routes=1)
        except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded):
            break
        except Exception:
            _mark_host_failed(url)
            continue
        # 形状容错：非预期结构（列表/文案/WAF 页）按该主机失败处理，继续下沉，不要整只崩掉
        try:
            body = data.get("data") if isinstance(data, dict) else None
            klines = body.get("klines") if isinstance(body, dict) else None
            parsed = parse_k_rows(klines) if isinstance(klines, list) else []
        except (AttributeError, TypeError, ValueError):
            parsed = []
        if len(parsed) >= min_bars:
            _mark_host_ok(url)
            _record_kline_reference(code, parsed)
            return parsed, "eastmoney_qfq"
        _mark_host_failed(url)
    # 3. 新浪（末档；该端点返回不复权历史价、且可能缺当日 bar，前复权均线会出现口径跳变）。
    try:
        symbol = ("sh" if code.startswith("6") else "sz") + code
        data = fetch_json(SINA_KLINE_URL, {
            "symbol": symbol, "scale": 240, "ma": "no", "datalen": limit,
        }, timeout=5, retries=1)
        parsed = _parse_sina_kline(data)
        if len(parsed) >= min_bars:
            _note_sina_kline_fallback()
            _note_sina_fallback_code(code, parsed)
            return parsed, "sina_daily"
    except Exception:
        pass
    raise RuntimeError(f"all kline sources failed for {code}")


def enrich(
    row: Dict[str, Any],
    fetch_kline_fn: Optional[Callable[..., Tuple[List[Dict[str, float]], str]]] = None,
    snapshot_kline_fn: Optional[Callable[..., Tuple[List[Dict[str, float]], str]]] = None,
) -> Optional[Enriched]:
    r = normalize_row(row)
    rows, source = (
        snapshot_kline_fn(r) if snapshot_kline_fn else (fetch_kline_fn or fetch_kline)(r["code"], 90)
    )
    return enrich_with_kline(r, rows, source)


def enrich_with_kline(r, rows, source) -> Optional[Enriched]:
    if len(rows) < 65:
        return None
    closes = [x["close"] for x in rows]
    highs = [x["high"] for x in rows]
    lows = [x["low"] for x in rows]
    vols = [x["vol"] for x in rows]
    ma5 = avg(closes[-5:])
    ma10 = avg(closes[-10:])
    ma20 = avg(closes[-20:])
    prev_ma5 = avg(closes[-6:-1])
    prev_ma10 = avg(closes[-11:-1])
    prev_ma20 = avg(closes[-21:-1])
    latest = closes[-1]
    high_chg = (r["high"] / r["prev_close"] - 1) * 100 if r["prev_close"] else float("nan")
    high_pull = max(0.0, high_chg - r["change"]) if is_number(high_chg) else float("nan")
    vwap = r["amount"] / (r["volume"] * 100) if r["volume"] else float("nan")
    vwap_state = "均价线上方" if is_number(vwap) and r["price"] >= vwap else ("均价线下方" if is_number(vwap) else "无法验证")
    prior_high = highs[-2] if len(highs) >= 2 else float("nan")
    prior_low = lows[-2] if len(lows) >= 2 else float("nan")
    price_above_vwap = is_number(vwap) and r["price"] >= vwap
    return Enriched(
        code=r["code"], name=r["name"], price=r["price"], change=r["change"], turnover=r["turnover"],
        amount=r["amount"], volume_ratio=r["volume_ratio"], high=r["high"], low=r["low"], open=r["open"],
        prev_close=r["prev_close"], total_mv=r["total_mv"], float_mv=r["float_mv"], industry=r["industry"],
        timestamp=r["timestamp"], volume=r["volume"], kdate=rows[-1]["date"], k_source=source, adj_close=latest,
        ma5=ma5, ma10=ma10, ma20=ma20, prev_ma5=prev_ma5, prev_ma10=prev_ma10, prev_ma20=prev_ma20,
        five_ret=latest / closes[-6] - 1 if len(closes) >= 6 and closes[-6] else float("nan"),
        dist60=max(highs[-60:]) / latest - 1 if latest else float("nan"),
        ma20_dist=r["price"] / ma20 - 1 if ma20 else float("nan"),
        high_pull=high_pull,
        cur_to_high=r["high"] / r["price"] - 1 if r["price"] else float("nan"),
        # 现价在当日区间的位置：0%=当日最低，100%=当日最高。只标注、不做门槛，
        # 用于把"是不是买在半山腰"变成可见数字（2026-09-26 加入）。
        range_pct=(
            (r["price"] - r["low"]) / (r["high"] - r["low"]) * 100
            if r["high"] > r["low"] else float("nan")
        ),
        vol_vs_avg5=r["volume"] / avg(vols[-6:-1]) if avg(vols[-6:-1]) else float("nan"),
        vwap=vwap,
        vwap_state=vwap_state,
        prior_high=prior_high,
        prior_low=prior_low,
        main_net=r.get("main_net", 0), main_pct=r.get("main_pct", 0),
        super_net=r.get("super_net", 0), super_pct=r.get("super_pct", 0),
        big_net=r.get("big_net", 0), big_pct=r.get("big_pct", 0),
        mid_net=r.get("mid_net", 0), mid_pct=r.get("mid_pct", 0),
        small_net=r.get("small_net", 0), small_pct=r.get("small_pct", 0),
        price_above_vwap=price_above_vwap,
        buy_ratio=round((100.0 + float(r.get("main_pct", 0))) / max(1.0, 100.0 - float(r.get("main_pct", 0))), 2) if is_number(r.get("main_pct")) else float("nan"),
    )


def sector_stats(
    rows: List[Dict[str, Any]],
    breadth: Optional[Dict[str, Any]] = None,
    boards: Any = (BOARD_MAIN,),
) -> Dict[str, Dict[str, Any]]:
    """行业统计。

    口径（2026-09-30 起）：
    - **行业上涨比例、平均涨幅**（``adv`` / ``sum`` / ``n``）继续用全市场 A 股背景，
      只按行业聚合，不随交易板范围变化；
    - **行业强势股数量**（``strong``）只统计**本轮所选交易板**内的股票，因此同行业
      可以跨主板、创业板、科创板形成共振；默认只选主板时与历史口径逐值一致。
    - 注意：``resonance_cfg["main_board_prefixes"]`` **不在这里使用**——它仍服务于
      `market_summary` 的「主板涨停／跌停」统计，两个用途必须分开（否则扩大交易板
      范围会悄悄改变"主板涨跌停"的分母）。
    """
    resonance_cfg = SCREENING_CONFIG["resonance"]
    selected = set(normalize_boards(boards))
    stats: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"n": 0, "adv": 0, "strong": 0, "sum": 0.0})
    for row in rows:
        if not is_a_share_row(row) or not is_number(row.get("f3")):
            continue
        sec = row.get("f100") or "-"
        stats[sec]["n"] += 1
        stats[sec]["sum"] += row.get("f3") or 0.0
        if row.get("f3", 0) > 0:
            stats[sec]["adv"] += 1
        if (
            board_of(row.get("f12")) in selected
            and row.get("f3", 0) >= float(resonance_cfg["strong_change_min_inclusive"])
            and is_number(row.get("f6")) and row.get("f6") >= float(resonance_cfg["strong_amount_min_inclusive"])
        ):
            stats[sec]["strong"] += 1
    quality = breadth or {}
    stats["__meta__"] = {
        "resonance_usable": bool(quality.get("resonance_usable", True)),
        "quality_reason": quality.get("quality_reason", ""),
        "strong_scope_boards": list(selected),
    }
    return stats


def has_resonance(e: Enriched, stats: Dict[str, Dict[str, Any]]) -> bool:
    resonance_cfg = SCREENING_CONFIG["resonance"]
    meta = stats.get("__meta__") or {}
    if not meta.get("resonance_usable", True):
        return False
    sec = stats.get(e.industry) or {}
    if sec.get("strong", 0) < int(resonance_cfg["strong_candidates_min"]):
        return False
    # Also require sector-wide bullish: either ≥30% of stocks advancing,
    # or the sector's average change is positive.  This prevents a bearish
    # sector (e.g. 18↑/162↓) from passing resonance on the strength of a
    # couple of outliers.
    n = sec.get("n", 0)
    adv = sec.get("adv", 0)
    avg_change = sec.get("sum", 0) / n if n > 0 else 0.0
    adv_ratio = adv / n if n > 0 else 0.0
    return (
        adv_ratio >= float(resonance_cfg["advancing_ratio_min_inclusive"])
        or avg_change > float(resonance_cfg["average_change_min_exclusive"])
    )


def strict_ultra(e: Enriched) -> bool:
    cfg = SCREENING_CONFIG["strict_ultra"]
    return (
        is_number(e.volume_ratio)
        and float(cfg["price_min_inclusive"]) <= e.price <= float(cfg["price_max_inclusive"])
        and e.float_mv < float(cfg["float_mv_max_exclusive"])
        and e.turnover > float(cfg["turnover_min_exclusive"])
        and e.volume_ratio > float(cfg["volume_ratio_min_exclusive"])
        and e.amount > float(cfg["amount_min_exclusive"])
        and float(cfg["change_min_inclusive"]) <= e.change <= float(cfg["change_max_inclusive"])
        and e.adj_close > e.ma5
        and e.five_ret <= float(cfg["five_ret_max_inclusive"])
        and e.cur_to_high <= float(cfg["cur_to_high_max_inclusive"])
    )


def strict_trend(e: Enriched) -> bool:
    cfg = SCREENING_CONFIG["strict_trend"]
    return (
        float(cfg["price_min_inclusive"]) <= e.price <= float(cfg["price_max_inclusive"])
        and float(cfg["float_mv_min_inclusive"]) <= e.float_mv <= float(cfg["float_mv_max_inclusive"])
        and e.price > e.ma5 and e.price > e.ma10 and e.price > e.ma20 and e.ma20 > e.prev_ma20
        and e.dist60 <= float(cfg["dist60_max_inclusive"])
        and float(cfg["turnover_min_inclusive"]) <= e.turnover <= float(cfg["turnover_max_inclusive"])
        and e.vol_vs_avg5 <= float(cfg["vol_vs_avg5_max_inclusive"])
        and float(cfg["change_min_inclusive"]) <= e.change <= float(cfg["change_max_inclusive"])
        and e.five_ret <= float(cfg["five_ret_max_inclusive"])
    )


def trend_confirm_relaxed(e: Enriched) -> bool:
    """趋势确认的质量条件（不含价格区间/流通市值）。

    超短池已约束价格 5–30 与流通市值上限，趋势侧复检价格区间属冗余且会
    错误排除哈药(~5.8)等低价强势股。交集状态机用此判定"正式交集"，与
    strict_trend 相比只去掉价格区间、流通市值两项。
    """
    cfg = SCREENING_CONFIG["strict_trend"]
    return (
        e.price > e.ma5 and e.price > e.ma10 and e.price > e.ma20
        and e.ma20 > e.prev_ma20
        and float(cfg["change_min_inclusive"]) <= e.change <= float(cfg["change_max_inclusive"])
        and e.five_ret <= float(cfg["five_ret_max_inclusive"])
        and e.dist60 <= float(cfg["dist60_max_inclusive"])
        and float(cfg["turnover_min_inclusive"]) <= e.turnover <= float(cfg["turnover_max_inclusive"])
        and e.amount > float(cfg["amount_min_exclusive"])
        and e.vol_vs_avg5 <= float(cfg["vol_vs_avg5_max_inclusive"])
    )


def _trend_quality_checks(e: Enriched) -> List[tuple]:
    """趋势质量条件清单（不含价格区间/流通市值），供准交集"差一项"判定。"""
    cfg = SCREENING_CONFIG["strict_trend"]
    return [
        ("价格相对MA5", e.price > e.ma5),
        ("价格相对MA10", e.price > e.ma10),
        ("价格相对MA20", e.price > e.ma20),
        ("MA20斜率", e.ma20 > e.prev_ma20),
        ("当日涨幅", float(cfg["change_min_inclusive"]) <= e.change <= float(cfg["change_max_inclusive"])),
        ("5日涨幅", e.five_ret <= float(cfg["five_ret_max_inclusive"])),
        ("距60日高点", e.dist60 <= float(cfg["dist60_max_inclusive"])),
        ("换手率", float(cfg["turnover_min_inclusive"]) <= e.turnover <= float(cfg["turnover_max_inclusive"])),
        ("成交额", e.amount > float(cfg["amount_min_exclusive"])),
        ("量能相对5日", e.vol_vs_avg5 <= float(cfg["vol_vs_avg5_max_inclusive"])),
    ]


def trend_observation(e: Enriched) -> bool:
    """Identify intact/recovering trends without diluting trend confirmation.

    This pool deliberately admits modest red-to-green repair days, but it
    retains the MA20 trend, liquidity and overheating safeguards.  Strict
    confirmation remains a separate, unchanged rule and is promoted into this
    pool so that confirmation is always an upgrade rather than a parallel
    classification.
    """
    if strict_trend(e):
        return True
    cfg = SCREENING_CONFIG["trend_observation"]
    return (
        float(cfg["price_min_inclusive"]) <= e.price <= float(cfg["price_max_inclusive"])
        and float(cfg["float_mv_min_inclusive"]) <= e.float_mv <= float(cfg["float_mv_max_inclusive"])
        and e.amount > float(cfg["amount_min_exclusive"])
        and e.price >= e.ma20
        and e.ma20 > e.prev_ma20
        and e.price >= e.ma5 * float(cfg["price_ma5_min_multiplier"])
        and e.ma5 >= e.ma10 * float(cfg["ma5_ma10_min_multiplier"])
        and float(cfg["change_min_inclusive"]) <= e.change <= float(cfg["change_max_inclusive"])
        and float(cfg["turnover_min_inclusive"]) <= e.turnover <= float(cfg["turnover_max_inclusive"])
        and e.vol_vs_avg5 <= float(cfg["vol_vs_avg5_max_inclusive"])
        and e.five_ret <= float(cfg["five_ret_max_inclusive"])
        and e.dist60 <= float(cfg["dist60_max_inclusive"])
    )


def trend_condition_diagnosis(e: Enriched, stats: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Explain every strict confirmation condition for an ultra candidate."""
    strict_cfg = SCREENING_CONFIG["strict_trend"]
    observation_cfg = SCREENING_CONFIG["trend_observation"]
    checks = [
        ("价格区间", float(strict_cfg["price_min_inclusive"]) <= e.price <= float(strict_cfg["price_max_inclusive"])),
        ("流通市值", float(strict_cfg["float_mv_min_inclusive"]) <= e.float_mv <= float(strict_cfg["float_mv_max_inclusive"])),
        ("价格相对MA5", e.price > e.ma5),
        ("价格相对MA10", e.price > e.ma10),
        ("价格相对MA20", e.price > e.ma20),
        ("MA20斜率", e.ma20 > e.prev_ma20),
        ("当日涨幅", float(strict_cfg["change_min_inclusive"]) <= e.change <= float(strict_cfg["change_max_inclusive"])),
        ("5日涨幅", e.five_ret <= float(strict_cfg["five_ret_max_inclusive"])),
        ("距60日高点", e.dist60 <= float(strict_cfg["dist60_max_inclusive"])),
        ("换手率", float(strict_cfg["turnover_min_inclusive"]) <= e.turnover <= float(strict_cfg["turnover_max_inclusive"])),
        ("成交额", e.amount > float(strict_cfg["amount_min_exclusive"])),
        ("量能相对5日", e.vol_vs_avg5 <= float(strict_cfg["vol_vs_avg5_max_inclusive"])),
    ]
    failures = [name for name, passed in checks if not passed]
    observation_checks = [
        ("价格区间", float(observation_cfg["price_min_inclusive"]) <= e.price <= float(observation_cfg["price_max_inclusive"])),
        ("流通市值", float(observation_cfg["float_mv_min_inclusive"]) <= e.float_mv <= float(observation_cfg["float_mv_max_inclusive"])),
        ("成交额", e.amount > float(observation_cfg["amount_min_exclusive"])),
        ("价格相对MA20", e.price >= e.ma20),
        ("MA20斜率", e.ma20 > e.prev_ma20),
        (
            "MA5/MA10未明显转弱",
            e.price >= e.ma5 * float(observation_cfg["price_ma5_min_multiplier"])
            and e.ma5 >= e.ma10 * float(observation_cfg["ma5_ma10_min_multiplier"]),
        ),
        (
            "当日涨幅",
            float(observation_cfg["change_min_inclusive"]) <= e.change <= float(observation_cfg["change_max_inclusive"]),
        ),
        (
            "换手率",
            float(observation_cfg["turnover_min_inclusive"]) <= e.turnover <= float(observation_cfg["turnover_max_inclusive"]),
        ),
        ("量能相对5日", e.vol_vs_avg5 <= float(observation_cfg["vol_vs_avg5_max_inclusive"])),
        ("5日涨幅", e.five_ret <= float(observation_cfg["five_ret_max_inclusive"])),
        ("距60日高点", e.dist60 <= float(observation_cfg["dist60_max_inclusive"])),
    ]
    observation_failures = [name for name, passed in observation_checks if not passed]
    # Strict confirmation is explicitly an upgrade of observation.  Keep that
    # invariant even where the observation rule uses a separate MA5/MA10
    # repair guard that the stricter confirmation rule does not need.
    if strict_trend(e):
        observation_failures = []
    quality = (stats or {}).get("__meta__") or {}
    if stats is None:
        sector_condition = "未计算"
    elif not quality.get("resonance_usable", True):
        sector_condition = "数据质量降级，不参与加分"
    else:
        sector_condition = "板块共振" if has_resonance(e, stats) else "板块未共振"
    return {
        **asdict(e),
        "ma_state": "MA5/10/20上方" if e.price > e.ma5 and e.price > e.ma10 and e.price > e.ma20 else "均线未全部站上",
        "ma20_slope": "上行" if e.ma20 > e.prev_ma20 else "未上行",
        "day_change": pct(e.change),
        "five_day": pct(e.five_ret * 100),
        "dist60": pct(e.dist60 * 100),
        "turnover_amount": f"{e.turnover:.2f}% / {amount_yi(e.amount)}",
        "sector_condition": sector_condition,
        "first_failure": failures[0] if failures else "无",
        "all_failures": "、".join(failures) if failures else "无",
        "near_match": len(failures) == 1,
        "observation_first_failure": observation_failures[0] if observation_failures else "无",
        "observation_all_failures": "、".join(observation_failures) if observation_failures else "无",
        "trend_observation": not observation_failures,
        "trend_confirmation": not failures,
        "upgrade_status": "趋势确认" if not failures else ("趋势观察" if not observation_failures else "未进入趋势观察"),
    }


def low_ultra_class(e: Enriched, stats: Dict[str, Dict[str, Any]], after_1420: bool) -> Tuple[str, List[str], float]:
    cfg = SCREENING_CONFIG["low_ultra"]
    resonance = has_resonance(e, stats)
    tags: List[str] = []
    if e.high_pull <= float(cfg["tag_high_pull_max_inclusive"]):
        tags.append("追高风险")
    if e.high_pull > float(cfg["tag_high_pull_risk_max_exclusive"]):
        tags.append("冲高回落风险")
    if e.change > float(cfg["tag_tail_change_min_exclusive"]) and after_1420:
        tags.append("尾盘追高风险")
    if (
        e.turnover > float(cfg["stagnation_turnover_min_exclusive"])
        and e.amount > float(cfg["stagnation_amount_min_exclusive"])
        and e.change < float(cfg["stagnation_change_max_exclusive"])
    ):
        tags.append("巨量滞涨")
    if e.vwap_state == "均价线下方":
        tags.append("均价线下方")
    if not resonance:
        tags.append("板块共振不足")
    hard_c = (
        e.change > float(cfg["hard_change_max_exclusive"])
        or e.turnover > float(cfg["hard_turnover_max_exclusive"])
        or e.volume_ratio > float(cfg["hard_volume_ratio_max_exclusive"])
        or "巨量滞涨" in tags
        or e.vwap_state == "均价线下方"
    )
    if hard_c:
        cls = "C"
    elif (
        float(cfg["a_change_min_inclusive"]) <= e.change <= float(cfg["a_change_max_inclusive"])
        and float(cfg["a_turnover_min_inclusive"]) <= e.turnover <= float(cfg["a_turnover_max_inclusive"])
        and float(cfg["a_volume_ratio_min_inclusive"]) <= e.volume_ratio <= float(cfg["a_volume_ratio_max_inclusive"])
        and e.amount > float(cfg["a_amount_min_exclusive"])
        and e.price > e.ma5
        and e.high_pull <= float(cfg["a_high_pull_max_inclusive"])
        and e.vwap_state == "均价线上方"
        and resonance
    ):
        cls = "A"
    elif (
        float(cfg["b_change_min_inclusive"]) <= e.change <= float(cfg["b_change_max_inclusive"])
        and e.turnover <= float(cfg["b_turnover_max_inclusive"])
        and e.volume_ratio <= float(cfg["b_volume_ratio_max_inclusive"])
        and e.price > e.ma5
    ):
        cls = "B"
    else:
        cls = "C"
    score = 0.0
    score += max(0, float(cfg["score_change_max"]) - abs(e.change - float(cfg["score_change_target"])) * float(cfg["score_change_scale"]))
    score += max(0, float(cfg["score_turnover_max"]) - abs(e.turnover - float(cfg["score_turnover_target"])) * float(cfg["score_turnover_scale"]))
    score += float(cfg["score_amount_good_points"]) if float(cfg["score_amount_good_min_inclusive"]) <= e.amount <= float(cfg["score_amount_good_max_inclusive"]) else float(cfg["score_amount_other_points"])
    score += float(cfg["score_vwap_points"]) if e.vwap_state == "均价线上方" else 0
    score += float(cfg["score_high_pull_good_points"]) if e.high_pull <= float(cfg["score_high_pull_good_max_inclusive"]) else float(cfg["score_high_pull_other_points"])
    score += float(cfg["score_resonance_points"]) if resonance else 0
    score += float(cfg["score_ma5_good_points"]) if e.price > e.ma5 and e.price / e.ma5 - 1 <= float(cfg["score_ma5_distance_max_inclusive"]) else float(cfg["score_ma5_other_points"])
    return cls, tags, round(score, 1)


def low_trend_class(e: Enriched, stats: Dict[str, Dict[str, Any]], after_1420: bool) -> Tuple[str, List[str], float]:
    cfg = SCREENING_CONFIG["low_trend"]
    resonance = has_resonance(e, stats)
    tags: List[str] = []
    if e.change > float(cfg["tag_hold_change_min_exclusive"]):
        tags.append("持仓区/止盈区")
    elif e.change > float(cfg["tag_observation_change_min_exclusive"]):
        tags.append("趋势观察池")
    if e.high_pull <= float(cfg["tag_high_pull_max_inclusive"]):
        tags.append("追高风险")
    if after_1420 and e.change > float(cfg["tag_tail_change_min_exclusive"]):
        tags.append("尾盘追高风险")
    if e.vwap_state == "均价线下方":
        tags.append("放量滞涨风险")
    if not resonance:
        tags.append("板块共振不足")
    base = (
        e.price > e.ma5 and e.price > e.ma10 and e.price > e.ma20
        and e.ma5 > e.prev_ma5 and e.ma10 >= e.prev_ma10
        and e.amount > float(cfg["base_amount_min_exclusive"])
    )
    hard_c = (
        e.change > float(cfg["hard_change_max_exclusive"])
        or e.turnover > float(cfg["hard_turnover_max_exclusive"])
        or e.ma20_dist > float(cfg["hard_ma20_dist_max_exclusive"])
        or e.five_ret > float(cfg["hard_five_ret_max_inclusive"])
    )
    if hard_c:
        cls = "C"
    elif (
        base
        and float(cfg["a_change_min_inclusive"]) <= e.change <= float(cfg["a_change_max_inclusive"])
        and float(cfg["a_turnover_min_inclusive"]) <= e.turnover <= float(cfg["a_turnover_max_inclusive"])
        and e.high_pull > float(cfg["a_high_pull_min_exclusive"])
        and "尾盘追高风险" not in tags
        and resonance
    ):
        cls = "A"
    elif (
        base
        and float(cfg["b_change_min_inclusive"]) <= e.change <= float(cfg["b_change_max_inclusive"])
        and e.turnover <= float(cfg["b_turnover_max_inclusive"])
    ):
        cls = "B"
    else:
        cls = "C"
    score = 0.0
    score += max(0, float(cfg["score_change_max"]) - abs(e.change - float(cfg["score_change_target"])) * float(cfg["score_change_scale"]))
    score += float(cfg["score_turnover_good_points"]) if float(cfg["score_turnover_min_inclusive"]) <= e.turnover <= float(cfg["score_turnover_max_inclusive"]) else float(cfg["score_turnover_other_points"])
    score += float(cfg["score_amount_good_points"]) if float(cfg["score_amount_good_min_inclusive"]) <= e.amount <= float(cfg["score_amount_good_max_inclusive"]) else float(cfg["score_amount_other_points"])
    score += float(cfg["score_slope_good_points"]) if e.ma5 > e.prev_ma5 and e.ma10 >= e.prev_ma10 else float(cfg["score_slope_other_points"])
    score += max(0, float(cfg["score_ma20_max_points"]) - e.ma20_dist * float(cfg["score_ma20_scale"]))
    score += float(cfg["score_resonance_points"]) if resonance else 0
    score += float(cfg["score_high_pull_good_points"]) if e.high_pull <= float(cfg["score_high_pull_good_max_inclusive"]) else float(cfg["score_high_pull_other_points"])
    return cls, tags, round(score, 1)


def low_ultra_output_eligible(e: Enriched, cls: str) -> bool:
    """低吸超短报表保留条件，供 CLI 与实时引擎共用。"""
    cfg = SCREENING_CONFIG["low_ultra"]
    return cls != "C" or (
        e.change >= float(cfg["output_change_min_inclusive"])
        and (
            e.turnover > float(cfg["hard_turnover_max_exclusive"])
            or e.change > float(cfg["hard_change_max_exclusive"])
            or e.volume_ratio > float(cfg["hard_volume_ratio_max_exclusive"])
        )
    )


def low_trend_output_eligible(e: Enriched, cls: str) -> bool:
    """低吸趋势报表保留条件，供 CLI 与实时引擎共用。"""
    cfg = SCREENING_CONFIG["low_trend"]
    return cls != "C" or (
        e.change >= float(cfg["output_change_min_inclusive"])
        and (
            e.change > float(cfg["hard_change_max_exclusive"])
            or e.turnover > float(cfg["hard_turnover_max_exclusive"])
            or e.ma20_dist > float(cfg["hard_ma20_dist_max_exclusive"])
        )
    )


def low_ultra_sort_key(row: Dict[str, Any]) -> Tuple[Any, ...]:
    cfg = SCREENING_CONFIG["low_ultra"]
    return (
        {"A": 0, "B": 1, "C": 2}.get(row["class"], 99),
        -row["score"],
        abs(row["change"] - float(cfg["score_change_target"])),
    )


def low_trend_sort_key(row: Dict[str, Any]) -> Tuple[Any, ...]:
    cfg = SCREENING_CONFIG["low_trend"]
    return (
        {"A": 0, "B": 1, "C": 2}.get(row["class"], 99),
        -row["score"],
        abs(row["change"] - float(cfg["score_change_target"])),
    )


def is_after_tail_risk(timestamp: datetime) -> bool:
    """判断是否进入执行配置登记的尾盘风控时段。"""
    start = EXECUTION_CONFIG["time_windows"]["tail_risk"]["start"]
    return timestamp.hour * 60 + timestamp.minute >= hhmm_to_minutes(start)


def _should_exclude_from_low_absorb(
    e: "Enriched", flow_history: Dict[str, List[Dict[str, Any]]]
) -> Tuple[bool, str]:
    """框架教训落地：硬黑名单 + 高位派发降权。返回 (是否排除, 原因)。

    进入筛选轮时（round_series_date 已设置）快照不足会用东财分钟序列核验；否则只按快照判断。
    """
    exclusion_cfg = RISK_CONFIG["low_absorb_exclusion"]
    # 硬黑名单：框架明确记载的教训案例
    if e.code in HARD_BLACKLIST:
        return True, HARD_BLACKLIST[e.code]
    # 软降权：5日累计涨幅≥12% + 近3+次快照主力净占比持续≤0 → 高位派发信号
    if (
        e.five_ret >= float(exclusion_cfg["five_day_return_min_ratio"])
        and e.main_pct <= float(exclusion_cfg["main_pct_max_inclusive"])
    ):
        lookback = int(exclusion_cfg["history_lookback_snapshots"])
        need = int(exclusion_cfg["negative_main_snapshots_min"])
        hist = (flow_history or {}).get(e.code) or []
        if len(hist) >= lookback:
            neg_count = sum(1 for h in hist[-lookback:] if h.get("main_net", 0) <= 0)
        else:
            # 2026-09-26：快照不足时用分钟序列等间隔采样核验（口径对齐：数累计值是否为负）；
            # 仍无法核验则只记数，不改变"不排除"的既有行为，并在报告里提示待核验。
            neg_count = None
            date = round_series_date()
            if date:
                neg_count = flow_negative_samples_from_minutes(
                    _flow_minute_series_for(e.code, date), lookback
                )
            if neg_count is None:
                _note_low_absorb_unverified()
                return False, ""
        if neg_count >= need:
            return True, (
                f"高位派发降权：5日涨{e.five_ret*100:.1f}%+"
                f"近{lookback}期{neg_count}期主力净额≤0"
            )
    return False, ""


# ── 低开洗盘模块（低开≥2% + 高于昨收 + 均价线上 + 当日/20日主力净流入为正）──
def fetch_daily_main_flow_history(
    code: str, expected_date: str, *, allow_request: bool = True, deadline: Optional[float] = None
) -> Dict[str, Any]:
    """Fetch 20 completed daily main-flow bars preceding the current market date.

    Intraday cumulative snapshots are deliberately not accepted here. The
    current session is checked separately from ``e.main_net``.
    """
    code = str(code or "")
    expected_date = str(expected_date or "")[:10]
    try:
        datetime.strptime(expected_date, "%Y-%m-%d")
    except ValueError:
        return {"status": "unavailable", "sessions": 0, "persistent_net": None}
    cache_key = (code, expected_date)
    now = time.time()
    with _LOW_OPEN_DAILY_FLOW_CACHE_LOCK:
        cached = _LOW_OPEN_DAILY_FLOW_CACHE.get(cache_key)
        if cached:
            ttl = LOW_OPEN_DAILY_FLOW_CACHE_SECONDS if cached[1].get("status") == "complete" else 120
            if now - cached[0] <= ttl:
                return {**cached[1], "_request_made": False}
    if not allow_request:
        return {"status": "unavailable", "sessions": 0, "persistent_net": None,
                "reason": "本轮历史资金查询额度已用完", "_request_made": False}

    global _LOW_OPEN_DAILY_FLOW_DEGRADED_UNTIL, _LOW_OPEN_DAILY_FLOW_DEGRADED_REASON
    mono_now = time.monotonic()
    with _LOW_OPEN_DAILY_FLOW_CACHE_LOCK:
        if mono_now < _LOW_OPEN_DAILY_FLOW_DEGRADED_UNTIL:
            return {
                "status": "unavailable",
                "sessions": 0,
                "persistent_net": None,
                "reason": _LOW_OPEN_DAILY_FLOW_DEGRADED_REASON or "20日日频资金端点短时降级中",
                "_request_made": False,
            }

    params = {
        "secid": secid_for(code),
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f56",
        "klt": "101",
        "lmt": str(LOW_OPEN_DAILY_FLOW_SESSIONS + 20),
        "beg": "0",
        "end": "20500101",
    }
    last_error: Optional[Exception] = None
    best_result: Optional[Dict[str, Any]] = None
    endpoint_failed = False
    for url in _rank_urls(EM_FFLOW_DAILY_URLS):
        if deadline is not None and time.monotonic() >= deadline:
            last_error = TimeoutError("低开洗盘日频资金阶段超时")
            endpoint_failed = True
            break
        _pace_flow_minute_request()
        if deadline is not None and time.monotonic() >= deadline:
            last_error = TimeoutError("低开洗盘日频资金阶段超时")
            endpoint_failed = True
            break
        req_timeout = 6
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                last_error = TimeoutError("低开洗盘日频资金阶段超时")
                endpoint_failed = True
                break
            req_timeout = min(6.0, rem)
        try:
            with _BudgetCategoryScope("fflow_daily"):
                payload = fetch_json(url, params, timeout=req_timeout, deadline=deadline)
        except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded) as exc:
            last_error = exc
            endpoint_failed = True
            break
        except Exception as exc:
            last_error = exc
            _mark_host_failed(url)
            if eastmoney_registry.classify_request_error(exc) == "disconnect":
                endpoint_failed = True
                break
            continue
        data = payload.get("data") if isinstance(payload, dict) else None
        rows = data.get("klines") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            rows = []
        by_date: Dict[str, float] = {}
        for line in rows:
            parts = str(line).split(",")
            if len(parts) < 2:
                continue
            bar_date = parts[0].strip()[:10]
            try:
                datetime.strptime(bar_date, "%Y-%m-%d")
                main_net = float(parts[1])
            except (TypeError, ValueError):
                continue
            if bar_date < expected_date and math.isfinite(main_net):
                by_date[bar_date] = main_net
        latest = sorted(by_date.items())[-LOW_OPEN_DAILY_FLOW_SESSIONS:]
        result: Dict[str, Any] = {
            "status": "complete" if len(latest) == LOW_OPEN_DAILY_FLOW_SESSIONS else "insufficient",
            "sessions": len(latest),
            "persistent_net": round(sum(value for _, value in latest), 2)
            if len(latest) == LOW_OPEN_DAILY_FLOW_SESSIONS else None,
            "first_date": latest[0][0] if latest else None,
            "last_date": latest[-1][0] if latest else None,
            "source": "eastmoney_push2his_daykline",
        }
        _mark_host_ok(url)
        if result["status"] == "complete":
            best_result = result
            break
        if best_result is None or result["sessions"] > best_result["sessions"]:
            best_result = result

    if best_result is None:
        if endpoint_failed or last_error is not None:
            with _LOW_OPEN_DAILY_FLOW_CACHE_LOCK:
                _LOW_OPEN_DAILY_FLOW_DEGRADED_UNTIL = time.monotonic() + LOW_OPEN_DAILY_FLOW_ENDPOINT_DEGRADE_SECONDS
                _LOW_OPEN_DAILY_FLOW_DEGRADED_REASON = f"20日日频资金端点短时降级({type(last_error).__name__ if last_error else 'unavailable'})"
        best_result = {
            "status": "unavailable", "sessions": 0, "persistent_net": None,
            "reason": str(last_error) if last_error else "历史资金接口无有效数据",
        }
    with _LOW_OPEN_DAILY_FLOW_CACHE_LOCK:
        _LOW_OPEN_DAILY_FLOW_CACHE[cache_key] = (now, dict(best_result))
    return {**best_result, "_request_made": True}


def _low_open_wash_current_conditions(e: "Enriched") -> bool:
    """Check low-open, red versus previous close, VWAP, and current-day flow."""
    if e is None or not all(
        is_number(value) and math.isfinite(float(value))
        for value in (e.open, e.prev_close, e.price, e.main_net)
    ):
        return False
    wash_cfg = SCREENING_CONFIG["low_open_wash"]
    return bool(
        e.prev_close > 0
        and e.open <= e.prev_close * float(wash_cfg["open_max_prev_close_multiplier"])
        and e.price > e.prev_close
        and e.price_above_vwap
        and e.main_net > 0
    )


def _qualifies_low_open_wash(e: "Enriched", daily_flow: Optional[Dict[str, Any]]) -> bool:
    """Require complete 20-session historical evidence; no intraday fallback."""
    return bool(
        _low_open_wash_current_conditions(e)
        and daily_flow
        and daily_flow.get("status") == "complete"
        and is_number(daily_flow.get("persistent_net"))
        and float(daily_flow["persistent_net"]) > 0
    )


def low_open_wash_rows(
    enriched: List["Enriched"], expected_date: Optional[str] = None,
    *, max_seconds: float = LOW_OPEN_WASH_MAX_SECONDS,
) -> List[Dict[str, Any]]:
    """Return qualified and pending low-open observations with honest 20-day status."""
    out: List[Dict[str, Any]] = []
    requested_codes: set[str] = set()
    market_date = str(expected_date or "")[:10]
    deadline = time.monotonic() + max(0.1, float(max_seconds))
    for e in enriched:
        if not _low_open_wash_current_conditions(e):
            continue
        asof = market_date or str(getattr(e, "kdate", "") or "")[:10]
        within_time = time.monotonic() < deadline
        can_request = within_time and (
            e.code in requested_codes or len(requested_codes) < LOW_OPEN_DAILY_FLOW_MAX_CODES_PER_ROUND
        )
        daily_flow = fetch_daily_main_flow_history(
            e.code, asof, allow_request=can_request, deadline=deadline
        )
        if daily_flow.get("_request_made"):
            requested_codes.add(e.code)
        if daily_flow.get("status") == "complete" and not _qualifies_low_open_wash(e, daily_flow):
            continue

        d = dict(asdict(e))
        d["low_open_pct"] = round((e.open - e.prev_close) / e.prev_close * 100, 2)
        d["persistent_net"] = daily_flow.get("persistent_net")
        d["persistent_flow_sessions"] = daily_flow.get("sessions", 0)
        d["persistent_flow_status"] = (
            "20日累计为正，条件通过" if _qualifies_low_open_wash(e, daily_flow)
            else "20日历史数据不足，未通过"
            if daily_flow.get("status") == "insufficient"
            else "20日历史数据不可用，未通过"
        )
        d["wash_qualified"] = _qualifies_low_open_wash(e, daily_flow)
        d["persistent_flow_asof"] = daily_flow.get("last_date")
        out.append(d)
    return out


def market_summary(
    rows: List[Dict[str, Any]],
    provider_total: Optional[int] = None,
    fetch_status: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Summarise A-share breadth without treating missing fields as flat."""
    a_share_rows = [r for r in rows if is_a_share_row(r)]
    valid_change = [r for r in a_share_rows if is_number(r.get("f3"))]
    invalid_change = len(a_share_rows) - len(valid_change)
    main_board_prefixes = tuple(str(prefix) for prefix in SCREENING_CONFIG["resonance"]["main_board_prefixes"])
    main = [r for r in valid_change if str(r.get("f12", "")).startswith(main_board_prefixes)]
    adv = sum(1 for r in valid_change if r["f3"] > 0)
    dec = sum(1 for r in valid_change if r["f3"] < 0)
    flat = sum(1 for r in valid_change if r["f3"] == 0)
    provider_complete = (
        bool(fetch_status.get("complete"))
        if fetch_status and fetch_status.get("complete") is not None
        else provider_total is None or provider_total <= len(rows)
    )
    quality_reasons: List[str] = []
    fallback_source = fetch_status.get("source") == "sina_fallback" if fetch_status else False
    if fallback_source:
        quality_reasons.append("备用行情未提供可校验总数、兼容量比、主力资金和行业字段")
    elif fetch_status and fetch_status.get("complete") is False:
        extra_reasons = fetch_status.get("integrity_reasons") or []
        detail_suffix = f"：{'；'.join(extra_reasons)}" if extra_reasons else ""
        quality_reasons.append(
            "行情全量快照不完整"
            f"（{fetch_status.get('received_pages', 0)}/{fetch_status.get('expected_pages', '?')}页{detail_suffix}）"
        )
    if not provider_complete and not fallback_source:
        quality_reasons.append(f"服务端总数{provider_total}，本次仅取得{len(rows)}条")
    snapshot_cfg = SCREENING_CONFIG["market_snapshot"]
    if (
        a_share_rows
        and invalid_change / len(a_share_rows) > float(snapshot_cfg["invalid_change_ratio_max_exclusive"])
    ):
        quality_reasons.append(
            f"A股涨跌幅缺失{invalid_change}条，超过{float(snapshot_cfg['invalid_change_ratio_max_exclusive'])*100:g}%"
        )
    if valid_change and dec == 0:
        quality_reasons.append("下跌数为0，疑似仅取得涨幅排序的部分样本")
    degraded = bool(quality_reasons)
    return {
        "adv": adv,
        "dec": dec,
        "flat": flat,
        "total_rows": len(a_share_rows),
        "raw_total_rows": len(rows),
        "provider_total": provider_total,
        "valid_change": len(valid_change),
        "invalid_change": invalid_change,
        "breadth": adv / len(valid_change) if valid_change else None,
        "main_limit_up": sum(1 for r in main if r["f3"] >= float(snapshot_cfg["limit_up_change_min_inclusive"])),
        "main_limit_down": sum(1 for r in main if r["f3"] <= float(snapshot_cfg["limit_down_change_max_inclusive"])),
        "degraded": degraded,
        "resonance_usable": not degraded,
        "quality_reason": "；".join(quality_reasons),
    }


def filter_prefetch(
    rows: List[Dict[str, Any]],
    modes: List[str],
    boards: Any = (BOARD_MAIN,),
) -> List[Dict[str, Any]]:
    """按模块与交易板预筛候选。

    ``boards`` 默认只含沪深主板，因此默认输出与历史基线逐行一致。所选的创业板／
    科创板行与主板行**同样进入正式链路**（资金增量与状态 → 超短池／趋势池 →
    双池交集 → 资金优选／低吸／明日观察池 → 状态机），使用同一套门槛与排名：
    本文只负责按范围放行，不放宽也不收紧任何策略条件。未选的交易板在这里就被
    挡掉，正式池因此不会混入未选交易板的股票。
    """
    ultra_cfg = SCREENING_CONFIG["strict_ultra"]
    trend_cfg = SCREENING_CONFIG["strict_trend"]
    observation_cfg = SCREENING_CONFIG["trend_observation"]
    valid = [r for r in rows if valid_board_row(r, boards)]
    has_all = "all" in modes
    has_strict = has_all or "strict" in modes
    has_low = has_all or "low" in modes
    has_wl = has_all or "watchlist" in modes
    selected = []
    for r in valid:
        price = r["f2"]
        amount = r["f6"]
        chg = r["f3"]
        if has_strict:
            ultra_prefilter = (
                float(ultra_cfg["price_min_inclusive"]) <= price <= float(ultra_cfg["price_max_inclusive"])
                and r["f21"] < float(ultra_cfg["float_mv_max_exclusive"])
                and r["f8"] > float(ultra_cfg["turnover_min_exclusive"])
                and is_number(r.get("f10")) and r["f10"] > float(ultra_cfg["volume_ratio_min_exclusive"])
                and amount > float(ultra_cfg["amount_min_exclusive"])
                and float(ultra_cfg["change_min_inclusive"]) <= chg <= float(ultra_cfg["change_max_inclusive"])
            )
            confirmation_prefilter = (
                float(trend_cfg["price_min_inclusive"]) <= price <= float(trend_cfg["price_max_inclusive"])
                and float(trend_cfg["float_mv_min_inclusive"]) <= r["f21"] <= float(trend_cfg["float_mv_max_inclusive"])
                and float(trend_cfg["turnover_min_inclusive"]) <= r["f8"] <= float(trend_cfg["turnover_max_inclusive"])
                and float(trend_cfg["change_min_inclusive"]) <= chg <= float(trend_cfg["change_max_inclusive"])
            )
            observation_prefilter = (
                float(observation_cfg["price_min_inclusive"]) <= price <= float(observation_cfg["price_max_inclusive"])
                and float(observation_cfg["float_mv_min_inclusive"]) <= r["f21"] <= float(observation_cfg["float_mv_max_inclusive"])
                and amount > float(observation_cfg["amount_min_exclusive"])
                and float(observation_cfg["turnover_min_inclusive"]) <= r["f8"] <= float(observation_cfg["turnover_max_inclusive"])
                and float(observation_cfg["change_min_inclusive"]) <= chg <= float(observation_cfg["change_max_inclusive"])
            )
            if ultra_prefilter or confirmation_prefilter or observation_prefilter:
                selected.append(r)
                continue
        if has_low or has_wl:
            if (
                float(ultra_cfg["price_min_inclusive"]) <= price <= float(SCREENING_CONFIG["watchlist"]["price_max_inclusive"])
                and amount > float(ultra_cfg["amount_min_exclusive"])
                and float(SCREENING_CONFIG["low_absorb"]["prefetch_change_min_inclusive"]) <= chg
                <= float(SCREENING_CONFIG["low_absorb"]["prefetch_change_max_inclusive"])
            ):
                selected.append(r)
    dedup = {r["f12"]: r for r in selected}
    return list(dedup.values())


def enrich_all(
    rows: List[Dict[str, Any]],
    workers: int,
    fetch_kline_fn: Optional[Callable[..., Tuple[List[Dict[str, float]], str]]] = None,
    snapshot_kline_fn: Optional[Callable[..., Tuple[List[Dict[str, float]], str]]] = None,
) -> Tuple[List[Enriched], List[str]]:
    out: List[Enriched] = []
    errors: List[str] = []
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {pool.submit(enrich, r, fetch_kline_fn, snapshot_kline_fn): str(r.get("f12")) for r in rows}
        for fut in futures.as_completed(future_map):
            code = future_map[fut]
            try:
                item = fut.result()
                if item:
                    out.append(item)
                else:
                    errors.append(code)
            except Exception:
                errors.append(code)
    return out, errors


# ── snapshot & flow classification ──────────────────────────────────────

FLOW_SNAPSHOT_PATH = runtime_paths.state_file("flow_snapshot.json")


def load_flow_history() -> Dict[str, List[Dict[str, Any]]]:
    """Load flow snapshot history. Returns {code: [{main_net, ..., ts}, ...]}."""
    try:
        if FLOW_SNAPSHOT_PATH.exists():
            data = json.loads(FLOW_SNAPSHOT_PATH.read_text(encoding="utf-8"))
            # Support legacy single-snapshot format: convert to list
            if data and not isinstance(next(iter(data.values()), None), list):
                converted = {}
                for code, entry in data.items():
                    converted[code] = [entry]
                return converted
            return data
    except Exception:
        pass
    return {}


def save_flow_history(
    enriched: List[Enriched],
    history: Dict[str, List[Dict[str, Any]]],
    commit: Optional[state_commit.RoundCommit] = None,
) -> None:
    """Save current query's capital flow data, appending to history. Keep last 30 minutes.

    ``commit`` 非空时只暂存（超时轮会被丢弃），为空时立即原子落盘（CLI/单测行为）。
    """
    import time as _t
    now = _t.time()
    flow_cfg = SCREENING_CONFIG["flow"]
    cutoff = now - float(flow_cfg["history_retention_seconds"])
    for e in enriched:
        if e.code not in history:
            history[e.code] = []
        history[e.code].append({
            "main_net": e.main_net,
            "super_net": e.super_net,
            "big_net": e.big_net,
            "small_net": e.small_net,
            "amount": e.amount,
            "volume": e.volume,
            "ts": now,
        })
        # Prune entries older than 30 minutes
        history[e.code] = [h for h in history[e.code] if h.get("ts", 0) > cutoff]
        # Also remove the placeholder entry we added at the start
    # Remove codes with no valid entries
    history = {k: v for k, v in history.items() if v}
    state_commit.write_or_stage(
        commit, FLOW_SNAPSHOT_PATH, json.dumps(history, ensure_ascii=False)
    )


def apply_flow_increments(enriched: List[Enriched], history: Dict[str, List[Dict[str, Any]]]) -> None:
    """Calculate 5-min and 15-min main force increments from historical snapshots.

    5-min increment: current main_net minus the snapshot entry closest to ~5 minutes ago.
    15-min increment: current main_net minus the snapshot entry closest to ~15 minutes ago.
    If no suitable baseline is found, set to NaN (displayed as '基准不足').
    """
    import time as _t
    now = _t.time()
    flow_cfg = SCREENING_CONFIG["flow"]
    baseline_5m_cfg = flow_cfg["baseline_5m"]
    baseline_15m_cfg = flow_cfg["baseline_15m"]
    for e in enriched:
        e.flow_baseline_source = ""
        entries = history.get(e.code, [])
        if not entries:
            e.flow_5m_inc = float("nan")
            e.flow_15m_inc = float("nan")
            # 无快照历史的行也要给出同口径代理值，避免沿用 enrich 阶段的临时值
            e.buy_ratio = compute_buy_ratio(e, flow_cfg)
            continue

        # Find best baseline for 5-min window (3–7 minutes ago, prefer closest to 5min)
        baseline_5m = None
        best_diff_5m = 999999
        for h in entries:
            age = now - h.get("ts", 0)
            if float(baseline_5m_cfg["min_age_seconds"]) <= age <= float(baseline_5m_cfg["max_age_seconds"]):
                diff = abs(age - float(baseline_5m_cfg["target_age_seconds"]))
                if diff < best_diff_5m:
                    best_diff_5m = diff
                    baseline_5m = h

        # Find best baseline for 15-min window (10–20 minutes ago, prefer closest to 15min)
        baseline_15m = None
        best_diff_15m = 999999
        for h in entries:
            age = now - h.get("ts", 0)
            if float(baseline_15m_cfg["min_age_seconds"]) <= age <= float(baseline_15m_cfg["max_age_seconds"]):
                diff = abs(age - float(baseline_15m_cfg["target_age_seconds"]))
                if diff < best_diff_15m:
                    best_diff_15m = diff
                    baseline_15m = h

        if baseline_5m:
            e.flow_5m_inc = e.main_net - baseline_5m.get("main_net", 0)
        else:
            e.flow_5m_inc = float("nan")

        if baseline_15m:
            e.flow_15m_inc = e.main_net - baseline_15m.get("main_net", 0)
        else:
            e.flow_15m_inc = float("nan")

        if baseline_5m or baseline_15m:
            e.flow_baseline_source = "snapshot"

        # 主买比已在循环开头统一计算；此处保留顺序注释：
        # ── 量能快照差分（与"5分钟主力资金增量"同源，零额外查询）──
        # 当前累计额/量 减 历史快照 = 间隔增量；相对过去 N 根均值 = 量能倍数
        sorted_entries = sorted(entries, key=lambda h: h.get("ts", 0))
        latest_hist = sorted_entries[-1]
        recent_amt_delta = e.amount - latest_hist.get("amount", 0)
        recent_vol_delta = e.volume - latest_hist.get("volume", 0)

        # 5分钟额/量增量：取 ~5分钟前的基线快照
        base_vol = None
        best_d = 999999
        for h in sorted_entries:
            age = now - h.get("ts", 0)
            if float(baseline_5m_cfg["min_age_seconds"]) <= age <= float(baseline_5m_cfg["max_age_seconds"]):
                d = abs(age - float(baseline_5m_cfg["target_age_seconds"]))
                if d < best_d:
                    best_d = d
                    base_vol = h
        if base_vol:
            e.amount_5m_inc = e.amount - base_vol.get("amount", 0)
            e.volume_5m_inc = e.volume - base_vol.get("volume", 0)
        else:
            e.amount_5m_inc = float("nan")
            e.volume_5m_inc = float("nan")

        # 相对过去 N 根均量倍数 = 最近一根间隔额增量 / 过去 N 根间隔额增量均值
        deltas = []
        for i in range(1, len(sorted_entries)):
            d = sorted_entries[i].get("amount", 0) - sorted_entries[i - 1].get("amount", 0)
            if d > 0:
                deltas.append(d)
        if deltas and recent_amt_delta > 0:
            N = min(int(flow_cfg["history_delta_lookback"]), len(deltas))
            past = deltas[-N:]
            past_avg = sum(past) / len(past)
            e.vol_ratio_vs_hist = (recent_amt_delta / past_avg) if past_avg > 0 else float("nan")
        else:
            e.vol_ratio_vs_hist = float("nan")

        e.vol_surge = (
            not (isinstance(e.vol_ratio_vs_hist, float) and math.isnan(e.vol_ratio_vs_hist))
            and e.vol_ratio_vs_hist >= float(flow_cfg["volume_surge_ratio_min"])
            and recent_amt_delta > 0
        )

        # ── 主买比（代理值）：由主力净占比与 5 分钟增量推导，非真实分笔；缺成交额时为 NaN ──
        e.buy_ratio = compute_buy_ratio(e, flow_cfg)


def compute_buy_ratio(e: Enriched, flow_cfg: Dict[str, Any]) -> float:
    """盘口推升代理值：由主力净占比与 5 分钟增量推导，不是真实分笔统计。

    框架核验项要求“分笔连续主动买入”；此处只给出可排序的代理值，
    真实分笔（stock/details/get）成功接入前，不得把该值当作分笔证据。
    成交额或主力净额缺失时返回 NaN（未知），交由门槛拒绝，不做缺数据放行——
    2026-09-26 修正：原实现在 amount<=0 时按主力净额正负硬编码返回 1.6/0.8，
    其中 1.6 可直接满足 >=1.5 的主买比硬门槛，与“严禁缺数据放行”冲突。
    """
    if not (is_number(e.main_net) and e.amount > 0):
        return float("nan")
    denominator_floor = float(flow_cfg["buy_ratio_denominator_floor"])
    surge_cap = float(flow_cfg["buy_ratio_surge_cap"])
    surge_scale = float(flow_cfg["buy_ratio_surge_scale"])
    base_ratio = (100.0 + e.main_pct) / max(denominator_floor, 100.0 - e.main_pct)
    if e.super_net > 0 and e.big_net > 0 and is_number(e.flow_5m_inc) and e.flow_5m_inc > 0:
        surge_factor = min(surge_cap, (e.flow_5m_inc / e.amount) * surge_scale)
        return round(base_ratio + surge_factor, 2)
    return round(base_ratio, 2)


# ── 分钟资金流兜底基准 ────────────────────────────────────────────────
# 本地快照差分零额外请求，但需要同一天已经跑过至少两轮才有基准：冷启动、断点重启、
# 隔日首轮都会让 5/15 分钟增量变成“基准不足”，而这两个值是 A/B 类资金门槛的判定项，
# 缺失时门槛无法评估。兜底方案是直接拉东财当日 1 分钟累计资金流序列（一次请求 240 根），
# 用序列两个端点作差得到增量。请求有界：每轮上限 + 最小间隔 + 短 TTL 缓存。
FLOW_MINUTE_TTL_SECONDS = 60.0         # 同一标的序列的缓存时长
FLOW_MINUTE_MIN_INTERVAL_SECONDS = 0.4  # 相邻请求最小间隔，避免突发
FLOW_MINUTE_MAX_CODES_PER_ROUND = 20    # 每轮最多为多少只补 5/15 分钟基准
# 安全核验（高位派发、coalition 连续性）专用额度：不与基准补齐抢名额，
# 否则补齐按主力净额取前 20 只后，安全类判定会全部退回"无法核验"。
FLOW_MINUTE_SAFETY_RESERVE = 5
_FLOW_MINUTE_CACHE: Dict[str, Any] = {}
_LOW_OPEN_DAILY_FLOW_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_LOW_OPEN_DAILY_FLOW_CACHE_LOCK = threading.Lock()
_FLOW_MINUTE_LOCK = threading.Lock()
_FLOW_MINUTE_LAST_REQUEST_AT = 0.0
# 每轮的请求预算：由 fetch_flow_minutes 统一扣减，新增调用点不会绕过上限
_FLOW_MINUTE_ROUND_CODES: set = set()
_FLOW_MINUTE_ROUND_LOCK = threading.Lock()
_FLOW_MINUTE_ROUND_EXPECTED_DATE: Optional[str] = None


def reset_flow_minute_round(expected_date: Optional[str] = None) -> None:
    """每轮筛选开始前调用：重置分钟序列请求预算与"无法核验"计数（已取到的缓存保留）。

    expected_date 为本轮行情快照交易日，同时作为"允许用分钟序列兜底核验"的开关：
    未进入筛选轮的调用（含单测）保持 None，不会隐式联网。
    """
    global _LOW_ABSORB_UNVERIFIED_COUNT, _FLOW_MINUTE_ROUND_EXPECTED_DATE
    with _FLOW_MINUTE_ROUND_LOCK:
        _FLOW_MINUTE_ROUND_CODES.clear()
    _LOW_ABSORB_UNVERIFIED_COUNT = 0
    _FLOW_MINUTE_ROUND_EXPECTED_DATE = expected_date


def round_series_date() -> Optional[str]:
    """本轮行情快照交易日；None 表示未进入筛选轮（禁用分钟序列兜底）。"""
    return _FLOW_MINUTE_ROUND_EXPECTED_DATE


_LOW_ABSORB_UNVERIFIED_COUNT = 0


def _note_low_absorb_unverified() -> None:
    global _LOW_ABSORB_UNVERIFIED_COUNT
    _LOW_ABSORB_UNVERIFIED_COUNT += 1


def low_absorb_unverified_count() -> int:
    """本轮满足高位条件、但既无快照又无分钟序列、无法核验派发信号的只数。"""
    return _LOW_ABSORB_UNVERIFIED_COUNT


def _flow_minute_budget_ok(code: str) -> bool:
    """本轮是否还能为这只股票请求分钟序列。已在缓存或本轮请求过的直接放行。

    总上限 = 基准补齐额度 + 安全核验保留额度；补齐函数自身已按基准额度切片，
    因此这里放宽的额度实际留给低位吸高位派发/coalition 连续性这类核验。
    """
    with _FLOW_MINUTE_ROUND_LOCK:
        if code in _FLOW_MINUTE_ROUND_CODES or code in _FLOW_MINUTE_CACHE:
            return True
        if len(_FLOW_MINUTE_ROUND_CODES) >= (
            FLOW_MINUTE_MAX_CODES_PER_ROUND + FLOW_MINUTE_SAFETY_RESERVE
        ):
            return False
        _FLOW_MINUTE_ROUND_CODES.add(code)
        return True


def _contiguous_tail_start(series: List[Tuple[str, ...]]) -> int:
    """返回最后一段"每分钟连续"的起点索引。

    行情分钟序列在午休（11:30 → 13:01）和接口缺 bar 处会出现时间缺口。按记录条数取窗口
    （如 series[-6]）会跨越缺口：2026-09-26 实测在 13:03 计算时 [-6] 取到 11:28，
    把约 95 分钟的累计变化当成"5 分钟增量"。因此所有窗口计算只在最后一段连续分钟里进行，
    缺口之前的数据一律不参与；样本不足就返回"无法核验"，不猜。
    """
    if not series:
        return 0
    start = len(series) - 1
    while start > 0:
        prev = _minutes_of_hhmm(series[start - 1][0])
        cur = _minutes_of_hhmm(series[start][0])
        if prev is None or cur is None or cur - prev != 1:
            break
        start -= 1
    return start


def _column_values(tail: List[Tuple[str, ...]], column: int) -> List[Optional[float]]:
    """按时间位置取出某一列的取值，缺值保留为 None。

    2026-09-26 修正：不能先过滤掉非数值再按条数取窗口——某根 bar 该列缺值时会压缩位置，
    让相隔 6 分钟的端点被当成 5 分钟增量。缺值必须占位，让用到它的窗口自己判定不可用。
    """
    out: List[Optional[float]] = []
    for row in tail:
        value = row[column] if len(row) > column else None
        out.append(float(value) if is_number(value) else None)
    return out


def flow_window_deltas(
    series: List[Tuple[str, float, float]], window: int = 5, column: int = 1
) -> List[float]:
    """把当日累计序列切成每 window 分钟的增量序列；越靠后越新。样本不足返回空列表。

    只在最后一段连续分钟里计算（见 `_contiguous_tail_start`），午休/缺 bar 不跨越。
    窗口端点若缺值，该窗口记 NaN（不可用）；中间某根缺值不影响跨度差——
    端点是各自独立取到的累计值，时间跨度已由连续性检查保证。
    column: 1=主力净额，2=超大单净额（对应 f52 / f56）。
    """
    tail = series[_contiguous_tail_start(series):]
    values = _column_values(tail, column)
    if len(values) <= window:
        return []
    deltas: List[float] = []
    for i in range(window, len(values)):
        current, base = values[i], values[i - window]
        if current is None or base is None:
            deltas.append(float("nan"))
        else:
            deltas.append(current - base)
    return deltas


def flow_continuity_from_minutes(
    series: List[Tuple[str, float, float]], periods: int,
    window_minutes: int = 5, column: int = 1,
) -> Optional[bool]:
    """用分钟序列判断最近 periods 个窗口是否未衰减。

    未衰减 = 每个窗口增量非负（等价于累计值不下降，与快照口径一致）。
    样本不足、跨午休导致连续段不够长、或窗口内端点缺值，统一返回 None（无法核验）——
    不返回 False，避免把"缺数据"当成"已衰减"。
    """
    deltas = flow_window_deltas(series, window_minutes, column)
    if len(deltas) < periods:
        return None
    recent = deltas[-periods:]
    if any(not is_number(delta) for delta in recent):
        return None
    return all(delta >= 0 for delta in recent)


def flow_negative_samples_from_minutes(
    series: List[Tuple[str, float, float]], samples: int, spacing_minutes: int = 5
) -> Optional[int]:
    """最近 samples 个等间隔采样点里，累计主力净额 ≤ 0 的个数。

    只在最后一段连续分钟里按固定间隔采样（保证采样点之间真的隔了 spacing 分钟），
    对齐快照口径：数的是累计值是否为负，不是窗口增量。
    采样点缺值即视为无法核验（这里数的是取值本身，缺了不能跳过也不能当 0）。
    """
    tail = series[_contiguous_tail_start(series):]
    values = _column_values(tail, 1)
    if not values:
        return None
    points = values[::-1][::spacing_minutes]
    if len(points) < samples:
        return None
    recent = points[:samples]
    if any(value is None for value in recent):
        return None
    return sum(1 for value in recent if value <= 0)


def _flow_minute_series_for(code: str, expected_date: Optional[str]) -> List[Tuple[str, float, float]]:
    """取分钟序列，失败返回空列表（不抛异常，调用方按"无法核验"处理）。"""
    try:
        return fetch_flow_minutes(code, expected_date=expected_date)
    except Exception:
        return []


def _pace_flow_minute_request() -> None:
    global _FLOW_MINUTE_LAST_REQUEST_AT
    with _FLOW_MINUTE_LOCK:
        now = time.monotonic()
        wait = FLOW_MINUTE_MIN_INTERVAL_SECONDS - (now - _FLOW_MINUTE_LAST_REQUEST_AT)
        if wait > 0:
            time.sleep(wait)
        _FLOW_MINUTE_LAST_REQUEST_AT = time.monotonic()


def _is_intraday_now(ts: Optional[datetime] = None) -> bool:
    """当前是否在连续竞价时段内（含 09:15 盘前与 15:05 收盘缓冲）。"""
    moment = ts or datetime.now(TZ)
    if moment.weekday() >= 5:
        return False
    minutes = moment.hour * 60 + moment.minute
    return (9 * 60 + 15) <= minutes <= (15 * 60 + 5)


def _minutes_of_hhmm(hhmm: str) -> Optional[int]:
    parts = str(hhmm).split(":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None


def fetch_flow_minutes(code: str, expected_date: Optional[str] = None) -> List[Tuple[str, float]]:
    """拉当日 1 分钟累计主力净额序列，返回 [(HH:MM, 累计主力净额), ...]。

    expected_date 为本次行情快照所属交易日（YYYY-MM-DD）；bar 日期与之不符即视为过期序列。
    盘中另加 10 分钟新鲜度校验。校验不过一律返回空，交由上层保持“基准不足”，不猜、不补零。
    """
    now = time.time()
    cached = _FLOW_MINUTE_CACHE.get(code)
    if cached and now - float(cached[0]) <= FLOW_MINUTE_TTL_SECONDS:
        return cached[1]
    if not _flow_minute_budget_ok(code):
        return []   # 本轮预算用完：保持"无基准/无法核验"，不额外发请求

    params = {
        "secid": secid_for(code),
        "fields1": "f1,f2,f3,f7",
        # f52=主力净额，f56=超大单净额（coalition 连续性要同时核验两者）
        "fields2": "f51,f52,f56",
        "klt": "1",
        "lmt": "300",
    }
    moment = datetime.now(TZ)
    expected = expected_date or moment.strftime("%Y-%m-%d")
    now_minutes = moment.hour * 60 + moment.minute
    last_error: Optional[Exception] = None
    for url in _rank_urls(EM_FFLOW_MINUTE_URLS):
        _pace_flow_minute_request()
        try:
            with _BudgetCategoryScope("fflow_minute"):
                data = fetch_json(url, params, timeout=6)
        except Exception as exc:
            last_error = exc
            _mark_host_failed(url)
            continue
        _mark_host_ok(url)
        rows = ((data or {}).get("data") or {}).get("klines") or []
        series: List[Tuple[str, float, float]] = []
        last_date = ""
        for line in rows:
            parts = str(line).split(",")
            if len(parts) < 2:
                continue
            stamp = parts[0].strip()
            hhmm = stamp[-5:] if len(stamp) >= 5 else stamp
            if " " in stamp:
                last_date = stamp.split(" ")[0]
            try:
                main_net = float(parts[1])
            except (TypeError, ValueError):
                continue
            try:
                super_net = float(parts[2]) if len(parts) > 2 else float("nan")
            except (TypeError, ValueError):
                super_net = float("nan")
            series.append((hhmm, main_net, super_net))
        if not series:
            continue
        if last_date and last_date != expected:
            continue
        if _is_intraday_now(moment):
            bar_minutes = _minutes_of_hhmm(series[-1][0])
            if bar_minutes is None or (now_minutes - bar_minutes) > 10:
                continue
        _FLOW_MINUTE_CACHE[code] = (now, series)
        return series
    if last_error is not None:
        raise last_error
    return []


def flow_increments_from_minutes(series: List[Tuple[str, float]]) -> Tuple[float, float]:
    """用累计序列端点差得到 5/15 分钟增量；连续样本不足返回 NaN（显示为基准不足）。

    只在最后一段连续分钟（见 `_contiguous_tail_start`）里取端点：跨午休或跨缺 bar 的
    端点差不是"5/15 分钟增量"，宁可返回 NaN 交给门槛拒绝，也不能给出虚高/虚低的数字。
    """
    tail = series[_contiguous_tail_start(series):]
    if len(tail) < 2:
        return float("nan"), float("nan")
    latest = tail[-1][1]
    inc_5m = latest - tail[-6][1] if len(tail) >= 6 else float("nan")
    inc_15m = latest - tail[-16][1] if len(tail) >= 16 else float("nan")
    return inc_5m, inc_15m


def fill_flow_increments_from_fflow(enriched: List[Enriched], expected_date: Optional[str] = None) -> int:
    """快照基准缺失时用分钟序列补齐 5/15 分钟增量，返回补齐的只数。

    只补缺项，不覆盖已有快照基准；单只失败保持 NaN，绝不写成 0。
    expected_date 为本次行情快照交易日，用于拒绝隔日序列。
    """
    targets = [
        e for e in enriched
        if not is_number(e.flow_5m_inc) or not is_number(e.flow_15m_inc)
    ]
    if not targets:
        return 0
    targets.sort(key=lambda e: e.main_net if is_number(e.main_net) else 0.0, reverse=True)

    flow_cfg = SCREENING_CONFIG["flow"]
    filled = 0
    for e in targets[:FLOW_MINUTE_MAX_CODES_PER_ROUND]:
        try:
            series = fetch_flow_minutes(e.code, expected_date=expected_date)
        except Exception:
            continue
        inc_5m, inc_15m = flow_increments_from_minutes(series)
        changed = False
        if not is_number(e.flow_5m_inc) and is_number(inc_5m):
            e.flow_5m_inc = inc_5m
            changed = True
        if not is_number(e.flow_15m_inc) and is_number(inc_15m):
            e.flow_15m_inc = inc_15m
            changed = True
        if changed:
            e.flow_baseline_source = "fflow"
            e.buy_ratio = compute_buy_ratio(e, flow_cfg)
            filled += 1
    return filled


def flow_veto_reason(e: Enriched) -> str:
    """框架一票否决：超大单为负。返回标记文本，未触发返回空串。

    2026-09-26 补：原先该否决只在诊断工具 tools/scan_reports.py 里执行，引擎负责发现但
    行上没有任何标记，只能靠人去看"超大单"那一列，漏看就绕过了否决。现在引擎直接打标，
    并在报告顶部汇总列出，与公告风险的标注方式一致。
    """
    if not RULE_CONFIG["dominance"].get("negative_super_veto"):
        return ""
    super_net = getattr(e, "super_net", None)
    if is_number(super_net) and float(super_net) < 0:
        return "超大单为负·一票否决"
    return ""


# 区间分位标注档位（纯展示，不参与门槛）：现价处于当日区间 ≥80% 记偏高，≥90% 记贴顶。
# 阈值依据：2026-09-24 全量报告 42 个候选行的区间分位中位数 76%、≥70% 的占 86%——
# 70% 那条线几乎每行都触发、没有区分度，因此上调为两档（≥80% 占 21%、≥90% 占 7%）。
# 若以后要把它变成"不追高"的硬门槛，请先按框架维护纪律搬进 tools/rule_config.py 并记录。
RANGE_POSITION_WARN_PCT = 80.0
RANGE_POSITION_TOP_PCT = 90.0


def range_position_cell(row: Dict[str, Any]) -> str:
    """把现价在当日区间的分位渲染成报告单元格：≥80% 标 ⚠，≥90% 标 ⚠顶。"""
    value = row.get("range_pct")
    if not is_number(value):
        return "-"
    pct = float(value)
    if pct >= RANGE_POSITION_TOP_PCT:
        return f"{pct:.0f}%⚠顶"
    if pct >= RANGE_POSITION_WARN_PCT:
        return f"{pct:.0f}%⚠"
    return f"{pct:.0f}%"


def flow_veto_suffix(row: Dict[str, Any]) -> str:
    """超大单为负的一票否决标记后缀；未触发返回空串。"""
    return f"；❌{row['flow_veto']}" if row.get("flow_veto") else ""


def shadow_badge_text(badge: Optional[Dict[str, Any]]) -> str:
    """负超单观察行的影子徽标文案。

    徽标由报告落盘后的只读判定器（tools/detect_divergence_leader）回填；
    未回填、历史不足或该股不在判定器的低吸表中，一律显示“未完成判定”，
    不得显示成“不符合”。
    """
    if not isinstance(badge, dict):
        return "未完成判定"
    status = badge.get("status")
    if status == "triggered":
        when = badge.get("trigger_time") or "-"
        return f"今日已触发影子条件 · 触发时间 {when}"
    if status == "not_triggered":
        return "未触发（判定完成）"
    return "未完成判定"


def flow_status_cell(row: Dict[str, Any]) -> str:
    """资金状态单元格：拼上一票否决标记。

    2026-09-26 补：引擎只在顶部告警与资金追踪明细里体现否决，池表与低吸表的行上看不出来，
    而这几张表正是挑标的的地方。现在统一走这里，保证每条候选行都带标记。
    """
    return f"{row.get('flow_status', '') or ''}{flow_veto_suffix(row)}"


def capital_data_label(e: Enriched, has_5m: bool) -> str:
    """数据完整度标签：区分快照基准、分钟序列兜底基准、无基准三种来源。"""
    if not has_5m:
        return "仅当前快照"
    return "含分钟序列" if e.flow_baseline_source == "fflow" else "含连续快照"


def is_negative_super(e: Any) -> bool:
    """是否属于「超大单为负」样本：必须是有限数值且为负。

    缺失、NaN、±inf 一律不算负值样本，也不得视为通过门槛。
    """
    super_net = getattr(e, "super_net", None)
    if not is_number(super_net):
        return False
    value = float(super_net)
    return math.isfinite(value) and value < 0


def count_negative_super_observations(enriched: List["Enriched"]) -> int:
    """只统计数量、不构造观察行、不触发任何公告查询。

    严格模式（负超单观察未开启）用它报告“影响数量”，避免为隐藏列表白跑公告接口。
    """
    return sum(1 for e in enriched if is_negative_super(e))


def build_negative_super_observations(
    enriched: List["Enriched"],
    stats: Dict[str, Dict[str, Any]],
    flow_history: Optional[Dict[str, List[Dict[str, Any]]]],
    ts,
) -> List[Dict[str, Any]]:
    """负超单观察：独立的观察列表，不进入任何真实仓/模拟仓资格。

    与生产否决标记同源（``super_net < 0``），但这里只如实展示事实与卡点：
      - 只收 ``is_negative_super`` 的行；缺失或非数值一律不算负值样本。
      - 逐项列出未通过的门槛（超大单为负一票否决、非 absolute 主导），
        不伪造 absolute/coalition 标签，也不写成“仅差一个条件即可买”。
    """
    rows: List[Dict[str, Any]] = []
    data_time = ts.strftime("%Y-%m-%d %H:%M:%S") if ts is not None else ""
    for e in enriched:
        if not is_negative_super(e):
            continue
        dom_type, dom_label = evaluate_dominance_type(e, flow_history)
        blockers: List[str] = []
        if e.flow_veto:
            blockers.append(f"{e.flow_veto}（框架一票否决）")
        if dom_type != "absolute":
            blockers.append(f"主导标签 {dom_label}，不满足 absolute（真实仓资格）")
        rows.append({
            "code": e.code,
            "name": e.name,
            "data_time": data_time,
            "price": e.price,
            "change": e.change,
            "turnover": e.turnover,
            "amount": e.amount,
            "industry": e.industry,
            "super_net": e.super_net,
            "main_net": e.main_net,
            "big_net": e.big_net,
            "main_pct": e.main_pct,
            "flow_5m_inc": e.flow_5m_inc,
            "vwap_state": e.vwap_state,
            "price_above_vwap": e.price_above_vwap,
            "resonance": "是" if has_resonance(e, stats) else "否",
            "flow_status": e.flow_status,
            "flow_veto": e.flow_veto,
            "risk_status": e.risk_status,
            "dominance_type": dom_type,
            "dominance_label": dom_label,
            "blockers": blockers,
            # 报告落盘后由只读判定器回填影子徽标；未回填一律视为“未完成判定”。
            "shadow_badge": None,
        })
    rows.sort(key=lambda r: r["super_net"])
    return rows


def classify_flow(e: Enriched, stats: Dict[str, Dict[str, Any]], has_snapshot: bool) -> str:
    """Classify capital flow status for an enriched stock.

    Returns one of: 有效流入, 疑似流入, 价量背离, 疑似派发, 数据不足
    """
    if not has_snapshot and not e.flow_baseline_source:
        return "数据不足"

    # Check conditions
    flow_cfg = SCREENING_CONFIG["flow"]
    classification_cfg = flow_cfg["classification"]
    alignment_ratio = float(classification_cfg["alignment_ratio_max_exclusive"])
    main_positive = e.main_net > 0
    super_big_aligned = (e.super_net > 0 and e.big_net > 0) or (
        e.super_net > 0 and abs(e.big_net) < abs(e.super_net) * alignment_ratio
    ) or (e.big_net > 0 and abs(e.super_net) < abs(e.big_net) * alignment_ratio)
    price_rising = e.change > float(classification_cfg["price_rising_min_exclusive"])
    above_vwap = e.price_above_vwap
    has_5m = not (isinstance(e.flow_5m_inc, float) and math.isnan(e.flow_5m_inc))
    flow_increasing = has_5m and e.flow_5m_inc > 0

    # 疑似派发: small orders in, large orders out, stock at high position
    small_in = e.small_net > 0
    big_out = e.super_net < 0 and e.big_net < 0
    at_high = e.dist60 < float(classification_cfg["at_high_dist60_max_exclusive"]) if is_number(e.dist60) else False

    if small_in and big_out and at_high:
        return "疑似派发"

    # 价量背离: capital/volume increasing but price not rising or below VWAP
    if main_positive and (not price_rising or not above_vwap) and flow_increasing:
        return "价量背离"
    if (
        e.main_pct > float(classification_cfg["divergence_main_pct_min_exclusive"])
        and e.change < float(classification_cfg["divergence_change_max_exclusive"])
    ):
        return "价量背离"

    # 有效流入: main force positive + sustained, super+big aligned, price up, above VWAP
    if main_positive and super_big_aligned and price_rising and above_vwap:
        if flow_increasing or e.main_pct > float(classification_cfg["effective_main_pct_min_exclusive"]):
            return "有效流入"

    # 疑似流入: main force positive but some conditions not met
    if main_positive:
        return "疑似流入"

    # Default: 数据不足 (no clear signal)
    return "数据不足"


def flow_amount_str(value: float) -> str:
    """Format capital flow amount in human-readable form. NaN → 基准不足."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "基准不足"
    abs_val = abs(value)
    sign = "+" if value >= 0 else ""
    if abs_val >= 100_000_000:
        return f"{sign}{value / 100_000_000:.2f}亿"
    if abs_val >= 10_000:
        return f"{sign}{value / 10_000:.0f}万"
    return f"{sign}{value:.0f}"


def evaluate_dominance_type(
    e: Any, flow_history: Optional[Dict[str, List[Dict[str, Any]]]] = None
) -> Tuple[str, str]:
    """
    超大单主导双轨判定（来源：选股框架.md 8/21 权威定版）：
    返回: (dominance_type, display_label)
    - dominance_type: 'absolute' | 'coalition' | 'none'
    - display_label: '✓(绝对)' | '✓(合力)' | '✗'

    条件 A ｜ 绝对主导 (absolute):
      超大单 > 0 且 超大单 / 主力净额 >= 50%
    条件 B ｜ 合力主导 (coalition):
      超大单 >= 2000万 且 大单 > 0 且 20% <= 超大单/主力 < 50% 且 主力 >= 5000万
      且 5分钟增量 >= 1000万 且 最近2次快照主力与超大单均未衰减 且 主买比（代理值） >= 1.5
      【严禁缺数据放行：历史不足2期或主买比缺失/小于1.5一律拒绝】
    """
    super_net = getattr(e, "super_net", 0)
    super_net = float(super_net) if isinstance(super_net, (int, float)) else 0.0
    main_net = getattr(e, "main_net", 0)
    main_net = float(main_net) if isinstance(main_net, (int, float)) else 0.0
    big_net = getattr(e, "big_net", 0)
    big_net = float(big_net) if isinstance(big_net, (int, float)) else (main_net - super_net)
    flow_5m = getattr(e, "flow_5m_inc", 0)
    flow_5m = float(flow_5m) if isinstance(flow_5m, (int, float)) else 0.0
    code = getattr(e, "code", "")
    buy_ratio = getattr(e, "buy_ratio", None)
    buy_ratio = float(buy_ratio) if (isinstance(buy_ratio, (int, float)) and not math.isnan(buy_ratio)) else None

    dominance_cfg = RULE_CONFIG["dominance"]
    absolute_cfg = dominance_cfg["absolute"]
    coalition_cfg = dominance_cfg["coalition"]
    none_label = dominance_cfg["none_label"]

    # 条件 A：绝对主导
    absolute_ratio = float(absolute_cfg["min_super_ratio"])
    if (
        super_net > float(absolute_cfg["min_super_net"])
        and main_net > 0
        and super_net >= main_net * absolute_ratio
    ):
        return "absolute", absolute_cfg["label"]

    # 条件 B：合力主导（严格互斥：20% <= super_ratio < 50% 且 严禁缺数据放行）
    super_ratio = (super_net / main_net) if main_net > 0 else 0.0
    is_coalition_amounts = (
        super_net >= float(coalition_cfg["min_super_net"])
        and big_net > float(coalition_cfg["min_big_net"])
        and float(coalition_cfg["min_super_ratio"]) <= super_ratio < float(coalition_cfg["max_super_ratio_exclusive"])
        and main_net >= float(coalition_cfg["min_main_net"])
        and flow_5m >= float(coalition_cfg["min_flow_5m"])
    )

    if is_coalition_amounts:
        # 硬门槛 1: 主买比（代理值，非真实分笔）必须存在且 >= 1.5（严禁 None/缺数据放行）
        if buy_ratio is None or buy_ratio < float(coalition_cfg["min_buy_ratio"]):
            return "none", none_label

        # 硬门槛 2: 必须有连续至少 2 期且主力与超大单均未衰减（严禁缺历史放行）
        min_snaps = int(coalition_cfg["min_history_snapshots"])
        snaps = (flow_history or {}).get(code) or []
        if len(snaps) >= min_snaps:
            prev_main = snaps[-2].get("main_net", 0)
            prev_super = snaps[-2].get("super_net", 0)
            keep_ratio = 1.0 - float(coalition_cfg["max_decay_pct"]) / 100.0
            if main_net < prev_main * keep_ratio or super_net < prev_super * keep_ratio:
                return "none", none_label
        else:
            # 2026-09-26：本地快照不足时用东财分钟序列核验"连续未衰减"（口径等价：
            # 累计值不下降 ⟺ 窗口增量非负）。主力(f52)与超大单(f56)两列都要通过，
            # 任一列样本不足即视为无法核验，按原规则拒绝——不靠单列放松门槛。
            date = round_series_date()
            series = _flow_minute_series_for(code, date) if date else []
            main_ok = flow_continuity_from_minutes(series, min_snaps, column=1)
            super_ok = flow_continuity_from_minutes(series, min_snaps, column=2)
            if main_ok is not True or super_ok is not True:
                return "none", none_label

        return "coalition", coalition_cfg["label"]

    return "none", none_label


def rank_capital_candidates(
    candidates: List[Enriched], stats: Dict[str, Dict[str, Any]],
    flow_history: Optional[Dict[str, List[Dict[str, Any]]]] = None
) -> List[Dict[str, Any]]:
    """Rank strict-pool candidates by formal flow evidence; annotate sector experiments separately.

    - 主线板块协同分只作为实验字段，不参与正式评分、评级或排序
    - 板块锚点条件: 成交额>20亿 且 主力净额>0 且 超大单主导(A或B) 且 VWAP上方 且 高位回落<2.0%
    - 板块共振条件: 至少3只共振，或锚点外另有2只共振（即锚点>=1 且 共振>=3 或 锚点外>=2）
    - 赋分条件: clean 且 主力>5% 且 VWAP上方 且 超单主导 且 回落<2%
    - 缺少5分钟基准时，正式评级标记未确认
    - 板块内归一化排序兼顾 5分钟净额 与 5分钟净额/成交额
    """
    sector_cfg = SCREENING_CONFIG["sector_boost"]
    score_cfg = SCREENING_CONFIG["capital_rank"]
    # 1. 扫描板块锚点与共振
    sector_anchors: Dict[str, List[Enriched]] = {}
    sector_resonance_counts: Dict[str, int] = {}
    for e in candidates:
        ind = e.industry or ""
        if not ind:
            continue
        if has_resonance(e, stats):
            sector_resonance_counts[ind] = sector_resonance_counts.get(ind, 0) + 1
        dom_type, _ = evaluate_dominance_type(e, flow_history)
        is_anchor = (
            e.amount >= float(sector_cfg["anchor_amount_min"]) and
            e.main_net > 0 and
            dom_type in ("absolute", "coalition") and
            e.price_above_vwap and
            e.high_pull < float(sector_cfg["anchor_high_pullback_max_exclusive"])
        )
        if is_anchor:
            sector_anchors.setdefault(ind, []).append(e)

    ranked: List[Dict[str, Any]] = []
    for e in candidates:
        has_5m = is_number(e.flow_5m_inc)
        quality = stats.get("__meta__") or {}
        resonance_usable = quality.get("resonance_usable", True)
        resonance = has_resonance(e, stats)
        dom_type, dom_label = evaluate_dominance_type(e, flow_history)

        # 0-100 score: current relative flow 55, persistence 20,
        # price confirmation 15, sector confirmation 10.
        main_points = max(
            0.0,
            min(
                float(score_cfg["score_main_max_points"]),
                e.main_pct / float(score_cfg["score_main_pct_scale"]) * float(score_cfg["score_main_max_points"]),
            ),
        )
        super_points = max(
            0.0,
            min(
                float(score_cfg["score_super_max_points"]),
                e.super_pct / float(score_cfg["score_super_pct_scale"]) * float(score_cfg["score_super_max_points"]),
            ),
        )
        persistence_points = 0.0
        if has_5m:
            increment_pct = e.flow_5m_inc / e.amount * 100 if e.amount > 0 else 0.0
            persistence_points = max(
                0.0,
                min(
                    float(score_cfg["score_persistence_max_points"]),
                    increment_pct / float(score_cfg["score_persistence_pct_scale"])
                    * float(score_cfg["score_persistence_max_points"]),
                ),
            )

        if e.price_above_vwap and e.change > float(score_cfg["score_price_change_min_exclusive"]):
            price_points = float(score_cfg["score_price_positive_points"])
        elif e.price_above_vwap:
            price_points = float(score_cfg["score_price_nonpositive_points"])
        else:
            price_points = 0.0
        sector_points = float(score_cfg["score_resonance_points"]) if resonance else 0.0

        # 板块协同加分器 (sector_boost)
        sector_boost = 0.0
        b_preferred = False
        ind = e.industry or ""
        anchors_cnt = len(sector_anchors.get(ind, []))
        has_anchor = anchors_cnt >= 1
        res_cnt = sector_resonance_counts.get(ind, 0)
        non_anchor_res_cnt = max(0, res_cnt - anchors_cnt)
        sector_active = has_anchor and (
            res_cnt >= int(sector_cfg["resonance_total_min"])
            or non_anchor_res_cnt >= int(sector_cfg["non_anchor_resonance_min"])
        )

        risk_status = _row_risk_status(e)
        is_clean = (risk_status == RISK_CLEAN)

        if (
            sector_active
            and is_clean
            and e.main_pct > float(sector_cfg["stock_main_pct_min_exclusive"])
            and e.price_above_vwap
            and dom_type in ("absolute", "coalition")
            and e.high_pull < float(sector_cfg["anchor_high_pullback_max_exclusive"])
        ):
            sector_boost = float(sector_cfg["boost_points"])
            b_preferred = True

        # The formal capital score and rank exclude the unvalidated sector experiment.
        score = main_points + super_points + persistence_points + price_points + sector_points

        reasons: List[str] = []
        if getattr(e, "flow_veto", ""):
            reasons.append(f"❌{e.flow_veto}")
        if e.main_pct > 0:
            reasons.append(f"主力净占比{e.main_pct:.1f}%")
        else:
            reasons.append("主力净流出")
        if dom_type == "absolute":
            reasons.append("超大单绝对主导")
        elif dom_type == "coalition":
            reasons.append("游资机构合力主升")
        if has_5m and e.flow_5m_inc > 0:
            reasons.append("5分钟持续流入")
        if e.price_above_vwap:
            reasons.append("均价线上方")
        if resonance:
            reasons.append("板块共振")
        elif not resonance_usable:
            reasons.append("板块共振数据质量降级，未加分")
        if sector_boost > 0:
            reasons.append(f"主线板块协同实验(+{int(sector_boost)}分，未计入正式评分)")

        if e.flow_status == "疑似派发":
            score -= float(score_cfg["penalty_distribution"])
            reasons.append("疑似派发")
        elif e.flow_status == "价量背离":
            score -= float(score_cfg["penalty_divergence"])
            reasons.append("价量背离")
        if e.main_net < 0:
            score -= float(score_cfg["penalty_main_out"])
        if e.high_pull > float(score_cfg["penalty_high_pull_free_max_inclusive"]):
            score -= min(
                float(score_cfg["penalty_high_pull_max_points"]),
                (e.high_pull - float(score_cfg["penalty_high_pull_free_max_inclusive"]))
                * float(score_cfg["penalty_high_pull_scale"]),
            )
            reasons.append("高位回落偏大")

        score = round(max(0.0, min(100.0, score)), 1)
        if e.flow_status == "疑似派发" or score < float(score_cfg["capital_class_c_score_max_exclusive"]):
            capital_class_candidate = "资金C类"
        elif score >= float(score_cfg["capital_class_a_score_min_inclusive"]) and e.main_net > 0 and e.price_above_vwap:
            capital_class_candidate = "资金A类"
        else:
            capital_class_candidate = "资金B类"
        capital_class_confirmed = has_5m
        capital_class = capital_class_candidate if capital_class_confirmed else "评级未确认"
        if not capital_class_confirmed:
            reasons.append("缺少5分钟基准，正式评级未确认")
        sector_experiment_score = round(min(100.0, score + sector_boost), 1)

        # 板块内归一化弹性得分（兼顾 5分净额与 5分/成交额）
        norm_score = score
        if has_5m and e.amount > 0:
            norm_score += min(
                float(score_cfg["normalized_flow_max_points"]),
                (e.flow_5m_inc / e.amount) * float(score_cfg["normalized_flow_scale"]),
            )

        ranked.append({
            **asdict(e),
            "capital_score": score,
            "capital_class": capital_class,
            "capital_class_candidate": capital_class_candidate,
            "capital_class_confirmed": capital_class_confirmed,
            "sector_experiment_score": sector_experiment_score,
            "capital_data": capital_data_label(e, has_5m),
            "capital_reason": "；".join(reasons),
            "resonance": "是" if resonance else ("数据质量降级" if not resonance_usable else "否"),
            "dominance_type": dom_type,
            "dominance_label": dom_label,
            "sector_boost": sector_boost,
            "b_preferred": b_preferred,
            "_norm_score": norm_score,
        })
    return sorted(ranked, key=lambda r: (-r["_norm_score"], -r["capital_score"], r["code"]))


def _clock_minutes(value: str) -> int:
    hour, minute = (int(part) for part in value.split(":", 1))
    return hour * 60 + minute


def _format_clock(value: str) -> str:
    hour, minute = (int(part) for part in value.split(":", 1))
    return f"{hour:02d}:{minute:02d}"


def _config_is_safe(config: Dict[str, Any]) -> bool:
    try:
        confirmation = int(config["confirmation_snapshots"])
        morning = _clock_minutes(str(config["morning_cutoff"]))
        change = float(config["overheat_change_pct"])
        turnover = float(config["overheat_turnover_pct"])
        age = int(config["signal_age_window_minutes"])
        latch = int(config.get("intersection_latch_minutes", 15))
        pb_min = float(config.get("pullback_min_pct", 0.5))
        pb_max = float(config.get("pullback_max_pct", 1.5))
        pb_vol = float(config.get("pullback_vol_ratio", 0.7))
        late_chg = float(config.get("late_change_pct", 4.6))
        late_vwap = float(config.get("late_vwap_dist_pct", 1.2))
        late_to = float(config.get("late_turnover_pct", 7.0))
        recover = float(config.get("pullback_recover_pct", 0.4))
    except (KeyError, TypeError, ValueError):
        return False
    return (
        2 <= confirmation <= 3
        and 10 * 60 + 45 <= morning <= 11 * 60 + 15
        and 3 <= change <= 5
        and 6 <= turnover <= 10
        and 20 <= age <= 60
        and 5 <= latch <= 30
        and 0.2 <= pb_min <= 1.0
        and 1.0 <= pb_max <= 3.0
        and 0.3 <= pb_vol <= 0.9
        and 3.0 <= late_chg <= 6.0
        and 0.5 <= late_vwap <= 2.5
        and 4.0 <= late_to <= 12.0
        and 0.1 <= recover <= 1.5
        and _clock_minutes(str(config.get("afternoon_start", "13:05"))) == _clock_minutes("13:05")
        and _clock_minutes(str(config.get("afternoon_buy_deadline", "14:20"))) == _clock_minutes("14:20")
    )


def resolve_intersection_config(calibration: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Resolve defaults or a validated automatic calibration candidate.

    Calibration is intentionally conservative: it needs 20 completed T+1/T+3
    outcomes, an in-range candidate, and a metric better than the baseline.
    Otherwise the default configuration is returned without user tuning.
    """
    default = dict(DEFAULT_INTERSECTION_CONFIG)
    if not isinstance(calibration, dict):
        return default, {"version": INTERSECTION_CONFIG_VERSION, "source": "default", "reason": "样本不足，使用默认参数"}
    samples = calibration.get("samples") or []
    # Auto-calibration requires one completed T+1 and T+3 result for each of
    # 20 distinct trading days. A single aggregate return is not sufficient.
    outcomes: List[Dict[str, Any]] = []
    trading_days: set[str] = set()
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        trade_day = sample.get("trade_date") or sample.get("date") or sample.get("session_date")
        t1_return = sample.get("t1_return", sample.get("t1"))
        t3_return = sample.get("t3_return", sample.get("t3"))
        if trade_day and is_number(t1_return) and is_number(t3_return):
            day_text = str(trade_day)
            trading_days.add(day_text)
            outcomes.append(sample)
    candidate = calibration.get("candidate")
    if len(trading_days) < 20 or not isinstance(candidate, dict):
        return default, {"version": INTERSECTION_CONFIG_VERSION, "source": "default", "reason": "样本不足，使用默认参数"}
    merged = {**default, **candidate}
    if not _config_is_safe(merged):
        return default, {"version": INTERSECTION_CONFIG_VERSION, "source": "default", "reason": "候选参数超出安全范围，回退默认参数"}
    baseline_metric = calibration.get("baseline_metric")
    candidate_metric = calibration.get("candidate_metric")
    if not is_number(baseline_metric) or not is_number(candidate_metric) or candidate_metric <= baseline_metric:
        return default, {"version": INTERSECTION_CONFIG_VERSION, "source": "default", "reason": "表现未改善或缺少对照，回退默认参数"}
    version = str(calibration.get("version") or "auto-v1")
    return merged, {"version": version, "source": "auto", "reason": "至少20个已完成T+1/T+3样本且表现改善"}


def load_intersection_calibration() -> Optional[Dict[str, Any]]:
    try:
        payload = json.loads(INTERSECTION_CALIBRATION_FILE.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


# 旧版中文相位 → default-v2 规范相位（状态文件迁移用）
_LEGACY_PHASE_MAP = {
    "准交集": PHASE_PRE,
    "等待转强": PHASE_OBSERVING,
    "观察中": PHASE_OBSERVING,
    "首次交集": PHASE_LATCHED,
    "等待回踩": PHASE_WAIT_RETEST,
    "回踩确认": PHASE_RETEST_READY,
    "可试错": PHASE_RETEST_READY,
    "可新开仓": PHASE_ENTRY,
    "迟到交集": PHASE_LATE,
    "失效": PHASE_INVALID,
    "已过期": PHASE_EXPIRED,
    "信号消失": PHASE_EXPIRED,
}


def _canonical_phase(value: Any) -> str:
    text = str(value or "")
    if text in PHASE_LABELS:
        return text
    return _LEGACY_PHASE_MAP.get(text, PHASE_OBSERVING)


def load_intersection_state() -> Dict[str, Any]:
    """读取按交易日持久化的交集状态；程序重启后未过期锁存信号必须恢复。"""
    try:
        payload = json.loads(INTERSECTION_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("items"), dict):
            for item in payload["items"].values():
                if isinstance(item, dict):
                    item["phase"] = _canonical_phase(item.get("phase"))
            return payload
    except Exception:
        pass
    return {"date": "", "items": {}}


def save_intersection_state(
    items: Dict[str, Dict[str, Any]],
    date_text: str,
    commit: Optional[state_commit.RoundCommit] = None,
) -> None:
    """按交易日原子写入（tmp + os.replace），进程被杀不产生半截文件。

    ``commit`` 非空时只暂存：看板超时/失败的一轮不得提交交集状态。
    """
    for item in items.values():
        if isinstance(item, dict):
            item.setdefault("trade_date", date_text)
    state_commit.write_or_stage(
        commit,
        INTERSECTION_STATE_FILE,
        json.dumps({"date": date_text, "items": items}, ensure_ascii=False, indent=2),
    )


def _parse_intersection_datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except (TypeError, ValueError):
        return None


def _intersection_rejection_reasons(row: Dict[str, Any]) -> List[str]:
    reasons: List[str] = []

    flow_status = str(row.get("flow_status") or "")
    if row.get("flow_veto"):
        reasons.append(str(row["flow_veto"]))
    if flow_status in {"疑似派发", "价量背离"}:
        reasons.append("主力资金反向")
    main_net = row.get("main_net")
    if not is_number(main_net):
        reasons.append("主力资金数据不足")
    elif main_net < 0:
        reasons.append("主力资金反向")
    elif main_net == 0 and flow_status in {"", "数据不足"}:
        reasons.append("主力资金数据不足")

    for field, label, missing_label in (
        ("flow_5m_inc", "5分钟资金反向", "5分钟资金数据不足"),
        ("flow_15m_inc", "15分钟资金反向", "15分钟资金数据不足"),
    ):
        value = row.get(field)
        if not is_number(value):
            reasons.append(missing_label)
        elif value < 0:
            reasons.append(label)
    if flow_status == "数据不足":
        reasons.append("资金数据不足")

    if row.get("price_above_vwap") is False or row.get("vwap_state") != "均价线上方":
        reasons.append("跌破均价线")

    resonance = row.get("resonance")
    if resonance in (None, "", "数据质量降级"):
        reasons.append("数据不足")
    elif resonance != "是":
        reasons.append("无板块共振")

    risk = _row_risk_status(row)
    if risk_blocks_formal_qualification(risk):
        reasons.append(f"公告风险否决({risk})")

    deduped: List[str] = []
    for reason in reasons:
        if reason not in deduped:
            deduped.append(reason)
    return deduped


def _predict_trigger_price(row: Dict[str, Any], missing: Optional[str]) -> Optional[float]:
    """Estimate the price at which the single missing strict-trend condition clears.

    Returns None when the missing condition is structural (e.g. turnover,
    volume, 5-day return) and cannot be expressed as a single trigger price.
    """
    if not missing:
        return None
    prev_close = row.get("prev_close")
    ma5 = row.get("ma5")
    ma10 = row.get("ma10")
    ma20 = row.get("ma20")
    trigger_multiplier = float(SCREENING_CONFIG["strict_trend"]["preintersection_trigger_multiplier"])
    if missing == "当日涨幅" and is_number(prev_close) and prev_close > 0:
        change_min = float(SCREENING_CONFIG["strict_trend"]["change_min_inclusive"])
        return round(prev_close * (1 + change_min / 100), 2)
    if missing == "价格相对MA5" and is_number(ma5) and ma5 > 0:
        return round(ma5 * trigger_multiplier, 2)
    if missing == "价格相对MA10" and is_number(ma10) and ma10 > 0:
        return round(ma10 * trigger_multiplier, 2)
    if missing == "价格相对MA20" and is_number(ma20) and ma20 > 0:
        return round(ma20 * trigger_multiplier, 2)
    # 距60日高点 / 换手率 / 成交额 / 量能 / 5日涨幅 / MA20斜率 / 价格区间 / 流通市值：
    # 结构性条件，无法用单一触发价表达
    return None


def _pre_gates(row: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate the four 准交集 quality gates from a current snapshot row.

    统一生成 gate_failures：失败原因描述"为什么没过"（含实际数值），
    绝不把满足态文案（如"5分钟资金为正"）当失败原因输出。
    """
    gates: Dict[str, Any] = {}
    gate_failures: List[str] = []

    main_net = row.get("main_net")
    main_pct = row.get("main_pct")
    if cfg.get("pre_gate_main_net", True):
        if not is_number(main_net):
            main_ok = False
            gate_failures.append("主力净占比缺失")
        elif main_net <= 0:
            main_ok = False
            if is_number(main_pct):
                gate_failures.append(f"主力净占比未为正({main_pct:.1f}%)")
            else:
                gate_failures.append(f"主力净额未为正({main_net / 1e4:+.0f}万)")
        else:
            main_ok = True
    else:
        main_ok = True

    fund_5m = row.get("flow_5m_inc")
    if cfg.get("pre_gate_flow_5m", True):
        if not is_number(fund_5m):
            flow_ok = False
            gate_failures.append("5分钟资金基准不足")
        elif fund_5m <= 0:
            flow_ok = False
            gate_failures.append(f"5分钟资金未为正({fund_5m / 1e4:+.0f}万)")
        else:
            flow_ok = True
    else:
        flow_ok = True

    above_vwap = row.get("price_above_vwap") is True
    if cfg.get("pre_gate_above_vwap", True):
        vwap_ok = above_vwap
        if not vwap_ok:
            gate_failures.append("价格位于均价线下")
    else:
        vwap_ok = True

    sector_resonance = row.get("resonance") == "是"
    # 板块共振已降为参考项（加权不否决），不再作为准交集门槛
    # 仍保留 resonance 值供评分/展示使用
    res_ok = True
    _ = sector_resonance  # 保留取值供下游使用，避免 lint 警告

    gates["main_net"] = main_ok
    gates["flow_5m"] = flow_ok
    gates["above_vwap"] = vwap_ok
    gates["resonance"] = res_ok
    gates["all"] = not gate_failures
    # funds gates (main+5m) used to distinguish 等待转强 from 观察中
    gates["funds_ok"] = main_ok and flow_ok
    gates["failures"] = gate_failures
    return gates


def _late_filter_reasons(row: Dict[str, Any], cfg: Dict[str, Any]) -> List[str]:
    """迟到过滤：首次交集时任一满足即标记迟到交集，不产生买点。"""
    reasons: List[str] = []
    change = row.get("change")
    vwap = row.get("vwap")
    price = row.get("price")
    turnover = row.get("turnover")
    high_pull = row.get("high_pull")
    vol_ratio = row.get("volume_ratio")
    if is_number(change) and change >= float(cfg["late_change_pct"]):
        reasons.append(f"涨幅过热({change:.1f}%≥{cfg['late_change_pct']}%)")
    if is_number(vwap) and is_number(price) and vwap > 0:
        dist = (price - vwap) / vwap * 100
        if dist >= float(cfg["late_vwap_dist_pct"]):
            reasons.append(f"距VWAP过远({dist:.1f}%≥{cfg['late_vwap_dist_pct']}%)")
    if is_number(turnover) and turnover >= float(cfg["late_turnover_pct"]):
        reasons.append(f"换手过热({turnover:.1f}%≥{cfg['late_turnover_pct']}%)")
    if is_number(high_pull) and high_pull >= float(cfg["late_high_pull_pct"]):
        reasons.append(f"高位回撤({high_pull:.1f}%≥{cfg['late_high_pull_pct']}%)")
    # 单根脉冲大阳线：涨得多、几乎无回撤、巨量
    if (
        is_number(change) and change >= float(cfg["late_pulse_change_pct"])
        and is_number(high_pull) and high_pull <= float(cfg["late_pulse_high_pull_pct"])
        and is_number(vol_ratio) and vol_ratio >= float(cfg["late_pulse_vol_ratio"])
    ):
        reasons.append("单根脉冲大阳线")
    if row.get("resonance") != "是":
        reasons.append("板块无共振")
    return reasons


def _pullback_zone(trigger_price: Optional[float], cfg: Dict[str, Any]) -> str:
    if not is_number(trigger_price) or trigger_price <= 0:
        return "-"
    lo = trigger_price * (1 - float(cfg["pullback_max_pct"]) / 100)
    hi = trigger_price * (1 - float(cfg["pullback_min_pct"]) / 100)
    return f"{lo:.2f}–{hi:.2f}"


def resolve_market_mode(
    breadth: Optional[Dict[str, Any]],
    indices: Optional[List[Dict[str, Any]]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """市场环境分级：宽度 → NORMAL/LIGHT/DOWNGRADE/CASH；指数极端时至少降一级。

    宽度 = 上涨家数 / 有效涨跌家数 × 100。数据缺失按 CASH（fail-closed）。
    """
    c = {**DEFAULT_INTERSECTION_CONFIG, **(cfg or {})}
    degraded_breadth = bool((breadth or {}).get("degraded")) or (breadth or {}).get("resonance_usable") is False
    adv = (breadth or {}).get("adv")
    valid = (breadth or {}).get("valid_change")
    breadth_pct: Optional[float] = None
    if not degraded_breadth and is_number(adv) and is_number(valid) and valid > 0:
        breadth_pct = adv / valid * 100
    reasons: List[str] = []
    if degraded_breadth:
        mode = "CASH"
        q_reason = (breadth or {}).get("quality_reason") or "行情快照不完整/降级"
        reasons.append(f"市场宽度不可用({q_reason})，按空仓环境处理")
    elif breadth_pct is None:
        mode = "CASH"
        reasons.append("市场宽度数据缺失，按空仓环境处理")
    elif breadth_pct >= float(c["market_breadth_normal"]):
        mode = "NORMAL"
    elif breadth_pct >= float(c["market_breadth_light"]):
        mode = "LIGHT"
    elif breadth_pct >= float(c["market_breadth_downgrade"]):
        mode = "DOWNGRADE"
    else:
        mode = "CASH"
    if breadth_pct is not None:
        reasons.append(f"市场宽度{breadth_pct:.1f}%")
    # 指数极端条件（如创业板跌幅≤-5%）：环境至少降一级
    order = ["NORMAL", "LIGHT", "DOWNGRADE", "CASH"]
    extreme_codes = {str(x) for x in (c.get("index_extreme_codes") or [])}
    threshold = float(c["index_extreme_change_pct"])
    for idx in indices or []:
        code = str(idx.get("code") or "")
        change = idx.get("change")
        if code in extreme_codes and is_number(change) and change <= threshold:
            pos = order.index(mode)
            if pos < len(order) - 1:
                mode = order[pos + 1]
            reasons.append(
                f"指数极端({idx.get('name') or code} {change:.1f}%≤{threshold}%)，环境降一级"
            )
            break
    return {
        "market_mode": mode,
        "breadth_pct": round(breadth_pct, 1) if breadth_pct is not None else None,
        "reason": "；".join(reasons),
    }


def _minute_freshness(
    minute_info: Optional[Dict[str, Any]], cfg: Dict[str, Any]
) -> Tuple[bool, Optional[float], str, str]:
    """分钟K新鲜度：返回 (fresh, age_seconds, status, block_reason)。

    过期/缺失/失败的数据不得用于回踩确认，也不得当成资金流出。
    """
    limit = float(cfg.get("minute_fresh_seconds", 180))
    if not minute_info:
        return False, None, "fetch_failed", "分钟K缺失"
    age = minute_info.get("age_seconds")
    status = str(minute_info.get("status") or "")
    if status == "fetch_failed" and not is_number(age):
        return False, None, "fetch_failed", "分钟K获取失败"
    if not is_number(age):
        return False, None, "fetch_failed", "分钟K无有效时间戳"
    if status != "fresh":
        if status == "stale" and age > limit:
            return False, float(age), "stale", f"分钟K过期({age:.0f}秒)"
        return False, float(age), status or "unknown", "分钟K来源时间未验证"
    if age < 0:
        return False, float(age), "stale", "分钟K来源时间晚于当前时间"
    if age > limit:
        return False, float(age), "stale", f"分钟K过期({age:.0f}秒)"
    return True, float(age), "fresh", ""


def compute_pre_intersection(
    strict_ultra_rows: List[Dict[str, Any]],
    confirmation_codes: set,
    diag_by_code: Dict[str, Dict[str, Any]],
    cfg: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """准交集预警：超短池 + 距趋势确认(质量条件)仅差1项 + 前置门槛通过（相位由 evaluate 决定）。

    前置门槛为 主力净额 / 5分钟资金 / 均价线上；板块共振已降为参考项，不单独否决。
    缺失条件与"差一项"判定直接用行内字段（价格相对MA/MA20斜率/当日涨幅/5日涨幅/
    距60高/换手/成交/量能），不含价格区间与流通市值（已由超短池约束），避免错误
    排除哈药(~5.8)等低价强势股。候选行携带 preintersection_missing 与 trigger_price。
    """
    strict_cfg = SCREENING_CONFIG["strict_trend"]
    out: List[Dict[str, Any]] = []
    for r in strict_ultra_rows:
        code = str(r.get("code"))
        if code in confirmation_codes:
            continue  # 已进入正式交集，不算准交集
        checks = [
            ("价格相对MA5", is_number(r.get("ma5")) and r["price"] > r["ma5"]),
            ("价格相对MA10", is_number(r.get("ma10")) and r["price"] > r["ma10"]),
            ("价格相对MA20", is_number(r.get("ma20")) and r["price"] > r["ma20"]),
            ("MA20斜率", is_number(r.get("prev_ma20")) and r["ma20"] > r["prev_ma20"]),
            (
                "当日涨幅",
                is_number(r.get("change"))
                and float(strict_cfg["change_min_inclusive"]) <= r["change"] <= float(strict_cfg["change_max_inclusive"]),
            ),
            (
                "5日涨幅",
                is_number(r.get("five_ret")) and r["five_ret"] <= float(strict_cfg["five_ret_max_inclusive"]),
            ),
            (
                "距60日高点",
                is_number(r.get("dist60")) and r["dist60"] <= float(strict_cfg["dist60_max_inclusive"]),
            ),
            (
                "换手率",
                is_number(r.get("turnover"))
                and float(strict_cfg["turnover_min_inclusive"]) <= r["turnover"] <= float(strict_cfg["turnover_max_inclusive"]),
            ),
            (
                "成交额",
                is_number(r.get("amount")) and r["amount"] > float(strict_cfg["amount_min_exclusive"]),
            ),
            (
                "量能相对5日",
                is_number(r.get("vol_vs_avg5")) and r["vol_vs_avg5"] <= float(strict_cfg["vol_vs_avg5_max_inclusive"]),
            ),
        ]
        failures = [name for name, ok in checks if not ok]
        trend_missing_count = len(failures)
        if trend_missing_count != 1:
            continue  # 距趋势确认不止差1项
        missing = failures[0]
        row = dict(r)
        gates = _pre_gates(r, cfg)
        gate_failures = list(gates.get("failures") or [])
        # 准交集硬门槛：差1项 且 无任何 gate_failures。
        # 有任何 gate_failures 时只能进入"观察中·门槛未过"，不得进入准交集。
        pre_intersection_eligible = trend_missing_count == 1 and not gate_failures
        if pre_intersection_eligible:
            phase = "准交集"
        elif gates.get("funds_ok") and not gates.get("above_vwap"):
            phase = "等待转强"   # 资金+共振已确认，仅价格低于VWAP（仍属观察，不预警买点）
        else:
            phase = "观察中"     # 前置门槛未过，不进入预警
        risk = _row_risk_status(r)
        row["intersection_phase"] = phase
        row["pre_intersection_eligible"] = pre_intersection_eligible
        row["preintersection_missing"] = missing
        row["trigger_price"] = _predict_trigger_price(r, missing)
        row["_gates"] = gates
        row["gate_failures"] = gate_failures
        row["gate_failure_text"] = "；".join(gate_failures) if gate_failures else "全部通过"
        row["risk_note"] = (
            risk_note_text(risk) if (phase in ("准交集", "等待转强") and risk != RISK_CLEAN) else ""
        )
        out.append(row)
    return out


def evaluate_intersection_states(
    intersection_rows: List[Dict[str, Any]],
    pre_rows: List[Dict[str, Any]],
    previous_state: Dict[str, Dict[str, Any]],
    now: datetime,
    config: Optional[Dict[str, Any]] = None,
    snapshot_id: Optional[str] = None,
    risk_map: Optional[Dict[str, str]] = None,
    minute_map: Optional[Dict[str, Dict[str, Any]]] = None,
    market_context: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """default-v2 严格顺序状态机。

    OBSERVING → PRE_INTERSECTION → INTERSECTION_LATCHED → WAIT_RETEST
      → RETEST_READY → ENTRY_ELIGIBLE
    任意阶段 → INVALID；任意锁存阶段 → EXPIRED；首次交集过热 → LATE_INTERSECTION。
    禁止同一轮快照跳级（每快照最多前进一级）。

    - snapshot_id：独立快照标识（报告数据时间/行情批次），连续确认按不同
      snapshot_id 计数，同一份数据不得重复计数。
    - risk_map：按代码索引的统一公告风险，状态机不重新查询/解析风险。
    - minute_map：code -> {age_seconds,status,last_bar_at,close_5m,vwap_5m,vol_5m}；
      分钟K过期(>minute_fresh_seconds)是回踩确认硬否决，但不推断资金流出。
    - market_context：{market_mode, breadth_pct, reason}；CASH 一律禁止新开仓。
    每个快照只读取"当前可见字段 + 已持久化历史"，不使用任何未来数据。
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    cfg = {**DEFAULT_INTERSECTION_CONFIG, **(config or {})}
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    date_text = now.strftime("%Y-%m-%d")
    latch_window = int(cfg["intersection_latch_minutes"])
    pre_need = max(1, int(cfg.get("pre_confirm_snapshots", 2)))
    retest_need = max(1, int(cfg.get("retest_confirm_snapshots", 2)))
    deadline_seconds = _clock_minutes(str(cfg["afternoon_buy_deadline"])) * 60
    now_seconds = now.hour * 3600 + now.minute * 60 + now.second
    past_deadline = now_seconds > deadline_seconds

    snap_id = str(snapshot_id or now_text)
    risk_map = risk_map or {}
    minute_map = minute_map or {}
    mctx = market_context or {}
    market_mode = str(mctx.get("market_mode") or "NORMAL")
    breadth_pct = mctx.get("breadth_pct")

    current_inter: Dict[str, Dict[str, Any]] = {str(r.get("code")): r for r in intersection_rows}
    current_pre: Dict[str, Dict[str, Any]] = {str(r.get("code")): r for r in pre_rows}

    next_state: Dict[str, Dict[str, Any]] = {
        code: dict(value) for code, value in (previous_state or {}).items()
    }
    results: List[Dict[str, Any]] = []

    LATCHED_FAMILY = {PHASE_LATCHED, PHASE_WAIT_RETEST, PHASE_RETEST_READY, PHASE_ENTRY, PHASE_LATE}

    def _risk_for(code: str, row: Dict[str, Any]) -> str:
        # 需求2：所有模块从同一份按代码索引的公告风险结果读取；缺失=unknown
        if code in risk_map:
            status = str(risk_map[code])
            return status if status else RISK_UNKNOWN
        return _row_risk_status(row)

    def _entry_allowed(risk: str, flow_veto: str = "") -> Tuple[bool, str]:
        """新开仓资格 = 公告非一票否决 + 超大单非负 + 未过14:20 + 市场环境非CASH。

        框架一票否决有两条在这台状态机上生效：公告 avoid/unknown，以及超大单为负。
        watch_risk 仅减分，不阻断状态资格（见 选股框架.md「一、信号与建仓门禁」）。
        DOWNGRADE 环境的附加条件（clean+共振+回踩确认）已是 ENTRY_ELIGIBLE
        的必要条件；CASH 一律禁止。
        """
        if risk_blocks_formal_qualification(risk):
            return False, f"公告风险否决({risk})"
        if flow_veto:
            return False, f"{flow_veto}（框架一票否决）"
        if past_deadline:
            return False, "已过新开仓截止，仅供明日观察"
        if market_mode == "CASH":
            return False, f"市场环境CASH(宽度{breadth_pct}%)，暂停新开仓"
        return True, ""

    def _parse_quote_ts(row: Dict[str, Any]) -> Optional[float]:
        return _breakout_snapshot_epoch(row.get("timestamp") or row.get("f124"))

    def _parse_minute_bar_ts(minute_info: Optional[Dict[str, Any]]) -> Optional[float]:
        return _breakout_snapshot_epoch((minute_info or {}).get("last_bar_at"))

    def _count_confirm(
        item: Dict[str, Any],
        count_key: str,
        snap_key: str,
        passed: bool,
        *,
        row: Optional[Dict[str, Any]] = None,
        minute_info: Optional[Dict[str, Any]] = None,
        check_minute: bool = False,
    ) -> int:
        """连续确认按独立新证据计数：同时校验批次 snap_id 与单股来源行情/分时时间严格递增。

        避免“其他股票更新了全市场最大 f124，但目标股行情或分时未更新/时间倒退”时重复计次。
        """
        if item.get(snap_key) == snap_id:
            return int(item.get(count_key) or 0)

        q_ts_key = f"{snap_key}_quote_ts"
        m_ts_key = f"{snap_key}_minute_ts"
        cur_q_ts = _parse_quote_ts(row or {})
        prev_q_ts = item.get(q_ts_key)
        cur_m_ts = _parse_minute_bar_ts(minute_info) if check_minute else None
        prev_m_ts = item.get(m_ts_key) if check_minute else None

        if cur_q_ts is None or (check_minute and cur_m_ts is None):
            item[count_key] = 0
            return 0

        # 单股行情时间重复或倒退：不算新证据（不重复计次，也不因旧数据清零）
        if prev_q_ts is not None and cur_q_ts <= float(prev_q_ts):
            return int(item.get(count_key) or 0)
        # 回踩确认场景下，若分时 bar 时间戳存在且未递增（重复或倒退），同样不计新确认
        if check_minute and cur_m_ts is not None and prev_m_ts is not None and cur_m_ts <= float(prev_m_ts):
            return int(item.get(count_key) or 0)

        item[snap_key] = snap_id
        item[q_ts_key] = cur_q_ts
        if check_minute:
            item[m_ts_key] = cur_m_ts
        item[count_key] = (int(item.get(count_key) or 0) + 1) if passed else 0
        return item[count_key]

    def _expires_text(base: datetime) -> str:
        return (base + timedelta(minutes=latch_window)).strftime("%Y-%m-%d %H:%M:%S")

    def _emit(row: Dict[str, Any], item: Dict[str, Any], display_label: Optional[str] = None) -> None:
        code = str(row.get("code"))
        phase_code = _canonical_phase(item.get("phase"))
        label = display_label or PHASE_LABELS.get(phase_code, phase_code)
        risk = item.get("risk_status") or _risk_for(code, row)
        first = _parse_intersection_datetime(item.get("first_intersection_at")) or now
        age = round(max(0.0, (now - first).total_seconds() / 60), 1)
        minute_info = minute_map.get(code)
        fresh, m_age, m_status, _m_block = _minute_freshness(minute_info, cfg)
        flow_veto = str(row.get("flow_veto") or "")
        allowed, block = _entry_allowed(risk, flow_veto)
        entry_blocks: List[str] = []
        gate_failures = row.get("gate_failures") or []
        if isinstance(gate_failures, str):
            gate_failures = [gate_failures]
        gate_failures = [str(value) for value in gate_failures if str(value)]
        if phase_code == PHASE_ENTRY:
            if code not in current_inter:
                entry_blocks.append("本轮未出现在双池交集")
            else:
                current_gates = _pre_gates(current_inter[code], cfg)
                gate_failures.extend(
                    str(value) for value in (current_gates.get("failures") or []) if str(value)
                )
            gate_failures = list(dict.fromkeys(gate_failures))
            entry_blocks.extend(gate_failures)
            if not fresh:
                entry_blocks.append(f"分钟K证据{m_status}")
            if not allowed:
                entry_blocks.append(block)
        eligible = phase_code == PHASE_ENTRY and not entry_blocks
        entry_block = "；".join(dict.fromkeys(entry_blocks))
        if phase_code != PHASE_ENTRY:
            entry_block = item.get("entry_block_reason") or ("" if allowed else block)
        row.update({
            "intersection_phase": label,
            "phase_code": phase_code,
            "intersection_state": label,            # 兼容旧前端字段
            "signal_age_minutes": age,
            "signal_age": f"{age:.1f}分钟",
            "first_pre_at": item.get("first_pre_at"),
            "first_intersection_at": item.get("first_intersection_at"),
            "preintersection_at": item.get("first_pre_at") or item.get("preintersection_at"),
            "preintersection_missing": item.get("preintersection_missing") or row.get("preintersection_missing"),
            "trigger_price": item.get("trigger_price") if item.get("trigger_price") is not None else row.get("trigger_price"),
            "trigger_vwap": item.get("trigger_vwap"),
            "trigger_high": item.get("trigger_high"),
            "trigger_flow_5m": item.get("trigger_flow_5m"),
            "trigger_sector_strength": item.get("trigger_sector_strength"),
            "expires_at": item.get("expires_at"),
            "consecutive_confirmations": int(item.get("consecutive_confirmations") or 0),
            "pullback_pct": item.get("pullback_pct"),
            "late_flag": bool(item.get("late_flag")),
            "late_reasons": item.get("late_reasons") or [],
            "late_reason": "；".join(item.get("late_reasons") or []) or "无",
            "invalid_reason": item.get("invalid_reason"),
            "failure_reason": item.get("invalid_reason") or item.get("failure_reason") or "-",
            "data_block_reason": item.get("data_block_reason") or "",
            "pullback_zone": _pullback_zone(item.get("trigger_high") or item.get("trigger_price"), cfg),
            "actionable": eligible,
            "new_open_eligible": eligible,
            "new_entry_allowed": allowed,
            "entry_block_reason": entry_block,
            "risk_note": risk_note_text(risk),
            "announcement_risk": risk,
            "risk_status": risk,
            "minute_data_fresh": fresh,
            "minute_data_stale": m_status != "fresh",
            "minute_status": m_status,
            "minute_age_seconds": m_age,
            "minute_last_bar_at": (minute_info or {}).get("last_bar_at"),
            "market_mode": market_mode,
            "market_breadth_pct": breadth_pct,
            "past_entry_deadline": past_deadline,
            "deadline_note": "已过新开仓截止，仅供明日观察" if past_deadline else "",
            "gate_failures": gate_failures,
            "gate_failure_text": (
                "；".join(gate_failures) or "全部通过"
                if phase_code == PHASE_ENTRY
                else row.get("gate_failure_text") or "全部通过"
            ),
            "intersection_config_version": str(cfg.get("version", INTERSECTION_CONFIG_VERSION)),
            "intersection_config_source": str(cfg.get("source", "default")),
        })
        results.append(row)

    def _step_retest(item: Dict[str, Any], row: Dict[str, Any], code: str, risk: str) -> None:
        """已锁存(非迟到)信号的严格顺序推进：LATCHED→WAIT_RETEST→RETEST_READY→ENTRY_ELIGIBLE。

        每快照最多前进一级；失效条件命中立即 INVALID。
        分钟K过期时不得推进到 RETEST_READY/ENTRY_ELIGIBLE，也不推断资金流出。
        """
        phase = _canonical_phase(item.get("phase"))
        price = row.get("price")
        vwap = row.get("vwap")
        flow5 = row.get("flow_5m_inc")
        flow15 = row.get("flow_15m_inc")
        resonance = row.get("resonance") == "是"

        # 更新触发后高点（回踩幅度基准）
        trigger_high = item.get("trigger_high") or item.get("trigger_price")
        for candidate_high in (row.get("high"), price):
            if is_number(candidate_high) and is_number(trigger_high):
                trigger_high = max(trigger_high, candidate_high)
            elif is_number(candidate_high) and trigger_high is None:
                trigger_high = candidate_high
        item["trigger_high"] = trigger_high

        minute_info = minute_map.get(code)
        fresh, _m_age, m_status, m_block = _minute_freshness(minute_info, cfg)
        close_5m = (minute_info or {}).get("close_5m")
        vwap_5m = (minute_info or {}).get("vwap_5m")
        vol_5m = (minute_info or {}).get("vol_5m")
        impulse = item.get("impulse_5m_volume")
        if not is_number(impulse) and is_number(vol_5m) and fresh:
            item["impulse_5m_volume"] = vol_5m   # 迟补启动量基准（首次可用的新鲜分钟量）
            impulse = vol_5m

        pullback_pct = None
        if is_number(trigger_high) and trigger_high > 0 and is_number(price):
            pullback_pct = (trigger_high - price) / trigger_high * 100
        item["pullback_pct"] = round(pullback_pct, 2) if pullback_pct is not None else None

        # ── 立即失效条件（需求7）──
        below_vwap_snap = (row.get("price_above_vwap") is False) or (
            is_number(vwap) and is_number(price) and vwap > 0 and price < vwap
        )
        # 分钟K新鲜时用 close_5m/vwap_5m 判定；过期/缺失时退回快照VWAP，
        # 绝不把分钟数据缺失当成资金流出。
        if fresh and is_number(close_5m) and is_number(vwap_5m):
            below_vwap = close_5m < vwap_5m
        else:
            below_vwap = below_vwap_snap
        if below_vwap and is_number(flow5) and flow5 <= 0:
            item["phase"] = PHASE_INVALID
            item["invalid_reason"] = "跌破VWAP且5分钟资金转负"
            return
        if pullback_pct is not None and pullback_pct > float(cfg["pullback_max_pct"]):
            item["phase"] = PHASE_INVALID
            item["invalid_reason"] = f"回撤超限({pullback_pct:.1f}%>{cfg['pullback_max_pct']}%)"
            return
        if not resonance:
            item["phase"] = PHASE_INVALID
            item["invalid_reason"] = "板块共振消失"
            return

        # 首次交集只记录启动事件：下一快照才进入等待回踩（禁止同轮跳级）
        if phase == PHASE_LATCHED:
            item["phase"] = PHASE_WAIT_RETEST
            item["consecutive_confirmations"] = 0
            item["last_confirm_snapshot_id"] = None
            return

        # ── 回踩确认条件（需求3/7）──
        volume_contracted = (
            is_number(vol_5m) and is_number(impulse) and impulse > 0
            and vol_5m <= impulse * float(cfg["pullback_vol_ratio"])
        )
        retest_structure_ok = (
            pullback_pct is not None
            and float(cfg["pullback_min_pct"]) <= pullback_pct <= float(cfg["pullback_max_pct"])
            and volume_contracted
            and fresh                      # 分钟K过期 → 硬否决回踩确认
        )
        retest_confirmed = (
            retest_structure_ok
            and is_number(close_5m) and is_number(vwap_5m) and close_5m >= vwap_5m
            and is_number(flow5) and flow5 > 0
            and is_number(flow15) and flow15 > 0
            and resonance
            and risk_allows_state_qualification(risk)   # avoid/unknown 一票否决；watch_risk 仅减分
        )
        if not fresh:
            retest_confirmed = False
            item["data_block_reason"] = m_block
        elif _parse_quote_ts(row) is None or _parse_minute_bar_ts(minute_info) is None:
            retest_confirmed = False
            item["data_block_reason"] = "个股行情或分钟K缺少有效来源时间"
        else:
            item["data_block_reason"] = ""
        item["retest_confirmed"] = bool(retest_confirmed)

        count = _count_confirm(
            item,
            "consecutive_confirmations",
            "last_confirm_snapshot_id",
            retest_confirmed,
            row=row,
            minute_info=minute_info,
            check_minute=True,
        )

        if phase == PHASE_WAIT_RETEST:
            if retest_confirmed and count >= 1:
                item["phase"] = PHASE_RETEST_READY   # 第1次确认
            return
        if phase == PHASE_RETEST_READY:
            if not retest_confirmed:
                item["phase"] = PHASE_WAIT_RETEST    # 确认中断，回到等待并重新计数
                item["consecutive_confirmations"] = 0
                return
            if count >= retest_need:                 # 连续第2次确认（不同快照）
                allowed, block = _entry_allowed(risk, str(row.get("flow_veto") or ""))
                if allowed and not past_deadline:    # 两次确认都必须在14:20前完成
                    item["phase"] = PHASE_ENTRY
                    item["entry_confirmed_at"] = now_text
                    item["entry_block_reason"] = ""
                else:
                    item["entry_block_reason"] = block
            return
        if phase == PHASE_ENTRY:
            # 维持资格需条件持续成立；结构失守但未触发失效 → 退回等待回踩
            if not retest_confirmed:
                item["phase"] = PHASE_WAIT_RETEST
                item["consecutive_confirmations"] = 0
                item["invalid_reason"] = None
            return

    def _new_item(code: str) -> Dict[str, Any]:
        return {
            "trade_date": date_text,
            "code": code,
            "phase": PHASE_OBSERVING,
            "first_pre_at": None,
            "first_intersection_at": None,
            "trigger_price": None,
            "trigger_vwap": None,
            "trigger_high": None,
            "expires_at": None,
            "consecutive_confirmations": 0,
            "last_snapshot_at": None,
            "last_minute_bar_at": None,
            "invalid_reason": None,
        }

    # ── 1) 当前正式交集行（锁存事件 + 迟到过滤 + 严格顺序推进）──
    for code, row in current_inter.items():
        old = next_state.get(code)
        item = dict(old) if old else _new_item(code)
        cur_phase = _canonical_phase(item.get("phase"))
        item["trade_date"] = date_text
        item["active"] = True
        item["last_seen_at"] = now_text
        item["last_snapshot_at"] = now_text
        item["name"] = row.get("name") or item.get("name")
        risk = _risk_for(code, row)
        item["risk_status"] = risk
        minute_info = minute_map.get(code)
        if (minute_info or {}).get("last_bar_at"):
            item["last_minute_bar_at"] = minute_info["last_bar_at"]

        if cur_phase == PHASE_EXPIRED:
            # 过期后重新出现在交集：视为全新启动事件
            item = _new_item(code)
            item["active"] = True
            item["last_seen_at"] = now_text
            item["last_snapshot_at"] = now_text
            item["name"] = row.get("name")
            item["risk_status"] = risk
            cur_phase = PHASE_OBSERVING

        if cur_phase == PHASE_INVALID:
            # 当日失效信号不复活，不产生买点
            _emit(row, item)
            next_state[code] = item
            continue

        if not item.get("first_intersection_at"):
            # 首次交集事件：锁存触发信息 + 迟到过滤（只记录启动，不产生买点）
            item["first_intersection_at"] = now_text
            item["trigger_price"] = row.get("price")
            item["trigger_vwap"] = row.get("vwap")
            item["trigger_high"] = row.get("high") if is_number(row.get("high")) else row.get("price")
            item["trigger_flow_5m"] = row.get("flow_5m_inc")
            item["trigger_sector_strength"] = row.get("resonance")
            item["impulse_5m_volume"] = (minute_info or {}).get("vol_5m")
            item["expires_at"] = _expires_text(now)
            late_reasons = _late_filter_reasons(row, cfg)
            if late_reasons:
                item["late_flag"] = True
                item["late_reasons"] = late_reasons
                item["phase"] = PHASE_LATE          # 首次交集过热 → 迟到交集
            else:
                item["late_flag"] = False
                item["late_reasons"] = []
                item["phase"] = PHASE_LATCHED       # 启动事件，不直接产生买点
                item["consecutive_confirmations"] = 0
                item["last_confirm_snapshot_id"] = None
        else:
            item["expires_at"] = _expires_text(now)  # 仍在交集内，刷新锁存期
            if item.get("late_flag"):
                item["phase"] = PHASE_LATE
            else:
                _step_retest(item, row, code, risk)
        _emit(row, item)
        next_state[code] = item

    # ── 2) 准交集候选（未同时在正式交集）──
    for code, row in current_pre.items():
        if code in current_inter:
            continue
        old = next_state.get(code)
        item = dict(old) if old else _new_item(code)
        cur_phase = _canonical_phase(item.get("phase"))
        item["trade_date"] = date_text
        item["active"] = True
        item["last_seen_at"] = now_text
        item["last_snapshot_at"] = now_text
        item["name"] = row.get("name") or item.get("name")
        risk = _risk_for(code, row)
        item["risk_status"] = risk

        # 已锁存过交集的股票掉回准交集候选：保持锁存相位，检查过期
        if item.get("first_intersection_at") and cur_phase in LATCHED_FAMILY | {PHASE_INVALID}:
            expires = _parse_intersection_datetime(item.get("expires_at"))
            if cur_phase != PHASE_INVALID and expires and now > expires:
                item["phase"] = PHASE_EXPIRED
                item["invalid_reason"] = item.get("invalid_reason") or "锁存期满"
                item["active"] = False
            _emit(row, item)
            next_state[code] = item
            continue

        gate_failures = row.get("gate_failures") or []
        eligible = bool(row.get("pre_intersection_eligible"))
        count = _count_confirm(
            item,
            "pre_confirmations",
            "last_pre_snapshot_id",
            eligible,
            row=row,
            check_minute=False,
        )

        display: Optional[str] = None
        if eligible and count >= pre_need:
            if not item.get("first_pre_at"):
                item["first_pre_at"] = now_text
                item["preintersection_at"] = now_text
            item["phase"] = PHASE_PRE
            item["preintersection_missing"] = row.get("preintersection_missing")
            if item.get("trigger_price") is None:
                item["trigger_price"] = row.get("trigger_price")
            item["invalid_reason"] = None
            item["pre_note"] = ""
        elif eligible:
            item["phase"] = PHASE_OBSERVING
            item["pre_note"] = f"准交集候选·连续确认{count}/{pre_need}"
            display = "观察中"
        else:
            # 有任何 gate_failures：只能"观察中·门槛未过"，不得进入准交集
            if cur_phase == PHASE_PRE:
                item["pre_exit_reason"] = "；".join(gate_failures) or "门槛回落"
                item["pre_exit_at"] = now_text
            item["phase"] = PHASE_OBSERVING
            item["pre_note"] = "观察中·门槛未过" if gate_failures else "观察中"
            # 等待转强：资金+共振已过、仅VWAP下（仍属观察，不预警买点）
            row_label = row.get("intersection_phase")
            display = row_label if row_label == "等待转强" else "观察中"
        row["pre_note"] = item.get("pre_note") or ""
        row["pre_exit_reason"] = item.get("pre_exit_reason") or ""
        _emit(row, item, display)
        next_state[code] = item

    # ── 3) 本快照掉出候选的锁存信号：latch 窗口内保留，超期 EXPIRED ──
    for code, item in list(next_state.items()):
        if code in current_inter or code in current_pre:
            continue
        cur_phase = _canonical_phase(item.get("phase"))
        if not item.get("first_intersection_at"):
            # 从未锁存：准交集/观察状态掉出候选 → 回到观察，重置确认计数
            if cur_phase == PHASE_PRE:
                item["phase"] = PHASE_OBSERVING
                item["pre_exit_reason"] = "跌出准交集候选"
                item["pre_exit_at"] = now_text
            item["pre_confirmations"] = 0
            item["active"] = False
            continue
        expires = _parse_intersection_datetime(item.get("expires_at"))
        first = _parse_intersection_datetime(item.get("first_intersection_at"))
        deadline_dt = expires or (first + timedelta(minutes=latch_window) if first else None)
        if deadline_dt and now > deadline_dt:
            if cur_phase not in (PHASE_INVALID, PHASE_EXPIRED):
                item["phase"] = PHASE_EXPIRED
                item["invalid_reason"] = item.get("invalid_reason") or "锁存期满"
            item["active"] = False
            continue
        # 仍在锁存窗口内：保留最后相位（无当前快照，不推进、不失效）
        synth = {
            "code": code,
            "name": item.get("name") or code,
            "price": item.get("trigger_price"),
            "change": None,
            "risk_status": item.get("risk_status") or RISK_UNKNOWN,
            "latched_hold": True,
        }
        _emit(synth, item)

    return results, next_state


def _sanitize_for_json(obj: Any) -> Any:
    """Recursively replace NaN/Inf with None for JSON serialization."""
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_for_json(v) for v in obj]
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj


WATCHLIST_BREAKOUT_STATE_PATH = runtime_paths.state_file("watchlist_breakout_state.json")


def load_watchlist_breakout_state() -> Dict[str, Dict[str, Any]]:
    """加载观察池突破状态机跨快照持久化数据。"""
    try:
        if WATCHLIST_BREAKOUT_STATE_PATH.exists():
            data = json.loads(WATCHLIST_BREAKOUT_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_watchlist_breakout_state(
    items: Dict[str, Dict[str, Any]],
    date_str: str,
    commit: Optional[state_commit.RoundCommit] = None,
) -> None:
    """持久化保存观察池突破状态机（临时文件 + os.replace 原子写入）。"""
    payload = {"date": date_str, "items": items}
    state_commit.write_or_stage(
        commit, WATCHLIST_BREAKOUT_STATE_PATH, json.dumps(payload, ensure_ascii=False, indent=2)
    )


def _breakout_snapshot_epoch(value: Any) -> Optional[float]:
    """Normalize a source quote timestamp or persisted ISO timestamp to epoch seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.timestamp()


def evaluate_watchlist_breakout_states(
    watchlist_items: List[Dict[str, Any]],
    enriched_by_code: Dict[str, Enriched],
    stats: Dict[str, Dict[str, Any]],
    flow_history: Optional[Dict[str, List[Dict[str, Any]]]],
    previous_state: Dict[str, Dict[str, Any]],
    now: datetime,
    risk_map: Optional[Dict[str, str]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """
    明日观察池突破升级状态机（来源：选股框架.md 8/21 权威定版）：
    流转路径: WATCHING → TRIGGERED → CONFIRMED → B_BREAKOUT → A_STRICT
    - 跨交易日合并：将昨日已持久化的观察池标的与今日新候选求并集，确保昨日标的在次日开盘能无缝流转
    - 09:30–09:40 原则上只观察（不可直升 B_BREAKOUT/A_STRICT）
    - 至少 2 个来源行情时间递增的快照确认；重复消费同一行情不计数
    - avoid 一票否决
    - 超过追高禁区、跌回触发价或 5 分钟转负立即降级重置
    """
    breakout_cfg = RULE_CONFIG["screening"]["breakout"]
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    now_minutes = now.hour * 60 + now.minute
    is_morning_observe = (
        _clock_minutes(str(breakout_cfg["morning_observe_start"]))
        <= now_minutes
        < _clock_minutes(str(breakout_cfg["morning_observe_end"]))
    )
    next_state: Dict[str, Dict[str, Any]] = {}
    evaluated_watchlist: List[Dict[str, Any]] = []

    # 1. 跨日观察池合并：将昨日持久化标的与今日新候选合并（昨日标的保留其触发价基准）
    merged_items_map: Dict[str, Dict[str, Any]] = {}
    for p_code, p_item in (previous_state or {}).items():
        if p_code:
            merged_items_map[p_code] = {
                "code": p_code,
                "name": p_item.get("name", p_code),
                "trigger": p_item.get("trigger_price", p_item.get("trigger", 0)),
                "buy_zone": p_item.get("buy_zone", "-"),
                "invalid": p_item.get("invalid", 0),
                "no_chase": p_item.get(
                    "no_chase",
                    f">{float(p_item.get('trigger_price', 0)) * float(breakout_cfg['no_chase_multiplier']):.2f}不追",
                ),
                "industry": p_item.get("industry", "-"),
                "structure": p_item.get("structure", "观察池追踪"),
                "reason": p_item.get("reason", "昨日观察池延续"),
            }
    for item in watchlist_items:
        code = item.get("code", "")
        if code:
            merged_items_map[code] = {**merged_items_map.get(code, {}), **item}

    for code, item in merged_items_map.items():
        trigger_price = float(item.get("trigger", 0))
        no_chase_str = str(item.get("no_chase", ""))
        m_chase = re.search(r">([\d.]+)不追", no_chase_str)
        no_chase_price = (
            float(m_chase.group(1))
            if m_chase
            else trigger_price * float(breakout_cfg["no_chase_multiplier"])
        )

        e = enriched_by_code.get(code)
        prev = (previous_state or {}).get(code) or {}
        prev_phase = prev.get("phase", "WATCHING")
        confirm_count = prev.get("confirm_count", 0)
        source_snapshot_id = _breakout_snapshot_epoch(getattr(e, "timestamp", None)) if e else None
        previous_snapshot_id = _breakout_snapshot_epoch(prev.get("last_snapshot_id"))
        last_snapshot_id = previous_snapshot_id

        p_val = getattr(e, "price", None)
        cur_price = float(p_val) if isinstance(p_val, (int, float)) else float(item.get("price", 0))
        f5_val = getattr(e, "flow_5m_inc", None)
        flow_5m = float(f5_val) if isinstance(f5_val, (int, float)) else 0.0
        above_vwap = bool(getattr(e, "price_above_vwap", False))
        dom_type, dom_label = evaluate_dominance_type(e, flow_history) if e else ("none", "✗")
        res = has_resonance(e, stats) if e else False

        # 公告风控解析（优先从 risk_map 获取，次选 _row_risk_status）
        risk = RISK_UNKNOWN
        if risk_map and code in risk_map:
            risk = risk_map[code]
        elif e:
            risk = _row_risk_status(e)
        else:
            risk = _row_risk_status(item)

        # 状态机判定
        cur_phase = "WATCHING"
        breakout_class = "WATCHING"
        status_note = "处于触发价下方观察"

        if risk == RISK_AVOID:
            cur_phase = "INVALID"
            breakout_class = "INVALID"
            confirm_count = 0
            status_note = f"公告风控 {RISK_AVOID} 否决"
        elif risk == RISK_UNKNOWN:
            # 公告 unknown 与 avoid 同为一票否决语义：可以继续展示“数据不足”的观察信息，
            # 但不得输出 TRIGGERED/CONFIRMED/B_BREAKOUT/A_STRICT 等看似升级的状态
            # （选股框架.md：公告 unknown 禁止正式买入建议）。
            confirm_count = 0
            cur_phase = "WATCHING"
            breakout_class = "WATCHING"
            status_note = "公告检查不可用（unknown），仅观察不升级"
        elif cur_price > no_chase_price:
            cur_phase = "OVER_CHASE"
            breakout_class = "WATCHING"
            confirm_count = 0
            status_note = f"超过追高禁区({cur_price:.2f} > {no_chase_price:.2f})"
        elif cur_price < trigger_price:
            # 跌回触发价下方立即降级重置
            confirm_count = 0
            cur_phase = "WATCHING"
            breakout_class = "WATCHING"
            status_note = "处于触发价下方观察"
        elif flow_5m < 0:
            # 5分钟增量转负立即降级重置
            confirm_count = 0
            cur_phase = "WATCHING"
            breakout_class = "WATCHING"
            status_note = f"5分钟增量转负({flow_5m/10000:.0f}万 < 0)立即降级"
        elif cur_price >= trigger_price:
            # 价格突破触发价且 5分增量 >= 500万
            if flow_5m >= float(breakout_cfg["flow_5m_min"]):
                if prev_phase in ("TRIGGERED", "CONFIRMED", "B_BREAKOUT", "A_STRICT"):
                    # Only a newer source quote is an additional confirmation.
                    snapshot_note = ""
                    if (
                        source_snapshot_id is not None
                        and previous_snapshot_id is not None
                        and source_snapshot_id > previous_snapshot_id
                    ):
                        confirm_count += 1
                        last_snapshot_id = source_snapshot_id
                    elif previous_snapshot_id is None and source_snapshot_id is not None:
                        # Legacy state had no source ID. Establish a baseline,
                        # and discard unprovable legacy confirmations. This is at
                        # most the first source-time-backed confirmation.
                        confirm_count = 1
                        last_snapshot_id = source_snapshot_id
                        snapshot_note = "已记录行情时间基准，本轮不增加确认"
                    elif source_snapshot_id is None:
                        if previous_snapshot_id is None:
                            confirm_count = 0
                        snapshot_note = "缺少行情来源时间，确认次数不变"
                    else:
                        snapshot_note = "重复或回退的行情快照，确认次数不变"
                    # 突破确认门槛：站稳 >= 2 期 + VWAP 上方 + 超单主导 (A或B) + 板块共振
                    if (
                        confirm_count >= int(breakout_cfg["confirmations_min"])
                        and above_vwap
                        and dom_type in ("absolute", "coalition")
                        and res
                    ):
                        cur_phase = "CONFIRMED"
                        if is_morning_observe:
                            breakout_class = "CONFIRMED"
                            status_note = f"09:30-09:40 观察期锁定(已站稳{confirm_count}期·板块共振)"
                        else:
                            # 09:40 后根据资金强度评定 A_STRICT 或 B_BREAKOUT
                            mp_val = getattr(e, "main_pct", 0) if e else 0
                            main_pct = float(mp_val) if isinstance(mp_val, (int, float)) else 0.0
                            hp_val = getattr(e, "high_pull", 0) if e else 0
                            high_pull = float(hp_val) if isinstance(hp_val, (int, float)) else 0.0
                            br_val = getattr(e, "buy_ratio", None) if e else None
                            buy_ratio = float(br_val) if (isinstance(br_val, (int, float)) and not math.isnan(br_val)) else None

                            # A_STRICT 严格要求：绝对主导 + clean + 主力>=5% + 回落<1.5% + 主买比（代理值）>=1.5（严禁缺数据放行）
                            is_a_strict = (
                                dom_type == "absolute" and
                                risk == RISK_CLEAN and
                                main_pct >= float(breakout_cfg["a_main_pct_min"]) and
                                high_pull < float(breakout_cfg["a_high_pullback_max_exclusive"]) and
                                buy_ratio is not None and
                                buy_ratio >= float(RULE_CONFIG["dominance"]["coalition"]["min_buy_ratio"])
                            )
                            if is_a_strict:
                                cur_phase = "A_STRICT"
                                breakout_class = "A_STRICT"
                                status_note = f"A类突破主升·站稳{confirm_count}期·超单绝对主导·板块共振·低回落"
                            else:
                                cur_phase = "B_BREAKOUT"
                                breakout_class = "B_BREAKOUT"
                                status_note = f"B类突破候选·已站稳{confirm_count}期·超单主导·板块共振"
                    else:
                        cur_phase = "TRIGGERED"
                        breakout_class = "TRIGGERED"
                        missing_notes = []
                        if not above_vwap: missing_notes.append("未站上VWAP")
                        if dom_type not in ("absolute", "coalition"): missing_notes.append("超单未主导")
                        if not res: missing_notes.append("板块无共振")
                        status_note = f"突破触发·等待确认({confirm_count}/2期, 待满足:{','.join(missing_notes)})"
                        if snapshot_note:
                            status_note += f"；{snapshot_note}"
                else:
                    if source_snapshot_id is None:
                        cur_phase = "WATCHING"
                        breakout_class = "WATCHING"
                        confirm_count = 0
                        status_note = "缺少行情来源时间，不能记录首次确认"
                    elif (
                        previous_snapshot_id is not None
                        and source_snapshot_id <= previous_snapshot_id
                    ):
                        cur_phase = "WATCHING"
                        breakout_class = "WATCHING"
                        confirm_count = 0
                        status_note = "重复或回退的行情快照，不能记录首次确认"
                    else:
                        cur_phase = "TRIGGERED"
                        breakout_class = "TRIGGERED"
                        confirm_count = 1
                        last_snapshot_id = source_snapshot_id
                        status_note = "初次放量突破触发价"
            else:
                cur_phase = "WATCHING"
                breakout_class = "WATCHING"
                confirm_count = 0
                status_note = f"突破但5分量能不足({flow_5m/10000:.0f}万 < 500万)"

        # Persist every newest source quote ID, including snapshots that fail a
        # gate, so replaying that same quote cannot later become a new trigger.
        if (
            source_snapshot_id is not None
            and (previous_snapshot_id is None or source_snapshot_id > previous_snapshot_id)
        ):
            last_snapshot_id = source_snapshot_id

        # 更新状态持久化
        item_state = {
            "code": code,
            "name": item.get("name"),
            "phase": cur_phase,
            "breakout_class": breakout_class,
            "confirm_count": confirm_count,
            "trigger_price": trigger_price,
            "no_chase_price": no_chase_price,
            "buy_zone": item.get("buy_zone", "-"),
            "invalid": item.get("invalid", 0),
            "no_chase": item.get("no_chase", ""),
            "industry": item.get("industry", "-"),
            "structure": item.get("structure", ""),
            "reason": item.get("reason", ""),
            "last_price": cur_price,
            "flow_5m": flow_5m,
            "dominance_type": dom_type,
            "above_vwap": above_vwap,
            "risk_status": risk,
            "status_note": status_note,
            "last_updated": now_text,
            "last_snapshot_id": last_snapshot_id,
        }
        next_state[code] = item_state

        item_copy = dict(item)
        item_copy.update({
            "price": cur_price,
            "change": getattr(e, "change", item.get("change", 0)) if e else item.get("change", 0),
            "breakout_phase": cur_phase,
            "breakout_class": breakout_class,
            "confirm_count": confirm_count,
            "dominance_label": dom_label,
            "risk_status": risk,
            "status_note": status_note,
        })
        evaluated_watchlist.append(item_copy)

    return evaluated_watchlist, next_state


def build_watchlist(items: List[Enriched], stats: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    breakout_cfg = RULE_CONFIG["screening"]["breakout"]
    cfg = SCREENING_CONFIG["watchlist"]
    rows = []
    for e in items:
        if not (
            float(cfg["price_min_inclusive"]) <= e.price <= float(cfg["price_max_inclusive"])
            and float(cfg["float_mv_min_inclusive"]) <= e.float_mv <= float(cfg["float_mv_max_inclusive"])
        ):
            continue
        if not (e.price >= e.ma10 or e.price >= float(cfg["ma10_repair_min_multiplier"]) * e.ma10):
            continue
        if e.five_ret > float(cfg["five_ret_max_inclusive"]) or e.dist60 > float(cfg["dist60_max_inclusive"]):
            continue
        if not has_resonance(e, stats):
            continue
        if e.change > float(cfg["change_max_exclusive"]) or e.turnover > float(cfg["turnover_max_exclusive"]):
            continue
        trigger = max(e.prior_high, e.high)
        buy_low = max(
            e.ma5 * float(cfg["buy_low_ma5_multiplier"]),
            e.ma10 * float(cfg["buy_low_ma10_multiplier"]),
        )
        buy_high = max(
            e.ma5 * float(cfg["buy_high_ma5_multiplier"]),
            e.ma10 * float(cfg["buy_high_ma10_multiplier"]),
        )
        invalid = min(
            e.ma10 * float(cfg["invalid_ma10_multiplier"]),
            e.prior_low * float(cfg["invalid_prior_low_multiplier"]),
        )
        structure = "趋势低吸" if e.price > e.ma5 > e.ma10 and e.ma10 >= e.ma20 else "突破前观察"
        score = (
            100
            - abs(e.change - float(cfg["score_change_target"])) * float(cfg["score_change_scale"])
            - max(0, e.five_ret * 100 - float(cfg["score_five_ret_free_pct"])) * float(cfg["score_five_ret_scale"])
            - max(0, e.dist60 * 100 - float(cfg["score_dist60_free_pct"])) * float(cfg["score_dist60_scale"])
        )
        rows.append({
            "score": round(score, 1),
            "code": e.code,
            "name": e.name,
            "price": e.price,
            "change": e.change,
            "range_pct": e.range_pct,
            "industry": e.industry,
            "structure": structure,
            "trigger": round(trigger, 2),
            "buy_zone": f"{buy_low:.2f}-{buy_high:.2f}",
            "invalid": round(invalid, 2),
            "no_chase": f">{trigger * float(breakout_cfg['no_chase_multiplier']):.2f}不追",
            "reason": f"{e.industry}; 5日{e.five_ret*100:.1f}%; 距60高{e.dist60*100:.1f}%",
        })
    return sorted(rows, key=lambda r: r["score"], reverse=True)[: int(cfg["max_rows"])]


def markdown_table(headers: List[str], rows: List[List[Any]]) -> str:
    if not rows:
        return "无"
    align = ["---"] + ["---:" if h in {"涨幅", "换手率", "成交额", "量比", "高位回落", "近5日", "距20日线", "评分", "涨跌", "涨跌%", "主力净占比", "5分钟增量", "主力净额", "超大单", "大单", "中单", "小单", "15分钟增量", "板块内候选", "区间分位"} else "---" for h in headers[1:]]
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(align) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(x) for x in row) + " |")
    return "\n".join(lines)


def render_markdown(result: Dict[str, Any]) -> str:
    lines: List[str] = []
    meta = result["meta"]
    lines.append(f"数据时间：{meta['timestamp']}，状态：{meta['status']}，耗时 {meta.get('elapsed_seconds', '?')}s。来源：{meta['source']}。")
    background = result.get("market_background") or {}
    calendar_info = background.get("calendar") if isinstance(background, dict) else None
    if isinstance(calendar_info, dict):
        calendar_status = calendar_info.get("status")
        calendar_data = calendar_info.get("data") or {}
        if calendar_status == "ok" and isinstance(calendar_data, dict):
            day_label = "交易日" if calendar_data.get("is_open") else "休市日"
            lines.append(f"交易日历：{day_label}（深交所官方整月日历，数据日 {calendar_info.get('data_date') or background.get('data_date') or '-'}）。")
        else:
            lines.append("交易日历：待确认（官方整月日历不可用或未发布；未据此推进状态机/T+1）。")
    sentiment_info = background.get("sentiment") if isinstance(background, dict) else None
    if isinstance(sentiment_info, dict):
        metrics = ((sentiment_info.get("data") or {}).get("metrics") if isinstance(sentiment_info.get("data"), dict) else None) or {}
        if sentiment_info.get("status") in {"ok", "partial"} and metrics:
            lines.append(
                "市场情绪（背景摘要，仅统计已取范围）："
                f"涨停 {metrics.get('limit_up_count', 0)} / 炸板 {metrics.get('broken_count', 0)} / 跌停 {metrics.get('limit_down_count', 0)}；"
                f"炸板率 {metrics.get('break_rate') if metrics.get('break_rate') is not None else '不适用'}%；"
                f"最高连板 {metrics.get('max_streak') or '未取到'}；"
                f"昨涨停今日平均 {metrics.get('yesterday_limit_up_today_average_change_pct') if metrics.get('yesterday_limit_up_today_average_change_pct') is not None else '不适用'}%。"
                f"范围={metrics.get('scope', '未知')}，时点={metrics.get('as_of') or '-'}。"
            )
        else:
            lines.append("市场情绪：不可用/待确认；不把失败当作空池，也不改变现有评分和权限。")
    # 交易板范围：报告必须能追溯本轮实际筛了什么范围，避免把扩展板沉默地混进主板结论。
    if meta.get("enabled_boards_label"):
        lines.append(
            f"筛选范围（交易板）：{meta['enabled_boards_label']}"
            + ("（默认，仅沪深主板）" if list(meta.get("enabled_boards") or []) == [BOARD_MAIN] else "")
            + "；所选交易板统一参与正式筛选（同一门槛、同一排名、同一条状态机）。"
        )
    # 范围结论在结果顶层（引擎/CLI 同位置），旧结果可能把它放在 meta 里。
    scope_note = result.get("board_scope_note") or meta.get("board_scope_note")
    if scope_note:
        lines.append(scope_note)
    b = result["breadth"]
    fetch_status = result.get("market_fetch_status") or {}
    if fetch_status.get("source") == "sina_fallback":
        lines.append(
            "行情快照：已切换新浪备用源。该源缺少兼容量比、主力资金和行业字段；"
            "趋势结果仅供观察，超短池、双池交集、资金优选和低吸买点均已关闭。"
        )
    elif fetch_status.get("complete") is False:
        lines.append(
            "行情快照：不完整（"
            f"已取 {fetch_status.get('received_pages', '?')}/{fetch_status.get('expected_pages', '?')} 页，"
            f"失败页 {','.join(map(str, fetch_status.get('failed_pages') or [])) or '无'}）。"
        )
    provider_total_label = b.get("provider_total") if b.get("provider_total") is not None else "不可校验"
    adv = b.get("adv", 0)
    dec = b.get("dec", 0)
    flat = b.get("flat", 0)
    valid_chg = b.get("valid_change", adv + dec + flat)
    lines.append(
        "市场宽度："
        f"A股样本 {b.get('total_rows', '?')} / 原始服务端 {provider_total_label}；"
        f"有效涨跌 {valid_chg}；"
        f"上涨 {adv} / 下跌 {dec} / 平盘 {flat} / 无效 {b.get('invalid_change', 0)}；"
        f"主板涨停 {b.get('main_limit_up', 0)}，跌停 {b.get('main_limit_down', 0)}。"
    )
    if b.get("degraded"):
        lines.append(f"数据质量降级：{b.get('quality_reason') or '市场宽度不完整'}；板块共振不参与加分或筛选。")
    idx = "；".join(f"{x['name']} {x['price']} ({x['change']}%)" for x in result["indices"])
    lines.append(f"指数：{idx}")
    if result.get("errors"):
        lines.append(f"K线失败：{len(result['errors'])} 只；结果已按可验证数据输出。")
    if result.get("announcement_check_available") is False:
        unknown_count = len(result.get("announcement_unknown_codes") or [])
        lines.append(
            f'公告检查不可用：候选 {result.get("announcement_total_count", "?")} 只；'
            f'缓存 {result.get("announcement_cached_count", 0)} 只；'
            f'本次请求 {result.get("announcement_requested_count", "?")} 只；'
            f'{len(result.get("announcement_errors") or [])} 只请求失败；unknown {unknown_count} 只，'
            '仅显示观察/数据不足，未进入双池交集、趋势确认和资金优选。'
        )
    elif result.get("announcement_errors"):
        lines.append(f"公告失败：{len(result['announcement_errors'])} 只；相关个股标记为 unknown。")
    elif "announcement_total_count" in result:
        lines.append(
            f'公告检查：候选 {result.get("announcement_total_count", 0)} 只；'
            f'缓存命中 {result.get("announcement_cached_count", 0)} 只；'
            f'本次请求 {result.get("announcement_requested_count", 0)} 只。'
        )
    for warning in result.get("warnings") or []:
        lines.append(f"警告：{warning}")
    if result.get("strict_enabled"):
        raw_dual_pool = result.get("dual_pool_raw") if "dual_pool_raw" in result else result.get("dual_pool") or []
        state_rows = result.get("intersection_states") or []
        eligible_count = sum(1 for row in state_rows if row.get("new_open_eligible"))
        lines.append(
            "双池运行："
            f"超短池 {len(result.get('strict_ultra') or [])} 只；"
            f"趋势观察池 {len(result.get('trend_observation') or [])} 只；"
            f"趋势确认池 {len(result.get('strict_trend') or [])} 只；"
            f"交集 {len(raw_dual_pool)} 只。"
        )
        lines.append(f"交集状态机：可新开仓 {eligible_count} 只；其余为观察、过热或拒绝状态。")

    if result.get("capital_rank"):
        rows = [[
            r["capital_class"], r.get("pool_source", ""), r["code"], r["name"], r.get("board_label", ""), _fmt(r.get("price")),
            pct(r.get("change")), range_position_cell(r), f"{_fmt(r.get('capital_score'), 1)}",
            flow_amount_str(r.get("main_net", 0)), f"{r.get('main_pct', 0):.1f}%",
            flow_amount_str(r.get("super_net", 0)),
            flow_amount_str(r.get("flow_5m_inc", float('nan'))),
            r.get("vwap_state", ""), r.get("resonance", "否"),
            r.get("capital_class_candidate", ""), _fmt(r.get("sector_experiment_score"), 1),
            r.get("capital_data", ""), r.get("capital_reason", ""),
        ] for r in result["capital_rank"]]
        lines += ["", "## 主力资金优选（候选池二次排序）", markdown_table(
            ["资金类", "原始来源", "代码", "名称", "交易板", "现价", "涨幅", "区间分位", "正式评分", "主力净额",
             "主力净占比", "超大单", "5分钟增量", "均价线", "板块共振",
             "候选评级", "板块实验分（不计正式评级）", "数据完整度", "评分依据"], rows)]

    raw_dual_pool = result.get("dual_pool_raw") if "dual_pool_raw" in result else result.get("dual_pool") or []
    if raw_dual_pool:
        rows = [[r["code"], r["name"], r.get("board_label", ""), _fmt(r.get("price")), pct(r["change"]), range_position_cell(r), pct(r["turnover"]), amount_yi(r["amount"]), r["industry"], f"{r.get('main_pct',0):.1f}%", flow_status_cell(r), announcement_label(r)] for r in raw_dual_pool]
        lines += ["", "## 双池交集（超短池 ∩ 趋势确认池，启动事件）", "注：交集仅代表启动确认，不是买点；真正买点由交集后的缩量回踩产生（见下方状态机）。", markdown_table(["代码", "名称", "交易板", "现价", "涨幅", "区间分位", "换手率", "成交额", "板块", "主力净占比", "资金状态", "公告风险"], rows)]
    elif "dual_pool" in result:
        lines += ["", "## 双池交集（超短池 ∩ 趋势确认池，启动事件）", "无"]

    if result.get("strict_enabled"):
        state_rows = result.get("intersection_states") or []
        pre_rows_md = result.get("pre_intersection") or []
        config = result.get("intersection_config") or {}
        config_meta = result.get("intersection_config_meta") or {}
        version = config.get("version") or config_meta.get("version") or INTERSECTION_CONFIG_VERSION
        source = config.get("source") or config_meta.get("source") or "default"
        lines += [
            "",
            "## 交集四阶段状态机（准交集 → 首次交集锁存 → 等待回踩 → 回踩确认/失效）",
            (
                f"参数版本：{version}；来源：{source}；确认快照 {config.get('confirmation_snapshots', DEFAULT_INTERSECTION_CONFIG['confirmation_snapshots'])} 次；"
                f"上午截止 {config.get('morning_cutoff', DEFAULT_INTERSECTION_CONFIG['morning_cutoff'])}；"
                f"午后买点截止 {config.get('afternoon_buy_deadline', DEFAULT_INTERSECTION_CONFIG['afternoon_buy_deadline'])}；"
                f"信号锁存 {config.get('intersection_latch_minutes', DEFAULT_INTERSECTION_CONFIG['intersection_latch_minutes'])} 分钟；"
                f"迟到涨幅阈值 {config.get('late_change_pct', DEFAULT_INTERSECTION_CONFIG['late_change_pct'])}%。"
            ),
        ]
        # ── 准交集预警 ──
        if pre_rows_md:
            pre_table = [[
                r.get("code", ""), r.get("name", ""), r.get("board_label", ""), f"{r.get('price', 0):.2f}", pct(r.get("change")),
                r.get("intersection_phase", ""),
                r.get("preintersection_missing", "-"),
                (f"{r['trigger_price']:.2f}" if is_number(r.get("trigger_price")) else "—"),
                f"{r.get('main_pct', 0):.1f}%", flow_status_cell(r), r.get("resonance", "否"),
                r.get("risk_note") or announcement_label(r),
            ] for r in pre_rows_md if r.get("intersection_phase") in ("准交集", "等待转强")]
            if pre_table:
                lines += ["", "### 【准交集预警】", "距趋势确认仅差1项，并通过主力净额、5分钟资金和均价线前置检查；板块共振在此阶段用于参考，不单独否决。准交集仍是观察信号。公告 avoid/unknown 一票否决（不给新开仓资格），watch_risk 仅减分。", markdown_table(
                    ["代码", "名称", "交易板", "现价", "涨幅", "相位", "缺失条件", "预计触发价", "主力净占比", "资金状态", "板块共振", "公告风险"], pre_table)]
            # 被前置门槛排除的标的：透明输出未通过门槛，便于核对
            excluded_table = [[
                r.get("code", ""), r.get("name", ""), r.get("board_label", ""), f"{r.get('price', 0):.2f}", pct(r.get("change")),
                r.get("preintersection_missing", "-"),
                r.get("gate_failure_text", "-"),
            ] for r in pre_rows_md if r.get("intersection_phase") == "观察中"]
            if excluded_table:
                lines += ["", "### 【观察中·门槛未过】", "趋势条件只差1项，但前置门槛（主力净额/5分钟资金/均价线）未全过，不进入准交集预警。板块共振不单独否决。", markdown_table(
                    ["代码", "名称", "交易板", "现价", "涨幅", "缺失趋势条件", "未通过前置门槛"], excluded_table)]
        # ── 已触发·等待回踩 ──
        active_states = [r for r in state_rows if r.get("late_flag") is not True and r.get("intersection_phase") in ("首次交集", "等待回踩", "回踩确认", "可试错")]
        if active_states:
            act_table = [[
                r.get("code", ""), r.get("name", ""), r.get("board_label", ""), r.get("first_intersection_at", ""),
                (f"{r['trigger_price']:.2f}" if is_number(r.get("trigger_price")) else "—"),
                (f"{r['trigger_vwap']:.2f}" if is_number(r.get("trigger_vwap")) else "—"),
                flow_amount_str(r.get("trigger_flow_5m")) if is_number(r.get("trigger_flow_5m")) else "—",
                r.get("pullback_zone", "-"), r.get("intersection_phase", ""),
                "有效" if r.get("failure_reason") in (None, "-") else "失效",
                r.get("failure_reason", "-"),
            ] for r in active_states]
            lines += ["", "### 【已触发·等待回踩】", "交集后不追，等待缩量回踩至回踩区且5分资金仍正，方为买点。", markdown_table(
                ["代码", "名称", "交易板", "交集时间", "触发价", "当时VWAP", "5分资金", "回踩观察区", "相位", "有效性", "失效原因"], act_table)]
        # ── 迟到交集 ──
        late_states = [r for r in state_rows if r.get("late_flag") is True]
        if late_states:
            late_table = [[
                r.get("code", ""), r.get("name", ""), r.get("board_label", ""), pct(r.get("change")),
                "；".join(r.get("late_reasons", []) or []) or "无",
            ] for r in late_states]
            lines += ["", "### 【迟到交集·不追】", "首次交集即过热/无共振，已标记迟到，不提供买点。", markdown_table(
                ["代码", "名称", "交易板", "涨幅", "迟到原因"], late_table)]
        if not (pre_rows_md or active_states or late_states):
            lines.append("无（当前无准交集预警，也无正式交集；不为了制造信号而放宽原池条件）")

    if result.get("strict_enabled"):
        rows = [[r["code"], r["name"], r.get("board_label", ""), _fmt(r.get("price")), pct(r["change"]), pct(r["turnover"]), amount_yi(r["amount"]), _fmt(r.get("volume_ratio")), r["industry"], f"{r.get('main_pct',0):.1f}%", flow_amount_str(r.get("flow_5m_inc",0)), flow_status_cell(r), announcement_label(r)] for r in result["strict_ultra"]]
        content = markdown_table(["代码", "名称", "交易板", "现价", "涨幅", "换手率", "成交额", "量比", "板块", "主力净占比", "5分钟增量", "资金状态", "公告风险"], rows)
        if not rows:
            content = "无（当前没有满足超短池硬条件的标的）"
        lines += ["", "## 超短池", content]
    if result.get("strict_enabled"):
        rows = [[r["code"], r["name"], r.get("board_label", ""), _fmt(r.get("price")), pct(r["change"]), pct(r["turnover"]), amount_yi(r["amount"]), r["industry"], r.get("ma_state", ""), f"{r.get('main_pct',0):.1f}%", flow_amount_str(r.get("flow_5m_inc",0)), flow_status_cell(r), announcement_label(r)] for r in result.get("trend_observation") or []]
        content = markdown_table(["代码", "名称", "交易板", "现价", "涨幅", "换手率", "成交额", "板块", "均线状态", "主力净占比", "5分钟增量", "资金状态", "公告风险"], rows)
        if not rows:
            content = "无（当前没有满足趋势观察条件的标的）\n\n说明：不以放宽趋势确认来凑数。"
        lines += ["", "## 趋势观察池", content]
    if result.get("strict_enabled"):
        rows = [[r["code"], r["name"], r.get("board_label", ""), _fmt(r.get("price")), pct(r["change"]), pct(r["turnover"]), amount_yi(r["amount"]), r["industry"], f"{r.get('main_pct',0):.1f}%", flow_amount_str(r.get("flow_5m_inc",0)), flow_status_cell(r), announcement_label(r)] for r in result["strict_trend"]]
        content = markdown_table(["代码", "名称", "交易板", "现价", "涨幅", "换手率", "成交额", "板块", "主力净占比", "5分钟增量", "资金状态", "公告风险"], rows)
        if not rows:
            content = "无（当前没有满足趋势确认硬条件的标的）"
        lines += ["", "## 趋势确认池", content]
    if result.get("strict_enabled"):
        diagnostics = result.get("trend_diagnostics") or []
        near_match = sum(1 for row in diagnostics if row.get("near_match"))
        lines += ["", "## 超短候选的趋势条件淘汰诊断", f"趋势确认诊断：超短候选 {len(diagnostics)} 只，近似命中/只差一项 {near_match} 只。“观察淘汰”与“确认淘汰”分别对应两套规则。"]
        diag_rows = [[
            r.get("code", ""), r.get("name", ""), r.get("ma_state", ""), r.get("ma20_slope", ""),
            r.get("day_change", ""), r.get("five_day", ""), r.get("dist60", ""),
            r.get("turnover_amount", ""), r.get("sector_condition", ""), announcement_label(r),
            r.get("observation_first_failure", ""), r.get("observation_all_failures", ""),
            r.get("first_failure", ""), r.get("all_failures", ""), r.get("upgrade_status", ""),
        ] for r in diagnostics]
        lines.append(markdown_table(
            ["代码", "名称", "均线", "MA20斜率", "当日涨幅", "5日涨幅", "距60高", "换手/成交额", "板块条件", "公告风险", "观察首个淘汰", "观察全部淘汰", "确认首个淘汰", "确认全部淘汰", "结论"], diag_rows
        ))
    if result.get("low_ultra"):
        ind_counts = Counter(r.get("industry", "") for r in result["low_ultra"])
        rows = [[
            r["class"], r["code"], r["name"], r.get("board_label", ""), _fmt(r.get("price")), pct(r["change"]), range_position_cell(r), pct(r["turnover"]),
            amount_yi(r["amount"]), _fmt(r.get("volume_ratio")), r["industry"], ind_counts.get(r.get("industry", ""), 0),
            r["resonance"], f"{_fmt(r.get('high_pull'))}pct", r["vwap_state"], f"{r.get('main_pct',0):.1f}%",
            flow_amount_str(r.get("super_net", 0)),
            r.get("dominance_label") or r.get("super_lead") or "未计算",
            flow_amount_str(r.get("flow_5m_inc", 0)), flow_status_cell(r), r["risk"], announcement_label(r),
        ] for r in result["low_ultra"]]
        lines += ["", "## 低吸超短线 A/B/C", markdown_table(["类", "代码", "名称", "交易板", "现价", "涨幅", "区间分位", "换手率", "成交额", "量比", "板块", "板块内候选", "共振", "高位回落", "均价线", "主力净占比", "超大单", "超单主导", "5分钟增量", "资金状态", "风险", "公告风险"], rows)]
    if result.get("low_trend"):
        rows = [[r["class"], r["code"], r["name"], r.get("board_label", ""), _fmt(r.get("price")), pct(r["change"]), range_position_cell(r), pct(r["turnover"]), amount_yi(r["amount"]), r["industry"], r["ma_state"], pct((r.get("five_ret") or 0) * 100), pct((r.get("ma20_dist") or 0) * 100), f"{_fmt(r.get('high_pull'))}pct", f"{r.get('main_pct',0):.1f}%", flow_amount_str(r.get("flow_5m_inc",0)), flow_status_cell(r), r["risk"], announcement_label(r)] for r in result["low_trend"]]
        lines += ["", "## 低吸短线趋势 A/B/C", markdown_table(["类", "代码", "名称", "交易板", "现价", "涨幅", "区间分位", "换手率", "成交额", "板块", "均线状态", "近5日", "距20日线", "高位回落", "主力净占比", "5分钟增量", "资金状态", "风险", "公告风险"], rows)]
    if result.get("low_open_wash"):
        rows = [[
            r["code"], r["name"],
            _fmt(r.get("open")), _fmt(r.get("prev_close")),
            f"{r.get('low_open_pct', 0):.2f}%",
            f"{_fmt(r.get('price'))} / {pct(r.get('change'))}",
            f"{r.get('main_pct', 0):.1f}%",
            flow_amount_str(r.get("flow_5m_inc", 0)),
            r.get("vwap_state", ""),
            flow_amount_str(r.get("persistent_net", 0)),
            r.get("persistent_flow_status", "未核验"),
            r.get("industry", ""),
            announcement_label(r),
        ] for r in result["low_open_wash"]]
        lines += ["", "## 低开洗盘（实验性观察补充 · 不计入主/次级信号 · 永不自动出手）",
                   "> 仅进观察，不作为独立开仓信号。条件：低开≥2%、现价高于昨收并站上均价线、当日主力净流入为正，且此前最近20个已完整结算交易日累计主力净流入为正。历史数据不足的行仅作待核验观察，不通过该条件；盘中快照不充当20日数据。",
                   markdown_table(["代码", "名称", "今开", "昨收", "低开%", "现价/涨幅", "主力净占比", "5分钟增量", "均价线", "20日累计净流入", "20日验证", "板块", "公告风险"], rows)]
    # 历史快照兼容：旧结果带独立「扩展交易板观察」列表时按原口径原样渲染，
    # **不把旧结果重新解释成完整筛选结果**。新结果不再有这一节——三板都进正式栏目。
    if "extended_board_observations" in result:
        legacy_status = result.get("extended_board_status", "ok")
        legacy_rows = result.get("extended_board_observations") or []
        lines += ["", "## 扩展交易板观察（历史口径 · 该快照生成时两板仅观察）",
                  "> ⚠️ 本快照由旧口径生成：创业板/科创板当时只进观察列表、不参与正式池。"
                  "当前设置已是「所选交易板统一参与正式筛选」，勿按本表判断候选强弱。"]
        if legacy_status != "ok":
            lines.append("> ⚠️ 该快照当轮数据不可用，未产出观察列表。")
        elif not legacy_rows:
            lines.append("无")
        else:
            lines.append(markdown_table(
                ["交易板", "代码", "名称", "现价", "涨幅", "换手率", "成交额", "量比"],
                [[r.get("board_label", ""), r.get("code", ""), r.get("name", ""),
                  _fmt(r.get("price")), f"{_fmt(r.get('change'))}%",
                  f"{_fmt(r.get('turnover'))}%", flow_amount_str(r.get("amount")),
                  _fmt(r.get("vol_ratio"), 2)] for r in legacy_rows]))

    if meta.get("negative_super_view") == "observe":
        neg_status = result.get("negative_super_status", "ok")
        neg_rows = result.get("negative_super_observations") or []
        lines += ["", "## 负超单观察（独立列表 · 仅观察 · 真实仓一票否决不变）"]
        if neg_status != "ok":
            reason = {"degraded": "行情降级（新浪备用源）", "incomplete": "行情快照不完整"}.get(
                neg_status, neg_status)
            lines.append(
                f"> ⚠️ {reason}，本轮未产出负超单观察列表；列表为空不代表“今天没有负超单标的”。"
            )
        elif not neg_rows:
            lines.append("无")
        else:
            rows = [[
                r.get("code", ""), r.get("name", ""), r.get("data_time", ""),
                flow_amount_str(r.get("super_net", 0)),
                flow_amount_str(r.get("main_net", 0)),
                flow_amount_str(r.get("big_net", 0)),
                flow_amount_str(r.get("flow_5m_inc", float("nan"))),
                f"{_fmt(r.get('price'))} / {r.get('vwap_state', '')}",
                r.get("resonance", "否"),
                r.get("dominance_label", "✗"),
                r.get("flow_status", ""),
                announcement_label(r),
                "；".join(r.get("blockers") or []),
                shadow_badge_text(r.get("shadow_badge")),
            ] for r in neg_rows]
            lines.append("> ⚠️ 仅观察，真实仓一票否决不变；逐项未通过门槛如实列出，不得当作“仅差一个条件即可买”。")
            lines.append(markdown_table(
                ["代码", "名称", "数据时间", "超大单", "主力净额", "大单净额", "5分钟增量",
                 "现价/均价线", "板块共振", "生产主导标签", "资金状态", "公告风险",
                 "未通过门槛", "影子徽标"], rows))
    if result.get("watchlist"):
        # 观察池突破状态机只在 CLI 路径运行；实时看板链路不产出 breakout_phase。
        # 未评估时如实标「未评估 / —」，不默认 WATCHING、0次、✗（那等于伪造状态）。
        breakout_evaluated = any(r.get("breakout_phase") for r in result["watchlist"])
        rows = [[
            r["code"], r["name"], r.get("board_label", ""), _fmt(r.get("price")), pct(r.get("change")), range_position_cell(r), r["industry"], r["structure"],
            r["trigger"], r.get("breakout_phase") or "未评估",
            (f"{r['confirm_count']}次" if r.get("confirm_count") is not None else "—"),
            r.get("dominance_label") or "—", r["buy_zone"], r["invalid"], r["no_chase"],
            (r.get("status_note", "") or "") + flow_veto_suffix(r), announcement_label(r)
        ] for r in result["watchlist"]]
        watchlist_title = (
            "## 明日观察池（含突破升级状态机）" if breakout_evaluated else "## 明日观察池"
        )
        lines += ["", watchlist_title, markdown_table(["代码", "名称", "交易板", "当前价", "涨幅", "区间分位", "板块", "结构", "触发价", "突破状态", "确认次数", "超单主导", "低吸区", "失效", "追高禁区", "状态说明", "公告风险"], rows)]
    if result.get("sector_indices"):
        sectors = sorted(result["sector_indices"], key=lambda s: s["change"], reverse=True)
        rows = [[s["name"], pct(s["change"]), f"{s['price']:.2f}" if s.get("price") else "-",
                 f"{s['up_count']}↑{s['down_count']}↓",
                 s.get("source", "")] for s in sectors]
        lines += ["", "## 相关板块指数", markdown_table(["板块", "涨跌%", "现价", "涨/跌", "来源"], rows)]
    if result.get("flow_detail"):
        details = result["flow_detail"]
        rows = []
        for r in details:
            vwap_label = "上方" if r.get("price_above_vwap", True) else "下方"
            rows.append([
                r.get("code", ""),
                r.get("name", ""),
                flow_amount_str(r.get("main_net", 0)),
                f"{r.get('main_pct', 0):.1f}%",
                flow_amount_str(r.get("super_net", 0)),
                flow_amount_str(r.get("big_net", 0)),
                flow_amount_str(r.get("mid_net", 0)),
                flow_amount_str(r.get("small_net", 0)),
                flow_amount_str(r.get("flow_5m_inc", 0)),
                flow_amount_str(r.get("flow_15m_inc", 0)),
                vwap_label,
                r.get("industry", ""),
                flow_status_cell(r),
            ])
        lines += ["", "## 重点候选资金追踪", markdown_table(
            ["代码", "名称", "主力净额", "主力净占比", "超大单", "大单", "中单", "小单",
             "5分钟增量", "15分钟增量", "均价线", "板块", "结论"], rows)]
    lines.append("\n备注：脚本只负责查询和分层；最终买卖、仓位、止损需要按 trading-rules 再分析。")
    return "\n".join(lines)



# 需要在每行标注交易板的正式栏目（与公告检查的可见栏目清单一致，另含双池明细与状态机）
BOARD_STAMPED_SECTIONS = (
    "strict_ultra", "trend_observation", "strict_trend", "dual_pool", "dual_pool_raw",
    "capital_rank", "low_ultra", "low_trend", "watchlist", "pre_intersection",
    "intersection_states", "negative_super_observations",
)


def stamp_board_fields(result: Dict[str, Any]) -> None:
    """给各正式栏目每一行补上「交易板」字段（由代码判定，不依赖行内已有值）。

    创业板/科创板加入正式筛选后，同一张表里会同时出现三板的股票，
    因此每行都必须能看出它属于哪个交易板；用 setdefault 保留既有值，
    便于历史快照按原样渲染。
    """
    for section in BOARD_STAMPED_SECTIONS:
        for row in result.get(section) or []:
            if not isinstance(row, dict):
                continue
            board = board_of(row.get("code") or row.get("f12"))
            row.setdefault("board", board)
            row.setdefault("board_label", BOARD_LABELS.get(board, board))


def board_scope_note(status: str, selected: Any, candidate_total: int) -> str:
    """本轮范围的结论说明：必须能区分「未符合条件」与「数据不可用」。

    ``candidate_total`` 是本轮所选交易板范围内各候选池**去重后的候选股票数**
    （CLI 与实时引擎同一口径）。数据完整且为 0 时才是「没有符合现有门槛的候选」；
    数据降级/不完整时无论是否为 0 都只能报「本轮结果不完整」。
    """
    boards = normalize_boards(selected)
    label = " + ".join(BOARD_LABELS.get(board, board) for board in boards)
    if status != "ok":
        reason = {"degraded": "行情降级（备用源，字段不完整）", "incomplete": "行情快照不完整"}.get(status, status)
        return f"筛选范围：{label}；{reason}，本轮结果不完整——无候选不等于「未符合条件」。"
    if candidate_total == 0:
        return f"筛选范围：{label}；数据完整，本轮该范围内没有符合现有门槛的候选（正常筛选结果）。"
    return f"筛选范围：{label}；数据完整，本轮范围内产生 {candidate_total} 条候选。"


def load_holding_codes() -> set:
    """读取本机持仓文件里的股票代码。

    只用于「取消某个交易板后，已持仓股票的监控不能停」这一条；不参与任何买入判定。
    文件结构可能变化，因此递归找 6 位代码，而不是依赖固定字段名。
    """
    path = SCRIPT_DIR / "holdings.json"
    codes: set = set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return codes

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            text = node.strip()
            if text.isdigit() and len(text) == 6:
                codes.add(text)

    walk(payload)
    return codes


def prune_state_by_boards(
    items: Dict[str, Any], boards: Any = (BOARD_MAIN,), keep_codes: Any = ()
) -> Dict[str, Any]:
    """把**不在所选交易板内**的旧候选从连续状态里剔除。

    切换交易板范围后，旧范围留下的锁存/等待回踩/突破状态不能继续生效（否则等于绕过了
    本次范围设置）；但已持仓股票必须保留——监控不能因为取消某个交易板而停止。
    """
    selected = set(normalize_boards(boards))
    keep = {str(code) for code in (keep_codes or ())}
    return {
        str(code): item
        for code, item in (items or {}).items()
        if str(code) in keep or board_of(code) in selected
    }


def count_by_board(rows: List[Any]) -> Dict[str, int]:
    """按板别计数；命中不了的归入 unknown（用于报告/meta 的口径记录）。"""
    counts = {board: 0 for board in BOARD_ORDER}
    counts[BOARD_UNKNOWN] = 0
    for item in rows:
        code = item.get("f12") if isinstance(item, dict) else getattr(item, "code", None)
        counts[board_of(code)] = counts.get(board_of(code), 0) + 1
    return counts


def board_scope_status_for(
    fallback_snapshot: bool, fetch_status: Optional[Dict[str, Any]] = None
) -> str:
    """本轮交易板范围结果的可用性判定（CLI 与引擎共用同一口径，避免各自缺省成 ok）。

    - ``degraded``：行情走了新浪备用源（字段降级）；
    - ``incomplete``：快照分页不完整；
    - ``ok``：可产出所选交易板的正式筛选结果。

    降级/不完整时结果不可用，报告要区分「未符合条件」与「数据不可用」。
    """
    if fallback_snapshot:
        return "degraded"
    if (fetch_status or {}).get("complete") is False:
        return "incomplete"
    return "ok"



# ══════════════════════════════════════════════════════════════════════════
# 共享筛选核心
#
# CLI（本文件 main）与看板/工作台（realtime_engine.run_screening）都调用
# run_screening_core。规则计算、公告门禁、资金排名、两条状态机只在这里跑一次，
# 避免两套实现漂移。入口差异（网络模式、K 线缓存、进度回调、分钟量能、温度计）
# 通过 ScreeningHooks 显式注入，不靠调用方身份分支，也不 monkey-patch 全局函数。
#
# ``top`` 只影响本函数最后的展示裁剪；完整候选集合、公告核验范围、双池交集、
# 准交集、观察池突破与交集状态推进一律读全量内部集合。
# ══════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class ScreeningParams:
    """一次筛选的机器参数（CLI、看板、工作台共用同一套）。"""

    modes: frozenset
    workers: int = 6
    top: int = 10
    skip_announcements: bool = False
    skip_capital_ranking: bool = False
    network_mode: str = "auto"
    announcement_page_size: int = 8
    enabled_boards: Tuple[str, ...] = (BOARD_MAIN,)


@dataclass
class ScreeningHooks:
    """入口差异注入点。

    - ``state_commit``：运行状态提交门。非空时资金基准/交集状态/观察池突破状态
      只暂存，由调度器在确认本轮有效后统一提交；超时/失败的一轮不得落盘。
    - ``fetch_kline_fn``：K 线取数（看板注入带缓存与限速的实现）。
    - ``build_extras``：公告核验前追加的看板专有列表（如负超单观察），其行会被
      同一份公告查询覆盖。
    - ``minute_map_provider``：状态机分钟线输入（看板专有）。市场环境分级在核心内
      统一计算，不再由入口注入。
    """

    announce_progress: Optional[Callable[[int, int, str, str, str], None]] = None
    state_commit: Optional[state_commit.RoundCommit] = None
    fetch_kline_fn: Optional[Callable[..., Any]] = None
    snapshot_kline_fn: Optional[Callable[..., Any]] = None
    source_suffix: str = ""
    extra_meta: Any = None                      # dict 或返回 dict 的可调用对象
    build_extras: Optional[Callable[..., Dict[str, Any]]] = None
    save_kline_cache: Optional[Callable[[], None]] = None
    minute_map_provider: Optional[Callable[..., Dict[str, Any]]] = None
    on_enriched: Optional[Callable[[Dict[str, "Enriched"]], None]] = None
    snapshot_id: Optional[str] = None
    log: Optional[Callable[[str], None]] = None

    def log_line(self, message: str) -> None:
        if self.log is not None:
            try:
                self.log(message)
            except Exception:
                pass


def _display_rows(rows: Optional[List[Dict[str, Any]]], top: int) -> List[Dict[str, Any]]:
    """展示截取：只改变可见行数，不改变任何上游计算结果。"""
    if not rows:
        return []
    return list(rows[: max(0, int(top))])


def run_screening_core(
    params: ScreeningParams,
    hooks: Optional[ScreeningHooks] = None,
) -> Dict[str, Any]:
    """执行一次完整筛选并返回核心结果。

    阶段固定为：行情与质量判定 → 丰富数据 → 资金基准/否决 → 完整候选池 →
    公告核验及风险映射 → 资金排名 → 观察池突破 → 双池交集/准交集 →
    交集状态机 → 展示裁剪。看板专有的分钟量能、温度计、进出场建议由调用方附加。

    行情不可用时抛 ``NetworkUnavailable``，由调用方决定输出形式。
    """
    hooks = hooks or ScreeningHooks()
    modes = set(params.modes)
    if "all" in modes:
        modes = {"strict", "low", "watchlist"}
    if not modes:
        modes = {"strict"}

    set_network_mode(params.network_mode)
    MARKET_WARNINGS.clear()
    eastmoney_registry.GLOBAL_EM_BUDGET.reset(
        max_requests=EM_MAX_REQUESTS_PER_ROUND,
        clear_cooldown=False,
        fast_track_reserve=EM_FAST_TRACK_RESERVED_REQUESTS,
    )

    t0 = time.time()
    stage_timings: Dict[str, float] = {}

    t_stage = time.time()
    market, total = fetch_market()
    market_fetch_status = get_market_fetch_status()
    fallback_snapshot = market_fetch_status.get("source") == "sina_fallback"
    stage_timings["market_pagination"] = round(time.time() - t_stage, 2)
    capture_dir = os.environ.get("A_SHARE_FUNDS_CAPTURE_DIR", "").strip()
    hooks.log_line(f"[计时] 行情分页: {stage_timings['market_pagination']:.1f}s  ({len(market)} 条)")

    t_stage = time.time()
    if fallback_snapshot:
        indices_raw: List[Dict[str, Any]] = []
        sector_boards: List[Dict[str, Any]] = []
        MARKET_WARNINGS.append("备用行情模式跳过东方财富指数和板块接口，避免主源故障导致二次等待")
    else:
        indices_raw = fetch_indices()
        sector_boards = fetch_sector_indices()
    stage_timings["indices_and_boards"] = round(time.time() - t_stage, 2)
    hooks.log_line(f"[计时] 指数板块: {stage_timings['indices_and_boards']:.1f}s")

    if capture_dir:
        from fund_market_replay import append_capture

        from sector_funds import normalize
        try:
            append_capture(
                capture_dir, market, market_fetch_status, total,
                normalize_boards(params.enabled_boards), board_of, time.time(),
                sectors=normalize(sector_boards, SECTOR_BOARDS_STATUS),
            )
        except OSError as exc:
            hooks.log_line(f"资金回放录制失败: {exc}")
    boards_in_use = normalize_boards(params.enabled_boards)
    mode_list = ["all"] if modes == {"strict", "low", "watchlist"} else sorted(modes)
    prefetch = filter_prefetch(market, mode_list, boards=boards_in_use)
    t_stage = time.time()
    if (hooks.snapshot_kline_fn and market_fetch_status.get("complete")
            and market_fetch_status.get("source") == "eastmoney_push2"):
        enriched, errors = enrich_all(prefetch, max(1, params.workers), hooks.fetch_kline_fn, hooks.snapshot_kline_fn)
    else:
        enriched, errors = enrich_all(prefetch, max(1, params.workers), hooks.fetch_kline_fn)
    if hooks.on_enriched is not None:
        hooks.on_enriched({e.code: e for e in enriched})
    if hooks.save_kline_cache is not None:
        hooks.save_kline_cache()
    stage_timings["kline_enrich"] = round(time.time() - t_stage, 2)
    hooks.log_line(f"[计时] K线增强: {stage_timings['kline_enrich']:.1f}s  ({len(enriched)} 只)")

    if fallback_snapshot:
        MARKET_WARNINGS.append(
            "备用行情缺少兼容量比、主力资金和行业字段：趋势池仅供观察；"
            "超短池、双池交集、资金优选和低吸买点不会输出。"
        )
    breadth = market_summary(market, total, market_fetch_status)
    stats = sector_stats(market, breadth, boards=boards_in_use)

    # --- capital flow: load history, compute increments, classify ---
    t_stage = time.time()
    flow_history = load_flow_history()
    has_snapshot = bool(flow_history)
    latest_ts = max([r.get("f124") or 0 for r in market] or [0])
    ts = datetime.fromtimestamp(latest_ts, TZ) if latest_ts else datetime.now(TZ)
    reset_flow_minute_round(ts.strftime("%Y-%m-%d"))
    apply_flow_increments(enriched, flow_history)
    # 快照基准缺失时（冷启动/断点重启/隔日首轮）用东财分钟序列补齐，否则资金门槛无法评估。
    flow_minute_filled = fill_flow_increments_from_fflow(
        enriched, expected_date=ts.strftime("%Y-%m-%d")
    )
    if flow_minute_filled:
        MARKET_WARNINGS.append(
            f"本地快照无可用基准，已用东财当日累计分钟序列为 {flow_minute_filled} 只候选补齐 5/15 分钟增量"
            "（来源 eastmoney_fflow_minutes）；分钟序列不足 15 根时 15 分钟增量仍记基准不足。"
        )
    for e in enriched:
        e.flow_veto = flow_veto_reason(e)
        e.flow_status = classify_flow(e, stats, has_snapshot)
    vetoed_codes = sorted({e.code for e in enriched if e.flow_veto})
    if vetoed_codes:
        MARKET_WARNINGS.append(
            "超大单为负（框架一票否决，禁止正式买入建议）：" + "、".join(vetoed_codes)
        )
    incomplete_snapshot = market_fetch_status.get("complete") is False
    if incomplete_snapshot or fallback_snapshot:
        flow_history_saved = False
        MARKET_WARNINGS.append(
            "行情快照不完整或已降级，已跳过写入正式 5/15 分钟资金基准，避免污染后续增量计算。"
        )
    else:
        save_flow_history(enriched, flow_history, hooks.state_commit)
        flow_history_saved = True
    stage_timings["flow_baseline"] = round(time.time() - t_stage, 2)
    hooks.log_line(
        f"[计时] 资金流向: {stage_timings['flow_baseline']:.1f}s  "
        f"历史{'有' if has_snapshot else '无'} ({len(flow_history)} 只)"
        f"；分钟序列补齐 {flow_minute_filled} 只"
    )

    t_pool_start = time.time()
    after_1420 = is_after_tail_risk(ts)

    # ── 完整候选池：排序后保留全量，top 只在最后裁剪展示 ──────────────
    strict_ultra_all = (
        []
        if fallback_snapshot
        else sorted([e for e in enriched if strict_ultra(e)], key=lambda e: e.change, reverse=True)
    )
    trend_observation_all = sorted(
        [e for e in enriched if trend_observation(e)],
        key=lambda e: (not strict_trend(e), -e.change, e.dist60),
    )
    strict_trend_all = sorted(
        [e for e in enriched if strict_trend(e)], key=lambda e: e.change, reverse=True
    )

    strict_ultra_all_rows: List[Dict[str, Any]] = [
        {**asdict(e), "resonance": "是" if has_resonance(e, stats) else "否"}
        for e in strict_ultra_all
    ] if "strict" in modes else []
    trend_observation_all_rows: List[Dict[str, Any]] = [
        {
            **asdict(e),
            "ma_state": "MA5/10/20上方" if e.price > e.ma5 and e.price > e.ma10 and e.price > e.ma20 else "MA20上方，短均线修复中",
        }
        for e in trend_observation_all
    ] if "strict" in modes else []
    strict_trend_all_rows: List[Dict[str, Any]] = [
        asdict(e) for e in strict_trend_all
    ] if "strict" in modes else []
    trend_diagnostics = [
        trend_condition_diagnosis(e, stats) for e in strict_ultra_all
    ] if "strict" in modes else []

    low_ultra_all_rows: List[Dict[str, Any]] = []
    low_trend_all_rows: List[Dict[str, Any]] = []
    if "low" in modes and not fallback_snapshot:
        for e in enriched:
            exclude, _reason = _should_exclude_from_low_absorb(e, flow_history)
            if exclude:
                continue  # 硬黑名单或高位派发降权，不进入低吸候选
            cls, tags, score = low_ultra_class(e, stats, after_1420)
            dom_type, dom_label = evaluate_dominance_type(e, flow_history)
            if low_ultra_output_eligible(e, cls):
                low_ultra_all_rows.append({
                    **asdict(e),
                    "class": cls,
                    "risk": "/".join(tags) if tags else "无",
                    "score": score,
                    "resonance": "是" if has_resonance(e, stats) else "否",
                    "dominance_type": dom_type,
                    "dominance_label": dom_label,
                    "super_lead": dom_label,
                })
            cls2, tags2, score2 = low_trend_class(e, stats, after_1420)
            if low_trend_output_eligible(e, cls2):
                low_trend_all_rows.append({
                    **asdict(e),
                    "class": cls2,
                    "risk": "/".join(tags2) if tags2 else "无",
                    "score": score2,
                    "ma_state": f"MA5/10/20上方,5日{'上行' if e.ma5 > e.prev_ma5 else '未上行'},10日{'走平上行' if e.ma10 >= e.prev_ma10 else '下行'}",
                    "dominance_type": dom_type,
                    "dominance_label": dom_label,
                    "super_lead": dom_label,
                })
        unverified = low_absorb_unverified_count()
        if unverified:
            MARKET_WARNINGS.append(
                f"低吸高位派发核验：{unverified} 只满足高位条件但既无本地快照也无分钟序列，"
                "派发信号未能核验、按未触发处理，建议人工复查。"
            )
        low_ultra_all_rows = sorted(low_ultra_all_rows, key=low_ultra_sort_key)
        low_trend_all_rows = sorted(low_trend_all_rows, key=low_trend_sort_key)

    raw_watchlist = build_watchlist(enriched, stats) if "watchlist" in modes else []

    ultra_codes = {r["code"] for r in strict_ultra_all_rows}
    observation_codes = {r["code"] for r in trend_observation_all_rows}
    confirmation_codes = {r["code"] for r in strict_trend_all_rows}
    relaxed_confirm_codes = {e.code for e in enriched if trend_confirm_relaxed(e)}
    enriched_by_code_for_pool = {e.code: e for e in enriched}

    # 双池交集基准：超短池 ∩ 趋势确认池(strict_trend)。交集即启动事件。
    board_by_code_for_pool = {b["name"]: b for b in sector_boards if b.get("name")}
    dual_pool_rows = [
        {
            **r,
            "resonance": "是" if has_resonance(enriched_by_code_for_pool[r["code"]], stats) else "否",
            "sector_change": (board_by_code_for_pool.get(r.get("industry"), {}) or {}).get("change"),
        }
        for r in strict_ultra_all_rows
        if r["code"] in relaxed_confirm_codes
    ]
    dual_pool_raw_rows = [dict(r) for r in dual_pool_rows]

    relevant_industries: set = set()
    for r in strict_ultra_all_rows + trend_observation_all_rows + strict_trend_all_rows:
        ind = r.get("industry", "")
        if ind and ind != "-":
            relevant_industries.add(ind)
    board_by_name = {b["name"]: b for b in sector_boards}
    sector_indices: List[Dict[str, Any]] = []
    for ind in sorted(relevant_industries):
        board = board_by_name.get(ind)
        if not board:
            for bn, bd in board_by_name.items():
                if ind in bn or bn in ind:
                    board = bd
                    break
        if board:
            sector_indices.append({
                "name": board["name"],
                "change": board["change"],
                "price": board["price"],
                "up_count": board["up_count"],
                "down_count": board["down_count"],
                "turnover": board["turnover"],
                "source": "筛选",
            })

    intersection_config, intersection_config_meta = resolve_intersection_config(
        load_intersection_calibration()
    )
    intersection_runtime_config = {
        **intersection_config,
        "version": intersection_config_meta["version"],
        "source": intersection_config_meta["source"],
    }

    diag_by_code = {d["code"]: d for d in trend_diagnostics} if "strict" in modes else {}
    pre_intersection_rows = (
        compute_pre_intersection(
            strict_ultra_all_rows, relaxed_confirm_codes, diag_by_code, intersection_runtime_config
        )
        if "strict" in modes else []
    )

    # 范围结论：区分「未符合条件」与「数据不可用」（与引擎共用同一判定）。
    # 候选数读**完整**内部集合，不能被 top 截短（否则 top 小的时候会误报"无候选"）。
    board_scope_status = board_scope_status_for(fallback_snapshot, market_fetch_status)
    board_scope_candidates = len({
        str(row.get("code"))
        for rows in (
            strict_ultra_all_rows, trend_observation_all_rows, strict_trend_all_rows,
            low_ultra_all_rows, low_trend_all_rows, raw_watchlist,
        )
        for row in (rows or [])
        if row.get("code")
    })

    stage_timings["pool_build"] = round(time.time() - t_pool_start, 2)
    t_wash_start = time.time()
    low_open_wash = low_open_wash_rows(enriched, expected_date=ts.strftime("%Y-%m-%d"))
    stage_timings["low_open_wash"] = round(time.time() - t_wash_start, 2)
    hooks.log_line(f"[计时] 候选池构建: {stage_timings['pool_build']:.1f}s；低开洗盘: {stage_timings['low_open_wash']:.1f}s")

    extra_meta = hooks.extra_meta
    if callable(extra_meta):
        extra_meta = extra_meta()
    result: Dict[str, Any] = {
        "meta": {
            "timestamp": ts.strftime("%Y-%m-%d %H:%M:%S"),
            "status": current_status(ts),
            "source": (
                "新浪财经实时备用快照（字段降级）"
                if fallback_snapshot else "东方财富push2实时/快照"
            ) + " + " + kline_source_summary(enriched) + hooks.source_suffix,
            "total_rows": len(market),
            "provider_total": total,
            "market_fetch_complete": market_fetch_status.get("complete"),
            "prefetch_rows": len(prefetch),
            "enriched_rows": len(enriched),
            "elapsed_seconds": round(time.time() - t0, 1),
            "market_data_degraded": fallback_snapshot,
            # 交易板范围：本轮实际筛选范围（只决定筛哪些股票供观察，不授予买入资格）
            "enabled_boards": list(boards_in_use),
            "enabled_boards_label": " + ".join(BOARD_LABELS.get(b, b) for b in boards_in_use),
            "board_counts": {
                "market": count_by_board(market),
                "prefetch": count_by_board(prefetch),
                "strict_rows": count_by_board(enriched),
            },
            **(extra_meta or {}),
        },
        "breadth": breadth,
        "market_fetch_status": market_fetch_status,
        "indices": [{"code": x.get("f12"), "name": x.get("f14"), "price": x.get("f2"), "change": x.get("f3")} for x in indices_raw],
        "errors": errors,
        "warnings": MARKET_WARNINGS,
        "announcement_errors": [],
        "board_scope_status": board_scope_status,
        "board_scope_candidates": board_scope_candidates,
        "board_scope_note": board_scope_note(board_scope_status, boards_in_use, board_scope_candidates),
        "strict_enabled": "strict" in modes,
        # 以下候选池在公告核验期间保持全量；展示裁剪在函数末尾统一进行。
        "strict_ultra": strict_ultra_all_rows,
        "trend_observation": trend_observation_all_rows,
        "strict_trend": strict_trend_all_rows,
        "trend_diagnostics": trend_diagnostics,
        "dual_pool": dual_pool_rows,
        "dual_pool_raw": dual_pool_raw_rows,
        "pre_intersection": pre_intersection_rows,
        "intersection_states": [],
        "intersection_config": intersection_runtime_config,
        "intersection_config_meta": intersection_config_meta,
        "capital_rank": [],
        "low_ultra": low_ultra_all_rows,
        "low_trend": low_trend_all_rows,
        "watchlist": raw_watchlist,
        "sector_indices": sector_indices,
        "has_snapshot": has_snapshot,
        "flow_history_saved": flow_history_saved,
        "flow_minute_filled": flow_minute_filled,
        "low_open_wash": low_open_wash,
    }

    # 看板专有列表（负超单观察等）在公告核验前并入，确保它们与正式池读到同一份风险结果。
    if hooks.build_extras is not None:
        extras = hooks.build_extras(
            enriched=enriched,
            stats=stats,
            flow_history=flow_history,
            ts=ts,
            fallback_snapshot=fallback_snapshot,
            market_fetch_status=market_fetch_status,
        )
        if extras:
            result.update(extras)

    # --- flow detail for key candidates (strict top 5 + low A-class top 5 + holdings) ---
    detail_codes: set = set()
    flow_detail: List[Dict[str, Any]] = []
    for e in (strict_ultra_all[:5] + trend_observation_all[:5] + strict_trend_all[:5]):
        if e.code not in detail_codes:
            detail_codes.add(e.code)
            flow_detail.append(asdict(e))
    for r in low_ultra_all_rows if "low" in modes else []:
        if r.get("class") == "A" and r["code"] not in detail_codes:
            detail_codes.add(r["code"])
            flow_detail.append(r)
            if len([d for d in flow_detail if d.get("class") == "A"]) >= 5:
                break
    holdings_file = SCRIPT_DIR / "holdings.json"
    enriched_by_code = {e.code: e for e in enriched}
    try:
        if holdings_file.exists():
            holdings_data = json.loads(holdings_file.read_text(encoding="utf-8"))
            for h in holdings_data:
                code = h.get("code", "")
                if code and code not in detail_codes:
                    detail_codes.add(code)
                    e = enriched_by_code.get(code)
                    if e:
                        d = asdict(e)
                        d["_holding"] = True
                        flow_detail.append(d)
    except Exception:
        pass
    result["flow_detail"] = flow_detail

    # Yesterday's retained watchlist is also evaluated below. Include its
    # codes in the same announcement check before evaluating that state.
    holding_codes = load_holding_codes()
    wl_state_payload = load_watchlist_breakout_state()
    prev_wl_items = prune_state_by_boards(
        wl_state_payload.get("items") or {}, boards_in_use, holding_codes
    )
    raw_watchlist_codes = {str(row.get("code")) for row in raw_watchlist}
    result["watchlist"] = raw_watchlist + [
        {"code": code, "name": item.get("name") or code}
        for code, item in prev_wl_items.items()
        if code not in raw_watchlist_codes
    ]

    # --- 公告风控查询与统一门槛处理 ---
    if not params.skip_announcements:
        t_ann_start = time.time()
        result["announcement_errors"] = attach_announcement_risks(
            result,
            params.announcement_page_size,
            params.workers,
            progress_callback=hooks.announce_progress,
        )
        apply_announcement_pool_gates(result)
        stage_timings["announcements"] = round(time.time() - t_ann_start, 2)
        hooks.log_line(f"[计时] 公告检查: {stage_timings['announcements']:.1f}s")
    else:
        stage_timings["announcements"] = 0.0
        result["announcement_check_available"] = False
        result["announcement_unknown_codes"] = sorted({
            str(row.get("code"))
            for section in ANNOUNCEMENT_SECTIONS
            for row in (result.get(section) or [])
            if _row_risk_status(row) == RISK_UNKNOWN
        })
        apply_announcement_pool_gates(result)
    t_post_start = time.time()

    # 汇总统一公告风控字典。公告查询结果是唯一权威来源；其它池子只
    # 用来补齐查询结果缺失的代码，且缺失状态一律 unknown（fail-closed）。
    risk_map: Dict[str, str] = {
        str(code): (status if isinstance(status, str) and status in RISK_STATUS_VALUES else RISK_UNKNOWN)
        for code, status in (result.get("announcement_risk_map") or {}).items()
        if code
    }
    for section in ANNOUNCEMENT_SECTIONS:
        for row in (result.get(section) or []):
            code = str(row.get("code") or "")
            if code:
                risk_map.setdefault(code, _row_risk_status(row))

    # 将确切的公告风控状态同步赋给 Enriched 实例（资金排名读它判 clean 加分）。
    for e in enriched:
        e.risk_status = risk_map.get(e.code, RISK_UNKNOWN)

    # --- 在公告检查之后统一执行主力资金优选排序（确保 clean 硬门槛生效） ---
    # 候选集合读**完整**内部池；avoid/unknown 一票否决不进排名，watch_risk 保留。
    strict_candidate_codes = {
        r["code"]
        for r in (result.get("strict_ultra") or []) + (result.get("trend_observation") or [])
        if not risk_blocks_formal_qualification(_row_risk_status(r))
    }
    capital_rank_full = [] if params.skip_capital_ranking or fallback_snapshot else rank_capital_candidates(
        [e for e in enriched if e.code in strict_candidate_codes], stats, flow_history
    )
    for row in capital_rank_full:
        in_ultra = row["code"] in ultra_codes
        in_observation = row["code"] in observation_codes
        in_confirmation = row["code"] in confirmation_codes
        if in_ultra and in_observation:
            row["pool_source"] = "双池交集 + 趋势确认" if in_confirmation else "双池交集"
        elif in_ultra:
            row["pool_source"] = "超短池"
        else:
            row["pool_source"] = "趋势确认池" if in_confirmation else "趋势观察池"
    result["capital_rank"] = capital_rank_full
    # capital_rank 是公告查询完成后新生成的派生池，必须再次走同一套
    # fail-closed 门槛，避免 avoid/unknown 通过重新排名重新出现。
    apply_announcement_pool_gates(result)

    # 观察池构建与突破状态机评估（在公告检查之后执行，接入真实风控）
    # 持仓代码只用于状态剔除时保留监控（取消交易板不等于停止监控已持仓）
    is_today = (wl_state_payload.get("date") == ts.strftime("%Y-%m-%d"))
    if not is_today and prev_wl_items:
        # 跨日：保留昨日设定的触发价基准，重置日内确认计数为0
        for _code, itm in prev_wl_items.items():
            itm["confirm_count"] = 0
            itm["phase"] = "WATCHING"
            itm["breakout_class"] = "WATCHING"
    watchlist_evaluated, next_wl_items = evaluate_watchlist_breakout_states(
        raw_watchlist, enriched_by_code_for_pool, stats, flow_history, prev_wl_items, ts, risk_map
    )
    result["watchlist"] = watchlist_evaluated
    save_watchlist_breakout_state(next_wl_items, ts.strftime("%Y-%m-%d"), hooks.state_commit)

    if result.get("strict_enabled"):
        state_payload = load_intersection_state()
        previous_items = prune_state_by_boards(
            state_payload.get("items") or {}, boards_in_use, holding_codes
        )
        if state_payload.get("date") != ts.strftime("%Y-%m-%d"):
            previous_items = {}
        minute_map: Dict[str, Dict[str, Any]] = {}
        if hooks.minute_map_provider is not None and not fallback_snapshot:
            try:
                minute_map = hooks.minute_map_provider(result, previous_items) or {}
            except Exception as exc:  # noqa: BLE001
                result.setdefault("warnings", []).append(f"状态机分钟线拉取失败：{exc}")
        # 市场环境分级（宽度/指数极端）在核心内统一计算：CLI 与看板必须用同一
        # 口径判定 NORMAL/LIGHT/DOWNGRADE/CASH，CASH 一律禁止新开仓。
        market_context = resolve_market_mode(
            breadth, result.get("indices") or [], intersection_runtime_config
        )
        result["market_context"] = market_context
        state_rows, next_items = evaluate_intersection_states(
            result.get("dual_pool_raw") or [],
            result.get("pre_intersection") or [],
            previous_items,
            ts,
            intersection_runtime_config,
            snapshot_id=hooks.snapshot_id or ts.strftime("%Y-%m-%d %H:%M:%S"),
            risk_map=risk_map,
            minute_map=minute_map,
            market_context=market_context,
        )
        result["intersection_states"] = state_rows
        if minute_map:
            result["minute_fetch_log"] = minute_map
        save_intersection_state(next_items, ts.strftime("%Y-%m-%d"), hooks.state_commit)

    # ── 展示裁剪：top 至此才生效，只改变可见行数 ──────────────────────
    result["strict_ultra"] = _display_rows(result.get("strict_ultra"), params.top)
    result["trend_observation"] = _display_rows(result.get("trend_observation"), params.top)
    result["strict_trend"] = _display_rows(result.get("strict_trend"), params.top)
    result["low_ultra"] = _display_rows(result.get("low_ultra"), max(params.top, 15))
    result["low_trend"] = _display_rows(result.get("low_trend"), max(params.top, 15))
    result["capital_rank"] = _display_rows(result.get("capital_rank"), params.top)

    # 每行标注交易板（三板同表时必须可辨）。放在最后：资金优选、交集状态机、
    # 观察池突破升级后的观察池都是在此之后才生成的派生栏目，早标注会漏掉它们。
    stamp_board_fields(result)
    stage_timings["post_processing"] = round(time.time() - t_post_start, 2)
    stage_timings["total"] = round(time.time() - t0, 2)
    accounted = sum(v for k, v in stage_timings.items() if k != "total")
    stage_timings["other_overhead"] = round(max(0.0, stage_timings["total"] - accounted), 2)
    result["meta"]["stage_timings"] = stage_timings
    result["meta"]["eastmoney_budget"] = eastmoney_registry.GLOBAL_EM_BUDGET.snapshot()
    result["meta"]["elapsed_seconds"] = round(stage_timings["total"], 1)
    hooks.log_line(f"[计时] 排名状态机: {stage_timings['post_processing']:.1f}s")
    hooks.log_line(f"[计时] 总计: {result['meta']['elapsed_seconds']:.1f}s")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="A-share screening query helper for daily-stock-analysis")
    parser.add_argument("--mode", nargs="+", choices=["all", "strict", "low", "watchlist"], default=["strict"], help="screening modules to output (default: original dual screen)")
    parser.add_argument("--format", choices=["md", "json"], default="md", help="output format")
    parser.add_argument("--workers", type=int, default=6, help="concurrent K-line workers")
    parser.add_argument("--top", type=int, default=10, help="max display rows per section")
    parser.add_argument("--save", type=Path, help="also save output to file")
    parser.add_argument("--skip-announcements", action="store_true", help="skip latest-announcement risk check")
    parser.add_argument("--skip-capital-ranking", action="store_true", help="skip capital-flow secondary ranking")
    parser.add_argument("--announcement-page-size", type=int, default=8, help="latest announcement rows per stock")
    parser.add_argument("--network-mode", choices=["auto", "direct", "proxy"], default="auto",
                        help="network mode: auto (measured fastest) / direct / proxy")
    parser.add_argument("--boards", nargs="+", choices=list(BOARD_ORDER), default=[BOARD_MAIN],
                        help="交易板范围（默认 main=仅沪深主板）。可任意非空组合；所选交易板"
                             "统一参与完整筛选（同一门槛/排名/状态机）。未勾选的交易板不进入新增候选。"
                             "本参数只决定筛选范围，不授予任何买入资格。")
    args = parser.parse_args()

    modes = set(args.mode)
    if "all" in modes:
        modes = {"strict", "low", "watchlist"}

    params = ScreeningParams(
        modes=frozenset(modes),
        workers=args.workers,
        top=args.top,
        skip_announcements=args.skip_announcements,
        skip_capital_ranking=args.skip_capital_ranking,
        network_mode=args.network_mode,
        announcement_page_size=args.announcement_page_size,
        enabled_boards=tuple(args.boards),
    )

    def announcement_progress(done: int, total: int, code: str, status: str, source: str) -> None:
        source_label = "缓存" if source == "cache" else "查询"
        print(f"[公告] {done}/{total} {code} {source_label}={status}", file=sys.stderr, flush=True)

    hooks = ScreeningHooks(
        announce_progress=announcement_progress,
        source_suffix="" if args.skip_announcements else " + 东方财富公告",
        log=lambda message: print(message, file=sys.stderr),
    )

    try:
        result = run_screening_core(params, hooks)
    except NetworkUnavailable as exc:
        print(format_network_failure(exc), file=sys.stderr)
        return 2

    # 背景数据在核心筛选、公告门禁和状态机完成后按独立缓存请求；任何失败只
    # 影响报告顶部证据，不改变候选池、排序或状态提交语义。
    try:
        result["market_background"] = build_market_background(
            (result.get("meta") or {}).get("timestamp", "")[:10] or None
        )
    except Exception as exc:
        result.setdefault("warnings", []).append(f"市场背景查询失败：{type(exc).__name__}: {exc}")

    if args.format == "json":
        output = json.dumps(_sanitize_for_json(result), ensure_ascii=False, indent=2)
    else:
        output = render_markdown(result)
    if args.save:
        args.save.parent.mkdir(parents=True, exist_ok=True)
        args.save.write_text(output, encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
