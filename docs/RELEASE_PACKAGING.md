# AG2 玩家分发包 —— 打包方式

写于 2026-10-11。

**这个和 `releases/server_cn.ver.7/` 不是一回事**：

| | 是什么 | 给谁 |
|---|---|---|
| `releases/server_cn.ver.7/` | 目录形式的备份，872.9 MB，带 `migrate.ps1` | **我自己**换机器部署 |
| **本文说的分发包** | 压缩包 + 安装器，玩家双击就开服 | **玩家** |

下次服务器备份时，除了出 `server_cn.ver.7/`，还要出这个分发包。

---

## 一、分发包长这样

```
AG2_一键开服.zip
  ├── 安装.bat              玩家双击这个（纯 ASCII + CRLF）
  ├── install.ps1           安装器主脚本（UTF-8 with BOM！见下）
  ├── rewrite_apk_host.ps1  改 dex 里的地址（只在玩家改地址时跑）
  ├── ag2.keystore          签名密钥（和官方客户端同一把）
  ├── server.zip            服务端，从 server_cn.ver.7/ 压出来（~590 MB）
  ├── AG2客户端.apk         89 MB
  └── tools/
       ├── uv.exe           Python 运行器（~64 MB）
       ├── apktool.jar      改 dex 用
       ├── apksigner.jar    重签名用
       ├── zipalign.exe     APK 对齐
       ├── replace_apk_entry.py  只替换 dex，其余条目逐字节不动
       └── jre/             Java 运行时（jlink 裁剪，~44 MB）
```

## 二、玩家看到的流程

```
双击 安装.bat
  │
  ├─ [读条] 解压 server.zip → server\
  │
  ├─ [弹窗] 是否更改服务器地址？
  │     是 → [输入窗] 域名或 IP
  │            格式错 → 弹错误说明 → 重输
  │            域名解析不出 → 问「重输 / 就用这个」→ 重输
  │     否 → 用默认 ag2jp.xyz
  │
  ├─ [弹窗] 接入方式：Cloudflare 隧道 / 直接公网 IP
  │     隧道   → [输入窗] 粘贴 token（验格式）
  │     公网IP → [输入窗] 端口
  │
  ├─ [apktool] 地址变了就把新地址写进 APK → 重签名    （几分钟）
  │     没变 → 跳过，/apk 直接发原包
  │
  └─ [启动] keep_alive.py 拉起服务端 + 隧道
```

**验证策略**（这个是被反复讨论过的）：
- **配置阶段**：只验**格式** + **DNS 解析**。
  **不要测端口** —— 玩家的服务还没起来、隧道还没连，测端口必然失败，那是假警报。
- **启动之后**再回访一次真实连通性，那时才有意义。

## 三、各组件的来源

| 组件 | 从哪来 | 做法 |
|---|---|---|
| `server.zip` | `releases/server_cn.ver.7/` | 压成 zip（注意别把 `octo_assets` 忘在外面） |
| `AG2客户端.apk` | `releases/cn.15_perms/AG2JP_cn.15_perms.apk` | 直接拷 |
| `uv.exe` | `%USERPROFILE%\.cherrystudio\bin\uv.exe` | 直接拷 |
| `apktool.jar` | `D:\ReverseTools\bin\` 里 apktool 用的 jar | 拷 jar |
| `apksigner.jar` | `D:\ReverseTools\build-tools\android-14\lib\apksigner.jar` | 拷 jar |
| `jre/` | 本机 JDK 17（`~\.local\Programs\Microsoft\jdk-17*`） | jlink 裁剪，见下 |

### JRE 裁剪

完整 JDK 太大，用 jlink 只留 apktool 需要的模块：

```
jlink --add-modules java.base,java.desktop,java.logging,java.xml,java.naming,java.sql,jdk.crypto.ec,jdk.zipfs \
      --strip-debug --no-header-files --no-man-pages --compress=2 \
      --output tools\jre
