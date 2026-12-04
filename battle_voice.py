# -*- coding: utf-8 -*-
"""战斗语音：构造 BattleCardDto.voice。

客户端链路（全部反汇编实测）：

    BattleCardDto.voice            : BattleCardVoiceResponseData[]
        { scene: BattleVoiceScene, voices: BattleCardVoiceVoicesResponseData[] }
            BattleCardVoiceVoicesResponseData { type: BattleVoiceType, voice_id: string }

    CreateCharacterData @0x197650C
        ldr   x26, [x21, #0x50]      ; card.voice
        cbz   x26, <跳过整段>         ; ★ null / 空数组 = 这场战斗没有语音
        ldr   w8,  [x19, #0x10]      ; voice[i].scene
        str   w8,  [x21, #0x10]      ; BattleCharacterVoiceListData.scene
        ldr   w8,  [x28, #0x10]      ; voices[j].type
        str   w8,  [x20, #0x10]      ; BattleCharacterVoiceData.type
        ldr   x8,  [x28, #0x18]      ; voices[j].voice_id
        str   x8,  [x20, #0x18]      ; BattleCharacterVoiceData.assetName

    BattleCharacterVoiceListInfo.GetVoice(scene) @0x2072E18
        Dictionary.TryGetValue(scene) -> BattleCharacterVoiceGroupInfo.DrawVoice() @0x2072B38

    BattleCharacterVoiceGroupInfo.DrawVoice
        按 TYPE_TABLE 的权重加权抽一条：
            .cctor @0x2072D3C
                mov w1, #0 ; mov w2, #1   CRITICAL  1
                mov w1, #1 ; mov w2, #5   SPECIAL   5
                mov w1, #2 ; mov w2, #3   INTIMACY  3
                mov w1, #3 ; mov w2, #2   OTHER     2
        —— type 只决定抽取概率，不决定播不播。

    BattleVoice.PlayVoice @0x17CDFE0
        -> GetVoiceAssetName @0x17CDF50
        -> 0x18235EC = string.Concat(前缀, voice_id)
        -> Octo bundle: vo_bat_sio_04_green_007_start-01

★ 数据源为什么是 Octo bundle 而不是 master 的 `voice` 表：

    实测对比（2026-10-25）：
        master voice 表 BATTLE  702 个卡段 / 3134 条
        Octo vo_bat_* bundle    787 个卡段 / 4197 条
    两边都有 696 个卡段，其中 640 个完全一致；octo 独有 91 个（含
    sio_04_green_007 的 ATTACK —— master 表里没有，所以攻击时没声音）。

    master 的 voice 表是从抓包恢复的，本身不完整；而 bundle 存在就等于
    一定能播。所以以 bundle 为准，master 只在 bundle 索引不可用时兜底。

没有语音的卡返回 None —— 客户端 `cbz` 直接跳过，和以前 `voice: null` 行为一致。
"""

import json
import os

# ★ 2026-11-30：目录锚点（迁移 Linux 用）；Windows 下解析结果与原绝对路径一致。
HERE = os.path.dirname(os.path.abspath(__file__))

