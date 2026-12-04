# `ip_control.py`

**作用**：IP 访问控制（黑白名单 / 租约 / 网关）

> Watch who connects, and be able to turn them away.

| 项 | 值 |
|---|---|
| 规模 | 1288 行 / 47.9 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（40 个）

`access_password`, `secret_ok`, `wants_html`, `deny`, `gate`, `client_ip`, `is_always_allowed`, `snapshot`, `check`, `counts`, `kind_label`, `blockable`, `note`, `classify`, `is_scanner_path`, `device_label`, `is_scanner_ua`, `device_models`, `label_for`, `reset_ptr_budget`, `block_add`, `block_remove`, `allow_add`, `allow_remove`, `lease_add`, `lease_del`, `lease_active`, `leases`, `lease_device`, `note_pending`
 … 共 40 个

## 模块说明（源码 docstring）

```
Watch who connects, and be able to turn them away.

The trap this exists to avoid
-----------------------------
cloudflared runs on this machine and forwards to 127.0.0.1, so `request.client.host`
is loopback for EVERY public visitor. Recording that would show one single client
no matter how many people are playing. The real address only exists in the headers
Cloudflare adds, so that is what gets read.

Two jobs
--------
* observe -- per-address counters, first/last seen, paths, user agent, so you can
  see who is actually using the server.
* control -- a block list and an allow list, each accepting single addresses or
  CIDR ranges, with three modes: off / blacklist / whitelist.

Whitelist mode has a door
-------------------------
Refusing every unknown address outright would make the server unusable, so in
whitelist mode an address that is on neither list is asked for the password
once.  It is a one-shot question:

    correct  -> the address is written to the allow list and served from then on
    wrong    -> the address is written to the block list, permanently

There is no retry on purpose -- a scanner that finds the port gets exactly one
guess, and a guess is all a scan ever is.  The cost is that a typo locks you out
too, which is why the form says so in as many words.

The password lives in DEFAULT_PASSWORD below, overridable with
AG2_ACCESS_PASSWORD so it can be rotated without editing this file.

The prompt is a GET form, not a POST, because check() runs inside a synchronous
middleware where `await request.form()` does not exist.  A GET puts the answer
in the query string, which can be read without waiting.

Safety rules baked in, because getting these wrong locks you out of your own box:
  * loopback and the LAN are always allowed, in every mode -- this is the way
    back in after a typo, so the gate can never actually lock you out
  * a bad pattern in a list is skipped with a warning, never fatal
  * /__admin is never blocked by this module (admin_guard 
```

## 要点与坑

- **租约**：`lease_device(ip)` 把 IP 映射到 devid，租约只在 `/api/v1/device` 验签通过时发放（`lease_add`）。
- IPv6 允许退到 /64 取「最近续约」的设备；IPv4 **不退到 /24**（可能是整片 ISP 池）。
- `LEASE_TTL = 30 天`。
- ⚠️ `ip_control.json` 会无限增长（每个扫描器 IP 都记），需要定期清理。
- `client_ip()` 只信任 loopback 对端传来的转发头（Cloudflare 场景必须）。
