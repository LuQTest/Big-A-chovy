#!/usr/bin/env python3
"""fast_track.py — P2 只读快轨模块（10–15s 焦点行情采集，不改写任何正式状态机或资金基准）。

核心边界：
1. 快轨只解决「价格看得晚」，慢轨（90s）继续作为唯一提交者负责「候选是否取得正式资格」、
   市场宽度、板块共振与 5/15 分钟资金基准落盘。
2. 快轨数据只存内存，不写 flow_snapshot.json / intersection_state.json / watchlist_breakout_state.json。
3. 价格触及 VWAP 区间时展示「已触及 VWAP 区间 · 待规则确认」并与最近一次正式状态并列展示
   （分别标注行情时间）；价格离开区间、证据过期、午休或出现硬否决（超大单转负/公告 avoid/unknown）时
   立即撤下触达提示。
4. 所有东财请求统一走 eastmoney_registry.GLOBAL_EM_BUDGET 与 429 Retry-After 冷却。
"""

from __future__ import annotations

from collections import deque
from datetime import datetime
from functools import partial, lru_cache
import json
import math
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import a_share_daily_screen as scr
import eastmoney_registry as reg
from fund_flow_windows import _session_key, calculate_windows
from fund_market_replay import build_replay, quote

TZ = ZoneInfo("Asia/Shanghai")

FAST_TRACK_DEFAULT_INTERVAL = 12.0   # 10-15s 采集目标
FAST_TRACK_MAX_CODES = 60            # 单次 ulist.np 请求上限
FUNDS_FOCUS_LIMIT = 8
FUNDS_WATCHLIST_LIMIT = 15
FAST_TRACK_STALE_SECONDS = 90.0      # 单股行情超过此年龄视为过期，撤下触达提示
FOCUS_FUNDS_MAX_AGE = 30            # 短窗和相邻两次采样的时效上限
FAST_TRACK_VWAP_BAND_PCT = 0.15      # VWAP ±0.15% 触达提示区间（规则买点为 ±0.1%，略宽 0.05% 提前提醒）
FAST_TRACK_ULIST_FIELDS = "f12,f13,f14,f2,f3,f5,f6,f15,f16,f18,f124,f62,f184,f66,f69"


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    if str(value).strip() in ("", "-", "--"):
        return None
    try:
        parsed = float(str(value).strip())
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def _is_lunch_break(now: datetime) -> bool:
    hm = now.hour * 60 + now.minute
    return (11 * 60 + 30) <= hm < (13 * 60)


def collect_focus_codes(
    formal_result: Optional[Dict[str, Any]],
    *,
    holdings: Optional[Sequence[Dict[str, Any]]] = None,
    manual_focus: Optional[Iterable[str]] = None,
    max_codes: int = FAST_TRACK_MAX_CODES,
) -> List[str]:
    """收集快轨盯盘标的：持仓 + 交集活跃股 + 观察池触发股 + 手动焦点股 + 资金优选 Top10。"""
    ordered: List[str] = []
    seen: set[str] = set()

    def _add(code: Any) -> None:
        c = str(code or "").strip()
        if c and len(c) == 6 and c.isdigit() and c not in seen and len(ordered) < max_codes:
            seen.add(c)
            ordered.append(c)

    for h in holdings or []:
        if isinstance(h, dict):
            _add(h.get("code"))
    for c in manual_focus or []:
        _add(c)

    if isinstance(formal_result, dict):
        active_phases = {
            "INTERSECTION_LATCHED", "WAIT_RETEST", "RETEST_READY", "ENTRY_ELIGIBLE", "PRE_INTERSECTION"
        }
        for row in formal_result.get("intersection_states") or []:
            if isinstance(row, dict) and str(row.get("phase_code") or "") in active_phases:
                _add(row.get("code"))
        for row in formal_result.get("watchlist") or []:
            if isinstance(row, dict):
                _add(row.get("code"))
        for row in (formal_result.get("capital_rank") or [])[:10]:
            if isinstance(row, dict):
                _add(row.get("code"))

    return ordered


