#!/bin/bash

# AI 漫剧平台 - 停止脚本

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "🛑 停止 AI 漫剧平台..."
echo ""

# 读取 PID（按脚本所在目录定位，避免受当前工作目录影响）
BACKEND_PID_FILE="${PROJECT_ROOT}/.backend.pid"
FRONTEND_PID_FILE="${PROJECT_ROOT}/.frontend.pid"

stop_tree() {
    local target_pid="$1"
    if command -v pkill >/dev/null 2>&1; then
        pkill -P "$target_pid" 2>/dev/null || true
    fi
    kill "$target_pid" 2>/dev/null || true
}

if [ -f "$BACKEND_PID_FILE" ]; then
    BACKEND_PID=$(cat "$BACKEND_PID_FILE")
    if [ -n "$BACKEND_PID" ] && kill -0 "$BACKEND_PID" 2>/dev/null; then
        CMDLINE=$(ps -p "$BACKEND_PID" -o args= 2>/dev/null || true)
        if echo "$CMDLINE" | grep -q "app.main:app"; then
            echo "   停止后端 (PID: $BACKEND_PID)"
            stop_tree "$BACKEND_PID"
        fi
    fi
    rm -f "$BACKEND_PID_FILE"
fi

if [ -f "$FRONTEND_PID_FILE" ]; then
    FRONTEND_PID=$(cat "$FRONTEND_PID_FILE")
    if [ -n "$FRONTEND_PID" ] && kill -0 "$FRONTEND_PID" 2>/dev/null; then
        CMDLINE=$(ps -p "$FRONTEND_PID" -o args= 2>/dev/null || true)
        if echo "$CMDLINE" | grep -qE "npm.*run dev|(vite|node).*$PROJECT_ROOT"; then
            echo "   停止前端 (PID: $FRONTEND_PID)"
            stop_tree "$FRONTEND_PID"
        fi
    fi
    rm -f "$FRONTEND_PID_FILE"
fi

# 仅清理属于本项目的残留进程
pkill -f "$PROJECT_ROOT/backend.*uvicorn app.main:app" 2>/dev/null || true
pkill -f "$PROJECT_ROOT/frontend.*vite" 2>/dev/null || true

echo ""
echo "✅ 服务已停止"
