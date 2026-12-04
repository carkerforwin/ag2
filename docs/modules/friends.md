# `friends.py`

**作用**：关注 / 好友关系表

> 关注关系表 —— 联机好友系统的数据层。

| 项 | 值 |
|---|---|
| 规模 | 249 行 / 7.3 KB |
| 依赖模块 | 无 |
| 被依赖 | `main`, `menu_handlers`, `room_handlers` |

## 公开函数（13 个）

`follows_of`, `followers_of`, `favorites_of`, `status_between`, `is_favorite`, `count_of`, `follow`, `unfollow`, `remove_follower`, `set_favorite`, `seen_count`, `set_seen`, `rebuild_from`

## 模块说明（源码 docstring）

```
关注关系表 —— 联机好友系统的数据层。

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
```

## 要点与坑

- 关注关系全局表。`rebuild_from()` 按存档里遗留的 `_friend_follows` 迁移。
