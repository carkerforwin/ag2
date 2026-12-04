# Firebase / Google 域名指向本地服务器

**日期**：2026-10-31
**触发**：用户反馈「主力机游戏卡标题加载时间太长」，实测卡在 `LOADING` 几十秒到几分钟
**结论**：客户端冷启动时 `FirebaseInstallations` 连不上 `firebaseinstallations.googleapis.com`
（国内网络），一直 `SocketTimeoutException` + 重试，阻塞标题流程。

---

## 1. 问题现象

### 1.1 客户端侧

```
E/FirebaseInstanceId( 9941): Caused by: java.net.SocketTimeoutException:
  failed to connect to firebaseinstallations.googleapis.com/172.217.117.4 (port 443)
```

- 游戏进程活着（`AudioTrack` 在播 BGM，秒数持续增长）
- 但**一个游戏 API 都没发**（`req_trace.log` 里只有 `/apk` 和 `/__admin/monitor`）
- 标题画面 `LOADING` 永远不结束

### 1.2 服务端侧

**没有任何游戏请求** —— 客户端连 `/login` 都没走到。

### 1.3 判定链

| 判据 | 值 |
|---|---|
| 游戏 PID | 存活（如 9941） |
| 网络请求 | 0 条游戏 API |
| logcat | `FirebaseInstanceId` 超时 + 重试 |
| 域名解析 | `firebaseinstallations.googleapis.com` → `172.217.112.4`（Google） |
| 对照 | `ag2jp.xyz` → `104.21.8.155`（Cloudflare） |

---

## 2. 解决方案

把客户端里 Firebase 的 **API 端点域名** 改成 `ag2jp.xyz`，并在服务端补上
Firebase Installations 的三个 REST 接口。

### 2.1 扫描 APK 里的 Google 域名

脚本：`D:\ag2done\_scan_google.py`

**扫描结果（57 处）**：

| 文件 | 域名 | 次数 |
|---|---|---|
| `classes.dex` | `www.googleapis.com` | 29 |
| `classes.dex` | `firebase.google.com` | 3 |
| `classes.dex` | `www.google.com` | 2 |
| `classes.dex` | `com.google.com` | 2 |
| `classes.dex` | `accounts.google.com` | 2 |
| `classes.dex` | `www.firebase.google.com` | 1 |
| `classes.dex` | `firebaseinstallations.googleapis.com` | 1 |
| `classes.dex` | `firebasestorage.googleapis.com` | 1 |
| `classes.dex` | `plus.google.com` | 1 |
| `classes.dex` | `support.google.com` | 1 |
| `classes.dex` | `www.googleadservices.com` | 1 |
| `classes.dex` | `playgames.google.com` | 1 |
| `classes2.dex` | `play.google.com` | 1 |
| `libFirebaseCppApp-6_15_2.so` | `playgames.google.com` / `firestore.googleapis.com` | 1 / 1 |
| `libarpresto_api.so` | `ixpa3.prod.google.com` | 2 |
| `libaudiopluginresonanceaudio.so` | `vnei192.prod.google.com` | 1 |
| `libgvr.so` | `ovos19-v6.prod.google.com` / `maps.gstatic.com` / `play.googleapis.com` | 1 / 1 / 1 |
| `libgvr_audio.so` | `ovos19-v6.prod.google.com` | 1 |
| `libil2cpp.so` | `code.google.com` | 1 |
| `resources.arsc` | `melo-prd-firebase.firebaseio.com` | 1 |

### 2.2 哪些能改、哪些不能改

**✅ 改了（真端点，会发 HTTP 请求）**：

| 域名 | 位置 | 说明 |
|---|---|---|
| `firebaseinstallations.googleapis.com` | `FirebaseInstallationServiceClient.smali`（4 处） | 就是卡 LOADING 的元凶 |
| `firebasestorage.googleapis.com` | `NetworkRequest.smali`（`https://.../v0`） | Firebase Storage 端点 |

**❌ 不改（改了会更糟）**：

