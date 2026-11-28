#!/bin/bash
# PanWatch (盯盘侠) 本地常驻守护脚本
# 由 launchd (com.stupidjoey.panwatch) 开机拉起；进程崩溃后由本脚本自守护重启
# launchd KeepAlive 在 macOS 26.x 下不可靠（对照组 xiaohongshu-mcp 同样失效），
# 故采用脚本内 while 循环自守护。

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export TZ=Asia/Shanghai
export APP_TIMEZONE=Asia/Shanghai

cd /Users/stupidjoey/.openclaw/workspace/PanWatch-deploy || exit 1

PYTHON=./.venv/bin/python

while true; do
    echo "$(date '+%Y-%m-%d %H:%M:%S') [守护] 启动 PanWatch..."
    "$PYTHON" server.py
    code=$?
    echo "$(date '+%Y-%m-%d %H:%M:%S') [守护] PanWatch 退出 code=$code，5 秒后重启"
    sleep 5
done
