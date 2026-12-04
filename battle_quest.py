"""Assemble the battle payloads the client expects from questStart / questEnd.

The client does not define stages or enemies itself - `QuestStartResponseDto`
carries the whole encounter (waves, enemy stats, enemy skills, enemy AI,
rewards) and the deck the player will use. So the server has to build it.

What is real here and what is generated:

    real   the player's own cards       userCard holds 1611 entries recovered
                                        from the 2022 backup account
    real   the stage rows               area/stage synthesized, but consistent
                                        and driven by stage.mode.*
    real   every battle constant        battle_model.BattleParams reads them out
                                        of the `settings` master
    real   the boss model roster        chr_bos* asset names, 70 groups x 5
                                        attributes, i.e. 350 enemy variants
    GEN    the enemy stat curves        no local source carries enemy stats, so
                                        they are derived from appropriate_level
                                        using the same coefficient machinery the
                                        player's cards use
    GEN    the deck                     userDeck's rows are empty in our data, so
                                        a deck is picked from owned cards

Everything generated is marked GEN in the docstrings, so it can be swapped for
real data the moment a source turns up.
"""
from __future__ import annotations

import copy
import json
import math
import os
import random
from typing import Any, Dict, List, Optional

# ★ 2026-11-30：目录锚点。迁移到 Linux 时所有数据文件跟 main.py 同目录即可。
HERE = os.path.dirname(os.path.abspath(__file__))

import battle_model as bm
import battle_voice

BOSS_TABLE = []           # filled by load_boss_table()
BOSS_ATTRS = ["black", "blue", "green", "red", "white"]
BOSS_TABLE_PATH = os.path.join(HERE, "boss_table.json")

# Attribute enum -> the colour suffix used in chr_bos_*_body_<colour>
ATTR_COLOUR = {0: "red", 1: "blue", 2: "green", 3: "black", 4: "white",
               # ★ 2026-11-03：Attribute.ULTIMA = 6。第二特训场
               #   col_swo_sho_bir_020_01..04 的 stage.attribute 就是 [6]，
               #   对应 bir05（唯一只有 ultima 色体的鸟型 Boss）。
               6: "ultima"}
# ... and the same thing spelled as the Attribute enum member. The wire field
# `BattleWaveEnemiesResponseData.attribute` is parsed with
# GameEnumExtend.Parse<Attribute>, and Attribute is RED/BLUE/GREEN/BLACK/WHITE
# (dump.cs:809449) -- lowercase makes the parse fail and the value fall back to
# RED for every enemy.
ATTR_NAME = {0: "RED", 1: "BLUE", 2: "GREEN", 3: "BLACK", 4: "WHITE", 6: "ULTIMA"}


def load_boss_table(path: str = BOSS_TABLE_PATH) -> List[dict]:
    """Boss models that actually shipped, with the body colours each one has.

    Reading ids straight out of bundle names gives 70 groups of which only 45 are
    usable: a boss that only has `body_black` cannot be tinted red, and the motion
    set id is the stem of `mot_bat_character_{0}_set` (`bos01`, `bos26-01`), not
    the `bos01_01` model id.

    Each entry: {"chr": "01_01", "set": "bos01", "colours": ["black", ...]}
    """
    global BOSS_TABLE
    if BOSS_TABLE:
        return BOSS_TABLE
    try:
        with open(path, "r", encoding="utf-8") as f:
            BOSS_TABLE = json.load(f)
    except (OSError, json.JSONDecodeError):
        BOSS_TABLE = [{
            "chr": "01_01", "set": "bos01",
            "resource_ids": {
                c: [f"chr_bos01_01_body_{c}", f"chr_bos01_01_face_{c}",
                    f"chr_bos01_01_hair_{c}"]
                for c in ("red", "blue", "green", "black", "white")},
            # 注意：这里填的是 **icon 词干**，客户端会自己包成
            # `img_chr_{icon}_s`（见 build_enemy 里 resource_icon 的注释）。
            # 千万别自己加 img_chr_ 前缀 / _s 后缀，会变成
            # img_chr_img_chr_bos01_01-red_s_s 查不到。
            "icons": {c: f"bos01_01-{c}"
                      for c in ("red", "blue", "green", "black", "white")},
        }]
    return BOSS_TABLE


def _stable_hash(text: str) -> int:
    """`hash()` is salted per process, which would reshuffle every enemy on
    each server restart. crc32 is stable across runs."""
    import zlib
    return zlib.crc32(text.encode("utf-8"))


def _param(health: int, attack: int, defense: int, speed: int,
           critical_rate: int = 0, agility: int = 5, accuracy: int = 100) -> dict:
    """BattleParameterDto - field order taken from dump.cs:453950."""
    return {
        "health": int(health), "attack": int(attack), "defense": int(defense),
        "speed": int(speed), "critical_rate": int(critical_rate),
        "agility": int(agility), "accuracy": int(accuracy),
    }


# card_parameter_id -> {level: multiplier_in_thousandths}, filled by
# load_card_params(). The table is real: cp_04 (4*) runs 1000 at level 1 to 2880
# at level 70, in 70 stepped rows.
_CARD_PARAMS: Dict[str, Dict[int, int]] = {}


def load_card_params(cfg: dict) -> None:
    """Index `card_parameter` so player_parameters can use the real curve."""
    global _CARD_PARAMS
    if _CARD_PARAMS:
        return
    for row in ((cfg.get("card_parameter") or {}).get("data")) or []:
        pid = row.get("card_parameter_id")
        if not pid:
            continue
        _CARD_PARAMS[pid] = {int(lv.get("level", 0)): int(lv.get("value", 0))
                             for lv in (row.get("levels") or [])}


# stage_model_id -> the master row, filled by load_stage_models()
_STAGE_MODELS: Dict[str, dict] = {}


def load_stage_models(cfg: dict) -> None:
    """Index `stage_model_master` so the stage model can be sent verbatim."""
    global _STAGE_MODELS
    if _STAGE_MODELS:
        return
    for row in ((cfg.get("stage_model_master") or {}).get("data")) or []:
        smid = row.get("stage_model_id")
        if smid:
            _STAGE_MODELS[smid] = row


def _stage_model_dto(stage: dict) -> dict:
    """BattleStageModelDto - dump.cs:453969.

    `resource_id` must be an asset bundle that actually ships. Stage rows carry a
    bare model id in `background` (`island01`), which is NOT the bundle name
    (`bg_1610_island01`); the load coroutine waits on it forever, which shows up
    as a 30fps screen with no exception and no further log lines.
    """
    smid = stage.get("stage_model_id") or ""
    row = _STAGE_MODELS.get(smid) or {}
    return {
        "stage_model_id": smid,
        "model_type": row.get("model_type") or "NONE",
        "name": row.get("name") or "",
        "resource_id": row.get("resource_id") or stage.get("background") or "",
        "position": row.get("position") or {"x": 0.0, "y": 0.0, "z": 0.0},
        "angle": row.get("angle") or {"x": 0.0, "y": 0.0, "z": 0.0},
        "animation_position": row.get("animation_position")
                              or {"x": 0.0, "y": 0.0, "z": 0.0},
        "animation_angle": row.get("animation_angle")
                           or {"x": 0.0, "y": 0.0, "z": 0.0},
        "is_fixed_angle": bool(row.get("is_fixed_angle")),
    }


def card_max_level(card_master: dict) -> int:
    """The highest level the card's own curve defines."""
    levels = _CARD_PARAMS.get(card_master.get("card_parameter_id") or "")
    return max(levels) if levels else 1


def player_parameters(card: dict, card_master: dict, level: int, phase: int) -> dict:
    """Stats for one owned card at a level.

    Real formula, confirmed against an independent card database:

        stat(L) = round(initial_parameter * card_parameter[L] / 1000)

    e.g. myu_04_green_388 ([献身のマイコーデ]未幸, 4*, cp_04 at L70 = 2880)
         health 229 -> 660, attack 106 -> 306, defense 62 -> 179
    which is exactly what the community DB lists for that card at max level.

    `phase` (覚醒) adds a flat bonus on top; the real per-phase table lives in
    `card_evolution`, which is still a skeleton.
    """
    init = card.get("initial_parameter") or {}
    rarity = int(card_master.get("rarity") or 3)

    levels = _CARD_PARAMS.get(card_master.get("card_parameter_id") or "")
    if levels:
        top = max(levels)
        lv = max(1, min(int(level), top))
        mult = levels.get(lv) or levels[max(k for k in levels if k <= lv)]
    else:
        # no curve for this card: fall back to a linear ramp
        top = {1: 20, 2: 30, 3: 40, 4: 50}.get(rarity, 40)
        mult = int(1000 + 1880 * max(0.0, (min(level, top) - 1) / max(1, top - 1)))

    def grow(key: str) -> int:
        # ceil, not round: 229*2.880=659.52, 106*2.880=305.28, 62*2.880=178.56
        # and the community DB lists 660 / 306 / 179 for that card at L70.
        return math.ceil(int(init.get(key) or 0) * mult / 1000.0)

    return _param(
        health=grow("health") + phase * 50,
        attack=grow("attack") + phase * 10,
        defense=grow("defense") + phase * 8,
        speed=int(init.get("speed") or 100),
        critical_rate=5 + rarity,
    )


def memory_board_dto(owned: dict, card_master: dict = None) -> dict:
    """MemoryBoardDto with every field the DTO declares present.

    The stored row in userCard only carries the parts the player has touched, so
    defaulting the whole block only when it is absent still leaves `unlock` and
    `complete` missing on any card that has one.

    ★★ 2026-10-24 用户反馈「战斗界面的技能贴图没映射」。

      MemoryBoardDto（dump.cs:454581）一共 6 个字段::

          parameter           MemoryBoardParameterResponseData
          skills              MemoryBoardSkillsResponseData      ← 之前是 null
          skill_release_count MemoryBoardSkillReleaseCountResponseData ← 之前是 null
          inherences          MemoryBoardInherencesResponseData   ← 之前是 null
          unlock              bool
          complete            bool

      `MemoryBoardSkillsResponseData`（dump.cs:454632）是五个 **技能 id 字符串**::

          skill0 / skill1 / skill2 / skill3 / leader

      而存档 userCard[].memory_board 里 `skills` 和 `skill_release_count`
      实际存的就是 JSON null。原来只 setdefault 了 parameter/time/unlock/
      complete，null 原样下发 —— 客户端拿到 skill0..3 全为 null，战斗里
      技能按钮就没有技能 id 可查，图标自然是空的。

      这里用 card 表卡面的 `skills` 补齐（卡面技能就是玩家默认拥有的技能）::

          card.skills = {group, leader, skill0, skill1, skill2, skill3}

      card 表没有这张卡时退回空串（客户端至少不会拿到 null）。
    """
    mb = owned.get("memory_board")
    if not isinstance(mb, dict):
        mb = {}
    mb.setdefault("parameter", {"speed": 0, "health": 0, "attack": 0, "defense": 0})
    mb.setdefault("time", {"reset": 0})
    mb.setdefault("unlock", False)
    mb.setdefault("complete", False)

    # ★ 三个之前漏掉的块：必须是对象，不能是 null
    if not isinstance(mb.get("skills"), dict):
        sk = (card_master or {}).get("skills") or {}
        mb["skills"] = {
            "skill0": sk.get("skill0") or "",
            "skill1": sk.get("skill1") or "",
            "skill2": sk.get("skill2") or "",
            "skill3": sk.get("skill3") or "",
            "leader": sk.get("leader") or "",
        }
    if not isinstance(mb.get("skill_release_count"), dict):
        mb["skill_release_count"] = {
            "skill0": 0, "skill1": 0, "skill2": 0, "skill3": 0, "leader": 0,
        }
    if not isinstance(mb.get("inherences"), dict):
        mb["inherences"] = {
            "inherence1": "", "inherence2": "",
            "inherence3": "", "inherence4": "",
        }
    return mb


def _card_dto(owned: dict, card_master: dict, level: int, phase: int,
              params: bm.BattleParams) -> dict:
    """BattleCardDto - field order from dump.cs:453721."""
    cid = card_master.get("card_id", "")
    return {
        "user_card_id": owned.get("user_card_id", ""),
        "card_id": cid,
        "name": card_master.get("name", ""),
        "level": int(level),
        "phase": int(phase),
        "skill_levels": _skill_levels_dto(owned, card_master),
        "parameter": player_parameters(card_master, card_master, level, phase),
        "ability_parameter": _param(0, 0, 0, 0),
        "memory_board": memory_board_dto(owned, card_master),
        "partner_skill": {"partner_skill_id": "", "sub_effects": []},
        # MUST be non-empty: BattleCardDto.OnAfterDeserialize (0x1A613FC) turns
        # an empty array into null and the client then feeds it to
        # `new List<string>(...)`, which throws. See _character_parts.
        # ★ 2026-10-21 用户反馈「战斗界面的服装和选择的卡面没有映射」。
        #   原来只按 character_id 取默认服（chr_xxx_body_01），所有卡长得一样；
        #   现在按 card.dresses 的 dress_id -> dress 表.resource_id 组装。
        "resource_ids": _card_parts(card_master),
        # ★ 2026-10-25：原来固定 []，客户端 CreateCharacterData @0x197650C 的
        #   `cbz x26` 直接跳过整段 -> 主线战斗一句角色语音都没有。
        #   数据来自 master voice 表的 BATTLE 类，见 battle_voice.py。
        "voice": battle_voice.build(cid),
    }


