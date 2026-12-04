# 游戏内「账号 / 数据继承」调查（2026-10-17）

目标：把标题画面左下角「账号」里的三个入口（**账号登录 / 存档登录 / IP地址登录**）
接到我们自己的账号体系（`/page/account` + `accounts.py`）。

**结论先写**：这条路走的是 **CyberAgent Parrot 平台的 migration API**，
不是我们自定义的网页。端点名已从 dex 里实证拿到（见下）。
**能不能接，取决于这些请求是否真的打到我们的服务器** —— 需要在有设备时抓一次包确认。

---

## 一、客户端里的类结构（dump.cs）

| 类 | TypeDefIndex | 作用 |
|---|---|---|
| `IAccountMigrationInfo` | 12481 | 只有两个属性：`id` / `password` |
| `AccountMigrationInfo` | 12482 | 上面那个接口的实现，构造是 `(id, password)` |
| `MigrationPasswordSelectContent` | 5023 | 界面：生成 / 输入两种模式（`ContentType`）|
| `MigrationPasswordInputSelectContent` | 5022 | 界面：两个 radio（引继 / 设备关联）|
| `MigrationPasswordGenerationContent` | 5014 | 生成引继码 |
| `MigrationPasswordInputContent` | 5018 | 输入引继码 |
| `MigrationAccountRestoreResultContent` | 4985 | 结果页 |
| `CreateAccountMigrationConnection` | 8946 | `CreateAccountMigration(info)` |
| `ApplyAccountMigrationConnection` | 8948 | `ApplyAccountMigration(info)` |
| `CabApplyAccountMigrationConnection` | 13775 | **实际的 native 桥接实现** |

调用链（反汇编实证）：

```
CreateAccountMigrationConnection.Execute
  → AbstractPlatformConnection.CreateAccountMigration          @0x23E025C   只分配状态机
      → CreateAccountMigration                             @0x23E025C
  → CabApplyAccountMigrationConnection._ExecutePlatformConnect @0x1B60EA4
      · 调 IAccountMigrationInfo.get_id() / get_password()
      · ★ 尾调用 0x22943F4 = ApplyAccountMigration(string id, string password,
                                                   Action<string> callback,
                                                   Action<Error> errorCallback)
```

---

## 二、★★★ dex 里的 Parrot migration 端点全集

`classes.dex` @ **0x2CE49A - 0x2CE6A0**（字符串池，字典序）：

```
migrateDeviceFromOldParrot
migrateDeviceFromOldVersion
migrateTokenFromOldParrot
migrateTokenFromOldVersion
migration
migration.account.create
migration.account.setting
migration.ameba.create
migration.ameba.setting
migration.create
migration.deviceDiffer
migration.google.create
migration.google.setting
migration.googlePlay.create
migration.googlePlay.get
migration.googlePlay.remove
migration.googlePlay.setting
migration.notFound
migration.setting
migration.user.create
migration.user.setting
```

**这些是点号分隔的方法名，不是 URL 路径**（`/` 应该会出现，这里全是 `.`）。
所以大概率是 **Parrot 的统一端点 + `method` 参数**，而不是 `POST /api/v1/migration/account/create`。

**怎么复现**：

```powershell
uv run python D:\ag2work\_dump_dex_region.py <apk> classes.dex 0x2CE3C0 0x2CE800 2
```

---

## 三、Ameba SDK 也在包里

dex 里 `amebame` 出现 **300 处**，绝大多数是
`com.amebame.android.sdk.*`（`Ameba` / `Amebame` / `OAuthToken` / `AbstractOAuthDialogFragment`）。
「账号登录」很可能就是 **Ameba 账号 OAuth**，走的是 Ameba 自家的服务器。

**这带来一个关键问题**：Ameba SDK 的 base URL 在 **Java 层**，
而我们的等长替换只改了 `OctoSettings.url`（`data.unity3d`）和 dex 里的 15 处
（那是 **游戏 API / 注册 H5 / Adjust**）。**Ameba SDK 的域名有没有被改，没有验证过。**

---

## 四、★★★ 协议（smali 实证，2026-10-17）

`ParrotBase$30.smali`（`createAccountMigration` 的匿名过滤器）和
`parrot/base/t.smali` 的 `a(String, ParrotDevice, ParrotAccountMigrationCreate)`：

```smali
const-string v0, "device"
invoke-virtual {p0, v0}, Ljp/co/cyberagent/base/t;->newUri(...)   # ★ URL 就是 device

new-instance v1, Ljp/co/cyberagent/base/dto/ParrotApiBody;
const-string v2, "migration.account.create"
iput-object v2, v1, ParrotApiBody;->method          # ★ method 在 body 里
iput-object p3, v1, ParrotApiBody;->data
```

