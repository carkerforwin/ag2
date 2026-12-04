"""玩家资料区 —— 联机时「看别人」的独立数据源。

为什么要单独划一块
------------------
资料原本只存在各自的存档里（user_states/<设备>.json 的 userBase）。单机没问题，
联机就难受了：

  · 查**一个人**的资料要把那份 **5 MB 存档整个读进来**解析 —— 好友列表 50 个人
    就是 250 MB 的解析量，而 profileGet 是每次打开资料页都会调的
  · 资料和存档耦合：改个昵称要动整份存档，还要落 5 MB 的盘
  · 那些存档里 99% 的字段（卡组、道具、剧情进度……）和「别人看到的我」无关

所以按 user_id 单独存一份，只放 profileGet / friendList 真正要的字段。

权威性
------
这里是**权威**：查别人一律读这份，不再去翻存档。
写入走 `put()`，由 main.py 在 userChangeName / userChangeMessage /
userChangeBirthday / photoUpdate / 建档时调用 —— 同时也会写回存档的 userBase，
让「读自己」那条路（客户端拿 userBase 显示顶部昵称）保持一致。

和 user_index.py / friends.py 一样：**mtime 感知**（两个 uvicorn 进程要能看见
对方写的），且**绝不在持锁时调用会再拿锁的函数**。
"""

import json
import os
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.environ.get("AG2_PROFILES_DB", os.path.join(HERE, "profiles.json"))

# profileGet 用得上的那些字段。其余一律不存 —— 存了就会有「谁是权威」的问题。
FIELDS = ("name", "message", "rank", "honor_id", "captain_birthday",
          "best_photo_id", "invitation_id", "grade_id")

_lock = threading.Lock()
_cache = {"data": None, "mtime": None}


def _empty() -> dict:
    return {"version": 1, "updated": 0, "profiles": {}}


def _load() -> dict:
    """读资料区；文件变了就重读。任何异常退化成空表。

    查不到不等于「这个人不存在」—— 调用方要自己判断要不要回退到存档。
    """
    try:
        mtime = os.path.getmtime(DB_FILE)
    except OSError:
        return _empty()
    with _lock:
        if _cache["mtime"] == mtime and _cache["data"] is not None:
            return _cache["data"]
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                d = _empty()
        except (OSError, json.JSONDecodeError):
            d = _empty()
        d.setdefault("profiles", {})
        _cache["data"] = d
        _cache["mtime"] = mtime
        return d


def _write(d: dict) -> bool:
    d["updated"] = int(time.time())
    tmp = DB_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, DB_FILE)
    except OSError as exc:
        print(f"[profile-db] 写资料区失败: {exc!r}", flush=True)
        return False
    with _lock:
        _cache["mtime"] = None          # 另一个进程可能也写了
    return True


def _mutate(fn) -> bool:
    cur = _load()                       # ★ 锁外（_load 自己会拿锁）
    d = json.loads(json.dumps(cur))
    d.setdefault("profiles", {})
    fn(d)
    return _write(d)


# --------------------------------------------------------------- 读

def get(uid: str):
    """按 user_id 取资料。没有就返回 None（调用方决定要不要回退存档）。"""
    if not uid:
        return None
    try:
        row = (_load().get("profiles") or {}).get(uid)
        return dict(row) if isinstance(row, dict) else None
    except Exception:
        return None


def all_profiles() -> dict:
    try:
        return dict(_load().get("profiles") or {})
    except Exception:
        return {}


def find_by_name(name: str):
    """按昵称找 user_id（friendSearch 用）。返回第一个命中的。

    ★ 2026-10-21 用户要求「好友搜索加一个账号昵称搜索」。
      搜索框现在两种输入都认：8 位账号码（accounts.normalize_code）走索引，
      否则走这里按昵称找。**必须查资料区而不是存档** —— 资料区是权威，
      玩家改名之后别人搜到的必须是新名字（profileGet 同样的道理）。

      匹配顺序：精确 → 前缀 → 包含，都不区分大小写。
      只返回第一个：FriendSearchResponseDto 只能装一个 user。
    """
    text = (name or "").strip()
    if not text:
        return ""
    rows = all_profiles()
    low = text.lower()

    # ★ 8 位账号码优先。profiles.json 里同时躺着 2026-10-16 之前的老
    #   32 位 md5 user_id（tools/user_id_to_code.py 迁移前的残留），
    #   那些在 user_index 里查不到存档，返回它们等于「搜到了但打不开」。
    def is_code(uid: str) -> bool:
        if len(uid) != 8:
            return False
        return all(c in "0123456789ABCDEFGHJKMNPQRSTVWXYZ" for c in uid)

    items = [(uid, row) for uid, row in rows.items() if isinstance(row, dict)]
    items.sort(key=lambda kv: 0 if is_code(kv[0]) else 1)

    # 1) 精确
    for uid, row in items:
        if (row.get("name") or "") == text:
            return uid
    # 2) 前缀
    for uid, row in items:
        if (row.get("name") or "").lower().startswith(low):
            return uid
    # 3) 包含
    for uid, row in items:
        if low in (row.get("name") or "").lower():
            return uid
    return ""


# --------------------------------------------------------------- 写

def put(uid: str, **fields) -> bool:
    """写入/更新一份资料。只接受 FIELDS 里的键，其余忽略。"""
    if not uid:
        return False
    clean = {k: v for k, v in fields.items() if k in FIELDS}

    def _do(d):
        row = d["profiles"].setdefault(uid, {})
        row.update(clean)
        row["updated"] = int(time.time())
    if not clean:
        return False
    return _mutate(_do)


def put_many(rows: dict) -> bool:
    """批量写入 {uid: {field: value}}（迁移用）。"""
    def _do(d):
        for uid, fields in (rows or {}).items():
            if not uid:
                continue
            clean = {k: v for k, v in (fields or {}).items() if k in FIELDS}
            if not clean:
                continue
            row = d["profiles"].setdefault(uid, {})
            row.update(clean)
            row["updated"] = int(time.time())
    return _mutate(_do)


def touch_login(uid: str) -> bool:
    """记一次登录时间 —— friendList 的 last_login 要它。"""
    if not uid:
        return False

    def _do(d):
        row = d["profiles"].setdefault(uid, {})
        row["last_login"] = int(time.time())
    return _mutate(_do)


def forget(uid: str) -> bool:
    if not uid:
        return False

    def _do(d):
        d["profiles"].pop(uid, None)
    return _mutate(_do)