# ★ 2026-11-30：这个文件在**另一个目录**（D:\ag2work），不能只用 HERE。
#   优先级：AG2_DB_JSON > 同目录 octo_db.json > 原来的 Windows 路径。
#   Windows 上同目录没有该文件，所以解析结果仍是 D:\ag2work\octo_db.json，行为不变；
#   Linux 上把 octo_db.json 放到与 main.py 同目录即可。
DB_JSON = (os.environ.get("AG2_DB_JSON")
           or next((_p for _p in (os.path.join(HERE, "octo_db.json"),
                                  r"D:\ag2work\octo_db.json")
                    if os.path.exists(_p)),
                   os.path.join(HERE, "octo_db.json")))
_ASSET_NAMES = None


def asset_names() -> set:
    """Bundle names in the offline tree, for checking a card has art.

    Read once. 445 of the 1611 master card ids have no `img_card_{card_id}_{size}`
    bundle -- the art shipped under the colour-less stem instead
    (`myu_04_red_175` -> `img_card_myu_04_175_l`) -- so fielding one of those
    means the battle card art never resolves.
    """
    global _ASSET_NAMES
    if _ASSET_NAMES is None:
        try:
            with open(DB_JSON, "r", encoding="utf-8") as f:
                _ASSET_NAMES = {b.get("name") for b in
                                (json.load(f).get("assetBundleList") or [])}
        except (OSError, json.JSONDecodeError):
            _ASSET_NAMES = set()
    return _ASSET_NAMES


_DRESSES: Dict[str, str] = {}

# ★ 2026-10-24：skill_id -> max_level。用来把下发的技能等级夹到合法范围。
#
#   实测 bug：userCard.skill_levels 全是 5，但队伍 5 张卡的 skill1/skill2
#   在 skill 表里 `max_level=1`、`skill_level_list` 只有 1 项。客户端拿
#   level-1 去索引这个数组 -> 越界 -> 技能列表构建失败 -> 战斗界面的
#   技能图标和描述全部空白（用户 2026-10-24 报的就是这个）。
#
#   skill3 的 max_level 是 5，所以只有它躲过了这次越界。
_SKILL_MAX: Dict[str, int] = {}


def load_dresses(cfg: dict) -> None:
    """dress_id -> resource_id（7040 行）+ skill_id -> max_level（7516 行）。

    两张表都在这里加载，因为 build_quest_start 只调这一个函数。
    早退按表独立判断，任何一个空都要补。
    """
    global _DRESSES, _SKILL_MAX
    if not _DRESSES:
        for row in ((cfg.get("dress") or {}).get("data")) or []:
            if not isinstance(row, dict):
                continue
            did = row.get("dress_id")
            rid = row.get("resource_id")
            if did and rid:
                _DRESSES[did] = rid
    if not _SKILL_MAX:
        for row in ((cfg.get("skill") or {}).get("data")) or []:
            if not isinstance(row, dict):
                continue
            sid = row.get("skill_id")
            ml = row.get("max_level")
            if sid and isinstance(ml, int) and ml > 0:
                _SKILL_MAX[sid] = ml


def _skill_levels_dto(owned: dict, card_master: dict) -> dict:
    """BattleCardSkillLevelsResponseData，等级夹到 skill.max_level。

    ★ 见 _SKILL_MAX 的注释：越界会让客户端整组技能的图标/描述渲染失败。
      找不到 skill 行时不夹（保持原值），至少不要制造新的偏差。
    """
    lv = owned.get("skill_levels") or {}
    sk = card_master.get("skills") or {}
    out = {}
    for i in (1, 2, 3):
        sid = sk.get("skill%d" % i) or ""
        v = int(lv.get("skill%d" % i) or 1)
        mx = _SKILL_MAX.get(sid)
        if isinstance(mx, int) and mx > 0 and v > mx:
            v = mx
        out["skill%d" % i] = v
    return out


def _card_parts(card_master: dict) -> List[str]:
    """按**卡面**的 dress 组装战斗模型资源，而不是角色的默认服。

    链路（实测）：
        card.dresses[].dress_id
          -> dress 表.dress_id -> dress 表.resource_id
             non_04_green_175 (BODY) -> drs_non_04_green_175
             non_hair_175     (HAIR) -> chr_non_hair_175
             non_prop_175     (ACCE) -> prop_non_earring_175

    卡面没有 face，脸部仍用角色默认 chr_{cid}_face_01。
    任何一件资源不在资源树里就跳过；BODY 缺失时整卡回退默认服。
    """
    names = asset_names()
    char_id = card_master.get("character_id") or ""
    out: List[str] = []

    by_type: Dict[str, str] = {}
    for d in (card_master.get("dresses") or []):
        if not isinstance(d, dict):
            continue
        t = d.get("dress_type") or ""
        did = d.get("dress_id") or ""
        rid = _DRESSES.get(did) or ""
        if t and rid:
            by_type[t] = rid

    # ★ 2026-11-04：1★ 初始卡（wak_01_black_001 等）的 master dresses
    #   **只有 BODY**，没有 HAIR —— 客户端按 resource_ids 组模型时角色会缺头发。
    #   卡面没给 HAIR 时补角色默认头发 chr_{cid}_hair_001。
    #
    # ★★★ 2026-11-07 用户报「炎恋衣的头饰不显示」。
    #   「恋する炎衣」这套卡的专属「羽飾り」在 dress 表里是 **HAIR 槽**：
    #       sio_hair_261  type=1  chr_sio_hair_261  「フェニックスの羽飾り」
    #   （10 个角色各一件，见 dress 表 *_hair_261）
    #   但 card.dresses 里这些卡**只给了 BODY**：
    #       sio_04_green_261  dresses=[('BODY','sio_04_green_261')]
    #   于是这里直接退回 chr_{cid}_hair_001（默认头发），
    #   专属头饰永远加载不到 —— 战斗里就是「头饰不显示」。
    #
    #   先按卡号找 {char}_hair_{seq}：
    #       sio_04_green_261 -> sio_hair_261 -> chr_sio_hair_261
    #   全表 821 张缺 HAIR 的卡里，189 张能这样补回专属部件
    #   （炎恋衣 10 张全部命中，资源 10/10 在树里）；剩下 632 张确实
    #   没有专属部件，继续用默认头发 —— 与改动前行为一致。
    if "HAIR" not in by_type and char_id:
        _cid = str(card_master.get("card_id") or "")
        _p = _cid.split("_")
        _seq = _p[-1] if _p else ""
        _rar = _p[1] if len(_p) > 1 else ""
        # ★★★ 2026-11-07 用户报「吉良小百合的发饰在战斗区不显现」。
        #   发饰资源不一定叫 {char}_hair_{seq}，很多带稀有度后缀：
        #       say_03_red_020 -> say_hair_020_04 「天月のリーフフェザー」
        #   （3★ 卡借用 04 版，和上面 BODY 的 03->04 规则一致）
        #   还有 _05（5★）和 _00（特殊）两种。原来只试无后缀的名字，
        #   19 张卡因此全部退回 chr_{char}_hair_001（默认发型）——
        #   每章的「天月のオルタナ」3★ 就这样没了发饰。
        _cands = []
        if _seq:
            _cands.append(f"{char_id}_hair_{_seq}")
            if _rar == "03":
                _cands.append(f"{char_id}_hair_{_seq}_04")
            _cands.append(f"{char_id}_hair_{_seq}_05")
            _cands.append(f"{char_id}_hair_{_seq}_00")
        for _did in _cands:
            _rid = _DRESSES.get(_did) or ""
            if _rid and (not names or _rid in names):
                by_type["HAIR"] = _rid
                break
        if "HAIR" not in by_type:
            for c in (f"chr_{char_id}_hair_001", f"chr_{char_id}_hair_01"):
                if not names or c in names:
                    by_type["HAIR"] = c
                    break

    # ★ 穷举过 card.dresses 里实际出现的 dress_type，只有这 5 种：
    #     BODY 1611 / HAIR 843 / ACCE_EAR 151 / ACCE_EYE 53 / ACCE_NECK 2
    #   （ACCE_HEAD / ACCE_HAND / ACCE_BACK / ACCE_FACE 在 card 数据里一次都没有，
    #     之前漏了 ACCE_EYE —— 眼镜类配件，nao_glasses_001_bekkou 这种）
    #
    # ★★★ 配件不在这里追加！它们统一在函数末尾、**face 之后**追加
    #   （见下面 2026-11-05「头掉地上」那条注释）。客户端按位置装配，
    #   配件排在 face 前面会把脸挤到第 4 位，头直接掉在脚边。
    for t in ("BODY", "HAIR"):
        rid = by_type.get(t)
        if rid and (not names or rid in names):
            out.append(rid)

    # BODY 没拿到 -> 这套卡面的模型不全，整卡退回默认服，避免半身
    # ★★★ 2026-11-05 用户报「角色服装有些始终对不上卡面」：
    #   master.card 里有 53 张卡的 `dresses` 是**空数组**（降临/特殊卡，
    #   card_category=2）。其中 34 张在资源树里其实有现成的模型：
    #       8 张  drs_{card_id}            例 miy_04_green_225
    #      26 张  去色版 drs_{char}_{num}_{seq}  例 sio_04_white_225 -> drs_sio_04_225
    #   原来这里一律回退默认服，战斗里穿的是角色默认衣服，和卡面完全不同。
    #   现在先按 card_id 直接找模型，找不到才回退。
    #   （剩下 19 张 _225 的 _03 版和 15 张 _327 在资源树里确实没有模型，
    #     只能继续用默认服 —— 不是判定逻辑的问题。）
    _fell_back = False
    if not any(r.startswith("drs_") for r in out):
        _cid = str(card_master.get("card_id") or "")
        _cands = ["drs_%s" % _cid]
        _p = _cid.split("_")
        if len(_p) >= 4:
            # {char}_{num}_{colour}_{seq} -> 去色版 {char}_{num}_{seq}
            _cands.append("drs_%s_%s_%s" % (_p[0], _p[1], _p[3]))
            # ★ 03 版（未进化稀有度）资源树里没有自己的 drs_ 模型，
            #   但和 04 版是**同一张卡**（name / description / 卡面图完全相同），
            #   直接借用 04 版的模型。19 张 225 卡全部命中。
            if _p[1] == "03":
                _cands.append("drs_%s_04_%s_%s" % (_p[0], _p[2], _p[3]))
                _cands.append("drs_%s_04_%s" % (_p[0], _p[3]))
        for _cand in _cands:
            if _cand in names:
                out.insert(0, _cand)      # BODY 必须在最前，face 之前
                break
        else:
            out = _character_parts(char_id)
            _fell_back = True             # 默认服已含 face，别再追加

    # ★★★ 2026-11-05 用户报「头掉地上」：配件必须排在 **face 之后**。
    #   官方 questStart 模板的顺序是 body -> hair -> face（没有配件时）。
    #   客户端按 resource_ids 的位置装配部件，之前顺序是
    #   body -> hair -> ACCE_EAR -> face，face 被挤到第 4 位，
    #   头部部件装配错位，头直接掉在脚边。
    if not _fell_back:
        # ★ 2026-11-07 用户报「战乙女的抽卡模型对不上」。
        #   「闇の戦乙女」系列每套都有自己的脸（dress 表 miy_face_225
        #   -> chr_miy_face_225「美弥花の顔」），官方 sub_model 里的顺序是
        #       drs_*_225, chr_*_hair_225, chr_*_face_225, chr_*_wpn_003_225
        #   这里原来无条件追加 chr_*_face_01（默认脸），所以战斗模型
        #   永远长着默认脸。卡面自带 FACE 时优先用卡面的。
        _face = by_type.get("FACE")
        if _face and (not names or _face in names):
            out.append(_face)
        else:
            for c in (f"chr_{char_id}_face_01", f"chr_{char_id}_face_001"):
                if not names or c in names:
                    out.append(c)
                    break

    for t in ("ACCE_EAR", "ACCE_EYE", "ACCE_NECK"):
        rid = by_type.get(t)
        if rid and (not names or rid in names):
            out.append(rid)

    # ★★★ 2026-11-07 用户报「战斗卡面的模型的头饰无法正常显示」。
    #
    #   角色固有的动物部件（兽耳 / 尾巴 / 角）**不在任何 dress 表里**：
    #     dress 表 7039 行 —— anml 相关 0 行
    #     userDress 7040 条 —— anml 相关 0 条
    #     但资源树里有 42 个 chr_*_anml_*（22 个角色，每人 1~2 个）
    #   所以凡是「按 dress 组装」的路径都永远拿不到它 —— 战斗模型一律少了
    #   这对耳朵，看起来就是「头饰显示不出来」。
    #
    #   官方 questStart 样本里它是**排在 resource_ids 最后**的：
    #     drs_nao_00_cmn_175, chr_nao_face_01, chr_nao_hair_175,
    #     prop_nao_earring_175, chr_nao_anml_01
    #   所以这里也追加在最后，位置和官方一致。
    #
    #   用 01 版：22 个角色里 6 个只有 _01、16 个有 _01+_02，
    #   _01 是通用默认；_02 是特定形态，卡面数据里没有对应字段，不能猜。
    #   回退默认服（_fell_back）时同样要加 —— 那条路径的 out 是
    #   [body, hair, face]，追加在最末仍是官方顺序，不会顶掉 face。
    for c in (f"chr_{char_id}_anml_01", f"chr_{char_id}_anml_02"):
        if not names or c in names:
            out.append(c)
            break

    return out


