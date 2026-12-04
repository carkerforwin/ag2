# AG2 代码地图 —— 改任何文件前先读这里

> 用途：把分散在 dump.cs / 反汇编 / 各个工具里的信息汇聚成一份可用索引。
> **规则：修改服务端或客户端数据前，先读本文件对应章节，不要凭记忆改。**
> 最后更新：2026-10-05

---

## 0. 路径速查

| 东西 | 位置 |
|---|---|
| 服务端 | `D:\ag2severs\`（**不是**桌面 ag2） |
| 主数据表 | `D:\ag2severs\master_config.json`（218 表） |
| 用户状态 | `D:\ag2severs\user_state.json` + `user_states/<device>.json` |
| 空响应桩 | `D:\ag2severs\empty_responses.json`（39 键） |
| 剧本库 | `D:\ag2severs\offline_stories.json`（3090 条） |
| 客户端类结构 | `D:\ReverseTools\workspace\ag2\il2cpp_out\dump.cs` |
| 真实装机 .so | `D:\ag2work\il2cpp_installed.so`（69,761,400 B） |
| 反汇编工具 | `C:\Users\风过了，我也该走了\Desktop\ag2\tools\`（**要 cd 过去跑**） |
| **权威数据包** | **`D:\agdc\ag\`**（assets 资源树 + db_rev0.json） |
| **官方 app dump** | **`C:\Users\风过了，我也该走了\Desktop\ag2\ag\`** |
| 离线包 | `D:\BaiduNetdiskDownload\妃十三\` |
| 解密缓存 | `D:\ag2work\offline_saves\`（102 个 .bin） |

---

## 1. 服务端结构（main.py + 各 handler 模块）

### 请求分发
```
_handle(request)                     # main.py
  → _reply(path, entry)              # 路由表：/login /setting /checkInterruptedData ...
  → 加响应头 x-server-time / x-master-version
  → _record(entry, raw)              # 写 logs/requests.jsonl
