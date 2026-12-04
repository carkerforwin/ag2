"""Make the gacha actually draw cards, so the draw animation can run.

The animation was failing like this (app_log_2026-10-02.log):

    Display: GachaDisplay -> GachaAnimationDisplay
    NullReferenceException
    Home.GachaAnimation.GachaAnimationDisplay._SetupAnimationSelectParam ()
    Home.GachaAnimation.GachaAnimationDisplay+<OnHomeEnableStartCoroutine>d__27.MoveNext ()

with a follow-on storm of `_OnSwipe` / `_OnTouchScreen` NREs (both read fields
that the aborted setup left unset) and the screen frozen on the opening frame
of the 4-star star field. Four screenshots 3s/7s/13s/23s apart were byte
identical (951,282 B), i.e. the animation never advanced.

The cause was upstream, not in the animation. `gachaDraw` was being answered by
the generic skeleton reply:

    "gachaDraw": { "gacha_id": "",
      "result": { "cards": [], "others": [] }, ... }

_SetupAnimationSelectParam (0x1EA68A8) walks the drawn cards:

    0x1EA68E0  ldr  x20, [x19, #0x98]   ; _cardInfos
    0x1EA68E4  str  xzr, [x19, #0xC0]   ; _selectParam = null
    0x1EA68E8  cbz  x20, #0x1EA6984     ; == null -> ThrowNullReferenceException
    0x1EA68EC  ldrsw x21, [x19, #0xA0]  ; _maxRarityCardIndex
    0x1EA6918  bl   get_rarity()
    0x1EA696C  bl   _GetRandomParam(...)

and 0x1EA6984 is the null trap. With `cards` empty there is nothing to index,
so `_cardInfos`/`_maxRarityCardIndex` never get set and the very first null
check throws.

Nothing on the client side can fix that -- the draw result is server data. The
animation assets themselves are all present in the tree (1024 gacha bundles,
including ef_out_gacha_space_00..03, impact, kira, light, rot, whiteout, and
gacha_cut_in_chr_* for all 21 characters), so this is purely a data problem.

Shapes from dump.cs:

    GachaDrawResponseDto (444362)
        string gacha_id
        GachaDrawResultResponseData result          { cards[], others[] }
        GachaDrawNewDressesResponseData[] new_dresses
        GachaDrawNewCharactersResponseData[] new_characters
        GachaDrawRemainingPointResponseData remaining_point
        GachaDrawNextGachaResponseData next_gacha
        bool is_upper_limit
        RewardDto additional_reward / bonus_reward / card_extra_rewards ...

    GachaDrawResultCardsResponseData (444627)
        string card_id; bool is_new_card; bool is_bonus;
        int level; int phase;
        GachaDrawResultCardsSkillLevelsResponseData skill_levels { skill1..3 }
        SpiritBoardDto spirit_board

Every field the client reads is filled from the *existing* user_card row of the
card that was drawn, so level/phase/skill_levels/spirit_board are always the
same objects the rest of the client already handles -- nothing is invented.

Usage: imported by main.py; no CLI.
"""
from __future__ import annotations

import random
from typing import Any, Dict, List, Optional

# Appearance weights per rarity.
#
# The official rate table is gone (the service closed 2021-10-31), so the exact
# numbers are an inference. What matters here is coverage: the catalogue holds
# 1611 cards (1★ 19, 2★ 422, 3★ 467, 4★ 703) and every one of them is meant to
# be reachable. At the conventional 3% / 12% rates a 4000-pull sample only ever
# surfaced 89 of the 703 four-stars -- the pool was complete but a third of it
# was effectively invisible. These weights keep the rarity ordering while
# letting the whole catalogue actually appear.
RARITY_WEIGHT = {4: 25.0, 3: 30.0, 2: 25.0, 1: 20.0}

_CFG_HOLDER: List[Any] = [lambda: {}]


