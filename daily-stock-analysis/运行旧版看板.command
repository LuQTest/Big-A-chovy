#!/bin/bash
# Real-time A-share screening dashboard launcher
# Double-click this file to start the dashboard server

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_PYTHON="$SCRIPT_DIR/../.venv/bin/python3"
if [ -x "$PROJECT_PYTHON" ]; then
    PYTHON="$PROJECT_PYTHON"
else
    PYTHON="$(command -v python3 || true)"
fi

if [ -z "$PYTHON" ]; then
    echo "未找到 python3，请先安装 Python 3。"
    exit 1
fi

# The dashboard startup can stop processes using this port. Leave an existing
# service alone so that launching the shortcut does not interrupt it.
if command -v lsof >/dev/null 2>&1 && lsof -nP -iTCP:8765 -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "8765 端口已有服务运行，本次未重启。"
    echo "如需使用快捷启动的快轨参数，请先停止原服务后再启动。"
    exit 0
fi

# 默认 auto 模式启动时会实测直连、proxy_ports.json 中的候选代理端口、
# 环境代理和 macOS 系统代理，按实际可用延迟择优；换代理软件只改配置文件。
echo "网络路径：启动时实测直连、候选代理、环境代理和系统代理后择优"
echo "代理端口配置：$SCRIPT_DIR/scripts/proxy_ports.json"

echo "========================================="
echo "  A股实时筛选看板"
echo "  端口: 8765"
echo "  浏览器将自动打开 http://localhost:8765"
echo "  资金快轨约 15 秒，慢轨约 90 秒"
echo "  按 Ctrl+C 停止"
echo "========================================="
echo ""

exec "$PYTHON" "$SCRIPT_DIR/scripts/realtime_dashboard.py" --record-funds --pilot-fast-track
