# AG2 Private Server

Alternative Girls 2（オルタナティブガールズ2）私服的服务端实现 —— 纯 Python，FastAPI + uvicorn。

> **免责声明**
> 本项目仅用于学习与研究。Alternative Girls 2 及其全部游戏资产、角色、剧本、商标的版权归 **CyberAgent / QualiArts** 所有。
> 本仓库**不包含任何游戏资源文件**（asset bundle、master 数据表、图片、APK、音声）。使用者需自行准备。
> 请勿用于任何商业用途。

---

## 功能概览

| 模块 | 状态 |
|---|---|
| 启动 / 登录 / 设备注册 | ✅ |
| 主界面、扭蛋、商店、任务 | ✅ |
| 卡牌、换装、训练、健身 | ✅ |
| 关卡战斗（questStart / questEnd） | ✅ |
| 实时 PVP、大奖赛、竞技场 | ✅ |
| 我的房间（家具 / 来访 / 愿望） | ✅ |
| VR（水铁炮 / 沙滩排球 / 卡拉OK） | ✅ |
| 晓之圣域（探索 / survival） | ✅ |
| 虚拟塔、试炼（EC） | ✅ |
| 最佳相片上传（兼容 Firebase Storage 协议） | ✅ |
| 剧情播放 | ✅ |

服务端同时提供：

- **Octo CDN**：`/v1/list`、`/v1/ab/{v}/{type}/{name}` 按需下发资源，带磁盘索引缓存
- **照片存储**：`/v0/b/{bucket}/o` 兼容 Firebase resumable 上传协议
- **管理后台**：`/__admin/*`（表编辑、设备、IP、账号），默认仅本机/内网可达

---

## 架构

```
客户端 (Unity / Android)
   │  HTTP
   ▼
main.py  ── middleware（路径规范化 → 设备身份 → IP 策略 → admin 守卫）
   │
   ├── /api          批量业务调用（170+ 种 handler）
   ├── /login        握手 → access token
   ├── /api/v1/device 设备凭证注册/验签
   ├── /v1/list|ab|database   Octo 资源协议（protobuf）
   ├── /storage|/v0/b/...      照片读写
   └── /page/*       服务端渲染的 HTML（帮助 / 账号 / 修复）
   │
   ▼
user_states/<8位码>.json   每份存档一个文件（约 4.6 MB）
accounts.json              账号 / 存档 / 设备 / 租约
profiles.json              玩家资料（联机查询的权威源）
```

### 关键设计

- **账号体系**：存档主键 = 8 位码，设备首次认领时生成；账号 id = 首个设备 key 末 8 位，**生成后终身不变**
- **1 账号 ↔ 1 存档 ↔ 1 设备 key**，认领到新设备 = 转移
- **存档**：每设备/每账号一个 JSON 文件，`os.replace` 原子写入
- **双进程/单进程**：Windows 需 v4+v6 两个 uvicorn（`IPV6_V6ONLY=1`）；Linux 一个 `--host ::` 即双栈
- **路径锚点**：所有数据文件都按 `os.path.join(HERE, ...)` 定位，整目录可迁移

---

## 依赖

Python **3.12**（`main.py` 使用了多行 f-string，3.9 会语法错误）。

```
fastapi
uvicorn
protobuf
orjson        # 大响应 72 MB → 131 MB 峰值（stdlib 需 337 MB）
maxminddb     # 可选：IP 归属地
UnityPy       # 可选：从 Octo 解包 banner
Pillow        # 可选：图片处理
```

用 `uv` 运行（推荐）：

```bash
uv run --with fastapi --with uvicorn --with protobuf \
       --with orjson --with maxminddb --with UnityPy --with Pillow \
       uvicorn main:app --host :: --port 80
```

---

## 快速开始

### Linux（Ubuntu 24.04）

```bash
# 1. 把仓库和数据文件放到 /opt/ag2（数据文件清单见下）
# 2. 一键安装
cd /opt/ag2/deploy/linux && sudo bash install.sh
# 3. Cloudflare Tunnel（可选，免备案）
cloudflared service install <你的token>
```

详见 [`deploy/linux/README.md`](deploy/linux/README.md)。

### Windows

```powershell
# 需要 Python 3.12 + uv
.\tools\start_server.ps1
```

---

## 仓库不含的数据文件（需自行准备）

| 文件/目录 | 说明 |
|---|---|
| `octo_assets/` | 游戏资源库（约 12 GB，166k 个 blob） |
| `master_config.json` | 主数据表（约 72 MB） |
| `octo_db.json` | 解密后的物体数据库（约 19 MB） |
| `octocacheevai_raw` | 明文 master DB（约 7.6 MB） |
| `static/` | banner / 图标（约 655 MB） |
| `saves_decrypted/` | 剧情脚本解包产物（约 141 MB） |
| `geoip/` | MaxMind 城市库 |
| `user_states/` | 玩家存档（运行时生成） |
| `stage_override/` | 关卡覆盖（可选） |

这些文件由客户端缓存/存档反向整理而来，受游戏版权约束，不随仓库分发。

---

## 目录结构

```
.
├── main.py                 入口：中间件 / 存档 / 照片 / Octo CDN / admin
├── accounts.py             账号与存档体系（8 位码）
├── devices.py              设备凭证（铸造 / 验签）
├── user_index.py           user_id ↔ 存档 key 索引
├── profiles.py             玩家资料区
├── friends.py              关注关系
├── ip_control.py           IP 访问控制 / 租约
├── admin_guard.py          /__admin 守卫
├── battle_quest.py         关卡与战斗装配
├── battle_model.py         战斗数值
├── battle_voice.py         战斗语音
├── pvp_handlers.py         实时 PVP
├── menu_handlers.py        主界面 MENU（71 个 handler）
├── room_handlers.py        我的房间
├── shop_handlers.py        商店 / 内购
├── gacha_handlers.py       扭蛋
├── dress_handlers.py       换装
├── training_handlers.py    训练
├── fitness_handlers.py     健身
├── refle_handlers.py       按摩
├── ec_handlers.py          试炼
├── tower_handlers.py       虚拟塔
├── exploration_handlers.py 晓之圣域
├── vr_handlers.py          VR
├── story_handlers.py       剧情
├── story_scripts.py        VR/剧情脚本数据
├── serial_handlers.py      序列码
├── gap_handlers.py         兜底补漏
├── octo_proto.py           Octo protobuf 编码
├── geoip_lookup.py         IP 归属地
├── mem_tune.py             内存调优（Windows 专用）
├── docs/                   模块文档（每个 .py 一篇）与技术笔记
├── deploy/linux/           systemd + 安装脚本 + 备份脚本
└── tools/                  运维工具（启动 / 清理 / GeoIP / IPv6 转发）
```

每个模块的详细说明见 [`docs/modules/`](docs/modules/README.md)。

---

## 管理后台

`/__admin/*` 默认只允许本机 / 内网直连。公网访问需设置：

```bash
AG2_ADMIN_TOKEN=<随机串>
AG2_ADMIN_IPS=<允许的 CIDR，逗号分隔>
```

然后访问 `http://<host>/__admin?t=<token>`。

---

## 已知限制

- 战斗仍是**客户端本地演算**，服务端只装配数据（要做服务端权威需改 APK）
- 部分接口是「结构正确的最小响应」，深度功能依赖 master 表完整性
- 客户端已停止官方服务（2021-10-31），本项目基于社区存档重建

---

## 许可

代码部分可自由学习、修改、分发。**游戏资产不在许可范围内**，版权归原权利方所有。