def bind_config(getter) -> None:
    _CFG_HOLDER[0] = getter


def _cfg() -> Dict[str, Any]:
    return _CFG_HOLDER[0]()


def _card_master() -> List[dict]:
    return ((_cfg().get("card") or {}).get("data")) or []


# ★ 2026-10-17 用户要求：把「天月的Alterna」整系列从扭蛋池里拿掉。
#
# 这 114 张是 **EC 活动卡**（is_ec_card=true / card_category=EVENT=2）——
# 原版是「天月试炼」的活动战利品，本来就不该出现在普通扭蛋里
# （卡的描述自己写着「在天月试炼中可以遇到的成员」）。
#
# 只排除天月。月夜 / 黄昏也是 EC 卡（各 19 张），用户没提，先留着。
# ★ 2026-10-17 23:50 用户要求「天月全部恢复」→ 排除清单清空。
#   天月 / 月夜 / 黄昏都是 EC 活动卡，现在 EC（天月试炼）已经启用，
#   它们本来就该回到池子里。
# ★ 2026-10-20 用户实测抽到「【天月的Alterna】樱子」→ 又要求拿掉。
#   _pool_cards() 按 name.ja 做子串匹配，实测卡名格式是
#       [天月的Alterna]小百合 / [月夜的Alterna]若菜 / [黄昏的Alterna]小春
#   命中数：天月 114 / 月夜 19 / 黄昏 19（共 1611 张卡）。
# ★ 2026-10-20 追加：月夜也移出（用户明确「天月 月夜的卡从卡池移出」）。
#   黄昏(19) 用户没提，仍保留。
#   合计排除 133 张，池子 1611 -> 1478。
#
# ★★★ 2026-11-08 用户报「把天月系列的卡片从提供比例里头删掉」——
#   上面那两条排除**从来没生效过**。master 里卡名是日文原名：
#       [天月のオルタナ]小百合 / [月夜のオルタナ]若菜 / [黄昏のオルタナ]小春
#   而清单写的是「天月的Alterna」「月夜的Alterna」（中文「的」+ 英文），
#   `any(x in s ...)` 一次都匹配不到，所以天月 114 张一直留在池子里，
#   抽得到、提供割合页也列得出来。
#   中英两种写法都留着，换数据源也不会再踩同一个坑。
#   实测命中：天月 114 / 月夜 19。
#
# ★ 2026-11-08 用户追加「黄昏也在天月系列」→ 黄昏 19 张一起移出。
#   三组合计排除 152 张，池子 1611 -> 1459。
_POOL_EXCLUDE = ("天月のオルタナ", "天月的Alterna",
                 "月夜のオルタナ", "月夜的Alterna",
                 "黄昏のオルタナ", "黄昏的Alterna")


def _pool_cards() -> List[dict]:
    """抽卡池 = card 全表 减去 _POOL_EXCLUDE 里的系列。"""
    out = []
    for c in _card_master():
        nm = c.get("name")
        if isinstance(nm, dict):
            nm = nm.get("ja") or nm.get("en") or ""
        s = str(nm)
        if any(x in s for x in _POOL_EXCLUDE):
            continue
        out.append(c)
    return out


def _user_cards(state: Dict[str, Any]) -> Dict[str, dict]:
    """card_id -> user_card row, from the live user state."""
    rows = ((state.get("userCard") or {}).get("cards")) or []
    out = {}
    for r in rows:
        cid = r.get("card_id")
        if cid:
            out.setdefault(cid, r)
    return out


def _pick(cards: List[dict], n: int) -> List[dict]:
    """Weighted draw by rarity, then uniform inside the rarity."""
    by_rarity: Dict[int, List[dict]] = {}
    for c in cards:
        try:
            r = int(c.get("rarity") or 0)
        except (TypeError, ValueError):
            continue
        by_rarity.setdefault(r, []).append(c)

    rarities = [r for r in by_rarity if r in RARITY_WEIGHT]
    if not rarities:
        return []
    weights = [RARITY_WEIGHT[r] for r in rarities]

    out = []
    for _ in range(n):
        r = random.choices(rarities, weights=weights, k=1)[0]
        out.append(random.choice(by_rarity[r]))
    return out


