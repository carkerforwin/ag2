"""Answers for calls that were falling through to the bare `{}` fallback.

`tools/handler_gap_audit.py` found 436 unanswered calls; 206 of them get a bare
`{}`, which is the one reply the client cannot survive -- the DTO's array
fields deserialize as null, its validator rejects the response, and the player
gets a 通信エラー dialog.  These are the four the real client has actually
called (per logs/requests.jsonl), so they are the ones worth fixing first.

Every shape is taken from dump.cs.  Two of the choices look wrong at a glance
and are deliberate:

  * `term` is three ulong timestamps and all three are 0.  Inside SetupGp()
    each one is tested with `cbz` before being formatted:

        0x1CA9D84  bl   #0x18746AC     ; get_termStart()
        0x1CA9D8C  cbz  x0, #0x1CA9E10 ; == 0 -> skip the whole date path
        0x1CA9DF8  bl   #0x220B3A8     ; DateTime ConvertUnixToJST(ulong unix)

    so 0 means "no date to show" and skips ConvertUnixToJST outright.  A
    made-up timestamp would be the *riskier* answer: it takes the formatting
    path, and a bad time value is exactly what once broke the home screen with
    `TimeSpan overflowed` (MypageDisplayTraningIcon._SetTraningTime).

  * `yell_rewards` / `defense_rewards` are RewardDto and are left null.  There
    is no "safely empty" reward to give -- every container inside RewardDto is
    an ISerializationCallbackReceiver, so an empty array becomes null anyway,
    and a fabricated structure would be read as real loot.  battle_quest.py
    answers QuestEndResponseDto the same way for first_time_rewards and
    intimacy_rewards, and that path is verified working in-game.

`is_maintenance` is true because it is true: the official service ended
2021-10-31, so no Grand Prix has run since.

Registered like the other handler modules:

    import gap_handlers
    gap_handlers.install(RESPONSE_HANDLERS, _master_config)
"""

import os

# ★ 2026-11-30：目录锚点（迁移 Linux 用）；Windows 下解析结果与原绝对路径一致。
HERE = os.path.dirname(os.path.abspath(__file__))


# RewardDto 的 25 个容器字段（见 shop_handlers.REWARD_SECTIONS）。
# 空数组在一部分 DTO 上会被序列化成 null，但**带一个 item 的正常结构**是安全的。
REWARD_SECTIONS = (
    "set", "point", "ability", "affinity_mypage", "affinity_photo",
    "affinity_story", "card", "character_story", "dress", "exchange_material",
    "festival_card", "floor", "furniture", "honor", "item", "key_item",
    "partner_pt", "photo_customise", "photo_directive", "photo_motion",
    "photo_posing", "photo_stage", "quartz", "subcard", "voice",
)


def _reward(item_id: str, qty: int) -> dict:
    """一个只带 item 的 RewardDto —— 用来让 GP 奖励条/奖励表有内容。"""
    half = {k: [] for k in REWARD_SECTIONS}
    half["item"] = [{"item_id": item_id, "quantity": int(qty),
                     "min": 0, "max": 0, "probability": 1.0}]
    return {"normal": half, "intimacy": {k: [] for k in REWARD_SECTIONS}}


# ★★★ 2026-10-31 用户要求：「大奖赛赛季战初始分数改成 200 分，通过战斗进行加减」。
#
#   判据是**存档里有没有 userBase.gp_score**，不是「值等于 0」——
#   必须区分这两种情况：
#       · 从没打过 GP   -> 存档里没这个键   -> 用 GP_INITIAL_SCORE
#       · 打到 0 分     -> 键存在、值是 0   -> 保留 0，不能又跳回 200
#   所以判定一律写 `key in ub` / `is not None`，绝不写 `ub.get("gp_score") or ...`。
GP_INITIAL_SCORE = 200