def _character_parts(character_id: str) -> List[str]:
    """Model bundle names for a character, picking only ones that shipped.

    `BattleCardDto.resource_ids` must be NON-EMPTY. Its
    OnAfterDeserialize (0x1A613FC) does:

        if (resource_ids != null && resource_ids.Length == 0)
            resource_ids = null;          // 空数组被主动改写成 null

    and the very next use is `new List<string>(data.main.resource_ids)` in
    BattleStartDataBuilder.CreateCharacterData (0x1882EB4, the call site is
    0x1883180), which throws

        ArgumentNullException: Value cannot be null. (Parameter 'collection')

    That is the crash on 出撃 -- `[]` is worse than omitting the field.

    The parts are not uniform across characters, so each family is probed in
    order and only names present in the offline tree are returned.
    """
    names = asset_names()
    out = []
    # ★ 2026-11-05：顺序改成 body -> hair -> face。
    #   客户端按 resource_ids 的位置装配部件，官方顺序是 body/hair/face；
    #   原来是 body/face/hair，回退默认服时 face 落在第 2 位，头部错位。
    for family, cands in (
        ("body", (f"chr_{character_id}_body_01", f"chr_{character_id}_body_001")),
        ("hair", (f"chr_{character_id}_hair_001", f"chr_{character_id}_hair_01")),
        ("face", (f"chr_{character_id}_face_01", f"chr_{character_id}_face_001")),
    ):
        for c in cands:
            if not names or c in names:
                out.append(c)
                break
        else:
            # fall back to any bundle in that family for this character
            prefix = f"chr_{character_id}_{family}"
            hit = sorted(n for n in names if n.startswith(prefix))
            if hit:
                out.append(hit[0])
    return out


def pick_deck(cfg: dict, size: int = 5, sub_size: int = 4) -> List[dict]:
    """Choose the battle team out of the owned cards.

    Every slot must be one the client can draw: `_deck_card_dto` sends the
    master card_id and the client derives `img_card_{card_id}_l` from it, so a
    card whose art shipped under another name would render blank. Cards with
    their own art therefore sort first; rarity and level break ties.

    5 is the team size the チーム選択 screen shows and `userDeck` carries.
    """
    owned = ((cfg.get("userCard") or {}).get("cards")) or []
    master = {c.get("card_id"): c
              for c in ((cfg.get("card") or {}).get("data")) or []}
    names = asset_names()
    scored = []
    for o in owned:
        cid = o.get("card_id") or ""
        cm = master.get(cid)
        if not cm:
            continue
        lv = int(o.get("level") or 1)
        # `_m`, not `_s`: the battle card cut-in loads
        # Image.GetCardFullSmall = 'img_card_{0}_m', and
        # BattleSkillAnimation.IsCardCutinSkill (0x1BE48E0) gates on
        # IsAssetBundleExists("img_card_{cid}_m") at 0x1BE49D4. `_s` is only
        # used for list thumbnails, so it is a superset that proves nothing.
        has_art = 1 if (not names or f"img_card_{cid}_m" in names) else 0
        scored.append((has_art, int(cm.get("rarity") or 0) * 1000 + lv, o, cm))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    out = []
    mains = scored[:size]
    rest = scored[size:]
    # Partner cards. `sub` has to be non-empty or the client nulls the array and
    # then walks it -- see _deck_card_dto. They are also where the 30%/36%
    # partner bonus comes from, so fielding them is what the guides assume.
    for i, (_art, _score, o, cm) in enumerate(mains):
        lv = int(o.get("level") or 1)
        ph = int(o.get("phase") or 0)
        subs = []
        if rest:
            for j in range(sub_size):
                _a2, _s2, o2, cm2 = rest[(i * sub_size + j) % len(rest)]
                subs.append(_card_dto(o2, cm2, int(o2.get("level") or 1),
                                      int(o2.get("phase") or 0), None))
        out.append(_deck_card_dto(o, cm, lv, ph, subs))
    return out


def deck_cards_from_user_deck(cfg: dict, slots: List[dict],
                              user_cards) -> List[dict]:
    """把存档里的 `userDeck.deck[].cards` 转成 BattleDeckCardDto[]。

    ★ 2026-10-24 用户反馈「战斗队伍和预选的队伍完全不一样」。
      根因：`build_quest_start` 一直调 `pick_deck(cfg)` —— 那是**服务端按
      crc32 自己挑的一套卡**（挑有立绘、稀有度高的），和玩家在
      「チーム選択」里编的队伍没有关系。存档 `userDeck.deck[0].cards`
      里其实一直是玩家的真实编成，只是从来没人读它。

    存档结构（每一项就是编成界面的一格）::

        {"main": {"user_card_id": "...", "card_id": "tum_04_red_020"},
         "sub":  [{"user_card_id": "...", "card_id": "tum_05_red_020"}, ...]}

    `sub` 必须非空 —— BattleDeckCardDto.OnAfterDeserialize (0x1A61498) 会把
    空数组还原成 null，客户端随后 `new List<T>(null)` 抛
    ArgumentNullException（见 _deck_card_dto 的 docstring）。
    所以某一格的 sub 为空时整格跳过，而不是发一个空数组过去。

    ★ 2026-11-02：这里必须先 `load_dresses(cfg)`。
      `_skill_levels_dto` 靠 `_SKILL_MAX` 把等级夹到 skill.max_level，
      而 `_SKILL_MAX` 只在 `build_quest_start` 里加载。main.py 的
      `_h_quest_start` 是**先**调本函数生成 deck_cards、**后**调
      `build_quest_start`，所以生成时 `_SKILL_MAX` 还是空的，5/5/5 原样
      下发。客户端 `CreateSkillDataBase` -> 0x1ACF278 的
      `cmp Count(level_list), level; b.ge` 直接返回 null：skill1/skill2
      的 skill_level_list 只有 1 项，等级 5 越界，整组技能不显示。
      实测 4 个角色只出 skill3（它的 max_level 是 5），紫发三个技能全丢。
    """
    load_dresses(cfg)
    master = {c.get("card_id"): c
              for c in ((cfg.get("card") or {}).get("data")) or []}
    by_ucid = {}
    for c in (user_cards or []):
        if isinstance(c, dict) and c.get("user_card_id"):
            by_ucid[c["user_card_id"]] = c

    def one(ref):
        if not isinstance(ref, dict):
            return None
        ucid = ref.get("user_card_id") or ""
        cid = ref.get("card_id") or ""
        owned = by_ucid.get(ucid) or {}
        if not cid:
            cid = owned.get("card_id") or ""
        cm = master.get(cid)
        if not cm:
            return None
        lv = int(owned.get("level") or 1)
        ph = int(owned.get("phase") or 0)
        return _card_dto(owned, cm, lv, ph, None)

    out = []
    for slot in (slots or []):
        if not isinstance(slot, dict):
            continue
        main = one(slot.get("main"))
        if main is None:
            continue
        subs = []
        for s in (slot.get("sub") or []):
            d = one(s)
            if d is not None:
                subs.append(d)
        if not subs:
            continue
        # ★ 2026-11-18 用户规则：战斗分前排/后排。
        #   TeamFormationType = NONE(0) / FRONT(1) / BACK(2) / ASSIST(3)
        #   （dump.cs:811346）。编成第 1 格是前排队长，其余为后排。
        #   原来写死 0(NONE)，客户端战斗里所有卡都没有前后排。
        out.append({
            "main": main,
            "sub": subs,
            "skill_ai_id": "",
            "formation": (1 if not out else 2),
        })
    return out


def _deck_card_dto(owned: dict, card_master: dict, level: int, phase: int,
                   subs: Optional[List[dict]] = None) -> dict:
    """BattleDeckCardDto - dump.cs:453820.

    A slot is NOT a card: the client reads `deck_cards[i].main` and
    `deck_cards[i].sub`, so putting a bare BattleCardDto here leaves `main` null.

    `sub` MUST NOT be empty. BattleDeckCardDto.OnAfterDeserialize (0x1A61498)
    is

        ldr x8, [x0, #0x18]      ; sub
        cbz x8, #0x1a614a8
        ldr x8, [x8, #0x18]      ; Array.Length
        cbz x8, #0x1a614ac       ; length == 0
        ret
     0x1a614ac:
        str xzr, [x0, #0x18]     ; sub = null

    so `"sub": []` is exactly as fatal as omitting the field, and
    BattleStartDataBuilder.CreateCharacterData (0x1882EB4) walks the array
    (0x1883494 `ldr x27, [x19, #0x18]`). That walk is the crash the game's own
    log shows on 出撃:

        ArgumentNullException: Value cannot be null. (Parameter 'collection')
          System.Collections.Generic.List`1[T]..ctor(IEnumerable`1[T] collection)
          Network.BattleStartDataBuilder.CreateCharacterData(BattleDeckCardDto, ...)

    The only way through is to send real partner cards.
    """
    return {
        "main": _card_dto(owned, card_master, level, phase, None),
        "sub": subs or [],
        "skill_ai_id": "",
        "formation": 0,               # TeamFormationType.NONE
    }


_FALLBACK_BOSS = {
    "chr": "01_01",
    "set": "bos01",
    "resource_ids": {
        c: [f"chr_bos01_01_body_{c}", f"chr_bos01_01_face_{c}",
            f"chr_bos01_01_hair_{c}"]
        for c in ("red", "blue", "green", "black", "white")
    },
    "icons": {c: f"bos01_01-{c}"
              for c in ("red", "blue", "green", "black", "white")},
}


def _pick_boss(stage: dict, index: int, colour: str) -> dict:
    """A boss that has every part it needs in `colour`.

    `resource_ids` is stored per colour because the parts are not uniform across
    bosses -- some have `body_red`/`face_red`/`hair_red`, others only
    `body_red`/`face`/`hair`, and some have no `face` at all. Sending a name
    that never shipped makes the client's load coroutine wait forever: no
    exception, no log line, 30 fps, screen frozen.
    """
    table = load_boss_table()
    # ★★★ 2026-11-04 用户报「战斗系统不合理，小怪被当成 BOSS 放大了」。
    #   原来是 stable_hash(stage_id) 随机挑 —— 第1章可能抽到 bos21 / bos41
    #   这种大体型，height 一放大就像一只巨型小怪；而且同一章每关都不一样。
    #
    #   ★ 章节匹配必须排在颜色过滤**前面**：很多 boss 只有单一颜色
    #   （bos02_01 只有 black），先按 colour 过滤会把整章的唯一 boss 滤掉，
    #   又退回随机（实测 n_002_btl_006 就抽成了 boss_41_01_blue）。
    #   颜色对不上时由 build_enemy 改用该模型自带的颜色。
    _sid = str(stage.get("stage_id") or "")
    _ch = 0
    for _p in _sid.split("_"):
        if _p.isdigit() and len(_p) == 3:
            _ch = int(_p)
            break
    # ★★★ 2026-11-07 用户质疑「你确定这个关卡是这个角色吗」—— 之前的
    #   「章节号 N -> bosN」是**猜的**，第3章因此塞了第4/5章才登场的
    #   bos03_01。唯一有官方依据的来源是**剧情脚本**：每章剧本里
    #   `[actor ... body=chr_bosNN_MM_...]` 出现的就是这一章真正登场的 BOSS。
    #   把 3090 条剧本按 main_NN_* 分章扫描，取该章出现的编号最大的 BOSS：
    #       第2章 02_01   第3章 02_01   第4章 03_01   第5章 03_01
    #       第6章 04_01   第7~10章 12_01  第12章 12_02
    #   第1章剧本里根本没有 chr_bos*（纯对话），第11/13/14章的目标模型
    #   缺战斗动画或 HUD 图标（bos23_01/bos30_01 无 mot_bat_*；bos10_02/
    #   bos10_03 无 img_chr_*），客户端加载会卡住或崩，暂时不入表。
    if _ch:
        _want = CHAPTER_BOSS.get(_ch)
        if _want:
            _hit = [e for e in table if str(e.get("chr")) == _want]
            if _hit:
                return _hit[0]
    if _ch:
        _prefix = "%02d_" % _ch
        _by_ch = [e for e in table
                  if str(e.get("chr") or "").startswith(_prefix)
                  and (e.get("resource_ids") or {})]
        if _by_ch:
            return _by_ch[index % len(_by_ch)]
    usable = [e for e in table if colour in (e.get("resource_ids") or {})]
    if not usable:
        usable = [e for e in table if e.get("resource_ids")]
    if not usable:
        return _FALLBACK_BOSS
    key = _stable_hash(_sid) % len(usable)
    return usable[(key + index) % len(usable)]


