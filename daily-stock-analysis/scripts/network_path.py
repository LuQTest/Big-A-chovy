#!/usr/bin/env python3
"""network_path.py — 东财接口「多路径实测延迟、择优使用」模块。

设计目标：彻底不依赖任何代理软件 / 系统代理设置（scutil / keep_proxy_alive）。
路径优先级完全由代码内的实测数据决定：

  1. 本地直连（永远是一个候选）
  2. 本机候选代理端口（proxy_ports.json 的 candidate_ports，软件无关）
  3. 环境变量 HTTP(S)_PROXY（存在才纳入，仅作为候选之一）
  4. macOS 系统代理（scutil 读取，仅作为候选之一，读不到也不影响）

对每条路径并发实测「真实东财行情接口」延迟（必须返回合法 EM JSON 才算通），
按延迟升序排序供 fetch_json 依次使用；结果带 TTL 缓存，全部失败时短路缓存 30s。
直连若被东财限速/封锁（超时、403、非 JSON），会自动被测出并让位给代理路径，
反之亦然——不预设任何路径"一定可用"，也不预设"直连会被封"。

多端点探测（2026-09-09 增强）：
    原来只测 push2delay 一个端点，但引擎实际会打到 82.push2(资金流) / push2his(K线)
    等不同域名。历史故障：82.push2 曾在某出口超时而 push2delay 正常，单端点探测发现不了。
    现在主端点必须通，其余端点失败只记为「降级」并加排序惩罚，不一票否决。

切换粘性（2026-09-09 增强）：
    实测两条路常只差 1~2ms（如 175.9 vs 177.2），纯按延迟排序会因测量噪声来回
    抖动、白白浪费连接池。当前路径只要在最快路径 STICKY_MARGIN_MS 以内就保持不变。

直接运行本文件可看诊断表：python3 network_path.py
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import eastmoney_registry  # 同目录：东财端点注册表 + 全局请求预算
import tls_context  # 同目录：TLS 校验上下文唯一来源

try:
    import requests
    requests.packages.urllib3.disable_warnings()
except Exception:  # 引擎在无 requests 环境走 urllib 兜底，本模块静默降级
    requests = None

# ---- 配置 ----
def _build_probe_endpoints() -> Tuple[Tuple[str, str, Dict[str, Any]], ...]:
    clist_urls = eastmoney_registry.endpoint_urls("clist")
    fflow_urls = eastmoney_registry.endpoint_urls("fflow_kline")
    return (
        ("webguest", clist_urls[0], eastmoney_registry.endpoint_params("clist", include_probe=True)),
        ("webguest82", clist_urls[1] if len(clist_urls) > 1 else clist_urls[0],
         eastmoney_registry.endpoint_params("clist_startup", include_probe=True)),
        ("fflow", fflow_urls[0], eastmoney_registry.endpoint_params("fflow_kline", include_probe=True)),
    )


# 健康检查端点。首个端点是筛选器实际使用的 webguest 主入口，必须通；
# 其余为辅助端点，不通只记降级 + 排序惩罚。
PROBE_ENDPOINTS: Tuple[Tuple[str, str, Dict[str, Any]], ...] = _build_probe_endpoints()
PROBE_HEADERS = eastmoney_registry.default_headers()
PROBE_TIMEOUT = 3.0        # 单端点探测超时（秒）
CACHE_TTL = 300.0          # 成功结果的缓存时长（秒）
NEGATIVE_TTL = 30.0        # 全部失败的负缓存时长（秒），避免网络断开时每次请求都探测
SLOW_PATH_MS = 2000.0      # 超过此延迟视为「太慢」，有替代路径时不用它
STICKY_MARGIN_MS = 50.0    # 当前路径比最快路径慢不超过这个值就不切换（防抖动）
DEGRADE_PENALTY_MS = 1000.0  # 每个不通的辅助端点的排序惩罚
FAIL_STREAK_LIMIT = 3      # 连续失败几次后进入冷却
COOLDOWN_SEC = 60.0        # 冷却时长（秒），期间不再探测该路径
INVALIDATE_MIN_INTERVAL = 15.0  # 两次失败触发清缓存的最小间隔（秒），防止可选故障引发探针风暴
PROBE_FAIL_BACKOFF_SEC = 900.0  # 主端点探测失败的候选路径（如未启动的备用代理端口）退避时长（秒），期间重探跳过它

DEFAULT_LOCAL_PROXY_PORTS: Tuple[int, ...] = (7890, 7897)
# 与 keep_proxy_alive.sh 共用同一份配置，换代理软件只改这一处
_PORTS_CONFIG_PATH = Path(__file__).resolve().parent / "proxy_ports.json"


def load_candidate_ports() -> Tuple[int, ...]:
    """从 proxy_ports.json 读候选端口；文件缺失或格式错误时退回默认值。

    注意：keep_proxy_alive.sh 读的是同一个文件，换代理软件改一处即可。
    """
    try:
        if _PORTS_CONFIG_PATH.exists():
            data = json.loads(_PORTS_CONFIG_PATH.read_text(encoding="utf-8"))
            ports = data.get("candidate_ports")
            if isinstance(ports, list):
                parsed = tuple(int(p) for p in ports if str(p).strip().isdigit())
                if parsed:
                    return parsed
    except Exception:
        pass
    return DEFAULT_LOCAL_PROXY_PORTS


LOCAL_PROXY_PORTS: Tuple[int, ...] = load_candidate_ports()

_lock = threading.Lock()
_cached_paths: Optional[List[Dict[str, Any]]] = None   # 排好序的可用路径
_cached_at: float = 0.0
_cached_ok: bool = False
_independent_candidates: Optional[List[Tuple[str, Optional[str]]]] = None
_independent_candidates_at: float = 0.0
_thread_sessions = threading.local()                   # 每线程独占 Session 池，避免跨线程 close 误杀
_proxy_sessions: Dict[str, Any] = {}                   # 保留旧符号以兼容外部只读引用，不再跨线程共享
_current_label: Optional[str] = None                   # 当前选中路径，用于切换粘性
_fail_streak: Dict[str, int] = {}                      # label -> 连续失败次数
_cooldown_until: Dict[str, float] = {}                 # label -> 冷却截止时间戳
_last_switch_reason: str = ""                          # 最近一次切换原因（诊断用）
_probe_in_flight: Optional[threading.Event] = None     # 并发缓存未命中合并（single-flight）
_last_invalidate_at: float = 0.0                       # 上次非强制 invalidate 时间戳
_probe_history: List[Dict[str, Any]] = []              # 最近探测触发原因与时间（上限 50 条）
_probe_backoff_until: Dict[str, float] = {}            # label -> 探测失败后退避截止时间戳


def _scutil_proxy_url(*, deadline: float | None = None) -> str:
    """读 macOS 系统代理（仅作为候选，读不到/非 darwin 一律返回空）。"""
    if sys.platform != "darwin":
        return ""
    try:
        timeout = 5.0
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                return ""
        out = subprocess.run(["scutil", "--proxy"], capture_output=True, text=True, timeout=timeout)
        if out.returncode == 0:
            m = re.search(r"HTTPSProxy\s*:\s*([\d.]+)", out.stdout or "")
            pm = re.search(r"HTTPSPort\s*:\s*(\d+)", out.stdout or "")
            if m and pm:
                return f"http://{m.group(1)}:{pm.group(1)}"
    except Exception:
        pass
    return ""


def candidate_paths(*, deadline: float | None = None) -> List[Tuple[str, Optional[str]]]:
    """枚举候选路径 [(label, proxy_url|None)]，proxy_url=None 表示直连。"""
    paths: List[Tuple[str, Optional[str]]] = [("直连", None)]
    seen: set[str] = set()

    def _add(url: str) -> None:
        if not url or url in seen:
            return
        try:
            p = urlparse(url)
            if p.scheme not in ("http", "https") or not p.hostname or p.port is None:
                return
        except Exception:
            return
        seen.add(url)
        paths.append((f"代理{p.hostname}:{p.port}", url))

    # 本机端口优先：环境变量代理（如 IDE 沙盒注入的）只作兜底候选
    for port in LOCAL_PROXY_PORTS:
        _add(f"http://127.0.0.1:{port}")
    env_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    if env_proxy:
        _add(env_proxy)
    _add(_scutil_proxy_url(deadline=deadline))
    return paths


def _thread_session_map() -> Dict[str, Any]:
    mapping = getattr(_thread_sessions, "sessions", None)
    if mapping is None:
        mapping = {}
        _thread_sessions.sessions = mapping
    return mapping


def _session_for(proxy_url: Optional[str]):
    """返回当前线程独占且可复用的 requests.Session（直连与代理均按线程隔离）。"""
    if requests is None:
        return None
    key = "__direct__" if proxy_url is None else str(proxy_url)
    mapping = _thread_session_map()
    s = mapping.get(key)
    if s is None:
        s = requests.Session()
        s.trust_env = False
        if proxy_url is not None:
            s.proxies = {"http": proxy_url, "https": proxy_url}
        mapping[key] = s
    return s


def reset_thread_session(proxy_url: Optional[str] = None) -> None:
    """仅关闭并重建当前线程对应的 Session，不影响其他并发 worker。"""
    key = "__direct__" if proxy_url is None else str(proxy_url)
    mapping = _thread_session_map()
    old = mapping.pop(key, None)
    if old is not None:
        try:
            old.close()
        except Exception:
            pass


def _is_em_json(data: Any) -> bool:
    # Reject HTTP-200 error bodies; a healthy Eastmoney response has rc=0 and data.
    if not isinstance(data, dict) or data.get("rc", 0) not in (0, "0"):
        return False
    return isinstance(data.get("data"), dict)


def _probe_requests(proxy_url: Optional[str], *, deadline: float | None = None) -> Dict[str, Optional[float]]:
    """用 requests 依次探测各端点，返回 {端点名: 延迟ms 或 None}。"""
    result: Dict[str, Optional[float]] = {name: None for name, _, _ in PROBE_ENDPOINTS}
    session = _session_for(proxy_url)
    if session is None:
        return result
    for name, url, params in PROBE_ENDPOINTS:
        req_timeout = PROBE_TIMEOUT
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            req_timeout = min(PROBE_TIMEOUT, remaining)
        try:
            eastmoney_registry.GLOBAL_EM_BUDGET.acquire("probe", endpoint=str(name))
        except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded):
            result[name] = None
            continue
        try:
            t0 = time.perf_counter()
            resp = session.get(url, params=params, headers=PROBE_HEADERS,
                               timeout=req_timeout, verify=tls_context.requests_verify())
            if getattr(resp, "status_code", 200) == 429:
                eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                    (getattr(resp, "headers", None) or {}).get("Retry-After"),
                    source=f"probe:{name}",
                )
                result[name] = None
                continue
            resp.raise_for_status()
            data = resp.json()
            latency = (time.perf_counter() - t0) * 1000.0
            eastmoney_registry.GLOBAL_EM_BUDGET.record_timing(
                latency / 1000.0, category="probe", endpoint=str(name)
            )
            if _is_em_json(data):
                result[name] = round(latency, 1)
            else:
                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                    "em_rc", category="probe", endpoint=str(name)
                )
                result[name] = None
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 429:
                headers = getattr(getattr(exc, "response", None), "headers", None) or {}
                eastmoney_registry.GLOBAL_EM_BUDGET.record_429(headers.get("Retry-After"), source=f"probe:{name}")
            else:
                kind = eastmoney_registry.classify_request_error(exc, status_code=status)
                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                    kind, category="probe", endpoint=str(name)
                )
                if kind == "disconnect":
                    reset_thread_session(proxy_url)
            result[name] = None
    return result


def _probe_urllib(proxy_url: Optional[str], *, deadline: float | None = None) -> Dict[str, Optional[float]]:
    """无 requests 环境用标准库探测（与引擎 urllib 兜底同一传输方式）。"""
    result: Dict[str, Optional[float]] = {name: None for name, _, _ in PROBE_ENDPOINTS}
    ssl_ctx = tls_context.build_context()
    for name, url, params in PROBE_ENDPOINTS:
        req_timeout = PROBE_TIMEOUT
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            req_timeout = min(PROBE_TIMEOUT, remaining)
        try:
            eastmoney_registry.GLOBAL_EM_BUDGET.acquire("probe", endpoint=str(name))
        except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded):
            result[name] = None
            continue
        try:
            handlers = [urllib.request.HTTPSHandler(context=ssl_ctx)]
            if proxy_url:
                handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
            else:
                handlers.append(urllib.request.ProxyHandler({}))
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}",
                                         headers=PROBE_HEADERS)
            t0 = time.perf_counter()
            with opener.open(req, timeout=req_timeout) as resp:
                if resp.status == 429:
                    eastmoney_registry.GLOBAL_EM_BUDGET.record_429(resp.headers.get("Retry-After"), source=f"probe:{name}")
                    result[name] = None
                    continue
                if resp.status != 200:
                    eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                        "http_403" if resp.status == 403 else "http_other",
                        category="probe",
                        endpoint=str(name),
                    )
                    result[name] = None
                    continue
                data = json.loads(resp.read().decode("utf-8", "replace"))
            latency = (time.perf_counter() - t0) * 1000.0
            eastmoney_registry.GLOBAL_EM_BUDGET.record_timing(
                latency / 1000.0, category="probe", endpoint=str(name)
            )
            if _is_em_json(data):
                result[name] = round(latency, 1)
            else:
                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                    "em_rc", category="probe", endpoint=str(name)
                )
                result[name] = None
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                eastmoney_registry.GLOBAL_EM_BUDGET.record_429(exc.headers.get("Retry-After") if exc.headers else None, source=f"probe:{name}")
            else:
                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                    "http_403" if exc.code == 403 else "http_other",
                    category="probe",
                    endpoint=str(name),
                )
            result[name] = None
        except Exception as exc:
            eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                eastmoney_registry.classify_request_error(exc),
                category="probe",
                endpoint=str(name),
            )
            result[name] = None
    return result


def _probe_all(proxy_url: Optional[str], *, deadline: float | None = None) -> Dict[str, Optional[float]]:
    """按当前环境可用的传输库探测所有端点（requests 优先，否则标准库）。"""
    if requests is not None:
        return _probe_requests(proxy_url, deadline=deadline)
    return _probe_urllib(proxy_url, deadline=deadline)


def _probe_one(label: str, proxy_url: Optional[str], *, deadline: float | None = None) -> Optional[Dict[str, Any]]:
    """实测单条路径；主端点不通返回 None，否则返回带降级信息的路径描述。"""
    try:
        raw = _probe_all(proxy_url, deadline=deadline)
    except TypeError:
        raw = _probe_all(proxy_url)
    primary_name = PROBE_ENDPOINTS[0][0]
    primary = raw.get(primary_name)
    if primary is None:
        return None  # 主端点不通 → 这条路径不可用
    degraded = [name for name, _, _ in PROBE_ENDPOINTS[1:] if raw.get(name) is None]
    # 综合延迟：各端点实测值的最大值（保守），再加降级惩罚
    observed = [v for v in raw.values() if v is not None]
    score = max(observed) + DEGRADE_PENALTY_MS * len(degraded)
    return {
        "label": label,
        "proxy": proxy_url,
        "latency_ms": round(primary, 1),      # 主端点实测延迟（展示用）
        "score": round(score, 1),             # 排序用（含降级惩罚）
        "degraded": degraded,                 # 不通的辅助端点
        "endpoints": raw,
    }


def _in_cooldown(label: str) -> bool:
    return time.time() < _cooldown_until.get(label, 0.0)


def _in_probe_backoff(label: str) -> bool:
    return time.time() < _probe_backoff_until.get(label, 0.0)


def record_failure(label: str) -> None:
    """请求失败时调用：累计失败次数，达阈值后该路径进入冷却。"""
    with _lock:
        _fail_streak[label] = _fail_streak.get(label, 0) + 1
        if _fail_streak[label] >= FAIL_STREAK_LIMIT:
            _cooldown_until[label] = time.time() + COOLDOWN_SEC


def record_success(label: str) -> None:
    with _lock:
        _fail_streak.pop(label, None)
        _cooldown_until.pop(label, None)


def probe_paths(*, deadline: float | None = None) -> List[Dict[str, Any]]:
    """并发探测候选路径，并在 deadline 前返回。

    探测线程必须是 daemon 线程。  ``ThreadPoolExecutor`` 的 worker 会被
    ``concurrent.futures`` 的解释器退出钩子再次等待，即使调用方已经超时
    返回，冷启动子进程仍可能被慢探测拖住。这里让探测结果只写入本轮的
    局部数组；超时后的迟到结果既不返回，也不进入全局缓存。
    """
    if deadline is not None and time.monotonic() >= deadline:
        return []
    candidates = candidate_paths(deadline=deadline)
    if deadline is not None and time.monotonic() >= deadline:
        return []
    # 冷却中的路径先跳过；若全部在冷却则本轮全部放行，避免无路可走
    active = [c for c in candidates if not _in_cooldown(c[0])] or candidates
    # 上一轮探测主端点失败的候选路径在退避期内跳过（如未启动的备用代理端口 7897），
    # 避免每次重探都白白发出 3 个必失败的东财探针；若全部在退避则照常全部探测，便于发现恢复。
    active = [c for c in active if not _in_probe_backoff(c[0])] or active
    results: List[Optional[Dict[str, Any]]] = [None] * len(active)

    def run_one(index: int, label: str, proxy: Optional[str]) -> None:
        try:
            try:
                results[index] = _probe_one(label, proxy, deadline=deadline)
            except TypeError:
                results[index] = _probe_one(label, proxy)
        except Exception:
            results[index] = None

    threads: list[threading.Thread] = []
    for index, (label, proxy) in enumerate(active):
        thread = threading.Thread(
            target=run_one,
            args=(index, label, proxy),
            name=f"a-share-network-probe-{index}",
            daemon=True,
        )
        threads.append(thread)
        thread.start()

    # Without an explicit caller budget, bound a probe round by the existing
    # per-endpoint timeout plus a small scheduling allowance.  With a caller
    # budget, no join may cross it.
    wait_until = deadline if deadline is not None else time.monotonic() + (PROBE_TIMEOUT + 1.0) * max(1, len(PROBE_ENDPOINTS))
    for thread in threads:
        remaining = wait_until - time.monotonic()
        if remaining <= 0:
            break
        thread.join(timeout=remaining)
    if deadline is not None and time.monotonic() >= deadline:
        return []
    now = time.time()
    with _lock:
        for (label, _proxy), result, thread in zip(active, results, threads):
            if result is None:
                if thread.is_alive():
                    continue  # 探测线程尚未结束（超时未返回），不能据此判定该路径失败
                _probe_backoff_until[label] = now + PROBE_FAIL_BACKOFF_SEC
            else:
                _probe_backoff_until.pop(label, None)
    paths = [r for r in results if r is not None]
    if not paths:
        return []
    # 有替代路径时剔除「太慢」的；全都慢则保留最快的那个。
    # 注意：必须用主端点实测延迟(latency_ms)判断，不能用含降级惩罚的 score——
    # 否则辅助端点不通时惩罚把 score 抬到 2000+，会把所有路径误判成"太慢"只剩一条。
    usable = [p for p in paths if p["latency_ms"] <= SLOW_PATH_MS]
    paths = usable if usable else [min(paths, key=lambda p: p["latency_ms"])]
    paths.sort(key=lambda r: r["score"])
    return _apply_sticky(paths)


def _apply_sticky(paths: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """当前路径只要在最快路径 STICKY_MARGIN_MS 以内就保持不动，避免抖动。"""
    global _current_label, _last_switch_reason
    if not _current_label or len(paths) < 2:
        return paths
    cur = next((p for p in paths if p["label"] == _current_label), None)
    if cur is None:
        return paths
    fastest = paths[0]
    if cur is fastest:
        return paths
    if cur["score"] <= fastest["score"] + STICKY_MARGIN_MS:
        _last_switch_reason = f"保持 {cur['label']}（比最快慢 {cur['score'] - fastest['score']:.1f}，未超粘性阈值）"
        return [cur] + [p for p in paths if p is not cur]
    _last_switch_reason = f"{cur['label']} → {fastest['label']}（快 {cur['score'] - fastest['score']:.1f}）"
    return paths


def best_paths(max_age: float = CACHE_TTL, *, deadline: float | None = None, reason: str = "cache_miss") -> List[Dict[str, Any]]:
    """带缓存的可用路径列表（按实测延迟升序，最快在前）。并发缓存未命中合并为单次探测。"""
    global _cached_paths, _cached_at, _cached_ok, _probe_in_flight
    if deadline is not None and time.monotonic() >= deadline:
        return []
    wait_event: Optional[threading.Event] = None
    is_leader = False
    with _lock:
        now = time.time()
        if _cached_paths is not None:
            ttl = CACHE_TTL if _cached_ok else NEGATIVE_TTL
            if now - _cached_at <= ttl:
                return list(_cached_paths)
        if _probe_in_flight is not None:
            wait_event = _probe_in_flight
        else:
            wait_event = threading.Event()
            _probe_in_flight = wait_event
            is_leader = True

    if not is_leader:
        timeout = (deadline - time.monotonic()) if deadline is not None else (PROBE_TIMEOUT + 1.0) * max(1, len(PROBE_ENDPOINTS))
        if timeout > 0:
            wait_event.wait(timeout=timeout)
        with _lock:
            return list(_cached_paths or [])

    try:
        paths = probe_paths(deadline=deadline)
        if deadline is not None and time.monotonic() >= deadline:
            return []
        with _lock:
            _cached_paths = paths
            _cached_ok = bool(paths)
            _cached_at = time.time()
            _probe_history.append({
                "ts": round(_cached_at, 3),
                "reason": reason,
                "ok": bool(paths),
                "winners": len(paths),
            })
            if len(_probe_history) > 50:
                del _probe_history[:-50]
        return list(paths)
    finally:
        with _lock:
            if _probe_in_flight is wait_event:
                _probe_in_flight = None
            wait_event.set()


def invalidate(*, reason: str = "manual", force: bool = True) -> bool:
    """丢弃测速缓存，下一次请求重新实测。

    force=False（错误路径调用）受 INVALIDATE_MIN_INTERVAL 限频，防止连续失败触发探针风暴。
    """
    global _cached_paths, _cached_at, _cached_ok, _last_invalidate_at
    now = time.monotonic()
    with _lock:
        if not force and _last_invalidate_at > 0 and (now - _last_invalidate_at) < INVALIDATE_MIN_INTERVAL:
            return False
        _cached_paths = None
        _cached_at = 0.0
        _cached_ok = False
        _last_invalidate_at = now
        return True


def ordered_sessions(direct_session, *, deadline: float | None = None) -> List[Tuple[str, Any]]:
    """auto 模式专用：返回 [(label, requests.Session)]，实测最快路径排最前。

    direct_session 复用调用方已有的直连会话；代理路径在模块内建会话（trust_env=False，
    不跟随系统代理，保证路径与实测完全一致）。
    """
    global _current_label
    if requests is None:
        return [("直连", direct_session)]
    if deadline is not None and time.monotonic() >= deadline:
        return []
    paths = best_paths(deadline=deadline)
    if deadline is not None and time.monotonic() >= deadline:
        return []
    sessions: List[Tuple[str, Any]] = []
    for path in paths:
        proxy = path["proxy"]
        sessions.append((path["label"], direct_session if proxy is None else _session_for(proxy)))
    if not sessions:
        # 一条都不通时仍给直连一个机会（可能刚断网恢复，负缓存 30s 后会重测）
        sessions.append(("直连", direct_session))
        _current_label = "直连"
    else:
        _current_label = paths[0]["label"]
    return sessions


def independent_path_candidates(*, deadline: float | None = None) -> List[Tuple[str, Optional[str]]]:
    """Return measured routes, or all non-cooled candidates for an independent host.

    The cached Eastmoney probe can legitimately have no winning path while a
    different provider (for example Sina) remains reachable through one of
    those same routes. Keep normal latency/sticky ordering when Eastmoney has
    winners; only bypass that endpoint-specific negative result, while still
    respecting the existing candidate list and circuit cooldowns.
    """
    paths = best_paths(deadline=deadline)
    if paths:
        candidates = [(path["label"], path["proxy"]) for path in paths]
    else:
        global _independent_candidates, _independent_candidates_at
        with _lock:
            cached = _independent_candidates
            cache_fresh = cached is not None and time.time() - _independent_candidates_at <= NEGATIVE_TTL
        if cache_fresh:
            candidates = list(cached or [])
        else:
            candidates = candidate_paths(deadline=deadline)
            if deadline is None or time.monotonic() < deadline:
                with _lock:
                    _independent_candidates = list(candidates)
                    _independent_candidates_at = time.time()
        active = [entry for entry in candidates if not _in_cooldown(entry[0])]
        candidates = active or candidates
        if _current_label:
            current = next((entry for entry in candidates if entry[0] == _current_label), None)
            if current is not None:
                candidates = [current] + [entry for entry in candidates if entry is not current]
    return candidates


def ordered_independent_sessions(
    direct_session, *, deadline: float | None = None
) -> List[Tuple[str, Any]]:
    """Build reusable sessions for the routes available to an independent host."""
    if requests is None:
        return []
    candidates = independent_path_candidates(deadline=deadline)
    sessions = [
        (label, direct_session if proxy is None else _session_for(proxy))
        for label, proxy in candidates
    ]
    return sessions


def best_proxy_url(*, deadline: float | None = None) -> Optional[str]:
    """实测最优路径的代理 URL；最优是直连（或全不通）时返回 None。

    注意：必须取排序后的第一条判断。原实现遍历找「第一个代理」，
    会导致直连明明更快时仍返回某个代理，看板因此永远走代理。
    """
    paths = best_paths(deadline=deadline)
    if not paths:
        return None
    return paths[0]["proxy"]  # 直连时 proxy 为 None


def has_working_path() -> bool:
    """是否至少有一条路径能真正拿到东财数据（直连通了也算）。"""
    return bool(best_paths())


def warm_up() -> List[Dict[str, Any]]:
    """启动时预热：实测一遍并填充缓存，返回路径表。"""
    return best_paths()


def diagnostics() -> Dict[str, Any]:
    """诊断信息：配置来源、候选端口、各路径实测、粘性/冷却状态。"""
    with _lock:
        return {
            "ports_config": str(_PORTS_CONFIG_PATH),
            "ports_config_exists": _PORTS_CONFIG_PATH.exists(),
            "candidate_ports": list(LOCAL_PROXY_PORTS),
            "probe_endpoints": [name for name, _, _ in PROBE_ENDPOINTS],
            "current_label": _current_label,
            "last_switch_reason": _last_switch_reason,
            "fail_streak": dict(_fail_streak),
            "cooldown_until": {k: round(v - time.time(), 1)
                               for k, v in _cooldown_until.items() if v > time.time()},
            "probe_backoff_until": {k: round(v - time.time(), 1)
                                    for k, v in _probe_backoff_until.items() if v > time.time()},
            "probe_history": list(_probe_history),
            "paths": best_paths(),
        }


def _validate_registered_payload(validator: str, payload: Any) -> Tuple[bool, str]:
    """按端点契约校验最小业务结构（字段单位与业务计算留给业务模块，此处拦截空壳响应）。"""
    if not isinstance(payload, dict):
        return False, "non_dict_json"
    if validator == "em_clist":
        rc = payload.get("rc")
        if rc not in (0, "0"):
            return False, f"em_rc={rc}"
        data = payload.get("data")
        if not isinstance(data, dict):
            return False, "missing_data_dict"
        total = data.get("total")
        diff = data.get("diff")
        if not isinstance(total, int) or total <= 0:
            return False, f"invalid_total={total}"
        if not isinstance(diff, list) or not diff:
            return False, "empty_or_missing_diff"
        first = diff[0]
        if eastmoney_registry.validate_security_identity(first) is None:
            return False, "invalid_identity_in_diff"
        return True, f"ok(total={total},rows={len(diff)})"
    if validator == "em_ulist":
        rc = payload.get("rc")
        if rc not in (0, "0"):
            return False, f"em_rc={rc}"
        data = payload.get("data")
        if not isinstance(data, dict):
            return False, "missing_data_dict"
        diff = data.get("diff")
        if not isinstance(diff, list) or not diff:
            return False, "empty_or_missing_diff"
        first = diff[0]
        if eastmoney_registry.validate_security_identity(first) is None:
            return False, "invalid_identity_in_diff"
        return True, f"ok(rows={len(diff)})"
    if validator == "em_fflow_kline":
        rc = payload.get("rc")
        if rc not in (0, "0"):
            return False, f"em_rc={rc}"
        data = payload.get("data")
        if not isinstance(data, dict):
            return False, "missing_data_dict"
        klines = data.get("klines")
        if not isinstance(klines, list):
            return False, "missing_klines_list"
        return True, f"ok(klines={len(klines)})"
    if validator == "em_trends2":
        rc = payload.get("rc")
        if rc not in (0, "0"):
            return False, f"em_rc={rc}"
        data = payload.get("data")
        if not isinstance(data, dict):
            return False, "missing_data_dict"
        trends = data.get("trends")
        if not isinstance(trends, list):
            return False, "missing_trends_list"
        return True, f"ok(trends={len(trends)})"
    if validator == "em_json_data_dict":
        rc = payload.get("rc")
        if rc not in (0, "0"):
            return False, f"em_rc={rc}"
        if not isinstance(payload.get("data"), dict):
            return False, "missing_data_dict"
        return True, "ok"
    if validator == "anotice_list":
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("list"), list):
            return True, f"ok(rows={len(data['list'])})"
        return False, "missing_anotice_list"
    if validator == "sentiment_pool":
        if "rc" not in payload or payload.get("rc") not in (0, "0"):
            return False, f"em_rc={payload.get('rc')}"
        data = payload.get("data")
        if data is None:
            return True, "ok(empty_pool)"
        if isinstance(data, dict):
            pool = data.get("pool")
            tc = data.get("tc")
            if isinstance(pool, list):
                if isinstance(tc, int) and tc > len(pool):
                    return True, f"ok(sample={len(pool)}/{tc})"
                return True, f"ok(rows={len(pool)})"
            if tc == 0:
                return True, "ok(empty_pool)"
        return False, "missing_sentiment_pool"
    return True, "ok"


def _recent_trade_date_compact() -> str:
    beijing = timezone(timedelta(hours=8))
    dt = datetime.now(beijing)
    if dt.weekday() == 5:
        dt -= timedelta(days=1)
    elif dt.weekday() == 6:
        dt -= timedelta(days=2)
    return dt.strftime("%Y%m%d")


def check_all_endpoints(
    *,
    proxy_url: Optional[str] = None,
    timeout: float = 5.0,
    date_compact: Optional[str] = None,
) -> Dict[str, Any]:
    """显式全量端点体检：区分核心端点失败（CRITICAL_FAIL）与可选端点降级（OPTIONAL_DEGRADED）。"""
    endpoints = eastmoney_registry.list_endpoints()
    probe_date = date_compact or _recent_trade_date_compact()
    items: List[Dict[str, Any]] = []
    critical_failures: List[str] = []
    optional_degraded: List[str] = []
    skipped_cooldown: List[str] = []

    session = _session_for(proxy_url)
    ssl_ctx = tls_context.build_context()

    for name, spec in endpoints.items():
        critical = bool(spec.get("critical", False))
        urls = eastmoney_registry.endpoint_urls(name)
        headers = eastmoney_registry.endpoint_headers(name)
        extra = {"date": probe_date} if spec.get("validator") == "sentiment_pool" else None
        params = eastmoney_registry.endpoint_params(name, extra=extra, include_probe=True)
        validator = str(spec.get("validator") or "em_json_data_dict")

        passed = False
        rate_limited_here = False
        skipped_by_cooldown = False
        best_url = urls[0] if urls else ""
        latency_ms: Optional[float] = None
        detail = "no_hosts"
        error_kind = ""

        if eastmoney_registry.GLOBAL_EM_BUDGET.cooldown_remaining() > 0:
            skipped_by_cooldown = True
            error_kind = "cooldown"
            detail = f"因冷却未测（剩余 {eastmoney_registry.GLOBAL_EM_BUDGET.cooldown_remaining():.1f}s）"
        else:
            for url in urls:
                best_url = url
                try:
                    eastmoney_registry.GLOBAL_EM_BUDGET.acquire("check_all")
                except eastmoney_registry.EastmoneyRateLimited as exc:
                    skipped_by_cooldown = True
                    error_kind = "cooldown"
                    detail = f"因冷却未测（{exc}）"
                    break
                except eastmoney_registry.EastmoneyBudgetExceeded as exc:
                    error_kind = "budget_exceeded"
                    detail = str(exc)
                    break

                t0 = time.perf_counter()
                try:
                    if session is not None:
                        resp = session.get(url, params=params, headers=headers,
                                           timeout=timeout, verify=tls_context.requests_verify())
                        status_code = getattr(resp, "status_code", 200)
                        if status_code == 429:
                            hdrs = getattr(resp, "headers", None) or {}
                            wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                                hdrs.get("Retry-After"), source=f"check_all:{name}"
                            )
                            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                            rate_limited_here = True
                            error_kind = "http_429"
                            detail = f"HTTP 429 (Retry-After={wait_s:.1f}s)"
                            break
                        if status_code != 200:
                            error_kind = "http_403" if status_code == 403 else f"http_{status_code}"
                            eastmoney_registry.GLOBAL_EM_BUDGET.record_error("http_403" if status_code == 403 else "http_other")
                            detail = f"HTTP {status_code}"
                            continue
                        payload = resp.json()
                    else:
                        handlers = [urllib.request.HTTPSHandler(context=ssl_ctx)]
                        if proxy_url:
                            handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
                        else:
                            handlers.append(urllib.request.ProxyHandler({}))
                        opener = urllib.request.build_opener(*handlers)
                        req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}", headers=headers)
                        with opener.open(req, timeout=timeout) as resp:
                            if resp.status == 429:
                                wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                                    resp.headers.get("Retry-After") if resp.headers else None,
                                    source=f"check_all:{name}",
                                )
                                latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                                rate_limited_here = True
                                error_kind = "http_429"
                                detail = f"HTTP 429 (Retry-After={wait_s:.1f}s)"
                                break
                            if resp.status != 200:
                                error_kind = f"http_{resp.status}"
                                eastmoney_registry.GLOBAL_EM_BUDGET.record_error("http_403" if resp.status == 403 else "http_other")
                                detail = f"HTTP {resp.status}"
                                continue
                            payload = json.loads(resp.read().decode("utf-8", "replace"))
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    ok, reason = _validate_registered_payload(validator, payload)
                    if ok:
                        passed = True
                        detail = reason
                        error_kind = ""
                        break
                    error_kind = "contract_fail"
                    eastmoney_registry.GLOBAL_EM_BUDGET.record_error("em_rc")
                    detail = reason
                except urllib.error.HTTPError as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    if exc.code == 429:
                        wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                            exc.headers.get("Retry-After") if exc.headers else None,
                            source=f"check_all:{name}",
                        )
                        rate_limited_here = True
                        error_kind = "http_429"
                        detail = f"HTTP 429 (Retry-After={wait_s:.1f}s)"
                        break
                    error_kind = "http_403" if exc.code == 403 else f"http_{exc.code}"
                    eastmoney_registry.GLOBAL_EM_BUDGET.record_error("http_403" if exc.code == 403 else "http_other")
                    detail = f"HTTPError: HTTP Error {exc.code}: {exc.reason}"
                except Exception as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if status == 429:
                        hdrs = getattr(getattr(exc, "response", None), "headers", None) or {}
                        wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                            hdrs.get("Retry-After"), source=f"check_all:{name}"
                        )
                        rate_limited_here = True
                        error_kind = "http_429"
                        detail = f"HTTP 429 (Retry-After={wait_s:.1f}s)"
                        break
                    error_kind = eastmoney_registry.classify_request_error(exc, status_code=status)
                    eastmoney_registry.GLOBAL_EM_BUDGET.record_error(error_kind)
                    detail = f"{type(exc).__name__}: {str(exc)[:120]}"

        if passed:
            status_label = "OK"
        elif skipped_by_cooldown:
            status_label = "SKIPPED_COOLDOWN"
            skipped_cooldown.append(name)
            if critical:
                critical_failures.append(name)
        elif rate_limited_here:
            status_label = "RATE_LIMITED"
            if critical:
                critical_failures.append(name)
            else:
                optional_degraded.append(name)
        elif critical:
            status_label = "CRITICAL_FAIL"
            critical_failures.append(name)
        else:
            status_label = "OPTIONAL_DEGRADED"
            optional_degraded.append(name)

        items.append({
            "name": name,
            "critical": critical,
            "status": status_label,
            "ok": passed,
            "latency_ms": latency_ms,
            "url": best_url,
            "error_kind": error_kind,
            "detail": detail,
        })

    if critical_failures:
        overall = "CRITICAL_FAIL"
    elif optional_degraded or skipped_cooldown:
        overall = "OPTIONAL_DEGRADED"
    else:
        overall = "OK"

    return {
        "overall": overall,
        "proxy": proxy_url,
        "date": probe_date,
        "critical_total": sum(1 for i in items if i["critical"]),
        "critical_failed": critical_failures,
        "optional_total": sum(1 for i in items if not i["critical"]),
        "optional_degraded": optional_degraded,
        "skipped_cooldown": skipped_cooldown,
        "endpoints": items,
    }


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="东财网络路径探测与端点全量体检")
    parser.add_argument("--check-all", action="store_true", help="检查注册表中全部核心与可选东财端点")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果（配合 --check-all）")
    args = parser.parse_args(argv)

    if args.check_all:
        paths = probe_paths()
        proxy_url = paths[0]["proxy"] if paths else None
        report = check_all_endpoints(proxy_url=proxy_url)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            route_label = paths[0]["label"] if paths else "直连"
            print(f"全量端点体检（出口: {route_label}，参考日: {report['date']}）")
            print(f"总体状态: {report['overall']}  "
                  f"(核心失败 {len(report['critical_failed'])}/{report['critical_total']}，"
                  f"可选降级 {len(report['optional_degraded'])}/{report['optional_total']})\n")
            for group_title, is_crit in (("【核心端点 CRITICAL】", True), ("【可选端点 OPTIONAL】", False)):
                print(group_title)
                for item in report["endpoints"]:
                    if item["critical"] != is_crit:
                        continue
                    lat = f"{item['latency_ms']:.1f}ms" if item["latency_ms"] is not None else "-"
                    print(f"  [{item['status']:<17}] {item['name']:<22} {lat:>8}  {item['detail']}")
        return 1 if report["overall"] == "CRITICAL_FAIL" else 0

    paths = probe_paths()
    print(f"探测端点: {', '.join(name for name, _, _ in PROBE_ENDPOINTS)}（第一个为主端点，必须通）")
    print(f"候选端口: {list(LOCAL_PROXY_PORTS)}  (来源: {_PORTS_CONFIG_PATH.name}"
          f"{'' if _PORTS_CONFIG_PATH.exists() else '，文件不存在用默认值'})")
    if not paths:
        print("结果: 所有路径均不可用")
        return 1
    print("\n结果（按综合评分排序，最快在前）:")
    for p in paths:
        deg = f"  降级: {','.join(p['degraded'])}" if p["degraded"] else ""
        detail = "  ".join(f"{k}={'×' if v is None else f'{v:.0f}ms'}"
                           for k, v in p["endpoints"].items())
        print(f"  实测{p['latency_ms']:>7.1f}ms  评分{p['score']:>8.1f}  "
              f"{p['label']:<24} {detail}{deg}")
    if _last_switch_reason:
        print(f"\n切换判定: {_last_switch_reason}")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