@lru_cache(maxsize=1)
def _rank_recent_funds(path, revision):
    # Read only a few complete lines at the tail, even late in the session.
    with path.open("rb") as src:
        src.seek(max(0, revision[0] - 8 * 1024 * 1024))
        if src.tell():
            src.readline()
        lines = src.read().split(b"\n")[:-1]
    frames = [json.loads(line) for line in lines[-5:]]
    if not frames or not frames[-1]["complete"]:
        return None, (), {}
    accepted = build_replay(frames, frame_limit=len(frames))["frames"]
    latest = accepted[-1]
    if latest["state"] != "complete":
        return None, (), {}
    data = latest["data"]
    baselines = {}
    for frame, snapshot in reversed(list(zip(frames, accepted))):
        if frame["boards"] != frames[-1]["boards"]:
            break
        if snapshot["state"] != "complete":
            continue
        for row in snapshot["data"]["rows"]:
            if 0 <= frame["received_at"] - row["at"] <= 90:
                baselines.setdefault(row["key"], []).append((row["at"], row["main"]))
    ranked = []
    for row in data["rows"]:
        window = row["windows"][180]
        if window and window["net"] > 0:
            ranked.append((-window["net"], row["code"]))
    return data["asOf"], tuple(dict.fromkeys(code for _, code in sorted(ranked))), baselines


def dynamic_focus_data(now):
    from fund_dashboard import capture_directory

    moment = (now or datetime.now(TZ)).astimezone(TZ)
    path = capture_directory() / f"{moment:%Y%m%d}.jsonl"
    try:
        stat = path.stat()
        at, codes, baselines = _rank_recent_funds(path, (stat.st_size, stat.st_mtime_ns))
    except (OSError, ValueError, KeyError, TypeError):
        return [], {}
    if not at or not 0 <= moment.timestamp() - at <= 180 or _session_key(at) != _session_key(moment.timestamp()):
        return [], {}
    return list(codes[:FUNDS_FOCUS_LIMIT]), baselines


def fill_slow_windows(row, baselines):
    """Only enrich display windows. Fast history and formal signals stay untouched."""
    missing = tuple(t for t in (180, 300) if row["windows"].get(t) is None)
    if not missing or row["main"] is None:
        return
    at = row["at"]
    samples = [(ts, net) for ts, net in reversed(baselines.get(row["key"], ())) if ts < at]
    samples.append((at, row["main"]))
    windows = calculate_windows(samples, as_of=at, max_age_seconds=0,
                                tolerance_seconds=45, targets=missing)
    for seconds, value in windows.items():
        if value is not None:
            row["windows"][seconds] = {**value, "baseline_source": "slow"}


def fetch_fast_quotes(
    codes: Sequence[str],
    *,
    deadline: Optional[float] = None,
    fetch_json_fn: Optional[Callable[..., Any]] = None,
    primary_only: bool = False,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """使用单次 ulist.np 请求拉取焦点股最新行情与主力/超大单，受全局预算与 429 冷却约束。"""
    clean_codes = [str(c).strip() for c in codes if str(c).strip()]
    if not clean_codes:
        return [], None
    if reg.GLOBAL_EM_BUDGET.cooldown_remaining() > 0:
        return [], f"东财 429 冷却中（剩余 {reg.GLOBAL_EM_BUDGET.cooldown_remaining():.1f}s）"

    secids = ",".join(scr.secid_for(c) for c in clean_codes[:FAST_TRACK_MAX_CODES])
    params = reg.endpoint_params(
        "ulist",
        extra={
            "secids": secids,
            "fields": FAST_TRACK_ULIST_FIELDS,
            "ut": reg.default_ut(),
        },
    )
    urls = reg.endpoint_urls("ulist")
    if primary_only:
        urls = urls[:1]
    fetcher = fetch_json_fn or scr.fetch_json
    last_err: Optional[str] = None
    for url in urls:
        if deadline is not None and time.monotonic() >= deadline:
            return [], "快轨请求超出截止时间"
        req_timeout = 4.0
        if deadline is not None:
            req_timeout = min(4.0, max(0.1, deadline - time.monotonic()))
        try:
            with scr._BudgetCategoryScope("fast_track"):
                payload = fetcher(url, params, timeout=req_timeout, deadline=deadline)
            data = payload.get("data") if isinstance(payload, dict) else None
            diff = data.get("diff") if isinstance(data, dict) else None
            if isinstance(diff, list):
                valid_rows = [
                    row for row in diff
                    if reg.validate_security_identity(row) is not None
                ]
                return valid_rows, None
            last_err = "ulist 响应缺少 diff 数组"
        except (reg.EastmoneyRateLimited, reg.EastmoneyBudgetExceeded) as exc:
            return [], str(exc)
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:120]}"
            continue
    return [], last_err or "快轨行情不可用"