# BattleVoiceScene（dump.cs:809463，值由各 PlayVoice 调用点反汇编确认）
#
# ★ 全客户端只有 12 个 BattleManager.PlayVoice 调用点（BL/B 全扫）：
#     0x017D40B8  B  -> 10  LONG_WAIT      OnLongWait
#     0x01D1B4C8  BL ->  7  CRITICAL       BattleSoullinkAnimation.<_ExecuteSoullinkAnimation>d__12
#     0x01E37984  B  ->  6  ATTACK         <PlaySkillAnimation>b__0
#     0x01E38F78  BL ->  0  START          BattleWave.<PlayWaveAnimation>d__102
#     0x01E417D0  BL ->  8  COME_TURN      BattleWave.<_StartWaveBattle>d__86
#     0x01E41CC0  BL ->  1  WAVE_CLEAR     BattleWave.<_StartWaveBattle>d__86
#     0x02096060  BL ->  4/5 DAMAGE        _PlayDamagedMotionOnDamage (cinc w22,w27,ne; w27=4)
#     0x02096D24  BL ->  9  DYING          _PlayDie
#     0x0209829C  BL ->  4  DAMAGE         <_PlayPoisonDamageMotion>b__4
#     0x02098F14  B  ->  6  ATTACK         <_PlaySkillMotion>b__1
#     0x0209D164  BL ->  4/5 DAMAGE         MoveNext（同样的 cinc 模式）
#
# ★ scene 7 只有一个调用点，而且是 Soullink（双人合体演出）：
#     BattleSoullinkAnimation 的字段 _attacker (0x20) / _cheerer (0x28)
#     0x01D1B4BC  ldr x1, [x19, #0x28]   ; x1 = _cheerer（应援者）
#     0x01D1B4C0  mov w2, #7             ; scene = 7
#     0x01D1B4C8  bl  #0x1BF7D78         ; PlayVoice(cheerer, 7)
#   所以 scene 7 该放的是"应援者"的台词，即资源里的 cheer
#   （vo_bat_sio_cheer-01，23 个角色各 2 条，只有角色级、没有卡段）。
#
# ★ attacksp 是"必杀技台词"（master 原版 description：「扭蛋☆4 战斗必杀技时」）。
#   必杀技 = 角色的第 4 个技能，走的就是 scene 6 那条技能动画路径
#   （<PlaySkillAnimation>b__0 / <_PlaySkillMotion>b__1 都把 scene 写死成 6），
#   所以 attacksp 必须跟 attack 一起放进 6。
#
# ★ 客户端抽取逻辑（DrawVoice @0x2072B38 + AddVoice @0x2072AA0）：
#     AddVoice: length += TYPE_TABLE[type]        ← 每条语音都加一次
#     DrawVoice: acc += TYPE_TABLE[type]          ← 每个 type 只加一次
#                r = Random.Range(1, length+1)
#                r > acc 一直循环到结束 -> 取最后遍历到的 type
#   两种 type 混在同一 scene 时，比例由 Dictionary 的遍历顺序决定，
#   不是干净的加权随机。我们的 voices 按 voice_id 排序，
#   *_attacksp-01 排在 *_attack-01 前面 -> attack 成为兜底，约占 71%。
#   （TYPE_TABLE: CRITICAL=1, SPECIAL=5, INTIMACY=3, OTHER=2）
_SCENE = {
    "start": 0,       # 0x1E38F74  mov w2, wzr
    "wave": 1,        # 0x1E41CB4  mov w2, #1
    "win": 2,
    "lose": 3,
    "damage": 4,      # 0x2098294  mov w2, #4
    "attack": 6,      # 0x1E37978 <PlaySkillAnimation> / 0x2098F08 <_PlaySkillMotion>
    "attacksp": 6,    # 必杀技（第 4 技能），同一条动画路径
    "cheer": 7,       # ★ Soullink 演出 → _cheerer 的应援台词
    "myturn": 8,      # 0x1E417C4  mov w2, #8
    "down": 9,        # 0x2096D1C  mov w2, #9
    "hurry": 10,      # 0x17D40A8  mov w2, #0xa
}

# BattleVoiceType（dump.cs:809481）
_TYPE_CRITICAL = 0
_TYPE_SPECIAL = 1
_TYPE_INTIMACY = 2
_TYPE_OTHER = 3

# voice_id 后缀 -> type。只影响 DrawVoice 的抽取权重。
_TYPE = {
    "critical": _TYPE_CRITICAL,
    "attacksp": _TYPE_SPECIAL,
}
_DEFAULT_TYPE = _TYPE_OTHER

_VOICE_CATEGORY_BATTLE = 1

# 服务端已经在用同一份离线资源清单（battle_quest.DB_JSON）。
# ★ 2026-11-30：同 battle_quest.DB_JSON，跨目录依赖；Windows 下结果不变。
_OCTO_DB = (os.environ.get("AG2_DB_JSON")
            or next((_p for _p in (os.path.join(HERE, "octo_db.json"),
                                   r"D:\ag2work\octo_db.json")
                     if os.path.exists(_p)),
                    os.path.join(HERE, "octo_db.json")))

_master_cfg_fn = None
_master_cache = {"cfg": None, "idx": None}
_bundle_cache = {"key": None, "idx": None}


def set_master_config(fn):
    """main.py 启动时注入 `_master_config`（带 mtime 缓存，调用很便宜）。

    仅作为 bundle 索引不可用时的兜底数据源。
    """
    global _master_cfg_fn
    _master_cfg_fn = fn


def _accept(idx, head, suffix, vid):
    scene = _SCENE.get(suffix)
    if scene is None:
        return
    idx.setdefault(head, {}).setdefault(scene, {})[vid] = \
        _TYPE.get(suffix, _DEFAULT_TYPE)


def _split_core(core):
    """sio_04_green_007_start-01 -> ("sio_04_green_007", "start")

    attacksp-01-myu 这种变体也会归一成 "attacksp"。
    """
    head, _, tail = core.rpartition("_")
    if not head or not tail:
        return None, None
    return head, tail.split("-")[0]


def _bundle_index():
    """{card 段: {scene: {voice_id: type}}}，来自 Octo bundle 名。"""
    try:
        st = os.stat(_OCTO_DB)
    except OSError:
        return None
    key = (st.st_mtime, st.st_size)
    if _bundle_cache["key"] == key:
        return _bundle_cache["idx"]

    try:
        with open(_OCTO_DB, "r", encoding="utf-8") as f:
            db = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None

    idx = {}
    for row in (db.get("assetBundleList") or []):
        name = row.get("name") or ""
        # vo_bat_sio_04_green_007_start-01
        #  ^^^^ 前缀 3 字符 + "bat_"，资源名 = "vo_" + voice_id
        if not name.startswith("vo_bat_"):
            continue
        head, suffix = _split_core(name[7:])
        if head is None:
            continue
        _accept(idx, head, suffix, "bat_" + name[7:])

    _bundle_cache["key"] = key
    _bundle_cache["idx"] = idx
    print("[voice] Octo bundle 索引: %d 个卡段, %d 条语音"
          % (len(idx), sum(len(s) for g in idx.values() for s in g.values())),
          flush=True)
    return idx


