"""实时 PVP —— 真人对手池 + 对战链路（阶段 1）。

目标
----
让「第 1 特训场（arena）」和「衣装大奖赛（PVP GP）」打得起来，而且对手是
**真人当前的编成**，不是预烘焙的假数据。

数据从哪来
----------
`spiritdeckSet`（main.py:_h_spiritdeck_set）已经把「代表战编成」存进各自的
`user_states/<save_key>.json` 的 `userSpiritDeck`：

    {"current": "DECK1", "spirit_deck": [
        {"deck_name": "DECK1", "characters": [
            {"cards": [{"user_card_id": ..., "card_id": ..., "formation": 1}]}]}]}

所以对手池 = 所有有编成的账号，**每次请求实时读**（按文件 mtime 缓存）。
玩家改完编成，下一个人的对手列表里立刻就是新阵容。

坑（都是实测/反汇编得来的）
--------------------------
* `PvpDeckCardDto` / `BattleDeckCardDto` / `PvpCardDto` / `BattleCardDto` 都实现
  `ISerializationCallbackReceiver` —— **空数组会被客户端反序列化成 null**，
  所以可空的引用字段一律给 `None` 而不是 `[]`。
* `TeamFormationType` 是 JsonUtility 反序列化的枚举，**只认整数**
  （NONE=0 FRONT=1 BACK=2 ASSIST=3），给字符串会解析失败。
* `enemy_ai` 表不存在；`enemy_ai_id` 走 `MasterInfo.GetSkillAiInfo()` →
  `skill_ai` 表，那张表**只有一行 `default_attack`**。
* **没有编成的存档也必须进缓存**（缓存一个 None）。不缓存的话每次请求都会
  把这几份 5 MB 存档重读一遍 —— 实测 12 个玩家里只要有 3、4 个没编成，
  arenaGetRivals 就从 8 ms 涨到 773 ms。
"""

import copy
import json
import os
import threading
import time
import uuid

import battle_voice

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(HERE, "user_states")
PERMANENT_END = 4102444800000        # 2100-01-01，客户端把它当「永久」

_lock = threading.Lock()
_DECK_CACHE = {}        # save_key -> {"mtime": t, "data": dict|None}
_SESSIONS = {}          # token -> {"rival_id", "gp_id", "at"}
_SESSION_TTL = 6 * 3600


# ------------------------------------------------------------------ 工具

def _cfg(master_config):
    """install() 传进来的是 _master_config 函数（带 mtime 缓存），不是 dict。"""
    return master_config() if callable(master_config) else master_config


def _rows(cfg, table):
    """取一张 master 表的 data 数组。"""
    t = cfg.get(table)
    if isinstance(t, dict):
        return t.get("data") or []
    return t or []


def _grade_at(cfg, point):
    """按 `grade` 表的 point 阈值反查段位行。

    grade 表 25 行，point 依次 0 / 3 / 13 / 28 / 48 / 73 ... 6058。
    客户端结算页的「距晋升：还需 N 胜」= 下一段 point - 本段 point，
    所以 **grade_id 和 point 必须是同一个时刻的同一条记录配出来的**，
    否则会算出负数（第一版写死 grade_1 配 30 分 → 3 - 30 = -27）。
    """
    rows = _rows(cfg, "grade")
    if not rows:
        return {"grade_id": "grade_1", "name": "RANK1", "point": 0}
    rows = sorted(rows, key=lambda r: int(r.get("point") or 0))
    cur = rows[0]
    for r in rows:
        if point >= int(r.get("point") or 0):
            cur = r
        else:
            break
    return cur


def _card_index(cfg):
    """card_id -> card 主数据行。"""
    return {r.get("card_id"): r for r in _rows(cfg, "card") if r.get("card_id")}


def _vec(d):
    d = d if isinstance(d, dict) else {}
    return {"x": float(d.get("x") or 0), "y": float(d.get("y") or 0),
            "z": float(d.get("z") or 0)}


def _stage_dto(r):
    return {
        "stage_model_id": r.get("stage_model_id") or "",
        "model_type": r.get("model_type") or "",
        "name": r.get("name") or "",
        "resource_id": r.get("resource_id") or "",
        "position": _vec(r.get("position")),
        "angle": _vec(r.get("angle")),
        "animation_position": _vec(r.get("animation_position")),
        "animation_angle": _vec(r.get("animation_angle")),
        "is_fixed_angle": bool(r.get("is_fixed_angle")),
    }


def _stage_by_type(cfg, model_type, fallback):
    """取 model_type 匹配的第一条战场；没有就退到 fallback 的 stage_model_id。"""
    rows = _rows(cfg, "stage_model_master")
    for r in rows:
        if r.get("model_type") == model_type:
            return _stage_dto(r)
    for r in rows:
        if r.get("stage_model_id") == fallback:
            return _stage_dto(r)
    return _stage_dto(rows[0]) if rows else None


def _param(initial):
    """card.initial_parameter -> BattleParameterDto（补满 7 个字段）。"""
    ip = initial if isinstance(initial, dict) else {}
    return {
        "health": int(ip.get("health") or 0),
        "attack": int(ip.get("attack") or 0),
        "defense": int(ip.get("defense") or 0),
        "speed": int(ip.get("speed") or 0),
        "critical_rate": 0,
        "agility": 0,
        "accuracy": 0,
    }


def _default_ai():
    """skill_ai 表只有 default_attack 一行。"""
    return {
        "enemy_ai_id": "default_attack",
        "hate_rate": {
            "weakening_character_hate": 0,
            "danger_health_character_hate": 0,
            "advantage_attribute_character_hate": 0,
            "half_health_character_hate": 0,
            "disadvantage_attribute_chracter_hate": 0,   # ★ 客户端字段名就是这个拼写
            "attack_card_hate": 0,
            "defense_card_hate": 0,
            "health_card_hate": 0,
            "support_card_hate": 0,
            "skill_select_rate": 0,
            "state_abnormal": None,
        },
    }


# ------------------------------------------------------------------ 对手池

