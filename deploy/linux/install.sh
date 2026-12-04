#!/usr/bin/env bash
# =============================================================================
# AG2 私服一键部署（Ubuntu 22.04 / 24.04）
#
# 用法（在服务器上，root）：
#   1. 先把服务端文件传到 /opt/ag2（见 README.md 的打包清单）
#   2. bash install.sh
#
# 做的事：
#   1. 检查 root / 系统版本
#   2. 装 Python 3.12（22.04 需要 deadsnakes，24.04 自带）
#   3. 装 uv
#   4. 建 ag2 用户，chown 数据目录
#   5. 生成 /etc/ag2/ag2.env（含随机 AG2_ADMIN_TOKEN）
#   6. 装 systemd 服务，启动，健康检查
#
# 不做：Cloudflare Tunnel（README.md 里单独两步）
# =============================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/ag2}"
ENV_DIR="/etc/ag2"
ENV_FILE="$ENV_DIR/ag2.env"
SERVICE_NAME="ag2"

log()  { echo -e "\033[36m[install]\033[0m $*"; }
die()  { echo -e "\033[31m[错误]\033[0m $*" >&2; exit 1; }

# ---------- 1. 前置检查 ----------
[[ $EUID -eq 0 ]] || die "请用 root 运行（sudo bash install.sh）"
[[ -f "$APP_DIR/main.py" ]] || die "找不到 $APP_DIR/main.py —— 先把服务端文件传到 $APP_DIR"
[[ -d "$APP_DIR/octo_assets" ]] || die "找不到 $APP_DIR/octo_assets —— 资源库没传完整"
[[ -f "$APP_DIR/master_config.json" ]] || die "找不到 $APP_DIR/master_config.json"
[[ -f "$APP_DIR/octo_db.json" ]] || die "找不到 $APP_DIR/octo_db.json"

. /etc/os-release
log "系统: $PRETTY_NAME"

if ! command -v curl >/dev/null 2>&1; then
    log "安装 curl ..."
    apt-get update -qq && apt-get install -y -qq curl >/dev/null
fi

# ---------- 2. Python 3.12 ----------
if ! command -v python3.12 >/dev/null 2>&1; then
    log "安装 Python 3.12 ..."
    apt-get update -qq
    apt-get install -y -qq software-properties-common >/dev/null
    if [[ "$VERSION_ID" == "22.04" ]]; then
        add-apt-repository -y ppa:deadsnakes/ppa >/dev/null
        apt-get update -qq
    fi
    apt-get install -y -qq python3.12 python3.12-venv >/dev/null
fi
python3.12 -V

# ---------- 3. uv ----------
if ! command -v uv >/dev/null 2>&1; then
    log "安装 uv ..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    install -m 755 /root/.local/bin/uv /usr/local/bin/uv 2>/dev/null || true
fi
command -v uv >/dev/null || die "uv 安装失败"
uv --version

# ---------- 4. 用户与权限 ----------
if ! id ag2 >/dev/null 2>&1; then
    log "创建用户 ag2"
    useradd -r -s /usr/sbin/nologin -d "$APP_DIR" ag2
fi
log "设置数据目录权限（166k 文件，稍等）..."
chown -R ag2:ag2 "$APP_DIR"
chmod -R u+rwX "$APP_DIR"

# ---------- 5. 环境变量 ----------
mkdir -p "$ENV_DIR"
if [[ ! -f "$ENV_FILE" ]]; then
    log "生成 $ENV_FILE"
    TOKEN="$(head -c 32 /dev/urandom | base64 | tr -d '/+=' | head -c 32)"
    cat > "$ENV_FILE" <<EOF
# AG2 私服环境变量（改完 systemctl restart ag2）
AG2_ACCOUNTS_MODE=on
AG2_OFFLINE_ROOT=$APP_DIR/octo_assets
AG2_ADMIN_TOKEN=$TOKEN
# 允许访问 /__admin 的地址（逗号分隔 CIDR）。公网访问必须配，否则只认本机。
AG2_ADMIN_IPS=127.0.0.1/32,::1/128

# 可选
# AG2_MEM_MIN_MB=0          # Linux 上 mem_tune 无效，留着不碍事
# AG2_DB_JSON=$APP_DIR/octo_db.json
# AG2_GEOIP_DB=$APP_DIR/geoip/dbip-city-lite.mmdb
EOF
    chmod 600 "$ENV_FILE"
    log "管理令牌已写入 $ENV_FILE （AG2_ADMIN_TOKEN）"
else
    log "$ENV_FILE 已存在，不覆盖"
fi

# ---------- 6. 预热依赖（首次要下载几十 MB，别让 systemd 超时） ----------
log "预热 Python 依赖 ..."
runuser -u ag2 -- env HOME="$APP_DIR" PATH=/usr/local/bin:/usr/bin:/bin bash -c "
    cd $APP_DIR && uv run --with fastapi --with uvicorn --with protobuf \
        --with orjson --with maxminddb --with UnityPy --with Pillow \
        python -c 'import fastapi, uvicorn, orjson; print(\"依赖 OK\")'
"

# ---------- 7. systemd ----------
log "安装 systemd 服务"
install -m 644 "$(dirname "$0")/ag2.service" "/etc/systemd/system/$SERVICE_NAME.service"
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null
systemctl restart "$SERVICE_NAME"

# ---------- 8. 健康检查 ----------
log "等待启动（最多 120 秒，冷启动要加载 71 MB master_config）..."
ok=0
for i in $(seq 1 60); do
    sleep 2
    if curl -fsS -o /dev/null "http://127.0.0.1/page/help"; then ok=1; break; fi
done
if [[ $ok -eq 1 ]]; then
    log "✅ 服务已启动：http://127.0.0.1/page/help 返回 200"
    echo
    echo "常用命令："
    echo "  systemctl status ag2"
    echo "  journalctl -u ag2 -f"
    echo "  systemctl restart ag2"
    echo
    echo "下一步：配置 Cloudflare Tunnel（见 README.md 第 4 节）"
else
    echo
    echo "❌ 120 秒内没起来，看日志："
    echo "  journalctl -u ag2 -n 100 --no-pager"
    echo "  tail -50 $APP_DIR/logs/server_v4.err.log"
    exit 1
fi
