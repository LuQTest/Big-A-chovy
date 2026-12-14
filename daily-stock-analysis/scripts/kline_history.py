"""Completed A-share daily bars and guarded reconstruction for preview validation."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from runtime_paths import state_file

BEIJING = ZoneInfo("Asia/Shanghai")
HISTORY_PATH = state_file("kline_history.sqlite3")
QFQ_SOURCES = {"tencent_qfq", "eastmoney_qfq"}
BAR_FIELDS = ("open", "high", "low", "close", "vol")


def valid_bar(bar):
    values = tuple(bar.get(field) for field in BAR_FIELDS)
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
        return False
    opening, high, low, close, volume = values
    return 0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0


def completed_bars(result, through):
    bars, source = result
    if source not in QFQ_SOURCES:
        return []
    completed = []
    last = ""
    for bar in bars:
        if not isinstance(bar, dict):
            return []
        try:
            day = date.fromisoformat(bar.get("date", "")).isoformat()
        except (ValueError, TypeError):
            return []
        if day > through:
            break
        if day <= last or not valid_bar(bar):
            return []
        completed.append(bar)
        last = day
    return completed[-90:] if len(completed) >= 65 else []


def read_history(path: Path = HISTORY_PATH):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return {code: json.loads(payload) for code, payload in db.execute("SELECT code, bars FROM history")}
    except (OSError, sqlite3.Error, ValueError):
        return {}


def save_history(updates, path: Path = HISTORY_PATH):
    if not updates:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS history (code TEXT PRIMARY KEY, day TEXT NOT NULL, bars TEXT NOT NULL)")
        db.executemany(
            """INSERT INTO history VALUES (?, ?, ?) ON CONFLICT(code) DO UPDATE
               SET day=excluded.day, bars=excluded.bars WHERE excluded.day >= history.day""",
            [(code, bars[-1]["date"], json.dumps(bars, separators=(",", ":"))) for code, bars in updates.items()],
        )


def previous_session(day, calendar):
    """Use the official calendar, including month boundaries and holidays."""
    current = day
    for _ in range(15):
        check = calendar.is_open(current)
        if check.status != "ok":
            return None
        if current == day and not check.data["is_open"]:
            return None
        if current < day and check.data["is_open"]:
            return current.isoformat()
        current -= timedelta(days=1)
    return None


def snapshot_bar(quote, now):
    try:
        quote_at = datetime.fromtimestamp(quote["timestamp"], BEIJING)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    if quote_at.date() != now.date() or not 0 <= (now - quote_at).total_seconds() <= 180:
        return None
    session_time = quote_at.hour * 60 + quote_at.minute
    if not (570 <= session_time <= 690 or 780 <= session_time <= 900):
        return None
    bar = {
        "date": quote_at.date().isoformat(), "open": quote.get("open"),
        "high": quote.get("high"), "low": quote.get("low"),
        "close": quote.get("price"), "vol": quote.get("volume"),
    }
    return bar if valid_bar(bar) and bar["vol"] > 0 else None


def combine_history(history, quote, now, prior_day):
    bar = snapshot_bar(quote, now)
    if bar is None or not prior_day or len(history) < 65:
        return None
    last = history[-1]
    if last["date"] != prior_day or not valid_bar(last):
        return None
    previous_close = quote.get("prev_close")
    # Require the same cent-level price basis. A corporate action or missing
    # previous session forces online validation for the stock.
    if type(previous_close) not in (int, float) or not math.isfinite(previous_close):
        return None
    if round(previous_close, 2) != round(last["close"], 2):
        return None
    return history[-89:] + [bar], "local_qfq_snapshot"


def comparable_bar(local, provider):
    """Only compare samples with the same market date and observed OHLCV."""
    if provider.get("date") != local["date"] or not valid_bar(provider):
        return False
    return all(round(local[field], 2) == round(provider[field], 2) for field in BAR_FIELDS)
