"""「晓之圣域」（探索 / survival）—— 完整逻辑实现。

客户端里 survivalAreaDto / survivalStageDto 的类型就是
ExplorationAreaMasterResponseDto / ExplorationMasterResponseDto。

主数据（构造）：exploration_scheduler / exploration_area / exploration(3 层)
    D:\\ag2work\\_build_exploration_master.py
    D:\\ag2work\\_upgrade_exploration_master.py   （map_count=3 + 首通奖励）

会话状态放在存档的 `_explorationSession`（客户端不读）：

    {
      "exploration_id": "sv_1_1", "level": 30, "map_count": 3, "floor": 1,
      "teams": {"TEAM1": {x, y, ap, cards[{user_card_id,hp,max_hp,...}]}, ...},
      "floor_cleared": {"1": [event_id, ...], "2": [], "3": []},
      "turn_count": 0, "win_count": 0,
      "floor_rewards": [], "total_rewards": [], "drop_items": [],
      "started_at": <ms>,
    }

## 逻辑

* **AP**：移动扣掉实际距离的 AP；AP 不够就原地不动。
* **事件**：TRAP 扣血 / HEAL 回血 / ITEM 进 drop_items / REWARD 进 floor_rewards；
  ENEMY 不立即结算，等 explorationBattleStart。
* **层**：一层的事件清完后自动进下一层；最后一层清完 = COMPLETE。
* **首通**：第一次到达某一层时给 first_time_rewards。
* **全灭**：三队所有卡 HP 归零 → ANNIHILATION。
* **撤退**：status=RETIRE，已拿到的 total_rewards 按层折成 result_rewards。
* **道具**：bp-3 加 AP，从存档的 itemList 真扣。
* **时间**：userExploration.time 用毫秒时间戳。

## 接口（dump.cs:426360 起）

explorationStart / explorationGet / explorationOccurEvent /
explorationBattleStart / explorationBattleEnd / explorationRetire /
explorationUseItem / explorationinformationGetInfo /
userExploration / storyCheckExploration
"""
import os
import random
import time

# ExplorationPatternCategory
BLOCK, ITEM, TRAP, REWARD, ENEMY, HEAL = 0, 1, 2, 3, 4, 5
# ExplorationRewardRarity
BRONZE, SILVER, GOLD, RAINBOW = 0, 1, 2, 3
# ExplorationEndStatus
WIN, LOSE, CLEAR, COMPLETE, RETIRE, ANNIHILATION = 0, 1, 2, 3, 4, 5

# ★★★ 2026-11-27 恢复原版 5 宽 × 6 长（用户确认晓之圣域原版网格）。
#   11-18 改成 5×6 后崩，当时归咎于「客户端网格固定尺寸」，反汇编证明那个
#   判断是错的：MMUIMapController.Initialize 的 _width/_height 和
#   MMSlantTileController._tiles 都直接来自本响应的 width/height
#   (MMMapData.width @0x30 -> MMMapInfo.get_width @0x1CF0F40)，客户端完全
#   跟随服务端尺寸，不存在写死的 7×7。
#   真正越界的是**存档里 7×7 时代遗留的队伍坐标**：
#     MMUIUnitController.Initialize @0x20E5670 -> GetUITile(unit.x, unit.y)
#     -> MMUITileController.GetUITile @0x18C7BC8 / GetTile @0x2027F4C
#   两者都做 GetLength 边界检查，x>=width 直接抛 IndexOutOfRangeException。
#   2026-11-27 实测存档：7WDB27SX=(5,0)、4Q5VH1S4=(5,5)，5 列下必然越界。
#   => 修法：本文件下发/接收队伍坐标全部 clamp 到网格内；
#      另出 cn.135 客户端补丁把 GetTile/GetUITile 的越界改成 clamp 兜底。
MAP_W = 5
MAP_H = 6
# ★ 2026-11-27：客户端 MMDefine.MAX_ACTION_POINT 常量 = 100（dump.cs 368639），
#   MMDataBuilder.CreateGroupData 用 mov w9,#0x64 硬写 maxActionPoint，
#   currentActionPoint 取服务端 current_action_point。服务端所有 AP 计算
#   一律以 100 为上限，初始满值。
MAX_ACTION_POINT = 100
# ★ 2026-11-22 用户规则：晓之圣域是**双队**（TEAM1 + TEAM2），
#   读塔编队 userGroup.GROUPx（每队 4 人 = front 2 + back 2）；TEAM3 不存在。
TEAMS = ("TEAM1", "TEAM2")

# ★ 2026-11-18 原版地图物件资源（资源树里全部存在，已 GET 实测 200）：
#   格子底板   img_ui_piece_map_ban-blank_01       128x128（空白）
#   属性水晶   img_ui_piece_map_ban-{red,blue,green,black,white}_01  128x128
#   宝箱       img_ui_piece_map_box-{bronze,silver,gold,rainbow}_01  128x128
#   洞         img_ui_piece_map_hole_00
#   探索点     img_ui_piece_map00/01/02            230x230
ATTR_CRYSTAL = {
    0: "img_ui_piece_map_ban-red_01",     # Attribute.RED
    1: "img_ui_piece_map_ban-blue_01",    # Attribute.BLUE
    2: "img_ui_piece_map_ban-green_01",   # Attribute.GREEN
    3: "img_ui_piece_map_ban-black_01",   # Attribute.BLACK
    4: "img_ui_piece_map_ban-white_01",   # Attribute.WHITE
}
# ★★★ 2026-11-27 用户报「敌对模型图标不要用角色图标」。
#   客户端给每个 ENEMY 事件创建 3D 单位（MMExecuteInfo.allUnits 里
#   category==4 分支 -> MMCharacterUnit..ctor(MMExecuteEventInfo) @0x1C728A4），
#   模型资源 = MMResourceDefine.GetEnemySDSpineId(resourceId) @0x1823418
#   = string.Format("spi_scn_map_sd_{0}", resourceId)。
#   之前下发的是 2D 图标名 img_ui_piece_map_ban-red_01，
#   拼出 spi_scn_map_sd_img_ui_piece_map_ban-red_01 不存在 -> 加载失败
#   -> fallback 成默认角色 spine（实测地图上敌人变成红发少女）。
#   octo_db.json 的 resourceList 里真实存在的敌人地图 spine：
#     spi_scn_map_sd_ene_00_{red,blue,green,black,white,crystal}
#     spi_scn_map_sd_ene_01_{...} / ene_02_gold
#   所以 resource_id 必须给 "ene_00_<colour>"（客户端自己补 spi_scn_map_sd_ 前缀）。
#   2D 事件图标不走 resource_id（MMUIEventUnit 的 prefab 自带夸克/宝箱/回复模块），
#   换成 SD 名不影响格子图标。
ATTR_SD = {
    0: "ene_00_red",      # Attribute.RED
    1: "ene_00_blue",     # Attribute.BLUE
    2: "ene_00_green",    # Attribute.GREEN
    3: "ene_00_black",    # Attribute.BLACK
    4: "ene_00_white",    # Attribute.WHITE
}
ENEMY_SD_DEFAULT = "ene_00_crystal"
# ★ 2026-11-27 用户报「地图背景缺失（格子全是白色空白）」：
#   octo_db.json 里真实存在 10 张探索地图背景
#     bg_map-{red,blue,green,black,white}_{01,02}
#   原来 _build_map 的 resource_id 下发空串（11-18 为了避开
#   img_ui_piece_map_ban-blank_01 的白底），结果背景根本不加载，
#   露出白底。改成按关卡 attribute 下发对应的 bg_map-*_01。
BG_MAP = {
    0: "bg_map-red_01",      # Attribute.RED
    1: "bg_map-blue_01",     # Attribute.BLUE
    2: "bg_map-green_01",    # Attribute.GREEN
    3: "bg_map-black_01",    # Attribute.BLACK
    4: "bg_map-white_01",    # Attribute.WHITE
}
BG_MAP_DEFAULT = "bg_map-black_01"
BOX_BY_RARITY = {
    BRONZE: "img_ui_piece_map_box-bronze_01",
    SILVER: "img_ui_piece_map_box-silver_01",
    GOLD: "img_ui_piece_map_box-gold_01",
    RAINBOW: "img_ui_piece_map_box-rainbow_01",
}
BLOCK_ICON = "img_ui_piece_map_hole_00"
GROUND_ICON = "img_ui_piece_map00"