```

`_reply` 内部对 `/api` 的处理顺序：
1. 解析 body（`{调用名: {method, data, sequence}}`，可多调用）
2. **查 `RESPONSE_HANDLERS[调用名]`** ← 各模块 `install()` 注册进来的
3. 命中 → 用 handler 返回值
4. 未命中 → 查 `master_config[调用名]`（masterGet 型）
5. 再未命中 → `empty_responses.json[调用名]`
6. 都没有 → `{}` + 记 `unknown_calls`

**⚠️ `STATE_HANDLERS` 是死代码（声明成 {} 从没填充），实际全走 `RESPONSE_HANDLERS`。**

### handler 模块清单
| 模块 | 负责 | handler 数 |
|---|---|---|
| `dress_handlers.py` | 换装/服装 | 8 |
| `shop_handlers.py` | 商店 | — |
| `gacha_handlers.py` | 抽卡 | — |
| `room_handlers.py` | 部屋/家具 | — |
| `vr_handlers.py` | **VR 全部**（karaoke/dressing/water/sleep/**mypageStoryList**） | 9 |
| `story_handlers.py` | 17 个 `storyStart*` | 17 |
| `menu_handlers.py` | MENU 菜单 | 66 |
| `gap_handlers.py` | pvpGetGp 等 4 个 | 4 |
| `refle_handlers.py` | 按摩 | 3 |
| `serial_handlers.py` | 序列码 | 2 |
| `fitness_handlers.py` | 健身 | — |
| `training_handlers.py` | **训练**（trainingList） | 1 |

注册方式：`main.py` 里 `xxx_handlers.install(RESPONSE_HANDLERS[, _master_config])`

### 三个关键中间件
- `ip_control.py` —— 白名单门（whitelist 模式）。`/api/v1/*` 豁免、loopback/RFC1918 永远放行
- `admin_guard.py` —— `/__admin/*` 判据是**有没有 cf-connecting-ip**，不是对端 IP
- 重复斜杠折叠 —— 客户端 URL 尾部是 `/` 填充的

### 响应头（每个 Proteus 响应都要有）
| header | 值 | 客户端读取点 |
|---|---|---|
| `x-ticket` | `ag2-local-usertoken-0001` | `ProteusLoginResponse.OnSuccess` @0x23C2520 |
| `x-server-version` | `5.9.1` | 同上 |
| `x-server-time` | Unix 秒字符串 | `MeloNetworkManager.PostConnectionTask` @0x18199E0 |
| `x-master-version` | **空串**（`_changed` 恒 false） | 同上 |

---

## 2. 数据表速查

### VR 相关
| 表名 | 行数 | 关键字段 | 备注 |
|---|---|---|---|
| `vr_rounge` | 21 | `character_id`, `position{x,y,z}` | **VRラウンジ 用**。原值随官方下线丢失，见 §4.1 |
| `vr_dressing` | 19 | `character_id`, `camera_position{initial,front,left,right,remote_left,remote_right}`, `disabled` | **真数据**，`front` 全是 `(0, 1.35, 3.45)` |
| `vr_sleep` | — | `vr_sleep_id`, `detail` | VR添い寝 |
| `vr_karaoke` | 18 | `vr_karaoke_id`, `story_data_id` | VR 卡拉OK |
| `vr_water_stage/flying/item/situation` | 16/5/2/20 | — | 水鉄砲（**构造的**，非还原） |
| `summer_vacation_contents` | 3 | `type` | 0=VR_WATER 1=REFLE 2=FITNESS（构造的） |
| `mypage_idle_motion` | 198 | `mypage_idle_motion_id`, `character_id`, `switch_character_id`, `gadget[]`, `place_type`, `vr`, `sub_motions` | **vr=true 的 78 行 / 21 角色，每个角色 place_type 0-3 齐全** |
| `mypage_reaction_motion` | 7476 | — | |
| `mypage_idle_voice` | 387 | `voice_id` | |
| `mypage_background` / `sub_character_motion` / `login_motion` | 20 / 2 / 3441 | — | |

### 解锁
| 表名 | 行数 | 关键字段 | 备注 |
|---|---|---|---|
| `content_unlock` | 11 | `content_unlock_id`, `unlock_contents[]`, `transition_type`, `conditions` | **`unlock_chara_vrdressing` 的 conditions 全空 = 无条件** |
| `userContentUnlock` | 状态调用 | 返回 `content_unlock[]`（含 `unlock_chara_vrdressing`） | 服务端**已返回**该条目 |
| `quest_mission` | **0** | — | 骨架表，塔/活动会踩 |
| `quest_chapter` | 8 | `quest_chapter_id`, `area_ids`, ... | 主线章节 |

### 常见陷阱
- **`user*` 前缀的表会被 `user_state.json` 遮蔽** —— 改了 `master_config` 里的 `userXxx` 完全没效果，要改**两个**文件
- **非 `user*` 的表（如 `pickup_story`）改 `master_config` 有效，但必须重启服务端**
- **masterGet 的调用名必须等于表名**（用别名测试会全落空）
- **一个请求体可以多调用**，但同批次必须全部有 handler（多合一连接）

---

## 3. 客户端 IL2CPP 关键 RVA

### VR ラウンジ / Mypage
| 符号 | RVA | 说明 |
|---|---|---|
| `MypageVRDisplay._SetupCamera` | **0x1ADBF34** | 读 `vr_rounge.position` → `set_basePosition` |
| └ 判空 `cbz x0, 0x1ADC064` | 0x1ADBFC8 | 查不到 → **三个值一个都不写** |
| └ `ldp s0,s1,[x20,#0x18]` + `ldr s2,[x20,#0x20]` | 0x1ADBFFC / 0x1ADC000 | position.x/.y/.z |
| `MypageVRDisplay._SetupModels` | 0x1ADBE98（MoveNext 0x1AE20E4） | 调 `SetupVRCharacterModels` |
| `MypageModelManager.SetupVRCharacterModels` | 0x20145A8（MoveNext **0x201D834**） | 放角色模型 |
| `MypageModelManager._SetUpCharaPlaces(int)` | **0x20161D4** | **设角色站位** |
| `MypageVRDisplay._GetVRResourceNames` | 0x1ADE34C（谓词 `b__67_0` **0x1ADEE58**） | 遍历 `mypageStoryList` 的 list |
| `MypageVRDisplay._RemoveOtherProps` | 0x1ADD510 | 移除其余道具 |
| `MypageVRDisplay.MypageStoryInfo.get_gadget` / `get_content` | 0x1AE2054 / 0x1AE1010 | **都有 cbz 判空** |
| `MypageVRDisplay._MoveCameraPosition(MypageVRIcon)` | 0x1ADE498 | **点图标时把相机 x/z 换成图标位置** |
| `MasterInfo.GetVrRoungeInfo(string)` | 0x15C4F80 | `dictionary.TryGetValue(characterId)`，字典在 `+0x350` |
| `MeloDataManager.UpdateVrRoungeMaster` | 0x1626618 | → `SetupVrRounge` @0x15C4E70 |
| `SetupVrRounge` | **0x15C4E70** | `Dictionary.Add(character_id, new VrRoungeInfo(row))`，**无空值检查** |
| `VrRoungeInfo` 布局 | dump.cs:542307 | `data`@0x10, **`position`(Vector3 值类型)@0x18** |
| `MypageStoryListRequest.CreateAPI` | 0x1C3DCE4 | 参数 = character_id |
| `MypageStoryListConnection..ctor` | 0x1D40438 | |

### 相机（通用）
| 符号 | RVA | 说明 |
|---|---|---|
| `GameCameraController.set_basePosition` | **0x1F114A4** | 被 106 处调用 |
| `GameCameraController.set_baseRotationEulerAngles` | 0x1F1157C | |
| `MoveToCharacterFront(int)` | **入口 0x1A103A4** | **公式：相机 = 角色 + (sin(yaw)×2.64, 1.2, cos(yaw)×2.64)** |
| `SetupCharacterCameraLocation(bool)` | 0x19A4B88 | 同族公式 |
| `_SetCurrentDirectionPositionToBaseCamera` | 0x1A0F7F4 | 读 `get_basePosition()` 存到 this+0x2c |
| **距离常量 2.64** | `.rodata` **0x3120BB8** | |
| **高度常量 1.2** | `.rodata` **0x311EB48** | |
| `INIT_CAMERA_ANGLE` | `MypageVRDisplay..cctor` 0x1ADEBA0 → (0, 180, 0) | VR 固定朝向，不用给 |
| `BACK_MOITON_CAMERA_LEVEL = 1.32` | 0x3121458 | 背面机位高度 |

### 网络 / 响应头
| 符号 | RVA |
|---|---|
| `ProteusLoginResponse.OnSuccess` | 0x23C2520 |
| `Network.LoginResponseAPI<TDto>.OnSuccess` | 0x245A26C |
| `ProteusData.get/set_AccessToken` | 0x23C2104 / 0x23C2168（**set 无调用者**） |
| `RequestProteusAPI.GenerateHeaderParameter` | 0x23C3B20 |
| `MeloNetworkManager.PostConnectionTask` | 0x18199E0 |
| `TimeInfo.GetLocalUnix` / `ConvertUTCToUnix` | 0x220B620 / 0x220B250 |
| `MasterVersionInfo.UpdateMasterVersion` | 0x1D327B0 |

### 多合一连接
- `AbstractMeloApiConnection.OnConnectionSuccess`：`<T>`=0x24547E8 / 2参=0x2454D44 / 3参=0x24552F4 / 4参=0x24558F8
- **判据在消费者回调里**，不在框架里（回调返回 bool）
- 例：`PlaybackDisplay.<_SetupStoryData>b__42_0` @0x1DA3148，四个 DTO 各一条 `cbz → return false`

---

## 4. 未解决 / 待确认（改之前先读这一节）

### 4.1 `vr_rounge` 的 position = **相机世界坐标** ✅ 2026-10-05 推导完成

**结论**：`position` 喂 `GameCameraController.set_basePosition` → 它就是**相机世界坐标**。

**角色站位是另一套**（`MypageModelManager` 的静态字典）：

```
MypageModelManager..cctor @ 0x201B3E8
  _characterPositionList = Dictionary<MypagePlaceType, Vector3>   // 偏移 0x0
      CAMERA_FRONT(0) = (0, 0, -1.14)   ← 唯一带偏移的；常量在 .rodata 0x3122288
      TV(1)           = (0, 0, 0)       ← 其余三个用场景锚点
      KITCHEN(2)      = (0, 0, 0)
      YOGA_MAT(3)     = (0, 0, 0)
  _randomPositionList = {TV, KITCHEN, YOGA_MAT}                    // 偏移 0x8
```

**相机朝向**：`INIT_CAMERA_ANGLE = (0, 180, 0)`（`MypageVRDisplay..cctor`）→ 朝 **−Z** 看。

**推导**（三方互证，见 §4.1b）：
```
VR 模式下角色被客户端钉在 (0, 0, 0)，房间也加载在原点
相机朝向固定 (0, 180, 0) → 面向 -Z
  ⇒ 相机必须在 x≈0、z > 0
取景距离常量 2.64（.rodata 0x3120BB8）、高度 1.2（0x311EB48，官方 MoveToCharacterFront 同款）
  ⇒ 当前值 = (0, 1.2, 2.64)   ← 几何上自洽的解
```

**⚠️ 我走过的弯路（别再犯）**：曾把 `_characterPositionList[CAMERA_FRONT] = (0,0,-1.14)`
当成 VR 里的角色位置，据此推出 z=1.5 —— **错**，那个字典在 VR 下不走（§4.1b），
角色实际在原点。**判断角色位置必须看 `_SetModelTransform` 的 isVR 分支，别看座位表。**

**「两个角色站同一个地方」与 `vr_rounge` 无关** —— VR 下所有角色都被摆在 `(0,0,0)`
（`_SetModelTransform` @0x201606C 的 VR 分支硬编码 `Vector3.zero`），
**改 `vr_rounge` 永远不会让她们分开**。

**⚠️ 陀螺仪**：ジャイロモード 下相机朝向由手机姿态决定，**手机平放会朝下看**
（我前面就栽在这，白改了十几次）。观察时手机要竖起来。
**界面左上角可以切 `ジャイロ` / `スワイプ`** —— 切到スワイプ 就由手指控制朝向，排查时先切这个。

### 4.1b VR 模式下角色位置**恒为 (0,0,0)**，且朝向不可控 ✅ 2026-10-05 反汇编确认

`MypageModelManager._SetModelTransform(CharacterModelParam)` @ **`0x201606C`**：

```asm
0x20160B4  ldr  w8, [x19, #0x18]     ; param.modelIndex
0x20160BC  b.eq #0x20161B8           ; == -1 → 直接返回，不设位置
0x20160C4  ldrb w23, [x20, #0x29]    ; this.isVR
0x20160DC  cbz  w23, #0x2016110      ; ★ 非 VR 才走座位字典
--- isVR == true ---
0x20160E4  fmov s0, wzr / s1, wzr / s2, wzr     ; 位置 = (0, 0, 0)
0x201610C  b    #0x2016158
--- isVR == false ---
0x2016144  ldr  w1, [x19, #0x1c]     ; param.placeType
0x2016150  bl   #0x2a8e390           ; _characterPositionList[placeType]
--- 共同 ---
0x2016164  bl   #0x1fa2160           ; SetCharacterPosition(modelIndex, pos)
0x20161A0  bl   #0x27ce640           ; Quaternion.get_identity()
0x20161B4  bl   #0x1fa22e8           ; SetCharacterRotation(modelIndex, identity)
```

**结论**：
- **VR ラウンジ 里所有角色都在 `(0,0,0)` → 必然重叠**。这是客户端行为，
  `_characterPositionList`（`CAMERA_FRONT`/`TV`/`KITCHEN`/`YOGA_MAT`）**只服务非 VR 的マイページ**。
- **朝向恒为单位四元数** —— 服务端给不了旋转，看到正面/背面完全由**模型资源本身的朝向**决定。
- 用户观察到的「两个模型，移动位置就一个」更可能是**切角色时旧模型没销毁**，
  查 `DisableViewCharacterModels` / `_RemoveOtherProps` 的清理时机，
  而不是数据问题 —— **别再改 `vr_rounge` 的 x 去试图分开她们。**

### 4.1c 宿舍（部屋）已修 ✅ 2026-10-05

根因：`room_idle_motion` / `room_motion_set` 两张表只有 1 行**空骨架**（id 全是空串），
且 `userFurnitureSet.sets[*].furnitures` 为空 → `PickupCharacterMotions` @0x1B4A0F0
的候选动作列表 = ∅ → 报「モーションの選定時にエラーが起こった」，界面约 4 秒自动退出。

修法（`tools/_fix_room.py`，已 `--apply`）：
- `room_motion_set` = `crm_idle_01`，`motion_id = "myr_{character_id}_idle-10_lp"`，
  23 个角色（资源 `assets/mot/myr/<chara>/idle-10/lp.unity3d` 全部存在）
- `room_idle_motion` = 指向它，`grid_size = 1x1`
- 1 階摆上**玩家真正拥有的** 10 件家具（桩里那套 `_01` 后缀和玩家持有的 `_03/_04/_05/_06` 对不上）

### 4.1e ★★★ VRラウンジ 的正确玩法（用户 2026-10-05 亲口描述）

> 「我的休息室靠**视角移动到确定的三个地方**，每个地方将视角放在**模型人物的身上**，
> **响应一段时间后，角色会正对你打招呼**」

代码侧完全对应：
- **三个地方 = `MypagePlaceType` 的 `TV`(1) / `KITCHEN`(2) / `YOGA_MAT`(3)**
  （就是自己房间里的电视机前 / 厨房 / 瑜伽垫）
- **视角移动** = `MypageVRDisplay._MoveCameraPosition(MypageVRIcon)` @`0x1ADE498`：
  ```asm
  0x1ADE504  get_position()                 ; 图标的世界坐标
  0x1ADE518  ldr s10, [0x3121458]           ; 1.32  ← 背面机位（icon+0x3c != 0 时）
  0x1ADE524  ldr s10, [x20, #0xa8]          ; 否则用 _defaultCameraLevel（= vr_rounge.position.y）
  0x1ADE560  set_basePosition(icon.x, 高度, icon.z)   ; ★ 相机 x/z 直接取图标位置
  ```
- **打招呼** = `MypageVRIcon.<StandByActive>d__42` @`0x1AE3658`，
  配套常量 `MOVE_START_TIME = 2`（移动 2 秒）、`ACTIVE_TIME = 0`、
  `CAMERA_FRONT_DISTANCE = 0.5`、`CAMERA_FRONT_MARGINE = 0.2`、`GROUND_DISTANCE = 0.1`

**⚠️ 现状（为什么玩不起来）**：
`_characterPositionList` 里 **TV / KITCHEN / YOGA_MAT 三个位置全是 `(0,0,0)`**
（`..cctor` 里三条 `fmov sN, wzr`，不是数据丢失，就是硬编码 0），
再加上 VR 分支把角色一律钉在 `(0,0,0)` → **三个机位看到的是同一对重叠角色**。

**补丁方案（已备好、**未执行**）**：`tools/_patch_vrseats2.py`
只把 TV 的 x/z 常量改成 `1.0 / 0.5`（y 保持 0 —— 改 y 会让角色悬空）。
已验证编码：`fmov s0, #1.0` = `0x1E2E1000`、`fmov s2, #0.5` = `0x1E2C1002`；
可用立即数只有 `0.5 / 1.0 / 1.5 / 2.0 / -1.0`（3.0 以上不在 imm8 范围内）。

**⚠️ 生效前提（未验证，必须先上机确认）**：
本补丁只对**非 VR 分支**（走 `_characterPositionList`）生效。
若这些场景里 `isVR == true`（走硬编码 `(0,0,0)`），补丁**完全无效** ——
那需要方案 1：把 `0x20160DC` 的 `cbz w23, #0x2016110` 改成无条件 `b`（风险高，上次同类补丁把场景打空过）。

### 4.1g 加载漫画时有时无 = `IsCached` 补丁 + 本地缺图 ✅ 2026-10-05 实证

**现象**：加载画面的漫画**时好时坏** —— 有时正常（截到过《猫の国へようこそ》），
有时空白（只有 `NOW LOADING` 和背景）。

**机制**：
- `tip` 表 MANGA 组有 **102 条**，`GetRandomTip` 每次**随机选一条**
- 设备上只有其中**一部分**图，随机到没有的就空白 → 表现为「时有时无」
- 装机版 `base_restored.apk` 带 `IsCached` 补丁（`0x1F83F88 = 52800040` = `mov w0,#2`
  = `CacheState.Latest`）→ 客户端认为「一切已缓存」，**缺的图不会去下载**，
  而是**无限等待**（不是报错，是静默空白）

**服务端侧已就绪**：`requests.jsonl` 里 333 条资源请求 (`/v1/ab/...`) **全部 `hit=True`**；
`octo_assets` 有 245,556 个 bundle 可供下载。**缺的只是客户端不开口要。**

**修法**：`tools/_patch_uncache.py` —— 把 `0x1F83F88` 写回原始指令 `F81C0FF7`。
`0x1F8415C`（IsExpired）**保持补丁不动**（官方 CDN 已死，回退它反而会让本地资源被判失效）。
成品：`D:\ag2work\ag2_uncache_aligned.apk`（87.3 MB，已签名，**待安装**）。

**⚠️ 排查手法**：查「客户端有没有请求过某个资源」用
`tools/_find_blob_requests.py <关键字>` —— 它扫 `requests.jsonl` 里 `/v1/ab/` 的条目。
**「0 条请求」= 客户端压根没开口**（而不是服务端给不出），这能一眼分开两类问题。

### 4.1h 服务端 `blob_index()` 饿死请求线程（已修）✅ 2026-10-05

**症状**：**每次重启服务端后，游戏就进不去** —— 客户端发到 `/login` 就停，
永远不发 `/api`。用户看到的是标题画面卡住 / 反复重试。

**根因**：`main.py` 的 `blob_index()` 用纯 Python `os.walk` 遍历
`octo_assets/v1`（245,556 个文件，**98 秒**）。虽然它跑在后台线程
（`_warm_blob_index`，模块加载时启动），但**循环从不主动让出 GIL**，
把请求线程饿死 —— `/api` 那 **72 MB** 的响应来不及生成，客户端超时退出。

**修法（两处）**：
1. **每 128 个目录 `time.sleep(0.01)`** 让出 CPU（总开销 ~+3 秒）
   → 实测索引期间请求从 **90 秒**降到 **50 毫秒**
2. **索引落盘缓存** `octo_assets/blob_index.pkl`（18.1 MB，用资源树 mtime 做指纹）
   → 下次启动直接加载；强制重建设 `AG2_BLOB_INDEX_REBUILD=1`

**判据**：服务端 stdout 里的
`[offline] indexed 245,556 blob entries ... in 98.0s` /
`[offline] blob index loaded from cache: ... in 0.xx s`

### 4.1f VR着替え 的锁 = **客户端单位 bug**，服务端无解 ✅ 2026-10-05 实证

链路（全部反汇编，装机 .so `96cb979b…`）：

```asm
IsReleasedVRDressing @0x1D535D8
  0x1D5362C  bl  #0x19c17f8      ; get_VR_DRESSING_RELEASE_DATE()
  0x1D53668  bl  #0x15e5900      ; TimeInfo.get_Now()   ← 单位【秒】(≈1.78e9)
  0x1D53670  cmp x0, x19
  0x1D53674  cset w0, hi         ; 返回 Now > RELEASE_DATE

get_VR_DRESSING_RELEASE_DATE @0x19C17F8
  0x19C1858  ldr x9, [...]       ; key = 'vr_dressing.term.start'
  0x19C186C  bl  #0x1ac9b34      ; GetTimestamp(settings, key, 0)
  0x19C1884  mov w1, #0xd        ; totalWidth = 13
  0x19C1888  mov w2, #0x30       ; pad = '0'
  0x19C1890  bl  #0x25a0cac      ; PadRight(13, '0')  ← 1030338400 → 1030338400000
  0x19C1898  bl  #0x2d2380c      ; ulong.Parse
```

**秒 vs 毫秒混比：`1.78e9 > 1.03e12` 恒为假 → 这个判据永远说「没发布」→ 锁。**
服务端把 `term.start` 填任何值都过不了。

**⚠️ 千万别填 0**（2026-10-05 实测）：`0x19C1880  cbz x0, #0x19c18a8`、
`0x19C18A8  bl #0x15481a4`（**NRE 桩**）→ 客户端整批主数据解析失败 →
标题画面卡死、日志 `client.convert.json Data convert error JSON`。
**正确值是 `1030338400`（游戏能进，换衣锁着）。**

**唯一可行的修法**：客户端单指令补丁，把
`0x1D53670 cmp x0,x19` / `0x1D53674 cset w0,hi` 改成 `mov w0,#1` / `nop`，**未执行**（需用户点头）。

### 4.1d deck_name 空串（每天登录一次 `Enum Parse Failed:DeckType` + NRE）✅ 2026-10-05

`userSpiritDeck.spirit_deck[0].deck_name` 与 `userGroup.current` 是空串。
`GameEnumExtend.Parse<DeckType>("")` 失败后落回默认值，随后
`MeloDataManager+<DelaySaveMaster>d__123` 在空 deck 上取属性抛 NRE。
9 个存档共 18 处，`tools/_fix_deck_names.py --apply` 补成 `DECK1`。

### 4.2 VR着替え 显示锁 🔒
- 服务端 `userContentUnlock` **已经返回** `unlock_chara_vrdressing`
- `content_unlock` 表里它的 `conditions` **全空**（无条件）
- `vr_dressing.disabled` 全是 False
- **官方解锁条件**：メインクエスト第7章クリア
- **未定位**：客户端到底检查什么。候选：`quest_mission`（**0 行**）、主线进度数据、别的标志位

### 4.3 其他用户报过但未定位的
- 宿舍（部屋）「修不好」
- VR水鉄砲「敌人没有」—— FACT 记服务端 8/8 判据全过，怀疑资源未到设备
- 背包素材缺失
- 战斗界面素材乱码
- 闹钟「本地实现」

**⚠️ 这四个用户没给具体现象。改之前必须先问清楚「在哪一屏、看到什么」，否则方向一错就是十几轮。**

---

## 5. 已知陷阱（全项目通用）

| 陷阱 | 说明 |
|---|---|
| **空数组 = null** | 一族 DTO 实现 `ISerializationCallbackReceiver`，`OnAfterDeserialize` 把空数组改成 null。已知：`BattleCardDto` `BattleDeckCardDto` `RewardDto` `PvpSpecialRuleDto` |
| **`RewardDto` 没有安全空值** | 已验证的答案就是 `None` |
| **单对象 getter 恒 null** | 骨架行空 id 被 `IsNullOrEmpty → continue` 跳过 |
| **`bl 0x15481A4` = NRE 桩** | 看到 `cbz xN, <跳向它的地址>` 就是必崩分支 |
| **`who_calls.py` 只扫 `bl`** | 漏尾调用 `b`，用 `_who_calls_bb.py` |
| **枚举字符串要写成员名** | `GameEnumExtend.Parse<T>` 例外：**JSON 反序列化的枚举必须发整数** |
| **改 `master_config` 必须重启服务端** | 启动时读进内存 |
| **改桩后必须跑 `_verify_all_stubs.py`** | 拿 `MeloResponseDto` 的 560 字段当权威映射 |
| **`build_empty_responses.py` 不能全量重跑** | json 里有 21 个键它不生成 |
| **PS 5.1 读含中文文件会乱码** | 用 Read/Write/Edit 工具，别用 Get-Content/Set-Content |

---

## 6. 常用命令

```powershell
# 改表 → 重启服务端（必须）
cd D:\ag2severs
uv run python tools/build_vr_rounge.py --set 0,1.2,2.64 --apply
& "D:\ag2severs\tools\start_server.ps1"

# 看某个调用返回什么（不碰设备）
uv run python tools/_probe_calls.py <调用名>

# 看服务端收到的最近请求
uv run python tools/_peek_recent.py 10
uv run python tools/_peek_calls.py <调用名>

# 反汇编（cd 到桌面 tools）
cd "C:\Users\风过了，我也该走了\Desktop\ag2\tools"
uv run --with capstone python disasm.py 0x1ADBF34
uv run --with numpy python which_method.py 0x1A10538

# 拉设备日志（排查第一步）
& "D:\ReverseTools\platform-tools\adb.exe" shell "su -c 'cat /data/data/jp.co.cyberagent.alternajp/Private*/logs/app_log_YYYY-MM-DD.log'" | Out-File -Encoding utf8 D:\ag2work\ag2log.txt
```
