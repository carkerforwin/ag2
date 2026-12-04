"""给本进程提优先级 + 设工作集下限，从进程内部调。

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
"""
import ctypes
import os

# SetPriorityClass
NORMAL_PRIORITY_CLASS = 0x00000020
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
HIGH_PRIORITY_CLASS = 0x00000080

# SetProcessWorkingSetSizeEx
QUOTA_LIMITS_HARDWS_MIN_ENABLE = 0x00000001

_PRIORITY = {
    "NORMAL": NORMAL_PRIORITY_CLASS,
    "ABOVE_NORMAL": ABOVE_NORMAL_PRIORITY_CLASS,
    "HIGH": HIGH_PRIORITY_CLASS,
}

_applied = None


def apply(min_mb=None, priority=None, quiet=False):
    """返回 (ok, 说明)。任何一步失败都不抛 —— 内存调优不该让服务端起不来。"""
    global _applied

    if os.name != "nt":
        return False, "非 Windows，跳过"

    if min_mb is None:
        try:
            min_mb = int(os.environ.get("AG2_MEM_MIN_MB", "2048"))
        except ValueError:
            min_mb = 2048
    if priority is None:
        priority = os.environ.get("AG2_MEM_PRIORITY", "HIGH").upper()

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except OSError as exc:
        return False, "kernel32 打不开: %r" % exc

    k32.GetCurrentProcess.restype = ctypes.c_void_p
    k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k32.SetPriorityClass.restype = ctypes.c_int
    k32.SetProcessWorkingSetSizeEx.argtypes = [
        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_uint]
    k32.SetProcessWorkingSetSizeEx.restype = ctypes.c_int

    h = k32.GetCurrentProcess()
    notes = []

    # ---- 优先级 ----
    if priority in ("0", "OFF", "NONE"):
        notes.append("优先级: 跳过")
    elif priority not in _PRIORITY:
        notes.append("优先级: 未知值 %r，跳过" % priority)
    else:
        if k32.SetPriorityClass(h, _PRIORITY[priority]):
            notes.append("优先级: %s" % priority)
        else:
            notes.append("优先级: 失败 err %d" % ctypes.get_last_error())

    # ---- 工作集下限 ----
    if min_mb <= 0:
        notes.append("工作集下限: 跳过")
    else:
        floor = min_mb * 1024 * 1024
        # max 必须用 (SIZE_T)-1 表示"不设上限"。给 0 不行：文档要求 max >= min，
        # 实测 min=2048MB / max=0 直接返回 ERROR_INVALID_PARAMETER(87)。
        # 不设上限是对的 —— 上限只会跟 /api 的 131 MB 峰值渲染打架，我们只要地板。
        unlimited = ctypes.c_size_t(-1).value
        if k32.SetProcessWorkingSetSizeEx(
                h, ctypes.c_size_t(floor), ctypes.c_size_t(unlimited),
                QUOTA_LIMITS_HARDWS_MIN_ENABLE):
            notes.append("工作集下限: %d MB" % min_mb)
        else:
            notes.append("工作集下限: 失败 err %d" % ctypes.get_last_error())

    _applied = notes
    msg = " | ".join(notes)
    if not quiet:
        print("[mem] %s" % msg, flush=True)
    return True, msg


def report():
    """回读当前状态，确认设置真的生效了。"""
    if os.name != "nt":
        return {}
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    k32.GetPriorityClass.argtypes = [ctypes.c_void_p]
    k32.GetPriorityClass.restype = ctypes.c_uint
    name = {0x20: "Normal", 0x8000: "AboveNormal", 0x80: "High"}.get(
        k32.GetPriorityClass(k32.GetCurrentProcess()), "?")
    out = {"priority": name, "applied": _applied}

    class PMC(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_uint), ("PageFaultCount", ctypes.c_uint),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]
    try:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        c = PMC()
        c.cb = ctypes.sizeof(PMC)
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(),
                                      ctypes.byref(c), c.cb):
            out["working_set_mb"] = c.WorkingSetSize // (1024 * 1024)
            out["peak_mb"] = c.PeakWorkingSetSize // (1024 * 1024)
    except Exception:
        pass
    return out


if __name__ == "__main__":
    apply()
    print(report())