| 域名 | 次数 | 原因 |
|---|---|---|
| `www.googleapis.com` | 42 | **绝大多数是 OAuth scope 标识符**（`https://www.googleapis.com/auth/games`），改了 → Google 登录报 `invalid_scope` |
| `firebase.google.com` 等文档链接 | 12 | 不发请求 |
| `playgames.google.com` / `play.google.com` | 2 | Play Games 登录入口 |
| `*.prod.google.com` / `maps.gstatic.com` | 5 | VR SDK / 地图瓦片，与主流程无关 |
| `melo-prd-firebase.firebaseio.com` | 1 | 在 `resources.arsc`，重编译资源表风险高于收益 |

### 2.3 操作步骤（可复现）

```powershell
# 1) 反编译
java -jar D:\ReverseTools\apktool\apktool.jar d -f `
  -o D:\ag2done\_apkdec D:\ag2severs\releases\AG2JP_cn4.567.apk

# 2) 精确替换（脚本只动两个真端点）
uv run python D:\ag2done\_patch_endpoints.py

# 3) 重编译（apktool 会自动重建 dex 字符串表并保持排序）
java -jar D:\ReverseTools\apktool\apktool.jar b `
  -o D:\ag2done\_apkdec_built2.apk D:\ag2done\_apkdec

# 4) 只取 dex 塞回原包（其余 248 个条目逐字节不变）
uv run python D:\ag2done\_swap_dex.py

# 5) 对齐 + 签名
D:\ReverseTools\build-tools\android-14\zipalign.exe -f -p 4 `
  D:\ag2done\AG2JP_google.apk D:\ag2done\AG2JP_google_aligned.apk
D:\ReverseTools\build-tools\android-14\apksigner.bat sign `
  --ks D:\ag2work\ag2.keystore --ks-key-alias ag2 `
  --ks-pass pass:ag2pass --key-pass pass:ag2pass `
  D:\ag2done\AG2JP_google_aligned.apk

# 6) 安装
adb install -r D:\ag2done\AG2JP_google_aligned.apk
```

### 2.4 服务端补的接口

`main.py`（在 `catch_all` 之前注册）：

```python
_FIREBASE_FID = "ag2-local-fid-0001"

@app.post("/v1/projects/{project}/installations")
async def _fb_create_installation(project: str):
    return JSONResponse({
        "fid": _FIREBASE_FID,
        "refreshToken": "ag2-local-refresh-token-0001",
        "authToken": {"token": "ag2-local-auth-token-0001", "expiresIn": "604800s"},
    })

@app.post("/v1/projects/{project}/installations/{fid}/authTokens:generate")
async def _fb_generate_auth_token(project: str, fid: str):
    return JSONResponse({"token": "ag2-local-auth-token-0001", "expiresIn": "3600s"})

@app.delete("/v1/projects/{project}/installations/{fid}")
async def _fb_delete_installation(project: str, fid: str):
    return JSONResponse({"fid": fid})
```

**字段名是 camelCase（`fid` / `refreshToken` / `authToken` / `expiresIn`），少一个 SDK 就 NPE。**

---

## 3. 踩过的三个坑（都真实发生过）

### 坑 1：直接改 dex 字节 → ART 拒绝加载

**做法**：用 Python 在 `classes.dex` 里把字符串改成更短的 `ag2jp.xyz`，然后重算 `checksum` / `signature`。

**结果**：
```
E/dex2oat64: Failed to open dex file from oat file.
  Error: Failure to verify dex file 'base.apk': String data shorter than indicated utf16_size 73
```

**原因**：dex 的 `string_ids[]` 必须按 UTF-16 码点严格排序（给二分查找用）。
改短后字符串的排序位置变了，但索引没变，ART 二分查找读到错误偏移。

**正确做法**：用 apktool 反编译 → 改 smali → 重编译，让工具重建字符串表。

### 坑 2：直接用 apktool 产物 → 资源校验失败

**做法**：`apktool b` 出来的 APK 直接 `zipalign` + 签名 + 安装。

