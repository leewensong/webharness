#!/usr/bin/env bash
# WebHarness 数据快照。
#
# 用法:
#   ./deploy/backup.sh             # 手动全量：/opt/webharness-backup-<YYYYmmdd-HHMMSS>
#   ./deploy/backup.sh --daily     # 定时增量（硬链接，省空间）：
#                                  #   /opt/webharness-snapshots/<YYYYmmdd-HHMMSS>，保留最近 7 份
#
# 内容：SQLite 在线一致性快照（不停机）+ secret.key + 全部数据目录
# （uploads / files / library / props / agent_memory）。
# 手动备份目录不会被自动清理；--daily 只清理自己的快照目录。
set -euo pipefail

INSTALL_DIR="${WEBHARNESS_INSTALL_DIR:-/opt/webharness}"
DATA_DIR="$INSTALL_DIR/data"
PY="$INSTALL_DIR/venv/bin/python"
MODE="full"
if [ "${1:-}" = "--daily" ]; then MODE="daily"; fi

STAMP="$(date +%Y%m%d-%H%M%S)"
if [ "$MODE" = "daily" ]; then
  ROOT="${WEBHARNESS_SNAPSHOT_DIR:-/opt/webharness-snapshots}"
  DEST="$ROOT/$STAMP"
  KEEP="${WEBHARNESS_SNAPSHOT_KEEP:-7}"
else
  DEST="${WEBHARNESS_BACKUP_ROOT:-/opt}/webharness-backup-$STAMP"
  KEEP=0
fi

# 上次的快照（必须在创建本次目录之前取，否则会把自己当成 link-dest）。
PREV=""
if [ "$MODE" = "daily" ]; then
  PREV="$(ls -1d "$ROOT"/*/ 2>/dev/null | sort | tail -1 || true)"
fi

[ -d "$DATA_DIR" ] || { echo "[backup] 找不到数据目录 $DATA_DIR" >&2; exit 1; }
[ -x "$PY" ] || { echo "[backup] 找不到 $PY（安装目录不对？）" >&2; exit 1; }
mkdir -p "$DEST"

# 1. 数据库：用 SQLite 的在线备份 API，服务不用停。
"$PY" - "$DATA_DIR/webharness.db" "$DEST/webharness.db" <<'PY'
import sqlite3
import sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close()
src.close()
PY

# 2. 登录签名密钥：没有它，备份里的密码/会话全部换掉。
cp -a "$DATA_DIR/secret.key" "$DEST/secret.key"

# 3. 数据目录。--daily 用 rsync --link-dest 指向上一次快照：没变的文件只加硬链接。
HAVE_RSYNC=0
command -v rsync >/dev/null 2>&1 && HAVE_RSYNC=1

for dir in uploads files library props agent_memory; do
  [ -d "$DATA_DIR/$dir" ] || continue
  if [ "$MODE" = "daily" ] && [ "$HAVE_RSYNC" = "1" ] && [ -n "$PREV" ] && [ -d "$PREV$dir" ]; then
    rsync -a --link-dest="$PREV$dir" "$DATA_DIR/$dir/" "$DEST/$dir/"
  else
    if [ "$MODE" = "daily" ] && [ "$HAVE_RSYNC" != "1" ]; then
      echo "[backup] 未安装 rsync：本次为全量复制（空间占用更大）" >&2
    fi
    cp -a "$DATA_DIR/$dir" "$DEST/$dir"
  fi
done

# 4. 只清理 --daily 自己的旧快照（手动备份永不自动删除）。
if [ "$MODE" = "daily" ] && [ "$KEEP" -gt 0 ]; then
  COUNT="$(ls -1d "$ROOT"/*/ 2>/dev/null | wc -l | tr -d ' ')"
  if [ "$COUNT" -gt "$KEEP" ]; then
    ls -1d "$ROOT"/*/ | sort | head -n "$((COUNT - KEEP))" | xargs -r rm -rf
  fi
fi

echo "[backup] $MODE 完成：$DEST"
du -sh "$DEST"
