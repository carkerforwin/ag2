"""关注关系表 —— 联机好友系统的数据层。

为什么是全局一张表，而不是各存各的
----------------------------------
客户端要的东西是**双向**的：

    friendList -> { follows[], followers[] }
                              ↑ 我关注的人  ↑ 关注我的人

`followers` 没法从「自己的存档」里读出来 —— 那是**别人**写下的记录。
原来 menu_handlers 把 follows/followers 两份列表都存在自己的 overlay 里：
A 关注 B 时只往 A 的列表塞了一个 id，B 那边什么都没变，于是 B 的 followers
永远是空的，而且 A 看到的 B 只有个孤零零的 uid、没有名字。

所以关系放全局表，按**有向图**存一份就够了：

    follows["<A>"] = ["<B>", "<C>"]     A 关注了 B、C

    follows_of(A)  = follows[A]
    followers_of(B) = { X : B in follows[X] }   ← 反查

状态由两两关系推出来，不单独存（FriendStatus，dump.cs:810547）：

    互关          FRIEND   = 0
    只有我关注他   FOLLOW   = 1
    只有他关注我   FOLLOWER = 2
    都没有        UNRELATED = 3

favorites 是「特别关注」，每人一个集合，和 follows 独立。

和 user_index.py 一样：**mtime 感知**（两个 uvicorn 进程要能看见对方写的），
且**绝不在持锁时调用会再拿锁的函数**（threading.Lock 不可重入）。
"""

import json
import os
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.environ.get("AG2_FRIENDS_DB", os.path.join(HERE, "friends.json"))

# FriendStatus (dump.cs:810547)
FRIEND = 0
FOLLOW = 1
FOLLOWER = 2
UNRELATED = 3

# friendList 回复里的上限。原版是 50（见 FriendListResponseDto 的
# follow_limit/follower_limit），先照抄。
LIMIT = 50

_lock = threading.Lock()
_cache = {"data": None, "mtime": None}


def _empty() -> dict:
    return {"version": 1, "updated": 0, "follows": {}, "favorites": {},
            "seen": {}}


def _load() -> dict:
    """读关系表；文件变了就重读。任何异常退化成空表（联机不该因为
    一个坏掉的 json 把请求打挂）。"""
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
        d.setdefault("follows", {})
        d.setdefault("favorites", {})
        d.setdefault("seen", {})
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
        print(f"[friend] 写关系表失败: {exc!r}", flush=True)
        return False
    with _lock:
        _cache["mtime"] = None          # 另一个进程可能也写了，强制重读
    return True


def _mutate(fn) -> bool:
    """读-改-写。fn(d) 在锁外跑，d 是副本。"""
    cur = _load()                       # ★ 锁外（_load 自己会拿锁）
    d = json.loads(json.dumps(cur))
    d.setdefault("follows", {})
    d.setdefault("favorites", {})
    fn(d)
    return _write(d)


# --------------------------------------------------------------- 查询

def follows_of(uid: str):
    if not uid:
        return []
    return list((_load().get("follows") or {}).get(uid) or [])


def followers_of(uid: str):
    """谁关注了我 —— 反查整张表。玩家数量少，够用。"""
    if not uid:
        return []
    out = []
    for src, targets in (_load().get("follows") or {}).items():
        if isinstance(targets, list) and uid in targets:
            out.append(src)
    return out


def favorites_of(uid: str):
    if not uid:
        return []
    return list((_load().get("favorites") or {}).get(uid) or [])


def status_between(me: str, other: str) -> int:
    """FriendStatus。"""
    if not me or not other or me == other:
        return UNRELATED
    i_follow = other in follows_of(me)
    they_follow = me in follows_of(other)
    if i_follow and they_follow:
        return FRIEND
    if i_follow:
        return FOLLOW
    if they_follow:
        return FOLLOWER
    return UNRELATED


def is_favorite(me: str, other: str) -> bool:
    return bool(other) and other in favorites_of(me)


def count_of(uid: str) -> int:
    """friendCount 用 —— 关注我的人数（原版语义按 followers 算）。"""
    return len(followers_of(uid))


# --------------------------------------------------------------- 修改

def follow(me: str, other: str) -> bool:
    if not me or not other or me == other:
        return False

    def _do(d):
        lst = d["follows"].setdefault(me, [])
        if other not in lst:
            lst.append(other)
    return _mutate(_do)


def unfollow(me: str, other: str) -> bool:
    if not me or not other:
        return False

    def _do(d):
        lst = d["follows"].get(me)
        if isinstance(lst, list) and other in lst:
            lst.remove(other)
    return _mutate(_do)


def remove_follower(me: str, other: str) -> bool:
    """把「关注我的人」从我这边移除 —— 对应 FriendRemoveMode.FOLLOWER。

    关系是 other -> me，所以要动 other 的 follows 列表。
    """
    return unfollow(other, me)


def set_favorite(me: str, other: str, on: bool) -> bool:
    if not me or not other:
        return False

    def _do(d):
        lst = d["favorites"].setdefault(me, [])
        if on and other not in lst:
            lst.append(other)
        elif not on and other in lst:
            lst.remove(other)
    return _mutate(_do)


# ------------------------------------------------------- 好友红点的「已读」
#
# 客户端主页好友入口的红点判据只有一个：friendCount.count > 0
# （实测：把 count 归零，整个入口+红点一起消失）。
# 客户端在打开好友页后**不会**发任何「标记已读」请求，所以只在服务端
# 记录「上次看过时有多少个关注者」——打开好友列表（friendList）就算看过。
# 只有出现**新的**关注者时 count 才会重新变成非 0，红点才会再亮。

def seen_count(uid: str) -> int:
    if not uid:
        return 0
    try:
        return int((_load().get("seen") or {}).get(uid) or 0)
    except (TypeError, ValueError):
        return 0


def set_seen(uid: str, n: int) -> bool:
    if not uid:
        return False
    if seen_count(uid) >= int(n):
        return True                      # 不必每次打开好友页都写盘

    def _do(d):
        d.setdefault("seen", {})[uid] = int(n)
    return _mutate(_do)


def rebuild_from(states: dict) -> dict:
    """按各存档里遗留的 _friend_follows 迁移到全局表。

    states: {uid: [被关注者的 uid, ...]}
    """
    def _do(d):
        for uid, targets in states.items():
            if not uid:
                continue
            lst = d["follows"].setdefault(uid, [])
            for t in targets or []:
                if t and t not in lst:
                    lst.append(t)
    _mutate(_do)
    return _load()
