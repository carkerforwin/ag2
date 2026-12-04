"""训练（トレーニング）的列表接口 —— 补上 `trainingList`。

为什么需要
----------
客户端冷启动会 `masterGet` 一大堆表，但 `trainingList` **不是 masterGet**，
它是一个普通 API 调用（`{"trainingList":{"method":"trainingList","data":{}}}`），
实测被调 106 次。而主表那边 `trainingList` 是 **0 行**，dispatch 顺序
（RESPONSE_HANDLERS -> state -> cfg -> empty_responses）落到了 cfg，
于是客户端收到的是 `{"data": []}`。

问题是 `TrainingListResponseDto`（dump.cs:457959）的字段**不叫 data**：

    public TrainingListTrainingsResponseData[] trainings;   // 0x10
    public TrainingListCheersResponseData[]    cheers;      // 0x18
    public TrainingListFramesResponseData[]    frames;      // 0x20

`{"data": []}` 里三个字段一个都没有 → 全 null。同族的 `trainingStart` /
`trainingEnd` / `trainingCancel` / `trainingShortcut` 都已经在 `menu_handlers`
里实现了，只有 `List` 漏了 —— 和 `refleEnd` 是同一类「家族不完整」。

数据从哪来（哪些是真实的、哪些是构造的）
----------------------------------------
**真实的：**
  · 三个难度名 —— localization 原词条：
        training.menu.title.normal  通常トレーニング
        training.menu.title.hard    上級トレーニング
        training.menu.title.expert  超級トレーニング
  · `category` 取值 —— `TrainingCategory { STRETCH=0, HULAHOOP=1, ROPE=2, KENDO=3, YOGA=4 }`
  · `type` 取值 —— `TrainingType { NORMAL=0, HARD=1, EXPERT=2 }`
  · 动作资源 `mot_myr_cmn_training-01..06,09,11_lp` 在 Octo 树里全部存在

**构造的（原表随官方下线，离线包 102 个缓存里没有 trainingList）：**
  · `training_id` —— 客户端不校验格式（它只是拿去做字典键），所以取可读的名字
  · `need_time` / `point` —— 时长（秒）与亲密度点，按「难度越高越久越多」给
  · `consumptions` —— 给 9 个空数组。注意 `ConsumptionDto` 实现了
    ISerializationCallbackReceiver，空数组会被改写成 null；客户端对消费为空的
    情况有处理（`trainingConfirm` 是可选弹窗），所以安全。

    import training_handlers
    training_handlers.install(RESPONSE_HANDLERS, _master_config)
"""

# 三个难度：名字取 localization 原词条，动作取 Octo 树里真实存在的编号
_TRAININGS = [
    {"id": "training_normal", "type": 0, "category": 0,   # STRETCH
     "motion": "mot_myr_cmn_training-01_lp", "need_time": 3600, "point": 10},
    {"id": "training_hard", "type": 1, "category": 0,
     "motion": "mot_myr_cmn_training-02_lp", "need_time": 10800, "point": 30},
    {"id": "training_expert", "type": 2, "category": 0,
     "motion": "mot_myr_cmn_training-03_lp", "need_time": 21600, "point": 60},
]

# 中文译名取 localization 里已有的词条（已汉化）：
#   training.menu.title.normal  普通训练
#   training.menu.title.hard    高级训练
#   training.menu.title.expert  超级训练
_NAMES = {
    0: "普通训练",
    1: "高级训练",
    2: "超级训练",
}

# frames（训练栏位）/ cheers（应援道具）正常情况下从 master_config["trainingList"]
# 读；这两个兜底只在主数据缺那一项时生效。
# ★ frame_id 必须是**纯数字字符串**，且从 "1" 连续递增。
#   `TrainingTopDisplay._ValidationAndConvertInfo` @0x1F91FB0 对每条
#   frame_id 调 `int.TryParse`，并要求解析值 == index+1（0x1F91FCC）。
#   `frame_01` 会让 TryParse 失败 -> 整个训练初始化返回 false。
_FALLBACK_FRAMES = [{"frame_id": "1"},
                    {"frame_id": "2"},
                    {"frame_id": "3"}]

