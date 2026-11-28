#!/bin/bash
# PanWatch 本地 DB 每日备份（launchd 触发）
# VACUUM INTO 生成一致性快照（WAL 模式下 backup API 会被持续写入活锁，已弃用）+ gzip + 30 天清理
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
SRC=/Users/stupidjoey/.openclaw/workspace/PanWatch-deploy/data/panwatch.db
# ⚠️ 不能放 ~/Downloads（TCC 保护目录，launchd 无人值守进程 open() 会挂死）
DEST_DIR=~/Backups/panwatch
STAMP=$(date +%Y%m%d-%H%M%S)
DEST="$DEST_DIR/panwatch-$STAMP.db"

mkdir -p "$DEST_DIR"
cd /Users/stupidjoey/.openclaw/workspace/PanWatch-deploy || exit 1
# VACUUM INTO 要求目标文件不存在；单读快照，不受持续写入影响
./.venv/bin/python -c "
import sqlite3, os
if os.path.exists('$DEST'):
    os.remove('$DEST')
src = sqlite3.connect('file:$SRC?mode=ro', uri=True)
src.execute('VACUUM INTO ?', ('$DEST',))
src.close()
" || { echo "[$(date '+%F %T')] backup FAILED (vacuum into error)"; rm -f "$DEST"; exit 1; }

# 压缩（sqlite 快照压缩率高，439MB 估计 <100MB）
gzip -f "$DEST" || { echo "[$(date '+%F %T')] backup OK but gzip failed: $DEST"; exit 1; }

# 清理 30 天前的备份
find "$DEST_DIR" -name "panwatch-*.db.gz" -mtime +30 -delete

SIZE=$(du -h "$DEST.gz" | cut -f1 | tr -d ' ')
echo "[$(date '+%F %T')] backup OK: $DEST.gz ($SIZE)"
