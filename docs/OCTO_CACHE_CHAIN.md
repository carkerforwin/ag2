# Octo 缓存判定链（全反汇编实证）

> 2026-10-09 为「闹钟本地运行」排查得出。**每一行都有 RVA，没有推断。**
> 目的：解释「资源齐、服务端齐，客户端却不下载/下载被拒」。

## 一、服务端侧结论：完备，且从未被请求

| 项 | 状态 |
|---|---|
| `alarm_voice` / `alarm_snooze_voice` / `alarm_motion` / `alarmList` | ✅ 端到端 `/api` 实测 772 / 63 / 40 / 772 行，引用零悬空，`is_default` 齐全 |
| 835 个闹钟语音 blob | ✅ `blob_index` 全命中（`md5` / `hex('A'+obj)` / `objectName` 三形式各 835/835） |
| HTTP 交付 | ✅ 4 种 URL 形式全部 200 且字节数与 `size` 精确相等 |
| `urlFormat` | ✅ 已重写为 `http://ag2jp.xyz/v1/ab/{v}/{type}/{o}?generation={g}&alt=media` |
| **真实设备的 `/v1/32/` blob 请求** | **0 条**（`requests.jsonl` 全量扫描，排除 127.0.0.1） |

**→ 客户端在本地就失败了，网络层根本没走到。服务端不是瓶颈。**

## 二、`OctoBaseCaching`（Octo.Caching，dump.cs:337479）

```csharp
private Action OnWarmupCompleted;              // 0x10
private TimeSpan _expirationDelay;             // 0x18
private long _maximumAvailableDiskSpace;       // 0x20
private long _spaceOccupied;                   // 0x28
private Dictionary<string, Storage> _storageDictionary; // 0x30
private string _saveDirectory;                 // 0x40
private bool _isAutoDelete;                    // 0x50
private bool _isConstructing;                  // 0x51
private bool _needToRetrieve;                  // 0x52
```

### `.ctor(IOctoSettings settings, bool isAutoDelete)` @0x1F801B0

```asm
0x1F80224  mov w9, #0x40000000      ; ★ 0x40000000 = 1,073,741,824 = 1 GB（硬编码初值）
0x1F8022C  stp x8, x9, [x19, #0x18] ; _expirationDelay = 静态默认值 ; _maximumAvailableDiskSpace = 1GB
...
0x1F80278  mov w8, #0x101
0x1F80280  sturh w8, [x19, #0x51]   ; _isConstructing = 1 ; _needToRetrieve = 1
...
0x1F804B4  tbnz w20, #0, #0x1f804e0 ; isAutoDelete == true  → 保持 1 GB
0x1F804DC  stp x8, xzr, [x19, #0x18]; isAutoDelete == false → _maximumAvailableDiskSpace = 0
```

**★ 1 GB 上限只在 `isAutoDelete == true` 时生效；`false` 时是 0。**

### `IsCached(string bucket, string fileName, long size)` @0x1F83F88

```asm
0x1F83FAC  mov x22, x1                 ; x22 = bucket（★ 字典键是 bucket，不是 fileName）
0x1F83FD4  ldrb w8, [x19, #0x52]       ; _needToRetrieve
0x1F83FD8  cbz  w8, #0x1f83ff4
0x1F83FDC  bl   RetrieveDirectory(bucket)      ; 首次调用会同步扫描目录
0x1F84008  mov  x1, x22
0x1F84010  bl   Dictionary.TryGetValue(bucket) ; miss → 0x1F840C0 → return None(0)
0x1F84020  ldr  w22, [x0, #0x18]       ; storage.size
0x1F84028  cbz  w22, #0x1f840c0        ; size == 0 → return None(0)
0x1F8403C  cmp  x22, x21               ; storage.size vs 参数 size
0x1F84040  b.ne #0x1f840b8             ; 不等 → return Old(1)
0x1F8405C  bl   op_Equality(fileName, storage.FileName)
0x1F84060  tbz  w0, #0, #0x1f840b8     ; 不等 → return Old(1)
0x1F8409C  bl   op_LessThanOrEqual(_expirationDelay, <静态默认值>)
0x1F840A0  tbnz w0, #0, #0x1f840d8     ; ★ 成立 → return Latest(2)，跳过过期检查
0x1F840AC  ldr  x1, [x19, #0x18]
0x1F840B0  bl   IsExpired(_expirationDelay)
0x1F840B4  tbz  w0, #0, #0x1f840d8     ; 未过期 → Latest(2)
0x1F840B8  mov  w0, #1                 ; Old(1)
0x1F840E0  mov  w0, #2                 ; Latest(2)
0x1F840E4  strb wzr, [x8, #0x38]       ; storage.canAutoDelete = false
```