def _is_boss_stage(cfg: dict, stage: dict) -> bool:
    """这一关是不是「Boss 关」——决定客户端走不走 BOSS 战界面。

    ★★★ 2026-11-04 用户要求「按照官方数据映射小怪和 boss 关卡」。

      官方数据就在 `stage.sub_title` 里（客户端 Documents 的 master 分片
      也带这个字段，值只有这几种）：
        · `BOSS`   —— Boss 关          2854 个
        · `BATTLE` —— 普通战斗关（小怪） 1733 个
        · `STORY`  —— 剧情关           943 个
        · `''`     —— 新版主线入口占位（main1_01 这种，见下方 ★）

      ★ 2026-11-04 更正（此前这段注释写反了，用户当场指出）：
        主线**确实有** BOSS 关，全在官方「部」体系里：
          第1部 main_0XXf/s → n_XXX_btl_YYY   95 个 BOSS
          第2部 main2_0XXf/s → n2_XXX_btl_YYY 11 个 BOSS
          第3部 main3_0XXf/s → n3_XXX_btl_YYY 10 个 BOSS
          第4部 main4_0Xf/s  → n4_XXX_btl_YYY  0 个 BOSS
        BOSS 不固定在章末：例如第1章 n_001_btl_008（f 段中段）、
        n_001_btl_014 / n_001_btl_018 都是 BOSS，中间夹着 BATTLE 关。
        所以只能**逐关**读 sub_title，不能按「每章最后一关」推断。

      ★★ `main1`~`main14` 那套（mainX_NN / mainX_NN_story，共 243 关）
        是数据全空的占位章（conditions / first_time_rewards 全空、
        等级 exp 完美等差、描述是中文概括），不是官方数据。
        2026-11-04 已按用户拍板从 `quest_chapter` 移除入口，
        客户端主线只剩官方 4 部；这 243 关的 stage/area 记录保留不删。

      映射规则：
        sub_title == "BOSS"  -> Boss 关（bos* 模型 + height 600 + BOSS 界面）
        其它                  -> 普通关（ene*/tur*/rat*/bir* 小怪 + height 60）

      注意 master 里没有 `enemy_group_set` 表（0 行），官方客户端也不带
      敌人明细（masterGet 的 147 个 key 里没有 enemy*），所以「这一关出
      哪只怪」只能用 stable hash 在同类里挑，但「是 Boss 关还是小怪关」
      完全按官方 sub_title，不再靠猜测。
    """
    return str(stage.get("sub_title") or "").upper() == "BOSS"


# ★★★ 2026-11-07 每章真正登场的 BOSS —— 从 3090 条剧情脚本推导，不是猜的。
#
#   来源：剧本里 `[actor ... body=chr_bosNN_MM_...]` 的 body 就是这一章
#   登场的那只怪。按 main_NN_* 分章扫描，取该章出现的编号最大的 BOSS：
#       第2章 {'02_01':3,'01_01':1} -> 02_01
#       第3章 {'02_01':1}           -> 02_01
#       第4章 {'02_01':4,'03_01':1} -> 03_01
#       第5章 {'03_01':8,'02_01':5} -> 03_01
#       第6章 {'03_01':8,'02_01':6,'04_01':2} -> 04_01
#       第7章 {'12_01':4,'04_01':3} -> 12_01
#       第8章 {'12_01':2}           -> 12_01
#       第9章 {'12_01':14}          -> 12_01
#       第10章 {'12_01':2,'02_01':2}-> 12_01
#       第12章 {... '12_02':3 ...}  -> 12_02
#   不入表的章：第1章剧本里没有 chr_bos*（纯对话）；
#     第11章 bos23_01 / 第14章 bos30_01 缺 mot_bat_* 战斗动画；
#     第13章 bos10_02 缺 img_chr_* HUD 图标（resource_icon 为空会让
#     Image.GetCardIcon 抛 ArgumentOutOfRangeException）。
#     这四章继续走下面的旧兜底逻辑。
CHAPTER_BOSS = {
    2: "02_01", 3: "02_01",
    4: "03_01", 5: "03_01",
    6: "04_01",
    7: "12_01", 8: "12_01", 9: "12_01", 10: "12_01",
    12: "12_02",
}


_MAJOR_BOSS_CACHE: Dict[str, str] = {}


def _major_boss_id(cfg: dict, area_id: str) -> str:
    """这一章（f/s 两段合并）**最后一个** BOSS 关的 stage_id。

    ★★★ 2026-11-04 用户指出「小 boss 不是 boss，只有特殊才是 boss」。
      官方 `sub_title` 只标了 BOSS / BATTLE / STORY，没分大小；但每章的
      BOSS 关是一个递增序列：
        第1章  n_001_btl_008 / 014 / 018        （3 个）
        第2章  n_002_btl_006 / 015 / 024 / 031  （4 个）
        第4章  ... / 035 / 039                  （5 个）
        第12章 ... / 027 / 029 / 030 / 033 / 036（7 个）
      最后一个才是章节 BOSS（走 BOSS 战界面），前面那些是中段精英。
      所以「特殊 BOSS」= 同章 BOSS 序列里的最后一个。
    """
    if area_id in _MAJOR_BOSS_CACHE:
        return _MAJOR_BOSS_CACHE[area_id]
    prefix = area_id[:-1] if area_id[-1:] in ("f", "s") else area_id
    rows = [r for r in (((cfg.get("stage") or {}).get("data")) or [])
            if isinstance(r, dict)
            and str(r.get("area_id") or "").startswith(prefix)
            and str(r.get("sub_title") or "").upper() == "BOSS"]
    rows.sort(key=lambda r: r.get("sequence") or 0)
    last = str(rows[-1].get("stage_id") or "") if rows else ""
    _MAJOR_BOSS_CACHE[area_id] = last
    return last


def _is_major_boss(cfg: dict, stage: dict) -> bool:
    """是不是该章的最终 BOSS（只有它才走 BOSS 战界面）。

    `col_*`（第二特训场）例外：它 4 关都是独立的 BOSS 战，不参与「每章最后一个」
    的判定，否则只有 _04 会被当成 BOSS。
    """
    sid = str(stage.get("stage_id") or "")
    if sid.startswith("col_"):
        return True
    return (_major_boss_id(cfg, str(stage.get("area_id") or "")) == sid)


MOB_TABLE_PATH = os.path.join(HERE, "mob_table.json")
MOB_TABLE = []


def load_mob_table(path: str = MOB_TABLE_PATH) -> List[dict]:
    """普通小怪（ene01/02/03 人形 + tur01 / rat01 / bir04 兽形）。

    ★★★ 2026-11-04 用户指出「不可能没有小怪模型」—— 确实有：
      资源树里 `chr_ene01_*` / `chr_ene02_*` / `chr_ene03_*` / `chr_tur01_*`
      / `chr_rat01_*` / `chr_bir04_*` 都是按 body/face/hair + 颜色切好的小怪
      模型，共 26 个编号。mob_table.json 由 bundle 清单反查生成
      （tools 里可重新生成，见 docs）。
    这些是「小怪」；`bos*` 才是 Boss。Boss 关用 bos，普通关用这些。
    """
    global MOB_TABLE
    if MOB_TABLE:
        return MOB_TABLE
    try:
        with open(path, "r", encoding="utf-8") as f:
            MOB_TABLE = json.load(f)
    except (OSError, json.JSONDecodeError):
        MOB_TABLE = []
    return MOB_TABLE


def _pick_mob(stage: dict, index: int, colour: str) -> dict:
    """按颜色挑一只小怪；没有该颜色就退回任意可用的一只。

    ★ 2026-11-04：必须同时有 **图标**（icons[colour]）。客户端
      MeloResourceDefine.Image.GetCardIcon 的兜底是
      `cardId.Substring(0, cardId.Length - 3)`，resource_icon 为空串时
      直接 ArgumentOutOfRangeException，整个 questStart 失败 ——
      表现就是「这关打过一次就再也进不去」。mob_table 已把没图标的
      (模型,颜色) 组合清掉，这里再挡一层。
    """
    table = load_mob_table()
    usable = [e for e in table
              if colour in (e.get("resource_ids") or {})
              and (e.get("icons") or {}).get(colour)]
    if not usable:
        usable = [e for e in table
                  if (e.get("resource_ids") or {})
                  and any((e.get("icons") or {}).values())]
    if not usable:
        return _FALLBACK_BOSS          # 极端兜底：连小怪表都没有
    key = _stable_hash(stage.get("stage_id", "")) % len(usable)
    return usable[(key + index) % len(usable)]


