"""按摩（リフレ）的两个动作接口。

七张 refle_* 主数据表已经从离线包装进 master_config（见
tools/build_refle_master.py），但客户端进按摩后还要这两个响应：

    refleGetContentList  ❌ 原本裸 {}  -> 这是"关卡列表"，空着就是"没有关卡"
    refleStart           ❌ 原本裸 {}  -> 开始一次按摩

DTO 来自 dump.cs：

    RefleGetContentListResponseDto { RefleGetContentListCharacterListResponseData[] character_list; }
        { string character_id; int bond_level; {int current,min,max;} bond_point;
          { int level; bool is_lock; bool is_new; string refle_content_id; }[] content_list; }
    RefleStartResponseDto { string refle_id; }

内容按角色分组、直接来自 refle_content 表（134 行 / 22 个角色），所以列表里的
每一项都是真实的 `refle_content_id`（例如 air_asmr_02），不是编的。
`is_lock` 一律给 false —— 锁住的话玩家还是点不进去，等于没修。

    import refle_handlers
    refle_handlers.install(RESPONSE_HANDLERS, _master_config)
"""


def install(handlers, master_config):

    # ---- 两个跨 handler 共享的常量（必须放在 install() 最前面，
    #      refle_get_content_list 在下面也要用）----
    #
    # refle_bond_level 表：21 个角色 × 24 行，level 2..25 —— 满级 25。
    # （refle_therapy_level 是另一条线「治愈Lv」，9 行 level 2..10，满级 10。）
    # 服务端不做按摩进度持久化，所以直接恒给满级。
    BOND_LEVEL_MAX = 25

    # 奖励模式（ごほうびモード）的解锁档位。
    # refle_special_feature 表（252 行 = 21 角色 × 4 部位 × 3 类型）：
    #     type=0  unlock_phase=1  「照片拍摄 <部位>」  条件 牵绊Lv4 到达
    #     type=1  unlock_phase=2  「自动按摩 <部位>」  条件 牵绊Lv6 到达
    #     type=3  unlock_phase=3  「背景选择 <部位>」  条件 牵绊Lv8 到达
    # MasterInfo.GetRefleSpecialFeatureInfo(int unlockPhase) 按这个阶段号查。
    # 给 0 表示一档都没解锁 —— 界面上「奖励」会带锁。
    UNLOCK_PHASE_MAX = 3

    def _bond_default():
        """RefleGetContentListCharacterListBondPointResponseData.

        The bar needs min < current <= max to render; 0/0/1 keeps it at zero
        rather than dividing by a zero range.
        """
        return {"current": 0, "min": 0, "max": 1}

    def refle_get_content_list(state, data):
        cfg = master_config() if callable(master_config) else {}
        contents = (cfg.get("refle_content") or {}).get("data") or []

        # group by character; a row without a character cannot be attached to
        # anybody, so it is skipped rather than filed under ""
        by_char = {}
        for row in contents:
            if not isinstance(row, dict):
                continue
            cid = row.get("character_id")
            rid = row.get("refle_content_id")
            if not cid or not rid:
                continue
            by_char.setdefault(cid, []).append(row)

        out = []
        for cid in sorted(by_char):
            rows = sorted(by_char[cid], key=lambda r: r.get("sequence") or 0)
            out.append({
                "character_id": cid,
                # 和 refle_get 保持一致（同一个「牵绊Lv」，两个界面都显示它）
                "bond_level": BOND_LEVEL_MAX,
                "bond_point": _bond_default(),
                "content_list": [
                    {
                        "level": 0,
                        # unlocked on purpose: a locked entry is one the player
                        # still cannot open, which is the bug we are fixing
                        "is_lock": False,
                        "is_new": False,
                        "refle_content_id": r.get("refle_content_id"),
                    }
                    for r in rows
                ],
            })
        return {"character_list": out}

    def refle_start(state, data):
        """Echo the requested id back.

        The client picks a refle_id out of the `refle` master table (181 rows,
        already installed) and posts it here; the response only has to carry
        it back so the play screen can look the definition up.
        """
        rid = ""
        if isinstance(data, dict):
            rid = data.get("refle_id") or ""
        return {"refle_id": rid}

    def refle_end(state, data):
        """RefleEndResponseDto —— 一次按摩结束的结算。

        原本落裸 `{}`，客户端拿到的 DTO 十个字段全是 null，判通信错误。
        日志实证（2026-10-04 16:45 / 17:08 / 17:12 / 17:14 四次）：
            请求 {"refle_id":"refle_hand_miy_special","grade":"LOW"}
            响应 {}                      <- 就是这个

        结构（dump.cs:450009，全部照抄字段名）：
            string character_id;
            {int before,after;}                        therapy_level
            {{int current,min,max} before,after;}      therapy_point
            {float before,after;}                      bond_point_coefficient
            {int before,after;}                        bond_level
            {int earned; {c,min,max} before,after;}    bond_point
            [{RefleContentType type; string refle_situation_id;}]
                                                       therapy_unlock_content_list
            bool is_up_pvp_battle_rewards; ulong now; ulong pvp_battle_rewards_up_limit;

        数值怎么定（服务端不做按摩进度持久化，所以一律给"没变化"）：
          · before == after —— 本次没有升级，结算画面显示 ±0
          · 三个 (current,min,max) 给 (0,0,1) —— 同 _bond_default()，进度条需要
            min < max 才画得出来，0/0/0 会除以零区间
          · now / pvp_battle_rewards_up_limit 给 0 —— 它们是 ulong 时间戳，
            编造的值比 0 危险（FACT：pvpGetGp 的 term 给 0 才走 cbz 短路）
          · character_id 从 refle 主表按 refle_id 反查（181 行，本机实测
            refle_hand_miy_special / refle_upperleg_miy_special /
            refle_back_non_special 三个都在表里）
        """
        cfg = master_config() if callable(master_config) else {}
        rid = ""
        if isinstance(data, dict):
            rid = data.get("refle_id") or ""

        cid = ""
        for row in ((cfg.get("refle") or {}).get("data")) or []:
            if isinstance(row, dict) and row.get("refle_id") == rid:
                cid = row.get("character_id") or ""
                break

        pt = {"current": 0, "min": 0, "max": 1}
        return {
            "character_id": cid,
            "therapy_level": {"before": 0, "after": 0},
            "therapy_point": {"before": dict(pt), "after": dict(pt)},
            "bond_point_coefficient": {"before": 4.0, "after": 4.0},
            # 和 refleGet 保持一致：已满级，所以 before == after
            "bond_level": {"before": BOND_LEVEL_MAX, "after": BOND_LEVEL_MAX},
            "bond_point": {"earned": 0,
                           "before": dict(pt),
                           "after": dict(pt)},
            # 空数组：本次没有解锁新内容。注意这一族 DTO 的空数组会被
            # OnAfterDeserialize 改写成 null —— 客户端对 null 有判空（同
            # fitnessEnd 的 new_honors），所以是安全的。
            "therapy_unlock_content_list": [],
            "is_up_pvp_battle_rewards": False,
            "now": 0,
            "pvp_battle_rewards_up_limit": 0,
        }

    # ★★ 这个 handler 原来是【缺失】的 ★★
    #
    # MeloResponseDto 里 refle 家族有四个：refleGet / refleGetContentList /
    # refleStart / refleEnd，而 refleGet 一直没有 handler -> 落到「未知调用」
    # 兜底 -> 返回 DTO 骨架（六个字段全 null）。
    #
    # 后果在按摩首页上看得见：RefleSelectTopItemBox 显示「图标 + 数量」，
    # 数据来自 RefleGetResponseDto.refle_item_list[]，拿不到就是空的。
    #
    # 道具定义在 refle 表的 consumptions.multi_item —— 全部 181 行扫下来只有两个：
    #     relax_set    quantity 1   （priority 2）
    #     relax_stamp  quantity 10  （priority 1）
    # 两者 join_operator = "OR"，即任选其一都能开一次按摩。
    # 图标客户端按 `img_item_<item_id>` 拼，树里两个都有：
    #     img_item_relax_set   (GhCds1, 9,999 B)
    #     img_item_relax_stamp (4kEh6f, 6,552 B)
    #
    # 数量给 ITEM_QUANTITY：服务端不做按摩进度持久化（见 refle_end 的注释），
    # 所以道具不会真的被扣，给一个充足值即可。
    ITEM_QUANTITY = 999

    def _bond_point_max():
        return {"current": 1, "min": 0, "max": 1}

    def refle_get(state, data):
        """RefleGetResponseDto (dump.cs:450236) —— 按摩首页。

            { string selected_character_id; int therapy_level;
              { int current, min, max; } therapy_point;
              { string character_id; int bond_level;
                { int current, min, max; } bond_point; }[] character_list;
              { string refle_situation_id; RefleSituationType type; bool is_lock;
                { string refle_id; bool is_lock; }[]                    refle_normal_list;
                { string refle_id; bool is_lock; int unlock_phase; }[]  refle_special_list;
              }[] refle_situation_list;
              { string item_id; int quantity; }[] refle_item_list; }

        ★ refle_situation_list 按部位给，部位名/顺序来自 refle_situation 表（4 行：
          hand 手掌 / upperleg 大腿 / back 背中 / clavicle 锁骨）。
        ★ 每个部位下面挂该部位的 normal / special 两种 refle_id，
          从 refle 表按 (refle_situation_id, type) 分组得到（type 0=normal 1=special）。
          is_lock 一律 false —— 锁住的话玩家点不进去，等于没修（同 refleGetContentList）。

        ★ 空数组要注意：这一族 DTO 的 [] 会被 OnAfterDeserialize 改写成 null，
          但客户端对这两个 list 有判空（同 refleEnd 的 therapy_unlock_content_list），
          所以给空数组是安全的 —— 不过这里本来就有数据，不涉及。
        """
        cfg = master_config() if callable(master_config) else {}
        refle_rows = (cfg.get("refle") or {}).get("data") or []
        situ_rows = (cfg.get("refle_situation") or {}).get("data") or []

        # ---- 道具：把 refle 表里所有消耗项收集起来 ----
        items = {}
        for row in refle_rows:
            if not isinstance(row, dict):
                continue
            cons = row.get("consumptions") or {}
            for mi in (cons.get("multi_item") or []):
                if not isinstance(mi, dict):
                    continue
                for it in (mi.get("item_list") or []):
                    if isinstance(it, dict) and it.get("item_id"):
                        items[it["item_id"]] = ITEM_QUANTITY
            for it in (cons.get("item") or []):
                if isinstance(it, dict) and it.get("item_id"):
                    items[it["item_id"]] = ITEM_QUANTITY

        # ---- 部位 -> normal / special 的 refle_id ----
        by_sit = {}
        for row in refle_rows:
            if not isinstance(row, dict):
                continue
            sit = row.get("refle_situation_id")
            rid = row.get("refle_id")
            if not sit or not rid:
                continue        # 骨架行（refle_id 为空）跳过
            g = by_sit.setdefault(sit, {"normal": [], "special": []})
            if row.get("type") == 1:
                g["special"].append(rid)
            else:
                g["normal"].append(rid)

        situation_list = []
        for s in sorted(situ_rows, key=lambda r: r.get("sequence") or 0):
            sid = s.get("refle_situation_id")
            if not sid:
                continue
            g = by_sit.get(sid) or {"normal": [], "special": []}
            situation_list.append({
                "refle_situation_id": sid,
                "type": s.get("refle_situation_type") or 0,
                "is_lock": False,
                "refle_normal_list": [
                    {"refle_id": r, "is_lock": False} for r in g["normal"]
                ],
                # unlock_phase 是「奖励模式（ごほうびモード）」的解锁档位。
                #
                # refle_special_feature 表（252 行 = 21 角色 × 4 部位 × 3 类型）：
                #     type=0  unlock_phase=1  「照片拍摄 <部位>」  条件 牵绊Lv4 到达
                #     type=1  unlock_phase=2  「自动按摩 <部位>」  条件 牵绊Lv6 到达
                #     type=3  unlock_phase=3  「背景选择 <部位>」  条件 牵绊Lv8 到达
                #
                # MasterInfo.GetRefleSpecialFeatureInfo(int unlockPhase) 就是按这个
                # 阶段号查的。给 0 表示一档都没解锁 —— 界面上「奖励」会带锁。
                # 牵绊已经拉满（BOND_LEVEL_MAX=25 >= 8），所以这里给最高档。
                "refle_special_list": [
                    {"refle_id": r, "is_lock": False,
                     "unlock_phase": UNLOCK_PHASE_MAX}
                    for r in g["special"]
                ],
            })

        # ---- 角色列表：和 refleGetContentList 同一份数据，保持一致 ----
        contents = (cfg.get("refle_content") or {}).get("data") or []
        chars = sorted({r.get("character_id") for r in contents
                        if isinstance(r, dict) and r.get("character_id")})
        character_list = [
            {"character_id": cid,
             "bond_level": BOND_LEVEL_MAX,
             "bond_point": _bond_point_max()}
            for cid in chars
        ]

        # 选中的角色：优先用请求里带的，否则第一个
        sel = ""
        if isinstance(data, dict):
            sel = data.get("character_id") or data.get("selected_character_id") or ""
        if not sel and character_list:
            sel = character_list[0]["character_id"]

        return {
            "selected_character_id": sel,
            "therapy_level": 1,
            # min < current <= max，进度条要 min < max 才画得出来（同 _bond_default）
            "therapy_point": _bond_default(),
            "character_list": character_list,
            "refle_situation_list": situation_list,
            "refle_item_list": [
                {"item_id": k, "quantity": v} for k, v in sorted(items.items())
            ],
        }

    handlers["refleGet"] = refle_get
    handlers["refleGetContentList"] = refle_get_content_list
    handlers["refleStart"] = refle_start
    handlers["refleEnd"] = refle_end
