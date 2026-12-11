#!/bin/bash
# backend_lifecycle.sh - 量化后端按需启停 / 数据任务保活
#
# 用法：
#   bash scripts/backend_lifecycle.sh ensure              # 确保后端已拉起（经 keeper:8000）
#   bash scripts/backend_lifecycle.sh acquire daily        # 数据任务开始：pin + 拉起后端
#   bash scripts/backend_lifecycle.sh release daily --stop # 数据任务结束：释放 pin 并停后端
#   bash scripts/backend_lifecycle.sh status               # 查看后端/keeper/pin 状态
#   bash scripts/backend_lifecycle.sh stop                 # 立即请求停止后端
#
# 约定：
#   - 对外端口 8000 是 keeper，后端内部端口 8001；
#   - pin 文件位于 logs/backend/pins/<name>.pin，keeper 每 15s 检查一次；
#   - 最后一个 pin release 后写 stop_requested，keeper 停止后端释放内存。

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KEEPER_PORT="${KEEPER_PORT:-8000}"
BACKEND_PORT="${BACKEND_PORT:-8001}"
PIN_DIR="$SCRIPT_DIR/logs/backend/pins"
STOP_FLAG="$SCRIPT_DIR/logs/backend/stop_requested"
LOG="$SCRIPT_DIR/logs/backend/lifecycle.log"

mkdir -p "$PIN_DIR" "$(dirname "$LOG")"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }

ensure() {
    local i
    for i in 1 2 3; do
        if curl -fsS --max-time 120 "http://127.0.0.1:${KEEPER_PORT}/health" >/dev/null 2>&1; then
            return 0
        fi
        log "ensure 失败（第 ${i} 次），尝试拉起 keeper/后端"
        launchctl kickstart "gui/$(id -u)/com.quant.backend-keeper" 2>/dev/null || true
        sleep 2
    done
    log "ERROR: 后端仍未就绪（keeper:${KEEPER_PORT}）"
    return 1
}

acquire() {
    local name="${1:-data-pipeline}"
    rm -f "$STOP_FLAG"
    touch "$PIN_DIR/${name}.pin"
    log "acquire pin=${name}"
    ensure || return 1
    log "acquire 完成，后端已就绪 pin=${name}"
}

release() {
    local name="${1:-data-pipeline}"
    rm -f "$PIN_DIR/${name}.pin"
    log "release pin=${name}"
    if [ "${2:-}" = "--stop" ]; then
        touch "$STOP_FLAG"
        log "已请求停止后端（等待 keeper 处理）"
    fi
}

status() {
    echo "keeper  :${KEEPER_PORT}"
    if curl -fsS --max-time 5 "http://127.0.0.1:${KEEPER_PORT}/health" >/dev/null 2>&1; then
        echo "  health: OK"
    else
        echo "  health: DOWN"
    fi
    if lsof -i ":${BACKEND_PORT}" -sTCP:LISTEN >/dev/null 2>&1; then
        local pid
        pid=$(lsof -t -i ":${BACKEND_PORT}" -sTCP:LISTEN | head -1)
        echo "backend :${BACKEND_PORT} RUNNING (PID ${pid})"
    else
        echo "backend :${BACKEND_PORT} STOPPED"
    fi
    local pins
    pins=$(find "$PIN_DIR" -name '*.pin' -maxdepth 1 2>/dev/null | sed 's#.*/##;s#\.pin$##' | tr '\n' ' ')
    echo "pins    : ${pins:-none}"
}

stop_now() {
    touch "$STOP_FLAG"
    log "手动请求停止后端"
    local i
    for i in $(seq 1 40); do
        if ! lsof -i ":${BACKEND_PORT}" -sTCP:LISTEN >/dev/null 2>&1; then
            echo "后端已停止"
            return 0
        fi
        sleep 0.5
    done
    echo "等待停止超时，请查看 logs/backend/keeper.log"
    return 1
}

case "${1:-status}" in
    ensure)  ensure ;;
    acquire) acquire "${2:-data-pipeline}" ;;
    release) release "${2:-data-pipeline}" "${3:-}" ;;
    status)  status ;;
    stop)    stop_now ;;
    *)
        echo "用法: $0 {ensure|acquire <name>|release <name> [--stop]|status|stop}"
        exit 1
        ;;
esac
