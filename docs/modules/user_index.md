# `user_index.py`

**作用**：user_id ↔ 存档 key 索引

> user_id -> 存档 key 的索引 —— 联机「看别人的资料」用的反查表。

| 项 | 值 |
|---|---|
| 规模 | 196 行 / 6.6 KB |
| 依赖模块 | 无 |
| 被依赖 | `main`, `pvp_handlers`, `room_handlers` |

## 公开函数（6 个）

`lookup`, `user_id_of`, `save_key_taken`, `all_pairs`, `remember`, `rebuild`

## 模块说明（源码 docstring）

```
user_id -> 存档 key 的索引 —— 联机「看别人的资料」用的反查表。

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
```

## 要点与坑

- **两份映射**：`by_user_id`（user_id → save_key，查别人用）、`by_save_key`（save_key → account_id）。
- ⚠️ `by_save_key` 存的是 **account_id**，不是 user_id。
- mtime 感知：两个 uvicorn 进程之间能互相看见写入。
- `remember()` 在 `_lock` 外面调 `_load()`（Lock 不可重入，套着写会死锁）。