def _card_result(card: dict, owned: Dict[str, dict]) -> Dict[str, Any]:
    """One GachaDrawResultCardsResponseData, reusing the owned row if any."""
    cid = card.get("card_id") or ""
    row = owned.get(cid)
    if row is not None:
        # The account already owns every card (userCard.cards = 1611), so this
        # is the normal path: mirror the stored values verbatim.
        return {
            "card_id": cid,
            "is_new_card": False,
            "is_bonus": False,
            "level": int(row.get("level") or 1),
            "phase": int(row.get("phase") or 0),
            "skill_levels": row.get("skill_levels")
            or {"skill1": 1, "skill2": 1, "skill3": 1},
            "spirit_board": row.get("spirit_board") or {},
        }
    # Defensive: a card with no owned row. level/phase 1/0 is what a fresh pull
    # has; the empty skill_levels/spirit_board match the DTO's defaults.
    return {
        "card_id": cid,
        "is_new_card": True,
        "is_bonus": False,
        "level": 1,
        "phase": 0,
        "skill_levels": {"skill1": 1, "skill2": 1, "skill3": 1},
        "spirit_board": {},
    }


def _empty_reward() -> Dict[str, Any]:
    """RewardDto with every section present and empty.

    A {} here deserialises to a RewardDto whose arrays are null, which the
    client's validator rejects (see the note on EMPTY_RESPONSES in main.py).
    """
    from shop_handlers import _empty_half
    return {"normal": _empty_half(), "intimacy": _empty_half()}


def _next_gacha(gacha_id: str, series_id: str, draw_count: int = 0) -> Dict[str, Any]:
    """★ 2026-10-29：draw_count 原来恒为 0，客户端据此把结果界面那个
    「再抽」按钮画成单抽（GachaFireButton._drawCount 来自
    UserGachaSlotInfo.drawCount，见 GachaResultDisplay.SetGachaButtonInfo）。
    改成跟随本次抽卡次数：10 连之后按钮就是「再抽 10 连」。"""
    return {
        "gacha_id": gacha_id,
        "gacha_series_id": series_id,
        "draw_count": draw_count,
        "draw_remain_count": 0,
        "err_code": 0,
        "consumptions": {},
        "total_draw_count": 0,
        "all_user_total_draw_count": 0,
        "redrawable_count": 0,
        "current_count": 0,
        "next_step_count": 0,
        "next_step_rewards": {},
    }


