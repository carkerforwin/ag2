"""user_id -> 存档 key 的索引 —— 联机「看别人的资料」用的反查表。

为什么需要它
------------
单机时每份存档只服务自己，user_id 是什么无所谓（实测 11 份存档**全是同一个**
`1e1e54502f101879e8da6c93854ee8fb`，因为都从同一份模板克隆）。联机就不行了：

    profileGet{user_id}      客户端带别人的 user_id 来查资料
    OtherProfileWindow       要显示对方的昵称 / 签名 / 等级

服务端拿到一个 user_id，必须能回答「这是哪份存档」。存档文件名是设备名
（23078RKD5C.json 之类），和 user_id 没有任何推导关系，所以要一张表。

设计要点
--------
* **mtime 感知**：服务器跑两个 uvicorn（v4/v6），进程 A 写的索引进程 B 必须
  能看见。`devices.py` / `ip_control.py` 是一次性 `_load()`，那个已知 bug
  （进程间看不见对方写的租约）不能在这里重演 —— 见 `accounts.py` 的做法。

* **反查失败返回空串**，不抛异常。这条路径在每次 profileGet 上，不能因为
  索引文件损坏就把请求打挂。

* **两份映射**：
      by_user_id   user_id  -> save_key    （查别人时用）
      by_save_key  save_key -> user_id     （存档落盘时登记、查重号时用）
"""

import json
import os
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX_FILE = os.environ.get("AG2_USER_INDEX", os.path.join(HERE, "user_index.json"))

_lock = threading.Lock()
_cache = {"data": None, "mtime": None}


def _empty() -> dict:
    return {
        "version": 1,
        "updated": 0,
        "by_user_id": {},
        "by_save_key": {},
    }


def _load() -> dict:
    """读索引；文件变了（mtime 不同）就重读。任何异常都退化成空索引。"""
    try:
        mtime = os.path.getmtime(INDEX_FILE)
    except OSError:
        return _empty()
    with _lock:
        if _cache["mtime"] == mtime and _cache["data"] is not None:
            return _cache["data"]
        try:
            with open(INDEX_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                d = _empty()
        except (OSError, json.JSONDecodeError):
            d = _empty()
        d.setdefault("by_user_id", {})
        d.setdefault("by_save_key", {})
        _cache["data"] = d
        _cache["mtime"] = mtime
        return d


def lookup(user_id: str) -> str:
    """user_id -> save_key。查不到（或参数为空）返回空串。"""
    if not user_id or not isinstance(user_id, str):
        return ""
    try:
        return (_load().get("by_user_id") or {}).get(user_id) or ""
    except Exception:
        return ""


def user_id_of(save_key: str) -> str:
    """save_key -> user_id。查不到返回空串。"""
    if not save_key or not isinstance(save_key, str):
        return ""
    try:
        return (_load().get("by_save_key") or {}).get(save_key) or ""
    except Exception:
        return ""


def save_key_taken(save_key: str) -> bool:
    return bool(user_id_of(save_key))


def all_pairs():
    """[(user_id, save_key), ...] —— 按昵称搜人时要遍历所有玩家。"""
    try:
        return list((_load().get("by_user_id") or {}).items())
    except Exception:
        return []


def remember(save_key: str, user_id: str) -> bool:
    """登记一条映射并写盘。返回是否真的写了。

    同一 save_key 换 user_id 时会清掉旧的反向条目，避免 by_user_id 里
    留着一个指向已经不存在的 id 的死人条目。

    ★ _load() 必须在 _lock **外面**调 —— 它自己也要拿这把锁，而
      threading.Lock 不可重入，套着写就是死锁（ip_control.gate() 踩过同一个坑）。
      拿到副本后在锁内改、写盘，最后让缓存失效，下次读回最新的。
    """
    if not save_key or not user_id:
        return False
    cur = _load()                      # ← 锁外
    with _lock:
        d = json.loads(json.dumps(cur))    # 改副本，别动缓存里那份
        d.setdefault("by_user_id", {})
        d.setdefault("by_save_key", {})
        old = d["by_save_key"].get(save_key)
        if old and old != user_id:
            d["by_user_id"].pop(old, None)
        d["by_user_id"][user_id] = save_key
        d["by_save_key"][save_key] = user_id
        d["updated"] = int(time.time())
        tmp = INDEX_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, INDEX_FILE)
        except OSError as exc:
            print(f"[uidx] 写索引失败: {exc!r}", flush=True)
            return False
        _cache["mtime"] = None      # 强制下次重读（另一个进程可能也写了）
        return True


def rebuild(state_dir: str, verbose: bool = False) -> dict:
    """扫描 state_dir 下所有存档，按 userBase.user_id 重建索引。

    每个存档 5 MB 左右，扫描是冷路径（建表 / 手工修完调用），
    不放在每次请求上。
    """
    by_uid = {}
    by_key = {}
    dup = []
    n = 0
    try:
        names = sorted(os.listdir(state_dir))
    except OSError as exc:
        print(f"[uidx] 扫不了 {state_dir}: {exc!r}", flush=True)
        return _empty()
    for fn in names:
        if not fn.endswith(".json") or ".before_" in fn:
            continue
        key = fn[:-5]
        try:
            with open(os.path.join(state_dir, fn), "r", encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        ub = d.get("userBase") if isinstance(d, dict) else None
        uid = ub.get("user_id") if isinstance(ub, dict) else None
        if not uid:
            continue
        n += 1
        if uid in by_uid and by_uid[uid] != key:
            dup.append((uid, by_uid[uid], key))
        by_uid[uid] = key
        by_key[key] = uid
    out = {
        "version": 1,
        "updated": int(time.time()),
        "by_user_id": by_uid,
        "by_save_key": by_key,
    }
    tmp = INDEX_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, INDEX_FILE)
    with _lock:
        _cache["data"] = out
        _cache["mtime"] = None
    if verbose:
        print(f"[uidx] 重建完成：{n} 份存档 / {len(by_uid)} 个 user_id")
        for uid, a, b in dup:
            print(f"[uidx] ★ 重号 {uid}: {a} 与 {b}")
    return out


if __name__ == "__main__":
    import sys
    sd = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "user_states")
    rebuild(sd, verbose=True)