def _master_index(cfg):
    """兜底：master voice 表的 BATTLE 类。"""
    if _master_cache["cfg"] is cfg:
        return _master_cache["idx"]
    idx = {}
    for row in ((cfg.get("voice") or {}).get("data") or []):
        if not isinstance(row, dict):
            continue
        if row.get("category") != _VOICE_CATEGORY_BATTLE:
            continue
        vid = row.get("voice_id") or ""
        if not vid.startswith("bat_"):
            continue
        head, suffix = _split_core(vid[4:])
        if head is None:
            continue
        _accept(idx, head, suffix, vid)
    _master_cache["cfg"] = cfg
    _master_cache["idx"] = idx
    return idx


def _stems(card_id):
    """sio_04_green_007 -> ["sio_04_green_007", "sio_04_007"]

    voice 资源两种写法都有：
        vo_bat_sio_04_green_007_start-01   （带属性）
        vo_bat_tih_04_315_attacksp-01      （不带属性）
    """
    parts = card_id.split("_")
    out = [card_id]
    if len(parts) >= 4:
        out.append("_".join([parts[0], parts[1]] + parts[3:]))
    return out


def _lookup(idx, card_id):
    """按 _stems 的顺序合并，**不是**第一个命中就返回。

    ★5 卡（05_xxx_020）的专属语音分两处：
        sio_05_red_020_attacksp-01      带属性的卡专属
        sio_05_020_attacksp-01-chant    不带属性、全属性共用的咏唱版
    旧的"第一个非空就返回"会让第二处永远读不到，chant 一条都进不来。
    合并时精确匹配优先，泛化的只补缺失的 voice_id。
    """
    merged = None
    for stem in _stems(card_id):
        groups = idx.get(stem)
        if not groups:
            continue
        if merged is None:
            merged = {scene: dict(voices) for scene, voices in groups.items()}
        else:
            for scene, voices in groups.items():
                merged.setdefault(scene, {}).update(voices)
    return merged


# 必须合并两边的 scene。
#
# ATTACK(6) 是唯一一个"卡专属和角色级各出一半"的槽位：
#     卡段 sio_04_green_007 -> *_attacksp-01   必杀技（第 4 技能）
#     角色段 sio            -> *_attack-01..06 普通技能 / 普攻
# 两边都是走 <PlaySkillAnimation> / <_PlaySkillMotion> 的 scene 6。
# 如果按"卡专属优先、同 scene 不混"处理，卡专属的 attacksp 会把角色级的
# attack 整个挡掉 —— scene 6 只剩 1 条必杀技台词，于是普攻和技能 1-3
# 全都播必杀技台词（用户实测反馈"技能台词全是大招台词"）。
_MERGE_SCENES = {6}


def _merge(card_groups, char_groups):
    """卡专属语音优先，角色通用语音补缺失的 scene；scene 6 例外，两边合并。

    卡段只有 START/WAVE/WIN/ATTACK/COME_TURN 五个 scene；
    LOSE / DAMAGE / DYING / LONG_WAIT 只存在于角色级（bat_sio_down-02 这种），
    所以按 scene 取并集，但**同一 scene 不混**（scene 6 除外）——否则
    卡专属台词会被角色通用台词稀释。

    没有任何卡专属语音的卡（如 miy_04_white_327）会整份用角色通用语音。
    """
    if not card_groups:
        return char_groups
    if not char_groups:
        return card_groups
    out = {scene: dict(voices) for scene, voices in card_groups.items()}
    for scene, voices in char_groups.items():
        if scene in _MERGE_SCENES and scene in out:
            out[scene].update(voices)
        elif scene not in out:
            out[scene] = dict(voices)
    return out


def _from_index(idx, card_id):
    if not idx:
        return None
    card_groups = _lookup(idx, card_id)
    head = card_id.split("_", 1)[0]
    char_groups = idx.get(head) if head and head != card_id else None
    return _merge(card_groups, char_groups)


def build(card_id):
    """card_id -> BattleCardVoiceResponseData[]，没有语音时返回 None。"""
    if not card_id:
        return None

    groups = _from_index(_bundle_index(), card_id)

    if groups is None and _master_cfg_fn is not None:
        try:
            cfg = _master_cfg_fn()
        except Exception:
            cfg = None
        if isinstance(cfg, dict):
            groups = _from_index(_master_index(cfg), card_id)

    if not groups:
        return None

    return [{"scene": scene,
             "voices": [{"type": t, "voice_id": v}
                        for v, t in sorted(groups[scene].items())]}
            for scene in sorted(groups)]