`CacheState = None(0) / Old(1) / Latest(2)`（dump.cs:337469）。

### `IsExpired(TimeSpan delay)` @0x1F8415C

```asm
0x1F841A4  ldr x20, [x20, #0x20]      ; this.date
0x1F841C4  bl  #0x2624920             ; ★ C# DateTime.get_Now() = 设备系统时钟
0x1F841D8  bl  #0x2625010             ; Now + delay
0x1F841E8  bl  op_LessThan(date, Now+delay)
```

**★ 用的是设备时钟，不是 `TimeInfo.get_Now()`（0x15E5900）、更不是服务端 `x-server-time`。**
**→ 服务端拨时间对缓存判定完全无效（此路已堵死）。**

### `set_ExpirationDelay(int value)` @0x1F80F60

```asm
0x1F80FB0  cbz w20, #0x1f80fdc        ; value == 0 → 置回静态默认值
0x1F80FB4  cbz w8,  #0x1f80fdc        ; _isAutoDelete == false → 同样置回默认
0x1F80FD0  bl  TimeSpan.FromSeconds(double)
0x1F80FD4  str x0, [x19, #0x18]       ; _expirationDelay = FromSeconds(value)
0x1F80FFC  str x9, [x19, #0x18]       ; （默认分支）_expirationDelay = 静态默认值
```

**语义**：`_expirationDelay == 0` → **永不过期（缓存恒有效）**；`> 0` → N 秒后过期。

## 三、`BookOccupied(long size)` @0x1F847A0

```asm
0x1F847B4  bl  AutoDelete(0)          ; 先尝试腾空间
0x1F847B8  ldr x8, [x19, #0x20]       ; _maximumAvailableDiskSpace
0x1F847BC  cmp x8, #1
0x1F847C0  b.lt #0x1f847ec            ; ★★ < 1 → 直接放行（0 = 无限制）
0x1F847C4  ldrb w9, [x19, #0x50]      ; _isAutoDelete
0x1F847C8  cbz  w9, #0x1f847d8        ; false → free = 0
0x1F847D0  sub  x8, x8, x9            ; free = max - _spaceOccupied
0x1F847DC  cmp  x8, x20
0x1F847E0  b.ge #0x1f847ec            ; free >= size → 放行，并 _spaceOccupied += size
0x1F847E4  mov  w0, wzr               ; 否则拒绝 → octo.io.storage_full
```

**当前设备**：`max = 1 GB`（⇒ ctor 收到 `isAutoDelete = true`），`_spaceOccupied ≈ 13 GB` ⇒ 恒拒，
**与设备实际空闲 103 GB 无关**（判定看的是这两个内部计数，不是真实磁盘）。

## 四、`PreDownload(string name, ...)` @0x21765C0

