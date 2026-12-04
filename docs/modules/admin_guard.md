# `admin_guard.py`

**作用**：/__admin 后台访问控制

> Keep the /__admin/* surface private once the server is reachable publicly.

| 项 | 值 |
|---|---|
| 规模 | 122 行 / 4.1 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（5 个）

`admin_token`, `extra_nets`, `is_local_direct`, `presented_token`, `check`

## 模块说明（源码 docstring）

```
Keep the /__admin/* surface private once the server is reachable publicly.

Why this is not just "check the client IP"
------------------------------------------
cloudflared runs on this same machine and forwards to 127.0.0.1, so every
request that arrives through the tunnel also looks like loopback. Trusting
`request.client.host` would therefore let the entire internet write the save
through POST /__admin/state/{key}.

The distinguishing fact is the forwarded-header set: Cloudflare always adds
`cf-connecting-ip` and `x-forwarded-for`, and a direct LAN call never has them.
So a request is treated as local only when it is both loopback/private *and*
un-proxied.

Two ways in:
  * local, un-proxied  -> allowed (your own machine, the test scripts)
  * AG2_ADMIN_TOKEN set and presented -> allowed from anywhere

Set AG2_ADMIN_TOKEN in the environment to enable remote admin. With it unset
there is no remote path at all, which is the safe default.
```

## 要点与坑

- `/__admin/*` 公网不可达：本机 / 内网放行，公网必须带 `?t=<token>` 或 `X-AG2-Admin`。
- 环境变量：`AG2_ADMIN_TOKEN`、`AG2_ADMIN_IPS`（逗号分隔 CIDR）。
