# AG2 私服 Linux 部署

配套文档：`../../docs/腾讯云迁移方案.md`（在 Windows 桌面 `ag2\腾讯云迁移方案.md`）

---

## 0. 买什么

| 项 | 建议 |
|---|---|
| 机型 | 腾讯云**轻量应用服务器** 2C4G（含流量包） |
| 系统 | **Ubuntu 24.04 LTS**（自带 Python 3.12） |
| 磁盘 | 80 GB |
| 地域 | 大陆 / 香港 都行（用 Tunnel 就都不需要备案） |

> 不要买 Windows 实例：贵、内存翻倍、ctypes 调优无效。

---

## 1. 上传文件（Windows → 服务器）

**只传这些**（约 13.3 GB）：

```
octo_assets/            12.29 GB   166,034 个文件
static/                  655 MB
master_config.json        72 MB
octo_db.json            18.8 MB
octocacheevai_raw        7.6 MB
user_state.json          4.9 MB
user_states/*.json       153 MB    只传 ^[0-9A-Z]{8}\.json$
geoip/                   120 MB
accounts.json  user_index.json  profiles.json
friends.json   devices.json     ip_control.json
master_version.txt  master_mode.txt  octo_config.json
parrot_config.json  offline_stories.json  event_assets.json
boss_table.json  mob_table.json  empty_responses.json
room_likes.json  served_apks.json  server_version.txt
*.py                     31 个
.python-version
releases/AG2JP_cn7.A34_ui.apk     85 MB（只要最新一个）
deploy/linux/            install.sh / ag2.service / backup.sh
docs/                    可选
```

**不要传**：

```
backups/     30.68 GB   （789 个 .bak）
releases/    18 GB      （其余 60+ 个历史 APK）
logs/        0.83 GB
_backup/  saves_decrypted/  exports/  user_states_bak_*/
```

上传工具：WinSCP / FileZilla（SFTP），或先传 COS 再在服务器 `coscmd download`。
12 GB / 166k 文件用 SFTP 大约 1-3 小时（取决于上行带宽）。

**目标路径：`/opt/ag2`**

---

## 2. 一键安装

```bash
ssh root@<服务器IP>
cd /opt/ag2/deploy/linux
bash install.sh
```

`install.sh` 会：

1. 检查文件和系统
2. 装 Python 3.12 + uv
3. 建 `ag2` 用户，`chown -R` 数据目录
4. 生成 `/etc/ag2/ag2.env`（含随机 `AG2_ADMIN_TOKEN`）
5. 预热 Python 依赖
6. 装 systemd 服务并启动
7. 健康检查 `http://127.0.0.1/page/help`（最多等 120 秒）

---

## 3. 验证

```bash
systemctl status ag2
journalctl -u ag2 -n 50 --no-pager

curl -I http://127.0.0.1/page/help                    # 期望 200
curl -I 'http://127.0.0.1/v1/ab/116/assetbundle/m4fuSg?generation=1606719261261410&alt=media'   # 期望 200
```

日志：
- `journalctl -u ag2 -f` — systemd 接管的标准输出
- `/opt/ag2/logs/` — 应用内部日志（req_trace / requests.jsonl）

---

## 4. Cloudflare Tunnel（免备案，客户端不用改）

**复用你现在 Windows 上的隧道**，不用新建。

```bash
# 安装 cloudflared
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb -o /tmp/cf.deb
dpkg -i /tmp/cf.deb

# 用现有 token 装服务（token 在 C:\ProgramData\Cloudflared\token 或 Cloudflare 控制台）
cloudflared service install <你的token>

systemctl status cloudflared
```

然后在 Cloudflare 控制台确认 `ag2jp.xyz` 的隧道指向 `http://127.0.0.1:80`。

**重要：给 `/v1/ab/*` 和 `/assets/*` 加缓存规则**，否则每台新设备 12 GB 全部回源：

```
Cloudflare Dashboard → Cache Rules → Create
  匹配: http.request.uri.path matches "^/(v1/ab|assets)/"
  动作: Eligible for cache, Edge TTL 30 天
```

---

## 5. 备份（强烈建议）

```bash
chmod +x /opt/ag2/deploy/linux/backup.sh
echo "30 4 * * * root /opt/ag2/deploy/linux/backup.sh" > /etc/cron.d/ag2-backup
```

备份 `user_states` + 账号表 + 照片，保留 30 天，落在 `/opt/ag2/backups/daily/`。
单份约 30 MB。

想异地备份就装 `coscmd` 并设 `AG2_BACKUP_COS`。

---

## 6. 常用命令

```bash
systemctl restart ag2          # 重启
systemctl stop ag2             # 停止
journalctl -u ag2 -f           # 实时日志
tail -f /opt/ag2/logs/req_trace.log   # 每请求轨迹
```

改配置：

```bash
vim /etc/ag2/ag2.env
systemctl restart ag2
```

---

## 7. 排障

| 现象 | 原因 | 处理 |
|---|---|---|
| `208/exit` 起不来 | 端口被占 | `ss -lntp \| grep :80` |
| 502 从 Cloudflare | 源站没起 / tunnel 指错 | `curl 127.0.0.1/page/help` |
| 静态文件 404 | **Linux 大小写敏感** | `journalctl` 找具体路径，改文件名 |
| 冷启动很慢 | blob 索引首建 60-90 秒 | 正常，第二次起走 `blob_index.pkl` |
| 内存涨到 2 GB+ | master_config 常驻 | 正常，4 GB 机器够 |
| `Permission denied` 写日志 | 目录属主不对 | `chown -R ag2:ag2 /opt/ag2` |

---

## 8. 与 Windows 的差异（备忘）

| 项 | Windows | Linux |
|---|---|---|
| 进程数 | 2 个（v4 + v6） | **1 个**（`--host ::` 双栈） |
| 端口 80 | 直接绑 | 需要 `CAP_NET_BIND_SERVICE` |
| `mem_tune.py` | 生效 | 无效（已 try/except 优雅降级） |
| 路径 | `D:\ag2severs` | `/opt/ag2` |
| 数据路径 | `os.path.join(HERE, ...)` | 同（2026-11-30 已全部改好） |