def _deck_of(save_key, gp=False):
    """从一份存档里提取「代表战编成 + 卡状态」。按 mtime 缓存。

    `gp=True` 读 `userSpiritDeck.defense_gp`（大奖赛独立编组），
    否则读 `current`（PVP）。两者是各自独立的 3v3 编组。

    返回 {"user_id","name","rank","honor_id","cards":[...],"power"} 或 None。
    """
    path = os.path.join(STATE_DIR, save_key + ".json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None

    ck = (save_key, bool(gp))
    with _lock:
        hit = _DECK_CACHE.get(ck)
        if hit is not None and hit["mtime"] == mtime:
            return hit["data"]

    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None

    data = _extract_deck(state, "defense_gp" if gp else "current")
    # ★★★ 2026-11-01 用户报「大奖赛的对手编队错误，有些卡面不能参加
    #   赛季战和代表战」。
    #
    #   `card.spirit_deck_type`（dump.cs:809574 CardSpiritDeckType）：
    #       NONE=0 不能进精神编队 / BATTLE=1 战斗位 / ASSIST=2 辅助位
    #
    #   实测 user_states 里多个存档的**整队都是 type=0**（SM-G9880 / NX789J /
    #   ASUS_AI2201_D / NT_10.0… / UnityPlayer_1）—— 模板存档，从没被真人改过。
    #   直接当对手发出去，客户端就会画出「不能参赛」的卡面。
    #
    #   只过滤会把对手池清空（实测 12 个玩家全灭），所以全灭时从 userCard
    #   里按角色挑等级最高的 3 张，补一套合法阵容（formation 1/2/3）。
    _tid = _spirit_type_index()
    if isinstance(data, dict) and _tid:
        _cards = data.get("cards") or []
        _ok = [c for c in _cards if _tid.get(c.get("card_id"), 0) != 0]
        if len(_ok) != len(_cards):
            print("[pvp] %r 编队过滤不可参赛卡 %d -> %d"
                  % (data.get("name"), len(_cards), len(_ok)), flush=True)
        # ★ 2026-11-01 实机：只过滤不补全时，部分存档剩下 1 张卡 ——
        #   对手列表里那个位置只有 1 张 + 2 个剪影。补全门槛改成
        #   **角色数不足 3**（PVP 编队必须 3 个角色），而不只是「全空」。
        #   ★★ 2026-11-21 用户要求：**服务端不自动补编队，只有玩家自己能补**。
        #   代编（_legal_deck_from_cards）已去掉：编队不完整的玩家
        #   在 _pool 的 {1,2,3} formation 检查处直接跳过，不进对手池。
        data["cards"] = _ok
    # ★★★ 2026-10-24 截图：竞技场对手列表每个都只显示 **3 张卡 + 1 个空剪影**。
    #
    #   `_extract_deck` 优先读 userSpiritDeck（PVP 编队，最多 3 个角色），
    #   所以池里每个玩家的 `cards` 都只有 3 张 —— 客户端 4v4 的第 4 个槽
    #   只能画成剪影。用户规则：特训场 / 竞技场都是**基础编队 4 卡位**。
    #
    #   这里额外带一份 plain_cards（userDeck 的 main），让 `_pvp_rival_dto`
    #   和 `arena_start` 用它；大奖赛那条路继续用 `cards`（3 角色 × 3 站位）。
    if isinstance(data, dict):
        # ★ 2026-11-01 排行榜要真实分数：把 userBase 的赛季战/代表战战绩
        #   一起带出来（同一份 state 已经读进来了，零额外 IO）。
        _ub2 = state.get("userBase") or {}
        data["gp_score"] = int(_ub2.get("gp_score") or 0)
        data["gp_win"] = int(_ub2.get("gp_win") or 0)
        data["gp_lose"] = int(_ub2.get("gp_lose") or 0)
        data["gp_battles"] = int(_ub2.get("gp_battles") or 0)
        data["season_score"] = int(_ub2.get("season_score") or 0)
        data["season_win"] = int(_ub2.get("season_win") or 0)
        data["season_lose"] = int(_ub2.get("season_lose") or 0)
        data["season_battles"] = int(_ub2.get("season_battles") or 0)
    if isinstance(data, dict):
        _pc = _extract_plain_deck(state)
        # ★★★ 2026-11-02 用户要求「第一特训场所有队伍都是四人队，四人队补齐，
        #   贴纸也补齐」。
        #
        #   ① 四人队：`plain_cards` 是**主线编队**（userDeck DECK1，4 个角色），
        #      而 `spirit_deck_type != 0` 是 **PVP/大奖赛**的参赛限制，不该拿来
        #      过滤主线编队。之前对 plain_cards 也做了这层过滤，模板存档里
        #      type=0 的卡被剔掉后只剩 3 个角色 → 对手确认窗第 4 格是剪影。
        #      这里另存一份 `arena_plain_cards`（不过滤），特训场专用；
        #      `plain_cards` 保持过滤后的版本给 PVP/GP 路径用。
        #
        #   ② 贴纸（子卡）：`_extract_plain_deck` 只带 userDeck 里实际装的
        #      sub，而多数对手存档每张主卡只装了 1 张（[1,1,1,1,1]）。
        #      这里从该玩家的 userCard 里补同角色的其它卡到 3 张（同一角色
        #      不同卡种，和 DECK1 里 main tum_04 + sub tum_05 的结构一致）。
        import copy as _copy
        _apc = _copy.deepcopy(_pc)
        _fill_plain_subs(state, _apc, 3)
        data["arena_plain_cards"] = _apc
        data["plain_cards_raw"] = _pc
        # ★ 2026-11-01：`_pvp_rival_dto` 会把 cards + plain_cards 一起丢进
        #   _group_by_character，所以主线编队这份也必须过滤，否则补位时
        #   又会把 type=0 的卡（xxx_55_xxx_020）带回来。
        if _tid:
            _pc = [c for c in _pc if _tid.get(c.get("card_id"), 0) != 0]
        data["plain_cards"] = _pc
    # ★ data 为 None 也要缓存 —— 见文件头「坑」的最后一条。
    with _lock:
        _DECK_CACHE[ck] = {"mtime": mtime, "data": data}
    return data


def _extract_deck(state, pointer="current"):
    """从一份 state（dict）里提取编成。自己的卡组走这里，不用再读 5 MB 文件。

    ★★★ 2026-10-31 用户说明：「大奖赛有独立编组，gp、pvp 独立编组 3v3」。

    `userSpiritDeck` 里三个指针各指一套 `spirit_deck[*].deck_name`：

        current    PVP 当前编组
        defense    PVP 防御编组
        defense_gp **大奖赛编组**（和 PVP 完全独立）

    原来只读 current —— 大奖赛对手拿到的是对方的 PVP 编组。
    `pointer` 参数就是用来选 `defense_gp` 的；默认仍是 current，行为不变。
    """
    if not isinstance(state, dict):
        return None
    ub = state.get("userBase") or {}
    uid = ub.get("user_id") or ""
    if not uid:
        return None

    # user_card_id -> 存档里的那张卡（等级/阶段/技能等级/服装盘）
    by_ucid = {}
    uc = state.get("userCard") or {}
    for c in (uc.get("cards") or []) if isinstance(uc, dict) else []:
        if isinstance(c, dict) and c.get("user_card_id"):
            by_ucid[c["user_card_id"]] = c

    # ★★★ 2026-11-01 用户报「对手的卡组没有魅力贴纸」。
    #
    #   贴纸（チャームシール）本体在 `userAbility.abilities[]`（3000+ 条），
    #   而「哪张卡装了哪几个」在
    #       `userSpiritDeck.spirit_deck[].characters[].cards[].user_ability_ids`
    #   —— 每张卡 6 个 UUID。原来 `_pvp_card` 里写死 `"abilities": None`，
    #   所以客户端一个贴纸都渲染不出来。
    ab_by_id = {}
    ua = state.get("userAbility") or {}
    for a in ((ua.get("abilities") or []) if isinstance(ua, dict) else []):
        if isinstance(a, dict) and a.get("user_ability_id"):
            ab_by_id[a["user_ability_id"]] = a

    def _entry(ucid, cid, form, ability_ids=None):
        row = by_ucid.get(ucid) or {}
        _abs = []
        for _aid in (ability_ids or []):
            _a = ab_by_id.get(_aid)
            if isinstance(_a, dict):
                _abs.append(_a)
        return {
            "user_card_id": ucid,
            "card_id": cid or row.get("card_id") or "",
            "formation": int(form) if isinstance(form, int) else 1,
            "level": int(row.get("level") or 1),
            "phase": int(row.get("phase") or 0),
            "skill_levels": row.get("skill_levels") or {"skill1": 1, "skill2": 1, "skill3": 1},
            "memory_board": row.get("memory_board"),
            "spirit_board": row.get("spirit_board"),
            "ability_ids": list(ability_ids or []),
            "abilities": _abs,
        }

    cards = []

    # ① 优先：代表战编成（PVP / GP 各自独立）
    sd = state.get("userSpiritDeck") or {}
    current = sd.get(pointer) or sd.get("current") or ""
    decks = sd.get("spirit_deck") or []
    target = None
    for d in decks:
        if isinstance(d, dict) and d.get("deck_name") == current:
            target = d
            break
    if target is None and decks:
        target = decks[0]
    if isinstance(target, dict):
        for ch in (target.get("characters") or []):
            for c in ((ch or {}).get("cards") or []):
                if isinstance(c, dict) and c.get("user_card_id"):
                    cards.append(_entry(c["user_card_id"], c.get("card_id"),
                                        c.get("formation"),
                                        c.get("user_ability_ids")))

    # ② 兜底：普通卡组 DECK1（main + sub 拍平）
    if not cards:
        ud = state.get("userDeck") or {}
        want = ud.get("current") or "DECK1"
        pick = None
        for d in (ud.get("deck") or []):
            if isinstance(d, dict) and d.get("deck_name") == want:
                pick = d
                break
        if pick is None:
            dl = ud.get("deck") or []
            pick = dl[0] if dl else None
        if isinstance(pick, dict):
            for slot in (pick.get("cards") or []):
                if not isinstance(slot, dict):
                    continue
                main = slot.get("main") or {}
                if main.get("user_card_id"):
                    cards.append(_entry(main.get("user_card_id"),
                                        main.get("card_id"), 1))
                for s in (slot.get("sub") or []):
                    if isinstance(s, dict) and s.get("user_card_id"):
                        cards.append(_entry(s.get("user_card_id"),
                                            s.get("card_id"), 2))
            # ★ 普通卡组是「5 组 × (1 main + N sub)」，会拍出十几张；
            #   代表战编成的上限是 5 张（其余存档实测都是 5，本机 7 是特例）。
            cards = cards[:5]

    if not cards:
        return None

    # ★★★ 2026-11-21 用户要求：**3v3 角色池限定死**。
    #   只有 card.spirit_deck_type != 0 的卡能进 3v3 编队：
    #       BATTLE = 1（267 张） / ASSIST = 2（119 张），合计 386 张。
    #   其余 1225 张（type=0 / 字段缺失）一律过滤 —— 服务端任何
    #   3v3 路径（赛季战 / 代表战 / 模拟战 / 对手池）都不再选它们。
    #   放在 _extract_deck 里而不是各调用处，保证只有这一套判据。
    _tid = _spirit_type_index()
    if _tid:
        _ok = [c for c in cards if _tid.get(c.get("card_id"), 0) != 0]
        if len(_ok) != len(cards):
            print("[pvp] _extract_deck 过滤不可参赛卡 %d -> %d"
                  % (len(cards), len(_ok)), flush=True)
        cards = _ok
        if not cards:
            return None

    return {
        "user_id": uid,
        "name": ub.get("name") or "",
        "rank": int(ub.get("rank") or 0),
        "honor_id": ub.get("honor_id") or "",
        "cards": cards,
        "power": sum(int((c.get("level") or 1)) for c in cards),
    }


# install() 时点进来的 master_config（带 mtime 缓存的 callable）。
# ★ 2026-11-01：_pool 需要 card 表的 spirit_deck_type 来过滤不能参赛的卡，
#   而 _pool 的签名里没有 cfg —— 用模块级引用，install 时赋值。
_MC = None

# card_id -> spirit_deck_type，按 card 表的对象 id 做缓存（_cfg 有 mtime 缓存，
# 表没变时对象不变；表变了对象换新，这里自动重建）。
_SPIRIT_TYPE_CACHE = {"key": None, "idx": {}}


def _spirit_type_index():
    """card_id -> spirit_deck_type。0 = 不能进精神编队（大奖赛 / PVP）。

    dump.cs:809574 `CardSpiritDeckType`:
        NONE = 0   不能参赛
        BATTLE = 1 可作战斗位
        ASSIST = 2 可作辅助位
    """
    if _MC is None:
        return {}
    try:
        cfg = _cfg(_MC)
    except Exception:
        return {}
    card = cfg.get("card") or {}
    key = id(card)
    if _SPIRIT_TYPE_CACHE["key"] == key:
        return _SPIRIT_TYPE_CACHE["idx"]
    idx = {}
    for r in (card.get("data") or []):
        cid = r.get("card_id")
        if cid:
            idx[cid] = int(r.get("spirit_deck_type") or 0)
    _SPIRIT_TYPE_CACHE["idx"] = idx
    _SPIRIT_TYPE_CACHE["key"] = key
    return idx


def _legal_deck_from_cards(state, tid):
    """从玩家**全部卡**里挑一套合法的 PVP 编队（3 角色 × FRONT/BACK/ASSIST）。

    ★ 2026-11-01：实测 user_states 里多个存档的 userSpiritDeck 整队都是
      `spirit_deck_type = 0`（模板存档，从没被真人改过）。如果只是过滤掉，
      对手池会直接空掉（12 个玩家全灭）。这里退一步：按角色分组，每组取
      等级最高的 3 张，凑成 3 个角色的合法阵容。
    """
    uc = state.get("userCard") or {}
    cards = [c for c in ((uc.get("cards") or []) if isinstance(uc, dict) else [])
             if isinstance(c, dict) and tid.get(c.get("card_id"), 0) != 0]
    by_ch = {}
    for c in cards:
        ch = (c.get("card_id") or "")[:3]
        if ch:
            by_ch.setdefault(ch, []).append(c)
    out = []
    for ch in list(by_ch.keys())[:3]:
        group = sorted(by_ch[ch], key=lambda c: -int(c.get("level") or 1))[:3]
        for i, c in enumerate(group):
            sl = c.get("skill_levels") or {}
            out.append({
                "user_card_id": c.get("user_card_id") or "",
                "card_id": c.get("card_id") or "",
                "formation": [1, 2, 3][i],
                "level": int(c.get("level") or 1),
                "phase": int(c.get("phase") or 0),
                "skill_levels": {
                    "skill1": int(sl.get("skill1") or 1),
                    "skill2": int(sl.get("skill2") or 1),
                    "skill3": int(sl.get("skill3") or 1),
                },
                "memory_board": c.get("memory_board"),
                "spirit_board": c.get("spirit_board"),
            })
    return out


def _pool(exclude_uid="", gp=False):
    """全部有编成的玩家（排除自己）。每次调用都看文件 mtime，改完编成立刻生效。

    `gp=True` 时取每个人的**大奖赛编组**（`userSpiritDeck.defense_gp`），
    否则取 PVP 编组（`current`）。用户 2026-10-31 说明这两套编组互相独立。
    """
    try:
        import user_index
        pairs = user_index.all_pairs()          # [(user_id, save_key), ...]
    except Exception as exc:
        print("[pvp] user_index 读不了: %r" % (exc,), flush=True)
        return []

    import profiles
    prof = profiles.all_profiles()

    out = []
    for uid, save_key in pairs:
        if not uid or uid == exclude_uid:
            continue
        d = _deck_of(save_key, gp=gp)
        if not d:
            continue
        # ★ 2026-11-01：不可参赛卡的过滤与自动补全在 _deck_of 里做（那里
        #   有完整 state，可以回 userCard 里补一套合法阵容）。这里只兜底。
        if not d.get("cards"):
            continue
        # ★★★ 2026-10-31 用户报「大奖赛敌对阵容错误」的根因就在这里。
        #
        #   模板 user_state.json 的队伍是 5 张卡、formation 全 = 1（FRONT），
        #   那是「存档下发后从没被玩家改过」的形状。模拟器 / 浏览器 / 扫描器
        #   UA 上门一次就会建一份这样的存档，它们全进了对手池；抽中它们时
        #   rival_cards 里没有 formation 2/3 的卡（BACK / ASSIST 位是空的），
        #   客户端排出来的敌方阵容就是残的。
        #
        #   判据用「formation 是否覆盖 1/2/3」而不是卡数：完整编成一定是
        #   3 角色 × 3 站位，缺任何一档都不是玩家真编过的。
        _forms = {c.get("formation") for c in (d.get("cards") or [])
                  if isinstance(c, dict)}
        if not {1, 2, 3} <= _forms:
            continue
        row = prof.get(uid) if isinstance(prof, dict) else None
        if isinstance(row, dict):
            # ★★★ 2026-11-21 用户要求：调用数组封闭 —— 这里拿到的 d 是
            #   `_DECK_CACHE` 里的**缓存对象**，直接改 name/rank/honor_id
            #   会污染缓存、串到后续所有请求。先复制一份顶层再改，
            #   本次调用之外谁也看不到（cards 列表只读，不复制）。
            d = dict(d)
            d["name"] = row.get("name") or d["name"]
            if row.get("rank"):
                d["rank"] = int(row["rank"])
            if row.get("honor_id"):
                d["honor_id"] = row["honor_id"]
        out.append(d)
    return out


def _self_uid(state):
    ub = state.get("userBase") if isinstance(state, dict) else None
    return (ub or {}).get("user_id") or ""


def _rank_in_pool(uid, score_key):
    """uid 在 _pool 里按 `score_key` 排序的名次（1 起）。

    ★ 2026-11-02 用户报排行榜 / 对战记录的 RANK 显示 "-"。
      原来这里发的是 `userBase.rank`（玩家**等级**，实测 160），而客户端
      PvpRankingRealCell / 历史记录 cell 用 `ranking_lower_limit`(100) 比较，
      超过上限就打印 `pvp.ranking.null` = "-"。改成真实名次（1、2、3…）。

    `_pool()` 每次返回新列表，排序不会污染缓存。
    """
    if not uid:
        return 0
    try:
        rows = _pool("")
    except Exception:
        return 0
    rows.sort(key=lambda d: (-int(d.get(score_key) or 0),
                             d.get("user_id") or ""))
    for i, d in enumerate(rows, 1):
        if (d.get("user_id") or "") == uid:
            return i
    return 0


# ------------------------------------------------------------------ DTO 组装

def _dress_index(cfg):
    """dress_id -> dress 主数据行。"""
    return {r.get("dress_id"): r
            for r in _rows(cfg, "dress") if r.get("dress_id")}


def _card_resource_ids(row, dress_idx):
    """一张 card 的 `resource_ids` = BODY + HAIR + FACE 三件套。

    ★★★ 2026-10-24 19:10 日志：竞技场开战 NRE，栈顶是

        Network.BattleStartDataBuilder.CreateModelPartsData(
            int modelIndex, IEnumerable<string> dressIds,
            string characterId, string cardId, int rarity)
        <- ArenaStartHelper.CreateBattleEnemyData <- CreateWaveData
        <- OnArenaStart

    ★ 反汇编 @0x18836EC 证明这个 5 参数重载**先** `DressIdToResourceId(dressIds)`
      （@0x1889F60），**再** 对 dressIds 的每个元素调 `MasterInfo.GetDressInfo(id)`：

          0x1883880  mov x2, xzr
          0x1883884  bl  DressInfo GetDressInfo(string id)
          0x1883888  cbz x0, #0x18839e4        ; ← 查不到就跳 NRE 桩

      `GetDressInfo` 查的是 dress 表的 **dress_id**。我们原来发的是
      **resource_id**（`drs_*` / `chr_*`），全部查不到 —— 第一张对手卡就 NRE，
      整条 arenaStart 回调中断，战斗永远进不去。

    ★ 为什么发裸 card_id 一直能打：card_id 和 BODY 的 dress_id 同名
      （card `miy_04_red_007` 的 BODY 就是 dress `miy_04_red_007`），
      碰巧查得到；而带 `drs_` 前缀的 resource_id 一定查不到。

    实测（master_config.json，7040 行 dress_id / resource_id 两列）：
        drs_miy_04_red_007   in dress_id set: False
        miy_04_red_007       in dress_id set: True
        chr_miy_hair_001     in dress_id set: False
        miy_hair_001         in dress_id set: True
        chr_miy_face_01      in dress_id set: False
        miy_face_01          in dress_id set: True

    ★ 兜底项**必须先确认存在**再发：
      `ber / dal / lil / mey` 这 4 个角色没有 `_hair_001`（穷举 23 个角色），
      发出去 GetDressInfo 返回 null，一样 NRE。
      `{char}_face_01` 23 个角色全都有。

    ★ 穷举过 1611 张卡：BODY 全部存在、0 张卡会算出空列表。
    """
    out = []
    char = (row.get("character_id") or "").strip()
    if not char:
        cid = (row.get("card_id") or "")
        char = cid.split("_")[0] if "_" in cid else ""

    # ★★★ 2026-10-24 关键：**按固定顺序拼，不能按 card.dresses 的原顺序**。
    #
    #   实测 mat_04_black_269 的 dresses 数组顺序是
    #       [ACCE_EAR, HAIR, BODY]
    #   照原顺序发出去就是
    #       ['prop_mat_earring_269', 'drs_mat_04_269', 'chr_mat_hair_001', ...]
    #   —— 第 0 个是饰品，不是 BODY。
    #
    #   客户端 `CreateModelPartsData(int modelIndex, IEnumerable<string> dressIds,
    #   string characterId, string cardId, int rarity)` 是**按位置**取 BODY /
    #   HAIR / FACE 的，拿到饰品当服装就 NullReferenceException：
    #       ArenaStartHelper.CreateBattleEnemyData -> CreateWaveData
    #       -> OnArenaStart，整条回调中断（2026-10-24 17:43 日志）。
    #
    #   battle_quest._card_parts 一直是按 BODY -> HAIR -> ACCE_* -> FACE 的
    #   固定顺序发的，所以普通任务从来没出过这个问题。
    by_type = {}
    for d in (row.get("dresses") or []):
        did = (d or {}).get("dress_id")
        if not did:
            continue
        dt = (d or {}).get("dress_type") or ""
        # ★ 存 dress_id 本身，不是 resource_id（见 docstring 的 19:10 日志分析）
        if dt and did in dress_idx:
            by_type[dt] = did

    # ★ 2026-11-21：部分卡的 `dresses` 只有 HAIR（miy_04_white_327 /
    #   koh_04_red_327 等），没有 BODY 条目 —— 客户端按位置取第 0 个当 BODY，
    #   会拿到 HAIR。card_id 本身就是 BODY 的 dress_id（实测在 dress 表里），
    #   缺 BODY 时用它兜底。
    if "BODY" not in by_type:
        _cid_body = (row.get("card_id") or "")
        if _cid_body and _cid_body in dress_idx:
            by_type["BODY"] = _cid_body

    have_hair = False
    # 穷举过 card.dresses 里实际出现的 5 种 dress_type：
    #   BODY 1611 / HAIR 843 / ACCE_EAR 151 / ACCE_EYE 53 / ACCE_NECK 2
    # 固定顺序：BODY 必须在第 0 位（客户端按位置取）。
    for t in ("BODY", "HAIR", "ACCE_EAR", "ACCE_EYE", "ACCE_NECK"):
        did = by_type.get(t)
        if not did:
            continue
        if did not in out:
            out.append(did)
        if t == "HAIR":
            have_hair = True

    # ★ 兜底项必须先确认在 dress 表里才发：
    #   ber / dal / lil / mey 没有 `_hair_001`（穷举 23 个角色），
    #   发出去 GetDressInfo 返回 null，一样 NRE。
    if char:
        h = "%s_hair_001" % char
        if not have_hair and h in dress_idx and h not in out:
            out.append(h)
        f = "%s_face_01" % char
        if f in dress_idx and f not in out:
            out.append(f)
    return out


def _abilities_dto(abilities):
    """userAbility.abilities[] -> ListAbilityDto[]（PvpCardDto.abilities）。

    dump.cs:454368 `ListAbilityDto`：
        user_ability_id / rarity(**string**) / level / weapon_type / name /
        base_value / main_effect / sub_effects / resource_id

    ★ 存档里 `userAbility.abilities[].rarity` 是 **int**（1~3），DTO 是
      **string** —— 这里必须转，否则客户端反序列化会整段失败、贴纸全空。
    """
    out = []
    for a in (abilities or []):
        if not isinstance(a, dict):
            continue
        _r = a.get("rarity")
        out.append({
            "user_ability_id": a.get("user_ability_id") or "",
            "rarity": "" if _r is None else str(_r),
            "level": int(a.get("level") or 1),
            "weapon_type": a.get("weapon_type") or "",
            "name": a.get("name") or "",
            "base_value": int(a.get("base_value") or 0),
            "main_effect": a.get("main_effect"),
            "sub_effects": a.get("sub_effects") or [],
            "resource_id": a.get("resource_id") or "",
        })
    return out


def _spirit_board_fill(sb, card_row):
    """spirit_board 补全：空槽用卡表的大奖赛专属技能填。

    ★ 2026-11-21 用户指出 `spirit_board.pvp_active_skills` 是**大奖赛专属技能**。
      模板和玩家存档里这些槽全是空字符串 —— 客户端拿到空技能板就只有普攻、
      没有技能演出（arena 用卡表 skills 所以有演出）。
      只补**空槽**：玩家自己配过（或快照恢复过）的值原样保留。
    """
    def _has(v):
        if isinstance(v, str):
            return bool(v.strip())
        if isinstance(v, dict):
            if "inherence_id" in v:
                return bool((v.get("inherence_id") or "").strip())
            return any(_has(x) for x in v.values())
        return bool(v)

    out = copy.deepcopy(sb) if isinstance(sb, dict) else {}
    for k in ("pvp_active_skills", "pvp_passive_skills", "pvp_inherences"):
        cur = out.get(k)
        if isinstance(cur, dict) and any(_has(v) for v in cur.values()):
            continue
        pool = (card_row or {}).get(k)
        if isinstance(pool, dict) and pool:
            out[k] = copy.deepcopy(pool)
    return out


def _pvp_card(entry, card_idx, dress_idx=None):
    """entry -> PvpCardDto（大奖赛用，带 spirit_board）。"""
    cid = entry.get("card_id") or ""
    row = card_idx.get(cid) or {}
    p = _param(row.get("initial_parameter"))
    # 实测（2026-10-23）：`drs_*` / `chr_*` 三件套会让
    # BattleCharacterInfo.get_name() 拿不到名字，BattleStringUtility 在
    # BattleLoop 里抛 NRE，战斗协程当场死掉。arena 那条路用裸 card_id
    # 一直是能打的，所以这里同样发裸 card_id —— 服装资源由客户端按
    # card.dresses 自己解析。
    # ★★★ 2026-11-21 用户报「大奖赛没有摄像机动画」（arena 有）：
    #   arena 的 `_battle_card` 发的是 BODY+HAIR+FACE 三件套
    #   （`_card_resource_ids`，dress_id 格式，不是 drs_/chr_ 前缀），
    #   而这里只发裸 card_id —— 客户端拿不到 HAIR/FACE，镜头特写没有焦点。
    #   改成与 arena 同一套三件套（实测 1611 张卡 BODY 全部存在）。
    #   （2026-10-23 的 NRE 是 drs_/chr_ 前缀格式造成的，不是这套 dress_id。）
    res = _card_resource_ids(row, dress_idx or {}) if row else []
    if not res:
        res = [cid] if cid else []
    return {
        "user_card_id": entry.get("user_card_id") or "",
        "card_id": cid,
        "name": row.get("name") or "",
        "level": int(entry.get("level") or 1),
        "phase": int(entry.get("phase") or 0),
        "parameter": p,
        "ability_parameter": p,
        "spirit_board": _spirit_board_fill(entry.get("spirit_board"), row),
        "resource_ids": res,
        # ★ 2026-10-25：原来固定 None，客户端 CreateCharacterData @0x197650C
        #   的 `cbz x26` 直接跳过整段 -> 大奖赛全程没有角色语音。
        #   DTO 是 BattleCardVoiceResponseData[]，见 battle_voice.py。
        "voice": battle_voice.build(cid),
        "formation": int(entry.get("formation") or 1),
        # ★★★ 2026-11-01 用户报「对手的卡组没有魅力贴纸」。
        #   以前写死 None —— 客户端一个贴纸都拿不到。
        #   数据源：编队里的 `user_ability_ids` → `userAbility.abilities`。
        "abilities": _abilities_dto(entry.get("abilities")),
    }


def _battle_card(entry, card_idx, dress_idx=None):
    """entry -> BattleDeckCardDto（竞技场 / 特训场用，带 memory_board）。

    ★★★ 2026-10-24 用户日志里的 ARENA NRE：

        NullReferenceException
          Network.BattleStartDataBuilder.CreateModelPartsData
              (int modelIndex, IEnumerable<string> dressIds,
               string characterId, string cardId, int rarity)
          Network.ArenaStartHelper.CreateBattleEnemyData(BattleDeckCardDto data, ...)
          Network.ArenaStartHelper.CreateEnemyData(...)
          Network.ArenaStartHelper.CreateWaveData(ArenaStartResponseDto dto)
          Network.BattleStartHelper+StartConnectionCallbacks.OnArenaStart(...)

      `dressIds` 直接来自 `BattleCardDto.resource_ids`。原来这里只发
      `[card_id]`（裸卡号），`CreateModelPartsData` 拿卡号当服装资源名去查，
      查不到 -> NullReferenceException，arenaStart 的整条回调中断。

      `PvpCardDto`（大奖赛那个）确实不能发三件套 —— 那边实测会让
      `BattleCharacterInfo.get_name()` 抛 NRE；但 `BattleCardDto` 这条链
      （竞技场/特训场）本来就是按 BODY+HAIR+FACE 建模型的，普通任务
      battle_quest._card_parts 也是这么发的。
    """
    def _one(ent):
        """一个卡位 -> BattleCardDto（.main 和 .sub[] 共用同一套字段）。"""
        _cid = ent.get("card_id") or ""
        _row = card_idx.get(_cid) or {}
        _p = _param(_row.get("initial_parameter"))
        _sl = ent.get("skill_levels") or {}
        return {
            "user_card_id": ent.get("user_card_id") or "",
            "card_id": _cid,
            "name": _row.get("name") or "",
            "level": int(ent.get("level") or 1),
            "phase": int(ent.get("phase") or 0),
            "skill_levels": {
                "skill1": int(_sl.get("skill1") or 1),
                "skill2": int(_sl.get("skill2") or 1),
                "skill3": int(_sl.get("skill3") or 1),
            },
            "parameter": _p,
            "ability_parameter": _p,
            "memory_board": ent.get("memory_board"),
            "partner_skill": None,      # ★ ISerializationCallbackReceiver
            # ★ 2026-10-24：不能只发裸 card_id —— CreateModelPartsData 会拿它
            #   当 dressIds 查服装，查不到就 NRE（见函数 docstring）。
            "resource_ids": _card_resource_ids(_row, dress_idx or {}),
            "voice": battle_voice.build(_cid),  # ★ 见 battle_voice.py
        }

    # ★★★ 2026-11-01 用户报「只有一个普攻」：sub（装备子卡）以前是写死 None。
    #   `BattleDeckCardDto.sub`（dump.cs:453824）是 BattleCardDto[]，技能来自这里。
    #   没有 sub 的角色只剩普攻，同时 VS 确认页左侧我方阵容也是空的。
    #   `_sub` 由 _extract_plain_deck 备好（别的来源没有这个键时回退 None）。
    _subs = entry.get("_sub")
    return {
        "main": _one(entry),
        "sub": [_one(s) for s in _subs] if _subs else None,
        "skill_ai_id": "",
        "formation": int(entry.get("formation") or 1),
    }


def _arena_rival_dto(d, card_idx):
    """对手池的一条 -> ArenaGetRivalsRivalsResponseData。

    ★ `cards` 最多 3 项。
      `ArenaConfirmView.SetRivalDeck` @0x1995FB0 拿 `rivalInfo.cards` 的长度当循环
      上限，却用同一个下标去访问 `_rivalDeckIconControler`（0x198，prefab 里拖的
      卡面槽位，固定 3 个）。给 5 项 → i=3 时 `cmp 槽位数, i` 不成立 →
      `ThrowArgumentOutOfRangeException`，整个 ArenaConfirmDisplay 初始化中断，
      画面停在黑屏 + DATA DOWNLOADING 0%。
      实测（2026-10-22）：给 5 项必崩，给 3 项正常。
    """
    # ★★★ 2026-11-01 用户报「对手的卡组只显示 3 张，还有一个是剪影」。
    #
    #   原来这里硬截 `d["cards"][:3]` —— 那是 **PVP 编组**（3 角色 × 3 张 = 9）。
    #   而 `arena_start` 实际开战时用的是
    #       `_front_four(rival["plain_cards"] or rival["cards"], 4)`
    #   —— **主线编队 4 个角色**。
    #   列表和实打是两套数据源，所以第 4 个槽位永远是 prefab 里的剪影。
    #
    #   现在两边同源：plain_cards 优先、按角色去重取 4 个。
    #   （2026-10-22 那条「给 5 项必崩」的结论是针对确认页的 3 个卡面槽位，
    #     这次只给 4 项且是列表页，先按用户要求改，崩了再单独处理确认页。）
    # ★★★ 2026-11-01 实机第二轮：改成 `_front_four(_src, 4)` 后对手列表仍是
    #   「2 张卡 + 1 个剪影」。原因是 `_front_four` 按角色去重后**每个角色只留
    #   1 张**，而客户端这个界面是 **3 个位置 × 2 个框**（FRONT + BACK），
    #   需要 3 个角色、每角色 2 张 = 6 张卡。
    #
    #   所以这里改成「3 角色 × 每人最多 2 张」，数据源优先用 cards
    #   （补全后的 9 张带 formation 1/2/3），plain_cards 只作兜底。
    # ★★★ 2026-11-02 用户说明：「第1特训场用**主线队伍**，4 人配对；
    #   三人配对是大奖赛的」。所以对手数据源必须是 `plain_cards`
    #   （userDeck 主线编队，_extract_plain_deck 出的 4 个角色），
    #   不是 `cards`（userSpiritDeck，PVP/大奖赛的 3 人编组）。
    #
    #   旧写法还有个致命问题：它把「3 角色 × 每人 2 张」摊平成**最多 6 项**，
    #   而客户端 `ArenaConfirmView.SetRivalDeck` 拿 `cards.Length` 当循环上限、
    #   去访问 prefab 里**固定 3 个**卡面槽位 → 第 4 项就
    #   IndexOutOfRangeException → ArenaConfirmDisplay 初始化中断 → 黑屏
    #   （Unity 日志实测 2026-11-02：
    #      at Home.Arena.ArenaConfirmView.SetRivalDeck (Network.ArenaRivalInfo)）
    #
    #   现在：每角色一项（main=主卡，sub=[第一张子卡]），最多 4 项。
    import battle_quest as _bq
    # ★★★ 2026-11-02：特训场用 `arena_plain_cards`（**不过滤** spirit_deck_type
    #   的主线编队 4 角色）。`plain_cards` 保留为 PVP/GP 过滤后的版本。
    _src = (d.get("arena_plain_cards") or d.get("plain_cards")
            or d.get("cards") or [])
    cards = []
    _seen = set()
    for e in _src:
        if not isinstance(e, dict):
            continue
        cid = e.get("card_id") or ""
        ch = cid[:3]
        if not ch or ch in _seen:
            continue
        _seen.add(ch)
        sl = e.get("skill_levels") or {}
        _sub1 = []
        # ★ 2026-11-02 用户要求「贴纸补齐」：原来只发第一张（[:1]），
        #   现在把 _fill_plain_subs 补满的 3 张全部发出去。
        for s in (e.get("_sub") or [])[:3]:
            if isinstance(s, dict) and s.get("user_card_id"):
                _sub1.append({
                    "user_card_id": s.get("user_card_id") or "",
                    "card_id": s.get("card_id") or "",
                })
        cards.append({
            "main": {
                "user_card_id": e.get("user_card_id") or "",
                "card_id": cid,
                "level": int(e.get("level") or 1),
                "exp": 0,
                "phase": int(e.get("phase") or 0),
                "locked": False,
                "time": {"update": 0},
                "skill_levels": {
                    "skill1": int(sl.get("skill1") or 1),
                    "skill2": int(sl.get("skill2") or 1),
                    "skill3": int(sl.get("skill3") or 1),
                },
                # ★ 2026-11-02：`memory_board.skills` / `skill_release_count`
                #   原来是 null（存档里存的就是 null）。客户端
                #   ArenaGetRivalsRivalsCardsMainResponseData.memory_board 是
                #   MemoryBoardDto，skills 声明为对象，收到 null 会在构建
                #   ArenaRivalInfo 时留下不完整对象。这里用 card 表补齐，
                #   和战斗路径（battle_quest.memory_board_dto）同一套。
                "memory_board": _bq.memory_board_dto(
                    e, card_idx.get(cid) or {}),
            },
            # ★ 2026-11-02：原来 `_sub1 or None` —— 没有副卡时直接发 null。
            #   这个字段在 DTO 里是
            #   `ArenaGetRivalsRivalsCardsSubResponseData[]`（数组，dump.cs:438189），
            #   发 null 不符合声明；空数组才是合法值。
            "sub": _sub1,
        })
        if len(cards) >= 4:
            break
    return {
        "user_id": d["user_id"],
        "name": d["name"],
        "rank": int(d["rank"]),
        "grade_id": "grade_1",
        "honor": {"honor_id": d.get("honor_id") or "", "vtc_rank": 0},
        "average": int(d["power"] / max(1, len(d["cards"]))),
        "opponent_type": 1,             # ArenaOpponentType.NORMAL
        "win": 0,
        "lose": 0,
        "draw": 0,
        "cards": cards,
        "best_deck_power": int(d["power"]),
    }


def _arena_battle_card(entry, state, card_idx):
    """竞技场专用的 BattleDeckCardDto —— 用**任务战斗**的卡数据格式。

    ★★★ 2026-11-02 实机对比（同一张 tum_04_red_020）：
        任务 battle_quest._card_dto:
            resource_ids = ['chr_tum_body_01','chr_tum_face_01','chr_tum_hair_001',...]
            parameter    = {health:795, attack:337, defense:218, ...}
            partner_skill= {partner_skill_id:'', sub_effects:[]}
        竞技 _battle_card:
            resource_ids = ['tum_04_red_020','tum_hair_020_04','tum_face_01']  ← dress_id
            parameter    = {health:241, attack:110, defense:70, ...}            ← 基础值
            partner_skill= null
      用户说明「第1特训场用主线队伍」—— 主线队伍的卡就是任务战斗那套数据，
      而 `_battle_card` 是给 PVP/大奖赛（spirit deck，dress_id 语义）用的。
      客户端 `ArenaStartHelper.CreateCharacterData` 与任务同源，需要 resource_id
      + 真实成长参数，拿到 dress_id/基础值就会出现「我方卡面空白、技能只有攻击」。
    """
    import battle_quest as _bq
    uc = state.get("userCard") if isinstance(state, dict) else None
    owned_by = {}
    for c in ((uc or {}).get("cards") or []):
        if isinstance(c, dict) and c.get("user_card_id"):
            owned_by[c["user_card_id"]] = c

    def _one(ent):
        uid = (ent or {}).get("user_card_id") or ""
        owned = owned_by.get(uid) or {}
        master = card_idx.get((ent or {}).get("card_id") or "") or {}
        return _bq._card_dto(owned, master, int((ent or {}).get("level") or 1),
                             int((ent or {}).get("phase") or 0), None)

    subs = [_one(s) for s in (entry.get("_sub") or [])]
    return {
        "main": _one(entry),
        "sub": subs or [],
        "skill_ai_id": "",
        "formation": int(entry.get("formation") or 1),
    }


def _arena_deck_cards(state, cfg, deck_name, card_idx, mine_cards):
    """竞技场我方 deck_cards —— 和任务战斗（questStart）完全同一套。

    ★ 2026-11-02：`battle_quest.deck_cards_from_user_deck` 是任务战斗在用的
      构建器（main/sub 都过 battle_quest._card_dto，formation=0，sub 非空）。
      竞技场客户端 `ArenaStartHelper.CreateCharacterData` 与任务同源，
      用它生成的数据才能正常显示卡面和技能。
      兜底：userDeck 读不到时退回 `_arena_battle_card`。
    """
    try:
        import battle_quest as _bq
        ud = (state or {}).get("userDeck") or {}
        want = deck_name or ud.get("current") or "DECK1"
        pick = None
        for d in (ud.get("deck") or []):
            if isinstance(d, dict) and d.get("deck_name") == want:
                pick = d
                break
        if pick is None:
            dl = ud.get("deck") or []
            pick = dl[0] if dl else None
        slots = (pick.get("cards") or []) if isinstance(pick, dict) else []
        uc = (state or {}).get("userCard") or {}
        out = _bq.deck_cards_from_user_deck(cfg, slots, uc.get("cards") or [])
        if out:
            print("[pvp] arena deck_cards <- battle_quest (%d 组)" % len(out),
                  flush=True)
            return out
    except Exception as exc:
        print("[pvp] arena deck_cards 走 battle_quest 失败: %r" % (exc,),
              flush=True)
    return [_arena_battle_card(e, state, card_idx) for e in mine_cards]


def _front_four(cards, size=4):
    """4v4 阵容：**按角色去重**后取前 size 个。

    ★ 2026-10-24：实测对手池里 V24HEEMS 有 5 张卡、但只有 4 个角色
      （air 有两张不同卡）。直接 `cards[:4]` 会给出 `myu,air,non,air`
      —— 同一个角色上两次，客户端按 characterId 建队时会撞车。
      这里按 card_id 前三位的角色码去重，保证 4 个不同角色。
    """
    out = []
    seen = set()
    for e in (cards or []):
        if not isinstance(e, dict):
            continue
        ch = (e.get("card_id") or "")[:3]
        if not ch or ch in seen:
            continue
        seen.add(ch)
        out.append(e)
        if len(out) >= size:
            break
    return out


def _extract_plain_deck(state, deck_name=""):
    """userDeck（普通编队）的 main -> 4 个角色。

    ★★★ 2026-10-24 用户反馈「特训场看对方卡位还是 3 张」。

      dump.cs:258487 的常量把两种编队分得很清楚：

          DECK_MEMBER_MAX_NUM       = 4   普通编队 userDeck      -> 4 个角色
          PVP_DECK_MEMBER_MAX_NUM   = 3   PVP 编队 userSpiritDeck -> 3 个角色
          PVP_DECK_CARD_MAX_NUM     = 2   每角色 2 张参战（FRONT+BACK）
          PVP_DECK_ASSIST_CARD_MAX_NUM = 1
          3 × 2 + 3 × 1 = 9   <- 大奖赛的 9 卡位

      第 1 / 第 2 特训场是 **4v4**，对应普通编队的 4 个角色；而
      `_extract_deck` 优先读 userSpiritDeck（PVP 编队，最多 3 个角色），
      所以特训场一直只拿到 3 个。
    """
    ud = state.get("userDeck") or {}
    want = deck_name or ud.get("current") or "DECK1"
    pick = None
    for d in (ud.get("deck") or []):
        if isinstance(d, dict) and d.get("deck_name") == want:
            pick = d
            break
    if pick is None:
        dl = ud.get("deck") or []
        pick = dl[0] if dl else None
    if not isinstance(pick, dict):
        return []

    by_ucid = {}
    uc = state.get("userCard") or {}
    for c in (uc.get("cards") or []) if isinstance(uc, dict) else []:
        if isinstance(c, dict) and c.get("user_card_id"):
            by_ucid[c["user_card_id"]] = c

    out = []
    for slot in (pick.get("cards") or []):
        m = (slot.get("main") or {}) if isinstance(slot, dict) else {}
        ucid = m.get("user_card_id") or ""
        if not ucid:
            continue
        row = by_ucid.get(ucid) or {}
        cid = m.get("card_id") or row.get("card_id") or ""
        # ★★★ 2026-11-01 用户报「战斗准备界面不加载我方卡组，只有一个普攻」。
        #
        #   存档里每个卡位是 `{ "main": {...}, "sub": [3 张子卡] }`，
        #   而这里以前**只读 main，sub 整个丢掉** —— 于是 `_battle_card`
        #   发出去的 `BattleDeckCardDto.sub` 永远是 null。
        #   `sub` 是角色的装备子卡（技能来源），丢了就等于空手上场，
        #   客户端只剩一个普攻按钮。
        #
        #   这里把 sub 也用同一个 by_ucid 查全，附在 `_sub` 上交给 _battle_card。
        _subs = []
        for _s in (slot.get("sub") or []):
            if not isinstance(_s, dict):
                continue
            _su = _s.get("user_card_id") or ""
            if not _su:
                continue
            _sr = by_ucid.get(_su) or {}
            _subs.append({
                "user_card_id": _su,
                "card_id": _s.get("card_id") or _sr.get("card_id") or "",
                "formation": 1,
                "level": int(_sr.get("level") or 1),
                "phase": int(_sr.get("phase") or 0),
                "skill_levels": _sr.get("skill_levels")
                                or {"skill1": 1, "skill2": 1, "skill3": 1},
                "memory_board": _sr.get("memory_board"),
                "spirit_board": _sr.get("spirit_board"),
            })
        out.append({
            "user_card_id": ucid,
            "card_id": cid,
            "formation": 1,                     # 普通编队没有站位，全部上场
            "level": int(row.get("level") or 1),
            # ★ 2026-11-02：结算页卡面等级显示 Lv.1 的根因 ——
            #   arenaEnd 的 card[].exp 取自这里，以前没有 exp 字段 → 0 →
            #   客户端按 exp 反查卡等级 = Lv.1（userCard 里真实 exp=1000000→70）。
            "exp": int(row.get("exp") or 0),
            "phase": int(row.get("phase") or 0),
            "skill_levels": row.get("skill_levels")
                            or {"skill1": 1, "skill2": 1, "skill3": 1},
            "memory_board": row.get("memory_board"),
            "spirit_board": row.get("spirit_board"),
            "_sub": _subs,
        })
    return out


def _fill_plain_subs(state, entries, need=3):
    """把 plain deck 每个角色的子卡（贴纸）补到 need 张。

    ★ 2026-11-02 用户要求「第一特训场所有队伍的贴纸也补齐」。

    子卡是**同一角色的其它卡**（DECK1 实测结构：main tum_04_red_020 +
    sub tum_05_red_020），不是 userAbility 里的魅力贴纸（那张表没有
    card 关联字段，且 UserCardInfo DTO 里也没有 abilities 槽位）。
    存档里多数玩家每张主卡只装了 1 张 sub（实测 [1,1,1,1,1]），
    这里从该玩家的 userCard 里按等级降序补同角色的卡，最多 need 张。
    """
    uc = state.get("userCard") or {}
    by_ch = {}
    for c in ((uc.get("cards") or []) if isinstance(uc, dict) else []):
        if not isinstance(c, dict):
            continue
        ch = (c.get("card_id") or "")[:3]
        if ch:
            by_ch.setdefault(ch, []).append(c)
    for lst in by_ch.values():
        lst.sort(key=lambda c: -int(c.get("level") or 1))
    for e in entries:
        if not isinstance(e, dict):
            continue
        ch = (e.get("card_id") or "")[:3]
        subs = e.get("_sub") or []
        have = {s.get("user_card_id") for s in subs if isinstance(s, dict)}
        main_ucid = e.get("user_card_id")
        if len(subs) < need:
            for c in by_ch.get(ch, []):
                ucid = c.get("user_card_id")
                if not ucid or ucid == main_ucid or ucid in have:
                    continue
                sl = c.get("skill_levels") or {}
                subs.append({
                    "user_card_id": ucid,
                    "card_id": c.get("card_id") or "",
                    "formation": 1,
                    "level": int(c.get("level") or 1),
                    "exp": int(c.get("exp") or 0),
                    "phase": int(c.get("phase") or 0),
                    "skill_levels": {
                        "skill1": int(sl.get("skill1") or 1),
                        "skill2": int(sl.get("skill2") or 1),
                        "skill3": int(sl.get("skill3") or 1),
                    },
                    "memory_board": c.get("memory_board"),
                    "spirit_board": c.get("spirit_board"),
                })
                have.add(ucid)
                if len(subs) >= need:
                    break
        e["_sub"] = subs[:need]


def _group_by_character(cards, card_idx, dress_idx=None, max_chars=3):
    """把一堆卡按**角色**分组 -> PvpDeckCardDto[]（大奖赛 / 特训场用）。

    ★★★ 2026-10-24 用户给出大奖赛的完整规则：

        9 个卡位 = 3 个战斗位 × 2 张（参战 6）+ 3 个辅助位
        战斗中，同一个战斗位的两张卡可以通过技能换人

    对应 TeamFormationType 的三个值：
        FRONT  = 1   战斗位（3 个角色各 1 个）
        BACK   = 2   战斗位里的第二张（技能换人用）
        ASSIST = 3   辅助位
    3 角色 × 3 站位 = 9 卡位，战斗位 = 3 个 FRONT。

    `PvpDeckCardDto`（dump.cs:454729）只有一个 `members: PvpCardDto[]`，
    而 `PvpCardDto.formation`（454678）标明这张卡在哪个站位 —— 所以
    **一个 deck_cards 元素 = 一个角色**，members 里是他在 FRONT/BACK/ASSIST
    上的卡。

    原来每个卡发一个 `{"members":[...]}`，配满 9 张时客户端会当成 9 个角色，
    战斗里就会出现 9 个人。这里按 card_id 前三位（角色码）分组，最多
    max_chars 个角色（大奖赛 3、特训场 4）。
    """
    groups = {}
    order = []
    for e in (cards or []):
        if not isinstance(e, dict):
            continue
        ch = (e.get("card_id") or "")[:3]
        if not ch:
            continue
        # ★★★ 2026-10-25 修正：**ASSIST 卡不属于它自己的角色，属于宿主角色。**
        #
        #   `_extract_deck` 把 userSpiritDeck 的 characters 展平成 cards 列表时，
        #   顺序是每个 character 的 FRONT -> BACK -> ASSIST 接连排列。ASSIST 卡
        #   是「别的角色」的卡（assistCharacterId != characterId），如果按
        #   card_id[:3] 分组，ASSIST 会被分到它**自己**角色那一组，宿主角色
        #   那组就没有 formation=3 的成员了。
        #
        #   实测（2026-10-25）：
        #       组 0: members=2  sio FRONT + sio BACK
        #       组 1: members=1  tih ASSIST        <- 错，自己一组
        #       组 2: members=2  non FRONT + non BACK
        #   客户端 PVPStartHelper.CreateCharacterData @0x19760C0 对每个角色都
        #   硬取 ASSIST：
        #       0x01976264  mov  w1, #3
        #       0x01976274  bl   Dictionary.get_Item(3)
        #   组 0 没有 key=3 -> ArgumentOutOfRangeException -> referenceData 填不出来
        #   -> CreateWaveData 越界 -> 开战界面进不去。
        #
        #   所以 formation==3 的卡一律挂到**前面最近的**那组（它紧跟在自己的
        #   宿主 FRONT/BACK 之后）。
        _f = int(e.get("formation") or 1)
        if _f == 3 and order:
            groups[order[-1]].append(e)
            continue
        if ch not in groups:
            groups[ch] = []
            order.append(ch)
        groups[ch].append(e)
    def _power(e):
        row = card_idx.get(e.get("card_id") or "") or {}
        par = row.get("initial_parameter") or {}
        return sum(v for v in par.values() if isinstance(v, int)) if isinstance(par, dict) else 0

    out = []
    for ch in order[:max_chars]:
        # ★ 同一角色、同一站位只能留一张：
        #   UserPvpDeckMemberInfo..ctor (0x19B19C8) 用
        #   `Dictionary.Add(formation, cardInfo)` 收集，同 key 第二次 Add 会抛
        #   ArgumentException。实测对手池里 air 有两张卡 formation 都是 2。
        by_form = {}
        for e in groups[ch]:
            f = int(e.get("formation") or 1)
            prev = by_form.get(f)
            if prev is None or _power(e) > _power(prev):
                by_form[f] = e
        # FRONT(1) -> BACK(2) -> ASSIST(3)
        members = [_pvp_card(by_form[f], card_idx, dress_idx)
                   for f in sorted(by_form)]
        out.append({"members": members})
    return out


def _pvp_rival_dto(d, card_idx, dress_idx=None):
    """对手池的一条 -> PvpGetRivalsRivalsResponseData。"""
    return {
        "rival_id": d["user_id"],
        "npc_id": "",
        "name": d["name"],
        "honor": {"honor_id": d.get("honor_id") or "", "vtc_rank": 0},
        "rank": int(d["rank"]),
        "score": 0,
        "ranking": 0,
        "estimated_earned_score": 50,
        "estimated_lost_score": -30,
        # ★★★ 2026-10-24：`PvpGetRivalsRivalsResponseData.deck_cards` 的类型是
        #   **PvpDeckCardDto[]**（dump.cs:448626），元素只有 `members` 一个字段。
        #   原来发的是扁平 PvpCardDto[]，客户端拿到的每个元素里 members 是 null
        #   —— 阵容渲染不出来 / 只显示一部分。
        #   同时按用户规则「第 1 特训场 4v4」只发前 4 个角色。
        # ★★★ 2026-10-31 用户澄清界面结构：
        #     「三个位置，6个框，全显示，但是角色只上 3 个」
        #
        #   即：界面固定 3 个位置 × 每个位置 2 个框（FRONT + BACK）= 6 个框，
        #   6 个框都要有卡，但 `deck_cards` 只能有 **3 个元素**（3 个角色）。
        #
        #   所以这里必须用 max_chars=3，并且每个角色的 members 要同时带上
        #   FRONT(1) 和 BACK(2) —— `_group_by_character` 会把该角色在各站位的
        #   卡都收进来（FRONT/BACK/ASSIST），前两个正好填满 6 个框。
        #
        #   之前这里是 `_front_four(...)`：每个角色只发 **1 张卡**，
        #   于是 6 个框里有一半是空的（用户报的「对手卡组是残缺的」）。
        "deck_cards": _group_by_character(
            (d.get("cards") or []) + (d.get("plain_cards") or []),
            card_idx, dress_idx, max_chars=3),
        "deck_power": int(d["power"]),
        "gp_joined_count": 1,
    }


# ------------------------------------------------------------------ 会话

def _new_session(rival_id, gp_id="", is_npc=False):
    """开一场战斗会话。

    ★ 2026-10-31 用户要求：「大奖赛还有机器人队伍，走的也是 gp 但是不加分数」。
      客户端 `PvpStartRequest` 里 `rival_id` / `npc_id` 是两个独立字段
      （dump.cs:481293），`npc_id` 非空就是机器人局。这个标志必须跟着
      token 走到结算 —— `pvpEnd` 的请求体里只有一个 `rival_id`，
      靠它区分不了（机器人局那个字段可能是空串），所以存在会话里。
    """
    tok = uuid.uuid4().hex
    now = time.time()
    with _lock:
        dead = [k for k, v in _SESSIONS.items() if now - v["at"] > _SESSION_TTL]
        for k in dead:
            _SESSIONS.pop(k, None)
        _SESSIONS[tok] = {"rival_id": rival_id, "gp_id": gp_id, "at": now,
                          "is_npc": bool(is_npc)}
    return tok


def _take_session(token):
    with _lock:
        return _SESSIONS.get(token or "")


def _register_battle_token(state, tok):
    """把刚发出去的战斗 token 登记进 `state["_quest_tokens"]`。

    ★★★ 2026-10-24 19:27 日志：竞技场打完点结算，客户端**先**校验 token，
    再发 arenaEnd。反汇编 `BattleApiRequester.<_CheckBattleInterrupted>d__24
    .MoveNext` @0x1DFDB20：

        BattleCheckInterruptedConnection conn = new BattleCheckInterruptedRequest(
            arenaToken, questToken, colosseumToken, ...);
        yield return conn.Execute();
        isValid = conn.responseDto.is_valid;      ; 0x1DFDD54 ldrb w8,[x8,#0x10]
        if (!isValid) _ShowBattleRemovedMessage(); ; 0x1DFDD5C cbz w8,#0x1DFDD90
        onComplete(isValid);

    而 `_DoArenaEnd` @0x1DFE0F4 拿到 isValid == false 就直接
    `onComplete(false)`（0x1DFE2DC -> 0x1DFE2E8 w1=0），**arenaEnd 根本不发**。
    再往上 `BattleManager.<EndBattle>b__0(false)` @0x1EB80F8 打
    `isSuccess == false` + `Debug.Break()` + 回标题。

    ★ 根因：服务端 `/checkInterruptedData` 只认 `state["_quest_tokens"]`
      （questStart 写的那份）。arenaStart / pvpStart / pvpStartGp 的 token
      只进了内存表 `_SESSIONS`，从没登记 —— 于是恒判无效。
    """
    if not isinstance(state, dict) or not tok:
        return
    kt = state.get("_quest_tokens")
    if not isinstance(kt, dict):
        kt = {}
        state["_quest_tokens"] = kt
    kt["battle_" + tok[:8]] = tok


def _consume_battle_token(state, tok):
    """结算完把 token 从 `_SESSIONS` 和 `_quest_tokens` 一起清掉。

    ★ 不清的后果（2026-10-23 实测过的 GP 死循环）：
      token 残留在存档里 -> 下次启动 /checkInterruptedData 判 true
      -> 客户端以为能续战 -> 进 GameScene 重放一场已经结束的战斗。
    """
    if tok:
        with _lock:
            _SESSIONS.pop(tok, None)
    if isinstance(state, dict) and tok:
        kt = state.get("_quest_tokens")
        if isinstance(kt, dict):
            for k in [k for k, v in kt.items() if v == tok]:
                kt.pop(k, None)


def _parse_status(raw):
    """ArenaEnd/PvpEndGp 的 status。客户端可能给 'WIN' 也可能给数字。"""
    if isinstance(raw, bool):
        return "win" if raw else "lose"
    if isinstance(raw, int):
        return {0: "lose", 1: "win", 2: "draw"}.get(raw, "lose")
    s = str(raw or "").strip().lower()
    if s in ("win", "won", "victory", "1", "true"):
        return "win"
    if s in ("draw", "tie", "2"):
        return "draw"
    return "lose"


def _deck_power(deck_cards):
    """PvpDeckCardDto[]（每项 members）→ 队伍战力。

    ★ 2026-11-02 用户报对战记录里「Gp Team Power 0」：这里原来写死 0。
      口径和 `_deck_of()` 的 `power` 保持一致（卡等级之和），
      否则排行榜和对战记录两处会显示不同的数字。
    """
    total = 0
    for dc in deck_cards or []:
        if not isinstance(dc, dict):
            continue
        for m in (dc.get("members") or []):
            if not isinstance(m, dict):
                continue
            try:
                total += int(m.get("level") or 1)
            except (TypeError, ValueError):
                total += 1
    return total


def _record_history(state, box_key, sess, res, before, after, tag):
    """把刚打完的一场写进 state[box_key]（代表战 / 赛季战共用）。

    ★★★ 2026-11-01 用户报「对战记录还是无法显示」。
      数据源 `pvpGetGpHistories` / `pvpGetSeasonHistories` 服务端从未实现 ——
      落到 /api 兜底分支返回裸 `{}`，DTO 的 attacks/defenses 都是 null，
      列表自然永远空（docs/HANDLER_GAPS.md:148/151 记的「裸 {} 最差」）。

    素材在**开战时**存进会话（pvp_start_gp / _pvp_start_common）——
    结算时 `_consume_battle_token` 已经把 _SESSIONS 里的会话 pop 掉，
    那会儿再去取对手数据是取不到的。

    只保留最近 50 场，避免 5 MB 存档无限膨胀。
    """
    hist = sess.get("hist") if isinstance(sess, dict) else None
    if not isinstance(hist, dict):
        return
    box = state.get(box_key)
    if not isinstance(box, dict):
        box = {}
        state[box_key] = box
    attacks = box.get("attacks")
    if not isinstance(attacks, list):
        attacks = []
        box["attacks"] = attacks
    if not isinstance(box.get("defenses"), list):
        box["defenses"] = []

    # WinningStatus（dump.cs:812036）：WIN=0 / LOSE=1 / DRAW=2
    ws = {"win": 0, "lose": 1, "draw": 2}.get(res, 2)
    attacks.insert(0, {
        "time": int(time.time() * 1000),
        "user": {
            "winning_status": ws,
            "user_id": hist.get("my_id") or "",
            "name": hist.get("my_name") or "",
            "rank": int(hist.get("my_rank") or 0),
            # ★ 2026-11-02 实机：只填 rank 时界面仍显示 "-"，客户端历史记录
            #   cell 读的是 **ranking**（PvpHistoryUserInfo 两个 int：
            #   rank 0x14 / ranking 0x18，dump.cs:519100）。两个都填。
            "ranking": int(hist.get("my_rank") or 0),
            "score": int(after),
            "score_diff": int(after) - int(before),
            "deck_cards": hist.get("my_cards") or [],
            "deck_power": _deck_power(hist.get("my_cards") or []),
        },
        "rival_user": {
            "winning_status": ws,
            "name": hist.get("rival_name") or "",
            "rank": int(hist.get("rival_rank") or 0),
            "ranking": int(hist.get("rival_rank") or 0),
            "score": int(hist.get("rival_score") or 0),
            "score_diff": 0,
            "deck_cards": hist.get("rival_cards") or [],
            "deck_power": _deck_power(hist.get("rival_cards") or []),
        },
    })
    del attacks[50:]
    print("[pvp] %s 对战记录 +1（共 %d 场）" % (tag, len(attacks)), flush=True)


def _record_gp_history(state, sess, res, before, after):
    _record_history(state, "_gp_histories", sess, res, before, after, "代表战")


def _record_season_history(state, sess, res, before, after):
    """赛季战（pvpStart/pvpEnd 那条链路）的对战记录。

    ★ 2026-11-01 用户报「已经打了四局为什么没记录」：
      `pvp_end` 只改 season_score / season_battles，**从没写过历史**；
      客户端点「对战记录」发的是 `pvpGetSeasonHistories`（实测日志
      server_v4.log:167），这个 handler 根本没注册，返回裸 {}，
      attacks 为 null -> 列表永远「没有记录」。
    """
    _record_history(state, "_season_histories", sess, res, before, after, "赛季战")


def _histories_out(state, box_key, label):
    """把 state[box_key] 整理成客户端要的形状，两个字段都保证是数组。"""
    box = (state or {}).get(box_key)
    if not isinstance(box, dict):
        box = {}
    attacks = box.get("attacks")
    defenses = box.get("defenses")
    out = {
        "attacks": attacks if isinstance(attacks, list) else [],
        "defenses": defenses if isinstance(defenses, list) else [],
    }
    print("[pvp] %s -> attacks=%d defenses=%d"
          % (label, len(out["attacks"]), len(out["defenses"])), flush=True)
    return out


def pvp_get_gp_histories(state, data):
    """PvpGetGpHistoriesResponseDto —— 大奖赛「对战记录」页。

    DTO（dump.cs:448423）只有两个字段，**都必须是数组**：
        PvpGetGpHistoriesAttacksResponseData[]  attacks
        PvpGetGpHistoriesDefensesResponseData[] defenses
    返回裸 `{}` 时两者都是 null —— 客户端列表永远空（这就是旧行为）。
    """
    return _histories_out(state, "_gp_histories", "pvpGetGpHistories")


def pvp_get_season_histories(state, data):
    """PvpGetSeasonHistoriesResponseDto —— 赛季战「对战记录」页。

    dump.cs:448851 的字段与代表战那份**完全同构**（attacks / defenses，
    每项 time + user + rival_user，user 多一个 user_id）：
        PvpGetSeasonHistoriesAttacksResponseData[]  attacks
        PvpGetSeasonHistoriesDefensesResponseData[] defenses
    """
    return _histories_out(state, "_season_histories", "pvpGetSeasonHistories")


# ------------------------------------------------------------------ 排行榜
#
# ★★★ 2026-11-01 用户报「赛季战 / 代表战排行榜显示『还没有玩家游玩过』」。
#   两个 handler 以前都硬返回空数组 —— 那是「原版 2021 年就关服了、没有真
#   玩家」时期的诚实答案，但现在服务端有 18 份真实存档，空榜就是 bug。
#   这里从 _pool()（已按 mtime 缓存，零额外 IO）按分数现排。

def build_season_ranking(me="", card_idx=None, dress_idx=None, limit=20):
    """PvpGetSeasonRankingListResponseData[]（dump.cs:448990）。"""
    rows = [d for d in _pool("") if int(d.get("season_battles") or 0) > 0]
    rows.sort(key=lambda d: (-int(d.get("season_score") or 0),
                             d.get("user_id") or ""))
    out = []
    for i, d in enumerate(rows[:limit], 1):
        out.append({
            "user_id": d.get("user_id") or "",
            "is_me": (d.get("user_id") or "") == me,
            "ranking": i,
            "score": int(d.get("season_score") or 0),
            "name": d.get("name") or "",
            "honor": {"honor_id": d.get("honor_id") or "", "vtc_rank": 0},
            "rank": int(d.get("rank") or 0),
            "deck_cards": (_group_by_character(d.get("cards") or [],
                                               card_idx or {}, dress_idx or {}, 3)
                           if card_idx else []),
            "deck_power": int(d.get("power") or 0),
        })
    return out


def build_gp_ranking(me="", card_idx=None, dress_idx=None, limit=20):
    """PvpGetGpRankingListResponseData[]（dump.cs:448562）。"""
    rows = [d for d in _pool("") if int(d.get("gp_battles") or 0) > 0]
    rows.sort(key=lambda d: (-int(d.get("gp_score") or 0),
                             d.get("user_id") or ""))
    out = []
    for i, d in enumerate(rows[:limit], 1):
        out.append({
            "user_id": d.get("user_id") or "",
            "is_me": (d.get("user_id") or "") == me,
            "name": d.get("name") or "",
            "honor": {"honor_id": d.get("honor_id") or "", "vtc_rank": 0},
            "group_name": "",
            "ranking": i,
            "score": int(d.get("gp_score") or 0),
            "joined_count": int(d.get("gp_battles") or 0),
            "win_count": int(d.get("gp_win") or 0),
            "lose_count": int(d.get("gp_lose") or 0),
            "defense_count": 0,
            "deck_cards": (_group_by_character(d.get("cards") or [],
                                               card_idx or {}, dress_idx or {},
                                               3) if card_idx else []),
            "deck_power": int(d.get("power") or 0),
        })
    return out


# ------------------------------------------------------------------ handlers

def install(handlers, master_config=None):
    """挂到 RESPONSE_HANDLERS 上。签名与 gap_handlers.install 一致。"""

    # ★ 2026-11-01：_pool 需要 card.spirit_deck_type 过滤不可参赛的卡，
    #   而它的签名里没有 cfg —— 存到模块级供 _spirit_type_index() 用。
    global _MC
    _MC = master_config

    # ★ 同步预热：首次填充要读 12 份 5 MB 存档（实测 ~1.8 s）。
    #   放后台线程会和第一个 openRivals 撞车，两边同时读同一批文件，
    #   反而拖到 2.6 s（实测）。服务端启动本来就要 35 s，这里同步做掉，
    #   之后每个请求都是 4–30 ms。失败不影响功能（请求自己还会再读一遍）。
    try:
        t = time.time()
        players = _pool("")
        print("[pvp] 预热完成：%d 个可匹配玩家，%.0f ms"
              % (len(players), (time.time() - t) * 1000), flush=True)
    except Exception as exc:
        print("[pvp] 预热失败（不影响请求）: %r" % (exc,), flush=True)

    def arena_get_rivals(state, data):
        """ArenaGetRivalsResponseDto { rivals[], is_maintenance, weak_characters[], term }"""
        t0 = time.time()
        cfg = _cfg(master_config)
        t1 = time.time()
        card_idx = _card_index(cfg)
        t2 = time.time()
        want = 3
        if isinstance(data, dict):
            try:
                want = max(1, min(10, int(data.get("size") or 3)))
            except (TypeError, ValueError):
                want = 3

        pool = _pool(_self_uid(state))
        t3 = time.time()
        # 战力接近的优先，但顺序固定（避免列表乱跳）
        pool.sort(key=lambda d: (-int(d["power"]), d["user_id"]))
        now = int(time.time() * 1000)
        out = [_arena_rival_dto(d, card_idx) for d in pool[:want]]
        print("[pvp] arenaGetRivals size=%d -> %d 个真人对手%s"
              % (want, len(out), "".join(" / %s" % r["name"] for r in out)), flush=True)
        print("[pvp]   timing: cfg=%.1f idx=%.1f pool=%.1f build=%.1f | cache=%d"
              % ((t1 - t0) * 1000, (t2 - t1) * 1000, (t3 - t2) * 1000,
                 (time.time() - t3) * 1000, len(_DECK_CACHE)), flush=True)
        return {
            "rivals": out,
            "is_maintenance": False,
            "weak_characters": [],
            "term": {"start": now, "end": PERMANENT_END},
        }

    def arena_start(state, data):
        """ArenaStartResponseDto —— 下发对手的真实卡组。"""
        cfg = _cfg(master_config)
        card_idx = _card_index(cfg)
        # ★ 2026-10-24：_battle_card 需要 dress 表才能拼 BODY+HAIR+FACE
        dress_idx = _dress_index(cfg)
        rival_id = (data or {}).get("rival_id") or ""
        deck_name = (data or {}).get("deck_name") or "DECK1"

        me = _self_uid(state)
        # ★★★ 2026-10-24 用户规则：竞技场算**基础编队 4v4**。
        #
        #   `_extract_deck` 优先读 `userSpiritDeck`（PVP 编队，最多 3 个角色），
        #   所以 arenaStart 一直只发 3 张 —— 实测 deck_cards 是
        #   miy / mat / non，而 DECK1 里明明是 tum / wak / sio / yui / tum。
        #   改用 userDeck 的 main，按角色去重后取 4 个。
        # ★★★ 2026-11-21 用户要求：**三套战斗数组封闭，互不串用**。
        #   4v4（第 1 特训场）只用普通编队 userDeck（DECK_MEMBER_MAX_NUM=4），
        #   不再回退到 3v3 的 userSpiritDeck —— 之前那个 fallback 会让
        #   没编主线队伍的玩家拿 3 角色 PVP 编队打 4v4。
        #   没有编队就是空，由玩家自己编（服务端不代补）。
        mine_cards = _extract_plain_deck(state, deck_name)
        mine_cards = _front_four(mine_cards, 4)
        pool = _pool(me)                # ★ 只调一次（每次都会扫 12 份存档的 mtime）

        rival = None
        for x in pool:
            if x["user_id"] == rival_id:
                rival = x
                break
        if rival is None:
            # rival_id 对不上（客户端可能带旧 id）→ 取池里第一个
            rival = pool[0] if pool else None

        token = _new_session(rival["user_id"] if rival else rival_id)
        _register_battle_token(state, token)
        # ★ 2026-11-01：结算要用**同一套编队**还原出场角色。
        #   arenaEnd 的请求体里只有 status/token，没有 deck_name，
        #   不存的话结算页只能靠猜（猜错就是别的角色的好感度）。
        _sess = _take_session(token)
        if isinstance(_sess, dict):
            _sess["deck_name"] = deck_name
        print("[pvp] arenaStart rival=%s deck=%s" % (rival_id, deck_name), flush=True)

        # ★ 2026-11-20 用户拍板 B：特训场（arena）开战即扣 1 BP。
        #   官方语义和体力一样 —— 开战即消耗，中途退出不返还。
        #   arenaStart 原来在 main.py 的 _READ_ONLY_RESPONDERS（不动存档），
        #   这里开始写 state，已同步把它从白名单移除。
        ub = state.get("userBase")
        if not isinstance(ub, dict):
            ub = {}
            state["userBase"] = ub
        bp = ub.get("bp")
        if not isinstance(bp, dict):
            bp = {"current": 0, "max": 99, "min": 0,
                  "last_decreased": 0, "last_recovered": 0}
            ub["bp"] = bp
        bp["current"] = max(0, int(bp.get("current") or 0) - 1)
        bp["last_decreased"] = int(time.time() * 1000)
        print("[pvp] arenaStart 扣 BP 1 -> %d/%d"
              % (bp["current"], int(bp.get("max") or 99)), flush=True)

        return {
            "token": token,
            "rival_id": rival["user_id"] if rival else rival_id,
            # ★★★ 2026-11-02：直接复用**任务战斗**的 deck_cards 构建器。
            #
            #   用户说明第1特训场用主线队伍，而主线队伍的战斗数据在任务里
            #   （questStart）是正常的（技能 4 个、卡面正常）。竞技场自己
            #   用 _battle_card（PVP 格式：dress_id / 基础参数 / partner_skill=null）
            #   生成，客户端 ArenaStartHelper 与任务同源，于是表现为
            #   「我方卡面空白 + 技能只剩攻击」。
            #
            #   battle_quest.deck_cards_from_user_deck 是任务战斗在用的函数，
            #   这里原样复用，保证两边字节级一致。
            "deck_cards": _arena_deck_cards(state, cfg, deck_name,
                                            card_idx, mine_cards),
            "operator_id": "",
            # 敌方同样按角色去重取 4 个（池里有 5 张卡只用 4 个角色的情况）
            # ★ 2026-11-02：和对手列表同源，用 arena_plain_cards（不过滤
            #   spirit_deck_type 的主线编队），否则战斗里敌方只有 3 人。
            "rival_cards": [_battle_card(e, card_idx, dress_idx)
                            for e in _front_four(
                                (rival.get("arena_plain_cards")
                                 or rival.get("plain_cards")
                                 or rival["cards"])
                                if rival else [], 4)],
            "stage_model": _stage_by_type(cfg, "ARENA", "koutei02"),
            "default_ai": _default_ai(),
            # ★★★ 2026-11-01 用户报「战斗准备界面不加载我方卡组」。
            #   这里原来是 `[]`，而 JsonUtility 会把它反序列化成 **null** ——
            #   `pvp_start` 的同一字段上有过实测结论（见 _pvp_start_common）：
            #       BattleWaveAnimation._PlayNormalWaveAnimation 按下标取站位，
            #       空数组 -> IndexOutOfRangeException。
            #   照 pvpStartGp 的做法发 5 个零位（不是 0 个、也不是 1 个）。
            "character_position_list": [
                {"position": {"x": 0.0, "y": 0.0, "z": 0.0},
                 "angle": {"x": 0.0, "y": 0.0, "z": 0.0}}
                for _ in range(5)
            ],
            "weak_characters": [],
            "opponent_type": 1,
        }

    def arena_end(state, data):
        """ArenaEndResponseDto —— 结算。★ 会写 state，不要加进只读白名单。

        ★ 两个必须守住的约束（第一版都踩了，上机可见）：
        ① `grade.before` / `grade.after` 是**两个不同时刻**。
           第一版两边都填了加分后的 point，客户端于是显示
           「距晋升：还需 -27 胜」（= grade_2.point 3 - 30）。
        ② `grade_id` 必须由 point 反查（`_grade_at`），不能写死 grade_1
           —— 否则 RANK 显示恒为 RANK1，跟 point 对不上。
        """
        d = data or {}
        res = _parse_status(d.get("status"))
        # ★ 2026-11-01：**先**取会话再销毁 —— 编队名存在里面（见 arena_start）。
        #   `_consume_battle_token` 会把 token 从 _SESSIONS 删掉，顺序不能反。
        sess = _take_session(d.get("token")) or {}
        _consume_battle_token(state, d.get("token"))
        cfg = _cfg(master_config)

        ub = state.get("userBase") if isinstance(state, dict) else None
        if not isinstance(ub, dict):
            ub = {}
            state["userBase"] = ub

        before_total = int(ub.get("arena_point") or 0)
        before_grade = _grade_at(cfg, before_total)
        before_id = str(before_grade.get("grade_id") or "grade_1")
        # ★★★ 2026-11-01 用户报「晋升条件从 3 变成 7，应该是减的」。
        #
        #   根因：客户端算的是 **`nextGrade.need_point - point`**，
        #   也就是说它把 `point` 当**段位内点数**用，不是累计点数。
        #   实测对照（master grade 表 need_point：g1=0 g2=3 g3=10 g4=15）：
        #     grade_1 + point=2  -> 3 - 2 = 1   （用户当时看到「还需 1 胜」✅）
        #     grade_2 + point=3  -> 10 - 3 = 7  （用户现在看到 7 ❌ 实际应该是 0）
        #   所以下发给客户端的必须是 `累计 - 本段起点`：
        #     grade_2、累计 3 分 -> 0 -> 显示 10（刚升段，从头开始）
        #     grade_2、累计 4 分 -> 1 -> 显示 9（递减 ✅）
        # ★★★ 2026-11-02：结算页「距晋升：还需 10 胜」错误的根因 ——
        #   客户端 WIN 页（ArenaUserResultContent.SetUp 0x17FFE04）用
        #   ArenaGradePointInfo{current(0x10), min(0x14), max(0x18)}：
        #       gauge  = (current - min) / (max - min)
        #       「还需」= max - current
        #   其中 min/max 是 grade 表的**累计**阈值（grade_2=3、grade_3=13）。
        #   以前这里发段内值（3）→ 13-3=10；改发**累计值**（6）→ 13-6=7，
        #   与主页「还需 7 胜」一致。
        #   （arenaGetInfo 的 point 仍发段内值 —— 主页那套公式是对的，别动。）
        before_point = before_total

        win = int(ub.get("arena_win") or 0)
        lose = int(ub.get("arena_lose") or 0)
        # ★★★ 2026-11-02 用户报「第一特训场『再赢 N 场劲敌出现』的数字没做好」。
        #   客户端 `ArenaTopDisplay` 直接读 `ArenaGetInfoResponseDto.rival_required_count`
        #   （dump.cs:439xxx，字段 0x50），而 arenaGetInfo 之前**写死 3**，
        #   所以赢多少场都显示「再赢 3 场」。
        #   这里新增存档字段 `arena_streak`：胜 +1、负清零、平局不变。
        #   阈值 3 见 ARENA_RIVAL_REQUIRED_STREAK。
        streak = int(ub.get("arena_streak") or 0)
        # ★ 每胜 +1 分（grade_2 阈值 3 → 3 胜升 RANK2），负 -1 不跌破本段底线。
        #   ★ 2026-11-01：内部一律用**累计**点数（before_total/after_total），
        #   只在 return 时换算成段位内点数给客户端（见上面的长注释）。
        lo = int(before_grade.get("point") or 0)
        if res == "win":
            after_total = before_total + 1
            win += 1
            streak += 1
        elif res == "lose":
            after_total = max(lo, before_total - 1)
            lose += 1
            streak = 0
        else:
            after_total = before_total
        after_grade = _grade_at(cfg, after_total)
        after_id = str(after_grade.get("grade_id") or before_id)
        after_point = after_total   # 累计值（见 before_point 上面的长注释）

        ub["arena_point"] = after_total
        ub["arena_win"] = win
        ub["arena_lose"] = lose
        ub["arena_streak"] = streak

        promoted = after_id != before_id
        print("[pvp] arenaEnd status=%r -> %s  %s(%d) -> %s(%d)%s"
              % (d.get("status"), res, before_id, before_point,
                 after_id, after_point, "  ★PROMOTED" if promoted else ""),
              flush=True)

        # ★★★ 2026-11-01 用户报「结算第二页角色全是 Lv.--- 剪影」。
        #
        #   `ArenaEndCharacterResponseData`（dump.cs:437900）：
        #       string character_id;
        #       ArenaEndCharacterIntimacyResponseData intimacy;
        #           { before, after, before_level, after_level }
        #   和 `PvpEndCharactersResponseData` **完全同构**，所以直接照 pvp_end
        #   的做法填即可。JsonUtility 会把 `[]` 反序列化成 null，客户端于是
        #   保留 prefab 里的剪影占位 —— 这就是那四张 Lv.--- 空头像的来源。
        #
        #   编队名由 arena_start 存进会话（第1特训场是 DECK1 = 主线编队 4v4）。
        _irows = ((cfg.get("intimacy_exp") or {}).get("data") or [])
        _cap_level = max((int(r.get("level") or 0) for r in _irows), default=20)
        _cap_exp = max((int(r.get("exp") or 0) for r in _irows), default=2400)
        chars = []
        seen_ch = set()
        _deck_name = sess.get("deck_name") or "DECK1"
        _cards = _extract_plain_deck(state, _deck_name) or []
        _ucs = ((state or {}).get("userCharacter") or {}).get("characters") or []
        _uc_by_id = {u.get("character_id"): u for u in _ucs if isinstance(u, dict)}
        for _c in _front_four(_cards, 4):
            _ch = (_c.get("card_id") or "")[:3]
            if not _ch or _ch in seen_ch:
                continue
            seen_ch.add(_ch)
            _it = (_uc_by_id.get(_ch) or {}).get("intimacy") or {}
            _lv = int(_it.get("level") or 1)
            _exp = int(_it.get("exp") or 0)
            # 同 pvp_end：intimacy_exp 只有 0..20，模板存档里的 81 会越界。
            _imax = int(_it.get("max") or 0)
            if _imax > 0 and _exp > _imax:
                _exp = _imax
            if _lv > _cap_level:
                _lv = _cap_level
                _exp = _cap_exp
            chars.append({
                "character_id": _ch,
                "intimacy": {"before": _exp, "after": _exp,
                             "before_level": _lv, "after_level": _lv},
            })
        print("[pvp] arenaEnd characters=%d（编队 %s）"
              % (len(chars), _deck_name), flush=True)

        # ★★★ 2026-11-01 用户报「结算页剪影还在」。
        #   结算页有**两排**槽位：一排角色（character）、一排卡（card）。
        #   上面只填了 character，card 仍是 `[]` → JsonUtility 反序列化成
        #   null → 那一排保留 prefab 剪影。
        #   `ArenaEndCardResponseData`（dump.cs:437930）只有两个字段：
        #       string user_card_id;  ArenaEndCardExpResponseData exp{before,after}
        #   卡经验这一场不涨（服务端不算卡经验），所以 before == after。
        cards_out = []
        for _c in _front_four(_cards, 4):
            _ucid = _c.get("user_card_id") or ""
            if not _ucid:
                continue
            _ce = int(_c.get("exp") or 0)
            cards_out.append({"user_card_id": _ucid,
                              "exp": {"before": _ce, "after": _ce}})
        print("[pvp] arenaEnd cards=%d" % len(cards_out), flush=True)

        # ★ sub_condition 保持 None —— 第一版给 None 上机正常，
        #   给 dict 会让客户端走「有副条件」分支，没验证过。
        return {
            "user": {
                "exp": {"before": 0, "after": 0},
                "grade": {"before": {"grade_id": before_id, "point": before_point,
                                     "sub_condition": None},
                          "after": {"grade_id": after_id, "point": after_point,
                                    "sub_condition": None}},
            },
            "card": cards_out,
            "character": chars,
            "promotion_rewards": None,
            "battle_rewards": None,
            "rival": None,
            "rival_status": 4,       # SupporterStatus.BOT
            "operator_info": [],
        }

    def pvp_get_rivals(state, data):
        """PvpGetRivalsResponseDto { rivals[] } —— **正式战**（真人）对手列表。

        ★ 2026-10-31 用户澄清：大奖赛页面有「模拟战 / 正式战」切换键。
          正式战 = 真人，走 `pvpStart` -> `pvpEnd`（加减 gp_score），
          编组用 GP 编组。所以这里也必须取 `defense_gp`，
          否则列表展示的阵容和实际开战用的阵容是两套（用户报过的
          「大奖赛的敌对阵容错误」）。
        """
        cfg = _cfg(master_config)
        card_idx = _card_index(cfg)
        pool = _pool(_self_uid(state), gp=True)
        pool.sort(key=lambda d: (-int(d["power"]), d["user_id"]))
        dress_idx = _dress_index(cfg)
        # ★ 2026-10-24：3 -> 5，池子里有 14 个有编成的玩家，不该只给 3 行。
        out = [_pvp_rival_dto(d, card_idx, dress_idx) for d in pool[:5]]
        print("[pvp] pvpGetRivals -> %d 个真人对手%s"
              % (len(out), "".join(" / %s" % r["name"] for r in out)), flush=True)
        return {"rivals": out}

    def pvp_get_simulation_rivals(state, data):
        """PvpGetSimulationRivalsResponseDto { PvpGetSimulationRivalsRivalsResponseData[] rivals; }

        ★ 2026-10-24 实测：**这个 handler 以前不存在**，客户端拿到空桩 `{}`，
        `rivals` 反序列化成 null，回调第一句就炸：

            NullReferenceException
              at Home.Pvp.PvpRivalContent.<GetRivalList>b__37_0
                 (Melo.Api.PvpGetSimulationRivalsResponseDto dto)
              at Network.AbstractMeloApiConnection`1+ConnectionSuccess[T].Invoke

        触发路径：大奖赛 → 代表战（PvpSettingDisplay）→ 模拟战对手列表。
        **它和 pvpGetRivals 是两个不同的接口** —— 后者是真人对战池
        （PvpGetRivalsRivalsResponseData，17 个字段），前者是模拟战
        （PvpGetSimulationRivalsRivalsResponseData，只有 3 个字段：
         rival_id / deck_cards / deck_power）。

        对手直接复用 `_pool()`（user_index + profiles 里所有有编成的玩家），
        和真人对战用的是同一批人，只是字段少。
        """
        cfg = _cfg(master_config)
        card_idx = _card_index(cfg)
        dress_idx = _dress_index(cfg)
        # ★ 2026-10-31：大奖赛模拟战用**对手的 GP 编组**（defense_gp），
        #   和 PVP 编组是两套独立编组。
        pool = _pool(_self_uid(state), gp=True)
        pool.sort(key=lambda d: (-int(d["power"]), d["user_id"]))
        # ★★★ 2026-10-24 用户反馈「第一特训场的对手还是 3 人，补齐对手人数和阵容」。
        #
        #   ① 人数：原来固定 pool[:3]，池子里其实有 14 个有编成的玩家。
        #      客户端对手列表不止 3 行，这里给前 5 个（战力降序，够填满列表）。
        #   ② 阵容：`PvpGetSimulationRivalsRivalsResponseData.deck_cards`
        #      是 **PvpDeckCardDto[]**（dump.cs:449042），元素只有 `members`。
        #      原来发扁平 PvpCardDto[] → 每项 members 为 null（用户看到的
        #      「对手阵容不全」）。按 4v4 发前 4 个角色。
        # ★★★ 2026-10-31 用户反馈「界面对手卡组是残缺的，全部」。
        #
        #   原来这里发的是 `[{"members": [_pvp_card(e, ...)]} for e in _front_four(...)]`
        #   —— `_front_four` 每个角色只取**一张**卡，所以每个
        #   PvpDeckCardDto.members 只有 1 项，客户端画出来就是每个角色一个空位。
        #
        #   正确做法和 pvpStartGp 一样，用 `_group_by_character`：
        #   一个 deck_cards 元素 = 一个角色，members 里是 FRONT/BACK/ASSIST
        #   三张（4v4 特训场最多 4 个角色）。
        # ★ 2026-10-31 用户澄清：「三个位置，6个框，全显示，角色只上 3 个」
        #   —— `deck_cards` 固定 3 个角色，每个角色带 FRONT/BACK 填满 6 个框。
        out = [{
            "rival_id": d["user_id"],
            "deck_cards": _group_by_character(
                (d["cards"] or []) + (d.get("plain_cards") or []),
                card_idx, dress_idx, max_chars=3),
            "deck_power": int(d["power"]),
        } for d in pool[:5]]
        print("[pvp] pvpGetSimulationRivals -> %d 个模拟对手（各 %s 角色 / %s 张）"
              % (len(out), [len(x["deck_cards"]) for x in out],
                 [sum(len(c["members"]) for c in x["deck_cards"]) for x in out]),
              flush=True)
        return {"rivals": out}

    def pvp_start_gp(state, data):
        """PvpStartGpResponseDto —— 下发对手的真实卡组。"""
        cfg = _cfg(master_config)
        card_idx = _card_index(cfg)
        dress_idx = _dress_index(cfg)
        d = data or {}
        gp_id = d.get("gp_id") or "gp_local_01"
        rival_id = d.get("rival_id") or ""

        me = _self_uid(state)
        # ★ 2026-10-31：大奖赛用 GP 独立编组（defense_gp），不是 PVP 的 current。
        mine = _extract_deck(state, "defense_gp")
        pool = _pool(me, gp=True)
        pool.sort(key=lambda x: (-int(x["power"]), x["user_id"]))
        rival = None
        for x in pool:
            if x["user_id"] == rival_id:
                rival = x
                break
        if rival is None:
            rival = pool[0] if pool else None

        # ★ 2026-11-01：编组只算一次，响应和「对战记录」共用同一份。
        _my_deck = _group_by_character(
            mine["cards"] if mine else [], card_idx, dress_idx, max_chars=3)
        _rival_deck = _group_by_character(
            rival["cards"] if rival else [], card_idx, dress_idx, max_chars=3)

        token = _new_session(rival["user_id"] if rival else rival_id, gp_id)
        _register_battle_token(state, token)
        # ★★★ 2026-11-01 用户报「对战记录无法显示」。
        #
        #   根因：`pvpGetGpHistories` 服务端**根本没有实现**，落到 /api 的
        #   兜底分支返回裸 `{}` —— DTO 的 attacks/defenses 都是 null，
        #   客户端列表自然永远空（docs/HANDLER_GAPS.md:148 早就记了「裸 {} 最差」）。
        #
        #   结算时 `_consume_battle_token` 会把 _SESSIONS 里的会话 pop 掉，
        #   那时对手数据已经拿不到了，所以**开战就**把写历史所需的素材
        #   存进会话，由 pvp_end_gp 取出来落进 state["_gp_histories"]。
        _sess = _take_session(token)
        if isinstance(_sess, dict):
            _ub0 = state.get("userBase") or {}
            _sess["hist"] = {
                "rival_name": (rival or {}).get("name") or "",
                "rival_rank": (_rank_in_pool((rival or {}).get("user_id"),
                                             "gp_score")
                               or int((rival or {}).get("rank") or 0)),
                "rival_score": int((rival or {}).get("gp_score") or 0),
                "rival_cards": _rival_deck,
                "my_id": me,
                "my_name": _ub0.get("name") or "",
                "my_rank": (_rank_in_pool(me, "gp_score")
                            or int(_ub0.get("rank") or 0)),
                "my_cards": _my_deck,
            }
        print("[pvp] pvpStartGp gp=%s rival=%s" % (gp_id, rival_id), flush=True)

        return {
            "gp_id": gp_id,
            "token": token,
            "honor": {"honor_id": "", "vtc_rank": 0},
            "score": 0,
            "joined_count": 1,
            "rival_id": rival["user_id"] if rival else rival_id,
            "rival_name": rival["name"] if rival else "",
            "rival_honor": {"honor_id": (rival or {}).get("honor_id") or "", "vtc_rank": 0},
            "rival_score": 0,
            "rival_joined_count": 1,
            # ★★ `deck_cards` / `rival_cards` 的元素是 PvpDeckCardDto，**不是** PvpCardDto。
            #    PvpDeckCardDto 只有一个字段 `members: PvpCardDto[]`（dump.cs:454729）。
            #    给扁平 PvpCardDto 时 members 解析成 null，于是
            #      PVPStartHelper.CreateCharacterData(deckCards, specialRules, isEnemy)
            #    遍历 members 直接 NRE，pvpStartGp 的回调整条中断 —— 表现就是
            #    「点开始对战 → 卡在 HITOMI GRAND PRIX 徽章画面」。
            # ★★★ 2026-10-24 用户规则：大奖赛 9 卡位 = 3 角色 × 3 站位
            #   （FRONT/BACK 是战斗位的两张，可技能换人；ASSIST 是辅助）。
            #   一个 PvpDeckCardDto = 一个角色，members 里是他在各站位的卡。
            "deck_cards": _my_deck,
            "rival_cards": _rival_deck,
            "stage_model": _stage_by_type(cfg, "PVP_GP", "bg_pvpstage_05"),
            "default_ai": _default_ai(),
            # ★ 不能是空数组：Game.BattleWave._StartWaveBattle -> PlayWaveAnimation
            #   -> BattleWaveAnimation._PlayNormalWaveAnimation 按下标取这个列表里的
            #   站位，空数组直接 IndexOutOfRangeException，战斗循环当场中断
            #   （2026-10-23 实测：pvpStartGp 成功后卡在这里）。
            #   arena 那条路不用这个字段，所以之前一直是 []。
            "character_position_list": [
                {"position": {"x": 0.0, "y": 0.0, "z": 0.0},
                 "angle": {"x": 0.0, "y": 0.0, "z": 0.0}}
                for _ in range(5)
            ],
            "rival_rank": int((rival or {}).get("rank") or 0),
            "special_rules": [],
        }

    def pvp_end_gp(state, data):
        """PvpEndGpResponseDto —— 结算。★ 会写 state，不要加进只读白名单。"""
        d = data or {}
        res = _parse_status(d.get("status"))
        # ★ 2026-11-01：**先**取会话 —— _consume_battle_token 会把它 pop 掉，
        #   而「对战记录」要用的对手素材就存在里面（见 pvp_start_gp）。
        _sess = _take_session(d.get("token"))
        _consume_battle_token(state, d.get("token"))
        print("[pvp] pvpEndGp status=%r -> %s" % (d.get("status"), res), flush=True)

        ub = state.get("userBase") if isinstance(state, dict) else None
        if not isinstance(ub, dict):
            ub = {}
            state["userBase"] = ub
        # 规则常量与 gap_handlers.pvp_get_gp 保持同一套。
        # ★ 2026-10-24 用户要求「出击次数改为不限次」：BATTLE_LIMIT 5 -> 999，
        #   必须和 gap_handlers.GP_BATTLE_LIMIT 同值 —— 那边只影响界面显示，
        #   这里才真正决定 gp_end（整个 GP 是否收尾）。
        #   LOSE_LIMIT=3 是 GP 的玩法规则（三败淘汰），不属于「出击次数」，保留。
        # ★ 2026-10-31：LOSE_SCORE 20 -> 30，和界面上「败北时：-30」一致
        #   （`_pvp_rival_dto` 的 estimated_lost_score 也是 -30）。
        BATTLE_LIMIT, LOSE_LIMIT, WIN_SCORE, LOSE_SCORE = 999, 3, 50, 30

        before = int(ub.get("gp_score") or 0)
        after = before + (WIN_SCORE if res == "win" else -LOSE_SCORE if res == "lose" else 0)
        after = max(0, after)
        ub["gp_score"] = after

        wc = int(ub.get("gp_win") or 0) + (1 if res == "win" else 0)
        lc = int(ub.get("gp_lose") or 0) + (1 if res == "lose" else 0)
        bc = int(ub.get("gp_battles") or 0) + 1
        ub["gp_win"] = wc
        ub["gp_lose"] = lc
        ub["gp_battles"] = bc

        # 3 败淘汰，或当日 5 战用尽 —— 客户端据此收尾整个 GP
        gp_end = (lc >= LOSE_LIMIT) or (bc >= BATTLE_LIMIT)
        print("[pvp] gp progress win=%d lose=%d battles=%d end=%s"
              % (wc, lc, bc, gp_end), flush=True)

        # ★ 2026-11-01：写「对战记录」（pvpGetGpHistories 的数据源）。
        _record_gp_history(state, _sess, res, before, after)

        # ★★★ 2026-10-31：`win_count_rewards` 原来固定 None。
        #
        #   `PvpEndGpResponseDto.win_count_rewards` 是 **RewardDto**（不是数组）。
        #   反汇编 BattleResultDisplayBase.ctor(PvpEndGpResponseDto) @0x1973C30：
        #       0x01973D04  ldr x8, [x19, #0x40]   ; dto.win_count_rewards
        #       0x01973D0C  str x8, [x20, #0xb0]   ; this.winReward = 它
        #   结算页用它渲染连胜奖励。给 null 时 `this.winReward` 是 null，
        #   整个奖励条不出现 —— 用户实测「结算没有动画」。
        #   奖励档位必须和 gap_handlers.pvp_get_gp 的 win_count_rewards 表一致
        #   （那边是界面显示，这里是结算下发），否则界面说有的奖励打完拿不到。
        _WIN_REWARDS = {1: ("crystal-cmn-s", 1),
                        3: ("crystal-cmn-m", 2),
                        5: ("crystal-cmn-l", 3)}
        _wc_reward = None
        if wc in _WIN_REWARDS:
            import gap_handlers as _gh
            _wc_reward = _gh._reward(*_WIN_REWARDS[wc])

        return {
            "before_score": before,
            "after_score": after,
            "score_bonuses": [],
            # 同上：RANK 位表示已打场次（bc 是本场之后的累计出战数）
            "before_ranking": max(0, bc - 1),
            "after_ranking": bc,
            "is_ace": False,
            "honor_resource_id": "",
            "after_gp_end": gp_end,
            "win_count": wc,
            "win_count_rewards": _wc_reward,
        }

    def pvp_end(state, data):
        """PvpEndResponseDto —— 普通 PVP（第 1 特训场）战斗结算。

        ★★★ 2026-10-25：这个接口**之前根本没注册**。客户端打完战斗调
        `pvpEnd` 只拿到空桩 `{}`，于是 `PvpEndResponseDto.user` 是 null，
        客户端 `Network.BattleEndUserInfo..ctor(PvpEndUserResponseData data)`
        直接 NRE —— 战斗卡在 LOADING 后退回标题。

        字段来自 dump.cs TypeDefIndex 10277：
            int before_score / after_score / before_ranking / after_ranking
                / before_best_ranking
            PvpEndBestRankingRewardsResponseData[] best_ranking_rewards
            PvpEndUserResponseData user            <- 必须非 null
            RewardDto luna_rewards / battle_rewards
            PvpEndCharactersResponseData[] characters
            bool after_period_end
        PvpEndUserResponseData(10280) 只有一个 `exp`，
        PvpEndUserExpResponseData(10281) 是 `{before, after}` 两个 int。
        """
        d = data or {}
        res = _parse_status(d.get("status"))
        # ★ 2026-10-31：**先取会话再销毁** —— 机器人标志存在会话里
        #   （`pvpStart` 时按 npc_id 写入，见 _new_session 的 docstring）。
        #   `_consume_battle_token` 会把 token 从 _SESSIONS 删掉，所以顺序不能反。
        sess = _take_session(d.get("token")) or {}
        is_npc = bool(sess.get("is_npc"))
        _consume_battle_token(state, d.get("token"))
        cfg = _cfg(master_config)
        print("[pvp] pvpEnd status=%r -> %s  npc=%s"
              % (d.get("status"), res, is_npc), flush=True)

        ub = state.get("userBase") if isinstance(state, dict) else None
        if not isinstance(ub, dict):
            ub = {}
            state["userBase"] = ub

        # ★★★ 2026-10-31 用户要求：「大奖赛赛季战初始分数改成 200 分，
        #   通过战斗进行加减」。
        #
        #   先纠正归属 —— 反汇编证明**这条路就是大奖赛**：
        #     `PvpSettingDisplay.<_ExecuteBattle>d__59.MoveNext` @0x16115C0
        #     只 new 了两个连接：
        #       0x01611930  bl  Network.PVPStartTrialConnection..ctor
        #       0x01611A18  bl  Network.PVPStartConnection..ctor
        #     没有 PVPStartGpConnection（那个在 GoMatchingGp d__64 里）。
        #     `DoBattleEnd` @0x1DFC3DC 的跳转表按 BattleSituationInfo.battleType
        #     分流：PVP=9 -> _DoPvpEnd / PVP_GP=10 -> _DoPvpGpEnd。
        #     所以这个页面的「对战」= BattleType.PVP(9) = 走 `pvpEnd`。
        #
        #   而界面上的分数是 `pvpGetGp` 下发的 `score`，读的是
        #   `userBase.gp_score`。原来这里写 `userBase.pvp_score` ——
        #   **没有任何 handler 读它**，打完分数原地不动，等于白写。
        #   所以分数与胜负场次全部改写到 GP 那一组键。
        #
        #   初始值判定用 `is not None`：从没打过 = 存档里没这个键 = 200；
        #   打到 0 分 = 键存在值 0 = 保持 0（不能又跳回 200）。
        # ★★★ 2026-10-31 用户报「我在赛季战中打的记录在代表战中显示了」。
        #
        #   根因：这条路是**赛季战**（PvpSettingDisplay 的「对战」按钮 ->
        #   PVPStartConnection -> BattleType.PVP(9) -> pvpEnd），而代表战走的是
        #   另一条（「匹配」按钮 -> GoMatchingGp -> PVPStartGpConnection ->
        #   BattleType.PVP_GP(10) -> pvpEndGp）。
        #
        #   原来这里和 pvp_end_gp 写的是**同一组** userBase.gp_*，
        #   于是赛季战的战绩直接显示到了代表战界面上。
        #   现在两边独立：
        #       赛季战 -> season_score / season_win / season_lose / season_battles
        #       代表战 -> gp_score     / gp_win     / gp_lose     / gp_battles
        import gap_handlers as _gh
        _gs_raw = ub.get("season_score")
        before = int(_gs_raw) if _gs_raw is not None else _gh.GP_INITIAL_SCORE
        # 结算页的 RANK 也按「已打场次」下发（用户说明），记下打之前/之后的场次。
        _battles_before = int(ub.get("season_battles") or 0)
        if is_npc:
            # ★ 机器人局完全不动分数和胜负场次 —— 连 season_battles 都不加，
            #   否则胜场奖励和 3 败淘汰的计数会被练习局污染。
            after = before
            print("[pvp] 赛季战·机器人局：分数保持 %d（不加不减）" % before, flush=True)
        else:
            # 扣分 20 -> 30：客户端对手卡上写的是「败北时：-30」
            # （_pvp_rival_dto 的 estimated_lost_score），两边必须一致。
            after = before + (50 if res == "win" else -30 if res == "lose" else 0)
            after = max(0, after)
            ub["season_score"] = after
            if res == "win":
                ub["season_win"] = int(ub.get("season_win") or 0) + 1
            elif res == "lose":
                ub["season_lose"] = int(ub.get("season_lose") or 0) + 1
            ub["season_battles"] = int(ub.get("season_battles") or 0) + 1
            print("[pvp] season score %d -> %d  (win=%d lose=%d battles=%d)"
                  % (before, after, int(ub.get("season_win") or 0),
                     int(ub.get("season_lose") or 0),
                     int(ub.get("season_battles") or 0)),
                  flush=True)

        # ★★★ 2026-11-01 用户报「已经打了四局为什么没记录」。
        #   这里从来没写过历史，客户端点「对战记录」发 `pvpGetSeasonHistories`
        #   只拿到裸 {}，attacks 为 null -> 永远显示「没有记录」。
        #   机器人局不记录（和分数/场次的规则一致，练习局不进战绩）。
        if not is_npc:
            _record_season_history(state, sess, res, before, after)

        # ★★★ 2026-10-31：`characters` 不能是空数组。
        #
        #   反汇编 BattleResultDisplayBase.ctor(PvpEndResponseDto) @0x19736DC：
        #       0x01973900  ldr x8, [x21, #0x40]   ; dto.characters
        #       0x01973904  cbz x8, #0x1973c20     ; ★ null 直接跳过整段角色处理
        #       0x0197391C  ldr w9, [x8, #0x18]    ; characters.Length
        #   循环体里对每个元素调 `BattleEndMemberInfo..ctor`（0x187C3D4）。
        #
        #   JsonUtility 会把 `[]` 反序列化成 null（这些 DTO 都实现
        #   ISerializationCallbackReceiver，本文件顶部的注释也记着这条），
        #   所以空数组 == 一个角色都没有 → 结算页保留 prefab 里的**剪影**占位。
        #   用户 2026-10-31 实测：「页面使用的角色头像也是剪影」。
        #
        #   这里按本场出场角色（PVP 编组按角色去重）补上好感度前后值。
        # ★★★ 2026-10-31 用户报「战斗流程没法正常结束」。客户端栈：
        #     ArgumentOutOfRangeException
        #       CharacterExpDefine.GetLevelMinMax(int level)
        #       BattleEndExpInfo.CreateCharacterIntimacy(intimacy, intimacyLevel)
        #       BattleEndMemberInfo..ctor(PvpEndCharactersResponseData)
        #       PVPEndInfo..ctor(PvpEndResponseDto, ...)
        #   根因：**模板存档把「亲和度(affinity)」的数据写进了「好感度(intimacy)」**。
        #     intimacy_exp 表只有 level 0..20（21 行，满级 exp=2400）
        #     affinity_exp 表是 0..81（82 行，level 81 的 exp 正好是 897827）
        #   存档里 intimacy.level=81 / exp=9999999 是 affinity 的形状，
        #   客户端拿 81 去查 intimacy_exp → 直接越界。
        #   这里把等级/经验都夹到 intimacy_exp 的真实上限再发。
        _irows = ((cfg.get("intimacy_exp") or {}).get("data") or [])
        _cap_level = max((int(r.get("level") or 0) for r in _irows), default=20)
        _cap_exp = max((int(r.get("exp") or 0) for r in _irows), default=2400)
        chars = []
        seen_ch = set()
        # ★ 2026-10-31：大奖赛走 GP 编组（和 pvpStart 的 pointer 保持一致），
        #   结算页的角色必须是这一场真正出场的那些。
        _deck = _extract_deck(state, "defense_gp")
        _ucs = ((state or {}).get("userCharacter") or {}).get("characters") or []
        _uc_by_id = {u.get("character_id"): u for u in _ucs if isinstance(u, dict)}
        for _c in ((_deck or {}).get("cards") or []):
            # ★ ASSIST(3) 是**别的角色**的卡（见 _group_by_character 的注释），
            #   结算页只列真正出场的宿主角色 —— 只取 FRONT/BACK。
            if int(_c.get("formation") or 1) == 3:
                continue
            _ch = (_c.get("card_id") or "")[:3]
            if not _ch or _ch in seen_ch:
                continue
            seen_ch.add(_ch)
            _it = (_uc_by_id.get(_ch) or {}).get("intimacy") or {}
            _lv = int(_it.get("level") or 1)
            _exp = int(_it.get("exp") or 0)
            # ★★★ 2026-10-31 用户报「结算卡住」。存档里的模板好感度是
            #   exp=9999999 但 max=897827（等级 81 的满值），exp 是上限的 11 倍。
            #   这个值原样发给客户端，结算页算好感度等级时（`max` 才 897827）
            #   会越界/死循环 —— 服务端这边 `pvpEnd` 明明 200 成功、分数也写对了
            #   （日志：250 -> 300），客户端却卡在结算页不动。
            #   夹到 [0, max] 再发；max 缺失时退回原值。
            _imax = int(_it.get("max") or 0)
            if _imax > 0 and _exp > _imax:
                _exp = _imax
            # ★ 等级超出 intimacy_exp 上限（20）时整体夹到满级，
            #   否则客户端 GetLevelMinMax(81) 直接 ArgumentOutOfRange。
            if _lv > _cap_level:
                _lv = _cap_level
                _exp = _cap_exp
            chars.append({
                "character_id": _ch,
                "intimacy": {"before": _exp, "after": _exp,
                             "before_level": _lv, "after_level": _lv},
            })

        import battle_quest as _bq
        return {
            "before_score": before,
            "after_score": after,
            # ★ 2026-10-31 用户说明「RANK 后面的数字表示已打场次」——
            #   结算页也按场次下发（原来硬编码 1，打一场和打一百场都显示 1）。
            "before_ranking": _battles_before,
            "after_ranking": int(ub.get("season_battles") or 0),
            "before_best_ranking": 1,
            "best_ranking_rewards": [],
            "user": {"exp": {"before": 0, "after": 0}},
            "luna_rewards": _bq._empty_reward(cfg),
            "characters": chars,
            "battle_rewards": _bq._empty_reward(cfg),
            "after_period_end": False,
        }

    def pvp_end_simulation(state, data):
        """PvpEndSimulationResponseDto —— 第 2 特训场（模拟战）结算。

        ★★★ 2026-10-31：这个接口**一直没注册**。docs/HANDLER_GAPS.md:147
          至今写着 `pvpEndSimulation | 裸 {}（最差）`。

          客户端 `PVPEndTrialConnection : AbstractBattleEndConnection<
          PvpEndSimulationResponseDto>`（dump.cs TypeDefIndex 13738）打过来时，
          main.py 的派发落到 `resp[name] = empty_responses().get(name, {})`，
          `PvpEndSimulationResponseDto.success` 默认就是 false —— 结算被当成失败。

          DTO 只有一个字段（dump.cs:448183）：`public bool success;`
          请求体（PvpEndSimulationRequest, dump.cs:480583）：
              {status, token, rival_id, reference_change_count}
        """
        d = data or {}
        _consume_battle_token(state, d.get("token"))
        print("[pvp] pvpEndSimulation status=%r rival=%r"
              % (d.get("status"), d.get("rival_id")), flush=True)
        return {"success": True}

    def _pvp_start_common(state, data, label, season_default, use_pvp_deck=True,
                          pointer="current", gp_pool=False):
        """pvpStart / pvpStartSimulation 的公共部分。

        ★★★ 2026-10-24 用户反馈「大奖赛界面黑屏进不去」。根因不是渲染，
          是**这两个开战接口服务端根本没有**：

            PvpStartRequest            (dump.cs:481293) { rival_id, npc_id, deck_name }
            PvpStartSimulationRequest  (dump.cs:481349) { rival_id, deck_name }

          客户端发出去只拿到空桩 `{}`，界面就一直卡在加载（客户端日志里
          打开 PvpTopDisplay 后 35 秒零请求、零异常，最后是用户切后台的
          Pause）—— 表现得和黑屏一模一样。

        对手复用 `_pool()`（和 pvpGetRivals / pvpGetSimulationRivals 同一批
        有编成的玩家），自己这边走 `_extract_deck(state)`，字段形状照
        pvp_start_gp 的实测结论：deck_cards / rival_cards 的元素是
        PvpDeckCardDto `{members: PvpCardDto[]}`，给扁平数组会 NRE。
        """
        cfg = _cfg(master_config)
        card_idx = _card_index(cfg)
        dress_idx = _dress_index(cfg)
        d = data or {}
        rival_id = d.get("rival_id") or ""
        npc_id = d.get("npc_id") or ""
        # ★ 2026-10-31 用户要求：「大奖赛还有机器人队伍，走的也是 gp 但是不加分数」。
        #   客户端 `PvpStartRequest` 有两个独立字段（dump.cs:481293）：
        #       0x18 rival_id  真人对手
        #       0x20 npc_id    机器人对手
        #   反汇编 `PVPStartConnection.SetupPVPApi` @0x1975468 证明客户端
        #   把这两个原样转给 CreateAPI（0x019754E8 mov x0,x22 / 0x019754EC mov x1,x21）。
        #   **只要 npc_id 非空就是机器人** —— 不再要求 rival_id 为空，
        #   因为客户端有可能两个字段都填（npc_id 是权威标志）。
        is_npc = bool(npc_id)
        season_id = d.get("season_id") or season_default

        me = _self_uid(state)
        # ★ 2026-10-31 用户要求：大奖赛用自己的 GP 编组（defense_gp）。
        #   `pointer` 由调用方指定；默认仍是 current（行为不变）。
        mine = _extract_deck(state, pointer)
        # ★★ 对手池也必须跟着切 —— 用户 2026-10-31 指出
        #   「大奖赛赛季战的运行逻辑和第一特训场不一样」。
        #   `_pool(me, gp=True)` 取每个人的 `defense_gp` 编组，
        #   否则大奖赛里遇到的还是对方的 PVP 编组（用户之前报的
        #   「大奖赛的敌对阵容错误」就是这里）。
        pool = _pool(me, gp=gp_pool)
        pool.sort(key=lambda x: (-int(x["power"]), x["user_id"]))
        rival = None
        if is_npc:
            # ★ 机器人也走 GP 编组（用户要求）。池子为空时保持 rival=None，
            #   下面的 rival_cards 会是空数组，客户端仍然能进战斗（打空气）。
            #   按 npc_id 稳定取同一套，避免同一个机器人每次换阵容。
            if pool:
                idx = sum(ord(c) for c in npc_id) % len(pool)
                rival = pool[idx]
        else:
            for x in pool:
                if x["user_id"] == rival_id:
                    rival = x
                    break
        if rival is None and pool:
            rival = pool[0]

        token = _new_session(rival["user_id"] if rival else rival_id, season_id,
                             is_npc=is_npc)
        _register_battle_token(state, token)

        # ★★★ 2026-10-24 用户给出规则：**第 1 特训场是 4v4**。
        #
        #   `_extract_deck` 取的是 userSpiritDeck 里**全部**卡位 ——
        #   玩家按「16 卡位 = 4 角色 × 4 站位（NONE/FRONT/BACK/ASSIST）」
        #   配满时会有 16 张。上场位只有 FRONT(1)，所以这里：
        #     ① 只保留 formation == FRONT 的卡
        #     ② 最多 team_size 张（4）
        #   对手同理，从池子里取前 4 张，保证 4v4 两边数量对等。
        #
        #   formation 缺失时按 FRONT 处理（JsonUtility 缺字段默认 0=NONE，
        #   但 _extract_deck 已经默认填 1，这里再兜一次）。
        # ★★★ 2026-10-25：**大奖赛是 3v3，不是 4v4。**
        #   之前这里硬编码 4，而用户SPIRIT_DECK 只有 3 个角色
        #   （PVP_DECK_MEMBER_MAX_NUM=3），于是对手第 4 个卡位永远是空的
        #   —— 用户实测「对方的卡位没有填满」。
        #   特训场 4v4 走的是 arena_start（完全独立的 BattleDeckCardDto 路径），
        #   不经过这里，所以这里统一按大奖赛的 3 来。
        team_size = 3
        # ★★★ 2026-10-24 用户说明：游戏里是**三套互不影响**的编队
        #
        #      PVE 编队（主线 / 虚拟塔 / 第 2 特训场）  -> userDeck      (DECK1~DECK10)
        #      第 1 特训场编队                          -> userSpiritDeck
        #      大奖赛编队                               -> userSpiritDeck
        #
        #   第 1 特训场是 PVP 编队（PVP_DECK_MEMBER_MAX_NUM=3 角色，
        #   每角色 PVP_DECK_CARD_MAX_NUM=2 张参战 + ASSIST 1 张）；
        #   第 2 特训场是 PVE 编队（DECK_MEMBER_MAX_NUM=4 角色）。
        #   两者不能混用，否则改了这个就动了那个。
        if use_pvp_deck:
            mine_all = (mine or {}).get("cards") or []          # userSpiritDeck
        else:
            mine_all = _extract_plain_deck(state, d.get("deck_name") or "")
            if not mine_all and mine:
                mine_all = mine.get("cards") or []
        # ★★★ 2026-11-21 用户规则：**大奖赛只有专用角色才能打**。
        #   card.spirit_deck_type != 0（BATTLE=1 / ASSIST=2）才能进精神编队，
        #   和 _pool 里对手侧的过滤是同一套判据。
        #   ★ 用户同时要求：**服务端不自动补编队，只有玩家自己能补** ——
        #     过滤后剩多少就发多少，代编（_legal_deck_from_cards）已去掉。
        _tid = _spirit_type_index()
        if _tid:
            _mine_ok = [c for c in mine_all
                        if _tid.get(c.get("card_id"), 0) != 0]
            if len(_mine_ok) != len(mine_all):
                print("[pvp] %s 我方编队过滤不可参赛卡 %d -> %d"
                      % (label, len(mine_all), len(_mine_ok)), flush=True)
            mine_all = _mine_ok
        # 按角色去重（同一角色不能上两次），最多 team_size 个
        mine_front = _front_four(mine_all, team_size)

        rival_all = (rival or {}).get("cards") or []
        rival_front = _front_four(rival_all, team_size)
        # ★★★ 2026-10-25：**大奖赛模拟战 4v4 越界**。
        #   客户端日志：
        #       ArgumentOutOfRangeException: Index was out of range.
        #         Network.PVPStartHelper.CreateWaveData(PvpDeckCardDto[] rivalCards, ...)
        #         Network.QuestStartInfo.SetByResponse(PvpStartSimulationResponseDto)
        #         PvpSettingDisplay.<_ExecuteBattle>b__0
        #   根因：对手的 GP 编队是 PVP_DECK_MEMBER_MAX_NUM=3 个角色，
        #   `_front_four` 按角色去重只能给出 3 项 -> rival_cards 长度 3，
        #   而模拟战要 4 个，客户端按下标取第 4 项就抛异常，整场战斗进不去。
        #   不足 team_size 时改用对手的主线编队 plain_cards（_extract_plain_deck
        #   在 _deck_of 里已经准备好，字段和 cards 同构）。
        if len(rival_front) < team_size:
            _plain = (rival or {}).get("plain_cards") or []
            _extra = _front_four(_plain, team_size)
            if len(_extra) > len(rival_front):
                print("[pvp] %s 对手只有 %d 个角色，用 plain_cards 补到 %d"
                      % (label, len(rival_front), len(_extra)), flush=True)
                rival_front = _extra

        print("[pvp] %s rival=%r -> %r  token=%s  4v4: 我方 FRONT %d/%d, 对手 %d/%d"
              % (label, rival_id, (rival or {}).get("user_id"), token,
                 len(mine_front), len(mine_all), len(rival_front), len(rival_all)),
              flush=True)

        # ★★★ 2026-11-01 用户报「已经打了四局为什么没记录」。
        #   赛季战的「对战记录」数据源是 `pvpGetSeasonHistories`，素材必须
        #   在**开战时**存进会话 —— 结算时 `_consume_battle_token` 会把会话
        #   pop 掉，那会儿再取对手数据取不到。和 pvp_start_gp 同一套做法。
        _sess = _take_session(token)
        if isinstance(_sess, dict):
            _ub0 = state.get("userBase") or {}
            _sess["hist"] = {
                "rival_name": (rival or {}).get("name") or "",
                "rival_rank": (_rank_in_pool((rival or {}).get("user_id"),
                                             "season_score")
                               or int((rival or {}).get("rank") or 0)),
                "rival_score": int((rival or {}).get("season_score") or 0),
                "rival_cards": _group_by_character(
                    rival_all, card_idx, dress_idx, team_size),
                "my_id": me,
                "my_name": _ub0.get("name") or "",
                "my_rank": (_rank_in_pool(me, "season_score")
                            or int(_ub0.get("rank") or 0)),
                "my_cards": _group_by_character(
                    mine_all, card_idx, dress_idx, team_size),
            }

        return {
            "season_id": season_id,
            "token": token,
            "rival_id": rival["user_id"] if rival else rival_id,
            "rival_name": rival["name"] if rival else "",
            # ★★★ 2026-10-25：**必须用 _group_by_character，不能每张卡一项。**
            #   客户端 PVPStartHelper.CreateCharacterData @0x19760C0 是这样建的：
            #       0x019761A8  bl  new List<BattleCharacterReferenceData>()
            #       0x019761B8  str x20, [x24, #0x38]   ; referenceData = 空
            #       0x019761E8  ldr x19, [x8, #0x10]    ; PvpDeckCardDto.members
            #       0x01976214  ldr w8, [x19, #0x18]    ; members.Length
            #       0x0197621C  b.lt #0x197625c         ; <1 -> 不填 referenceData
            #   然后 CreateWaveData @0x1975E9C 检查：
            #       ldr x27, [x21, #0x38]  ; BattleCharacterData.referenceData
            #       ldr w8, [x27, #0x18]   ; Count
            #       cbnz w8, ...           ; ==0 -> ThrowArgumentOutOfRangeException
            #   （客户端日志 13:03:40 就是这条栈）。
            #   按角色分组后，一个 PvpDeckCardDto 里装该角色 FRONT/BACK/ASSIST
            #   三张，referenceData 才有内容。每张卡一项的旧写法会让部分项填不出
            #   参考数据 -> Count==0 -> 开战直接抛异常，界面进不去。
            "deck_cards": _group_by_character(mine_all, card_idx, dress_idx,
                                              team_size),
            "rival_cards": _group_by_character(rival_all, card_idx, dress_idx,
                                               team_size),
            # 第 1 / 第 2 特训场都用 model_type=PVP 的场（bg_pvpstage_01~04），
            # bg_pvpstage_05 是 PVP_GP（代表战）专用的，别混。
            "stage_model": _stage_by_type(cfg, "PVP", "bg_pvpstage_01"),
            "default_ai": _default_ai(),
            # 不能是空数组：BattleWaveAnimation._PlayNormalWaveAnimation
            # 按下标取站位，空数组 IndexOutOfRangeException（pvpStartGp 实测）。
            "character_position_list": [
                {"position": {"x": 0.0, "y": 0.0, "z": 0.0},
                 "angle": {"x": 0.0, "y": 0.0, "z": 0.0}}
                for _ in range(5)
            ],
            "rival_rank": int((rival or {}).get("rank") or 0),
            "special_rules": [],
        }

    def pvp_start(state, data):
        """PvpStartResponseDto（dump.cs:449194）—— 第 1 特训场（玩家对战）。

        字段：season_id / token / rival_id / rival_name / deck_cards /
              rival_cards / stage_model / default_ai /
              character_position_list / rival_rank / special_rules
        请求里还有个 `npc_id`（PvpStartRequest），NPC 对手暂时不用，
        有 rival_id 就走真人池，没有就取池子里战力最高的那个。

        ★★★ 2026-10-24 用户给出最终的三套编队规则：

            大奖赛（代表战 / 赛季战）      3v3    -> userSpiritDeck
            基础编队（主线 / 特训场 1&2 / 活动） 4 卡位 -> userDeck
            虚拟塔                         4 卡位 × 2（8） -> userDeck 系

          所以**第 1 特训场走的是基础编队 userDeck**（4v4），
          不是 PVP 编队 —— 上一版改成 userSpiritDeck 是错的。

        ★★★ 2026-10-31 反汇编确认这条路**就是大奖赛**（上面的「第 1 特训场」
          说法是错的，保留原注释以免丢失历史）：

            PvpSettingDisplay.<_ExecuteBattle>d__59.MoveNext @0x16115C0
              0x01611930  bl  Network.PVPStartTrialConnection..ctor
              0x01611A18  bl  Network.PVPStartConnection..ctor   ← 本函数
            没有 PVPStartGpConnection（在 GoMatchingGp d__64 里）。
            DoBattleEnd @0x1DFC3DC 跳转表：PVP=9 -> _DoPvpEnd；
            PVP_GP=10 -> _DoPvpGpEnd。所以这里 = BattleType.PVP = `pvpEnd`。

          用户 2026-10-31 要求「大奖赛用自己的 GP 编组」，所以 pointer 传
          `defense_gp`（原来走默认 `current`，玩家改的 GP 编组完全没用上）。
        """
        return _pvp_start_common(state, data, "pvpStart", "pvp_local_01",
                                 use_pvp_deck=True, pointer="defense_gp",
                                 gp_pool=True)

    def pvp_start_simulation(state, data):
        """PvpStartSimulationResponseDto（dump.cs:449420）—— **模拟战**（机器人局）。

        这个 DTO 里**没有** rival_name / rival_rank，按精确字段发。
        注意它里面也没有任何 boss 字段，对手就是 rival_cards 那套卡组。

        ★★★ 2026-10-31 用户澄清界面结构：大奖赛页面有一个
          「模拟战 / 正式战」切换键，两条链路完全独立：

              模拟战（机器人）: pvpGetSimulationRivals -> pvpStartSimulation
                                -> pvpEndSimulation（只有一个 success，不碰分数）
              正式战（真人）  : pvpGetRivals           -> pvpStart
                                -> pvpEnd（gp_score ±50/-20）

          所以「机器人不加分」是**由接口分流天然保证的**，不需要额外标志。
          这里也走 GP 编组和 GP 池 —— 用户要求「机器人队伍走的也是 gp」。

          （旧注释里「第 2 特训场 / PVE 编队 / use_pvp_deck=False」的说法
            和用户实测的界面不一致，保留这段说明以免以后又改回去。）
        """
        resp = _pvp_start_common(state, data, "pvpStartSimulation",
                                 "pvp_sim_local_01", use_pvp_deck=True,
                                 pointer="defense_gp", gp_pool=True)
        resp.pop("rival_name", None)
        resp.pop("rival_rank", None)
        return resp

    handlers["arenaGetRivals"] = arena_get_rivals
    handlers["arenaStart"] = arena_start
    handlers["arenaEnd"] = arena_end
    handlers["pvpGetRivals"] = pvp_get_rivals
    # ★ 2026-10-24：代表战 → 模拟战对手列表，缺了它就是 NRE（见函数 docstring）
    handlers["pvpGetSimulationRivals"] = pvp_get_simulation_rivals
    handlers["pvpStartGp"] = pvp_start_gp
    handlers["pvpEndGp"] = pvp_end_gp
    # ★ 2026-11-01：「对战记录」页的数据源。之前完全没注册 →
    #   落到 /api 兜底返回裸 {} → 列表永远显示「没有记录」。
    handlers["pvpGetGpHistories"] = pvp_get_gp_histories
    # ★★★ 2026-11-01 用户报「已经打了四局为什么没记录」：
    #   赛季战的记录页发的是 **pvpGetSeasonHistories**（不是 pvpGetGpHistories），
    #   之前没注册 -> 裸 {} -> attacks 为 null -> 永远「没有记录」。
    handlers["pvpGetSeasonHistories"] = pvp_get_season_histories
    # ★★★ 2026-10-24：第 1 / 第 2 特训场的开战接口，之前完全缺失 ——
    #   客户端发 pvpStart / pvpStartSimulation 拿到空桩，界面卡死（黑屏）。
    handlers["pvpStart"] = pvp_start
    handlers["pvpStartSimulation"] = pvp_start_simulation
    # ★★★ 2026-10-25：结算接口之前整条缺失 —— 客户端打完调 pvpEnd 拿到空桩，
    #   `PvpEndResponseDto.user` 为 null → `BattleEndUserInfo..ctor` NRE
    #   → 战斗卡在 LOADING 后退回标题。见 pvp_end 的 docstring。
    handlers["pvpEnd"] = pvp_end
    # ★★★ 2026-10-31：第 2 特训场（模拟战）的结算一直是裸 {}。
    #   见 pvp_end_simulation 的 docstring。
    handlers["pvpEndSimulation"] = pvp_end_simulation