_FALLBACK_CHEERS = [{"cheer_id": "cheer_01", "name": "应援（小）",
                     "shortcut_time": 0, "need_point": 0},
                    {"cheer_id": "cheer_02", "name": "应援（中）",
                     "shortcut_time": 300, "need_point": 0},
                    {"cheer_id": "cheer_03", "name": "应援（大）",
                     "shortcut_time": 900, "need_point": 0}]


def _consumptions_empty():
    """ConsumptionDto 的 9 个数组字段全给空。

    这些字段名照 dump.cs:451846 抄的（point/set/item/multi_item/quartz/
    exchange_material/paid_quartz/key_item/partner_pt）。
    """
    return {"point": [], "set": [], "item": [], "multi_item": [], "quartz": [],
            "exchange_material": [], "paid_quartz": [], "key_item": [],
            "partner_pt": []}


def install(handlers, master_config):
    # ★★ frames / cheers 绝不能给空数组（2026-10-07 修的）。
    # `TrainingActiveParameter.FrameList` 直接吃 `frames`，空列表会让
    # `TrainingActiveFocusUIController.OnSetup` 空引用 —— 协程从
    # `TrainingTopDisplay.OnHomeEnableComplete` 里断开，训练界面永远停在加载漫画页
    # （app_log 里表现为 client.validation_error + NullReferenceException）。
    # 当时这里给 `[]` 的理由是「客户端对空列表有判空」，对 cheers 成立，对 frames 不成立。
    # 主数据的 `trainingList` 表里本来就有 frame_01..03（= 首页按钮上的「空位3」）
    # 和 cheer_01..03，直接透传即可。
    # main.py 传进来的是 `_master_config` 这个**函数**（带 mtime 缓存），
    # 不是 dict —— 同族的 shop_handlers.bind_config 收的也是它。
    # 这里在 install 时求值一次就够：frames/cheers 是静态主数据。
    cfg = master_config() if callable(master_config) else master_config
    tl = (cfg or {}).get("trainingList") or {}
    frames = tl.get("frames") or _FALLBACK_FRAMES
    # ★★ cheers 绝不能是空数组（2026-10-19 实证）。
    # `TrainingInfo.Update(cheers)` @0x15EE228：
    #   0x15EE270  cbz x19, #0x15ee360   ; list == null
    #   0x15EE274  ldr x8, [x19,#0x18]
    #   0x15EE278  cbz x8, #0x15ee360    ; Length == 0
    #   0x15EE360  mov w0, wzr           ; -> 返回 false
    # 而 `TrainingTopDisplay._ValidationAndConvertInfo` 在 0x1F91F4C
    # `tbz w0,#0` 上直接判失败 -> Onfinished(false) -> `_dataloaded=false`
    # -> OnHomeEnableStartCoroutine state 4 在 0x1F95304 `cbz w8` 提前结束
    # -> SetFirstUI 从未执行 -> `_firstParam`(0xA8)=null
    # -> OnHomeEnableComplete 调 `_ExecuteChange(null)`
    # -> TrainingActiveFocusUIController.OnSetup(null) 的 `cbz x1` -> NRE。
    # 所以空 cheers 不是「只影响应援菜单」，它会拖死整个训练界面。
    #
    # ★ cheer_id 必须是 TrainingDefine.CheerItem 的**成员名**
    #   （dump.cs:619017：UNDEF=0 PLUM=1 DRINK=2 PAN=3 JELLY=4 BOWL=5）。
    #   给 `cheer_01` 会打 `Enum Parse Failed! type:CheerItem value:cheer_01`。
    _CHEER_IDS = ("PLUM", "DRINK", "PAN", "JELLY", "BOWL")
    cheers = []
    for _i, _row in enumerate(tl.get("cheers") or []):
        _r = dict(_row)
        _r["cheer_id"] = _CHEER_IDS[_i % len(_CHEER_IDS)]
        cheers.append(_r)
    if not cheers:
        cheers = [{"cheer_id": cid, "name": "", "shortcut_time": 0,
                   "need_point": 0} for cid in _CHEER_IDS[:3]]

    # ★★ 必须返回**全部 5 个 category**（2026-10-19）。
    #
    # 客户端 `TrainingMenuSelectUIView` 有 5 个分类槽位（TrainingCategory
    # STRETCH=0 / HULAHOOP=1 / ROPE=2 / KENDO=3 / YOGA=4）。旧实现只回 3 条
    # 硬编码训练且 `category` 全是 0 —— 于是只有第 1 个槽位拿到数据，
    # 其余 4 个槽位显示 prefab 里的硬编码占位文本「剣道」（= 用户看到的
    # 「单位名重复」）。这是**显示层**的重复，不是数据里真有 4 条剣道。
    #
    # 主数据 `trainingList.trainings` 本来就有完整的 15 条（5 类 × 3 难度），
    # 直接透传即可。`TrainingMenuInfo.Create` @0x15EE114 只做字段拷贝，
    # 名字取 `name`（get_name @0x15EE748 -> _dto.name）。
    #
    # `resource_id` 是动作资源名（mot_myr_cmn_training-NN_lp）。
    # 主数据里这一列是空串，这里**按 category 与 training_motion 表保持一致**：
    #   STRETCH 0 -> 01      HULAHOOP 1 -> 02
    #   ROPE    2 -> 03      KENDO    3 -> 11
    #   YOGA    4 -> 05
    _CAT_MOTION = {
        0: "mot_myr_cmn_training-01_lp",
        1: "mot_myr_cmn_training-02_lp",
        2: "mot_myr_cmn_training-03_lp",
        3: "mot_myr_cmn_training-11_lp",
        4: "mot_myr_cmn_training-05_lp",
    }
    _MOTIONS = tuple(_CAT_MOTION.values())

    def training_list(state, data):
        rows = tl.get("trainings") or []
        trainings = []
        for i, r in enumerate(rows):
            if not isinstance(r, dict):
                continue
            trainings.append({
                "training_id": r.get("training_id") or "",
                "name": r.get("name") or "",
                "need_time": r.get("need_time") or 0,
                "point": r.get("point") or 0,
                "category": r.get("category") or 0,
                "type": r.get("type") or 0,
                "consumptions": r.get("consumptions") or _consumptions_empty(),
                "resource_id": (r.get("resource_id")
                                or _CAT_MOTION.get(r.get("category") or 0, "")),
            })
        if not trainings:
            # 主数据缺表时的兜底（旧行为）
            for t in _TRAININGS:
                trainings.append({
                    "training_id": t["id"],
                    "name": _NAMES.get(t["type"], ""),
                    "need_time": t["need_time"],
                    "point": t["point"],
                    "category": t["category"],
                    "type": t["type"],
                    "consumptions": _consumptions_empty(),
                    "resource_id": t["motion"],
                })
        return {"trainings": trainings,
                "cheers": list(cheers),
                "frames": list(frames)}

    handlers["trainingList"] = training_list

    # ★★ trainingMultiStart —— 训练界面主路径，原来没有 handler（2026-10-19）。
    #
    # 客户端点 START 发的是**批量**接口，不是单个 trainingStart：
    #   TrainingMultiStartRequest.body -> {"trainings": [
    #       {training_id, character_id, frame_id}, ... ]}
    #   TrainingMultiStartResponseDto 只有 `success` 一个字段（dump.cs:458064）。
    #
    # 旧行为：没有 handler -> 落到 empty_responses 的 `{"success": true}`，
    # 状态一个字都没写。客户端紧接着重读 `userTraining` 拿到空列表，
    # `TrainingTopDisplay+<TrainingMotionLoad>d__50.MoveNext` 就 NRE
    # （app_log 01:12:59：client.validation_error=ac60f8 + NRE）。
    #
    # 写入格式必须和 `menu_handlers.training_start` 一致：
    #   {character_id, frame_id, training_id, time:{start, shortcut}}
    # `time.start` 必须是真实毫秒时间戳 —— 0 会让 `_GetShortestTime()`
    # 算出负的剩余时间并在 `TimeSpan.FromMilliseconds` 溢出。
    import time as _time

    def _now_ms():
        return int(_time.time() * 1000)

    def training_multi_start(state, data):
        rows = state.get("userTraining")
        if not isinstance(rows, dict):
            rows = {}
            state["userTraining"] = rows
        lst = rows.get("training")
        if not isinstance(lst, list):
            lst = []
            rows["training"] = lst

        items = []
        if isinstance(data, dict):
            items = data.get("trainings") or []
        if not isinstance(items, list):
            items = []

        for it in items:
            if not isinstance(it, dict):
                continue
            cid = it.get("character_id") or ""
            fid = it.get("frame_id") or ""
            tid = it.get("training_id") or ""
            # 一个角色只占一个训练位：重复开始就是替换
            lst[:] = [r for r in lst
                      if not (isinstance(r, dict)
                              and cid and r.get("character_id") == cid)]
            lst.append({
                "character_id": cid,
                "frame_id": fid,
                "training_id": tid,
                "time": {"start": _now_ms(), "shortcut": 0},
            })
        print("[training] multiStart %d 条 -> userTraining.training=%d"
              % (len(items), len(lst)), flush=True)
        return {"success": True}

    handlers["trainingMultiStart"] = training_multi_start

    # ★★ trainingMultiEnd —— 同样原来没有 handler（2026-10-19）。
    #
    # 客户端 `TrainingCompleteController.<>c__DisplayClass11_0.<RequestComplete>b__1`
    # 会对响应做 `new List<TrainingMultiEndListResponseData>(dto1.list)`：
    #   ArgumentNullException: Value cannot be null. Parameter name: collection
    # （app_log 01:42:08）。所以 `list` **必须是数组，不能是 null，也不能缺**。
    #
    # `TrainingMultiEndResponseDto.list`（dump.cs:458023）每项：
    #   { rewards: RewardDto, character_id }
    # 空数组是安全的做法 —— 不发放奖励，但流程能走完。
    #
    # 请求 `TrainingMultiEndRequest._character_ids`（dump.cs:486417）-> {"character_ids": [...]}
    def training_multi_end(state, data):
        ids = []
        if isinstance(data, dict):
            ids = data.get("character_ids") or []
        if not isinstance(ids, list):
            ids = []
        ids = [x for x in ids if isinstance(x, str)]

        node = state.get("userTraining")
        if not isinstance(node, dict):
            node = {}
            state["userTraining"] = node
        lst = node.get("training")
        if not isinstance(lst, list):
            lst = []
        before = len(lst)
        if ids:
            lst[:] = [r for r in lst
                      if not (isinstance(r, dict)
                              and r.get("character_id") in ids)]
        else:
            # 没带 character_ids 时清空全部 —— 宁可结束掉也不要把人卡在训练中
            lst[:] = []
        node["training"] = lst
        print("[training] multiEnd ids=%s  %d -> %d 条"
              % (ids, before, len(lst)), flush=True)
        # ★★★ 2026-11-15：training_main 不在这里置 is_cleared。
        #   trainingMultiEnd 的响应带 userBase，客户端收到后立刻更新
        #   UserTutorialInfo；TrainingTopDisplay.get_isTutorialTraining
        #   (0x1F903CC) = !training_main.is_cleared 会马上变 false，
        #   RewardShow 走普通分支（0x1F2A2BC），cn.47 的教程分支跳转补丁
        #   （0x1F2A2B4 -> cave -> SwitchDisplay(TUTORIAL=57)）不执行。
        #   改为等 neomain step>=6（第10话播完）时由 menu_handlers 置位。
        return {"list": []}

    handlers["trainingMultiEnd"] = training_multi_end
