"""序列码：接受任意码，发免费水晶。

用户 2026-10-03 的决定：**接受任意码**（原来的实现是一律返回 success=false）。

为什么需要两个接口，而不是改一个
--------------------------------
客户端的序列码界面（`SerialCodeDisplay : HomeDisplayBase`）是**先拉列表**的：

    private SerialCodeCampaignListContainer _container;   // 0x58
    private UIWidget _noCampaign;                         // 0x60
    private IEnumerator CampaignListRequest()
    private bool _ValidationAndUpdateInfo(SerialListResponseDto dto)

`serialList` 返回空时走 `_noCampaign` 分支显示「没有活动」，**输入框根本不出现** ——
这就是为什么真实设备的流量里从来没有 `serialRegister`。所以要让「接受任意码」
有意义，`serialList` 必须至少有一条。

奖励不在响应里
--------------
    SerialRegisterResponseDto { bool success; }      <- dump.cs:450785，就一个字段

所以拿到 `success: true` 只是让客户端显示成功窗口，**奖励必须由服务端自己写进
存档**，客户端事后重拉 `userQuartz` 才看得到。这里两头都做。

发多少 / 能不能重复
------------------
水晶分 `paid`（付费）和 `earned`（免费）两个池子，序列码发的算 earned。
同一个码**只发一次**（记在 state 的 `userSerialUsed` 里），否则输入框可以无限刷。
不同码各发一次。想改数量就改 REWARD_EARNED。

    import serial_handlers
    serial_handlers.install(RESPONSE_HANDLERS)
"""

SERIAL_ID = "serial_cmn"
SERIAL_NAME = "シリアルコード"
REWARD_EARNED = 300        # 免费水晶，一次的量；现有存档是 30000，这个量级不会破坏平衡

# ConditionDto 的 21 个数组。留空是安全的 —— 别处（summer_vacation_contents）
# 反汇编确认过 CheckAllNullCondition 为真时会换成默认实例。
CONDITION_KEYS = [
    "time", "point", "play_days", "album", "card", "character", "day_of_week",
    "day_term", "dress", "dress_owned", "group_power", "half_day_of_week",
    "intimacy", "login_days", "month_day", "photo_directive", "photo_motion",
    "photo_posing", "photo_stage", "rank", "year_month",
]


def install(handlers):

    def serial_list(state, data):
        """SerialListResponseDto { SerialListListResponseData[] list; }

        一条就够了 —— 目的是让界面从「没有活动」切到有输入框的那个分支。
        `serial_id` 只是回传给 serialRegister 的标识（客户端不拿它查表），
        `conditions` 留空表示无条件开放。
        """
        return {"list": [{
            "serial_id": SERIAL_ID,
            "name": SERIAL_NAME,
            "conditions": {k: [] for k in CONDITION_KEYS},
        }]}

    def serial_register(state, data):
        """SerialRegisterResponseDto { bool success; } —— 见模块头的说明。"""
        code = ""
        if isinstance(data, dict):
            code = str(data.get("serial_code") or "").strip()
        if not code:
            return {"success": False}

        used = state.get("userSerialUsed")
        if not isinstance(used, dict):
            used = state["userSerialUsed"] = {"codes": []}
        codes = used.setdefault("codes", [])
        if code in codes:
            # 同一个码不重复发奖 —— 否则输入框就是一个无限水晶按钮
            print("[serial] 码 %r 已经用过，不再发奖" % code, flush=True)
            return {"success": True}          # 仍然回 true，客户端不会弹错误

        codes.append(code)
        q = state.get("userQuartz")
        if not isinstance(q, dict):
            q = state["userQuartz"] = {"paid": 0, "earned": 0}
        q["earned"] = int(q.get("earned") or 0) + REWARD_EARNED
        print("[serial] 码 %r 接受，earned += %d (现在 %d)"
              % (code, REWARD_EARNED, q["earned"]), flush=True)
        return {"success": True}

    handlers["serialList"] = serial_list
    handlers["serialRegister"] = serial_register
