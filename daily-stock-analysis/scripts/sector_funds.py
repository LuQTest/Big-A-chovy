"""Display-only industry snapshots. Never derive board totals from constituent sums."""
from collections import defaultdict
from fund_flow_windows import _session_key, calculate_windows
from fund_market_replay import number


def normalize(boards, status):
    if not status.get("funds_complete") or not boards or len(boards) != status["provider_total"]:
        return []
    return [{"code": b["code"], "name": b["name"],
             **{k: number(b.get(k)) for k in ("change", "main", "large", "at")}}
            for b in boards]


def compact(frame):
    return (frame["received_at"], tuple(frame["boards"]), frame.get("sectors", []),
            {r["key"]: (r["at"], r["main"]) for r in frame["quotes"]})


def enrich(data, history):
    if not data or not history:
        return
    received, boards, current, _ = history[-1]
    session = _session_key(received)
    if not session or not current or not 0 <= received - data["asOf"] <= 90:
        return
    series = defaultdict(list)
    anchors = []
    for stamp, scope, rows, quotes in history:
        if _session_key(stamp) != session or scope != boards:
            series.clear()
            anchors.clear()
            continue
        if any(abs(received - stamp - target) <= 135 for target in (1800, 3600)):
            anchors.append(quotes)
        for row in rows:
            at = row["at"]
            if at is None or not 0 <= stamp - at <= 90 or _session_key(at) != session:
                continue
            points = series[row["code"]]
            if not points or at > points[-1]["at"]:
                points.append(row)
    data["sectors"] = []
    for row in current:
        points = series[row["code"]]
        if not points or points[-1] is not row:
            continue
        windows = calculate_windows(((p["at"], p["main"]) for p in points),
                                    as_of=received, max_age_seconds=90,
                                    tolerance_seconds=45, targets=(180, 300, 1800, 3600))
        data["sectors"].append({**row, "windows": windows,
                                "points": [[p["at"], p["main"]] for p in points[-6:]]})
    for stock in data["rows"]:
        key = stock["key"]
        samples = [q[key] for q in anchors if key in q]
        samples.append((stock["at"], stock["main"]))
        stock["windows"].update(calculate_windows(samples, as_of=received,
                                max_age_seconds=90, tolerance_seconds=45, targets=(1800, 3600)))
