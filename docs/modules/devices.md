# `devices.py`

**作用**：设备凭证（铸造 / 验签 / 吊销）

> 设备凭证 —— 服务端铸造、客户端自己存下来、每次启动回传。

| 项 | 值 |
|---|---|
| 规模 | 186 行 / 6.9 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（6 个）

`mint`, `lookup`, `verify`, `touch`, `all_devices`, `revoke`

## 模块说明（源码 docstring）

```
设备凭证 —— 服务端铸造、客户端自己存下来、每次启动回传。

这不是推测，是 2026-10-04 从服务端日志里坐实的完整链路：

  1. 客户端**首次安装**时 POST /api/v1/register
         body {"data":{"device":{"model":{"name":"25079RPDCC"},"os":{...}},
                        "log":{"common":{...}}},"method":"device.register"}
         没有 x-parrot-device-id（它还没有）
     -> 服务端回 {"device":{"id":"...","token":"..."}}，客户端存进本地

  2. 以后**每次冷启动的第一个请求**就是 POST /api/v1/device
         header x-parrot-device-id : <上面那个 id>
         header x-parrot-signature : HMAC-SHA256(key = id + token, msg = body)
     实测 230/230 条签名都被 main.py 的验签算对了 —— 客户端拿着我们发的
     token 在签名，所以**验签就是真认证**：不知道 token 就伪造不出签名。

  3. /api/v1/device 走完，才是 /v1/list/16/416（Octo，UnityPlayer UA，不带任何
     标识）和 /api（只有 UA）。那两个只能用 IP 认，所以「验签通过 -> 把这个
     来源 IP 记进租约」正好把它们一起覆盖。

为什么需要这一层：手机换网（WiFi <-> 4G）会换 IP，而 IP 白名单按地址记，
一换就得重新输密码。设备凭证跟着客户端本地走，换网不变。

旧凭证：2026-10-02 之前注册的设备拿到的是共用的
"ag2-local-device-0001" / "ag2-local-token-0001"（那时 parrot_config.json 是
写死的）。它们仍然有效 —— 验签要证明的是「对方拿着我发过的凭证」，共用
凭证也能证明这一点，只是区分不出是哪台设备。
```

## 要点与坑

- 设备凭证：服务端铸造 → 客户端存 → 每次启动回传。
- **验签**：HMAC-SHA256(key = device.id + device.token, msg = json body)。