def build_enemy(stage: dict, enemy_index: int, level: int, is_boss: bool,
                seq: int = 0, use_boss_model: Optional[bool] = None,
                force_big_boss: bool = False) -> dict:
    """BattleWaveEnemiesResponseData - field order from dump.cs:454034.

    ★ 2026-11-04 拆分两个概念（用户：「小 boss 不是 boss，只有特殊才是 boss」）：
        use_boss_model —— 用不用 bos* 大模型 + Boss 属性（中段精英也要用）
        is_boss        —— 下发字段，客户端拿它选 BOSS 战界面（只有章节最终 BOSS 为 True）
      不传 use_boss_model 时退回旧行为（两者相同）。

    GEN: stats. No local source carries enemy parameters, so they are derived
    from the stage's appropriate_level with the same shape as a player card of
    that level, nudged by the boss flag. The model id, attribute and weak
    weapons are the real part - they come from the shipped asset roster.
    """
    # ★★★ 2026-11-03：优先用关卡自己的 attribute。
    #   以前是无条件 `(sequence + enemy_index) % 5` —— 敌人属性跟关卡无关，
    #   第二特训场的 col_swo_sho_bir_020_*（attribute=[6] ULTIMA）也因此
    #   选不到 bir05（鸟型 Boss 中唯一只有 ultima 色体的那一个）。
    #   stage.attribute 非空的关卡（col_* 系列都有）按真实值走；
    #   空的（main3_01 / vtc_1_01 等）保持原来的算法，行为不变。
    if use_boss_model is None:
        use_boss_model = is_boss
    _is_tutorial = str(stage.get("stage_id", "")) == "n_000_btl_001"
    _stage_attrs = stage.get("attribute") or []
    if _stage_attrs:
        attr = int(_stage_attrs[0])
    else:
        attr = int(stage.get("sequence", 1) + enemy_index) % 5
    colour = ATTR_COLOUR.get(attr, "red")
    # ★★★ 2026-11-05 用户要求「把小怪也换掉」：教程关不再用 tur01（教程木偶），
    #   和第一章第一关 n_001_btl_001 用同一批小怪 ——
    #   颜色取那一关的 green（attribute=2），选怪 hash 也用那一关的 stage_id。
    #   `_pick_mob` 是按 stage_id 的 stable hash 选怪的，所以只要喂它
    #   n_001_btl_001，选出来的就是 rat01/bir04/ene01 这一批。
    _mob_stage = stage
    if _is_tutorial:
        attr = 2
        colour = ATTR_COLOUR.get(2, "green")
        _mob_stage = dict(stage, stage_id="n_001_btl_001")
    # ★ 2026-11-04：Boss 关用 bos*，普通关用小怪（ene/tur/rat/bir）。
    boss = _pick_boss(_mob_stage, enemy_index, colour) if use_boss_model \
        else _pick_mob(_mob_stage, enemy_index, colour)
    bos, boss_set = boss["chr"], boss["set"]
    # ★ 2026-11-04：章节锁定的 boss 可能没有关卡属性对应的颜色
    #   （bos02_01 只有 black）。这时改用模型自带的第一个颜色，
    #   否则 resource_ids 会是空数组，客户端加载协程会一直等下去。
    _parts_map = boss.get("resource_ids") or {}
    if colour not in _parts_map and _parts_map:
        colour = next(iter(_parts_map))
    boss_parts = _parts_map.get(colour) or []
    boss_icon = (boss.get("icons") or {}).get(colour) or ""
    # ★ 2026-11-04 兜底：resource_icon 绝不能是空串。客户端 GetCardIcon 的
    #   兜底是 Substring(0, len-3)，空串会抛 ArgumentOutOfRangeException，
    #   questStart 整个失败（见 _pick_mob 的注释）。
    if not boss_icon:
        _ic_map = boss.get("icons") or {}
        if _ic_map:
            boss_icon = next(iter(_ic_map.values()))

    # a level-L player card lands around these numbers; enemies sit near it
    lvl = max(1, level)
    hp = int(320 + lvl * 46)
    atk = int(58 + lvl * 9.2)
    df = int(30 + lvl * 4.4)
    # ★★★ 2026-11-05 用户要求「血量调低一点」：
    #   教程关小怪和第一章同一批模型，但血量压到 150
    #   （通用公式 320+lvl*46 在这里是 366，150 ≈ 41%）。
    #   atk/df 保持第一章的公式值（67 / 34），让教程脚本的教学技能
    #   两下能打死第一只，同时不把敌人做成 80 血那种一碰就碎的纸片。
    if _is_tutorial:
        hp = 150
    if use_boss_model:
        hp *= 3
        atk = int(atk * 1.15)
        df = int(df * 1.15)

    # ★ 2026-11-03 用户要求：第二特训场的 Boss「生命值调高一点」。
    #   只对 col_* 关卡（第二特训场）生效，主线 / 虚拟塔不受影响。
    #   appropriate_level=1 时普通公式只有 366、Boss ×3 = 1098，
    #   对一只巨型 Boss 太脆，固定给 100000。
    # ★ 2026-11-04：Boss HP 按关卡难度递增（以前 4 关统一 100000，
    #   EXPERT 和 EASY 一样脆）。和 build_quest_start 里的 _col_lv 对齐：
    #   EASY 10万 / NORMAL 20万 / HARD 40万 / EXPERT 80万。
    if str(stage.get("stage_id", "")).startswith("col_") and use_boss_model:
        _sfx = str(stage.get("stage_id", ""))[-2:]
        hp = {"01": 100000, "02": 200000,
              "03": 400000, "04": 800000}.get(_sfx, 100000)

    weak = [int((attr + 2) % 6), int((attr + 4) % 6)]
    # 中段小 boss 也走 bos* 模型，enemy_id 前缀跟着模型走（不是 is_boss 走），
    # 否则会出现「mob_01_01 但资源是 chr_bos01_01」的自相矛盾 id。
    #
    # ★★★ 2026-11-05 用户报「最后一个怪锁血」：原来 enemy_id 是
    #   `mob_{编号}_{颜色}`，**没有序号**。同一场战斗里 mob_01_green 会在
    #   第一波第 3 只和第二波第 1 只同时出现 —— 客户端按 enemy_id 索引敌人，
    #   两个波次撞 id 后血量状态串了，表现就是某个怪打不动。
    #   官方 enemy_id 一定带序号：m11_ene02_01_white_01 / m10_ene01_02-01_white_01。
    #   这里补上全局唯一序号（调用方按 波次*10+序号 传入）。
    enemy_id = (f"{'boss' if use_boss_model else 'mob'}_{bos}_{colour}"
                f"_{int(seq) + 1:02d}")

    # ★ 2026-11-05 官方 questStart 模板每只敌人 **6 个 skill_wrapper_ids**，
    #   我们之前只发 2 个（BOSS 3 个），技能栏是空的。
    skills = []
    for slot in range(1, 7 if not is_boss else 8):
        skills.append({
            "skill_id": f"en_{bos}_{slot:02d}",
            "name": "",
            "description": "",
            "battle_target": 0,
            "skill_type": 1,
            "resource_id": "",
            "sub_motion_list": [],
            "icon_resource_id": "",
            "max_level": 1,
            "effect": {"effect_list": [], "cool_down": 3},
            "stage_model_id": "",
            "enemy_skill_wrapper_id": f"en_{bos}_{slot:02d}",
            "enemy_charge_skill_id": "",
        })

    dto = {
        "enemy_id": enemy_id,
        "attribute": ATTR_NAME.get(attr, "RED"),
        "weak_weapon_types": weak,
        "enemy_ai": enemy_ai_dto(),
        "level": int(lvl),
        "name": stage.get("name", ""),
        # ★ 2026-10-21 用户要求去掉 BOSS 进场旋转 180° 的动画。
        #   animation_type 已经是 0（NORMAL），旋转仍在 -> 再看 is_boss：
        #   客户端拿到 is_boss=true 会播 BOSS 专属进场。这里只改**下发值**，
        #   服务端内部的 is_boss（技能槽数量等）照旧。
        # ★★★ 2026-11-03 用户要求：第二特训场要用 **BOSS 战界面**
        #   （顶部 BOSS 血条、原版截图那种布局）。
        #
        #   `BattleWaveEnemiesResponseData.is_boss` 就是客户端选 BOSS 战 UI 的开关。
        #   2026-10-21 之所以写死 False，是为了去掉 BOSS 进场时那个 180° 旋转
        #   —— 但那是靠这个字段控制的；真正的进场动画开关是下面单独的
        #   `animation_type`（0 = NORMAL）。现在把 is_boss 恢复成按关卡判断，
        #   animation_type 继续保持 0，就能「有 BOSS 界面、不播旋转」。
        #
        #   只对 col_*（第二特训场）打开，主线和虚拟塔的敌人保持原样。
        # ★★★ 2026-11-03：必须用传进来的 is_boss，不能只看 stage_id。
        #   「移到 3 号位」要发 3 只敌人，前两只必须是普通敌人；
        #   原来这里无条件按 stage_id 判 True，前两只也会变成 Boss。
        # ★ 2026-11-04：is_boss 现在由调用方按「Boss 关 + 最后一波最后一敌」
        #   算好再传进来（见 _is_boss_stage）。原来这里只认 col_*，主线
        #   的 Boss 关永远拿不到 BOSS 战界面。
        "is_boss": bool(is_boss),
        "parameter": _param(hp, atk, df, int(80 + lvl)),
        "idle_camera_resource_id": "",
        "model": {
            # built from bundles that exist, see _pick_boss
            "resource_ids": boss_parts,
            # ★ 2026-11-03 用户要求「模型要很大」。
            #   height 是模型高度（int），原来写死 100 —— 对普通敌人够用，
            #   对第二特训场这只鸟型 Boss 显得小。放大到 300。
            # ★★★ 2026-11-04 用户报「小怪模型太小 / 小怪被当成 BOSS 放大」。
            #   标尺来自官方 master 的 sub_model 表：角色模型 height = 157（厘米，
            #   213/237 行都是 157，其余 140~169），所以 height 的单位就是厘米。
            #     小怪 60  = 0.6 米，只有角色的 0.38 倍 → 屏幕上小得看不清
            #     Boss 600 = 6 米，是角色的 3.8 倍 → 小体型的 bos* 被硬撑成巨物
            #   改成：小怪 150（≈角色身高），Boss 300（2 倍角色，原版大 Boss 观感）。
            # ★ 2026-11-04 真机反馈：BOSS 300 对了，小怪 150 仍偏大。
            #   小怪改成 110（角色 157 的 0.70 倍，矮一头），BOSS 保持 300。
            # ★★★ 2026-11-05 改以官方 questStart 模板为准
            #   （response-questStart.txt，官方实测）：
            #   普通怪 ene/tur/rat = 160；鸟型 bir* = 94；BOSS 保持 300。
            #   之前 157/110/150 都是拍的，跟官方对不上。
            "height": (300 if is_boss
                       else (200 if use_boss_model
                             else (94 if str(boss_set).startswith("bir") else 160))),
            # Image.GetCardIcon(model.resource_icon) is reached whenever the
            # icon bundle is missing, and its fallback runs
            # cardId.Substring(0, cardId.Length - 3) -- so an empty string threw
            # ArgumentOutOfRangeException and killed the whole questStart.
            # Every id here resolves to an existing img_chr_{icon}_s.
            "resource_icon": boss_icon,
            # Both of these are stems, not model ids: the client builds
            # 'mot_bat_character_{0}_set' and 'mot_bat_{0}_attack-01_in' from
            # them, so 'bos01_01' would ask for mot_bat_character_bos01_01_set,
            # which does not exist.
            "character_set_id": boss_set,
            "motion_set_id": boss_set,
            "hide_parts": {"ear": False, "tail": False},
            # ★★★ 2026-11-03 用户要求「位置没有变，向左边移动两个格子」。
            #   positionIndex（敌人数量）对这只大 Boss 不生效 —— 客户端把它
            #   注册成 bigBoss 后走的是独立的 bigBoss 站位，不再吃 enemies 的序号。
            #   服务端唯一能挪动它的字段就是这里：BattleWaveEnemiesModelResponseData.position
            #   → CreateModelPartsData 0x1887234 读 [model+0x40] 写进 parts.offset
            #   → BattleCharacterModelPartsInfo..ctor 0x206E694 把 data.offset 包成 info。
            #   Unity 里镜头朝 +Z，屏幕左 = 世界 X 负方向；一格 = 2.0 单位。
            #   2026-11-03 真机反馈：x=-4.0（左两格）左移多了，
            #   往右收回一格 ⇒ x = -2.0（左一格）；
            #   再向右 0.5 ⇒ x = -1.5；再向右 0.5 ⇒ x = -1.0。
            # ★ 2026-11-04 用户报「BOSS 站位和官方不一样」。
            #   上面那段 x=-1.0 是专门为**第二特训场**（col_*）那只鸟型 Boss
            #   一格一格试出来的（-4.0 -> -2.0 -> -1.5 -> -1.0）。原来写成
            #   「is_boss 就 -1.0」，主线 BOSS 也被一起左移了一格 —— 和官方不同。
            #   现在只对 col_* 生效，主线 / 其它 Boss 一律居中。
            "position": ({"x": -1.0, "y": 0.0, "z": 0.0}
                         if (use_boss_model and str(stage.get("stage_id", "")).startswith("col_"))
                         else {"x": 0.0, "y": 0.0, "z": 0.0}),
            "scales": [],
        },
        "skills": skills,
        "skill_wrapper_ids": [s["enemy_skill_wrapper_id"] for s in skills],
        "charge_skill_ids": [],
        "charge_skills": [],
        # ★ 2026-11-05 对齐官方 questStart 模板（n4_003_btl_007，lv85）：
        #   inherences 5 条属性强化、exp=135、luna=100、
        #   rewards=[{reward_type:"item", item_id:"powercookie-s", quantity:2}]
        "inherences": ["poison_up_1", "darkness_up_1", "sleep_up_1",
                       "confusion_up_1", "paralysis_up_1"],
        "exp": int(lvl * 1.6),
        "luna": 100,
        "rewards": [{"reward_type": "item", "item_id": "powercookie-s",
                     "quantity": 2}],
        "shader": 0,
        # ★★★ 2026-11-03 用户对比原版截图后指出「不是 boss 战界面」：
        #   原版第二特训场是**大 Boss 战**布局 —— 左侧「行動回数」计数、
        #   顶部多段血条、敌人展开翅膀悬浮。触发那套 UI 的字段是 `big_boss`
        #   （BattleWaveEnemiesBigBossResponseData { phase, down_turn, mob_phase, bgm }），
        #   之前一直是 None。现在只对 col_*（第二特训场）打开。
        "big_boss": ({
            "phase": 1,
            "down_turn": 0,
            "mob_phase": 0,
            "bgm": "",
        } if ((str(stage.get("stage_id", "")).startswith("col_")
               or force_big_boss) and is_boss) else None),
        "siege": None,
        # ★ 2026-10-21 曾因「进场转圈」把这里恒设为 0（NORMAL）。
        # ★ 2026-11-04 一度改成 BOSS 发 1 想要 BIGBOSS 入场动画。
        # ★★★ 2026-11-05 用户报「攻击一次之后直接变 BOSS 战视角」——
        #   发 1 会让客户端把整场切到 BIGBOSS 的运镜，不是只播一次入场。
        #   官方 questStart 模板里普通关的 animation_type 是 null。
        #   所以这里**恒发 0**（NORMAL），BOSS 也用普通运镜。
        "animation_type": 0,
        "drop_model_type": 0,
    }

    # ★★★ 2026-11-05 用户问「敌对的生物和血量是官方下发的吗」—— 是。
    #   官方 questStart 每只敌人自带：parameter / model / enemy_ai /
    #   6 个 skill_wrapper_ids，以及顶层 enemy_skills 里对应的**完整技能定义**
    #   （resource_id 是真实特效资源、effect_list 是真实效果、icon_resource_id 是图标）。
    #   我们之前给教程关编的 en_01_01 技能：resource_id="" / effect_list=[] /
    #   icon_resource_id="" —— 客户端拿不到技能特效资源，战斗里一放技能就卡住。
    #   这里把教程关的技能 / AI / 抗性 / 掉落整体换成官方模板
    #   （stage_override/_enemy_tutorial.json，从 response-questStart.txt 提取），
    #   只保留教程需要的低血量和 tur01 模型（模型资源树里确认存在，无 hair 部件）。
    if _is_tutorial:
        _tpl = _tutorial_enemy_template()
        if _tpl:
            _seen = set()
            _skills = []
            for _s in (_tpl.get("skills") or []):
                _wid = _s.get("enemy_skill_wrapper_id")
                if not _wid or _wid in _seen:
                    continue
                _seen.add(_wid)
                _skills.append(_s)
            if _skills:
                dto["skills"] = _skills
                dto["skill_wrapper_ids"] = [s["enemy_skill_wrapper_id"]
                                            for s in _skills]
            if _tpl.get("enemy_ai"):
                dto["enemy_ai"] = _tpl["enemy_ai"]
            if _tpl.get("inherences"):
                dto["inherences"] = _tpl["inherences"]
            if _tpl.get("weak_weapon_types"):
                dto["weak_weapon_types"] = _tpl["weak_weapon_types"]
            if _tpl.get("rewards"):
                dto["rewards"] = _tpl["rewards"]
            dto["exp"] = int(_tpl.get("exp") or dto["exp"])
            dto["luna"] = int(_tpl.get("luna") or dto["luna"])

    # ★★★ 2026-11-15 用户拍板：不是 Boss 的敌人不要下发 big_boss / siege。
    #
    #   客户端判定链（反汇编实证）：
    #     BattleWave.isBigBossWave       @0x17CED38  -> BattleManager
    #     BattleManager.get_isBigBossBattle @0x1BF5388 -> BattleInfo
    #     BattleInfo.get_hasBigBoss      @0x1BEBAF4
    #           0x1BEBB28 ldr x0,[x19,#0x58]   ; 一个集合
    #           0x1BEBB3C bl  Count
    #           0x1BEBB44 cset w0, gt          ; ★ Count > 0 就算 Boss 战
    #     hasBigBoss=true 会让 AlignIdlingPositions @0x17CF964 走
    #     GetIdleCameraBasePosition(isSpecified=true) 的 Boss 战视角。
    #
    #   原来每只敌人恒发 "big_boss": null / "siege": null（3 只怪 = 3 条 null），
    #   客户端把这些空条目也收进集合，普通关因此被判成 Boss 战 ——
    #   表现为「一回合结束后视角切到 Boss 战视角」。
    #   现在非 Boss 时整个 key 不下发（缺失 == 客户端侧 null）。
    if not ((str(stage.get("stage_id", "")).startswith("col_")
             or force_big_boss) and is_boss):
        dto.pop("big_boss", None)
    dto.pop("siege", None)
    return dto