# item 表里真实存在的 id（category 1 = 结晶，3 = BP 回复）
CRYSTAL_ITEM = "crystal-black-s"
AP_ITEM = "bp-3"

# ★ 2026-11-18 用户拍板：探索地图内「回复」界面只接受 ItemCategory
#   13 / 14 / 15（EXPLORATION_HEAL / EXPLORATION_HEAL_AP /
#   EXPLORATION_REVIVE）。crystal-black-s 是 category 1
#   （LIMITBREAK_MATERIAL），会显示在列表里，但选中后 OK 按钮永远是灰的 ——
#   客户端不给它分配治疗目标（MMUIInformationHealModule._EnableDecideButton
#   @0x1935F04，_selectedItemList @0x88 一直是空）。
#   master 的 item 表里 cat 13/14/15 一共只有 7 个：
#     14 stone_01 能量水果(小) / stone_02 能量水果(大)
#     15 all_heal_map_01 救急箱 / rebirth_one_map_01 逆转补给(小)
#        rebirth_one_map_02 逆转补给(大)
#     13 heal_team_map_01 治愈霜(小) / heal_team_map_02 治愈霜(大)
EXPLORATION_HEAL_ITEM = "heal_team_map_01"
EXPLORATION_AP_ITEM = "stone_01"

# ★ 战斗场景：**不借主线的 moka02**（那个界面已经损坏）。
#   探索用自己的地牢场景 dungeon_01 -> bg_dungeon_01。
EXPLORATION_MODEL = "dungeon_01"


# ======================================================================
# ★★★ 探索队伍配置区（2026-11-17 用户要求：探索队伍单独写一个区）
#
# 这里每一种结构都必须和客户端 DTO 一一对应。任何一个字段缺失，
# MMDataBuilder.CreateGroupData 都会在对应的 cbz 上抛
# NullReferenceException，游戏卡在 NOW LOADING 进不去地图。
#
# ---- ExplorationGetGroupTeamsCardsResponseData ----
#     formation        @0x10  TeamFormationType（1=队长, 2=队员）
#     user_card_id     @0x18  string
#     hp               @0x20  int
#     max_hp           @0x24  int
#     skill_recasts    @0x28  ExplorationGetGroupTeamsCardsSkillRecastsResponseData
#     skill_use_counts @0x30  ExplorationGetGroupTeamsCardsSkillUseCountsResponseData
#     memory_board     @0x38  MemoryBoardDto
#
# ---- MemoryBoardDto（客户端字段，0x38 之后依次读取，缺一个就崩）----
#     parameter           @0x10  MemoryBoardParameterResponseData
#     skills              @0x18  MemoryBoardSkillsResponseData            ← 2026-11-17 补
#     skill_release_count @0x20  MemoryBoardSkillReleaseCountResponseData ← 2026-11-17 补
#     inherences          @0x28  MemoryBoardInherencesResponseData        ← 2026-11-17 补
#     unlock              @0x30  bool
#     complete            @0x31  bool
#
# 证据：CreateGroupData @0x1C7E3EC
#     0x1c7ea24  ldr x8, [x21, #0x38]   ; card.memory_board
#     0x1c7ea2c  ldr x8, [x8,  #0x18]   ; memory_board.skills
#     0x1c7ea30  cbz x8, 0x1C7ECCC      ; ★ skills == null -> NRE
#     0x1c7ea34  ldr x1, [x8,  #0x18]   ; skills.skill1
#     0x1c7ea5c  ldr x1, [x8,  #0x20]   ; skills.skill2
#     0x1c7ea88  ldr x1, [x8,  #0x28]   ; skills.skill3
# 旧版本这里下发的是 {"parameter", "time", "unlock", "complete"}：
#   skills 等三个字段全部缺失，且 "time" 客户端根本不认识 —— 这就是
#   CreateGroupData NRE 的根因。
# ======================================================================
EXPLORATION_CARD_HP = 99999
EXPLORATION_SKILL_RECASTS = {"skill1": 0, "skill2": 0, "skill3": 0}
EXPLORATION_SKILL_USE_COUNTS = {"skill1": 0, "skill2": 0, "skill3": 0}
EXPLORATION_MEMORY_BOARD = {
    "parameter": {"speed": 0, "health": 0, "attack": 0, "defense": 0},
    "skills": {"skill0": "", "skill1": "", "skill2": "", "skill3": "",
               "leader": ""},
    "skill_release_count": {"skill0": 0, "skill1": 0, "skill2": 0,
                            "skill3": 0, "leader": 0},
    "inherences": {"inherence1": "", "inherence2": "", "inherence3": "",
                   "inherence4": ""},
    "unlock": False,
    "complete": False,
}


def _exploration_card_dto(card, formation):
    """探索队伍里单张卡的 DTO。所有探索卡都走这一个函数，避免各处结构漂移。"""
    return {
        "formation": formation,
        "user_card_id": card.get("user_card_id") or "",
        "hp": int(card.get("hp") or EXPLORATION_CARD_HP),
        "max_hp": int(card.get("max_hp") or EXPLORATION_CARD_HP),
        "skill_recasts": dict(EXPLORATION_SKILL_RECASTS),
        "skill_use_counts": dict(EXPLORATION_SKILL_USE_COUNTS),
        "memory_board": dict(EXPLORATION_MEMORY_BOARD),
    }


def _now_ms():
    return int(time.time() * 1000)