def install(handlers, master_config):
    """PvP Grand Prix + ability storage.

    These arrive in two batches and the GP batch is all-or-nothing.  The
    connection is declared as

        PvpGetGpConnection : AbstractMeloApiConnection<
            PvpGetGpResponseDto, PvpGetGpRankingResponseDto,
            PvpGetGpGroupRankingResponseDto>

    so one unanswered member sinks the whole connection -- which is why all
    three GP calls are handled here, not just the one the request log named.
    """

    GP_ID = "gp_local_01"
    # ★ 2026-10-24 用户要求「出击次数改为不限次」：5 -> 999。
    #   选 999 而不是 9999/99999 是给 UI 留余量 —— 这个值会被渲染成
    #   「剩余 999/999」和进度条，四位数在部分 label 上会撑破宽度。
    #   999 场/日 在本地服务器上等同于无限制。
    GP_BATTLE_LIMIT = 999          # 每日可战次数（原 5）
    GP_LOSE_LIMIT = 3              # 达到即淘汰（after_gp_end）
    GP_WIN_SCORE = 50              # 每胜加分
    GP_LOSE_SCORE = 20             # 每败扣分
    GP_DAYS = 365                  # 保留常量（旧逻辑），实际已改用 PERMANENT_END
    # ★ 2026-10-20 用户要求「大奖赛时间改成永久」：
    #   end 固定为 2100-01-01 00:00 UTC，和项目里其它表的 term.end 一致。
    PERMANENT_END = 4102444800000

    def pvp_get_gp(state, data):
        """PvpGetGpResponseDto -- 31 fields, dump.cs TypeDefIndex 10286.

        ★ 2026-10-19 起改为**运行中的本地赛季**（原来 is_maintenance=True）。
        时间戳用毫秒（和 conditions.time / x-server-time 一致；见 FACT）。
        """
        import time as _time
        now = int(_time.time() * 1000)
        end = PERMANENT_END
        gp_id = GP_ID
        if isinstance(data, dict) and data.get("gp_id"):
            gp_id = data["gp_id"]
        # 玩家 GP 进度：pvpEndGp 写、这里读，两端必须用同一组键。
        _ub = (state or {}).get("userBase") if isinstance(state, dict) else None
        if not isinstance(_ub, dict):
            _ub = {}
        _gp_win = int(_ub.get("gp_win") or 0)
        _gp_lose = int(_ub.get("gp_lose") or 0)
        # ★ 2026-10-31：没打过 GP 的账号从 GP_INITIAL_SCORE(200) 起步；
        #   打过的一律按存档里的值（含被打到 0）。见模块顶部常量说明。
        _gs_raw = _ub.get("gp_score")
        _gp_score = int(_gs_raw) if _gs_raw is not None else GP_INITIAL_SCORE
        _gp_battles = int(_ub.get("gp_battles") or 0)
        return {
            "gp_id": gp_id,
            # ★ 2026-10-24 修正（2026-10-23 的判断只对了一半）：
            #
            #   判定路径：TimeInfo.IsTargetInside(start, end) @0x15E5F40
            #       0x015E5F58  cmp  x0, x20        ; now vs start
            #       0x015E5F5C  sub  x8, x19, #1    ; end-1
            #       0x015E5F6C  cset w8, hs         ; (end-1) >= now  (无符号)
            #   end==0 -> x8 = 0xFFFF...FF -> 恒真。这一半是对的。
            #
            #   但显示路径是另一条！PvpEventTopContent.SetupGp @0x1CA9C7C：
            #       0x1CA9D84  bl   #0x18746AC     ; PvpGpDataInfo.get_termStart()
            #       0x1CA9D8C  cbz  x0, #0x1CA9E10 ; ★ start==0 -> 跳过整段日期
            #       0x1CA9EA4  ldr  x23, [x19, #0x40]   ; _termLabel
            #       0x1CA9F34  bl   #0x22BB0A0          ; UILabel.set_text
            #   start==0 时 _termLabel 完全不被刷新，界面保留 prefab 预置文本
            #   （「已结束举办」/「開催期間：-」这类占位）。
            #
            #   用户要「时间无限制」= 活动常驻 + 不显示结束。给真实时间戳后，
            #   IsTargetInside 依然覆盖到 2100 年，且 _termLabel 会正常渲染
            #   「举办期间 2026/10/24 〜 2100/01/01」。
            #
            #   注意客户端判区间用的是 termStart + termClose（不是 termEnd）：
            #       0x18746AC = PvpGpDataInfo.get_termStart()
            #       0x1874704 = PvpGpDataInfo.get_termClose()
            #   三个都给满，两条路径都不会落到 0。
            "term": {"start": now, "end": PERMANENT_END,
                     "close": PERMANENT_END},
            # 图片素材（全部在 Octo 缓存里实测存在）：
            #   key_visual            = GP 主视觉（list 版：564x154 金色徽章横条）
            #   header_resource_id    = 顶部横幅
            #   header_icon_resource_id = 印章/图标
            "key_visual": "img_pvp_gp_0000_01_list",
            "header_resource_id": "img_bg_gp_top",
            "header_icon_resource_id": "img_pvp_gp_stamp_001",
            "yell_rewards": None,
            "defense_rewards": None,
            # ★ 不能为空：PvpGpDataInfo.get_winMaxCount() 取列表最后一个元素的
            #   count，空数组会 IndexOutOfRange，整个 GP 页面下半部分渲染中断
            #   （2026-10-19 实测：PvpEventTopContent.SetupGp）。
            #   rewards 保持 null —— RewardDto 没有「安全的空」。
            "win_count_rewards": [
                {"count": 1, "rewards": _reward("crystal-cmn-s", 1)},
                {"count": 3, "rewards": _reward("crystal-cmn-m", 2)},
                {"count": 5, "rewards": _reward("crystal-cmn-l", 3)},
            ],
            "ranking_rewards": [
                {"threshold": {"upper_limit": 1, "lower_limit": 1},
                 "rewards": _reward("crystal-cmn-l", 10)},
                {"threshold": {"upper_limit": 2, "lower_limit": 10},
                 "rewards": _reward("crystal-cmn-m", 5)},
                {"threshold": {"upper_limit": 11, "lower_limit": 100},
                 "rewards": _reward("crystal-cmn-s", 3)},
            ],
            "group_ranking_rewards": [],
            "special_rules": [],
            "ranking_count": 0,
            "group_name": "",
            "group_ranking": 0,
            "group_count": 0,
            "group_yell_count": 0,
            "is_joined": True,
            "daily_yell_count": 0,
            "daily_yell_limit": 3,
            "runk_up_yell_count": 0,
            # ★ 2026-10-31 用户说明：**「RANK 后面的数字表示已经打了多少场次」**
            #   （13:35 截图：RANK 1 + 0/3 + SCORE 200）。
            #   原来这里硬编码 1，从没跟战斗次数挂钩 —— 打一百场也还是 1。
            #   改成已出战次数，和下面的 joined_count 同源。
            "ranking": _gp_battles,
            # ★ 2026-10-23：以下四项原来硬编码成 0/5，导致 pvpEndGp 写进
            #   userBase.gp_* 的分数和胜负场次读不回来 —— 打完一局再进页面
            #   全部归零。现在全部从 state 读，规则才真正闭环。
            "score": _gp_score,
            "win_count": _gp_win,
            "defense_count": 0,
            "lose_count": _gp_lose,
            "joined_count": _gp_battles,
            "remaining_battle_count": max(0, GP_BATTLE_LIMIT - _gp_battles),
            "battle_limit": GP_BATTLE_LIMIT,
            "lose_limit": GP_LOSE_LIMIT,
            "defense_rewards_limit": 5,
            "ranking_disp_limit": 100,
            "display_tab_list": [],
            "matching_effect_yell_counts": [],
            "is_maintenance": False,
        }

    def pvp_list(state, data):
        """PvpListResponseDto -- 普通 PvP 赛季 + 大奖赛列表。

        `gp_list` 是主页大奖赛入口的数据源（PvpListGpListResponseData）。
        普通赛季仍标记为维护中（我们不实现赛季制 PvP），
        但把本地大奖赛放进 gp_list 并标记为进行中。
        """
        import time as _time
        now = int(_time.time() * 1000)
        end = PERMANENT_END
        # ★ 2026-10-31：主页大奖赛入口的分数也要和 pvpGetGp 一致 ——
        #   原来这里写死 0，用户设置了初始 200 之后列表页会显示 0。
        _ub = (state or {}).get("userBase") if isinstance(state, dict) else None
        if not isinstance(_ub, dict):
            _ub = {}
        # ★ 代表战那组（gp_list 用）
        _gs_raw = _ub.get("gp_score")
        _gp_score = int(_gs_raw) if _gs_raw is not None else GP_INITIAL_SCORE
        _gp_win = int(_ub.get("gp_win") or 0)
        _gp_lose = int(_ub.get("gp_lose") or 0)
        _gp_battles = int(_ub.get("gp_battles") or 0)
        # ★★★ 2026-10-31 用户报「赛季战记录串到代表战」—— current_season
        #   （主页那张 FREE PLAY 卡 / 赛季战详情页）必须用**独立**的一组键。
        _ss_raw = _ub.get("season_score")
        _season_score = (int(_ss_raw) if _ss_raw is not None
                         else GP_INITIAL_SCORE)
        _season_battles = int(_ub.get("season_battles") or 0)
        # ★ 2026-11-02 用户报「MONTHLY BEST RANK 一直是 UNRANKED」。
        #   客户端判据同 RANK 位：值 0 或超过 ranking_lower_limit 就打印
        #   `pvp.ranking.out`。这里按 season_score 现算真实名次。
        #   （`ranking` 位保留「已打场次」的语义，见下面注释。）
        _season_best = 0
        try:
            import pvp_handlers as _ph
            _season_best = _ph._rank_in_pool(_ub.get("user_id") or "",
                                             "season_score")
        except Exception as exc:
            print("[gap] best_ranking 计算失败: %r" % (exc,), flush=True)
        # ★★ 2026-11-07 回滚说明（这段原本想补 gp_list，是错的）：
        #
        #   一度判断「活动任务的大奖赛开场点不开」= 活动任务里的 pvp_* 组
        #   在 gp_list 里找不到 gp_id，于是在这里把 19 个 pvp_* 组全部补成
        #   gp_list 条目（pvpList 一度返回 20 组）。
        #
        #   跟客户端原文对照后确认**判断错了**：
        #     · 用户点的是 **festival**（master.festivalList 里那条
        #       fes_local_01「2019年10月 大奖赛开场 · 纺 × 樱子」）；
        #     · 活动任务里的 pvp_* 组点击走的是 MissionDisplay.OnClickEventCell
        #       （0x1A6A984）→ DisplayState 75 = MISSION_EVENT，只打开任务列表，
        #       和 gp_list 一点关系都没有。
        #
        #   补进 gp_list 的副作用是真的：gp_list 是**主页大奖赛入口**的数据源，
        #   补 19 条会让主页凭空多出 19 个大会卡片。所以整段回滚，gp_list
        #   恢复成只有 GP_ID 一项。
        #   真正的修复在 menu_handlers.festival_get（festivalGet 以前落到全零空桩）。
        return {
            # ★ 2026-10-20 修正：SEASON 必须保持关闭。
            #
            # `PvpTopDisplay` 的 cell 顺序由代码固定：
            #     SEASON(0) -> GP(1...) -> ARENA(2) -> COLOSSEUM(3)
            # 用 `PvpEventVirtualCell.CellType` 和 `d__9.MoveNext` 实测。
            #
            # 用户指明的「三个竞技场」是：
            #     衣装盛  -> GP        （点进去是 PvpSettingDisplay「代表战」，
            #                           顶部写「什么是代表战？」—— 2026-10-20 实测）
            #     用户PvP -> ARENA     （特训场，AppMedia：他のプレイヤーのチームと戦う）
            #     PvE     -> COLOSSEUM （斗技场）
            #
            # 把 SEASON 打开会多出第四个卡片顶在最上面，挤乱顺序 —— 那就是
            # 「图标对应错误」的原因。
            #
            # ★ 2026-10-20 用户要求恢复：成员管理页顶部显示「大奖赛未举办 /
            #   開催期間：-」，原因是这里 is_maintenance=True + 空 term。
            #   现在给真实赛季数据。SEASON cell 会重新出现（用户已知情）。
            #
            # 字段名必须照 PvpGetSeasonResponseDto（dump.cs:448652）：
            #   key_visual（不是 title_resource_id）、defense_rewards 是 RewardDto
            #   （只能 None）、link 是 PvpGetSeasonLinkResponseData。
            "current_season": {
                "season_id": "pvp_2003_01",
                "term": {"start": now, "end": end, "close": end},
                "period_term": {"start": now, "end": end, "close": end},
                "monthly_term": {"start": now, "end": end, "close": end},
                # ★ 两个 DTO 的同一偏移（0x30）字段名不同，必须**都发**：
                #   PvpGetSeasonResponseDto.key_visual
                #       <- PvpSeasonDataInfo.get_keyVisual() @0x1877D90 读的是
                #          dto+0x30，直接传进 TextureAssetLoader.LoadAsset()
                #   PvpListCurrentSeasonResponseData.title_resource_id  (同样在 0x30)
                # 只给 key_visual 时，走 pvpList 那条解析路径拿到的就是 null，
                # 于是 PvpTopRealCell.SetPvpInfo @0x1617850 把 null 当路径：
                #     LoadAsset(null) -> GetAssetBundleItemByName(null)
                #     -> OctoUtil.FastToLower(null) -> NRE
                # -> SetupSeasonCell 中断 -> 整个 PvpTopDisplay 黑屏（19,247 B 截图）。
                # ★ 2026-10-24 用户指定：**大奖赛界面（外面）**第一区域用 564x154 的
                #   FREE PLAY 改色小图（s2005_layers -> img_pvp_2005_00_list），
                #   点开后的**详情页**才用 SEASON 4 海报 + FREE PLAY 横幅
                #   （season4_fp_banner_v4 -> img_pvp_2005_01_key，见下面的 pvpGetSeason）。
                #   两个 DTO 走不同资源是有意的：这里的位置是 list 位，比例 3.66:1，
                #   放 1.99:1 的 key 图会被裁掉两侧角色。
                #   三个字段必须同值（见上面 0x30 偏移的说明）。
                "key_visual": "img_pvp_2005_00_list",
                "title_resource_id": "img_pvp_2005_00_list",
                # ★ 2026-10-31 用户要求：只改「大奖赛举办中」旁边那条 header 图，
                #   不要动大奖赛列表第一块。dump.cs 实测两个字段偏移不同：
                #       PvpListCurrentSeasonResponseData.title_resource_id 0x30
                #       PvpListCurrentSeasonResponseData.header_resource_id 0x38
                #   （PvpGetSeasonResponseDto 同理：key_visual 0x30 / header 0x38）
                #   所以 header 完全可以指另一个资源，不会顶掉 0x30 那张。
                # ★ 2026-11-03 23:35：header 位不能换成 _00_list（会让界面黑屏），
                #   保持原值。
                "header_resource_id": "img_pvp_2005_01_key",
                # ★ 2026-10-24：原来两个数组都是空的，结果点「报酬一览」整页空白
                #   （页面靠这两项渲染，空数组无行可画）。填三档名次奖励，
                #   结构照同文件 ranking_rewards 的 {threshold, rewards}。
                "period_ranking_rewards": [
                    {"threshold": {"upper_limit": 1, "lower_limit": 1},
                     "rewards": _reward("crystal-cmn-l", 100)},
                    {"threshold": {"upper_limit": 2, "lower_limit": 10},
                     "rewards": _reward("crystal-cmn-l", 50)},
                    {"threshold": {"upper_limit": 11, "lower_limit": 100},
                     "rewards": _reward("crystal-cmn-l", 10)},
                ],
                "best_ranking_rewards": [
                    {"threshold": {"upper_limit": 1, "lower_limit": 1},
                     "rewards": _reward("crystal-cmn-l", 200)},
                    {"threshold": {"upper_limit": 2, "lower_limit": 10},
                     "rewards": _reward("crystal-cmn-l", 100)},
                ],
                "defense_rewards": None,
                "mission_event_id": "",
                # ★ 2026-11-01：和 pvpGetSeason 那份保持一致（详见那处的长注释）。
                #   赛季信息弹窗读的就是这个字段，空数组会被还原成 null -> 正文空白。
                "special_rules": [{
                    "name": "赛季规则",
                    "description": "与对手对战，胜利 +50 分，失败 -30 分。"
                                   "分数决定当前排名，赛季结束按排名发放奖励。",
                    "target": None,
                    "effect_list": [],
                }],
                # 赛季战：RANK 位 = 已打场次，SCORE = 分数（初始 200）
                "ranking": _season_battles,
                "score": _season_score,
                "best_ranking": _season_best,
                "total_count": 0,
                "group_name": "",
                # ★ 2026-10-24 用户要求「出击次数改为不限次」：5 -> 999。
                #   这一组是 pvpList.current_season（大奖赛界面的 SEASON cell）；
                #   下面 pvpGetSeason 里还有一模一样的一组，两处必须同值，
                #   否则「外面」显示 999/999、点进去变 5/5。
                "max_battle_count": 999,
                "remaining_battle_count": 999,
                "daily_defense_count": 0,
                "max_daily_defense_count": 999,
                # ★★★ 2026-11-01 用户报「RANK UNRANKED 一直没变过」。
                #
                #   这个 DTO 是 `PvpListCurrentSeasonResponseData`（dump.cs:449112），
                #   它的字段名是 **ranking_lower_limit**（0x4C），不是
                #   `ranking_disp_limit` —— 后者是 `PvpGetSeasonResponseDto`
                #   (dump.cs:448675, 0x90) 的字段名，两个 DTO 名字不同。
                #
                #   客户端判据（SetPvpInfo @0x1617490 反汇编）：
                #       0x161763C  bl  get_rankingOutCount  ; = dto.ranking_lower_limit
                #       0x1617640  cmp w21, w0              ; w21 = dto.ranking
                #       0x1617644  b.le +0x24               ; ranking <= 上限 -> 显示真实排名
                #       0x161765C  bl  Localize.Get("pvp.ranking.out")  ; 否则 "UNRANKED"
                #   名字写错 -> 客户端读到 0 -> 4 > 0 -> 永远显示 UNRANKED。
                #
                #   ★ 中间曾临时置 0 做黑屏对照实验，已证明黑屏与它无关
                #     （置 0 时同样黑屏），现在恢复成真实值 100。
                "ranking_lower_limit": 100,
                "display_tab_list": [],
                "link": None,
                "received_best_ranking_rewards": [],
                "is_gp_condition_period": False,
                "battle_rewards_up_limit": 0,
                "is_maintenance": False,
            },
            "gp_list": [{
                "gp_id": GP_ID,
                # ★ 2026-10-24：end/close 不能再给 0 —— 见 pvp_get_gp 里
                #   关于 SetupGp @0x1CA9C7C 的说明。列表页（PvpTopRealCell）
                #   和详情页读的是同一组时间，给真实值两边都正常。
                "term": {"notice_start": now, "start": now,
                         "end": PERMANENT_END, "close": PERMANENT_END},
                # 同上：PvpListGpListResponseData.title_resource_id 与
                # PvpGetGpResponseDto.key_visual 同占 0x20，两个都发。
                # 2026-10-23：换成 _list 版（564x154 金色徽章横条）。
                "title_resource_id": "img_pvp_gp_0000_01_list",
                "key_visual": "img_pvp_gp_0000_01_list",
                "header_resource_id": "img_bg_gp_top",
                "is_joined": True,
                "score": _gp_score,
                # RANK 位显示已打场次（用户 2026-10-31 说明）
                "ranking": _gp_battles,
                "group_ranking": 1,
                "win_count": _gp_win,
                "lose_count": _gp_lose,
                "lose_limit": 3,
                "daily_yell_count": 0,
                "daily_yell_limit": 3,
                "group_yell_count": 0,
                "special_rules": [],
                "score_bonuses": [],
                "is_maintenance": False,
            }],
        }

    def pvp_get_gp_ranking(state, data):
        """PvpGetGpRankingResponseDto { PvpGetGpRankingListResponseData[] list; }

        Member of the same PvpGetGpConnection batch as pvpGetGp -- see
        install().  The client sends {gp_id, offset, limit}.

        ★ 2026-11-01 用户报排行榜空。原来硬返回 []，现在按 gp_score 现排
          （_pool 有 mtime 缓存，零额外读盘）。
        """
        import pvp_handlers as _ph
        _cfg_m = _ph._cfg(master_config)
        _me = ((state or {}).get("userBase") or {}).get("user_id") or ""
        _lst = _ph.build_gp_ranking(_me, _ph._card_index(_cfg_m),
                                    _ph._dress_index(_cfg_m))
        print("[pvp] pvpGetGpRanking -> %d 条" % len(_lst), flush=True)
        return {"list": _lst}

    def pvp_get_gp_group_ranking(state, data):
        """PvpGetGpGroupRankingResponseDto { ...GroupsResponseData[] groups; }

        Third member of the same batch.  Each element carries its own `users`
        array; the whole thing is empty for the same reason as the solo
        ranking.
        """
        return {"groups": []}

    def pvp_get_season_ranking(state, data):
        """PvpGetSeasonRankingResponseDto { PvpGetSeasonRankingListResponseData[] list; }

        ★ 2026-10-24: 原来没有这个 handler，落到空桩 `{}`。实测后果：
        点赛季战「排行榜」→ 整页空白（只有背景），客户端抛

            NullReferenceException
              at Home.Pvp.PvpRankingContent.<SetupRankingInfo>b__39_0
                 (Melo.Api.PvpGetSeasonRankingResponseDto dto)

        — 空 DTO 里聚合对象是 null，回调第一句就解引用。字段名照
        PvpGetGpRankingResponseDto 的 `list`（同一族的 DTO，命名一致）；
        赛季没有真实玩家数据，空数组是诚实的答案，且
        PvpGetSeasonRankingListResponseData 不带 ISerializationCallbackReceiver，
        [] 不会被还原成 null。
        """
        # ★★★ 2026-11-01 用户报「赛季战排行榜显示『还没有玩家游玩过』」。
        #   以前硬返回空数组。现在服务端有 18 份真实存档，按 season_score
        #   现排（_pool 有 mtime 缓存，不额外读盘）。
        import pvp_handlers as _ph
        _cfg_m = _ph._cfg(master_config)
        _me = ((state or {}).get("userBase") or {}).get("user_id") or ""
        _lst = _ph.build_season_ranking(_me, _ph._card_index(_cfg_m),
                                        _ph._dress_index(_cfg_m))
        _mine = next((x for x in _lst if x.get("is_me")), None)
        print("[pvp] pvpGetSeasonRanking -> %d 条（me=%s rank=%s score=%s）"
              % (len(_lst), _me[:8],
                 (_mine or {}).get("ranking"), (_mine or {}).get("score")),
              flush=True)
        return {
            "list": _lst,
            "my_ranking": int((_mine or {}).get("ranking") or 0),
            "my_score": int((_mine or {}).get("score") or 0),
            "total_count": len(_lst),
        }

    # ★★★ 2026-10-30 用户报「魅力贴纸存不进仓库」。
    #
    #   根因：这里原先写死返回 `{"abilities": []}`，而 abilityMove 落到裸 `{}`
    #   兜底 —— 服务端既不移动、也不回 success。于是客户端每次点「存入」，
    #   拿回来的仓库永远是空的、背包永远是那 3125 张。
    #
    #   客户端 AbilityMoveConnection : AbstractMeloApiConnection<
    #       AbilityMoveResponseDto, UserAbilityStorageResponseDto>
    #   第二个泛型参数就是仓库，所以每个移动请求都会连带拉一次 userAbilityStorage
    #   —— 只要 state 真的改了，界面下一次刷新就能看到。

    def _ability_storage(state):
        """取（必要时创建）state 里的贴纸仓库骨架。

        必须读真正的 state：写死空数组的话，abilityMove 存进去的东西
        下一次 userAbilityStorage 就全没了（实测就是用户看到的现象）。
        """
        stg = state.get("userAbilityStorage")
        if not isinstance(stg, dict):
            stg = {"abilities": []}
            state["userAbilityStorage"] = stg
        abis = stg.get("abilities")
        if not isinstance(abis, list):
            abis = []
            stg["abilities"] = abis
        return abis

    def _drop_ability_refs(state, drop):
        """把 drop 里的 user_ability_id 从所有「已装备」位置摘掉。

        贴纸一旦进仓库，卡上就不能再引用它 —— 否则客户端读到一个
        查不到的 user_ability_id，轻则格子里空白，重则整页报错。
        实测存档里共四处装备位置，全部扫一遍（不在里面就是空操作）：
          abilityList.list[].cards[].abilities[]        {"user_ability_id": id}
          userGroupAbility.<GROUP>.cards[].user_ability_ids[]      裸字符串
          userSpiritDeck.spirit_deck[].characters[].cards[].user_ability_ids[]
          userSupporterCard.<slot>.abilities[]         裸字符串 / 两种都兼容
        """
        if not drop:
            return 0

        def _lst(obj, key):
            if not isinstance(obj, dict):
                return []
            v = obj.get(key)
            return v if isinstance(v, list) else []

        n = 0

        # ① abilityList
        for row in _lst(state.get("abilityList"), "list"):
            for c in _lst(row, "cards"):
                old = _lst(c, "abilities")
                keep = [a for a in old
                        if not (isinstance(a, dict)
                                and a.get("user_ability_id") in drop)]
                if len(keep) != len(old):
                    c["abilities"] = keep
                    n += len(old) - len(keep)

        # ② userGroupAbility
        ga = state.get("userGroupAbility")
        if isinstance(ga, dict):
            for g in ga.values():
                for c in _lst(g, "cards"):
                    old = _lst(c, "user_ability_ids")
                    keep = [x for x in old if x not in drop]
                    if len(keep) != len(old):
                        c["user_ability_ids"] = keep
                        n += len(old) - len(keep)

        # ③ userSpiritDeck（大奖赛 / 特训的代表战编成）
        for sd in _lst(state.get("userSpiritDeck"), "spirit_deck"):
            for ch in _lst(sd, "characters"):
                for c in _lst(ch, "cards"):
                    old = _lst(c, "user_ability_ids")
                    keep = [x for x in old if x not in drop]
                    if len(keep) != len(old):
                        c["user_ability_ids"] = keep
                        n += len(old) - len(keep)

        # ④ userSupporterCard（支援者三槽）
        usc = state.get("userSupporterCard")
        if isinstance(usc, dict):
            for slot in usc.values():
                old = _lst(slot, "abilities")
                if not old:
                    continue
                keep = []
                for a in old:
                    aid = a.get("user_ability_id") if isinstance(a, dict) else a
                    if aid in drop:
                        n += 1
                        continue
                    keep.append(a)
                if len(keep) != len(old):
                    slot["abilities"] = keep

        return n

    def _ability_move_ids(d):
        """AbilityMoveRequest._user_ability_ids -> JSON 里去掉前导下划线。

        实测同类 DTO CardPutAwayRequest._user_card_ids 收到的是
        `user_card_ids`（cardPutAway 已经验证过这条路径），照抄。
        """
        for k in ("user_ability_ids", "_user_ability_ids", "userAbilityIds"):
            v = d.get(k)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, str) and x]
            if isinstance(v, str) and v:
                return [v]
        return []

    def _ability_move_action(d):
        """AbilityAction：PICK_UP=0 取出，PUT_AWAY=1 存入（dump.cs:20077）。"""
        for k in ("action_type", "_action_type", "actionType"):
            if k not in d:
                continue
            v = d[k]
            if isinstance(v, bool):
                return int(v)
            if isinstance(v, int):
                return v
            if isinstance(v, str):
                s = v.strip().upper()
                if s in ("PUT_AWAY", "PUTAWAY"):
                    return 1
                if s in ("PICK_UP", "PICKUP"):
                    return 0
                try:
                    return int(s)
                except ValueError:
                    return None
            if isinstance(v, dict) and isinstance(v.get("value"), int):
                return v["value"]
        return None

    def ability_move(state, data):
        """AbilityMoveResponseDto { bool success; }

        客户端 AbilityTopDisplay._MoveAbilities.MoveNext @0x1D637F8 证实：
            ldr  w8, [x20, #0xac]     ; 当前 tab（0 = 持有中，非 0 = 仓库）
            cmp  w8, #0
            cset w20, eq              ; tab==0 -> actionType = 1 = PUT_AWAY
            ...
            bl   #0x211ac7c           ; new AbilityMoveConnection(list, actionType, cb)
        即「从持有中移出」= PUT_AWAY(1)，「从仓库取回」= PICK_UP(0)。

        success 一律回 True（重复点击是幂等的，请求本身合法就行）；
        真正决定界面变不变的是 state 里那两份 abilities 数组。
        """
        d = data if isinstance(data, dict) else {}
        ids = _ability_move_ids(d)
        action = _ability_move_action(d)

        if not ids:
            print("[ability] abilityMove 没收到 user_ability_ids: %r"
                  % (d,), flush=True)
            return {"success": False}
        if action not in (0, 1):
            # 不猜：action_type 缺失时宁可真失败，也不能写坏存档。
            print("[ability] abilityMove 缺 action_type: %r" % (d,), flush=True)
            return {"success": False}

        pool = state.get("userAbility")
        if not isinstance(pool, dict):
            pool = {}
            state["userAbility"] = pool
        owned = pool.get("abilities")
        if not isinstance(owned, list):
            owned = []
            pool["abilities"] = owned
        stored = _ability_storage(state)

        want = set(ids)
        moved = 0
        if action == 1:                                    # PUT_AWAY 背包 -> 仓库
            src = [a for a in owned
                   if isinstance(a, dict)
                   and a.get("user_ability_id") in want]
            got = {a["user_ability_id"] for a in src}
            if src:
                pool["abilities"] = [
                    a for a in owned
                    if not (isinstance(a, dict)
                            and a.get("user_ability_id") in got)]
                stored.extend(src)
                _drop_ability_refs(state, got)
                moved = len(src)
        else:                                             # PICK_UP 仓库 -> 背包
            src = [a for a in stored
                   if isinstance(a, dict)
                   and a.get("user_ability_id") in want]
            got = {a["user_ability_id"] for a in src}
            if src:
                pool["abilities"].extend(src)
                _stg = state["userAbilityStorage"]
                _stg["abilities"] = [
                    a for a in stored
                    if not (isinstance(a, dict)
                            and a.get("user_ability_id") in got)]
                moved = len(src)

        print("[ability] abilityMove action=%d 请求=%d 移动=%d 背包=%d 仓库=%d"
              % (action, len(ids), moved, len(pool["abilities"]),
                 len(state["userAbilityStorage"]["abilities"])), flush=True)
        return {"success": True}

    def user_ability_storage(state, data):
        """UserAbilityStorageResponseDto { ...AbilitiesResponseData[] abilities; }

        仓库里的条目和背包里的 UserAbility 条目字段**完全一致**（12 个，
        见 dump.cs:458829），所以 abilityMove 是整条原样搬，不做字段裁剪。

        ★ 曾经这里写死 `{"abilities": []}` 并注释说「反正没有东西能存进来」
        —— 那个前提随着 abilityMove 落地已经不成立了。
        """
        return {"abilities": _ability_storage(state)}

    # ★★★ 2026-10-30 用户要求「贴纸的出售也要补上」。
    #
    #   AbilitySellConnection : AbstractMeloApiConnection<
    #       AbilitySellWithStorageResponseDto,   <- rewards（本函数）
    #       MissionCheckResponseDto,             <- main.py 已有
    #       UserAbilityStorageResponseDto>       <- 上面那个
    #   一次出售客户端连发三个 call（日志实测），只缺第一个。
    #
    #   请求 AbilitySellWithStorageRequest（dump.cs:469222）：
    #       price   : int                         客户端算好的总售价
    #       ability : { user_ability_ids: [] }    从背包卖
    #       storage : { user_ability_ids: [] }    从仓库卖
    #   响应 AbilitySellWithStorageResponseDto { RewardDto rewards; }

    def _point_reward(ptype, qty):
        """RewardDto 里只带一个 point 的正常结构。

        PointType.LUNA = 4（dump.cs:20065）。RewardNormalPointResponseData
        的 min / max / quantity / probability / current 全是 **float**，
        写成整数会被 Unity 的解析器当成类型不符 —— 必须带小数点。
        """
        half = {k: [] for k in REWARD_SECTIONS}
        half["point"] = [{
            "type": int(ptype),
            "min": 0.0, "max": 0.0,
            "quantity": float(qty),
            "probability": 1.0, "current": 0.0,
        }]
        return {"normal": half,
                "intimacy": {k: [] for k in REWARD_SECTIONS}}

    def _sell_ids(d, key):
        v = d.get(key)
        if not isinstance(v, dict):
            return []
        lst = v.get("user_ability_ids")
        if not isinstance(lst, list):
            return []
        return [x for x in lst if isinstance(x, str) and x]

    def ability_sell_with_storage(state, data):
        """卖掉选中的贴纸（背包 + 仓库两批）。"""
        d = data if isinstance(data, dict) else {}
        price = d.get("price")
        if not isinstance(price, int) or isinstance(price, bool):
            price = 0
        want_ab = set(_sell_ids(d, "ability"))
        want_st = set(_sell_ids(d, "storage"))
        if not want_ab and not want_st:
            print("[ability] abilitySellWithStorage 没收到 id: %r"
                  % (d,), flush=True)
            return {"rewards": _point_reward(4, 0)}

        pool = state.get("userAbility")
        if not isinstance(pool, dict):
            pool = {}
            state["userAbility"] = pool
        owned = pool.get("abilities")
        if not isinstance(owned, list):
            owned = []
            pool["abilities"] = owned
        stored = _ability_storage(state)

        sold = []
        sold_ab = 0
        sold_st = 0
        if want_ab:
            keep = []
            for a in owned:
                if isinstance(a, dict) and a.get("user_ability_id") in want_ab:
                    sold.append(a)
                    sold_ab += 1
                else:
                    keep.append(a)
            pool["abilities"] = keep
        if want_st:
            keep = []
            for a in stored:
                if isinstance(a, dict) and a.get("user_ability_id") in want_st:
                    sold.append(a)
                    sold_st += 1
                else:
                    keep.append(a)
            state["userAbilityStorage"]["abilities"] = keep

        sold_ids = {a["user_ability_id"] for a in sold
                    if isinstance(a, dict) and a.get("user_ability_id")}
        _drop_ability_refs(state, sold_ids)

        # luna 是 -1 时保持 -1。原始存档里三个备份全是 -1，那是「无限」的
        # 哨兵值；往上加数字会把它变成一个很小的正数，反而更糟。
        ub = state.get("userBase")
        if isinstance(ub, dict):
            cur = ub.get("luna")
            if isinstance(cur, int) and not isinstance(cur, bool) and cur >= 0:
                ub["luna"] = cur + price

        print("[ability] abilitySellWithStorage 背包卖=%d 仓库卖=%d 售价=%d "
              "剩余背包=%d 剩余仓库=%d luna=%r"
              % (sold_ab, sold_st, price, len(pool["abilities"]),
                 len(state["userAbilityStorage"]["abilities"]),
                 (ub or {}).get("luna")
                 if isinstance(ub, dict) else None), flush=True)
        return {"rewards": _point_reward(4, price)}

    def ability_sell(state, data):
        """AbilitySellResponseDto { RewardDto rewards; }

        老式出售（只卖背包，没有仓库那一截）。请求 AbilitySellRequest
        （dump.cs:469167）只有 user_ability_ids[] + price，把它包成
        abilitySellWithStorage 的形状转发，两条路径共用同一套逻辑。
        """
        d = data if isinstance(data, dict) else {}
        ids = d.get("user_ability_ids")
        if ids is None:
            ids = d.get("_user_ability_ids")
        return ability_sell_with_storage(
            state, {"price": d.get("price"),
                    "ability": {"user_ability_ids": ids or []}})

    def pvp_get_season(state, data):
        """PvpGetSeasonResponseDto —— PVP 顶层的赛季数据。

        ★★ 这个 handler 以前**不存在**，客户端拿到的是空桩 `{}`。
        后果（2026-10-22 实测，整页纯黑 19,247 B 截图）：

            PvpTopDisplay.OnHomeEnableStartCoroutine
              -> PvpEventTopContent.SetupStart
                 -> SetupSeasonCell @0x1CA94C4
                    -> PvpTopRealCell.SetPvpInfo @0x1617490
                       -> ldr x21,[x19,#0x78]        ; keyVisualLoader
                          bl  #0x1877D90             ; get_keyVisual()
                             = PvpSeasonDataInfo._dto.key_visual   (dto+0x30)
                          => null（空桩，dto 里什么都没有）
                       -> bl #0x1903740              ; TextureAssetLoader.LoadAsset(null)
                          -> OctoUtil.FastToLower(null) -> NRE
                       -> 整个 SetupSeasonCell 中断 -> PVP 页不渲染

        字段名照 PvpGetSeasonResponseDto（dump.cs:448652）。**注意它和
        PvpListCurrentSeasonResponseData 不是同一个 DTO**：同一偏移 0x30，
        这里叫 key_visual，那边叫 title_resource_id，两个都要发。
        """
        import time as _time
        now = int(_time.time() * 1000)
        end = PERMANENT_END
        # ★★★ 2026-10-31 用户说明：
        #   「RANK 后面的数字表示已经打了多少场次」「SCORE 初始值为 200，这个是分数」。
        #   原来这里 ranking / score 硬编码 0 → 详情页永远 UNRANKED + 空分数。
        #
        #   ★★★ 2026-10-31 再次修正（用户报「我在赛季战中打的记录在代表战中
        #   显示了」）：**赛季战和代表战必须是两套独立的记录**。
        #       赛季战（本接口 / pvpList.current_season） -> userBase.season_*
        #       代表战（pvpGetGp / pvpList.gp_list）      -> userBase.gp_*
        #   之前两边共用 gp_*，于是赛季战的战绩直接串到代表战界面上。
        _ub = (state or {}).get("userBase") if isinstance(state, dict) else None
        if not isinstance(_ub, dict):
            _ub = {}
        _gs_raw = _ub.get("season_score")
        _gp_score = int(_gs_raw) if _gs_raw is not None else GP_INITIAL_SCORE
        _gp_battles = int(_ub.get("season_battles") or 0)
        # ★ 2026-11-02：MONTHLY BEST RANK 的数据源，同 pvp_list.current_season。
        _season_best = 0
        try:
            import pvp_handlers as _ph
            _season_best = _ph._rank_in_pool(_ub.get("user_id") or "",
                                             "season_score")
        except Exception as exc:
            print("[gap] best_ranking(pvpGetSeason) 计算失败: %r" % (exc,),
                  flush=True)
        return {
            "season_id": "pvp_2003_01",
            "term": {"start": now, "end": end, "close": end},
            "period_term": {"start": now, "end": end, "close": end},
            "monthly_term": {"start": now, "end": end, "close": end},
            # ★ 2026-10-24：赛季战详情页走的是 pvpGetSeason，不是 pvpList。
            #   只改 pvpList.current_season 时这里仍是旧值，而旧 bundle 已被
            #   替换掉，于是卡片空白 —— 两个 DTO 必须一起改。
            #
            # ★★★ 2026-11-03 23:40 用户截图确认「大奖赛第一块框图空白」。
            #   根因：清单里 img_pvp_2005_01_key 写的是
            #       size=727944 md5=a15a81cd751b7ebaf3bc3c56d703fbc6 obj=YXt48L
            #   而磁盘上 YXt48L(=41576473777533) 目录里只有
            #       7658dcb67e45848b22013b3f1aeaecfd / 17807 字节
            #   而且那个文件的 CAB 里装的是 img_pvp_gp_0000_01_key，
            #   不是 img_pvp_2005_01_key —— 资源根本不存在。
            #   客户端拿 md5 校验失败就直接丢弃 -> 卡片白块。
            #   换成 img_pvp_2005_00_list：清单 292949 / 612f2de7 / wdt7tm，
            # ★ 2026-11-04 00:10 用户要求回滚所有图标相关改动。
            "key_visual": "img_pvp_2005_01_key",
            "header_resource_id": "img_pvp_2005_01_key",
            # ★ 2026-10-24：同上，详情页的「报酬一览」读这两个数组。
            "period_ranking_rewards": [
                {"threshold": {"upper_limit": 1, "lower_limit": 1},
                 "rewards": _reward("crystal-cmn-l", 100)},
                {"threshold": {"upper_limit": 2, "lower_limit": 10},
                 "rewards": _reward("crystal-cmn-l", 50)},
                {"threshold": {"upper_limit": 11, "lower_limit": 100},
                 "rewards": _reward("crystal-cmn-l", 10)},
            ],
            "best_ranking_rewards": [
                {"threshold": {"upper_limit": 1, "lower_limit": 1},
                 "rewards": _reward("crystal-cmn-l", 200)},
                {"threshold": {"upper_limit": 2, "lower_limit": 10},
                 "rewards": _reward("crystal-cmn-l", 100)},
            ],
            "defense_rewards": None,
            "mission_event_id": "",
            # ★★★ 2026-11-01 用户报「赛季信息弹窗正文空白」。
            #
            #   反汇编 `PvpSeasonDataInfo..ctor` @0x1871764：
            #       01871A2C  ldr x8, [x20, #0x60]   ; dto.special_rules
            #       01871A30  cbz x8, #0x1871aa0     ; null -> 整段跳过
            #   `PvpGetSeasonResponseDto.special_rules` 在 dump.cs:448665（偏移 0x60），
            #   正是弹窗正文（`PvpSeasonDetailContent._detail`）的数据源。
            #   JsonUtility 把 `[]` 还原成 null，所以正文永远是空的。
            #
            #   填一条**纯说明**规则：`effect_list` 留空 = 不加任何属性，
            #   不影响战斗数值；只让弹窗有 name/description 可显示。
            "special_rules": [{
                "name": "赛季规则",
                "description": "与对手对战，胜利 +50 分，失败 -30 分。"
                               "分数决定当前排名，赛季结束按排名发放奖励。",
                "target": None,
                "effect_list": [],
            }],
            # RANK 位 = 已打场次；SCORE = 分数（初始 200）
            "ranking": _gp_battles,
            "score": _gp_score,
            "best_ranking": _season_best,
            "total_count": 0,
            "group_name": "",
            # ★ 2026-10-24：同上，pvpGetSeason 这份必须和 current_season 一致。
            "max_battle_count": 999,
            "remaining_battle_count": 999,
            "daily_defense_count": 0,
            "max_daily_defense_count": 999,
            "ranking_disp_limit": 100,
            "display_tab_list": [],
            "link": None,
            "received_best_ranking_rewards": [],
            "is_gp_condition_period": False,
            "battle_rewards_up_limit": 0,
            "is_maintenance": False,
        }

    def arena_check_rival(state, data):
        """ArenaCheckRivalResponseDto { bool is_appearance; ulong rival_end_time; }

        ★ 2026-11-03：补上 handler（原来不存在，劲敌永远不出现）。
        ★ 2026-11-21 用户拍板（选 A）：关闭劲敌标签 —— 不管连胜多少，
          一律 is_appearance=false / rival_end_time=0，所有设备同步生效。
        """
        print("[arena] arenaCheckRival -> is_appearance=False (disabled)",
              flush=True)
        return {"is_appearance": False, "rival_end_time": 0}

    def arena_get_info(state, data):
        """ArenaGetInfoResponseDto -- 竞技场入口。

        ★ 2026-10-19：原来走 empty_responses 的空桩，`grade_id` 是空串。
        客户端 `ArenaGetInfo.get_grade()` @0x196CC8C 拿 dto.grade_id(+0x18)
        去 `MasterInfo.GetGradeInfo()` 查表，查不到返回 null，于是
        `GradeDetail.currentGradeInfo` 为 null，`get_GradeName()` @0x169DCB4
        直接撞 NRE 桩（0x15481A4）：

            22:36:29 NullReferenceException
              Home.ArenaTopDisplay+GradeDetail.get_GradeName()
              Home.Arena.ArenaTopView.SetView(GradeDetail)
              Home.ArenaTopDisplay+<GetArenaInfoCoroutine>d__28.MoveNext()

        整个 SetView 中断 = 点击竞技场后黑屏。给 grade_1 / grade_2 即可
        （master `grade` 表 25 行 grade_1..grade_25，RANK1..RANK25）。
        """
        import time as _time
        now = int(_time.time() * 1000)
        end = PERMANENT_END
        # ★★★ 2026-11-01 用户报「打了一场胜利，主页晋升条件还是『还需 3 胜』」。
        #
        #   根因：这里以前是**写死**的 —— grade_id="grade_1"、point=0，
        #   于是主页永远显示 grade_2.point(3) - 0 = 「还需 3 胜」，
        #   而 `arenaEnd` 明明已经把 arena_point 写进了 userBase 并返回
        #   `grade_1(1) -> grade_1(2)`（结算页因此显示「还需 1 胜」）。
        #   两个页面读的是不同数据源，所以永远对不上。
        #
        #   现在按 `arena_point` 反查 grade 表（和 pvp_handlers._grade_at
        #   同一套规则：point 0/3/13/28/48/73… 对应 grade_1..grade_25）。
        import pvp_handlers as _ph
        _cfg_m = _ph._cfg(master_config)
        _ub = (state or {}).get("userBase") if isinstance(state, dict) else None
        if not isinstance(_ub, dict):
            _ub = {}
        _total = int(_ub.get("arena_point") or 0)
        _win = int(_ub.get("arena_win") or 0)
        _lose = int(_ub.get("arena_lose") or 0)
        # ★★★ 2026-11-02 用户报「『再赢 N 场劲敌出现』的数字没做好」。
        #   `ArenaGetInfoResponseDto.rival_required_count`(0x50) 之前写死 3，
        #   现在按存档里的连胜数算：3 - arena_streak，负数截到 0。
        #   `arena_streak` 由 pvp_handlers.arena_end 维护（胜 +1 / 负清零）。
        _streak = int(_ub.get("arena_streak") or 0)
        _row = _ph._grade_at(_cfg_m, _total)
        _gid = str(_row.get("grade_id") or "grade_1")
        # ★ 2026-11-01：客户端算 `nextGrade.need_point - point`，所以这里
        #   必须发**段位内点数**（累计 - 本段起点），不是累计值。
        #   发累计值时 grade_2 会显示 10-3=7（用户实测报的「变成 7」）。
        _point = _total - int(_row.get("point") or 0)
        # next_grade_id = 第一个 point 比当前累计大的段位；封顶时保持本级。
        _next = _gid
        for _r in sorted(_ph._rows(_cfg_m, "grade"),
                         key=lambda r: int(r.get("point") or 0)):
            if int(_r.get("point") or 0) > _total:
                _next = str(_r.get("grade_id") or _gid)
                break
        print("[arena] arenaGetInfo total=%d in_grade=%d grade=%s next=%s win=%d lose=%d"
              % (_total, _point, _gid, _next, _win, _lose), flush=True)
        return {
            "gacha_draw_count": 0,
            "grade_id": _gid,
            "next_grade_id": _next,
            "arena_token": "ag2-arena-local",
            "point": _point,
            "win": _win,
            "lose": _lose,
            "draw": 0,
            # 两个 banner 由 settings 的 arena/colosseum.top_banner_image_path
            # 提供（ARENA_BANNER_URL @0x1F160C8），这里不需要重复。
            "banner_list": [],
            # SubConditionType: NONE=0 WINNING_STREAK=1 WIN_BY_CHARACTER=2
            #                    WIN_AGAINST_GRADE_USER=3
            "sub_condition": {"cleared": True, "type": "NONE",
                              "current_streak": 0},
            "rival_required_count": max(0, 3 - _streak),
            "total_defense_count": 0,
            "rival_end_time": end,
            "is_maintenance": False,
            "weak_characters": [],
            "term": {"start": now, "end": end},
        }

    def colosseum_get(state, data):
        """ColosseumGetResponseDto —— 斗技场（COLOSSEUM cell）。

        ★ 2026-10-24（P6）：这个 handler 以前**根本不存在**，客户端拿到的是
        裸 `{}`。而它不是一个独立调用 —— ArenaTopColosseumConnection 声明为

            AbstractMeloApiConnection<
                ColosseumGetResponseDto,          // colosseumGet
                ColosseumGetRewardsResponseDto,   // colosseumGetRewards
                ExchangeGetCurrentItemListResponseDto>  // exchangeGetCurrentItemList

        三个接口**同一批**，任何一个没有正常响应，整批作废，斗技场页只剩
        「维护中」/「举办期间已结束」。下面三个 handler 必须同时存在。

        20 个字段全部照 dump.cs:4395xx 的 ColosseumGetResponseDto 顺序填。
        关键几条：
          term.weekly_start / weekly_end   —— 客户端 IsChallengingPeriod 用它判
                「是否在挑战期间」，给 0 会落进 IsTargetInside 的 start==0 分支
                （见 pvp_get_gp 的说明），所以给 now / PERMANENT_END。
          is_valid_user                    —— 「已报名」。False 时页面只读。
          out_of_term                      —— 「已结束」。必须 False。
          is_exchangeable                  —— 交换所入口是否可点。
          display_tab_list                 —— 空数组时客户端用 ColosseumInfo 里
                的 DEFAULT_TAB_LIST 兜底，所以 [] 是安全的。
          stage_list                       —— master 的 562 条 stage 全是
                quest_type=0，area 表也只有 NORMAL/EVENT/TOWER 三类，**没有
                COLOSSEUM(AreaType=5) 的关卡**，官方这批数据本来就不在客户端。
                给 [] 是诚实的答案：页面能进、能看到排行/奖励，但开不了战。
        """
        import time as _time
        now = int(_time.time() * 1000)

        # ★★★ 2026-11-02 用户反馈「每次进第一特训场都会弹 RANKING/RATING 奖励窗，
        #   奖励弹窗不可能每次进去都弹」。
        #
        #   客户端 `ArenaTopDisplay.PopupReward`（0x169D540，在
        #   OnHomeEnableComplete 里无条件启动）只看
        #   `colosseumInfo.get_weeklyReward()` / `get_ratingReward()` 是否为 null：
        #       0x169D584  bl get_weeklyReward ; 0x169D588 cbz -> 走 rating 分支
        #       0x169D638  bl get_ratingReward ; 0x169D640 cbz -> 直接结束
        #   **不检查奖励内容、也没有本地已读记录**（这两个 getter 在全客户端
        #   只有 PopupReward 的调用点）。官方是靠「奖励领完服务端把这些字段
        #   置空」做到只弹一次的。
        #
        #   私服之前每次都发同一份非空奖励 → 每次进页面连弹两个窗。
        #   现在用存档标记 `_colosseum_reward_seen`：
        #       第一次  -> 正常发奖励并置位（弹一次）
        #       之后    -> weekly_reward / weekly_star_reward / fixed_reward
        #                  全部给 null。JSON null 反序列化成 C# null，
        #                  getter 返回 null，PopupReward 两个分支都 cbz 跳出。
        #   fixed_reward 一并置 null 是安全的：它在 PopupReward 里只在
        #   ratingReward 非 null 的分支才被读（0x169D694）。
        #   colosseumGet 不在 main.py 的 _READ_ONLY_RESPONDERS 里，
        #   对 state 的写入会落盘。
        _seen = bool(isinstance(state, dict) and state.get("_colosseum_reward_seen"))
        if isinstance(state, dict):
            state["_colosseum_reward_seen"] = True

        out = {
            "colosseum_id": "colosseum_local_01",
            # ★★★ 2026-11-02 第二特训场「关卡没有了」的根因就是这个字段。
            #   之前一直给空串 ""，而客户端 BattleSelectStage.SetupStageInfo
            #   （0x1AA7420）是拿 selectedAreaId 去 area/stage 表**反查**关卡的：
            #       ldr x9,[x19,#0x20]  ; display
            #       ldr x21,[x9,#0xb0]  ; selectedAreaId
            #       blr ...             ; 按 area 查 List<StageInfo>
            #       str x0,[x19,#0x90]  ; normalStages
            #   空串查不到任何关卡 -> normalStages 为空 -> ColosseumStageContent.
            #   SetStageCells 建 0 个格子 -> 关卡选择页一片空白。
            #   注意 DTO 里的 stage_list 是**没被用上**的：它只进了
            #   ColosseumInfo.stageList(0x38)，而 SetupStageInfo 走的是 area 反查。
            #
            #   master 的 area 表里 **type=5（COLOSSEUM）有 1623 条**，
            #   只是当初误判成「没有」。其中有 242 个区域挂着 stage：
            #   228 个 × 4 关（EASY/NORMAL/HARD/EXPERT）、14 个 × 8 关。
            #   stage.quest_type = 7 即斗技场关卡，mode.type = QUEST。
            #
            #   这里选 col_swo_sho_bir_020（name=第2特訓場，sub=ソード・ショーテル）：
            #     col_swo_sho_bir_020_01 EASY
            #     col_swo_sho_bir_020_02 NORMAL
            #     col_swo_sho_bir_020_03 HARD
            #     col_swo_sho_bir_020_04 EXPERT
            #   实测：填它之后关卡选择页顶部显示「第2特訓場」，
            #   列出 EASY/NORMAL/HARD/EXPERT 四关。
            #
            #   ★ 2026-11-02 23:50 **回滚**：col_local_01 方案在客户端实测会让
            #     冷启动卡在 NOW LOADING（4 分钟不结束）。回滚 master_config
            #     到 master_config.json.bak_collocal_20261102_230939 后恢复。
            #     原因待查（可能是客户端对新增 area/stage 的校验，或 master
            #     缓存拉取中断）。暂时回到 vtc_1：能玩，区域名显示虚拟塔。
            #
            #   真实的 type=5 区域（col_swo_sho_bir_020 等）资源不在 octo，
            #   直接指过去会黑屏死锁——也不要再用。
            # ★★★ 2026-11-03 用户要求：第二特训场是「简单/中等/高级/超级」，
            #   不是虚拟塔的 1234F。切到 master 里真实的 type=5 区域
            #   col_swo_sho_bir_020（name=第2特訓場，sub=ソード・ショーテル）：
            #     _01 EASY / _02 NORMAL / _03 HARD / _04 EXPERT
            #   背景映射链（已验证）：
            #     stage.stage_model_id = "dome_01"
            #       → stage_model_master.dome_01.resource_id = "bg_dome_01"
            #       → octo assetBundleList 里存在（md5 080b185f…, 1.7 MB）
            #       → 服务端 octo_assets/v1/32/8/414C746F324278/080b185f… 也在
            #   之前 2026-11-02 记的「资源不在 octo，会黑屏死锁」是**误判** ——
            #   那是 octo 缓存 owner/SELinux context 坏掉（UnauthorizedAccess）
            #   的时期测的，客户端根本读不到本地资源。权限修好后重新验证。
            "area_id": "col_swo_sho_bir_020",
            # ★ 2026-11-03：周积分/周星星改为从存档读。
            #   原来硬编码 0 —— 打多少局「WEEKLY SCORE」都不变，
            #   排行榜也永远停在 0 分。colosseumEnd 里累加。
            "weekly_star": int(state.get("_colosseum_star") or 0),
            "score": {"weekly": int(state.get("_colosseum_score") or 0)},
            # ★★★ 2026-11-02 用户要求「第一特训场做完去做第二特训场」。
            #   第 2 特训场主页三行空/异常的根因（反汇编
            #   ArenaTopSecondView.SetView 0x169C8D4 起）：
            #     · ranking.current == 0  → 0x169CC04 分支用静态字符串，
            #       界面显示「WEEKLY BEST  Opt」（Opt = 无排名占位）。
            #       给 1 即显示「RANKING 1」数字。
            #     · weak_team == "NONE"    → 0x169CC40 的 attrIcon 不显示
            #       （「Boss 属性：」后面空白）。给 DOG 显示属性图标。
            #     · weak_weapon_types == [] → 0x169CD1C 的 _weakIcon 循环
            #       没有图标（「有效：」后面空白）。给 3 个武器类型。
            #   WeaponType: SWORD=0 LANCE=1 HAMMER=2 SHOTEL=3 SATELLITE=4 GUN=5
            #   ColosseumWeakTeam: NONE=0 DOG=1 CAT=2 RABBIT=3 OTHER=4
            #
            # ★★★ 2026-11-02（第二次）：`weak_team` 在 DTO 里是
            #   `ColosseumWeakTeam`（**枚举 = int**，dump.cs:439532），
            #   之前发的是字符串 "NONE"/"DOG" —— 枚举字段收到字符串，
            #   客户端反序列化后 ColosseumGetResponseDto 可能整体失效，
            #   表现就是第二特训场关卡选择页 `ColosseumStageContent.
            #   SetupColosseumModule` 里 `rootDisplay.colosseumInfo` 为 null
            #   → NullReferenceException → 关卡列表空白、RANKING/评分显示
            #   默认值。这里改成 int。
            "ranking": {"current": 1, "total": 1},
            "weak_team": 1,
            # 与真实关卡 col_swo_sho_bir_020_01..04 的 weapon_type 对齐：
            #   [0, 3] = SWORD / SHOTEL
            "weak_weapon_types": [0, 3],
            # ★★★ 2026-10-24 用户反馈「第二特训场没有关卡」。
            #
            #   ColosseumGetResponseDto.stage_list 是 string[]（stage_id），
            #   原来给 [] 时界面一个关卡都列不出来。
            #
            #   ★ 更正（2026-11-02 晚）：上面「master 没有 COLOSSEUM 关卡」是
            #   误判。area.type=5 有 1623 条、其中 242 个挂着 stage
            #   （228×4 关 + 14×8 关，stage.quest_type=7 即斗技场）。
            #   现在 area_id 与 stage_list 都指向真实的 col_swo_sho_bir_020。
            #   注意：客户端**不用** stage_list（只进 ColosseumInfo.stageList 0x38），
            #   建格子走 area_id 反查，所以两边保持一致只是为了让数据自洽。
            # 真实第二特训场四关：EASY / NORMAL / HARD / EXPERT
            # （stage 表里 name 字段就是这四个词，客户端直接显示）
            "stage_list": ["col_swo_sho_bir_020_01", "col_swo_sho_bir_020_02",
                           "col_swo_sho_bir_020_03", "col_swo_sho_bir_020_04"],
            "term": {"weekly_start": now, "weekly_end": PERMANENT_END},
            # ★★★ 2026-11-02 用户反馈「RATING / RANKING 奖励弹窗图标空白」。
            #
            #   根因：奖励里写的 item_id 是 **crystal-cmn-s**，而 master
            #   `item` 表（官方数据，2813 行）里只有 crystal-cmn-l，
            #   没有 -s / -m。客户端 ItemExtendThumbController.UpdateItem
            #   （0x1B01A64）拿 ItemInfo 才拼出 assetName = "img_item_"+id，
            #   master 查不到该 item 时 ItemInfo 为 null → 整格不渲染 → 白图。
            #   （资源本身是有的：octo_db 里 img_item_crystal-cmn-l 的
            #     bundle md5=902ddca5de1058fe1103cd67182cabe0 / 10653 字节。）
            #
            #   另外 weekly_reward.rank/upper/lower 原来全 0，弹窗标题就显示
            #   「RANKING 0」；官方这是「上周排名」，0 不是有效名次，
            #   给 1 ~ 1（ColosseumWeeklyGetRewardContent.SetContent 里
            #   upper==lower 时只显示 rank 一个数）。
            "weekly_reward": {
                "rewards": _reward("crystal-cmn-l", 1),
                "rank": 1, "upper": 1, "lower": 1,
            },
            # ★ 2026-11-04：star 原来写死 0 —— 界面「★N 达成」永远显示 0。
            #   改成当前周星星数（colosseumEnd 里累加、钳在 0~5）。
            "weekly_star_reward": {
                "rewards": _reward("crystal-cmn-l", 1),
                "star": int(state.get("_colosseum_star") or 0),
            },
            "fixed_reward": {
                "rewards": _reward("crystal-cmn-l", 1),
                "star": int(state.get("_colosseum_star") or 0),
            },
            "is_valid_user": True,
            "display_tab_list": [],
            # ★ 2026-11-04 第 2 项：玩法说明。
            #   试过填 img_rule_scn_00，结果大奖赛界面直接黑屏（那张是场景
            #   规则图，不是 UI 说明图，客户端拿它当列表图渲染时崩了）。
            #   回滚成空数组 —— 界面不再黑屏，玩法页留空。
            "how_to_play_list": [],
            "colosseum_story_id": "",
            # ★ 2026-11-04 第 3 项：交换所。
            #   试过 exchange_material_ids=["gp_coin","gp_r_coin"] +
            #   is_exchangeable=True，结果大奖赛界面黑屏（客户端会立刻去拉
            #   兑换所数据，跟我们这边的 exchange 实现没对齐）。
            #   回滚成原始值 —— 兑换所按钮保持不可点，界面正常。
            "exchange_material_ids": [],
            "is_maintenance": False,
            "out_of_term": False,
            "is_exchangeable": False,
        }
        # ★★★ 2026-11-02 二分测试临时开关（定位第二特训场关卡空白）
        #   只要 D:\ag2severs\_colo_override.json 存在，就直接把它当作
        #   colosseumGet 的返回值。改 JSON + 重启服务端即可换一轮，无需改本文件。
        #   测完删掉这个 JSON 就恢复原逻辑。
        import os as _os
        import json as _json
        _flag = _os.path.join(HERE, "_colo_override.json")
        if _os.path.exists(_flag):
            try:
                with open(_flag, "r", encoding="utf-8") as _f:
                    return _json.load(_f)
            except Exception:
                pass

        if _seen:
            # ★★★ 2026-11-04：只抑制 weekly_reward（那个每次进页面都弹的大窗）。
            #   weekly_star_reward / fixed_reward 绝对不能置 null —— 实测打完
            #   一局再回斗技场主页时三个字段全 null，客户端渲染「★N 达成」
            #   奖励条直接 NRE，整个页面黑屏（只剩左侧滚动条）。
            #   这两个只是数据条，不是弹窗，保持有值不会每次弹。
            out["weekly_reward"] = None
        return out

    def colosseum_get_notification_term(state, data):
        """ColosseumGetNotificationTermResponseDto { term { start, end } }

        ★ 2026-11-03：第二特训场「特训准备」按钮点不动的根因。

          客户端进第二特训场时，和 colosseumGet 同一批发这个请求
          （日志 calls 里可以看到五连：colosseumGet / colosseumGetRewards /
          exchangeGetCurrentItemList / missionCheck /
          colosseumGetNotificationTerm）。

          原来没有 handler，请求落到 main.py 的 `elif name in cfg` 分支，
          把 master 里的默认行原样下发：

              "term": {"start": 0, "end": 0}

          DTO 只有 term 一个字段（dump.cs:439670，
          ColosseumGetNotificationTermTermResponseData 是 ulong start/end），
          客户端拿到 0 之后判定「不在期间」—— 这和 pvp_get_gp 里
          weekly_start=0 落进 IsTargetInside 的 start==0 分支是同一个坑。
          表现：点「特训准备」有请求、无报错、界面不切换。

          master 里的 ban_type / ban_message / mark 三个字段不在 DTO 里，
          这里不再输出。

        ★★★ 2026-11-19 用户要求：「大奖赛」页签上的「领取奖励」气泡不要显示。

          气泡由 Home.FooterArenaButton.UpdateBalloon 决定（RVA 0x17F4E90）：
              hasRival  = IUserInfo.IsArenaRivalAppeared()   （接口槽 80）
              hasReward = IUserInfo.IsColosseumNoti()        （接口槽 79）
          IsColosseumNoti()（0x16E2AC4）只读
          UserInfo._userColosseumNotiTermInfo（字段 0x1A0）的 isNotiShow；
          isNotiShow（0x1E13254）在 term 非空时调
          TimeInfo.IsTargetInside(start, end)（0x15E5F40）判断「现在是否在通知期内」。

          本 handler 之前返回 now..PERMANENT_END —— 等于通知期永远有效，
          所以 hasReward 恒为 true，气泡一直亮。
          改回 term = null：客户端 Update（0x1E132F4）里 hasTerm 置 0，
          isNotiShow 直接返回 false，气泡消失。
          这个 DTO 在客户端只有 UpdateColosseumNotiTerm 一个消费者，
          不再给 start/end 不会影响别的界面。
        """
        return {"term": None}

    def colosseum_get_rewards(state, data):
        """ColosseumGetRewardsResponseDto { ColosseumGetRewardsListResponseData[] list; }

        同批次的第二个。list 里每项是 {name, star, rarity, rewards,
        threshold, fixed_reward}，全是普通 data 类（不带
        ISerializationCallbackReceiver），[] 不会被还原成 null。

        ★ 2026-11-03：原来返回 [] —— 第二特训场的「奖励一览」界面是空白的。
        现在按星数 1~5 构造五档，奖励统一给 crystal-cmn-l
        （master item 表 2813 行里真实存在，rarity=5；
          crystal-cmn-s / -m 都不存在，不能用）。
        """
        lst = []
        for star in range(1, 6):
            lst.append({
                "name": "★%d" % star,
                "star": star,
                "rarity": min(star, 5),
                "rewards": _reward("crystal-cmn-l", star),
                "threshold": {"upper_limit": star, "lower_limit": star},
                "fixed_reward": None,
            })
        return {"list": lst}

    def colosseum_start(state, data):
        """ColosseumStartResponseDto —— 第二特训场开战。

        ★ 2026-11-03：原来**没有这个 handler**，调用落到裸 `{}`，
        客户端拿不到 token / waves / deck_cards，战斗根本起不来。

        ColosseumStartResponseDto 和 QuestStartResponseDto 字段几乎相同：
            token / auto / stage_id / deck_cards / waves /
            enemy_skills / stage_model / default_ai
        只多一个 `weak_team`（ColosseumWeakTeam，**枚举 = int**）。
        所以直接复用 battle_quest.build_quest_start，再补 weak_team。

        `vtc_1_01 ~ vtc_1_05` 在 master 的 stage 表里真实存在
        （1F~5F，mode.type=QUEST，共 232 条 vtc* 关卡），
        build_quest_start 能按 stage.mode.waves 正常构造波次。
        """
        import battle_quest
        import main as _m
        import pvp_handlers as _ph
        cfg = _ph._cfg(master_config)
        data = data or {}
        stage_id = data.get("stage_id") or ""
        deck_name = data.get("deck_name") or ""
        player_deck = _m._player_deck_cards(cfg, state, deck_name)
        resp = battle_quest.build_quest_start(
            cfg, stage_id,
            deck_name=deck_name,
            deck_cards=player_deck,
        )
        if resp is None:
            print("[colosseum] start 找不到关卡 %r" % (stage_id,), flush=True)
            return {}
        # ColosseumWeakTeam: NONE=0 DOG=1 CAT=2 RABBIT=3 OTHER=4
        # 与 colosseumGet 里的 weak_team=1 保持一致，界面上的 Boss 属性图标才对得上。
        resp["weak_team"] = 1
        # ★★★ 2026-11-03：必须把 token 登记进 state["_quest_tokens"]。
        #
        #   客户端开战后会调 /checkInterruptedData，把本地存的 colosseum_token
        #   发上来。main.py 那边的判定是：
        #       _known_set = set(state["_quest_tokens"].values())
        #       ok = all(tok in _known_set for each other token)
        #   不登记 → ok=False → 客户端弹
        #   「由于通信中途断开，或在其他设备登录，战斗中的数据已被丢弃」
        #   整场战斗直接作废。
        #
        #   实测（2026-11-03 05:07）：
        #     other=[('colosseum_token','6952707ad1f7c9c6')] known=[...] -> False
        #
        #   stage_id 用 vtc_1_01 这类，和 quest 的 stage_id 不冲突，共用同一张表。
        state.setdefault("_quest_tokens", {})[stage_id] = resp.get("token") or ""
        # 记录本场实际出战的队伍 —— colosseumEnd 的 card/character 必须非空，
        # 否则结果界面 BattleResultDisplayBase._SetupCharacterModel 会 NRE。
        state.setdefault("_colosseum_decks", {})[stage_id] = (
            resp.get("deck_cards") or [])
        print("[colosseum] start %s token=%s waves=%d deck=%d"
              % (stage_id, resp.get("token"), len(resp.get("waves") or []),
                 len(resp.get("deck_cards") or [])), flush=True)
        return resp

    def colosseum_end(state, data):
        """ColosseumEndResponseDto —— 第二特训场结算。

        ★ 2026-11-03：原来**没有这个 handler**，结算落到裸 `{}`，
        结果界面拿不到 status/score/card/character，整场战斗白打。

        复用 battle_quest.build_quest_end（它的 user/card/character/status/score
        与 ColosseumEndResponseDto 完全同形），再补齐 Colosseum 专属字段：
            star / before_data / rewards / fixed_display_rewards /
            is_daily_clear / is_maintenance / current

        `character[].intimacy` 在 Colosseum 版里多了 before_level/after_level，
        build_quest_end 只给 before/after，这里补成 1。
        """
        import battle_quest
        import pvp_handlers as _ph
        cfg = _ph._cfg(master_config)
        data = data or {}
        stage_id = data.get("stage_id") or ""
        deck_cards = (state.get("_colosseum_decks") or {}).get(stage_id) or []
        qe = battle_quest.build_quest_end(
            cfg, stage_id, data.get("token") or "",
            waves=data.get("waves") or [],
            max_damage=int(data.get("max_damage") or 0),
            average_damage=int(data.get("average_damage") or 0),
            battle_turn=int(data.get("battle_turn") or 0),
            max_boss_damage=int(data.get("max_boss_damage") or 0),
            total_damage=int(data.get("total_damage") or 0),
            deck_cards=deck_cards,
            # ★ 2026-11-03：胜负判定，与 questEnd 一致。
            player_remain_hp_list=data.get("player_remain_hp_list") or [],
        )
        (state.get("_colosseum_decks") or {}).pop(stage_id, None)
        # 战斗结束，把 colosseumStart 登记的 token 一并销掉（和 questEnd 一致）
        (state.get("_quest_tokens") or {}).pop(stage_id, None)
        chars = []
        for c in qe.get("character") or []:
            inti = dict(c.get("intimacy") or {})
            inti.setdefault("before_level", 1)
            inti.setdefault("after_level", 1)
            chars.append({"character_id": c.get("character_id"),
                          "intimacy": inti})

        # ★ 2026-11-03：周积分/周星星持久化。
        #   之前 score/star 是写死的 0 和本次伤害，打完就丢，colosseumGet
        #   永远读 0 —— 界面上「WEEKLY SCORE」和排行榜名次永远不动。
        #   before_data 是「战斗前」的快照，score/star 是「战斗后」的值。
        before_score = int(state.get("_colosseum_score") or 0)
        before_star = int(state.get("_colosseum_star") or 0)
        earned_score = int(qe.get("score") or 0)
        # 胜利给 1 星，失败不给 —— 官方周星星是按通关星数累积的
        earned_star = 1 if int(qe.get("status") or 0) == 0 else 0
        after_score = before_score + earned_score
        # ★★★ 2026-11-03 用户反馈「进不去了，是数据过界了，赢了加的星星过界了」。
        #   colosseumGetRewards 只发 1~5 五档（见 colosseum_get_rewards），
        #   客户端拿 weekly_star 去匹配 threshold，星星累到 11 就找不到档位 →
        #   斗技场页直接进不去。这里把累加值硬钳在 5，和奖励档位对齐。
        #   存档里超出的值已经单独清理（23078RKD5C.json 11 -> 5）。
        after_star = min(before_star + earned_star, 5)
        state["_colosseum_score"] = after_score
        state["_colosseum_star"] = after_star
        # 赢了就把这周最高分记下来，排行榜用
        if earned_score > int(state.get("_colosseum_best") or 0):
            state["_colosseum_best"] = earned_score

        # ★★★ 2026-11-04 用户要求「继续完善第二特训场的诸多功能」。
        #   结算 DTO 里有两个一直没用上的字段：
        #     first_time_rewards  —— 每关**第一次通关**的奖励
        #     is_daily_clear      —— **当天首通**标记
        #   以前分别写死 None / False，界面永远不弹首通奖励。
        #
        #   记录方式：
        #     state["_colosseum_cleared"] = {"col_..._01": true, ...}
        #     state["_colosseum_daily"]   = {"date": "2026-11-04",
        #                                    "stages": {"col_..._01": true}}
        #   注意用 `in` 判断而不是 `or`——已通关记录必须是 bool。
        import time as _t
        _won = int(qe.get("status") or 0) == 0
        first_time_rewards = None
        is_daily_clear = False
        if _won:
            cleared = state.setdefault("_colosseum_cleared", {})
            if not isinstance(cleared, dict):
                cleared = {}
                state["_colosseum_cleared"] = cleared
            if stage_id and stage_id not in cleared:
                # 按难度给：EASY/NORMAL/HARD/EXPERT 尾号 01..04
                _qty = {"01": 50, "02": 100, "03": 200, "04": 400}.get(
                    stage_id[-2:], 50)
                first_time_rewards = _reward("crystal-cmn-l", _qty)
                cleared[stage_id] = True
                print("[colosseum] first clear %s -> crystal x%d"
                      % (stage_id, _qty), flush=True)

            _today = _t.strftime("%Y-%m-%d", _t.localtime())
            daily = state.get("_colosseum_daily")
            if not isinstance(daily, dict) or daily.get("date") != _today:
                daily = {"date": _today, "stages": {}}
                state["_colosseum_daily"] = daily
            stages_today = daily.setdefault("stages", {})
            if stage_id and stage_id not in stages_today:
                stages_today[stage_id] = True
                is_daily_clear = True
                print("[colosseum] daily first clear %s (%s)"
                      % (stage_id, _today), flush=True)

        out = {
            "user": qe.get("user"),
            "card": qe.get("card") or [],
            "character": chars,
            "status": qe.get("status", 0),   # QuestEndStatus.WIN
            "intimacy_rewards": None,
            "first_time_rewards": first_time_rewards,
            "score": after_score,
            "star": after_star,
            "before_data": {"score": before_score, "star": before_star},
            "rewards": qe.get("enemy_rewards"),
            "fixed_display_rewards": None,
            "is_daily_clear": is_daily_clear,
            "is_maintenance": False,
            "current": "",
        }
        print("[colosseum] end %s status=%s score=%d(+%d) star=%d(+%d) cards=%d chars=%d"
              % (stage_id, out["status"], after_score, earned_score,
                 after_star, earned_star,
                 len(out["card"]), len(out["character"])), flush=True)
        return out

    def colosseum_get_ranking(state, data):
        """ColosseumGetRankingResponseDto { ColosseumGetRankingListResponseData[] list; }

        ★ 2026-11-03：原来**没有这个 handler**。第二特训场排行榜是
        独立调用（colosseumGetRanking），不跟 colosseumGet 一批走。

        返回玩家自己一条记录，避免空列表让排行榜单元格读 [0] 时 NRE。
        字段按 dump.cs:9746/9747/9749/9750 填。
        """
        # ★ 2026-11-04 第 4 项：排行榜只有 1 条。
        #   原来固定返回自己一条。现在扫描 user_states 下所有当前存档
        #   （排除 .bak/.before 历史文件），按 _colosseum_best 降序排名，
        #   当前玩家如果没有记录也会补进去。私服玩家少，读 20 多个
        #   ~7 MB 的 json 大约 200 ms，可以接受。
        import os as _os
        import glob as _glob
        import json as _json
        ub = state.get("userBase") or {}
        uid = str(ub.get("user_id") or ub.get("userId") or "local")
        name = str(ub.get("name") or ub.get("user_name") or "Player")

        _base = _os.path.join(HERE, "user_states")
        rows = []

        def _pick_card(_st):
            """从存档里取一张可展示的卡（队长优先，字段与 DTO 完全同名）。

            ★★★ 2026-11-04 用户报「排行榜按钮点不动」。实际点开后整页黑屏。
              logcat 真实栈：
                NullReferenceException
                  at Network.UserCardInfo..ctor (ColosseumGetRankingListCardResponseData dto)
                  at Network.BattleSettingRankInfo..ctor (ColosseumGetRankingListResponseData data)
                  at Home.Arena.ColosseumRankingContent.<SetupRankingInfo>b__10_0 (...)
              根因：原来 card 里 card_id 固定空串，客户端拿它查 master 的
              CardInfo 得到 null，UserCardInfo 构造函数解引用直接 NRE，
              整个 ColosseumRankingContent 渲染中断 —— 表现就是黑屏。
              现在从玩家自己的存档 userCard.cards 取真实卡（优先
              userDeck.deck[0] 的队长卡），card_id/exp/level/phase/
              skill_levels/memory_board 全用存档原值。
            """
            try:
                _cards = ((_st.get("userCard") or {}).get("cards") or [])
                _cards = [c for c in _cards
                          if isinstance(c, dict) and c.get("card_id")]
                if not _cards:
                    return None
                _want = None
                try:
                    for _dk in ((_st.get("userDeck") or {}).get("deck") or []):
                        for _c in (_dk.get("cards") or []):
                            _m = _c.get("main") if isinstance(_c, dict) else None
                            if isinstance(_m, dict) and _m.get("user_card_id"):
                                _want = _m["user_card_id"]
                                break
                        if _want:
                            break
                except Exception:
                    pass
                if _want:
                    for _c in _cards:
                        if _c.get("user_card_id") == _want:
                            return _c
                return _cards[0]
            except Exception:
                return None

        # 存档里 memory_board 的正常形状（有些模板存档缺这块，补上避免
        # UserCardInfo 读 memoryBoard.xxx 时又 NRE）。
        _MEMB_DEFAULT = {
            "parameter": {"speed": 0, "health": 0,
                          "attack": 0, "defense": 0},
            "skills": None, "skill_release_count": None,
            "inherences": {"inherence1": "", "inherence2": "",
                           "inherence3": "", "inherence4": ""},
            "time": {"reset": 0},
        }

        try:
            for _p in _glob.glob(_os.path.join(_base, "*.json")):
                _fn = _os.path.basename(_p)
                if ".bak" in _fn or ".before" in _fn:
                    continue
                try:
                    with open(_p, "r", encoding="utf-8") as _f:
                        _st = _json.load(_f)
                except Exception:
                    continue
                _ub = _st.get("userBase") or {}
                _uid = str(_ub.get("user_id") or _ub.get("userId") or "")
                if not _uid:
                    continue
                # ★ 2026-11-04：分数口径对齐主页「WEEKLY BEST」。
                #   主页那个数是 colosseumGet 的 score.weekly（= _colosseum_score，
                #   每场累加，玩家现在是 136855）；_colosseum_best 是**单场**
                #   最高分（104953），拿它排榜会和页面上写的数对不上。
                rows.append({
                    "user_id": _uid,
                    "name": str(_ub.get("name") or _ub.get("user_name") or "Player"),
                    "score": int(_st.get("_colosseum_score")
                                 or _st.get("_colosseum_best") or 0),
                    "card": _pick_card(_st),
                })
        except Exception as _exc:
            print("[colosseum] ranking scan failed: %r" % (_exc,), flush=True)

        # 当前玩家（内存态可能还没落盘）以 state 为准
        _found = False
        _self_card = _pick_card(state)
        for _r in rows:
            if _r["user_id"] == uid:
                _r["score"] = max(
                    _r["score"],
                    int(state.get("_colosseum_score")
                        or state.get("_colosseum_best") or 0))
                _r["name"] = name
                if _self_card:
                    _r["card"] = _self_card
                _found = True
                break
        if not _found:
            rows.append({"user_id": uid, "name": name,
                         "score": int(state.get("_colosseum_score")
                                      or state.get("_colosseum_best") or 0),
                         "card": _self_card})

        rows.sort(key=lambda x: (-x["score"], x["user_id"]))
        out_list = []
        for _i, _r in enumerate(rows[:50], 1):
            _c = _r.get("card") or {}
            if not _c.get("card_id"):
                # 最后一个兜底：拿当前玩家的卡，再不行用模板卡。
                _c = _self_card or {
                    "user_card_id": "", "card_id": "non_04_green_175",
                    "exp": 0, "level": 70, "phase": 0, "locked": False,
                    "skill_levels": {"skill1": 1, "skill2": 1, "skill3": 1},
                }
            out_list.append({
                "user_id": _r["user_id"],
                "name": _r["name"],
                "rank": _i,
                "honor": {"honor_id": "", "vtc_rank": 0},
                "ranking": _i,
                "score": _r["score"],
                "card": {
                    "user_card_id": str(_c.get("user_card_id") or ""),
                    "card_id": str(_c.get("card_id") or ""),
                    "exp": int(_c.get("exp") or 0),
                    "level": int(_c.get("level") or 1),
                    "phase": int(_c.get("phase") or 0),
                    "locked": bool(_c.get("locked") or False),
                    "skill_levels": _c.get("skill_levels")
                    or {"skill1": 1, "skill2": 1, "skill3": 1},
                    "memory_board": _c.get("memory_board") or _MEMB_DEFAULT,
                    "time": _c.get("time") or {"create": 0, "update": 0},
                },
            })
        print("[colosseum] ranking: %d entries (me=%s score=%d rank=%d)"
              % (len(out_list), uid,
                 int(state.get("_colosseum_score")
                     or state.get("_colosseum_best") or 0),
                 next((i for i, r in enumerate(rows[:50], 1)
                       if r["user_id"] == uid), 0)), flush=True)
        return {"list": out_list}

    def exchange_get_current_item_list(state, data):
        """ExchangeGetCurrentItemListResponseDto { ...EventListResponseData[] event_list; }

        ★★★ 2026-11-01 用户报「兑换所列表全空白」。

        根因：这里一直硬返回 `{"event_list": []}`，而 main.py 里
        （`_exchange_event_list` / `_h_exchange_get_current`，main.py:5302）
        早就有一份从 master `exchange` 表（1049 行）生成真实商品的实现。
        本模块的 install() 在 main 之后执行，把那份**覆盖**成了空数组 ——
        于是交换所页面只剩壳子。

        这里改成转调 main 的实现（函数内 import 避免循环依赖）。
        """
        try:
            import main as _m
            el = _m._exchange_event_list(state)
            n = sum(len(e.get("list") or []) for e in el)
            print("[exchange] (gap->main) event_list=%d items=%d"
                  % (len(el), n), flush=True)
            return {"event_list": el}
        except Exception as exc:
            print("[exchange] 转调 main 失败: %r" % (exc,), flush=True)
            return {"event_list": []}

    # ★ 2026-11-17：「有进行中的 API 缓存任务」探测。原来落到裸 {}，
    #   客户端当成「有未完成任务」，登录时走
    #   TitleManager._RecoveryBattleByApicache -> ResetMaster() -> explorationGet
    #   -> MMDataBuilder.SetResponse 里 GetMaster() 为 null -> NRE，卡 NOW LOADING。
    #   明确回答「查询成功、没有缓存任务」（key_type=NONE、空 key）。
    def apicachekey_get(state, data):
        return {"key_type": 0, "api_cache_key": "", "success": True}

    handlers["apicachekeyGet"] = apicachekey_get
    handlers["pvpList"] = pvp_list
    handlers["pvpGetSeason"] = pvp_get_season
    handlers["pvpGetGp"] = pvp_get_gp
    handlers["arenaGetInfo"] = arena_get_info
    # ★ 2026-11-03：劲敌出现判定。没有这一行，客户端永远认为劲敌不出现。
    handlers["arenaCheckRival"] = arena_check_rival
    handlers["colosseumGet"] = colosseum_get
    handlers["colosseumGetRewards"] = colosseum_get_rewards
    handlers["colosseumGetNotificationTerm"] = colosseum_get_notification_term
    # ★ 2026-11-03：补齐第二特训场的战斗三件套。
    #   之前只有上面三个「进界面」的调用，真正开打/结算/看排行全部落到裸 `{}`。
    handlers["colosseumStart"] = colosseum_start
    handlers["colosseumEnd"] = colosseum_end
    handlers["colosseumGetRanking"] = colosseum_get_ranking
    handlers["exchangeGetCurrentItemList"] = exchange_get_current_item_list
    handlers["pvpGetGpRanking"] = pvp_get_gp_ranking
    handlers["pvpGetGpGroupRanking"] = pvp_get_gp_group_ranking
    handlers["pvpGetSeasonRanking"] = pvp_get_season_ranking
    handlers["userAbilityStorage"] = user_ability_storage
    # ★ 2026-10-30：仓库的写入口。没有这一行，贴纸只能看不能存
    #   （abilityMove 落到裸 `{}`，服务端零动作）。
    handlers["abilityMove"] = ability_move
    # ★ 2026-10-30：出售。同一次操作客户端还发 abilitySell 的兄弟版
    #   （AbilitySellRequest 只带 List<string> + price，没有仓库那两截），
    #   两条都接上，避免从别的入口卖时又落空。
    handlers["abilitySellWithStorage"] = ability_sell_with_storage
    handlers["abilitySell"] = ability_sell