def default_ai() -> dict:
    """关卡级 default_ai —— 值取自官方 questStart 模板（n4_003_btl_007）。

    ★ 2026-11-05 官方模板：
        enemy_ai_id = "chara_normal"
        hate_rate   = {weakening 10, danger 9, advantage 9, half 7,
                       disadvantage 5, attack 9, defense 10, health 7,
                       support 7, skill_select_rate 90, sleep 1}
      之前我们发的是 "default" + 一套自编权重，还多了个官方没有的 is_default。
    """
    return {
        "enemy_ai_id": "chara_normal",
        "hate_rate": {
            "weakening_character_hate": 10,
            "danger_health_character_hate": 9,
            "advantage_attribute_character_hate": 9,
            "half_health_character_hate": 7,
            "disadvantage_attribute_chracter_hate": 5,
            "attack_card_hate": 9,
            "defense_card_hate": 10,
            "health_card_hate": 7,
            "support_card_hate": 7,
            "skill_select_rate": 90,
            "state_abnormal": {"poison": 0, "paralys": 0, "sleep": 1,
                               "confusion": 0, "darkness": 0, "charm": 0,
                               "deadly_poison": 0, "gravity": 0, "burn": 0},
        },
    }


def enemy_ai_dto() -> dict:
    """单只敌人的 enemy_ai —— 官方模板里是 "normal" + 另一套权重。

    与 default_ai（关卡级 "chara_normal"）不同，别混用。
    """
    return {
        "enemy_ai_id": "normal",
        "hate_rate": {
            "weakening_character_hate": 3,
            "danger_health_character_hate": 2,
            "advantage_attribute_character_hate": 2,
            "half_health_character_hate": 0,
            "disadvantage_attribute_chracter_hate": -2,
            "attack_card_hate": 2,
            "defense_card_hate": 3,
            "health_card_hate": 0,
            "support_card_hate": 0,
            "skill_select_rate": 80,
            "state_abnormal": {"poison": 0, "paralys": 0, "sleep": -6,
                               "confusion": 0, "darkness": 0, "charm": 0,
                               "deadly_poison": 0, "gravity": 0, "burn": 0},
        },
    }


OVERRIDE_DIR = os.path.join(HERE, "stage_override")
_OVERRIDE_CACHE: Dict[str, dict] = {}


def _load_override(stage_id: str) -> Optional[dict]:
    """读取某关的官方 questStart override（从 jpand 私服的官方响应模板提取）。

    ★★★ 2026-11-05 用户报「第四部第三章第七关也不是这样」—— 我们的敌人是
      _pick_mob 按 hash 随机选的，官方每关是固定型号。本地唯一完整的官方
      敌人配置就是 response-questStart.txt 里 n4_003_btl_007 那一份，
      所以对这一关直接用官方原始 waves / enemy_skills / stage_model / default_ai，
      保证和电脑版逐字段一致。其它关卡没有官方数据，仍然走原来的生成逻辑。
    """
    if stage_id in _OVERRIDE_CACHE:
        return _OVERRIDE_CACHE[stage_id]
    p = os.path.join(OVERRIDE_DIR, "%s.json" % stage_id)
    if not os.path.exists(p):
        _OVERRIDE_CACHE[stage_id] = None
        return None
    try:
        d = json.load(open(p, "r", encoding="utf-8"))
    except Exception:
        _OVERRIDE_CACHE[stage_id] = None
        return None
    _OVERRIDE_CACHE[stage_id] = d
    return d


# ----------------------------------------------------- 在线编辑覆盖层（网页）
#
# ★ 2026-11-21 用户要求 /page/stages 能在线改敌人数值并生效到游戏。
#   编辑结果由 main.py 的 POST /__admin/stage_edit 写进 static/stage_edit.json：
#
#       { "dft2_btl_010": { "1": { "0": {"health":12000, "attack":1800} } } }
#          stage_id        波次(1起)  波内序号(0起)   只写要改的键
#
#   这里在 waves 定型后（官方 override / 自建塔模板都应用完）按位置覆盖
#   parameter 的 health/attack/defense/speed，其余字段一概不碰。
#
#   安全约定：
#     - 文件不存在、读失败、结构不对 -> 原样返回，行为与没有这个功能时完全一致
#     - waves 可能是 _OVERRIDE_CACHE 里被多关共享的同一份对象（自建塔 12 层
#       循环用同一份 tpl），所以只在**确实有编辑**时才 deepcopy，绝不原地改
STAGE_EDIT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "static", "stage_edit.json")
_STAGE_EDIT_CACHE: Dict[str, Any] = {"mtime": None, "data": {}}
# parameter 里能被网页覆盖的字段（全部是 int）
_STAGE_EDIT_KEYS = ("health", "attack", "defense", "speed", "critical_rate")
# 属性索引与 build_enemy 里的 attr 编号一致（Attribute enum）
_ATTR_NAMES = ("RED", "BLUE", "GREEN", "BLACK", "WHITE", "ULTIMA")


def _stage_edit_of(stage_id: str) -> dict:
    """取某关的编辑项；没有就返回空 dict。"""
    d = _load_stage_edit().get(stage_id)
    return d if isinstance(d, dict) else {}


