#!/usr/bin/env bash
# =============================================================================
# AG2 每日备份
#
# 装到 cron：
#   cp backup.sh /opt/ag2/deploy/linux/
#   chmod +x /opt/ag2/deploy/linux/backup.sh
#   echo "30 4 * * * root /opt/ag2/deploy/linux/backup.sh" > /etc/cron.d/ag2-backup
#
# 备份内容（都很小，总共约 30 MB）：
#   user_states/        33 个活跃存档
#   accounts.json       账号表
#   user_index.json     索引
#   profiles.json       资料
#   friends.json        好友
#   devices.json        设备
#   ip_control.json     IP 控制
#   photos/             玩家照片
#
# 保留 30 天。可选：设 AG2_BACKUP_COS 后 rsync 到对象存储。
# =============================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/ag2}"
BK_DIR="${BK_DIR:-$APP_DIR/backups/daily}"
KEEP_DAYS="${KEEP_DAYS:-30}"
STAMP="$(date +%Y%m%d_%H%M%S)"
OUT="$BK_DIR/$STAMP"
mkdir -p "$OUT"

log() { echo "[$(date '+%F %T')] $*"; }

log "备份 -> $OUT"

# 存档（只带活跃的，跳过 .bak）
mkdir -p "$OUT/user_states"
find "$APP_DIR/user_states" -maxdepth 1 -type f -name '*.json' \
     ! -name '*.bak*' ! -name '*.before*' \
     -exec cp -p {} "$OUT/user_states/" \; 2>/dev/null || true

# 小文件直接打包
for f in accounts.json user_index.json profiles.json friends.json \
         devices.json ip_control.json master_version.txt; do
    [[ -f "$APP_DIR/$f" ]] && cp -p "$APP_DIR/$f" "$OUT/" || true
done

# 照片
if [[ -d "$APP_DIR/photos" ]]; then
    cp -a "$APP_DIR/photos" "$OUT/photos"
fi

# 归档
tar -czf "$BK_DIR/$STAMP.tar.gz" -C "$BK_DIR" "$STAMP"
rm -rf "$OUT"

SIZE=$(du -h "$BK_DIR/$STAMP.tar.gz" | cut -f1)
log "完成: $BK_DIR/$STAMP.tar.gz ($SIZE)"

# 清理旧备份
find "$BK_DIR" -maxdepth 1 -name '*.tar.gz' -mtime +"$KEEP_DAYS" -delete
log "已清理 $KEEP_DAYS 天前的备份"

# 可选：推送到对象存储
if [[ -n "${AG2_BACKUP_COS:-}" ]]; then
    log "上传到 $AG2_BACKUP_COS ..."
    # 需要先装 coscmd 并配置好
    coscmd upload "$BK_DIR/$STAMP.tar.gz" "/ag2-backup/" || log "上传失败（不影响本地备份）"
fi