def install(handlers, master_config):

    def _cfg():
        return master_config() if callable(master_config) else (master_config or {})

    # ------------------------------------------------------------ 奖励

    def _empty_reward():
        import battle_quest as bq
        return bq._empty_reward(_cfg())

    def _reward(luna=0, items=None, exp=0):
        r = _empty_reward()
        n = r.get("normal")
        if isinstance(n, dict):
            for k, v in list(n.items()):
                if isinstance(v, list):
                    n[k] = []
            n["luna"] = ([{"amount": int(luna)}] if luna else [])
            n["item"] = [{"item_id": i, "quantity": int(q)}
                         for i, q in (items or [])]
            n["user_exp"] = int(exp or luna or 0)
            # ★ 2026-11-18 用户拍板：Unity 的 JsonUtility 会把空数组 "[]"
            #   解析成 null。客户端 MMUIFloorResultParameterContent
            #   _SetInitialParameter @0x1928CC4 对 lunaReward.normal.point
            #   直接 `cbz x8` 判空 -> NullReferenceException -> 撤退结算界面
            #   卡死（frida 实测 point=0x0，data/user/characters 全部非 null）。
            #   给一个 quantity=0 的占位元素，JsonUtility 才会建出非 null 数组；
            #   长度 1 -> 0x1928CCC 不跳 -> point[0].quantity=0 -> 界面显示 0 点。
            n["point"] = [{"type": 0, "min": 0, "max": 0,
                           "quantity": 0, "probability": 0, "current": 0}]
        r["intimacy"] = []
        r["training"] = []
        return r

    # ------------------------------------------------------------ 主数据

    def _explorations():
        return ((_cfg().get("exploration") or {}).get("data")) or []

    def _exploration_by_id(eid):
        for e in _explorations():
            if e.get("exploration_id") == eid:
                return e
        return {}

    def _level_of(e):
        try:
            seq = int(e.get("sequence") or 1)
        except (TypeError, ValueError):
            seq = 1
        return 30 + 15 * (seq - 1)

    # ------------------------------------------------------------ 会话

    def _session(state):
        s = state.get("_explorationSession")
        return s if isinstance(s, dict) else {}

    def _deck_cards(state, group_name, team_name):
        """塔编队（userGroup.GROUPx.TEAMy）-> 4 个角色的出战卡。

        ★ 2026-11-22 用户规则：晓之圣域是双队，读塔编队的一队；
          每队 4 人（front 2 + back 2）。
        """
        g = ((state.get("userGroup") or {}).get(group_name)) or {}
        t = g.get(team_name) or {}
        out = []
        for fkey in ("front", "back"):
            for slot in ((t.get(fkey) or {}).get("cards") or []):
                m = (slot or {}).get("main") or {}
                if not isinstance(m, dict):
                    continue
                ucid = m.get("user_card_id") or ""
                if not ucid:
                    continue
                out.append({
                    "user_card_id": ucid,
                    "hp": 99999,
                    "max_hp": 99999,
                    "skill_recasts": {"skill1": 0, "skill2": 0, "skill3": 0},
                    "skill_use_counts": {"skill1": 0, "skill2": 0, "skill3": 0},
                })
        return out

    def _group_name_for(state, group_name=""):
        """晓之圣域用哪个塔编组。

        ★ 2026-11-22 用户规则：开局时选塔的组，选好后本局不能更换
          （会话里已快照）。客户端传 ExplorationStartRequest._group_name；
          为空/非法时回落 GROUP1。
        """
        ug = state.get("userGroup") or {}
        names = ["GROUP%d" % i for i in range(1, 7)]
        g = str(group_name or "")
        if g in names:
            return g
        if g.startswith("DECK"):
            cand = "GROUP" + g[4:]
            if cand in names:
                return cand
        cur = str(ug.get("current") or "")
        if cur in names:
            return cur
        return "GROUP1"

    def _new_session(state, exploration_id, e, group_name=""):
        map_count = max(1, int(e.get("map_count") or 1))
        _gname = _group_name_for(state, group_name)
        sess = {
            "exploration_id": exploration_id,
            "level": _level_of(e),
            "map_count": map_count,
            # 会话快照：队伍在出发时固定，之后玩家改编成也不影响本局。
            "group_name": _gname,
            "floor": 1,
            # ★ 2026-11-27 用户要求「进入游戏元气度必须是满的」：
            #   客户端元气度上限硬编码 100（MMDataBuilder.CreateGroupData
            #   0x1C7E528 mov w9,#0x64 / 0x1C7E52C stp w9,w8,[x25,#0x28]，
            #   即 max=100、current=服务端 current_action_point），
            #   原来初始 ap=10 导致进图就显示 10%。改成满值 100。
            "teams": {
                name: {"x": 0, "y": 0, "ap": MAX_ACTION_POINT,
                       "cards": _deck_cards(state, _gname, name)}
                for name in TEAMS
            },
            "floor_cleared": {str(i): [] for i in range(1, map_count + 1)},
            "turn_count": 0,
            "win_count": 0,
            "floor_rewards": [],
            "total_rewards": [],
            "drop_items": [],
            "started_at": _now_ms(),
        }
        state["_explorationSession"] = sess
        return sess

    def _ensure_session(state, eid=""):
        sess = _session(state)
        if eid:
            if sess.get("exploration_id") != eid:
                return _new_session(state, eid, _exploration_by_id(eid))
            # 老会话可能缺新字段（热重载）
            sess.setdefault("floor_cleared",
                            {str(i): [] for i in
                             range(1, int(sess.get("map_count") or 1) + 1)})
            sess.setdefault("floor_rewards", [])
            sess.setdefault("total_rewards", [])
            sess.setdefault("drop_items", [])
            return sess
        if not sess.get("exploration_id") and _explorations():
            first = _explorations()[0].get("exploration_id") or ""
            return _new_session(state, first, _exploration_by_id(first))
        return sess

    # ------------------------------------------------------------ 地图

    def _build_map(exploration_id, e, floor, cleared):
        """7×7，按层用不同种子；同一层每次布局一样。"""
        rng = random.Random("exp:%s:%d" % (exploration_id, floor))
        try:
            _attr = int(e.get("attribute") or 0)
        except (TypeError, ValueError):
            _attr = 0
        events = []
        for y in range(MAP_H):
            for x in range(MAP_W):
                if x == 0 and y == 0:
                    continue
                roll = rng.random()
                if roll < 0.18:
                    cat, extra = BLOCK, {}
                elif roll < 0.45:
                    # ★ 2026-11-18 用户要求「boss 和小怪调用战斗系统做好」：
                    #   BOSS 走 BOSS 战界面、bos* 大模型、HP×3，独占站位所以数量 1。
                    # ★ 2026-11-27 实测：把这里改成客户端真实枚举 BOSS=0 之后，
                    #   客户端 isBoss()=true 走 BOSS 战分支，点「战斗」**不发
                    #   battleStart**、直接退回地图（服务端日志无该请求）。
                    #   BOSS 战流程还差东西，先保持 2（客户端 isBoss()=false，
                    #   普通战能打），等 BOSS 战单独排查完再改。
                    cat, extra = ENEMY, {"enemy_type": 2, "enemy_count": 1}
                elif roll < 0.55:
                    # 普通小怪，一队 2 只（和官方普通波一致）
                    cat, extra = ENEMY, {"enemy_type": 1, "enemy_count": 2}
                elif roll < 0.70:
                    # ★ 2026-11-18：掉探索回复道具（cat 13 治愈霜），
                    #   不是结晶 —— 结晶 category 1 在回复界面不可用。
                    cat, extra = ITEM, {"item_type": 0,
                                        "item_id": EXPLORATION_HEAL_ITEM}
                elif roll < 0.82:
                    cat, extra = REWARD, {"reward_rarity": BRONZE}
                elif roll < 0.92:
                    cat, extra = HEAL, {"heal_type": 0,
                                        "value": 2000 + 500 * floor}
                else:
                    cat, extra = TRAP, {"damage_type": 0,
                                        "value": 800 + 200 * floor}
                eid_pos = "%s_f%d_%d_%d" % (exploration_id, floor, x, y)
                # ★ 2026-11-18 按原版资源树补事件图标：
                #   敌人 = 属性水晶（黑图=黑水晶，红图=红水晶…）
                #   宝箱 = 按稀有度 bronze/silver/gold/rainbow
                #   阻挡 = 洞
                if cat == ENEMY:
                    # ★ 2026-11-27：敌人 3D 单位的 spine = spi_scn_map_sd_{resource_id}，
                    #   必须给真实的 SD 资源名（见文件顶部 ATTR_SD 注释）。
                    _res = ATTR_SD.get(_attr, ENEMY_SD_DEFAULT)
                elif cat == REWARD:
                    _res = BOX_BY_RARITY.get(
                        int(extra.get("reward_rarity") or BRONZE), GROUND_ICON)
                elif cat == BLOCK:
                    _res = BLOCK_ICON
                else:
                    _res = GROUND_ICON
                events.append({
                    "category": cat,
                    "event_id": eid_pos,
                    "position": {"x": x, "y": y},
                    "resource_id": _res,
                    "item_type": extra.get("item_type", 0),
                    "damage_type": extra.get("damage_type", 0),
                    "enemy_type": extra.get("enemy_type", 0),
                    "display_type": 0,
                    "heal_type": extra.get("heal_type", 0),
                    "block_type": 0,
                    "reward_rarity": extra.get("reward_rarity", 0),
                    "force_level": _level_of(e) + 10 * (floor - 1),
                    "is_occured": eid_pos in cleared,
                    "value": extra.get("value", 0),
                    "rate": 100,
                    "exploration_stage_id": exploration_id,
                    "item_id": extra.get("item_id", ""),
                    "action_point": 1,
                    "occur_conditions": [],
                    "enemy_count": extra.get("enemy_count", 0),
                })
        return {
            "width": MAP_W,
            "height": MAP_H,
            "current_floor": floor,
            # ★ 2026-11-18 原注释：`img_ui_piece_map_ban-blank_01` 是 128x128
            #   白色空白板，加载成功会把整张地图刷白。那说的是 block 板，
            #   不是地图背景 —— 真正的背景资源是 bg_map-*（见 BG_MAP）。
            # ★ 2026-11-27 修复：按关卡属性下发真实背景 bg_map-{color}_01，
            #   原来空串导致背景不加载、整张地图是白底。
            "resource_id": BG_MAP.get(_attr, BG_MAP_DEFAULT),
            # ★★★ 2026-11-17 17:33 定位（cn78 诊断跳板 cbz #28）：
            #   MMDataBuilder.SetResponse 里
            #       0x01c7dd40  bl #0x15c340c   ; MasterInfo.GetBGMInfo(bgmId)
            #       0x01c7dd50  mov x24, x0
            #       0x01c7de24  cbz x24, NRE    ; 查不到就 NRE
            #   bgmId 取自 res.map.bgm_id。原来下发空串 ""，
            #   master 的 bgm 表里没有 "" → GetBGMInfo 返回 null → NRE。
            #   改成 bgm 表里真实存在的「圣战」（探索地图 BGM）。
            "bgm_id": "bgm_map-bat_01",
            "block_resource_id": "",
            "particle_resource_id": "",
        }, events

    def _team_dto(team, name):
        # ★ 2026-11-27：5×6 网格下，存档里的旧坐标（7×7 时代走过 x=5/x=6）
        #   必须夹进网格再下发，否则客户端 GetUITile/GetTile 抛
        #   IndexOutOfRangeException（见文件顶部 MAP_W 注释）。
        try:
            _tx = int(team.get("x") or 0)
            _ty = int(team.get("y") or 0)
        except (TypeError, ValueError):
            _tx, _ty = 0, 0
        _tx = max(0, min(MAP_W - 1, _tx))
        _ty = max(0, min(MAP_H - 1, _ty))
        return {
            "name": name,
            "position": {"x": _tx, "y": _ty},
            "current_action_point": int(team.get("ap") or 0),
            # ★ 2026-11-17：卡 DTO 统一走 _exploration_card_dto（见文件顶部
            #   「探索队伍配置区」），旧的内联 dict 缺 skills/skill_release_count/
            #   inherences 三个字段，是 CreateGroupData NRE 的根因。
            "cards": [
                _exploration_card_dto(c, 1 if i == 0 else 2)
                for i, c in enumerate(team.get("cards") or [])
            ],
        }

    # ------------------------------------------------------------ 事件

    def _apply_event(sess, ev, team_name):
        cat = ev.get("category")
        team = (sess.get("teams") or {}).get(team_name) or {}
        cards = team.get("cards") or []
        if cat == TRAP:
            dmg = int(ev.get("value") or 800)
            for c in cards:
                c["hp"] = max(0, int(c.get("hp") or 0) - dmg)
        elif cat == HEAL:
            heal = int(ev.get("value") or 2000)
            for c in cards:
                c["hp"] = min(int(c.get("max_hp") or 0),
                              int(c.get("hp") or 0) + heal)
        elif cat == ITEM:
            iid = ev.get("item_id") or ""
            if iid:
                for d in sess.setdefault("drop_items", []):
                    if d.get("item_id") == iid:
                        d["quantity"] = int(d.get("quantity") or 0) + 1
                        break
                else:
                    sess["drop_items"].append({"item_id": iid, "quantity": 1})
        elif cat == REWARD:
            rw = {"reward_rarity": int(ev.get("reward_rarity") or 0),
                  "quantity": 1}
            sess.setdefault("floor_rewards", []).append(rw)
            sess.setdefault("total_rewards", []).append(rw)
        return cat

    def _all_dead(sess):
        teams = sess.get("teams") or {}
        if not teams:
            return False
        any_card = False
        for t in teams.values():
            for c in (t.get("cards") or []):
                any_card = True
                if int(c.get("hp") or 0) > 0:
                    return False
        return any_card

    def _floor_done(sess, events):
        """该层除了 BLOCK 之外的格子都清了？"""
        cleared = set((sess.get("floor_cleared") or {})
                      .get(str(sess.get("floor") or 1)) or [])
        for ev in events:
            if ev.get("category") == BLOCK:
                continue
            if ev.get("event_id") not in cleared:
                return False
        return True

    def _advance_floor(sess):
        """清完一层 -> 下一层。返回是否真的进层了。"""
        cur = int(sess.get("floor") or 1)
        total = int(sess.get("map_count") or 1)
        if cur >= total:
            return False
        sess["floor"] = cur + 1
        return True

    # ------------------------------------------------------------ userExploration

    def _ue(state):
        ue = state.get("userExploration")
        if not isinstance(ue, dict):
            ue = {"explorations": []}
            state["userExploration"] = ue
        if not isinstance(ue.get("explorations"), list):
            ue["explorations"] = []
        return ue

    def _ue_row(ue, exploration_id):
        now = _now_ms()
        for r in ue["explorations"]:
            if isinstance(r, dict) and r.get("exploration_id") == exploration_id:
                return r
        r = {
            "exploration_id": exploration_id,
            "time": {"create": now, "update": now, "complete": 0},
            "count": 0,
            "max_floor": 0,
            "first_time_missions": [],
        }
        ue["explorations"].append(r)
        return r

    def user_exploration(state, data):
        ue = _ue(state)
        # ★ 只返回真正有进度的行（打过 count>0 或已完成 complete>0）。
        #   原来给全部 387 个 exploration 都建 complete=0 的空行，客户端
        #   会认为「有进行中的探索」，登录时自动调 explorationGet 去恢复；
        #   而那时 MasterInfo 还没加载完 -> MMDataBuilder.SetResponse
        #   抛 NullReferenceException，卡在 NOW LOADING 进不去主页。
        rows = [r for r in ue["explorations"]
                if isinstance(r, dict)
                and (int((r.get("time") or {}).get("complete") or 0) > 0
                     or int(r.get("count") or 0) > 0)]
        # ★★★ 2026-11-17：**不要**把 _explorationSession 当成「进行中探索」
        #   追加进来。原写法：
        #       sid = str(_session(state).get("exploration_id") or "")
        #       if sid and not any(...):
        #           rows.append(_ue_row(ue, sid))
        #   后果（实测 13:08:10 -> 13:09:01 -> 13:09:16）：
        #     登录时 userExploration 报告有进行中的探索 -> 客户端自动调
        #     explorationGet 恢复 -> 此时 master 全量数据还没解析完，
        #     MMDataBuilder.SetResponse 里 MasterInfo.GetMaster() 为 null
        #     -> NullReferenceException -> 卡在 NOW LOADING 进不去主页。
        #   去掉后：登录不自动恢复；用户手动点「晓之圣域」时 master 已就绪，
        #   explorationGet 正常建/复用会话。会话本身留在 state 里不丢进度。
        # ★★★ 2026-11-17 17:21 定位（cn78 诊断跳板）：
        #   客户端 MMDataBuilder.SetResponse 的第 29 个空值检查
        #   （0x1C7DE24 cbz x24）命中的，是
        #       GetUser().GetExplorationProgress(explorationId) 的返回值。
        #   服务端下发的 exploration_id = map_red_ene0000_01，但玩家的
        #   userExploration 里没有这一行（上面过滤后 0 行），于是该方法返回
        #   null -> NRE。必须给 explorationGet 会下发的 id 保留一行进度。
        for _eid in ("map_red_ene0000_01",):
            _row = _ue_row(ue, _eid)
            # ★ 客户端很可能按 max_floor/count 判断「这条进度是否有效」，
            #   complete=0 且 max_floor=0 的空行会被忽略 -> GetExplorationProgress
            #   仍返回 null。这里给最起码的有效值。
            if int(_row.get("count") or 0) <= 0:
                _row["count"] = 1
            if int(_row.get("max_floor") or 0) <= 0:
                _row["max_floor"] = 1
            if _row not in rows:
                rows.append(_row)
        return {"explorations": rows}

    # ------------------------------------------------------------ explorationGet

    def exploration_get(state, data):
        # ★ 2026-11-17 诊断：确认客户端调 explorationGet 时带不带 exploration_id。
        #   带 -> 客户端从本地记录恢复具体关卡；不带 -> 例行查询/登录预加载。
        print("[exploration] explorationGet data=%r" % (data,), flush=True)
        eid = str((data or {}).get("exploration_id") or "")
        if not eid:
            # ★ 2026-11-18 用户拍板：原来硬编码回落到 map_red_ene0000_01，
            #   但 explorationStart 用的是客户端发来的真实 id（日志实测
            #   token=exp-map_blk_ene0000_00_m1-15）。两者不一致时
            #   _ensure_session 判定「换关卡」→ _new_session 重建，
            #   位置 / AP / HP / drop_items 全部归零，「随进随出」失效。
            #   改成优先沿用当前会话的 eid，会话为空才用旧回落值。
            eid = str((_session(state) or {}).get("exploration_id") or "") \
                or "map_red_ene0000_01"
        e = _exploration_by_id(eid)
        sess = _ensure_session(state, eid)
        if not e:
            return {"exploration_id": eid, "current_team": "TEAM1",
                    "return_stamina": 0, "turn_count": 0, "win_count": 0,
                    "total_rewards": [], "current_rewards": [],
                    "drop_items": [], "map": {}, "group": {},
                    "events": [], "times": 0}
        floor = int(sess.get("floor") or 1)
        cleared = set(((sess.get("floor_cleared") or {}).get(str(floor)) or []))
        mp, events = _build_map(eid, e, floor, cleared)
        ue = _ue(state)
        row = _ue_row(ue, eid)
        return {
            "exploration_id": eid,
            "current_team": "TEAM1",
            "return_stamina": 0,
            "turn_count": int(sess.get("turn_count") or 0),
            "win_count": int(sess.get("win_count") or 0),
            "total_rewards": list(sess.get("total_rewards") or []),
            "current_rewards": list(sess.get("floor_rewards") or []),
            "drop_items": list(sess.get("drop_items") or []),
            "map": mp,
            "group": {"name": "",
                      "teams": [_team_dto((sess.get("teams") or {}).get(n) or {}, n)
                                for n in TEAMS]},
            "events": events,
            "times": int(row.get("count") or 0),
        }

    # ------------------------------------------------------------ 开局

    def exploration_start(state, data):
        eid = str((data or {}).get("exploration_id") or "")
        group_name = str((data or {}).get("group_name") or "")
        if not eid and _explorations():
            eid = _explorations()[0].get("exploration_id") or ""
        e = _exploration_by_id(eid)
        print("[exploration] explorationStart eid=%r group_name=%r"
              % (eid, group_name), flush=True)
        # ★ 2026-11-18 用户要求「随进随出」：已有同一关的进行中会话时
        #   保留进度（位置/AP/floor_cleared/队伍），不再无条件重置。
        #   换关卡（eid 不同）或没有会话时才新建。
        sess = _session(state)
        if sess.get("exploration_id") == eid and sess.get("teams"):
            pass
        else:
            _new_session(state, eid, e, group_name)
        ue = _ue(state)
        row = _ue_row(ue, eid)
        row["count"] = int(row.get("count") or 0) + 1
        row["time"]["update"] = _now_ms()
        return {"token": "exp-%s-%d" % (eid, row["count"])}

    # ------------------------------------------------------------ 移动

    def exploration_occur_event(state, data):
        """客户端报告三支队伍的新位置；服务端扣 AP、结算格子事件。

        请求体（ExplorationOccurEventPositionsDto）：
            {"positions": {"TEAM1": {"x","y"}, "TEAM2": ..., "TEAM3": ...}}
        顶层直接放 TEAM1/TEAM2/TEAM3 也兼容。
        """
        sess = _ensure_session(state)
        if not sess.get("exploration_id"):
            return {"success": False}
        d = data or {}
        positions = d.get("positions") or d.get("Positions") or d
        if not isinstance(positions, dict):
            positions = {}

        eid = str(sess.get("exploration_id") or "")
        e = _exploration_by_id(eid)
        floor = int(sess.get("floor") or 1)
        fkey = str(floor)
        cleared = set(((sess.get("floor_cleared") or {}).get(fkey) or []))
        _, events = _build_map(eid, e, floor, cleared)
        by_pos = {(ev["position"]["x"], ev["position"]["y"]): ev
                  for ev in events}
        state_pos = {(ev["position"]["x"], ev["position"]["y"]): ev
                     for ev in events}

        for name in TEAMS:
            p = positions.get(name) or positions.get(name.lower()) or {}
            if not isinstance(p, dict):
                continue
            try:
                x, y = int(p.get("x") or 0), int(p.get("y") or 0)
            except (TypeError, ValueError):
                continue
            # ★ 2026-11-27：5×6 收口。客户端若还按 7×7 的旧网格发坐标
            #   （x=5/6），不夹会写回存档并在下一次 explorationGet 里
            #   让客户端越界崩（见文件顶部 MAP_W 注释）。
            x = max(0, min(MAP_W - 1, x))
            y = max(0, min(MAP_H - 1, y))
            team = (sess.get("teams") or {}).get(name) or {}
            if not team:
                continue
            ox, oy = int(team.get("x") or 0), int(team.get("y") or 0)
            dist = abs(x - ox) + abs(y - oy)
            if dist <= 0:
                continue
            ap = int(team.get("ap") or 0)
            if ap < dist:
                continue                    # AP 不够：原地不动
            team["ap"] = ap - dist
            team["x"], team["y"] = x, y
            sess["turn_count"] = int(sess.get("turn_count") or 0) + 1

            ev = by_pos.get((x, y)) or state_pos.get((x, y))
            if not ev or ev["event_id"] in cleared:
                continue
            cat = _apply_event(sess, ev, name)
            if cat != ENEMY:                # 敌人等 battleStart
                cleared.add(ev["event_id"])

        (sess.setdefault("floor_cleared", {}))[fkey] = sorted(cleared)
        return {"success": True}

    # ------------------------------------------------------------ 道具

    def _take_item(state, item_id, qty=1):
        """扣道具：先扣探索会话 drop_items，再回落存档 itemList。成功返回 True。

        ★ 2026-11-18 用户批准：探索里「使用道具」列表的数据源，客户端读的
          是本地 MMExecutePlayerData.items，初始值就是 explorationGet 下发的
          drop_items：
            MMUIInformationHealModule.Initialize @0x19330E0
              -> MMExecutePlayerInfo.get_items @0x1CEA258
              -> MMPlayerData.dropItems @0x18
              -> MMDataBuilder.CreatePlayerData @0x1C7E104  ← res.drop_items
          原来只查存档 itemList，探索中捡到的 crystal-black-s 只存在于
          会话 drop_items，永远扣不到，exploration_use_item 只能返回
          success:false，道具点了没反应。
        """
        for row in (_session(state).get("drop_items") or []):
            if isinstance(row, dict) and row.get("item_id") == item_id:
                have = int(row.get("quantity") or 0)
                if have >= qty:
                    row["quantity"] = have - qty
                    return True
        lst = ((state.get("itemList") or {}).get("list")) or []
        for row in lst:
            if isinstance(row, dict) and row.get("item_id") == item_id:
                have = int(row.get("quantity") or 0)
                if have < qty:
                    return False
                row["quantity"] = have - qty
                return True
        return False

    def _item_category(item_id):
        """查 master item 表的 effect.category。查不到返回 -1。"""
        for row in ((_cfg().get("item") or {}).get("data") or []):
            if isinstance(row, dict) and row.get("item_id") == item_id:
                eff = row.get("effect") or {}
                try:
                    return int(eff.get("category") or 0)
                except (TypeError, ValueError):
                    return -1
        return -1

    def exploration_use_item(state, data):
        sess = _ensure_session(state)
        items = (data or {}).get("items") or []
        if not isinstance(items, list):
            items = []
        used = False
        for it in items:
            if not isinstance(it, dict):
                continue
            iid = str(it.get("item_id") or "")
            team_name = str(it.get("team_name") or "TEAM1")
            try:
                qty = max(1, int(it.get("quantity") or 1))
            except (TypeError, ValueError):
                qty = 1
            team = (sess.get("teams") or {}).get(team_name) or {}
            if not team:
                continue
            if not _take_item(state, iid, qty):
                continue
            # ★ 2026-11-18 用户拍板：按 master 的真实 ItemCategory 结算。
            #   13 EXPLORATION_HEAL      治愈霜 —— 全队回血
            #   14 EXPLORATION_HEAL_AP   能量水果 —— 回 AP
            #   15 EXPLORATION_REVIVE    救急箱 / 逆转补给 —— 复活阵亡成员
            #   旧逻辑按 `crystal-` 前缀判回血，但结晶 category 是 1，
            #   客户端根本不让它在回复界面选目标，永远不会走到这里。
            cat = _item_category(iid)
            if cat == 14:
                # ★ 2026-11-27：AP 上限 100（客户端硬编码），回复后也要夹住，
                #   否则元气度条会超过 100% 显示异常。
                team["ap"] = min(MAX_ACTION_POINT,
                                 int(team.get("ap") or 0) + 3 * qty)
            elif cat == 13:
                for c in (team.get("cards") or []):
                    c["hp"] = min(int(c.get("max_hp") or 0),
                                  int(c.get("hp") or 0) + 3000 * qty)
            elif cat == 15:
                for c in (team.get("cards") or []):
                    if int(c.get("hp") or 0) <= 0:
                        c["hp"] = int(c.get("max_hp") or 0)
            elif iid == AP_ITEM:
                team["ap"] = min(MAX_ACTION_POINT,
                                 int(team.get("ap") or 0) + 3 * qty)
            used = True
        return {"success": used}

    # ------------------------------------------------------------ 战斗

    def exploration_battle_start(state, data):
        import battle_quest as bq
        cfg = _cfg()
        d = data or {}
        eid = str(d.get("exploration_id") or "")
        sess = _ensure_session(state, eid)
        # ★ 2026-11-17 用户拍板：客户端 explorationBattleStart 请求不带 exploration_id，
        #   这里必须回落到会话里的 id。否则返回的 exploration_id=""
        #   会被 QuestStartInfo.SetByResponse 拿去查 MasterInfo.GetExplorationInfo()，
        #   查表返回 null（0x171A204 cbz x0）→ NullReferenceException → 黑屏。
        if not eid:
            eid = str(sess.get("exploration_id") or "")
        # ★ 2026-11-17 用户拍板：客户端 explorationBattleEnd 请求只有
        #   exploration_battle_token，没有 event_id（dump.cs:473957
        #   ExplorationBattleEndRequest 的字段：sequence / _exploration_battle_token
        #   / _waves / _current_cards / _player_command_count / _dead_count /
        #   _attack_score）。battleStart 是唯一携带 event_id 的地方，
        #   必须存进会话供结算时取用，否则 floor_cleared 永远为空，
        #   同一格子的敌人会无限重复出现。
        sess["battle_event_id"] = str(d.get("event_id") or "")
        try:
            team_index = int(d.get("team_index") or 0)
        except (TypeError, ValueError):
            team_index = 0
        team_name = TEAMS[max(0, min(team_index, len(TEAMS) - 1))]
        # ★ 2026-11-27 用户报「受伤后元气度会减少」：battleEnd 之前固定回
        #   TEAM1 的 AP，玩家用 TEAM2 打完结算时，客户端
        #   MMManager._MergeBattleEndData -> SetActionPoint(当前选中队,
        #   dto.current_action_point) 会把 TEAM1 的 AP 盖到 TEAM2 上 ——
        #   TEAM1 走得少就显示「元气度减少」。这里记住参战队，结算用它的 AP。
        sess["battle_team_name"] = team_name
        team = (sess.get("teams") or {}).get(team_name) or {}
        level = int(sess.get("level") or 30) + 10 * (int(sess.get("floor") or 1) - 1)

        # ★ 2026-11-18 用户要求「把晓之圣域的 boss 和小怪调用战斗系统做好」：
        #   原来整场战斗固定借 main1_01 的 waves —— 那是新版主线入口占位关
        #   （sub_title 为空），battle_quest._is_boss_stage 恒 False，
        #   地图上 enemy_type=2 的精英格打起来和普通小怪没有任何区别。
        #   现在按事件的 enemy_type 自己构造 waves：
        #     enemy_type=1  普通小怪 → 非 boss 模型（ene/tur/rat/bir）
        #     enemy_type=2  精英/BOSS → bos* 大模型 + HP×3 + is_boss=True
        #                                （客户端据此走 BOSS 战界面）
        #   等级用探索会话等级（主线模板的 appropriate_level 全是 1/5，
        #   不能拿来当敌人等级）。
        floor = int(sess.get("floor") or 1)
        e = _exploration_by_id(eid)
        fkey = str(floor)
        cleared = set(((sess.get("floor_cleared") or {}).get(fkey) or []))
        _, events = _build_map(eid, e, floor, cleared)
        by_id = {ev.get("event_id"): ev for ev in events}
        ev = by_id.get(sess.get("battle_event_id") or "") or {}
        # ★ 2026-11-27：客户端枚举实际是 BOSS=0 / LUCKEY=1 / NORMAL=2，但把
        #   enemy_type 设成 0 后客户端走 BOSS 战分支、点战斗不发请求直接退回
        #   （实测）。BOSS 战流程还需单独排查，这里保持原约定 2=BOSS 以保可玩。
        etype = int(ev.get("enemy_type") or 1)
        ecount = max(1, int(ev.get("enemy_count") or 1))
        is_boss = (etype == 2)
        elevel = level + (5 if is_boss else 0)
        tmpl = bq.pick_exploration_stage(
            cfg, is_boss, attribute=(e.get("attribute")))
        enemies = [
            # force_big_boss：探索的 boss 也走 BOSS 战界面（顶部多段血条 +
            # Boss 视角），原先只有特训场 col_* 开启。
            bq.build_enemy(tmpl, i, elevel, is_boss,
                           seq=i, use_boss_model=is_boss,
                           force_big_boss=is_boss)
            for i in range(ecount)
        ]
        waves = [{
            "enemies": enemies,
            "bgm": "",
            "character_position_list": bq._character_positions(),
        }]
        enemy_skills = [s for w in waves
                        for en in w["enemies"] for s in en["skills"]]

        # 玩家队伍 / 场景 / AI 仍从主线模板取（探索没有自己的这部分数据）
        qs = bq.build_quest_start(cfg, "main1_01")
        if not qs:
            return {}
        try:
            stage_model = bq._stage_model_dto(
                {"stage_model_id": EXPLORATION_MODEL})
        except Exception:
            stage_model = qs.get("stage_model") or {}

        # ★ 2026-11-18 用户报「角色在场上的模型有残影」：
        #   deck_cards 原来取 main1_01 的 pick_deck —— 服务端按 crc32 自己挑的
        #   5 张卡，和 current_cards（玩家真正的 4 张）**交集 0 个**。客户端
        #   把两套模型都加载：9 个角色叠在 4 个站位上，看起来就是残影/重影。
        #   改成用玩家编成（userDeck.deck[DECKn].cards）构造 deck_cards，
        #   和 current_cards 完全一致。
        # ★ 2026-11-22 用户规则：探索战斗的队伍来自塔编队（userGroup.GROUPx），
        #   组在开局时选定并快照进会话（sess["group_name"]）。
        _gname = str(sess.get("group_name") or "GROUP1")
        _g = ((state.get("userGroup") or {}).get(_gname)) or {}
        _t = _g.get(team_name) or {}
        _slots = []
        for _fk in ("front", "back"):
            _slots.extend((_t.get(_fk) or {}).get("cards") or [])
        _uc = state.get("userCard") or {}
        _uc_cards = _uc.get("cards") if isinstance(_uc, dict) else None
        try:
            _deck = bq.deck_cards_from_user_deck(cfg, _slots, _uc_cards)
        except Exception:
            _deck = None

        cur = [{"user_card_id": c.get("user_card_id") or "",
                "hp": int(c.get("hp") or 0),
                "skill_recasts": {"skill1": 0, "skill2": 0, "skill3": 0},
                "skill_use_counts": {"skill1": 0, "skill2": 0, "skill3": 0}}
               for c in (team.get("cards") or [])]
        return {
            "event_id": str(d.get("event_id") or ""),
            "exploration_id": eid,
            "exploration_stage_id": eid,
            "team_index": team_index,
            # ★ 2026-11-17：不能用 `ap or 10` —— Python 里 0 or 10 == 10，
            #   AP 耗尽时会返回 10，客户端以为还有元气度继续移动。
            # ★ 2026-11-27：兜底值改成 MAX_ACTION_POINT(100)，与客户端上限一致。
            "action_point": (int(team["ap"]) if team.get("ap") is not None
                             else MAX_ACTION_POINT),
            "quest_type": 0,
            "supporter": None,
            # ★ 2026-11-18：用玩家编成构造的 deck_cards（与 current_cards 一致），
            #   拿不到才回落主线模板的 pick_deck。
            "deck_cards": _deck or qs.get("deck_cards") or [],
            "operator_id": "",
            # ★ 2026-11-18：用按 enemy_type 构造的 waves（boss/小怪分流），
            #   不再沿用 main1_01 的 waves。
            "waves": waves,
            "enemy_skills": enemy_skills,
            "stage_model": stage_model,
            "default_ai": qs.get("default_ai") or {},
            "current_cards": cur,
            "total_command_count": 0,
            "exploration_battle_token": "expb-%s-%d-%d"
                                        % (eid, level, int(sess.get("floor") or 1)),
            "group_skills": [],
        }

    def _end_payload(state, data, status):
        sess = _ensure_session(state)
        eid = str(sess.get("exploration_id") or "")
        level = int(sess.get("level") or 30)
        floor = int(sess.get("floor") or 1)
        ue = _ue(state)
        row = _ue_row(ue, eid)
        won = status in (WIN, CLEAR, COMPLETE)

        # 首通：第一次到这一层
        first_time = False
        if won:
            prev_max = int(row.get("max_floor") or 0)
            if floor > prev_max:
                row["max_floor"] = floor
                first_time = True
            row["time"]["update"] = _now_ms()

        # 敌人奖励
        enemy_rewards = ([{"reward_rarity": BRONZE, "quantity": 1},
                          {"reward_rarity": SILVER, "quantity": 1}]
                         if won else [])
        # 本层结算：按 floor 折
        result_rewards = []
        if won:
            result_rewards.append({
                "floor": floor,
                "reward_rarity": GOLD,
                "rewards": _reward(luna=level * 10,
                                   items=[(CRYSTAL_ITEM, 1)], exp=level * 10),
            })

        # 玩家经验
        uexp = ((state.get("userBase") or {}).get("exp") or {})
        before = int(uexp.get("current") or 0)
        gain = level * 10 if won else 0
        after = before + gain
        if isinstance(uexp, dict) and "current" in uexp:
            uexp["current"] = after

        # 亲密度 / AP 结算：用**参战**队伍（battleStart 时记录的
        # battle_team_name，缺省回落 TEAM1）。★ 2026-11-27 修「受伤后元气度
        # 减少」—— 原来固定 TEAM1，TEAM2 参战时把 TEAM1 的 AP 写回 TEAM2。
        chars = []
        _btn = str(sess.get("battle_team_name") or "TEAM1")
        team = ((sess.get("teams") or {}).get(_btn) or {})
        uc_map = {c.get("user_card_id"): c for c in
                  ((state.get("userCard") or {}).get("cards") or [])
                  if isinstance(c, dict)}
        master = {c.get("card_id"): c for c in
                  ((_cfg().get("card") or {}).get("data") or [])}
        seen = set()
        for c in (team.get("cards") or []):
            uc = uc_map.get(c.get("user_card_id")) or {}
            cid = uc.get("card_id") or ""
            char_id = ((master.get(cid) or {}).get("character_id") or "")
            if not char_id or char_id in seen:
                continue
            seen.add(char_id)
            chars.append({
                "character_id": char_id,
                "user_card_id": c.get("user_card_id") or "",
                "card_id": cid,
                "intimacy": {"before": 0, "after": 0,
                             "before_level": 1, "after_level": 1},
            })

        # 记录胜场 + 清事件
        # ★ 2026-11-17 用户拍板：客户端 explorationBattleEnd 请求不带 event_id，
        #   回落到 battleStart 时存进会话的 battle_event_id。
        event_id = str((data or {}).get("event_id")
                       or sess.get("battle_event_id") or "")
        if won:
            sess["win_count"] = int(sess.get("win_count") or 0) + 1
            # ★ fkey / fc 必须在 if event_id 之前定义 —— 全灭那条路径没有
            #   event_id，但下面仍要拿这一层的进度来判定「是否清完」。
            fkey = str(floor)
            fc = sess.setdefault("floor_cleared", {})
            lst = set(fc.get(fkey) or [])
            if event_id:
                lst.add(event_id)
                fc[fkey] = sorted(lst)

            # 该层清完 -> 进下一层
            e = _exploration_by_id(eid)
            _, events = _build_map(eid, e, floor, set(fc.get(fkey) or []))
            if _floor_done(sess, events):
                if _advance_floor(sess):
                    sess["floor_rewards"] = []          # 新一层
                else:
                    status = COMPLETE
                    row["time"]["complete"] = _now_ms()

        # 全灭覆盖
        if _all_dead(sess):
            status = ANNIHILATION

        # ★ 2026-11-17：一场战斗结算完就清掉，防止重复结算 / 下一场串用。
        sess.pop("battle_event_id", None)
        sess.pop("battle_team_name", None)

        # ★ 2026-11-27 用户要求「重新开始位置重置」：全通(COMPLETE)或全灭
        #   (ANNIHILATION) 本局就结束了，清掉会话。客户端在结算界面点
        #   「再次出击」会重新发 explorationStart，走 _new_session 回到
        #   (0,0) + 满 AP。中途退出（不结算）仍保留会话（随进随出）。
        _end_session = status in (COMPLETE, ANNIHILATION)
        if _end_session:
            state.pop("_explorationSession", None)

        return {
            "status": status,
            "event_id": event_id,
            # ★ 2026-11-17：同上，`0 or 10` 会把耗尽的 AP 回写成 10。
            # ★ 2026-11-27：兜底值改成 MAX_ACTION_POINT(100)。
            "current_action_point": (int(team["ap"])
                                     if (team or {}).get("ap") is not None
                                     else MAX_ACTION_POINT),
            "turn_count": int(sess.get("turn_count") or 0),
            "win_count": int(sess.get("win_count") or 0),
            "enemy_rewards": enemy_rewards,
            "first_time_rewards": (_reward(luna=500, items=[(CRYSTAL_ITEM, 3)],
                                           exp=300) if first_time else _reward()),
            "result_rewards": result_rewards,
            "luna_rewards": _reward(luna=level * 5) if won else _reward(),
            "user": {"exp": {"before": before, "after": after}},
            "character": chars,
            "intimacy_rewards": _reward(),
            "supporter": None,
            "supporter_status": 4,
            "quest_missions": [],
            "next": {"is_hard": False},
            "times": int(row.get("count") or 0),
            "score_event_result": None,
            "score_reward_list_all": [],
            "score": gain,
            "bonus_score": 0,
            "before_data": {"score": 0},
            "new_dresses": [],
            "new_characters": [],
            "operator_info": [],
            "picnics": [],
        }

    def exploration_battle_end(state, data):
        return _end_payload(state, data, WIN)

    def exploration_retire(state, data):
        """撤退：已拿到的 total_rewards 按层折成 result_rewards。"""
        sess = _ensure_session(state)
        p = _end_payload(state, data, RETIRE)
        floor = int(sess.get("floor") or 1)
        got = list(sess.get("total_rewards") or [])
        if got:
            p["result_rewards"] = [{
                "floor": floor,
                "reward_rarity": BRONZE,
                "rewards": _reward(luna=sum(int(r.get("quantity") or 0)
                                            for r in got) * 10),
            }]
        # ★ 2026-11-18 用户拍板：explorationRetire 只返回
        #   ExplorationRetireResponseDto 的 14 个字段。_end_payload 是给
        #   battleEnd 用的，多出的 event_id / current_action_point /
        #   enemy_rewards / first_time_rewards / next / score* / before_data
        #   会让客户端手写 JSON 解析器失败 ->
        #   <RetireConnect>b__1 不执行 -> displayClass.result=null ->
        #   PlayEnd(null) -> _SetInitialParameter 抛 NullReferenceException
        #   （实测堆栈：MMUIFloorResultParameterContent._SetInitialParameter）。
        _KEEP = ("status", "result_rewards", "luna_rewards", "user",
                 "character", "intimacy_rewards", "supporter",
                 "supporter_status", "quest_missions", "operator_info",
                 "times", "picnics", "turn_count", "win_count")
        out = {k: p[k] for k in _KEEP if k in p}
        # ★★ 2026-11-18 临时对照实验（用户拍板，仅一次上机）：
        #   验证 status=4(RETIRE) 是否就是 <RetireConnect>b__1 不执行的原因。
        #   用文件开关控制：存在 D:\ag2severs\_retire_status_zero.txt 时
        #   强制 status=0(WIN) 下发。删掉文件即恢复 status=4，无需改代码。
        try:
            if os.path.exists(os.path.join(
                    os.path.dirname(os.path.abspath(__file__)),
                    "_retire_status_zero.txt")):
                out["status"] = 0
                print("[exploration] ★实验：retire status 强制 0", flush=True)
        except Exception:
            pass
        # ★ 2026-11-27 用户要求「重新开始位置重置」：撤退 = 本局结束，清会话。
        #   下次「再次出击」走 _new_session：队伍 (0,0)、AP=MAX_ACTION_POINT。
        #   中途退出游戏（不点撤退）不经过这里，会话保留（11-18 随进随出）。
        state.pop("_explorationSession", None)
        print("[exploration] retire -> session cleared", flush=True)
        return out

    # ------------------------------------------------------------ 信息页

    def exploration_information_get(state, data):
        d = data or {}
        eid = str(d.get("exploration_id") or "")
        sess = _session(state)
        ue = _ue(state)
        max_floor = max([int(r.get("max_floor") or 0)
                         for r in ue["explorations"]] or [0])

        rows = []
        for e in _explorations():
            if eid and e.get("exploration_id") != eid:
                continue
            lvl = _level_of(e)
            rows.append({"detail": {
                "boss": {
                    "attribute": 0,
                    "name": "守护者 Lv%d" % lvl,
                    "resource_icon": "bos01_01-red",
                    "weak_attribute": 2,
                    "skill_icon_resource_id_list": [],
                    "valid_inherence_list": [],
                    "use_state_abnormal_list": [],
                    "weak_weapon_types": [],
                },
                "boss_skill_list": [],
            }})

        def team_power(name):
            cards = (((sess.get("teams") or {}).get(name) or {})
                     .get("cards") or [])
            return len(cards) * 100

        # 任务：到达第 N 层（构造，无 quest_mission 数据源）
        missions = []
        map_count = max([int(e.get("map_count") or 1) for e in _explorations()]
                        or [1])
        for i in range(1, map_count + 1):
            missions.append({
                "mission_id": "sv_floor_%d" % i,
                "cleared": max_floor >= i,
                "name": "到达第 %d 层" % i,
                "rewards": _reward(luna=100 * i) if max_floor >= i else _reward(),
                "value": i,
                "progress": min(max_floor, i),
                "bonus_score": 0,
            })

        # 排行：单机只有自己
        uname = (((state.get("userBase") or {}).get("name")) or "玩家")
        latest = [{
            "user_id": ((state.get("userBase") or {}).get("user_id") or ""),
            "update": _now_ms(),
            "group": {"TEAM1": {"deck": [], "power": team_power("TEAM1")},
                      "TEAM2": {"deck": [], "power": team_power("TEAM2")},
                      "TEAM3": {"deck": [], "power": team_power("TEAM3")}},
            "name": uname,
            "rank": 1,
            "max_floor": max_floor,
        }] if max_floor > 0 else []

        return {
            "max_floor": max_floor,
            "clear_power": {n: team_power(n) for n in TEAMS},
            "missions": missions,
            "picnic_missions": [],
            "latest_list": latest,
            "maps": rows,
            "crystal_skills": [],
            "skill_card_list": [],
        }

    def story_check_exploration(state, data):
        return {"content": "", "first_time_rewards": _reward()}

    handlers["userExploration"] = user_exploration
    handlers["explorationGet"] = exploration_get
    handlers["explorationStart"] = exploration_start
    handlers["explorationOccurEvent"] = exploration_occur_event
    handlers["explorationUseItem"] = exploration_use_item
    handlers["explorationBattleStart"] = exploration_battle_start
    handlers["explorationBattleEnd"] = exploration_battle_end
    handlers["explorationRetire"] = exploration_retire
    handlers["explorationinformationGetInfo"] = exploration_information_get
    handlers["storyCheckExploration"] = story_check_exploration