```asm
0x2176670  bl  Dictionary.TryGetValue(name)      ; ① 先用「资源名」查字典（快速路径）
0x2176698  b   #0x2176e68                        ; 命中 → 直接 Add（完成回调，不下载）
0x21766AC  blr [vtable+0x180](name)              ; 取 item
0x21766CC  str x0, [x21, #0x18]                  ; ← bucket  = GetBucket(item)
0x21766E8  str x0, [x21, #0x20]                  ; ← fileName = GetFileName(item)
0x2176700  ldrsw x3, [item+0x30]                 ; ← size
0x2176708  bl  IsCached(bucket, fileName, size)
```

**`bucket` 决定本地目录**，`fileName` 必须与目录里实际文件名一致（否则 `IsCached` 判 Old）。

### `GetDirectoryPath(string bucket)` @0x1F83498

```asm
0x1F83500  bl StringToHex(bucket)                 ; 整个 bucket 转 hex
0x1F8353C  bl String.get_Chars(len-1)             ; ★ 取 hex 串最后一个字符 = 桶字符
0x1F835D8  bl UnsafePathCombine(_saveDirectory, 桶字符, hex(bucket))
```

**→ `<saveDir>/<桶字符>/<hex(bucket)>/`，与设备实测 `/files/octo/v1/32/3/524D7448597673/` 完全一致。**
（`bucket = "R"+objectName` → R 布局目录；`"A"+objectName` → A 布局目录。）

## 五、配置来源

| 类 | 位置 | 关键字段 |
|---|---|---|
| `OctoSettings`（ScriptableObject，data.unity3d） | dump.cs:332806 | `url@0x18 / appId@0x20 / cachingType@0x38 / version@0x3C` —— **没有 delay/disk 字段** |
| `OctoFullSettings`（[Serializable]） | dump.cs:332869 | 多出 `MaximumAvailableDiskSpace@0x48 / ExpirationDelay@0x50 / AllowDeleted@0x54` |
| `OctoFullSettings..ctor()` @0x217BB2C | | **只设 `UnloadAll = 1`** → `ExpirationDelay` 和 `MaximumAvailableDiskSpace` **保持 0** |
| `OctoFullSettings..ctor(OctoSettings)` @0x217BB58 | | **只复制 9 个字段**（url/appId/secret/aesKey/cachingType/version/unloadAll/maxParallel×2），**没碰 0x48/0x50** |
| `UnityCaching`（转发到 `UnityEngine.Caching`） | dump.cs:337961 | 另有实现；**设备目录格式证明实际用的是 `OctoBaseCaching`** |

## 六、★ 最终根因：「恰好 2 个文件」才登记，缺 `.meta` 就是死锁

`RetrieveDirectory(DirectoryInfo di, string bucket)` @0x1F82844 —— 扫描段：

```asm
0x1F82BDC  bl  DirectoryInfo.GetFiles()
0x1F82BE8  ldr w8, [x21, #0x18]        ; 目录里的文件个数
0x1F82BEC  cmp w8, #2
0x1F82BF0  b.ne #0x1f82c60             ; ★★ 不是恰好 2 个 → 另一条路（不调 SetData）

;; 恰好 2 个：
0x1F82C44  op_Inequality(files[0].Name, Storage.MetaFileName)  ; ".meta"
0x1F82C48  tbz w0, #0, #0x1f82d78      ; files[0]==".meta" → 用 files[1]
0x1F82D80  add x22, x21, #0x28         ; &files[1]
0x1F82D84  ldur x0, [x29, #-0x48]      ; storage
0x1F82D8C  ldr  x1, [x22]              ; FileInfo
0x1F82D98  bl   SetData(fi, size=0, forceUpdateDate=false)   ; ★ 唯一登记入口
0x1F82DA4  ldr  x21, [x19, #0x28]
0x1F82DB8  str  x8,  [x19, #0x28]      ; _spaceOccupied += storage.size
```

`SetData(fi, 0, false)` @0x1F8376C 内部：

