# `mem_tune.py`

**作用**：进程内存调优（Windows 专用）

> 给本进程提优先级 + 设工作集下限，从进程内部调。

| 项 | 值 |
|---|---|
| 规模 | 160 行 / 6.0 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（2 个）

`apply`, `report`

## 模块说明（源码 docstring）

```
给本进程提优先级 + 设工作集下限，从进程内部调。

为什么是"自己调"而不是外部脚本
-------------------------------
外部脚本要 OpenProcess 打开服务端进程，那需要 PROCESS_SET_INFORMATION 和
PROCESS_SET_QUOTA 两个访问权 —— 非提权一律 err 5（实测：tune_server.ps1 报
"setpriority=False (err 5)"）。而 GetCurrentProcess() 返回的是伪句柄，天然带
全套访问权，进程内调用不需要任何提权，也不受"服务端是哪个用户起的"影响。

PID 每次重启都变，进程内调还有个好处：设置跟着进程走，不用外部再找一遍。

关于"锁定"的实话
----------------
QUOTA_LIMITS_HARDWS_MIN_ENABLE 是**建议性**的。它让内存管理器尽量保住这个
下限，但物理内存真不够时仍会回收。真正的硬锁要 SeLockMemoryPrivilege
（组策略）+ 逐页 VirtualLock，最多只能锁住物理内存的一小部分，不适合常驻
服务。

而且要清楚：设下限**不会**让服务端用得更多，只是保证它保住已经要到的。
服务端每个监听进程实际用 400~500 MB，下限设在那个之上是为了让 /api 的
131 MB 峰值渲染、24 万条 blob 索引遍历这类尖峰不把它挤出去。

实测坑
------
max 必须给 (SIZE_T)-1。给 0 会返回 ERROR_INVALID_PARAMETER(87) —— 文档要求
max >= min，min=2048MB / max=0 直接被拒。

用法
----
    import mem_tune
    mem_tune.apply()                 # 默认 High + 2048 MB 下限
    mem_tune.apply(min_mb=4096)
    mem_tune.apply(priority="ABOVE_NORMAL")

环境变量 AG2_MEM_MIN_MB / AG2_MEM_PRIORITY 可覆盖，设 0 则跳过对应项 ——
不用改代码就能调，也方便"先关掉看看是不是它引起的"。
```

## 要点与坑

- **Windows 专用**：ctypes.WinDLL 提优先级 + 设工作集下限（默认 2048 MB）。
- Linux 上调用会失败，但 main.py 有 try/except，不影响服务。
- 环境变量 `AG2_MEM_PRIORITY` / `AG2_MEM_MIN_MB` 可覆盖。