```

（具体模块清单要实测 —— apktool 3.0.3 用到哪些还没验过，第一次打包时跑一遍看它报不报
`ClassNotFoundException`，缺什么补什么。）

## 四、★ 改 APK 这条链（本文的重点）

### 4.1 为什么必须用 apktool

APK 里的服务器地址分成**两半**，性质完全不同：

| 位置 | 是什么 | 改法 | 长度上限 |
|---|---|---|---|
| **`classes.dex` 15 处** | 游戏 API（`/api/v1/`）、注册 H5（`/regist/*`）、Adjust 埋点（`/api/errors`…） | **apktool 重编译** | **任意** ✅ |
| **`data.unity3d` 1 处** | **Octo 资源下载地址**（`OctoSettings.AndroidSettings`） | 等长替换 | **9 字符** ⚠️ |

`ag2jp.xyz` 正好 9 字符，就是这么来的。

### 4.2 试过但走不通的路：自己写字符串池重排

原本想用纯 Python 改 dex，绕开 apktool（省掉 Java 依赖）。**能做，但撞死在 dex 规范上。**

实现过程中依次撞到四个约束，前三个都是机械问题，修掉了：

| 约束 | dexdump 的报错 | 修法 |
|---|---|---|
| `map_off` 要 4 字节对齐 | `should be aligned by 4 for map` | 尾部补 padding |
| `map_list` 条目要按 offset 升序 | `Out of order map item` | 重建时排序 |
| `data_off + data_size` 要覆盖到文件尾 | `Out-of-bounds end of data subsection` | 跟着更新 |
| **`string_ids` 要按内容字典序** | `Out-of-order string_ids` | **❌ 死结** |

最后一条绕不过：`ag2jp.xyz` 排在 `a` 区，换成 `test-build.example.com` 就该排 `t` 区 ——
**改内容就破坏了索引表的排序**。要修正必须重排 `string_ids` 数组，而索引一挪，
**所有引用它的地方都要重映射**：`type_id_item` / `proto_id_item` / `field_id_item` /
`method_id_item` / `class_def_item` 还好办（都是定长数组），但 **`code_item` 里的
`const-string` / `const-string/jumbo` 要反汇编整个字节码流**，还有 annotation 和
encoded_array 里的 `element_name_idx`。**工作量等于写半个 dex 汇编器**，一个解码错误就毁掉整个 dex。

> ★ 这也反过来解释了**当年为什么用「等长替换」**：
> `https://api.amebame.com/…` → `http://ag2jp.xyz/…` 两边都是 `h` 开头，
> **字典序位置基本不变** —— 那个替换同时满足了「长度」和「排序」两个约束，不是只图省事。

### 4.3 apktool 路线（已验证）

```
apktool d <原.apk> -o work            # 反编译，dex → smali（这一步几分钟）
# 文本替换 work\smali\**\*.smali 里的 host —— 纯字符串操作，任意长度
apktool b work -o rebuilt.apk         # 重编译，string_ids 由编译器正确排序
# ★ 从 rebuilt.apk 里【只取 classes*.dex】
uv run python tools\replace_apk_entry.py <原.apk> <raw.apk> classes.dex <新dex>
zipalign -p -f 4 raw.apk aligned.apk
apksigner sign --ks ag2.keystore --ks-pass pass:ag2pass --ks-key-alias ag2 --key-pass pass:ag2pass aligned.apk
```

**★ 为什么要「只取 dex 再换回原包」，而不是直接用 rebuilt.apk**：
apktool 重打包会把 `data.unity3d` 从 STORED 改成 DEFLATE（体积小 25 MB），
其余资源的压缩方式也可能变。**只取 dex 换回原包，能保证其他 245 个条目逐字节不变。**

### 4.4 实测数据（2026-10-11，用 `cn.15_perms` 测的）

替换 `ag2jp.xyz` → `test-build.example.com`（13 字符 → 23 字符）：

```
apktool 重建包 vs 原包：
  条目     249 → 246（少的 3 个是 META-INF 里的旧签名）
  内容相同 245 个                    ← 含 data.unity3d(47MB) 和 libil2cpp.so(69MB)
  内容不同 1 个：classes.dex  8,234,644 → 8,234,840   （只 +196 字节）

dexdump 全量   rc=0，输出 1,156,823 行
  含 test-build.example.com : 15 处
  含 ag2jp.xyz              : 0 处

签名后 apksigner verify：
  Verifies
  v1 scheme (JAR signing): true
  v2 scheme: true
  v3 scheme: true
  Number of signers: 1
```

**对比自己写的那版**：文件要涨 **1.59 MB** 且被排序卡死；apktool 只涨 **196 字节** ——
因为它本来就在做「重建字符串池 + 重排 string_ids + 重映射所有引用」这件事。

**2026-10-17 复核**（cn.28 + 分发包里 jlink 裁剪过的 JRE + 安装器 3.5 步）：

```
输入  AG2客户端.apk  89,237,514 B
地址  ag2jp.xyz -> test-build.example.com   （9 -> 23 字符）

smali 命中        63 处     ← 这是【指令引用数】
dexdump classes.dex   rc=0  1,156,823 行
    test-build.example.com  15 处      ← 编译后字符串池去重的结果
    ag2jp.xyz                0 处
dexdump classes2.dex  rc=0   两者都是 0（本来就不含地址）

证书指纹（原始 vs 改写后）：
    SHA-256  ccf468f0bdce4dca43f4ef0f5bbbf22f24a7fcace86c4353d38570e3a9274425
    （两边完全相同 → 能覆盖安装）
签名方案   v1 true / v2 true / v3 true
```

**★ 从 63 到 15 不是漏改** —— smali 里每个 `const-string` 都是一处文本，
编译进 dex 时相同的字符串会合并成一个 `string_ids` 条目。**判据看 dexdump，不看 smali 计数。**

### 4.4.1 两个必踩的坑（都已在 `rewrite_apk_host.ps1` 里修掉）

1. **多 dex 时，输入和输出不能是同一个路径。**
   第一轮 `in=原包 out=raw.apk` 之后 `$current` 变成 `raw.apk`；
   第二轮如果还写 `raw.apk`，`zipfile.ZipFile(dst,"w")` 会**先截断目标**，
   等于把自己读空 → Python 直接抛异常。改成每轮产出 `stageN.apk`。

2. **不能对子进程用 `2>&1`。**
   PowerShell 5.1 会把 stderr 包成 `NativeCommandError`，配合
   `$ErrorActionPreference="Stop"` **直接终止脚本**（哪怕命令其实成功了）。
   `apktool` / `uv run python` 都可能往 stderr 写东西 —— 这是最阴的一种「假失败」。

### 4.5 ★ 当前实现：只改 dex，Unity 那处**刻意不动**

`data.unity3d` 里只有 **1 处**（`uv run python D:\ag2work\_peek_octo.py <apk>` 实测）：

```
@0x1BFB8B   AndroidSettings ... http://ag2jp.xyz/      ← 17 字节
```

这是 Unity 序列化的字符串，**长度写进了序列化流**，所以只能等长替换
（`http://` + host + `/`，总共 17 字节 → host 最多 9 字符）。

**但安装器不改它。** 这不是偷懒，是权衡：

| | 改 | 不改（当前做法） |
|---|---|---|
| 资源下载 | 走玩家自己的服务器 | 走默认服务器 `ag2jp.xyz` |
| 前提 | 玩家必须有完整 `octo_assets/`（**12.4 GB**） | 无 |
| 分发包现状 | **不带资源树** → 改了等于把客户端改坏 | 能玩 |

分发包里没有那 12.4 GB，所以「改了反而不能玩」。
当前组合是唯一开箱可用的：

```
master 数据 + API   →  玩家自己的服务器（dex 已改）
Octo 资源包         →  默认服务器 ag2jp.xyz（Unity 没改）
```

**要注意的后果**：默认服务器一停，所有自定义部署的玩家都拉不到新资源。
要根治得先解决 12.4 GB 的分发问题，再用 UnityPy 重新序列化那个对象
（字符串可任意长度，比等长替换干净）。

### 4.6 安装器里的实现（`rewrite_apk_host.ps1`）

`install.ps1` 的 **3.5/4** 步，**只在玩家改了地址时**执行（默认地址直接跳过）。

```
install.ps1
  └─ rewrite_apk_host.ps1 -InApk AG2客户端.apk -OutApk AG2客户端_自定义.apk -HostName <host>
       1. apktool d                     几分钟，9000+ smali
       2. 替换 *.smali 里的 ag2jp.xyz     任意长度
       3. apktool b
       4. 只取 classes*.dex → replace_apk_entry.py 换回原包（其余条目逐字节不动）
       5. zipalign -p -f 4
       6. apksigner sign                 同一把 ag2.keystore
       7. 自校验                         读回 dex，必须能搜到新地址
  └─ 写 server\served_apks.json         /apk 改发自定义包（指针每次请求都重读）
```

**依赖（分发包自带）**：

| 文件 | 位置 |
|---|---|
| `rewrite_apk_host.ps1` | 包根目录 |
| `tools/replace_apk_entry.py` | tools/ |
| `ag2.keystore` | 包根目录（alias `ag2`，口令 `ag2pass`）|
| `tools/jre/` | jlink 裁剪，**实测** apktool 3.0.3 / apksigner 0.9 都能跑 |

**签名**：用的是和官方客户端**同一把** keystore，所以改完的包能直接覆盖安装，不用卸载。

**退出码**：`0` 成功 / `1` 环境或参数问题 / `2` apktool 失败 / `3` 自校验失败。

## 五、打包步骤

1. 先出服务端备份：`uv run python D:\ag2work\_backup_server.py --apply`
2. **等它跑完**（会自动自检、补 `work/` 里的两个运行时依赖）
3. 跑分发包脚本：`uv run python D:\ag2work\_build_release.py --plan` 看缺什么
4. 补齐后 `--apply` 产出
5. **装机验证**（下面的清单）

## 六、装机验证清单

分发包做出来后，**自己先在一台干净机器上走一遍**：

- [ ] 解压 → 双击 `安装.bat` → 进度条走完不报错
- [ ] **不填地址（选「否」）→ 3.5 步跳过，`/apk` 仍发原包**
- [ ] 填一个**长域名**（>9 字符）→ APK 能改出来、能装、能连
- [ ] 改写后的包**能覆盖安装**（同一把 `ag2.keystore`，不用卸载）
- [ ] 改写后的包，`/apk` 下发的是它（`served_apks.json` 指针）
- [ ] 改写后启动游戏，服务端日志能看到客户端请求
- [ ] 故意填错格式 → 弹错误、能重输
- [ ] 故意填个解析不出的域名 → 弹提示、能选择跳过
- [ ] 端口 80 非管理员运行时 → 提示要提权
- [ ] 改写失败时 → 能选「继续启动」或「退出」

## 七、踩过的坑（别重复）

1. **`install.ps1` 必须存成 UTF-8 with BOM。**
   Windows PowerShell 5.1 读**没有 BOM** 的文件时按系统 ANSI 解码，里面的中文弹窗会变成问号。

2. **`安装.bat` 必须纯 ASCII + CRLF 行尾。** LF 会被 cmd.exe 拆错行。

3. **别对 `migrate.ps1` / 安装器用 `| Select-Object -First N`** ——
   管道提前关闭会把脚本杀在中途，副作用只做一半。

4. **`apktool d/b` 很慢**（这个测试包几分钟），玩家机器上更久 ——
   安装器里要有进度提示，中间产物（9000+ 个 smali 文件）跑完要清。

5. **`dexdump` 是硬判据，自校验替代不了。** 上面四个约束里有三个是自校验查不出、
   只有 dexdump 会拦的。改完 dex 一定要过一遍 `dexdump`。

6. **apktool 重打包会改压缩方式** —— 所以只取 dex，别整个用。

---

## 八、Firebase 桩与「最佳照片上传」（2026-10-17）

分发包的 `firebase_stub/` 里带了 `_firebase_stub.py` + `certs/` + 占位图
（脚本内部用**相对自身目录**的路径，整目录拷过去就能跑），但**它不能开箱即用**：

完整链路需要**四处设备侧改动**，玩家做不了 ——

| # | 要什么 | 为什么玩家做不了 |
|---|---|---|
| 1 | DNS 把 `*.googleapis.com` 等劫到 `127.0.0.1` | 要装 AdGuardHome(Magisk) 或改 hosts，而 **netd 不读我们挂的 hosts**（SELinux 拒读 `/data/local/tmp`），必须走 DNS 模块 |
| 2 | `iptables -t nat -A OUTPUT -d 127.0.0.1 --dport 443 -j REDIRECT --to-ports 8443` | 要 root |
| 3 | `adb reverse tcp:8443 tcp:443` | 要接 USB，且**断开就失效** |
| 4 | 自签 CA 装进 `/system/etc/security/cacerts` | 要 root + `mount --bind`（`/system` 是只读 erofs） |

**所以在玩家机器上，「设为我的照片」仍然会失败。**
分发包里带桩只是「把该有的东西带上」，等将来做成设备端一键配置才有意义。

**（我们自己的测试机上这四条都已配好，功能是通的 —— 见 FACT 里的验收记录。）**
