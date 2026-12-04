# `profiles.py`

**作用**：玩家资料区（联机看别人）

> 玩家资料区 —— 联机时「看别人」的独立数据源。

| 项 | 值 |
|---|---|
| 规模 | 207 行 / 6.7 KB |
| 依赖模块 | 无 |
| 被依赖 | `main`, `pvp_handlers`, `room_handlers` |

## 公开函数（7 个）

`get`, `all_profiles`, `find_by_name`, `put`, `put_many`, `touch_login`, `forget`

## 模块说明（源码 docstring）

```
玩家资料区 —— 联机时「看别人」的独立数据源。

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
```

## 要点与坑

- 联机时「看别人」的**权威数据源**，不再解 5 MB 存档。
- 任何改资料的地方（改名/签名/照片）都要调 `put()`，否则自己看到的和别人看到的不一致。
