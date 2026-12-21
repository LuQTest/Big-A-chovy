"""Local watchlist used only by the funds dashboard and fast-track sampling."""

import json
import re
from threading import Lock

import runtime_paths
from state_commit import atomic_write_text

_lock = Lock()
_code_pattern = re.compile(r"[0-9]{6}")


def codes():
    path = runtime_paths.state_file("fund_watchlist.json")
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(entries, list) or any(
        not isinstance(code, str) or not _code_pattern.fullmatch(code) for code in entries
    ):
        raise ValueError("资金自选文件格式无效。")
    return entries


def update(code, selected, limit):
    if not isinstance(code, str) or not _code_pattern.fullmatch(code):
        raise ValueError("请输入六位股票代码。")
    if type(selected) is not bool:
        raise ValueError("自选请求格式无效。")
    with _lock:
        entries = codes()
        if selected and code not in entries:
            if len(entries) >= limit:
                raise ValueError(f"自选最多保存 {limit} 只。")
            entries.append(code)
        elif not selected and code in entries:
            entries.remove(code)
        else:
            return entries
        atomic_write_text(runtime_paths.state_file("fund_watchlist.json"), json.dumps(entries))
        return entries


def clear():
    with _lock:
        if codes():
            atomic_write_text(runtime_paths.state_file("fund_watchlist.json"), "[]")
        return []
