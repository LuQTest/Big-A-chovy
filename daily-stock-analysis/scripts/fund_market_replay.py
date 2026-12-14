"""Record already-fetched Eastmoney quotes and build a local funds replay."""

import argparse
import json
import math
from collections import deque
from datetime import datetime
from pathlib import Path

from eastmoney_registry import validate_security_identity
from fund_flow_windows import BEIJING, _session_key, calculate_windows

DEFAULT_CAPTURE_DIR = Path(__file__).resolve().parents[2] / "资金回放"
CAPTURE_DIR_ENV = "A_SHARE_FUNDS_CAPTURE_DIR"


def number(value):
    try:
        result = float(value) if not isinstance(value, bool) else math.nan
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def quote(row):
    identity = validate_security_identity(row)
    if identity is None:
        return None
    volume, amount = number(row.get("f5")), number(row.get("f6"))
    price = number(row.get("f2"))
    return {
        "key": ".".join(identity), "code": identity[1],
        "name": str(row.get("f14") or identity[1]),
        "sector": str(row.get("f100") or ""),
        "at": number(row.get("f124")), "main": number(row.get("f62")),
        "change": number(row.get("f3")),
        "price": price if price and price > 0 else None,
        "vwap": amount / (volume * 100) if amount and volume and amount > 0 and volume > 0 else None,
    }


def append_capture(directory, market, status, total, boards, board_of, received_at, *, sectors=None):
    complete = (
        status.get("source") == "eastmoney_push2" and status.get("complete") is True
        and total == len(market) and total > 0
    )
    quotes = []
    if complete:
        quotes = [
            normalized for row in market if board_of(row.get("f12")) in boards
            if (normalized := quote(row)) is not None
        ]
    at = datetime.fromtimestamp(received_at, BEIJING)
    directory = Path(directory).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    frame = {
        "received_at": received_at, "complete": complete, "total": total,
        "boards": list(boards), "quotes": quotes,
    }
    if complete and sectors:
        frame["sectors"] = sectors
    with (directory / f"{at:%Y%m%d}.jsonl").open("a", encoding="utf-8") as out:
        out.write(json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")


def sample_frames(events):
    """Read the six-symbol M0 logs for offline validation, separately labeled."""
    for event in events:
        if "received" not in event:
            continue
        rows = event.get("rows") or {}
        yield {
            "received_at": event["received"], "complete": len(rows) == 6, "total": 6,
            "boards": [],
            "quotes": [
                quote({**row, "f13": key.split(".")[0], "f12": key.split(".")[1]})
                for key, row in rows.items()
            ],
        }


def build_replay(frames, *, sample=False, frame_limit=12, per_stock_updates=False):
    output = deque(maxlen=frame_limit)
    history = {}
    stream = None
    previous = None
    max_age = 30 if sample else 90
    for frame in frames:
        received = frame["received_at"]
        context = (_session_key(received), tuple(frame["boards"]))
        if context != stream:
            history.clear()
            previous = None
            stream = context
        quotes = frame["quotes"]
        if not frame["complete"] or not quotes:
            output.append({"receivedAt": received, "data": previous, "state": "incomplete"})
            continue
        times = [row["at"] for row in quotes if row and row["at"] is not None
                 and row["at"] <= received and _session_key(row["at"]) == context[0]]
        as_of = max(times, default=0)
        if (not context[0] or not as_of or received - as_of > max_age
                or (not per_stock_updates and previous and as_of <= previous["asOf"])):
            output.append({"receivedAt": received, "data": previous, "state": "unchanged"})
            continue
        if per_stock_updates and previous:
            as_of = max(as_of, previous["asOf"])
        data = {"asOf": as_of, "coverage": len(quotes), "total": frame["total"], "rows": []}
        for row in quotes:
            if row is None:
                continue
            points = history.setdefault(row["key"], [])
            points[:] = [point for point in points if point["at"] >= as_of - 600]
            at = row["at"]
            if at is None or at > received or _session_key(at) != context[0]:
                continue
            before = points[-1] if points else None
            if before and at <= before["at"]:
                if not per_stock_updates or at != before["at"]:
                    continue
                # Reuse the accepted value. A duplicate timestamp cannot revise the segment.
                row = before
            else:
                span = at - before["at"] if before else None
                net = row["main"] - before["main"] if before and None not in (row["main"], before["main"]) else None
                points.append({**row, "span": span, "net": net})
            windows = calculate_windows(
                ((point["at"], point["main"]) for point in points), as_of=as_of,
                max_age_seconds=max_age, tolerance_seconds=9 if sample else 45,
            )
            if not sample:
                windows[30] = windows[60] = None
            data["rows"].append({
                **row, "windows": windows, "history": [
                    {key: point[key] for key in ("at", "price", "vwap", "net", "span")} for point in points
                ],
            })
        previous = data
        output.append({"receivedAt": received, "data": data, "state": "complete"})
    return {"format": "a-share-fund-replay-v1", "sample": sample, "frames": list(output)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="JSONL capture file")
    parser.add_argument("output", nargs="?", type=Path,
                        help="local replay JSON, defaults to 资金回放/<capture>-replay.json")
    parser.add_argument("--sample", action="store_true", help="label and replay an M0 six-symbol log")
    args = parser.parse_args()
    with args.capture.open(encoding="utf-8") as capture:
        frames = [json.loads(line) for line in capture if line.strip()]
    replay = build_replay(sample_frames(frames) if args.sample else frames, sample=args.sample)
    output = args.output
    if output is None:
        DEFAULT_CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
        output = DEFAULT_CAPTURE_DIR / f"{args.capture.stem}-replay.json"
    with output.open("x", encoding="utf-8") as out:
        json.dump(replay, out, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    print(output)


if __name__ == "__main__":
    main()
