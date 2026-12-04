# `main.py`

**作用**：服务端主程序（入口 / 中间件 / 存档 / 照片 / Octo CDN）

> AG2 private server — Proteus protocol gateway.

| 项 | 值 |
|---|---|
| 规模 | 14555 行 / 707.1 KB |
| 依赖模块 | `accounts`, `admin_guard`, `battle_quest`, `battle_voice`, `devices`, `dress_handlers`, `ec_handlers`, `exploration_handlers`, `fitness_handlers`, `friends`, `gacha_handlers`, `gap_handlers`, `geoip_lookup`, `ip_control`, `mem_tune`, `menu_handlers`, `octo_proto`, `profiles`, `pvp_handlers`, `refle_handlers`, `room_handlers`, `serial_handlers`, `shop_handlers`, `story_handlers`, `tower_handlers`, `training_handlers`, `user_index`, `vr_handlers` |
| 被依赖 | `gap_handlers`, `menu_handlers`, `room_handlers` |

## 公开函数（7 个）

`ua_model`, `device_key`, `state_path`, `empty_responses`, `owns_state`, `blob_index`, `bundle_names`

## 模块说明（源码 docstring）

```
AG2 private server — Proteus protocol gateway.

Target protocol (recovered from libil2cpp.so):

    POST http://<host>/api       batched business calls
    POST http://<host>/login     handshake -> access token
    POST http://<host>/setting   client settings
    POST http://<host>/checkInterruptedData
    POST http://<host>/removeInterruptedData

Batch body shape:
    [ {"method": "gachaDraw", "key": ..., "sequence": 1, "body": {...}}, ... ]

At this stage the server is a *recording* gateway: it captures every byte the
client sends so the real request/response shapes can be reconstructed, then
answers with a minimal well-formed payload so the client keeps moving.

Run:
    uv run --with fastapi --with uvicorn uvicorn main:app --host 0.0.0.0 --port 8080
```

## 要点与坑

- **入口**：`uvicorn main:app`。所有请求先过 `@app.middleware("http")`（约 822 行）。
- **中间件顺序**：规范化路径 → 设置 `_current_device` / `_current_client_ip` / `_current_devid` → IP 策略 `ip_control.check` → `/__admin` 守卫 → 业务路由。
- **设备身份**：`device_key()` 取 UA 机型；`_resolve_key()` 走 `accounts.resolve()`（devid 租约 → 设备凭证 → 别名 → 原始 key）。
- **存档**：`_state()` / `_save_state()` 按 key 读写 `user_states/<key>.json`，`_STATES` 缓存 + mtime 感知。
- **照片**：`PHOTO_DIR`、`_photo_uid_candidates`（invitation_id + user_id 双目录）、`/v0/b/{bucket}/o` 兼容 Firebase resumable。
- **Octo CDN**：`/v1/list/{app}/{rev}` 回 protobuf；blob 走 `blob_index()`（333,503 条，磁盘缓存 `blob_index.pkl`）。
- **master 表**：`/api` 的 masterGet 从 `master_config.json`（71.5 MB）读，`_CFG_CACHE` 按 mtime 缓存。
- ⚠️ 文件开头有 UTF-8 BOM，Python 能跑但 `ast.parse` 会报 `U+FEFF`。
- ⚠️ `mem_tune` 是 Windows-only（ctypes.WinDLL），Linux 上 try/except 优雅降级。