def _formal_risk_by_code(formal_result: Dict[str, Any]) -> Dict[str, str]:
    risks = {
        str(code): str(status)
        for code, status in (formal_result.get("announcement_risk_map") or {}).items()
    }
    for section in ("intersection_states", "strict_ultra", "strict_trend", "capital_rank", "watchlist"):
        for row in formal_result.get(section) or []:
            if isinstance(row, dict) and row.get("code") and row.get("risk_status"):
                risks.setdefault(str(row["code"]), str(row["risk_status"]))
    return risks


def evaluate_fast_track_snapshot(
    quotes: Sequence[Dict[str, Any]],
    formal_result: Optional[Dict[str, Any]],
    *,
    prev_source_ts: Optional[Dict[str, float]] = None,
    now: Optional[datetime] = None,
    stale_seconds: float = FAST_TRACK_STALE_SECONDS,
    vwap_band_pct: float = FAST_TRACK_VWAP_BAND_PCT,
) -> Tuple[Dict[str, Any], Dict[str, float]]:
    """纯函数、只读评估快轨快照：产出触达提示、撤下原因、来源行情时间与延迟统计。

    绝不修改 formal_result 或任何状态机字段。
    """
    now_dt = now or datetime.now(TZ)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=TZ)
    now_ts = now_dt.timestamp()
    lunch = _is_lunch_break(now_dt)

    # 索引最近一次慢轨正式结果（只读）
    formal_meta = (formal_result or {}).get("meta") or {}
    formal_ts_text = str(formal_meta.get("timestamp") or "")
    formal_inter: Dict[str, Dict[str, Any]] = {
        str(r.get("code")): r
        for r in ((formal_result or {}).get("intersection_states") or [])
        if isinstance(r, dict) and r.get("code")
    }
    formal_risk = _formal_risk_by_code(formal_result or {})

    next_source_ts: Dict[str, float] = dict(prev_source_ts or {})
    items: List[Dict[str, Any]] = []
    active_alerts: List[Dict[str, Any]] = []
    ages: List[float] = []

    for row in quotes:
        ident = reg.validate_security_identity(row)
        if ident is None:
            continue
        code = ident[1]
        name = str(row.get("f14") or (formal_inter.get(code) or {}).get("name") or code)
        price = _num(row.get("f2"))
        change = _num(row.get("f3"))
        volume_hands = _num(row.get("f5"))
        amount = _num(row.get("f6"))
        main_net = _num(row.get("f62"))
        main_pct = _num(row.get("f184"))
        super_net = _num(row.get("f66"))
        raw_ts = _num(row.get("f124"))

        # 计算实时 VWAP
        vwap: Optional[float] = None
        if amount is not None and volume_hands is not None and volume_hands > 0:
            vwap = round(amount / (volume_hands * 100.0), 4)
        vwap_dist_pct: Optional[float] = None
        if price is not None and vwap is not None and vwap > 0:
            vwap_dist_pct = round((price - vwap) / vwap * 100.0, 3)

        # 来源行情时间与重复/倒退检测
        prev_ts = next_source_ts.get(code)
        time_regressed = False
        unchanged = False
        source_quote_at = ""
        source_age_seconds: Optional[float] = None
        time_in_future = raw_ts is not None and raw_ts > now_ts
        if raw_ts is not None and 0 < raw_ts <= now_ts:
            source_quote_at = datetime.fromtimestamp(raw_ts, TZ).strftime("%Y-%m-%d %H:%M:%S")
            source_age_seconds = now_ts - raw_ts
            if prev_ts is not None:
                if raw_ts < prev_ts:
                    time_regressed = True
                elif raw_ts == prev_ts:
                    unchanged = True
                else:
                    next_source_ts[code] = raw_ts
            else:
                next_source_ts[code] = raw_ts
            if not time_regressed:
                ages.append(source_age_seconds)

        f_row = formal_inter.get(code) or {}
        formal_phase = str(f_row.get("phase_code") or "")
        formal_phase_label = str(f_row.get("intersection_phase") or (formal_phase or "观察/盯盘"))
        risk_status = formal_risk.get(code) or str(f_row.get("risk_status") or "unknown")

        # 触达与撤下判定（只读提示，不授予正式资格）
        in_vwap_band = vwap_dist_pct is not None and abs(vwap_dist_pct) <= vwap_band_pct
        hard_veto_reasons: List[str] = []
        if scr.risk_blocks_formal_qualification(risk_status):
            hard_veto_reasons.append(f"公告风险({risk_status})")
        if super_net is not None and super_net < 0:
            hard_veto_reasons.append("超大单为负(一票否决)")

        cleared_reason = ""
        vwap_touch_active = False
        vwap_touch_label = ""
        advisory_note = ""

        if lunch:
            cleared_reason = "午休时段暂停实时触达提示"
        elif time_in_future:
            cleared_reason = "来源行情时间晚于当前时间"
        elif time_regressed:
            cleared_reason = "行情时间倒退，忽略旧快照"
        elif source_age_seconds is None or source_age_seconds > stale_seconds:
            cleared_reason = f"行情证据过期({source_age_seconds}s>{stale_seconds:.0f}s)"
        elif hard_veto_reasons:
            cleared_reason = "硬否决触发，撤下触达提示：" + "；".join(hard_veto_reasons)
        elif not in_vwap_band:
            cleared_reason = "价格不在VWAP区间"
        else:
            vwap_touch_active = True
            vwap_touch_label = "已触及 VWAP 区间 · 待规则确认"
            advisory_note = "价格已到 VWAP 区间，资金/共振与正式资格仍待慢轨规则确认（只读提示）"

        item = {
            "code": code,
            "name": name,
            "price": price,
            "change": change,
            "vwap": round(vwap, 3) if vwap is not None else None,
            "vwap_dist_pct": vwap_dist_pct,
            "main_net": main_net,
            "main_pct": main_pct,
            "super_net": super_net,
            "source_quote_at": source_quote_at,
            "source_quote_ts": raw_ts if source_age_seconds is not None else None,
            "source_age_seconds": round(source_age_seconds, 1) if source_age_seconds is not None else None,
            "unchanged": unchanged,
            "time_regressed": time_regressed,
            "formal_phase_code": formal_phase,
            "formal_phase_label": formal_phase_label,
            "formal_timestamp": formal_ts_text,
            "formal_new_open_eligible": bool(f_row.get("new_open_eligible", False)),
            "risk_status": risk_status,
            "vwap_touch_active": vwap_touch_active,
            "vwap_touch_label": vwap_touch_label,
            "advisory_note": advisory_note,
            "cleared_reason": cleared_reason,
        }
        items.append(item)
        if vwap_touch_active:
            active_alerts.append(item)

    snapshot = {
        "mode": "read_only_fast_track",
        "fetched_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "fetched_ts": round(now_ts, 3),
        "formal_timestamp": formal_ts_text,
        "session_state": "lunch_break" if lunch else "active",
        "tracked_count": len(items),
        "active_alert_count": len(active_alerts),
        "max_source_age_seconds": round(max(ages), 1) if ages else None,
        "median_source_age_seconds": round(sorted(ages)[len(ages) // 2], 1) if ages else None,
        "items": items,
        "items_by_code": {it["code"]: it for it in items},
        "active_alerts": active_alerts,
    }
    return snapshot, next_source_ts


def describe_fund_position(row: Dict[str, Any]) -> Dict[str, Any]:
    """Describe the latest price and flow segment without judging trade eligibility."""
    price, vwap = row["price"], row["vwap"]
    position = ""
    if price is not None and vwap is not None and vwap > 0:
        distance = round((price / vwap - 1) * 100, 8)
        if abs(distance) <= FAST_TRACK_VWAP_BAND_PCT:
            position = "均价附近"
        else:
            position = "高于均价" if distance > 0 else "低于均价"
    history = row["history"]
    if len(history) < 2:
        return {"position": position}
    previous, latest = history[-2:]
    span, net = latest["span"], latest["net"]
    if span is None or not 0 < span <= FOCUS_FUNDS_MAX_AGE or net is None:
        return {"position": position}
    retreat = price is not None and previous["price"] is not None and price < previous["price"]
    flow = "净流入" if net > 0 else "净流出" if net < 0 else "资金持平"
    return {
        "position": position, "flow": flow, "span": span,
        "retreat": retreat, "net": net,
    }


class FastTrackRunner:
    """只读快轨后台采集器（内存态，不写任何持久化运行状态）。"""

    def __init__(
        self,
        *,
        get_formal_result: Callable[[], Optional[Dict[str, Any]]],
        get_holdings: Callable[[], List[Dict[str, Any]]],
        get_manual_focus: Callable[[], Iterable[str]],
        is_enabled: Callable[[], bool],
        is_trading_hours_fn: Callable[[], bool],
        interval_seconds: float = FAST_TRACK_DEFAULT_INTERVAL,
        get_fund_watchlist: Optional[Callable[[], Iterable[str]]] = None,
    ):
        self._get_formal_result = get_formal_result
        self._get_holdings = get_holdings
        self._get_manual_focus = get_manual_focus
        self._is_enabled = is_enabled
        self._is_trading_hours = is_trading_hours_fn
        self._get_fund_watchlist = get_fund_watchlist
        self.pilot = False
        self.pilot_trial_until = 0.0
        self._pilot_paused = False
        self.interval_seconds = max(10.0, min(15.0, float(interval_seconds)))
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._prev_source_ts: Dict[str, float] = {}
        self._fund_frames = deque(maxlen=64)
        self._fund_replay: Optional[Dict[str, Any]] = None
        self._fund_requested: List[str] = []
        self._fund_focus: List[str] = []
        self.latest_snapshot: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None

    def _sampling_profile(self) -> tuple[float, int]:
        if self._get_fund_watchlist is not None:
            return 15.0, FUNDS_FOCUS_LIMIT
        if self.pilot and time.monotonic() < self.pilot_trial_until:
            return 15.0, 8
        return self.interval_seconds, 6 if self.pilot else FAST_TRACK_MAX_CODES

    def run_once(self, *, fetch_json_fn: Optional[Callable[..., Any]] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
        formal = self._get_formal_result()
        interval, max_codes = self._sampling_profile()
        if self._get_fund_watchlist is not None:
            focus_codes, baselines = dynamic_focus_data(now)
            watchlist = list(dict.fromkeys(self._get_fund_watchlist()))[:FUNDS_WATCHLIST_LIMIT]
            codes = list(dict.fromkeys([*focus_codes, *watchlist]))
        else:
            codes = collect_focus_codes(
                formal, holdings=self._get_holdings(), manual_focus=self._get_manual_focus(),
                max_codes=max_codes,
            )
            focus_codes = codes
        deadline = time.monotonic() + 5.0
        fetcher = fetch_json_fn
        if self.pilot and fetcher is None:
            fetcher = partial(scr.fetch_json, direct_only=True)
        quotes, err = fetch_fast_quotes(codes, deadline=deadline, fetch_json_fn=fetcher, primary_only=self.pilot)
        if self.pilot and err:
            errors = reg.GLOBAL_EM_BUDGET.snapshot().get("errors_by_category", {}).get("fast_track", {})
            if errors.get("http_403") or reg.GLOBAL_EM_BUDGET.cooldown_remaining() > 0:
                self._pilot_paused = True
        with self._lock:
            prev_ts = dict(self._prev_source_ts)
        snap, next_ts = evaluate_fast_track_snapshot(quotes, formal, prev_source_ts=prev_ts, now=now)
        snap["error"] = err
        snap["enabled"] = bool(self._is_enabled())
        snap["interval_seconds"] = interval
        captured = [item for row in quotes
                    if (item := quote(row)) is not None and item["code"] in codes
                    and item["at"] is not None and 0 <= snap["fetched_ts"] - item["at"] <= FOCUS_FUNDS_MAX_AGE]
        frame = {"received_at": snap["fetched_ts"], "complete": bool(captured) and not err,
                 "total": len(codes), "boards": [], "quotes": captured}
        with self._lock:
            self._fund_requested = codes
            self._fund_focus = focus_codes
            self._fund_frames.append(frame)
            self._fund_replay = build_replay(
                self._fund_frames, sample=True, frame_limit=1,
                per_stock_updates=self._get_fund_watchlist is not None,
            )
            latest = self._fund_replay["frames"][0]
            if latest["state"] == "complete":
                for row in latest["data"]["rows"]:
                    row["observation"] = describe_fund_position(row)
                    if self._get_fund_watchlist is not None:
                        fill_slow_windows(row, baselines)
            self._prev_source_ts = next_ts
            self.latest_snapshot = snap
            self.last_error = err
        return snap

    def fund_snapshot(self, *, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Serve the in-memory funds view without touching the provider or formal state."""
        at = (now or datetime.now(TZ)).timestamp()
        with self._lock:
            frame = self._fund_replay["frames"][0] if self._fund_replay else None
            error = self.last_error
            requested, focus = self._fund_requested, self._fund_focus
        if not self._is_enabled():
            state = "disabled"
        elif _session_key(at) is None:
            state = "closed"
        elif error or self._pilot_paused:
            state = "unavailable"
        elif (frame and frame["state"] == "complete" and frame["data"]
                and 0 <= at - frame["data"]["asOf"] <= FOCUS_FUNDS_MAX_AGE):
            state = "complete"
        else:
            state = "waiting"
        return {"interval_seconds": self._sampling_profile()[0], "requested_codes": requested,
                "watchlist_limit": FUNDS_WATCHLIST_LIMIT,
                "focus_codes": focus, "replay": {"sample": False, "frames": [
            frame if state == "complete" else {"state": state, "data": None},
        ]}}

    def snapshot(self, *, now: Optional[datetime] = None) -> Dict[str, Any]:
        with self._lock:
            latest = self.latest_snapshot
            error = self.last_error
        enabled = bool(self._is_enabled())
        if latest is not None:
            moment = now or datetime.now(TZ)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=TZ)
            moment = moment.astimezone(TZ)
            now_ts = moment.timestamp()
            lunch = _is_lunch_break(moment)
            risks = _formal_risk_by_code(self._get_formal_result() or {})
            items = []
            for item in latest["items"]:
                source_ts = item["source_quote_ts"]
                reason = ""
                if not enabled or error:
                    reason = "快轨未启用或本次获取失败"
                elif lunch:
                    reason = "午休时段暂停实时触达提示"
                elif source_ts is None or not 0 <= now_ts - source_ts <= FAST_TRACK_STALE_SECONDS:
                    reason = "行情证据过期或时间无效"
                elif scr.risk_blocks_formal_qualification(risks.get(item["code"], "unknown")):
                    reason = "公告风险待核验或已触发否决"
                if reason and item["vwap_touch_active"]:
                    item = {**item, "vwap_touch_active": False, "vwap_touch_label": "",
                            "advisory_note": "", "cleared_reason": reason}
                items.append(item)
            alerts = [item for item in items if item["vwap_touch_active"]]
            return {
                **latest, "enabled": enabled, "error": error,
                "session_state": "lunch_break" if lunch else latest["session_state"],
                "items": items, "items_by_code": {item["code"]: item for item in items},
                "active_alerts": alerts, "active_alert_count": len(alerts),
            }
        return {
            "mode": "read_only_fast_track",
            "enabled": enabled,
            "interval_seconds": self.interval_seconds,
            "fetched_at": None,
            "formal_timestamp": None,
            "tracked_count": 0,
            "active_alert_count": 0,
            "items": [],
            "items_by_code": {},
            "active_alerts": [],
            "error": error,
        }

    def start(self) -> None:
        thread = threading.Thread(target=self._loop, name="a-share-fast-track", daemon=True)
        thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if self._is_enabled() and not self._pilot_paused and not _is_lunch_break(datetime.now(TZ)) and self._is_trading_hours():
                try:
                    self.run_once()
                except Exception as exc:
                    with self._lock:
                        self.last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
                self._stop_event.wait(self._sampling_profile()[0])
            else:
                with self._lock:
                    self._fund_frames.clear()
                    self._fund_replay = None
                    self._fund_requested = []
                    self._fund_focus = []
                self._stop_event.wait(5.0)