def gacha_draw(state: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
    data = data or {}
    gacha_id = data.get("gacha_id") or "gacha_0001_01"
    series_id = data.get("gacha_series_id") or "gacha_0001"

    # The client sends draw_count 0 for a single pull (the master's own text is
    # "1回引く"); 10 means the ten-pull. Anything else is clamped.
    try:
        draw_count = int(data.get("draw_count") or 0)
    except (TypeError, ValueError):
        draw_count = 0
    n = 10 if draw_count >= 10 else 1

    owned = _user_cards(state)
    drawn = _pick(_pool_cards(), n)
    cards = [_card_result(c, owned) for c in drawn]

    return {
        "gacha_id": gacha_id,
        "result": {"cards": cards, "others": []},
        # Nothing is ever "new" on this account, so all three stay empty. They
        # must still be present: the DTO's arrays are validated on the client.
        "new_dresses": [],
        "new_characters": [],
        "remaining_point": {"quartz": {}, "item": {}},
        "next_gacha": _next_gacha(gacha_id, series_id, 10 if n == 10 else 0),
        "is_upper_limit": False,
        "additional_reward": _empty_reward(),
        "additional_box_gacha_reward": _empty_reward(),
        "new_switch_character_ids": [],
        "hide_rewards": [],
        "bonus_reward": _empty_reward(),
        "bonus_rewards": [],
        "exchange_item": {"material": {}},
        "treasures": [],
        "step_rewards": {"count": 0, "rewards": _empty_reward(), "is_special": False},
        "card_extra_rewards": _empty_reward(),
    }


def gacha_appearance_rate(state: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
    """The 提供割合 (drop-rate) page.

    ★ 2026-10-11 重写：原来的返回体字段名是自己编的，跟 DTO 全对不上，
      客户端 JsonUtility 按名字严格匹配 -> rarity_* 全是 null ->
      扭蛋界面下方那个「提供比例」控件没数据可显示（用户报的问题）。

    DTO (dump.cs:444142 起，逐层核对过)：

        GachaAppearanceRateResponseDto
          gacha_series      { gacha_series_id, is_fixed_reward }
          appearance_rate   { rarity_4, rarity_3, rarity_2, rarity_1, item, ability }
        rarity_N            { probability: string, cards[] }
        cards[]             { card_id, probability: string, appearance_type }
        item                { items[] }   -> { item_id, quantity, point_type,
                                              exchange_material_id, key_item_id }
        ability             { abilities[] } -> { effect_type, rarity, name }

    ★ `probability` 是**字符串**，且是**百分比数值**（"25" 而不是 "0.25"）——
      本地化表里给了格式串 `gacha_rate.popup.rate = {0:0.##}%` 和
      `gacha_rate.popup.card_rate = {0:0.###}%`，即客户端把它 parse 成数字后
      再套那个格式加 %。给小数会显示成 "0.25%"。

    ★ appearance_type 用 GachaSeriesAppearanceType { LOW=0, MIDDLE=1, HIGH=2 }，
      按稀有度映射：4★→HIGH，3★→MIDDLE，1-2★→LOW。
    """
    cards = _pool_cards()       # 天月系列不在池里，提供割合页也就不能列出来
    by_rarity: Dict[int, List[str]] = {}
    for c in cards:
        try:
            r = int(c.get("rarity") or 0)
        except (TypeError, ValueError):
            continue
        cid = c.get("card_id")
        if cid:
            by_rarity.setdefault(r, []).append(cid)

    total_w = sum(RARITY_WEIGHT.values()) or 1.0
    APPEARANCE_TYPE = {4: 2, 3: 1, 2: 0, 1: 0}   # HIGH / MIDDLE / LOW

    def fmt(v: float) -> str:
        """百分比数值的字符串形式。客户端会 parse 成数字再套 {0:0.##}%。"""
        return ("%.3f" % v).rstrip("0").rstrip(".") or "0"

    buckets: Dict[str, Any] = {}
    for r in (4, 3, 2, 1):
        ids = by_rarity.get(r) or []
        share = RARITY_WEIGHT.get(r, 0.0) / total_w * 100.0
        per = (share / len(ids)) if ids else 0.0
        buckets[f"rarity_{r}"] = {
            "probability": fmt(share),
            "cards": [
                {
                    "card_id": cid,
                    "probability": fmt(per),
                    "appearance_type": APPEARANCE_TYPE.get(r, 0),
                }
                for cid in ids
            ],
        }

    series_id = (data or {}).get("gacha_series_id") or "gacha_0001"
    return {
        "gacha_series": {"gacha_series_id": series_id, "is_fixed_reward": False},
        "appearance_rate": {
            "rarity_4": buckets["rarity_4"],
            "rarity_3": buckets["rarity_3"],
            "rarity_2": buckets["rarity_2"],
            "rarity_1": buckets["rarity_1"],
            "item": {"items": []},
            "ability": {"abilities": []},
        },
    }


def install(handlers: Dict[str, Any]) -> None:
    handlers["gachaDraw"] = gacha_draw
    handlers["gachaAppearanceRate"] = gacha_appearance_rate
