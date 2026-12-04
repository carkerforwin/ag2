"""设备凭证 —— 服务端铸造、客户端自己存下来、每次启动回传。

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
"""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(HERE, "devices.json")

# 旧版共用凭证。已经装在设备上的客户端用的就是这一对，删掉它们等于把
# 现有两台测试机锁在外面。
LEGACY_ID = "ag2-local-device-0001"
LEGACY_TOKEN = "ag2-local-token-0001"

# Parrot 给每台设备发号时用的前缀，和官方 SDK 的形状保持一致
ID_PREFIX = "ag2-d-"

_lock = threading.Lock()

# ★ 用文件 mtime 做跨进程同步，而不是 `_loaded` 布尔量。
#
# 服务器跑**两个 uvicorn**（v4 / v6，同一个 app 起两份），各自有一份内存副本。
# 原来 `_load()` 只跑一次：进程 A 铸造/吊销的凭证，进程 B 永远看不见，
# 直到它自己重启 —— 而客户端走哪个协议栈是随机分流的，所以表现为
# 「同一台设备有时验得过、有时验不过」。照 accounts.py 的做法改成 mtime 感知。
_mtime = None
_state = {"devices": {}}


def _load(force: bool = False):
    """按 mtime 重读。force=True 时无条件读（写之前用，避免覆盖别的进程刚写的）。"""
    global _mtime
    try:
        mt = os.path.getmtime(STORE)
    except OSError:
        mt = None                       # 文件还没建过
    if not force and mt is not None and mt == _mtime:
        return
    if mt is not None:
        try:
            with open(STORE, "r", encoding="utf-8") as f:
                data = json.load(f)
            devs = data.get("devices")
            if isinstance(devs, dict):
                _state["devices"] = devs
        except (OSError, ValueError):
            pass
    _mtime = mt
    # 旧凭证永远在册 —— 除非有人手工从 devices.json 里删掉（那样等于吊销）
    if LEGACY_ID not in _state["devices"]:
        _state["devices"][LEGACY_ID] = {
            "token": LEGACY_TOKEN,
            "model": "",
            "ua": "",
            "first_seen": time.time(),
            "last_seen": time.time(),
            "ips": [],
            "legacy": True,
        }


def _save():
    global _mtime
    tmp = STORE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STORE)
        try:
            _mtime = os.path.getmtime(STORE)    # 自己写的，别当下次重读
        except OSError:
            _mtime = None
    except OSError as e:
        print("[dev] 保存失败: %s" % e, flush=True)


def mint(model: str = "", ua: str = "", ip: str = "") -> dict:
    """给一台新设备铸造唯一凭证。返回 {"id":..., "token":...}。"""
    with _lock:
        _load(force=True)                       # ★ 写之前先合并别的进程的新增
        for _ in range(8):                      # 撞了就重摇，实际不会发生
            did = ID_PREFIX + secrets.token_hex(4)
            if did not in _state["devices"]:
                break
        tok = secrets.token_hex(16)
        now = time.time()
        _state["devices"][did] = {
            "token": tok,
            "model": model,
            "ua": ua[:200],
            "first_seen": now,
            "last_seen": now,
            "ips": [ip] if ip else [],
            "legacy": False,
        }
        _save()
    print("[dev] 铸造凭证 %s  model=%s  ip=%s" % (did, model or "?", ip or "?"),
          flush=True)
    return {"id": did, "token": tok}


def lookup(device_id: str):
    """设备 id -> 记录（含 token），没有则 None。"""
    if not device_id:
        return None
    with _lock:
        _load()
        return _state["devices"].get(device_id)


def verify(device_id: str, body: bytes, signature: str) -> bool:
    """签名是不是这台设备用它的 token 算的。

    客户端算的是 HMAC-SHA256(key = device.id + device.token, msg = json body)，
    和 main.py 一直在用的那条公式一致（那里只记日志，这里用来放行）。
    """
    if not device_id or not signature:
        return False
    dev = lookup(device_id)
    if not dev:
        return False
    key = (device_id + str(dev.get("token") or "")).encode()
    expect = hmac.new(key, body or b"", hashlib.sha256).hexdigest()
    return hmac.compare_digest(expect, signature.strip().lower())


def touch(device_id: str, ip: str = "") -> None:
    """记下这次活跃，并保留最近见过的地址（排查用，不参与判定）。"""
    with _lock:
        _load(force=True)                       # ★ 同上
        dev = _state["devices"].get(device_id)
        if not dev:
            return
        dev["last_seen"] = time.time()
        if ip and ip not in (dev.get("ips") or []):
            dev["ips"] = ([ip] + list(dev.get("ips") or []))[:8]
        _save()


def all_devices() -> dict:
    with _lock:
        _load()
        return json.loads(json.dumps(_state["devices"], ensure_ascii=False))


def revoke(device_id: str) -> bool:
    """吊销一台设备的凭证（下次它就过不了验签，得重新走密码门）。"""
    with _lock:
        _load(force=True)                       # ★ 吊销必须对另一个进程也生效
        if device_id in _state["devices"]:
            del _state["devices"][device_id]
            _save()
            return True
    return False