**结果**：游戏能启动，但标题界面弹「通信错误」，`DATA DOWNLOADING 0%` 不动。

**原因**：apktool 重打包会把 `data.unity3d` 等条目的压缩方式改掉（STORED → DEFLATE），
客户端资源校验失败。

**正确做法**：只取 apktool 产物里的 `classes*.dex`，塞回原始 APK，其余条目逐字节不动
（`_swap_dex.py` 会复查非 dex 条目是否一致 —— 实测 248 个条目全部一致）。

### 坑 3：把所有 `www.googleapis.com` 都换了 → 破坏 OAuth

**做法**：第一版正则匹配所有 `*.googleapis.com`，42 处 `www.googleapis.com` 全换成 `ag2jp.xyz`。

**结果**：`Scopes.smali` 变成：
```smali
.field public static final APP_STATE:Ljava/lang/String; = "https://ag2jp.xyz/auth/appstate"
```

**原因**：`https://www.googleapis.com/auth/xxx` 是 **OAuth scope 标识符**，
不是请求 URL，改了会导致 `invalid_scope`。

**正确做法**：先 `Read` 具体 smali 文件确认用途，再决定改不改。
最终只改了两个确认为 URL 前缀的域名。

---

## 4. 验证

### 4.1 客户端不再连 Google

```
POST /v1/projects/melo-prd-firebase/installations  →  200
```

服务端日志确认收到请求（来源 IP 是公网 IPv6）。

### 4.2 界面进展

| 状态 | 改前 | 改后 |
|---|---|---|
| 标题画面 | 永久 `LOADING` | `DATA DOWNLOADING` → `TOUCH TO START` → 进入游戏 |

### 4.3 仍存在的后台重试（不影响游玩）

```
W/FirebaseInstanceId: Token retrieval failed: SERVICE_NOT_AVAILABLE. Will retry
```

**这不是 HTTP 失败** —— 是 **Google Play Services（GMS）** 返回的状态。
FirebaseAuth 通过 GMS 拿 token，GMS 是系统级组件，不走 APK 里的任何域名。

**只影响后台 token 刷新，不阻塞主流程。照片上传等功能不受影响。**

**不能通过改 APK 消除。若要彻底禁用，需改 smali 让 `FirebaseAuth.getInstance()` 返回 null，
但那样会破坏依赖 Firebase 的功能（如最佳照片上传），所以保留。**

---

## 5. 产物与回滚

### 5.1 产物

| 文件 | 说明 |
|---|---|
| `D:\ag2done\AG2JP_google_aligned.apk` | **最终可用包**（89,216,310 B，已签名） |
| `D:\ag2done\_apkdec\` | apktool 反编译目录（已改好的 smali） |
| `D:\ag2done\_apkdec_built2.apk` | apktool 重编译产物（只用于取 dex） |
| `D:\ag2done\_patch_endpoints.py` | 精确替换脚本 |
| `D:\ag2done\_swap_dex.py` | 只换 dex 的打包脚本 |
| `D:\ag2done\_scan_google.py` | 全量扫描 Google 域名的脚本 |

### 5.2 回滚

**APK 层**：装回 `D:\ag2severs\releases\AG2JP_cn4.567.apk` 即可。
服务端补的 Firebase 接口留着不会有害（未被调用）。

**服务端**：删掉 `main.py` 里 `_fb_create_installation` / `_fb_generate_auth_token` /
`_fb_delete_installation` 三个函数和对应装饰器。

---

## 6. 相关文件

| 文件 | 作用 |
|---|---|
| `main.py` | Firebase 三个接口（`catch_all` 之前） |
| `\ag2done\_patch_endpoints.py` | 精确替换 dex 端点 |
| `\ag2done\_swap_dex.py` | 只换 dex 的打包 |
| `\ag2done\_fix_header.py`（历史） | 坑 1 的尝试：重算 dex checksum（不碰排序，所以失败） |
| `installer\rewrite_apk_host.ps1` | 同类做法参考：只取 dex 换回原包 |
