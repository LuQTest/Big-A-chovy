#!/bin/bash
# Local personal research UI. Use --legacy for the original screening engine.
set -eu
umask 077
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="$HERE/../.venv/bin/python3"
if [[ ! -x "$PY" ]]; then PY="$(command -v python3)"; fi
for port in 8765 18769 8876; do
    if lsof -nP -iTCP:"$port" -sTCP:LISTEN -t >/dev/null 2>&1; then
        echo "端口 $port 已有服务，本次不重复启动。"
        if [[ "$port" == 8765 && "${1:-}" != --no-browser ]]; then open http://127.0.0.1:8765/; fi
        exit 0
    fi
done
unset A_SHARE_STATE_DIR A_SHARE_REPORT_DIR A_SHARE_SHADOW_DATA_DIR A_SHARE_FUNDS_CAPTURE_DIR RADAR_PREVIEW_ONLY ELTDX_DATA_DIR
cd "$HERE"
if ! "$PY" -c 'import eltdx' >/dev/null 2>&1; then
    echo "新版需要 eltdx 3.3.8。可用原入口运行旧版看板。"
    exit 1
fi
echo "本机资金工作台 · 仅供个人非商业学习研究 · http://127.0.0.1:8765/"
exec "$PY" "$HERE/scripts/funds_v2/desktop.py" "$@"