```asm
0x1F837D0  bl  FileInfo.get_Length()   ; size<=0 时用 fi.Length
0x1F837E8  str x0, [x19, #0x10]        ; storage.path = fi.Name
0x1F837F0  str w22, [x19, #0x18]       ; storage.size = fi.Length
0x1F8380C  bl  File.Exists(get_MetaPath())
0x1F83810  tbz w0, #0, #0x1f83a60      ; ★ .meta 不存在 → 另一条路（此时才写 .meta）
0x1F8384C  File.ReadAllBytes(metaPath)
0x1F8388C  bl  BitConverter.ToInt64(bytes, 0)      ; ★ 只读前 8 字节
0x1F838BC  bl  DateTime.FromBinary(long)
0x1F838C0  str x0, [x19, #0x20]        ; storage.date
```

`get_FileName()` @0x1F840F0 = `Path.GetFileName(storage.path)`；
`get_MetaPath()` @0x1F86064 = `Path.Combine(Path.GetDirectoryName(storage.path), Storage.MetaFileName)`。

### 因果链（全实证）

```
闹钟语音走 R 布局   <bucket>/hex('R'+objectName)/<md5>.wav
  → 目录里只有 1 个文件（.meta 丢失）
  → GetFiles().Length != 2 → 走 0x1F82C60 → 不调 SetData → 不登记
  → _storageDictionary 里没有这个 bucket
  → IsCached 的 TryGetValue miss → 返回 None(0)
  → PreDownload 走下载分支
  → BookOccupied: 1GB − 13GB < size → false
  → octo.io.storage_full
```

**★★ 死锁**：`SetData` 只在 `.meta` **已存在**时才读它、**不存在**时才写它 —— 但
从 1 个文件的状态根本走不到 `SetData`。所以目录里缺了 `.meta` 就永远回不来，
必须**外部补**。

### 修复（2026-10-09 已执行）

| 项 | 值 |
|---|---|
| `.meta` 格式 | 8 字节小端 int64 = `DateTime.ToBinary()`，例：`63 60 5b f8 37 e8 d9 88` = 2022-02-05 07:42:13 |
| 素材来源 | `D:\ag2severs\octo_assets\v1\32\<bucket>\<hexA>\.meta`（离线包原样副本，835/835 齐全，**833 种不同值**，不能用一个统一值） |
| 补了哪些 | 835 个闹钟语音 × A/R 两布局 = **1670 个** |
| 干跑判据 | `缺 .meta=1670  已有=0  目录不存在=0` |
| 执行结果 | `wrote=1670 already=0 nodir=0` |
| `.meta` 总数 | 81018 → **82688**（离线树 81854；设备多出的部分是客户端自建的 R 目录） |
| 属主权限 | `chown u0_a381:u0_a381` + `chmod 664`（与同目录 blob 对齐） |
| 脚本 | `D:\ag2work\_restore_alarm_meta3.py`（默认干跑，`--apply` 执行） |

**★ 磁盘 vs 内存**：`_storageDictionary` 是内存里的，**补完 `.meta` 必须重启游戏进程**才会重扫。

### 损失是怎么造成的（教训）

`_fix_alarm_local.py` 里的 `rm -f "$D/.meta"` 删掉了它们，而 `_full_restore.py` 的还原路径写的是
`{BAK}/{md5}.meta`、备份时写的却是 `{BAK}/{md5}.{tag}.meta`（带 `A`/`R` 后缀）——
**文件名不匹配 → 还原静默失败**，`.meta` 永久丢失。

**→ 教训：备份与还原的文件名规则必须在同一处定义，不能各写一份。**

## 七、工具与方法备忘

- 反汇编：`uv run --with capstone python disasm.py <RVA>`（**遇 `ret` 停**，`disasm_range.py <RVA> --len N` 补看）
- 调用者：`uv run --with numpy python who_calls.py <RVA>`（**只扫 `bl`，虚调用/委托扫不到**）
- 服务端请求全在 `D:\ag2severs\logs\requests.jsonl`（`at` 是时间戳字段，不是 `ts`）
