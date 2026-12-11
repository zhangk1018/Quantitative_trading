#!/bin/bash
# apply_backend_on_demand.sh - 切换「后端按需启停」架构
#
# 变更内容：
#   1. com.quant.backend: RunAtLoad=false / KeepAlive=false，端口 8001；
#   2. com.quant.backend-keeper: 常驻 8000，收到请求时拉起后端；
#   3. 数据任务通过 backend_lifecycle.sh 保活，完成后停止后端。
#
# 用法：
#   bash scripts/apply_backend_on_demand.sh --yes      # 应用
#   bash scripts/apply_backend_on_demand.sh --rollback # 回滚到旧常驻模式
#
# 注意：应用/回滚会短暂中断 8000 上的后端服务。

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLIST_SRC="$SCRIPT_DIR/scripts/launchctl"
AGENTS="$HOME/Library/LaunchAgents"
BACKUP_DIR="$SCRIPT_DIR/logs/backend/plist_backup"
TS="$(date '+%Y%m%d_%H%M%S')"

if [ "${1:-}" != "--yes" ] && [ "${1:-}" != "--rollback" ]; then
    echo "用法: $0 --yes | --rollback"
    exit 1
fi

apply() {
    mkdir -p "$BACKUP_DIR"
    cp "$AGENTS/com.quant.backend.plist" "$BACKUP_DIR/com.quant.backend.plist.$TS" 2>/dev/null || true
    cp "$AGENTS/com.quant.backend_keeper.plist" "$BACKUP_DIR/com.quant.backend_keeper.plist.$TS" 2>/dev/null || true

    echo "1/4 停止旧后端（释放内存）..."
    launchctl unload "$AGENTS/com.quant.backend.plist" 2>/dev/null || true
    sleep 2

    echo "2/4 安装新 plist..."
    cp "$PLIST_SRC/com.quant.backend.plist" "$AGENTS/"
    cp "$PLIST_SRC/com.quant.backend_keeper.plist" "$AGENTS/"

    echo "3/4 加载后端（不自动启动）..."
    launchctl load -w "$AGENTS/com.quant.backend.plist"

    echo "4/4 启动 keeper（8000 按需代理）..."
    launchctl unload "$AGENTS/com.quant.backend_keeper.plist" 2>/dev/null || true
    launchctl load -w "$AGENTS/com.quant.backend_keeper.plist"
    sleep 2

    echo "=== 当前状态 ==="
    bash "$SCRIPT_DIR/scripts/backend_lifecycle.sh" status
    echo "首次请求 8000 将自动拉起后端 8001。"
}

rollback() {
    local old_backend
    old_backend=$(ls -t "$BACKUP_DIR"/com.quant.backend.plist.* 2>/dev/null | head -1)
    if [ -z "$old_backend" ]; then
        echo "未找到回滚备份: $BACKUP_DIR"
        exit 1
    fi
    echo "1/4 停止 keeper..."
    launchctl unload "$AGENTS/com.quant.backend_keeper.plist" 2>/dev/null || true
    echo "2/4 恢复旧 backend plist..."
    cp "$old_backend" "$AGENTS/com.quant.backend.plist"
    echo "3/4 重新加载旧常驻后端..."
    launchctl unload "$AGENTS/com.quant.backend.plist" 2>/dev/null || true
    launchctl load -w "$AGENTS/com.quant.backend.plist"
    echo "4/4 完成（后端 8000 常驻）"
}

case "$1" in
    --yes) apply ;;
    --rollback) rollback ;;
esac
