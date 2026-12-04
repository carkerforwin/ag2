# `accounts.py`

**作用**：账号与存档体系（8 位码、设备凭证、1:1 转移）

> 玩家账号 —— 一组设备共享一份存档。

| 项 | 值 |
|---|---|
| 规模 | 783 行 / 27.9 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（35 个）

`enabled`, `normalize_code`, `format_code`, `gen_code`, `gen_password`, `hash_pw`, `check_pw`, `all_accounts`, `all_events`, `lookup`, `account_of_device`, `account_of_key`, `account_of_model`, `is_known_key`, `get`, `find_by_save_key`, `note_event`, `create`, `bind_device`, `unbind_device`, `add_alias`, `remove_alias`, `set_password`, `check_password`, `account_by_code_exact`, `resolve`, `stats`, `get_save`, `save_of_device`, `ensure_save`
 … 共 35 个

## 模块说明（源码 docstring）

```
玩家账号 —— 一组设备共享一份存档。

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
```

## 要点与坑

- **v2 规则**（用户拍板，见 docs/账号与存档.txt 系列的实现）：
-   存档主键 = 8 位码（`user_states/<8位码>.json`），设备首次认领时生成
-   账号 id = **第一个**认领设备的 key 末 8 位，**生成后终身不变**
-   1 账号 ↔ 1 存档 ↔ 1 设备 key（认领到新设备 = 转移）
- **resolve() 优先级**：① devid 的 save_code → ② 绑定 v1 账号且机型一致 → ③ 别名表 → ④ `dev_<devid>` / raw_key。
- `bind_save()` 是一次性密码：绑定成功后清空 `pw`，下次要重新发行。
- ⚠️ `_ensure_save_locked()` 里 `acct_id = devid[-8:]` 只对**全新存档**正确；已固化 account_id 的存档不能被重算（2026-11-30 修过 N53E6Y5Q 撞号）。