def _load_stage_edit() -> dict:
    """读覆盖层，按 mtime 缓存；任何异常都退化成空表。"""
    try:
        mt = os.path.getmtime(STAGE_EDIT_PATH)
    except OSError:
        return {}
    if _STAGE_EDIT_CACHE.get("mtime") == mt:
        return _STAGE_EDIT_CACHE.get("data") or {}
    try:
        # utf-8-sig：手工用记事本/PowerShell 改这个文件时会写 BOM，
        #   普通 utf-8 读进来首字符是 ﻿，json 直接报错 -> 编辑悄悄失效。
        with open(STAGE_EDIT_PATH, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    _STAGE_EDIT_CACHE["mtime"] = mt
    _STAGE_EDIT_CACHE["data"] = data
    return data


# icons 值（如 "ene01_01-red"）-> 换模型需要的全部信息。
# 从 mob_table 建立，只建一次；表本身有 MOB_TABLE 缓存。
_MOB_INDEX: Dict[str, dict] = {}


def _mob_index() -> Dict[str, dict]:
    """小怪 + Boss 的并集索引：icons 值 -> 换模型要的全部信息。

    2026-11-21 加入 Boss：boss_table.json 33 个模型 × 颜色 = 78 个可用组合
    （icons 值形如 bos01_01-black / bir05_01-ultima）。kind 决定模型高度和
    enemy_id 前缀 —— 小怪 mob_*，Boss boss_*。
    """
    global _MOB_INDEX
    if _MOB_INDEX:
        return _MOB_INDEX
    for row in load_mob_table():
        for colour, ic in (row.get("icons") or {}).items():
            parts = (row.get("resource_ids") or {}).get(colour)
            if not ic or not parts:
                continue
            _MOB_INDEX[str(ic)] = {
                "set": row.get("set") or "",
                "chr": row.get("chr") or "",
                "colour": colour,
                "resource_ids": list(parts),
                "icon": str(ic),
                "kind": "mob",
            }
    for row in load_boss_table():
        for colour, ic in (row.get("icons") or {}).items():
            parts = (row.get("resource_ids") or {}).get(colour)
            if not ic or not parts:
                continue
            _MOB_INDEX[str(ic)] = {
                "set": row.get("set") or "",
                "chr": row.get("chr") or "",
                "colour": colour,
                "resource_ids": list(parts),
                "icon": str(ic),
                "kind": "boss",
            }
    return _MOB_INDEX


def _swap_mob(enemy: dict, key: str) -> None:
    """把一只敌人换成另一只小怪（模型三件套 + 图标 + enemy_id）。

    ★ enemy_id 必须保持**同场唯一**：客户端按 enemy_id 索引敌人，撞车会让
      血量状态串（2026-11-05「最后一个怪锁血」就是这么来的）。所以保留原
      编号，只替换 {mob|boss}_{chr}_{colour} 这三段。
    ★ 技能（en_<chr>_NN）不动：技能 id 是我们自己的占位，客户端只按
      enemy_skill_wrapper_id 取用；跟着模型改反而可能指向不存在的技能。
    """
    info = _mob_index().get(key)
    if not info:
        return
    model = enemy.get("model")
    if not isinstance(model, dict):
        return
    model["resource_ids"] = list(info["resource_ids"])
    model["resource_icon"] = info["icon"]
    model["character_set_id"] = info["set"]
    model["motion_set_id"] = info["set"]
    # 与 build_enemy 里的高度规则对齐：
    #   Boss 300（2 倍角色身高）/ 中段精英 200 / 鸟型小怪 94 / 其它小怪 160
    if info.get("kind") == "boss":
        model["height"] = 300
    else:
        model["height"] = 94 if str(info["set"]).startswith("bir") else 160
    old = str(enemy.get("enemy_id") or "")
    tail = old.rsplit("_", 1)[-1] if "_" in old else "01"
    # 前缀跟着新模型走：换成 Boss 就是 boss_*，换回小怪就是 mob_*
    prefix = "boss" if info.get("kind") == "boss" else "mob"
    enemy["enemy_id"] = "%s_%s_%s_%s" % (prefix, info["chr"], info["colour"], tail)


def _set_attribute(enemy: dict, name: str) -> None:
    """改属性：attribute 名 + 弱点武器（build_enemy 里 weak = [(attr+2)%6, (attr+4)%6]）。"""
    try:
        idx = _ATTR_NAMES.index(str(name).upper())
    except ValueError:
        return
    enemy["attribute"] = _ATTR_NAMES[idx]
    enemy["weak_weapon_types"] = [int((idx + 2) % 6), int((idx + 4) % 6)]


def _apply_stage_edit(stage_id: str, waves: list) -> list:
    """把网页上改过的内容叠加到 waves 上；没有编辑时直接返回原对象。

    覆盖层结构：
        {"<stage_id>": {"waves": 2, "counts": {"1": 5},
                        "enemies": {"1": {"0": {"health": 9999, "level": 50,
                                                "attribute": "GREEN",
                                                "mob": "rat01_01-red"}}}}}
    旧格式（敌人挂在关卡下面、没有 enemies 这一层）也认。
    """
    per_stage = _stage_edit_of(stage_id)
    if not per_stage:
        return waves
    per_enemies = per_stage.get("enemies")
    if not isinstance(per_enemies, dict):
        per_enemies = {k: v for k, v in per_stage.items()
                       if str(k).isdigit() and isinstance(v, dict)}
    if not per_enemies:
        return waves
    out = copy.deepcopy(waves)
    for wi, wave in enumerate(out or [], start=1):
        per_wave = per_enemies.get(str(wi))
        if not isinstance(per_wave, dict):
            continue
        for ei, enemy in enumerate(wave.get("enemies") or []):
            patch = per_wave.get(str(ei))
            if not isinstance(patch, dict):
                continue
            # 数值（含暴击）都在 parameter 里
            par = enemy.get("parameter")
            if isinstance(par, dict):
                for key in _STAGE_EDIT_KEYS:
                    if key in patch:
                        try:
                            par[key] = int(patch[key])
                        except (TypeError, ValueError):
                            pass
            if "level" in patch:
                try:
                    enemy["level"] = max(1, int(patch["level"]))
                except (TypeError, ValueError):
                    pass
            if "attribute" in patch:
                _set_attribute(enemy, patch["attribute"])
            if "mob" in patch:
                _swap_mob(enemy, str(patch["mob"]))
    return out


_TUTORIAL_ENEMY: Optional[dict] = None


def _tutorial_enemy_template() -> Optional[dict]:
    """官方教程敌人模板（从 response-questStart.txt n4_003_btl_007 提取）。

    ★ 2026-11-05：本地唯一带完整敌人数据的官方样本就是这一关。
      每条 enemy_skills 都是真实定义：
        enemy_skill_wrapper_id / skill_id / name / description / battle_target /
        skill_type / resource_id / icon_resource_id / max_level / effect
      resource_id 例如 ene02_attack-01_s_white_in 是真实特效资源。
      教程关原来自造的 en_01_01 这几项全是空串，客户端加载技能特效时
      拿不到资源 —— 真机表现就是战斗里卡住。
    """
    global _TUTORIAL_ENEMY
    if _TUTORIAL_ENEMY is None:
        p = os.path.join(OVERRIDE_DIR, "_enemy_tutorial.json")
        try:
            _TUTORIAL_ENEMY = json.load(open(p, "r", encoding="utf-8"))
        except Exception:
            _TUTORIAL_ENEMY = {}
    return _TUTORIAL_ENEMY or None


def _character_positions() -> List[dict]:
    """每波的**角色站位**（4 个，对应 4 人队）。

    ★★★ 2026-11-05 用户报「全屏攻击敌人血量显示不动（一点没掉）」：
      `BattleWaveDto.character_position_list` 是角色站位表，不是敌人站位。
      官方 n4_003_btl_007 每波都给 4 个坐标（x = -0.88/-0.33/0.22/0.77，
      z = -4.724）。空数组时客户端算不出全体技能的攻击范围，伤害为 0；
      单体技能按索引还能命中，所以只有全屏攻击不掉血。
    """
    return [
        {"position": {"x": -0.88, "y": 0, "z": -4.724},
         "angle": {"x": 0, "y": 0, "z": 0}},
        {"position": {"x": -0.33, "y": 0, "z": -4.724},
         "angle": {"x": 0, "y": 0, "z": 0}},
        {"position": {"x": 0.22, "y": 0, "z": -4.724},
         "angle": {"x": 0, "y": 0, "z": 0}},
        {"position": {"x": 0.77, "y": 0, "z": -4.724},
         "angle": {"x": 0, "y": 0, "z": 0}},
    ]



def pick_exploration_stage(cfg: dict, is_boss: bool,
                           attribute: Optional[int] = None) -> dict:
    """给探索（晓之圣域）战斗挑一个模板 stage。

    ★ 2026-11-18 用户要求「把晓之圣域的 boss 和小怪调用战斗系统做好」：
      探索自己没有敌人表，敌人模型 / 属性 / 技能全部由 build_enemy 从 stage
      派生。原来固定借 main1_01 —— 那是新版主线入口占位关（sub_title 为空），
      `_is_boss_stage` 恒 False，所以打起来永远只有普通小怪。
      这里按 sub_title 挑模板：
        is_boss=True  -> sub_title == "BOSS"    （bos* 大模型）
        is_boss=False -> sub_title == "BATTLE"  （ene/tur/rat/bir 小怪）
      等级**不从模板取** —— 主线的 appropriate_level 全是 1/5，调用方按探索
      会话等级自己传给 build_enemy。

    attribute 非 None 时优先选 attribute 列表里含该值的模板，让敌人属性和
    探索关卡一致（RED/BLUE/GREEN/...）；没有匹配再退回全部候选。
    候选排序用 stage_id，保证同一场探索里模板稳定，不会每次战斗跳变。
    """
    stages = ((cfg.get("stage") or {}).get("data")) or []
    if not stages:
        return {}
    want = "BOSS" if is_boss else "BATTLE"
    cands = [s for s in stages if str(s.get("sub_title") or "") == want]
    if not cands:
        cands = list(stages)
    if attribute is not None:
        try:
            attr = int(attribute)
        except (TypeError, ValueError):
            attr = None
        if attr is not None:
            matched = [s for s in cands if attr in (s.get("attribute") or [])]
            if matched:
                cands = matched
    cands.sort(key=lambda s: str(s.get("stage_id") or ""))
    return cands[0]


def build_quest_start(cfg: dict, stage_id: str, deck_name: str = "",
                      supporter_id: str = "", times: int = 1,
                      deck_cards: Optional[List[dict]] = None) -> Optional[dict]:
    """★ `deck_cards` 是玩家在「チーム選択」里编的那一队（存档 userDeck）。
       2026-10-24 之前这里无条件调 pick_deck(cfg) —— 服务端自己挑卡，
       于是战斗里的队伍和玩家编成完全对不上。传 None 才回退到 pick_deck。"""
    """QuestStartResponseDto - field order from dump.cs:449926."""
    load_card_params(cfg)
    load_stage_models(cfg)
    load_dresses(cfg)
    stages = {s.get("stage_id"): s for s in ((cfg.get("stage") or {}).get("data")) or []}
    stage = stages.get(stage_id)
    if not stage:
        # unknown stage: fall back to the first one so the client still gets a
        # well-formed battle instead of a validation error that restarts boot
        stage = next(iter(stages.values()), None)
        if not stage:
            return None

    mode = stage.get("mode") or {}
    level = int(mode.get("appropriate_level") or 1)
    # ★★★ 2026-11-04 用户要求「继续完善第二特训场的诸多功能」，按顺序先做
    #   「4 关难度递进」。
    #   master 里 col_swo_sho_bir_020_01..04 的 appropriate_level 全是 1，
    #   所以 EASY/NORMAL/HARD/EXPERT 打起来一模一样。
    #   这里按关卡后缀给难度，不动 master_config（改主数据会触发客户端
    #   重拉 72.6 MB 的 master，代价太大）。
    _sid = str(stage.get("stage_id", ""))
    _col_lv = {"01": 1, "02": 10, "03": 20, "04": 30}
    _col_hp = {"01": 100000, "02": 200000, "03": 400000, "04": 800000}
    if _sid.startswith("col_"):
        level = _col_lv.get(_sid[-2:], level)
    wave_defs = mode.get("waves") or [{"enemy_group_set_id": ""}]

    # ★★★ 2026-11-19 虚拟塔「全量功能」：自建 vtc_1 关卡是照主线模板拼的
    #   （1 波、quest_type=0、stage_model_id=vtc_04=带地板/墙的整间场景），
    #   实测战斗里 BATTLE 1/1、技能后镜头异常，与官方塔不符。
    #   官方塔关卡（area vtc_all_05 的 vtc2_btl_001）：3 波、
    #   stage_model_id=vtc_1608（bg_vtc_1608 天空）、quest_type=1、
    #   is_no_continue / is_no_support = true。
    #   这里在战斗构造时直接按官方塔规则强制（不动 master_config.json，
    #   改主数据会触发客户端重拉整包 master，风险太大）。
    _tower_area = str(stage.get("area_id") or "")
    _is_self_tower = bool(stage.get("is_tower_stage")) and _tower_area == "vtc_1"
    if _is_self_tower:
        wave_defs = [{"enemy_group_set_id": "vtc_btl_001_%02d" % i}
                     for i in (1, 2, 3)]

    # ★ 2026-11-21 网页编辑：波数 / 每波数量。
    #   必须在 wave_defs 定型之后（上面的自建塔分支也会改它），但又要在
    #   生成循环之前。没有编辑项时两个值都不动，行为与之前完全一致。
    #   ★ 只对**生成路径**生效：若该关有官方 override（stage_override/<id>.json），
    #     waves 会被模板整个替换，这两个设置不生效 —— 那是官方逐字段的数据。
    _edit = _stage_edit_of(str(stage.get("stage_id") or stage_id))
    _ew = _edit.get("waves")
    if isinstance(_ew, int) and 1 <= _ew <= 20:
        if _ew <= len(wave_defs):
            wave_defs = wave_defs[:_ew]
        else:
            wave_defs = list(wave_defs) + [{"enemy_group_set_id": ""}] * (_ew - len(wave_defs))
    _counts = _edit.get("counts") if isinstance(_edit.get("counts"), dict) else {}

    waves = []
    for wi, _w in enumerate(wave_defs):
        enemies = []
        # ★★★ 2026-11-03 用户要求先看「敌方 3 号位」，再对比「1 号位」。
        #   客户端 positionIndex 不是单纯的数组下标，而是按已处理的敌人数量累加：
        #       add w8, w24, w19 ; add w8, w8, w23 ; add w8, w8, w21 ; add w19, w8, w0
        #       str w19 -> 作为 positionIndex 传给 CreateEnemyData(w1=characterIndex, w2=positionIndex)
        #   发多少只敌人就占多少个位置，第 1 只 = 1 号位（positionIndex 0）。
        #   现在只发 1 只 ⇒ Boss 落在 1 号位。
        #   （3 号位版本：count=3，前两只 is_boss=False/height=60 占位。）
        #
        # ★★★ 2026-11-04 用户报「还是和官方不一样」：官方普通波是 2~3 只小怪，
        #   我们一直只发 1 只，所以每波看起来都只有一只孤零零的敌人。
        #   改成：Boss 关的最后一波只发 1 只（Boss 独占站位）；
        #         其余所有波发 3 只小怪（官方普通波的常见数量）。
        _boss_stage = _is_boss_stage(cfg, stage)     # 这一关有 boss 级敌人
        _major_boss = _is_major_boss(cfg, stage)     # 是章节最终 BOSS（「特殊」那种）
        # ★ 2026-11-21 网页编辑：关卡类型（是不是 BOSS 关）。
        #   true  -> 最后一波只出 1 只 + bos* 大模型 + 下发 is_boss（BOSS 战界面）
        #   false -> 全部波出小怪，即使 master 的 sub_title 标了 BOSS
        #   不设  -> 完全按 master 的 sub_title，与改动前一致
        _eb = _edit.get("boss")
        if isinstance(_eb, bool):
            _boss_stage = _eb
            _major_boss = _eb
        _is_last_wave = (wi == len(wave_defs) - 1)
        # ★ 2026-11-04 用户要求「改回之前的敌对」：每波 3 只。
        # ★★★ 2026-11-05 用户要求「把教程关换成和第一章一样的配置」：
        #   去掉教程关「每波 1 只」的特殊分支，和 n_001_btl_001 一样每波 3 只、
        #   一共 3 波（波次数来自 stage.mode.waves，教程关 master 里是 2 波，
        #   属于官方数据，不在服务端改）。
        count = 1 if (_boss_stage and _is_last_wave) else 3
        # ★ 2026-11-21 网页编辑：每波数量（0 表示留一个空波）
        _ec = _counts.get(str(wi + 1))
        if isinstance(_ec, int) and 0 <= _ec <= 20:
            count = _ec
        for ei in range(count):
            _last_enemy = (ei == count - 1)
            # 用大模型：中段精英 + 章节 BOSS 都算
            _use_boss = (_boss_stage and _is_last_wave and _last_enemy)
            # 下发 is_boss（客户端据此选 BOSS 战界面）：只有章节最终 BOSS
            _is_boss = (_major_boss and _is_last_wave and _last_enemy)
            # seq 用「波次*10 + 波内序号」，保证一场战斗里 enemy_id 全局唯一
            # （修复「最后一个怪锁血」：跨波 id 撞车导致血量状态串了）。
            enemies.append(build_enemy(stage, ei + wi, level + wi * 2,
                                       _is_boss, seq=wi * 10 + ei,
                                       use_boss_model=_use_boss))
        waves.append({
            "enemies": enemies,
            "bgm": "",
            # ★★★ 2026-11-05 用户报「全屏攻击敌人血量显示不动（一点没掉）」。
            #   原因：character_position_list 是**角色站位表**，官方
            #   n4_003_btl_007 每波都给 4 个坐标（对应 4 人队）。
            #   之前按「不要塞 boss 视角」回退成 [] 之后，客户端没有角色站位，
            #   全体技能（battle_target=0）算不出攻击范围，伤害为 0；
            #   单体技能按索引还能命中，所以只有全屏攻击不掉血。
            #   这里恢复官方 4 个坐标。x = -0.88 / -0.33 / 0.22 / 0.77，
            #   z = -4.724，angle 全 0。
            "character_position_list": _character_positions(),
        })

    deck = deck_cards if deck_cards else pick_deck(cfg)
    if not deck:
        return None

    token_seed = f"{stage_id}:{deck_name}:{times}"
    rng = random.Random(token_seed)
    token = "%016x" % rng.getrandbits(64)

    # ★★★ 2026-11-05 官方 override：n4_003_btl_007 有官方 response-questStart
    #   原始模板，直接用它（waves / enemy_skills / stage_model / default_ai），
    #   敌人型号、技能、地图就与电脑版逐字段一致；其它关卡没有官方数据，
    #   仍走上面的生成逻辑。
    _ov = _load_override(str(stage.get("stage_id") or stage_id))
    if _is_self_tower:
        # ★★★ 2026-11-19 自建塔关卡直接借用官方塔关卡的 questStart 模板：
        #   stage_override/vtc2_btl_001..011.json 是官方塔（area vtc_all_05）
        #   的战斗响应，waves / enemy_skills / stage_model / default_ai 全是
        #   官方原值。用户实测「使用技能后视角异常」——技能演出的相机是按
        #   官方模板里的站位/场景参数算的，用生成数据会算歪。楼层 N 映射
        #   官方第 N 关（超出 11 层就循环用最后一关）。
        try:
            _floor = int(str(stage.get("stage_id", "")).rsplit("_", 1)[-1])
        except (TypeError, ValueError):
            _floor = 1
        _tpl = _load_override("vtc2_btl_%03d" % max(1, min(11, _floor)))
        if _tpl:
            _ov = _tpl
    if _ov and _ov.get("waves"):
        waves = _ov["waves"]
    _enemy_skills = (_ov.get("enemy_skills") if _ov else None) or \
        [s for w in waves for e in w["enemies"] for s in e["skills"]]
    _stage_model_dto_out = (_ov.get("stage_model") if _ov else None) or _stage_model_dto(stage)
    if _is_self_tower:
        # 场景强制用官方塔的 vtc_1608（resource_id=bg_vtc_1608，天空场景；
        # 地板由战斗系统生成）。自建关卡原来的 vtc_04 是整间带墙房间，
        # 技能演出镜头会钻到墙/地板下面。
        _tower_stage_view = dict(stage)
        _tower_stage_view["stage_model_id"] = "vtc_1608"
        _stage_model_dto_out = _stage_model_dto(_tower_stage_view)
    _default_ai_out = (_ov.get("default_ai") if _ov else None) or default_ai()

    # ★ 2026-11-21 网页在线编辑的覆盖层，必须放在最后：waves 这时候已经定型
    #   （官方 override、自建塔模板都应用过了），改的就是真正下发的那一份。
    waves = _apply_stage_edit(str(stage.get("stage_id") or stage_id), waves)

    return {
        "token": token,
        # ★ 2026-11-05 对齐官方 questStart 模板：auto=true / operator_id=null
        "auto": _ov.get("auto", True) if _ov else True,
        "stage_id": stage.get("stage_id", stage_id),
        "supporter": None,
        "deck_cards": deck,
        "operator_id": (_ov.get("operator_id") if _ov else None),
        "waves": waves,
        "enemy_skills": _enemy_skills,
        "stage_model": _stage_model_dto_out,
        "return_stamina": _ov.get("return_stamina", 0) if _ov else 0,
        "return_key_item": _ov.get("return_key_item", 0) if _ov else 0,
        "default_ai": _default_ai_out,
        "siege": (_ov.get("siege") if _ov else None),
    }


def build_quest_end(cfg: dict, stage_id: str, token: str, waves: list,
                    max_damage: int = 0, average_damage: int = 0,
                    battle_turn: int = 0, max_boss_damage: int = 0,
                    total_damage: int = 0, times: int = 1,
                    deck_cards: Optional[List[dict]] = None,
                    player_remain_hp_list: Optional[List[int]] = None) -> dict:
    """QuestEndResponseDto - field order from dump.cs:449529.

    GEN: the reward amounts. The shape is exact; the quantities are a flat
    level-scaled formula until the drop tables are available.

    `card` and `character` MUST be non-empty. The result screen picks a member
    out of `character` to stand on the 3D stage:

        RandomPickPlayerCharacter() -> CharacterModelParts   (slot 28)
        Setup3D>d__39  ->  _SetupCharacterModel>d__40

    With an empty list it returns null, and the iterator dereferences it at
    0x16AA440 (`ldr x0, [x0, #0x18]`) with no guard, which is the
    NullReferenceException the game log shows right after DoQuestEnd:

        NullReferenceException: Object reference not set to an instance of an object.
          Home.BattleResultDisplayBase+<_SetupCharacterModel>d__40.MoveNext ()
          Home.BattleResultDisplayBase+<Setup3D>d__39.MoveNext ()

    The whole result screen is then skipped (QuestResultDisplay ->
    QuestSelectDisplay) and the player never sees it. Both lists are therefore
    filled from the deck that actually fought.
    """
    stages = {s.get("stage_id"): s for s in ((cfg.get("stage") or {}).get("data")) or []}
    stage = stages.get(stage_id) or {}
    level = int((stage.get("mode") or {}).get("appropriate_level") or 1)
    exp = int((stage.get("mode") or {}).get("exp") or (10 + level * 3))

    cards_by_id = {c.get("card_id"): c
                   for c in ((cfg.get("card") or {}).get("data")) or []}
    chars_by_id = {c.get("character_id"): c
                   for c in ((cfg.get("userCharacter") or {}).get("characters")) or []}
    # QuestEndCardExpResponseData.before/after is the card's own accumulated
    # exp, not the stage reward.
    card_exp = {c.get("user_card_id"): int(c.get("exp") or 0)
                for c in ((cfg.get("userCard") or {}).get("cards")) or []}

    end_cards, end_chars, seen = [], [], set()
    for d in deck_cards or []:
        main = d.get("main") or {}
        ucid = main.get("user_card_id") or ""
        if ucid:
            before = card_exp.get(ucid, 0)
            end_cards.append({"user_card_id": ucid,
                              "exp": {"before": before, "after": before + exp}})
        cid = (cards_by_id.get(main.get("card_id") or "") or {}).get("character_id") or ""
        if cid and cid not in seen:
            seen.add(cid)
            inti = (chars_by_id.get(cid) or {}).get("intimacy") or {}
            point = int(inti.get("max") or inti.get("min") or 0)
            end_chars.append({"character_id": cid,
                              "intimacy": {"before": point, "after": point}})

    # QuestEndUserResponseData has exactly one field: QuestEndUserExpResponseData
    # exp {before, after}, the player's in-level exp. Sending a bare int for it
    # (the old `{"exp": 265, "rank": 0}`) makes JsonUtility fail the nested type,
    # and the result screen then shows "Level 1" with "獲得EXP: 0". `rank` is not
    # a field of that DTO at all -- dump.cs:449831.
    uexp = ((cfg.get("userBase") or {}).get("exp") or {})
    exp_now = int(uexp.get("current") or 0)

    cleared = sum(len(w.get("enemies") or []) for w in (waves or []))
    # ★★★ 2026-11-03 用户报「所有 PvE 的失败路径没法正常播放，失败也是播放胜利」。
    #   根因：这里 `"status": 0` 是**写死的** QuestEndStatus.WIN，服务端从不看
    #   客户端上报的战果，所以输了也回 WIN，客户端自然播胜利演出。
    #
    #   判断依据：QuestEndRequest.player_remain_hp_list（List<int>，每个出战
    #   角色的剩余 HP）。全部 <= 0 = 全灭 = LOSE(1)；否则 WIN(0)。
    #   客户端没传这个字段时保持 WIN，避免影响老调用方。
    _hp = player_remain_hp_list or []
    _all_dead = bool(_hp) and all(int(h) <= 0 for h in _hp)
    # ★★★ 2026-11-04 用户报「认输也是 win」。
    #   实测客户端认输（降参）时上报的 questEnd 请求体是：
    #     waves=[{"enemies":[]}]  battle_turn=0  max_damage=0
    #     player_command_count=0  player_remain_hp_list=[满血,满血,...]
    #   主动投降没人死，HP 全满 → 光看 _all_dead 必然判 WIN，这就是 bug。
    #   认输判据：一个敌人都没击破 + 0 回合 + 0 伤害（三者同时成立）。
    #   正常失败的战斗 cleared>0；正常胜利也 cleared>0，不会被误伤。
    _surrender = (int(battle_turn or 0) == 0
                  and int(max_damage or 0) == 0
                  and int(cleared or 0) == 0)
    _status = 1 if (_all_dead or _surrender) else 0   # QuestEndStatus: WIN=0 LOSE=1

    return {
        "user": {"exp": {"before": exp_now, "after": exp_now + exp}},
        "card": end_cards,
        "character": end_chars,
        "status": _status,
        "enemy_rewards": _reward(cfg, exp),
        "luna_rewards": _reward(cfg, max(1, level // 10)),
        "first_time_rewards": None,
        "intimacy_rewards": None,
        "score_event_result": None,
        "grade_reward_list": [],
        "score_reward_list_all": [],
        "supporter": None,
        "supporter_status": 4,            # SupporterStatus.BOT
        "score": total_damage,
        "bonus_score": 0,
        "defense_point": 0,
        "remain_hp_percentage": 100,
        "stage_grade": 0,                 # QuestStageGrade.SSS
        "before_stage_grade": 0,
        "before_data": None,
        "current": "",
        "challenge_count": 1,
        "new_dresses": [],
        "new_characters": [],
        "reward_exp": exp,
        "enemy_count": cleared,
        "max_damage": max_damage,
        "average_damage": average_damage,
        "battle_turn": battle_turn,
        "max_boss_damage": max_boss_damage,
        # the rest of the DTO - verify_battle_payload.py catches it if these
        # ever go missing again
        "total_battle_point": total_damage,
        "quest_missions": [],
        "cleared_beginner_tower": False,
        "complete_reward": _empty_reward(cfg),
        "times": int(times),
        "operator_info": [],
    }


_REWARD_TPL = None


def _reward_template(cfg: dict) -> Optional[dict]:
    """A RewardDto-shaped skeleton taken from the config itself.

    Hand-writing the field list drifts: the first version of this was missing
    photo_customise / photo_directive / photo_motion / photo_posing /
    photo_stage / subcard / voice, all of which RewardNormalResponseData
    declares. `gacha[].additional_reward` is the same DTO shape, so cloning it
    means the payload can never be short a field the DTO defines.
    """
    global _REWARD_TPL
    if _REWARD_TPL is not None:
        return _REWARD_TPL
    for row in ((cfg.get("gacha") or {}).get("data")) or []:
        r = row.get("additional_reward")
        if isinstance(r, dict) and isinstance(r.get("normal"), dict):
            _REWARD_TPL = r
            return r
    return None


def _empty_reward(cfg: dict) -> dict:
    tpl = _reward_template(cfg)
    if tpl is None:
        return {"normal": {}, "intimacy": [], "training": []}
    return json.loads(json.dumps(tpl))


def _reward(cfg: dict, exp: int) -> dict:
    """RewardDto with every list emptied except the experience grants."""
    r = _empty_reward(cfg)
    normal = r.get("normal")
    if isinstance(normal, dict):
        for k, v in list(normal.items()):
            if isinstance(v, list):
                normal[k] = []
        normal["luna"] = [{"amount": int(exp)}]
        normal["user_exp"] = int(exp)
    r["intimacy"] = []
    r["training"] = []
    return r
