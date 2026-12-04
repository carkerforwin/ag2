"""玩家账号 —— 一组设备共享一份存档。

为什么需要这一层
----------------
服务端原本有两条身份线，而且**完全脱钩**：

    设备凭证   ag2-d-xxxxxxxx    devices.json，HMAC 验签，加密学可靠
    存档 key   UA 里的机型名      user_states/NX789J.json

验签结果不影响存档归属。后果实测有三条：

  * 换手机 -> 机型变了 -> 拿不到旧档
  * 同型号两台手机 -> 共享同一份存档
  * 扫描器的 UA 被当成机型 -> 凭空创建 5 MB 存档
    （user_states/0.33e27393e2431313e2838313___https___leakix.net_.json）

本模块把两者接起来：**账号 = 一组设备凭证，存档按账号解析**。
`user_states/` 下的文件名一个字节都不改 —— main.py 的 _slot() 加一层
_resolve_key() 即可，所以现有存档零迁移成本，回滚就是把
AG2_ACCOUNTS_MODE 设回 off。

三种模式
--------
    off      resolve() 是恒等函数，行为与加这个模块之前完全一致
    shadow   照常解析并打日志，但调用方仍用旧 key 读写（上线前观察用）
    on       真正生效

跨进程（重要）
--------------
服务器跑**两个 uvicorn**（v4/v6 各一个，见 tools/start_server.ps1），
所以 _load() 必须 mtime 感知 —— 进程 A 绑的账号进程 B 要能立刻看见。
devices.py / ip_control.py 的 _load() 是一次性加载，这个模块**不学它们**
（那是个已知的隐藏 bug：进程 A 写的租约进程 B 一辈子看不见）。
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import string
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.environ.get("AG2_ACCOUNTS") or os.path.join(HERE, "accounts.json")

# Crockford base32：去掉了 I L O U —— 玩家要手抄手输，这四个最容易认错。
# 归一化时再把 I/L 映射成 1、O 映射成 0，怎么写都能过。
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LEN = 8
PW_LEN = 8
PBKDF2_ROUNDS = 120_000

# 旧版共用凭证。它出现在至少 6 个不同 /64 和多个公网 IPv4 上（实测），
# 绑进账号 = 所有还揣着旧凭证的手机全部串进同一个账号。硬拒。
LEGACY_DEVID = "ag2-local-device-0001"

MODES = ("off", "shadow", "on")
EVENTS_KEEP = 500

_lock = threading.RLock()
_mtime = None
_TOUCH_AT = {}          # code -> 上次写盘时间（touch_save 节流，见该函数）
_state = {"version": 1, "updated": 0.0, "accounts": {}, "alias": {},
          "events": [], "saves": {}, "devices": {}}


def enabled() -> str:
    """当前模式。每次都读环境变量 —— 便宜，而且改完不用重启就能试。"""
    m = (os.environ.get("AG2_ACCOUNTS_MODE") or "off").strip().lower()
    return m if m in MODES else "off"


# ------------------------------------------------------------------ 加载/保存

def _load_locked(force: bool = False) -> None:
    """按 mtime 重读。force=True 时无条件读（写之前用）。"""
    global _mtime
    try:
        mt = os.path.getmtime(STORE)
    except OSError:
        # 文件不存在 = 还没建过账号。别把内存里已有的清掉。
        return
    if not force and mt == _mtime:
        return
    try:
        with open(STORE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    if isinstance(data, dict):
        # ★ 2026-11-14 v2：多了 saves（8 位码 -> 存档）和 devices（设备 -> save_code）
        for k in ("version", "updated", "accounts", "alias", "events",
                  "saves", "devices"):
            if k in data and isinstance(data[k], type(_state[k])):
                _state[k] = data[k]
    _mtime = mt


def _save_locked() -> None:
    _state["updated"] = time.time()
    tmp = STORE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STORE)
        os.utime(STORE, None)
    except OSError as exc:
        print("[acct] 保存失败: %r" % (exc,), flush=True)


def _mutate(fn):
    """持锁 -> 强制重读 -> 执行 -> 落盘。所有写操作都走这里。"""
    with _lock:
        _load_locked(force=True)
        result = fn()
        _save_locked()
        return result


# ---------------------------------------------------------------------- 码

def normalize_code(raw: str) -> str:
    """玩家怎么输都能认：去连字符空格、转大写、修歧义字母。

    没做校验位 —— 输错了靠"账号不存在"提示，成本比给每个玩家解释校验位低。
    """
    if not raw:
        return ""
    s = "".join(ch for ch in str(raw).upper() if ch.isalnum())
    s = s.replace("I", "1").replace("L", "1").replace("O", "0").replace("U", "V")
    if len(s) != CODE_LEN or any(ch not in ALPHABET for ch in s):
        return ""
    return s


def format_code(code: str) -> str:
    """给玩家看的写法：XXXX-XXXX。连字符只是好看，归一化会去掉。"""
    if not code or len(code) != CODE_LEN:
        return code or ""
    return "%s-%s" % (code[:4], code[4:])


def gen_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))


def gen_password() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(PW_LEN))


# -------------------------------------------------------------------- 口令

def _plaintext() -> bool:
    return (os.environ.get("AG2_ACCOUNT_PLAINTEXT") or "").strip() not in ("", "0", "off", "false")


def hash_pw(pw: str) -> str:
    """pbkdf2_sha256。存哈希意味着运维只能重置、不能"读"出口令 —— 这是默认。

    嫌麻烦就设 AG2_ACCOUNT_PLAINTEXT=1 存明文（这是个几十人的私服，
    运维能直接告诉玩家口令确实方便，代价是 accounts.json 泄露即全丢）。
    """
    if _plaintext():
        return "plain$" + pw
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return "pbkdf2_sha256$%d$%s$%s" % (
        PBKDF2_ROUNDS,
        base64.b64encode(salt).decode(),
        base64.b64encode(dk).decode(),
    )


def check_pw(stored: str, pw: str) -> bool:
    if not stored:
        return False
    if stored.startswith("plain$"):
        return hmac.compare_digest(stored[6:], pw or "")
    try:
        algo, rounds, salt_b64, hash_b64 = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", (pw or "").encode("utf-8"),
            base64.b64decode(salt_b64), int(rounds))
        return hmac.compare_digest(base64.b64encode(dk).decode(), hash_b64)
    except (ValueError, TypeError):
        return False


# ------------------------------------------------------------------ 查询

def all_accounts() -> dict:
    with _lock:
        _load_locked()
        return json.loads(json.dumps(_state["accounts"], ensure_ascii=False))


def all_events(limit: int = 0) -> list:
    """最近的事件留痕（绑定 / 解绑 / 改口令 / 迁移…）。给后台看。

    limit=0 表示全给。事件是 append-only 的，`EVENTS_KEEP` 在上限处截断。
    """
    with _lock:
        _load_locked()
        evs = json.loads(json.dumps(_state["events"], ensure_ascii=False))
    return evs[-limit:] if limit and limit > 0 else evs


def lookup(code: str) -> dict:
    """账号码 -> 账号。接受未格式化的写法。"""
    code = normalize_code(code) or (code or "").strip().upper()
    if not code:
        return {}
    with _lock:
        _load_locked()
        return json.loads(json.dumps(_state["accounts"].get(code) or {}, ensure_ascii=False))


def account_of_device(devid: str) -> dict:
    if not devid or devid == LEGACY_DEVID:
        return {}
    with _lock:
        _load_locked()
        for code, acc in _state["accounts"].items():
            if devid in (acc.get("devices") or {}):
                return json.loads(json.dumps(acc, ensure_ascii=False))
    return {}


def account_of_key(key: str) -> dict:
    if not key:
        return {}
    with _lock:
        _load_locked()
        code = _state["alias"].get(key)
        if not code:
            return {}
        return json.loads(json.dumps(_state["accounts"].get(code) or {}, ensure_ascii=False))


def account_of_model(model: str) -> dict:
    """按机型找账号 —— **只有全库唯一时才返回**。

    存在同型号两个账号时返回空：那种情况猜错就是把玩家的请求路由到
    别人的存档上，宁可退回旧行为。
    """
    if not model:
        return {}
    with _lock:
        _load_locked()
        hits = [code for code, acc in _state["accounts"].items()
                if model in (acc.get("aliases") or [])]
    return lookup(hits[0]) if len(hits) == 1 else {}


def is_known_key(key: str) -> bool:
    """这个 key 在账号层认不认得 —— main.py 的建档闸门要用。"""
    if not key:
        return False
    with _lock:
        _load_locked()
        return key in _state["alias"]


def get(code: str) -> dict:
    """按账号码取账号（只读副本），找不到返回 {}。

    给 main.py 的 migration.* 用 —— 那边要做「账号码 + 口令」的校验，
    得有公开入口，不该直接摸 _lock / _state。
    """
    c = normalize_code(code or "")
    if not c:
        return {}
    with _lock:
        _load_locked()
        acc = _state["accounts"].get(c)
        return dict(acc) if acc else {}


def find_by_save_key(save_key: str) -> dict:
    """这份存档属于哪个账号（只读副本）。没有返回 {}。"""
    if not save_key:
        return {}
    with _lock:
        _load_locked()
        c = _state["alias"].get(save_key)
        if not c:
            return {}
        acc = _state["accounts"].get(c)
        return dict(acc) if acc else {}


# ------------------------------------------------------------------ 变更

def note_event(kind: str, **kw) -> None:
    """记一笔（调用方已在 _mutate 里，不再加锁落盘）。"""
    ev = dict(kw)
    ev["t"] = time.time()
    ev["kind"] = kind
    evs = _state.setdefault("events", [])
    evs.append(ev)
    if len(evs) > EVENTS_KEEP:
        del evs[:-EVENTS_KEEP]


def create(save_key, devids=(), aliases=(), model="", note="",
           ip="", ua="", password="", code=None, no_password=False) -> dict:
    """建一个账号。返回 {"code","password","ok","error"}。

    save_key 必须是这台设备**现在真正在用的**那份存档名（即
    device_key() 抽出来的那个）—— 不改名不复制，账号只是给它起了个
    可跨设备的名字。
    """
    def go():
        save_key_ = (save_key or "").strip()
        if not save_key_:
            return {"ok": False, "error": "存档 key 为空"}
        # 别名冲突检查：某个 key 已经属于别的账号时**报错，不静默合并**
        for k in set([save_key_] + list(aliases)):
            owner = _state["alias"].get(k)
            if owner:
                return {"ok": False,
                        "error": "存档 %r 已属于账号 %s" % (k, format_code(owner))}

        c = normalize_code(code) if code else ""
        if c and c in _state["accounts"]:
            return {"ok": False, "error": "账号码已存在"}
        for _ in range(16):
            if not c:
                c = gen_code()
            if c not in _state["accounts"]:
                break
        # ★ no_password=True：自动发给存档的账号不带口令，只认码。
        #   存**空串**而不是「空口令的哈希」—— check_pw("") 会直接
        #   返回 False（见上面 `if not stored: return False`），
        #   配合 _handle_migration 的「口令选填」正好是
        #   「不填就放行、填了才比」。玩家下次想加锁时用
        #   accounts.set_password() 补一个即可。
        pw = "" if no_password else (password or gen_password())
        now = time.time()
        devs = {}
        for d in devids:
            if d and d != LEGACY_DEVID:
                devs[d] = {"model": model, "label": model, "bound": now,
                           "by": "migrate", "ip": ip}
        acc = {
            "code": c,
            "pw": hash_pw(pw) if pw else "",
            "created": now,
            "created_by": "create",
            "save_key": save_key_,
            "aliases": sorted(set([save_key_] + list(aliases))),
            "devices": devs,
            "note": note,
            "disabled": False,
        }
        _state["accounts"][c] = acc
        for k in acc["aliases"]:
            _state["alias"][k] = c
        note_event("create", code=c, save_key=save_key_, ip=ip, ua=(ua or "")[:120])
        return {"ok": True, "code": c, "password": pw, "error": ""}

    return _mutate(go)


def bind_device(code, devid, model="", label="", ip="", ua="", by="login"):
    """把一台设备绑到账号。返回 (ok, message)。"""
    def go():
        c = normalize_code(code)
        acc = _state["accounts"].get(c) if c else None
        if not acc:
            return (False, "账号不存在")
        if acc.get("disabled"):
            return (False, "账号已停用")
        if not devid:
            return (False, "本机没有设备凭证（可能是旧版共用凭证），请重装客户端")
        if devid == LEGACY_DEVID:
            return (False, "本机用的是旧版共用凭证，绑定会把所有旧设备串在一起，"
                           "请先重装客户端")
        now = time.time()
        acc.setdefault("devices", {})[devid] = {
            "model": model, "label": label or model, "bound": now,
            "by": by, "ip": ip,
        }
        note_event("bind", code=c, devid=devid, ip=ip, ua=(ua or "")[:120], by=by)
        return (True, format_code(c))

    ok, msg = _mutate(go)
    return ok, msg


def unbind_device(devid) -> tuple:
    def go():
        if not devid:
            return (False, "没有设备凭证")
        for code, acc in _state["accounts"].items():
            if devid in (acc.get("devices") or {}):
                del acc["devices"][devid]
                note_event("unbind", code=code, devid=devid)
                return (True, format_code(code))
        return (False, "这台设备没有绑定账号")

    return _mutate(go)


def add_alias(code, key) -> tuple:
    """给账号登记一个别名 key。别人已经用了就拒绝。"""
    def go():
        c = normalize_code(code)
        acc = _state["accounts"].get(c) if c else None
        if not acc:
            return (False, "账号不存在")
        key = (key or "").strip()
        if not key:
            return (False, "key 为空")
        owner = _state["alias"].get(key)
        if owner and owner != c:
            return (False, "已被账号 %s 占用" % format_code(owner))
        _state["alias"][key] = c
        al = acc.setdefault("aliases", [])
        if key not in al:
            al.append(key)
            al.sort()
        return (True, "ok")

    return _mutate(go)


def remove_alias(code, key) -> tuple:
    def go():
        c = normalize_code(code)
        acc = _state["accounts"].get(c) if c else None
        if not acc:
            return (False, "账号不存在")
        key = (key or "").strip()
        if key == acc.get("save_key"):
            return (False, "不能移除账号自己的 save_key")
        _state["alias"].pop(key, None)
        al = acc.get("aliases") or []
        if key in al:
            al.remove(key)
        return (True, "ok")

    return _mutate(go)


def set_password(code, pw) -> tuple:
    def go():
        c = normalize_code(code)
        acc = _state["accounts"].get(c) if c else None
        if not acc:
            return (False, "账号不存在")
        if not pw or len(pw) < 6:
            return (False, "口令至少 6 个字符")
        acc["pw"] = hash_pw(pw)
        note_event("setpw", code=c)
        return (True, "ok")

    return _mutate(go)


def check_password(code, pw) -> bool:
    acc = account_by_code_exact(code)
    return bool(acc) and check_pw(acc.get("pw") or "", pw or "")


def account_by_code_exact(code) -> dict:
    c = normalize_code(code)
    if not c:
        return {}
    with _lock:
        _load_locked()
        return dict(_state["accounts"].get(c) or {})


# ------------------------------------------------------------------ 核心

def resolve(raw_key: str, devid: str = "", model: str = "") -> str:
    """设备 key -> 存档 key。**任何一步不确定就返回 raw_key（旧的自己）。**

    main.py 的 _slot() 调它。判定顺序：

      1. devid 有账号，且机型对得上   -> 账号的 save_key
      2. raw_key 在别名表里           -> 账号的 save_key
      3. 都不中                       -> raw_key 原样

    第 3 步故意不猜：宁可退回加账号之前的行为，也不能把请求路由到别人的
    存档上。

    机型闸门（第 1 步里的条件）为什么必要：ip_control 的租约一个 IP 只存
    一个 devid、后写覆盖先写，一个 NAT 出口后面两台手机会来回翻。要求
    「请求 UA 抽出的机型 == 该 devid 在册机型」能挡掉绝大多数串台。
    """
    if not raw_key:
        return raw_key
    try:
        with _lock:
            _load_locked()

            # ★ 2026-11-14 v2：设备 -> 8 位码存档（最高优先）
            #   描述：设备 key 认领存档；认领后默认读这份，直到转移。
            if devid and devid != LEGACY_DEVID:
                _dev = (_state.get("devices") or {}).get(devid) or {}
                _code = _dev.get("save_code") or ""
                if _code and _code in (_state.get("saves") or {}):
                    return _code

            # 1. 设备凭证 -> 账号（带机型闸门）
            if devid and devid != LEGACY_DEVID:
                for acc in _state["accounts"].values():
                    dev = (acc.get("devices") or {}).get(devid)
                    if not dev:
                        continue
                    dev_model = (dev.get("model") or "").strip()
                    req_model = (model or "").strip()
                    if req_model and dev_model and req_model != dev_model:
                        break          # 机型对不上：不用这个账号，往下走
                    return acc.get("save_key") or raw_key

            # 2. 别名表（★ 2026-11-14：有设备凭证时跳过）
            #    原来别名表（型号→账号）会先命中，把请求钉回型号存档，
            #    第 3 步的「按设备凭证独立」永远走不到。有 devid 就让
            #    凭证优先——这是用户要的「同型号两台设备各自独立」。
            #    账号绑定（第 1 步）仍然优先，跨设备共享照常能用。
            if not (devid and devid != LEGACY_DEVID):
                code = _state["alias"].get(raw_key)
                if code:
                    acc = _state["accounts"].get(code) or {}
                    return acc.get("save_key") or raw_key

        # 3. 有设备凭证 → 每台设备独立存档
        #    ★ 2026-11-14 用户要求：避免同型号设备共享存档。
        #    原来返回 raw_key（UA 机型名），两台同型号手机读同一份存档。
        #    现在有 devid 就按它独立；没有凭证（浏览器/脚本）才回退型号。
        if devid and devid != LEGACY_DEVID:
            return "dev_" + devid
        return raw_key
    except Exception as exc:                       # 绝不能让 /api 挂在这上面
        print("[acct] resolve 异常 %r key=%r devid=%r" % (exc, raw_key, devid),
              flush=True)
        return raw_key


def stats() -> dict:
    with _lock:
        _load_locked()
        return {
            "mode": enabled(),
            "store": STORE,
            "accounts": len(_state["accounts"]),
            "aliases": len(_state["alias"]),
            "devices": sum(len(a.get("devices") or {})
                           for a in _state["accounts"].values()),
            "events": len(_state.get("events") or []),
        }


# ================================================== 存档系统 2.0（2026-11-14）
#
# 用户拍板的新规则（见「账号与存档.txt」）：
#   * 存档主键 = 8 位码（不是机型名），物理文件 user_states/<8位码>.json
#   * 设备 key 认领存档；设备首次认领时生成 8 位码
#   * 账号 id = 第一个认领设备的 key 最后 8 位
#   * 1 账号 <-> 1 存档 <-> 1 设备 key（认领到新设备 = 转移）
#   * 昵称（userBase.name）用于搜索玩家
#
SAVE_ALPHABET = ALPHABET   # 必须和 normalize_code 兼容：不含 I/L/O/U


def get_save(code: str) -> dict:
    """按 8 位码取存档条目（副本）。"""
    if not code:
        return {}
    with _lock:
        _load_locked()
        row = (_state.get("saves") or {}).get(code) or {}
        return dict(row)


def save_of_device(devid: str) -> str:
    """设备当前认领的 8 位码；没有返回 ""。"""
    if not devid or devid == LEGACY_DEVID:
        return ""
    with _lock:
        _load_locked()
        dev = (_state.get("devices") or {}).get(devid) or {}
        code = dev.get("save_code") or ""
        return code if code in (_state.get("saves") or {}) else ""


def _ensure_save_locked(devid: str, model: str, nickname: str) -> dict:
    """持锁版：设备认领存档（幂等）。"""
    saves = _state.setdefault("saves", {})
    devs = _state.setdefault("devices", {})
    dev = devs.setdefault(devid, {})
    code = dev.get("save_code")
    if code and code in saves:
        saves[code]["last_seen"] = time.time()
        return dict(saves[code])
    new_code = None
    for _ in range(200):
        c = "".join(secrets.choice(SAVE_ALPHABET) for _ in range(8))
        if c not in saves:
            new_code = c
            break
    if not new_code:
        raise RuntimeError("ensure_save: 没有可用的 8 位码")
    acct_id = devid[-8:]                      # ★ 账号 id = 设备 key 末 8 位
    row = {
        "code": new_code,
        "physical": new_code + ".json",
        "owner_devid": devid,
        "account_id": acct_id,
        "nickname": nickname or "",
        "pw": "",
        "created": time.time(),
        "last_seen": time.time(),
        "legacy_code": "",
        "legacy_save_key": "",
        "devices_all": [devid],
    }
    saves[new_code] = row
    dev["save_code"] = new_code
    dev.setdefault("first_seen", time.time())
    if model:
        dev.setdefault("model", model)
    note_event("ensure_save", code=new_code, devid=devid, model=model)
    print("[save] 新认领 %s <- 设备 %s (账号id %s)" % (new_code, devid, acct_id),
          flush=True)
    return dict(row)


def ensure_save(devid: str, model: str = "", nickname: str = "") -> dict:
    """设备认领存档（幂等）。已认领原样返回，未认领生成 8 位码。"""
    if not devid or devid == LEGACY_DEVID:
        return {}
    return _mutate(lambda: _ensure_save_locked(devid, model, nickname))


def bind_save(devid: str, code: str, pw: str = "", ip: str = "",
              ua: str = "") -> tuple:
    """存档登录：校验 8 位码 + 密码，1:1 转移。返回 (ok, msg)。"""
    if not devid or devid == LEGACY_DEVID:
        return False, "无设备凭证"
    code = normalize_code(code)
    with _lock:
        _load_locked(force=True)
        saves = _state.get("saves") or {}
        save = saves.get(code)
        if not save:
            print("[save] bind_save 未命中 code=%r saves=%d 个 样例=%r STORE=%r"
                  % (code, len(saves), list(saves.keys())[:3], STORE), flush=True)
            return False, "存档不存在"
        stored = save.get("pw") or ""
        if stored and pw and not check_pw(stored, pw):
            return False, "口令不对"

    def _do():
        saves = _state.setdefault("saves", {})
        devs = _state.setdefault("devices", {})
        save = saves[code]
        old = save.get("owner_devid") or ""
        if old and old != devid:
            old_dev = devs.get(old)
            if old_dev and old_dev.get("save_code") == code:
                old_dev["save_code"] = ""     # ★ 1:1：旧设备失去默认存档
        dev = devs.setdefault(devid, {})
        dev["save_code"] = code
        dev.setdefault("first_seen", time.time())
        save["owner_devid"] = devid
        save["last_seen"] = time.time()
        if not save.get("account_id"):
            save["account_id"] = devid[-8:]
        # ★ 2026-11-14 用户要求「关联后密码失效，每次关联都要重新设置」：
        #   一次性密码。清掉后 main._handle_migration 会拒绝空密码的关联请求，
        #   玩家必须先走「账号管理 → 发行密码」重新设置。
        save["pw"] = ""
        note_event("bind_save", code=code, devid=devid, ip=ip, ua=ua)
        return True, "ok"

    return _mutate(_do)


def set_save_password(code: str, pw: str) -> tuple:
    """v2：给 8 位码存档设置密码（「账号管理 → 发行密码」）。返回 (ok, msg)。

    ★ 2026-11-14：客户端点「发行数据关联密码」的 OK 后发的 method 是
      `migration.user.setting`（t.smali: ParrotUserMigrationApply ->
      "migration.user.setting"，响应 DTO 是 ParrotUserMigrationApplyResponse，
      形状 {"user":{"token":...}}）。

      原来的 set_password() 只认 accounts 表（v1 旧账号码），而 8 位码存在
      saves 表里 —— 直接调它永远返回「账号不存在」，玩家设完密码去「输入密码」
      登录时必然失败。所以单独开这个入口，写 saves[code]["pw"]。

      bind_save 的校验读的就是 saves[code]["pw"]，两边天然一致。
      口令规则同 set_password：至少 6 位（客户端限制 8~16，这里放宽兼容）。
    """
    c = normalize_code(code)
    if not c or not pw:
        return False, "参数不完整"
    if len(pw) < 6:
        return False, "口令至少 6 个字符"

    def _do():
        row = (_state.get("saves") or {}).get(c)
        if not row:
            return False, "存档不存在"
        row["pw"] = hash_pw(pw)
        note_event("setpw_save", code=c)
        return True, "ok"

    return _mutate(_do)


def set_nickname(code: str, nickname: str) -> bool:
    """同步昵称（从存档 userBase.name 读出来后调用）。"""
    if not code or not nickname:
        return False

    def _do():
        row = (_state.get("saves") or {}).get(code)
        if not row:
            return False
        row["nickname"] = nickname
        return True

    return _mutate(_do)


def touch_save(code: str, min_interval: float = 60.0) -> None:
    """刷新 last_seen（30 天清理依据）。

    ★ 2026-11-14：加节流。这个函数现在挂在每次 /api 请求的账号解析路径上
      （main._resolve_key），不节流的话每个请求都会重写一遍 accounts.json
      （33 KB）—— 一局游戏几百个请求，磁盘受不了。
      同一个存档 min_interval 秒内只写一次；60 秒的精度对「最后登录」
      显示完全够用。
    """
    if not code:
        return
    now = time.time()
    if now - _TOUCH_AT.get(code, 0.0) < min_interval:
        return
    _TOUCH_AT[code] = now

    def _do():
        row = (_state.get("saves") or {}).get(code)
        if row:
            row["last_seen"] = now

    try:
        _mutate(_do)
    except Exception:
        pass


def search_players(query: str, limit: int = 20) -> list:
    """按账号 id 或昵称搜索玩家（描述：唯二渠道）。"""
    q = (query or "").strip().lower()
    if not q:
        return []
    with _lock:
        _load_locked()
        out = []
        for code, row in (_state.get("saves") or {}).items():
            aid = str(row.get("account_id") or "")
            nick = str(row.get("nickname") or "")
            if q in aid.lower() or q in nick.lower():
                out.append({
                    "code": code,
                    "account_id": aid,
                    "nickname": nick,
                    "last_seen": row.get("last_seen"),
                })
            if len(out) >= limit:
                break
        return out
