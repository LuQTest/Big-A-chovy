"""Serve the funds dashboard from existing local slow-track recordings."""

import argparse
import json
import os
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

from sector_funds import compact, enrich
from fund_flow_windows import _session_key
from fund_market_replay import CAPTURE_DIR_ENV, DEFAULT_CAPTURE_DIR, build_replay

STATIC_DIR = Path(__file__).with_name("funds_static")
STATIC = {
    "/": ("index.html", "text/html"),
    "/index.html": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/sectors.js": ("sectors.js", "text/javascript"),
    "/app.js": ("app.js", "text/javascript"),
    "/vendor/echarts-6.1.0.min.js": ("vendor/echarts-6.1.0.min.js", "text/javascript"),
}


def recent_frames(path, history=None):
    recent = deque(maxlen=12)
    last_complete = []
    with path.open(encoding="utf-8") as capture:
        for line in capture:
            if not line.endswith("\n"):
                break  # The slow track is still writing this round.
            frame = json.loads(line)
            if _session_key(frame["received_at"]) is None:
                continue
            recent.append(frame)
            if frame["complete"] and frame["quotes"]:
                last_complete = list(recent)
                if history is not None and frame.get("sectors"):
                    history.append(compact(frame))
    if recent and (not last_complete or last_complete[-1] is not recent[-1]):
        last_complete.append(recent[-1])
    return last_complete


def make_routes(directory=None):
    revision = None
    payload = b""
    cache_lock = Lock()

    def send_body(handler, status, body=b"", content_type="application/json"):
        handler.send_response(status)
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Type", content_type + "; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if body:
            handler.wfile.write(body)

    def serve(handler, path, get_focus=None):
        nonlocal revision, payload
        port = handler.server.server_port
        if handler.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            handler.send_error(403)
            return
        if path == "":
            handler.send_response(302)
            handler.send_header("Location", "/funds/")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        if path in STATIC:
            filename, content_type = STATIC[path]
            send_body(handler, 200, (STATIC_DIR / filename).read_bytes(), content_type)
            return
        if path == "/api/focus" and get_focus is not None:
            body = json.dumps(get_focus(), ensure_ascii=False, separators=(",", ":")).encode()
            send_body(handler, 200, body)
            return
        if path != "/api/funds":
            handler.send_error(404)
            return
        try:
            with cache_lock:
                folder = directory if directory is not None else capture_directory()
                latest = max(folder.glob("[0-9]" * 8 + ".jsonl"), default=None)
                current = f"{latest.name}:{latest.stat().st_mtime_ns}" if latest else "empty"
                if revision != (folder, current):
                    history = deque(maxlen=45)
                    frames = recent_frames(latest, history) if latest else []
                    replay = build_replay(frames, frame_limit=1)
                    if frames and frames[-1].get("sectors") and replay["frames"][-1]["state"] == "complete":
                        enrich(replay["frames"][-1]["data"], history)
                    payload = json.dumps({"revision": current, "replay": replay},
                                         ensure_ascii=False, separators=(",", ":")).encode()
                    revision = (folder, current)
                cached = payload
        except (OSError, ValueError):
            send_body(handler, 503, b'{"error":"capture unavailable"}')
            return
        if handler.headers.get("If-None-Match") == f'"{current}"':
            send_body(handler, 304)
        else:
            send_body(handler, 200, cached)

    return serve


def capture_directory():
    return Path(os.environ.get(CAPTURE_DIR_ENV, "").strip() or DEFAULT_CAPTURE_DIR).expanduser()


serve_funds = make_routes()


def make_handler(directory):
    routes = make_routes(directory)

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self):
            routes(self, self.path)

        def log_message(self, format, *args):
            pass

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture-dir", type=Path, default=capture_directory())
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.capture_dir.expanduser())) as server:
        print(f"Funds dashboard: http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