**所以端点和冷启动那个是同一个** —— `POST /api/v1/device`，靠 body 里的 `method` 区分。

### 请求 / 响应

```
POST /api/v1/device
Headers: x-parrot-device-id / x-parrot-signature（HMAC-SHA256(id+token, body)）
Body:
{
  "method": "migration.account.create",
  "data": {
    "user":      { "token": "<当前 user token，可为空>" },
    "migration": { "id": "<账号码>", "pass": "<口令>" }
  }
}
→ {"migration": {"token": "<账号码>"}}

POST /api/v1/device
{ "method": "migration.account.apply",
  "data": { "migration": { "id": "<账号码>", "pass": "<口令>" } } }
→ {"user": {"token": "<user token>"}}
```

**完整端点名**（dex @0x2CE49A）：

```
migration.account.create / migration.account.setting
migration.ameba.create   / migration.ameba.setting
migration.google.create  / migration.google.setting
migration.googlePlay.{create,get,remove,setting}
migration.user.create    / migration.user.setting
migration.create / migration.setting / migration.notFound / migration.deviceDiffer
migrateDeviceFromOldParrot / migrateDeviceFromOldVersion
migrateTokenFromOldParrot  / migrateTokenFromOldVersion
```

---

## 五、✅ 服务端已实现并验证（2026-10-17）

`main.py:_handle_migration()`（L5639 一带）：

| 分支 | 行为 |
|---|---|
| `*.create` | 给**本机当前存档**建账号（已有就复用），绑上本机 devid |
| `*.apply` / `*.get` | 校验账号码（+ 可选口令）→ `accounts.bind_device()` 把本机绑过去 |
| 没给 id | **IP 地址登录**：`ip_control.lease_device(ip)` 猜设备（同 `/64` 多台就不猜）|
| 其他 | 回空形状 |

**验证**：`uv run python tools/_test_migration_api.py` → **17/17 通过**（含伪造签名）

关键几条：

```
create  → 账号码 V290-30XR，设备 A 绑定，save_key = AG2_TEST_MIG_A
create  → 再来一次返回同一个码（幂等）
apply   → 设备 B 绑定到同一账号
resolve → 设备 A 和 B **解析到同一份存档**
伪造签名 → 空响应
```

（测试用临时设备 `AG2_TEST_MIG_A/B`，跑完自动删账号、吊销设备、删测试存档。）

### 玩家完整体验

```
① 第一次：游戏内点「账号」→ 生成引继码
     客户端发 migration.create
     → 服务端给本机存档建账号，回 {"migration":{"token":"XXXXXXXX"}}
     → ★ 这个响应类型是 ParrotMigrationCreateResponse（有 migration.token 字段），
       所以客户端**会把码显示出来**
② 公告页（启动自动弹）的账号卡片也会显示同一个码
     （_account_block，只显示不写）
③ 换手机：游戏内点「账号」→ 输入引继码 → apply
     → 服务端 bind_device → 存档切过来
④ 想改口令 / 解绑设备 / 看绑了几台
     → GET /page/account（服务端渲染，WebView 能开）
```

**★ 三种 create 的响应类型不一样（smali 实证）**：

| method | 响应类型 | 有没有 token |
|---|---|---|
| `migration.create` | `ParrotMigrationCreateResponse` | **有** `migration.token` |
| `migration.account.create` | `Void` | **没有** |
| `migration.setting` | `ParrotMigrationApplyResponse`（空类）| 没有 |

所以**「生成引继码」那个界面的码能显示**，而「账号登录」那条不显示 —— 正常。

### ★ 已知的语义偏差（需要真机确认）

`migration.account.create` 的请求里带着 `migration.id` / `migration.pass`
（玩家自己输的），但 `_handle_migration` **忽略它们**，一律用我们自己生成的
8 位 Crockford 码。

- 如果客户端 UI 显示的是**服务端返回的 token** → 没问题
- 如果显示的是**玩家刚输入的 id** → 玩家抄下来的码会登不上

**真机上点一次「账号登录 → 生成」就能看出来**，届时再决定要不要把玩家输入的
id 也收作别名（`accounts.add_alias` 目前只接存档 key，不接账号码）。

---

## 六、仍然没做的

- `migration.ameba.*` / `migration.google*` —— Ameba / Google 账号登录，
  这些走第三方 OAuth（`com.amebame.android.sdk.*`），不可能接我们自己的账号
- `migration.setting` / `migration.deviceDiffer` 等 —— 回空形状，够用
- **真机把三个按钮挨个点一遍**（设备现在没连着）
