"""VR replies that need the recovered story table.

Two calls were being answered with an empty script, which is what made the VR
screens unusable:

    vrkaraokeStart           -> {"content": ""}
        Parser.Parse("") returns an empty command list, Play() has nothing to
        run, and VRKaraokeSelectDisplay closes about two seconds later.

    vrdressingGetScriptList  -> four entries whose content was ""
        Same effect for the wardrobe talks.

Both now return the retail scripts, recovered from the community offline
build - see story_scripts.py for where they came from and how they were
extracted.

Registered the same way as the other handler modules:

    import vr_handlers
    vr_handlers.install(RESPONSE_HANDLERS, _master_config)
"""

import os

# ★ 2026-11-30：目录锚点（迁移 Linux 用）；Windows 下解析结果与原绝对路径一致。
HERE = os.path.dirname(os.path.abspath(__file__))


def install(handlers, master_config):
    import story_scripts

    # ★ 调试落盘（2026-11-08）：requests.jsonl 的 /api 记录从 15:03 起就断了，
    #   客户端进关卡时看不到服务端到底回了什么。这里单独写一份，
    #   只记水铁炮的请求/响应摘要，量很小。
    def _dbg(msg):
        return  # 2026-12-04 纯净交付：VR 调试日志关闭
        try:
            import time as _t
            with open(os.path.join(HERE, "logs", "vrwater_debug.log"), "a",
                      encoding="utf-8") as f:
                f.write("%s %s\n" % (_t.strftime("%Y-%m-%d %H:%M:%S"), msg))
        except Exception:
            pass

    def vrkaraoke_start(state, data):
        """VrkaraokeStartResponseDto { string content; }  (dump.cs:462603)

        The request carries only vr_karaoke_id; the row for it in the
        vr_karaoke master table names the script via story_data_id.
        """
        kid = (data or {}).get("vr_karaoke_id") if isinstance(data, dict) else None
        return {"content": story_scripts.karaoke_content(master_config(), kid)}

    def vrdressing_get_script_list(state, data):
        """VrdressingGetScriptListResponseDto { list: [{story_data_id,
        content, VrDressingMotionType type}] }

        Note the DTO requires `list` to be present; the client's
        VrDressingScriptListInfo..ctor throws on a null list and accepts an
        empty one.  We return the four retail entries.
        """
        cid = (data or {}).get("character_id") if isinstance(data, dict) else None
        return story_scripts.dressing_scripts(cid or "")

    def _pick_partners(state, main_id, count=2):
        """挑「伙伴角色」—— 必须是**与主角不同**的、玩家真正拥有的角色。

        抽成公共函数是因为水鉄砲有**两处**要用同一份配对：
            userVrWaterCharacter  选择界面显示谁
            vrwaterStart          战斗场景实际建谁的模型
        两处原来都把主角自己顶上，于是
          · 选择界面三个槽位全是樱子（用户 2026-10-04 指出）
          · 战斗里一个伙伴模型都不出现（客户端按 id 去重）
        这里统一：从 userCharacter.characters 按存档顺序取、排除主角；
        不够 count 个才用主角补齐，保证返回长度恒定。
        """
        owned = []
        try:
            chars = ((state or {}).get("userCharacter") or {}).get("characters") or []
            for r in chars:
                cid = r.get("character_id")
                if cid and cid != main_id and cid not in owned:
                    owned.append(cid)
        except Exception:
            owned = []
        return (owned + [main_id] * count)[:count]

    def vrwater_start(state, data):
        """VrwaterStartResponseDto -- built from the vr_water_stage row.

        THIS ONE IS BUILT, NOT RECOVERED.  Everything else in the water gun is
        straight from the offline build; the group-set definitions are not.

        Why it is needed at all: WaterShootingDataBuilder.OnConnectionResponse
        dereferences this DTO, and the empty `{}` fallback gave it nulls --
        that was the black screen on entering VRWaterShootingDisplay:

            NullReferenceException
            WaterShootingDataBuilder.OnConnectionResponse(VrwaterStartResponseDto, ...)

        The shape (dump.cs:462826):
            string vr_water_stage_id, main_character_id, main_switch_character_id;
            VrwaterStartMainCharacterMotionResponseData main_character_motion
                { string[] win_motion_ids, lose_motion_ids, wave_motion_ids; }
            VrwaterStartWavesResponseData[] waves
                { string vr_water_situation_id;
                  { int timeline; groups[] }[] enemy_appearance;
                  { int start; ... } rush;
                  string sub_character_id; }

        The master table stores enemy_appearance as the compact string
        "@{timeline=200.0; vr_water_enemy_group_set_id=attack_11_1_set}", and
        `attack_11_1_set` appears exactly once in all of master_config.json --
        in that string.  The sets are server-side data we do not have, so the
        groups are filled in from the client's own resource names instead.

        敌人在普通关是「コンガリー」（紫外線），不是 sub_model 里的メロ
        （メロ只在フライング关出场，见 vrwater_start_flying）。资源名见下面
        _kongary_group 上方的注释：chr_uv01_01..05_body，黄/赤/橙/粉/青。

        Every array is non-empty on purpose: these DTOs run through
        ISerializationCallbackReceiver, and an empty array becomes null again.
        """
        import re as _re
        import random as _rnd

        # ★★★ 请求的真实形状 —— 实测 2026-10-04，23 个 vrwaterStart 样本 ★★★
        #
        #   {"vr_water_stage_id": "normal_1",
        #    "main":  {"character_id": "non", "switch_character_id": null,
        #              "dress_ids": ["non_04_white_200", "non_hair_200"]},
        #    "waves": [{"sub": {"character_id": "yui", "dress_ids": [...]}},
        #              {"sub": {"character_id": "hin", "dress_ids": [...]}}]}
        #
        # 主角和副角都是**嵌套**的。老代码读的是 data["character_id"]（顶层），
        # 客户端从来不这么发 → 永远读到 None → 永远兜底 "sak"：
        # 玩家在「メンバー選択」里选乃乃，回来还是樱子（连带动作还是 sak 的
        # pop 型），这就是用户报的「水铁炮无法自己选角色」。
        # 铁证：03:36:55 那个请求 main.character_id="non"，
        # 响应却回 main_character_id="sak"。
        try:
            _dbg("ENTER vrwaterStart data=%r" % (data,))
        except Exception:
            pass

        stage_id = (data or {}).get("vr_water_stage_id") if isinstance(data, dict) else None
        char_id = ""
        waves_in = []
        if isinstance(data, dict):
            main = data.get("main")
            if isinstance(main, dict):
                char_id = main.get("character_id") or ""
            if not char_id:
                char_id = data.get("character_id") or ""      # 更老的形状，兜底
            if isinstance(data.get("waves"), list):
                waves_in = data["waves"]
        if not char_id:
            char_id = "sak"
        # ★★ 每个 wave 的伙伴必须是**不同**的角色（不能拿主角顶上）★★
        #
        # 这里原来 sub_char 一律回退到 "sak"，也就是和主角同一个 id。
        # 客户端按 id 建模型时会去重，结果**战斗场景里一个伙伴都不出现**
        #（用户 2026-10-04 报：「另外两个角色模型也没有」）。
        # 和 userVrWaterCharacter 是同一个病根，所以共用 _pick_partners()：
        # 从玩家真正拥有的角色里挑，排除主角。
        partners = _pick_partners(state, char_id)

        rows = (master_config().get("vr_water_stage") or {}).get("data") or []
        stage = None
        for r in rows:
            if r.get("vr_water_stage_id") == stage_id:
                stage = r
                break
        if stage is None and rows:
            stage = rows[0]
            stage_id = stage.get("vr_water_stage_id")

        # Water-gun motions are keyed by PERSONALITY, not by character id.
        #
        # The tree has a full set for each of the three personalities --
        #   mot_wtg_{pop|sweet|cool}_{win-01..03,lose-01,wave-01..02}_in
        # (plus idle-*, frontreact-*, backreact-*, down-*) -- while only ~28
        # characters have their own mot_wtg_<char>_win-01_in, and NOBODY has
        # mot_wtg_<char>_wave-01_in.
        #
        # The old code built `mot_wtg_<char>_wave-01_in`, which does not exist
        # for a single character; the loader then handed AvatarBuilder an object
        # with no humanoid rig and it reported
        #   AvatarBuilder 'CharacterModelController[1]':
        #   Required human bone 'Hips' not found
        # -- i.e. the broken character models.
        #
        # character.personality_type gives the stem: POP=0, SWEET=1, COOL=2
        # (GameEnum.PersonalityType, dump.cs:20103).
        PERSONALITY_STEM = {0: "pop", 1: "sweet", 2: "cool"}
        stem = "pop"
        for row in (master_config().get("character") or {}).get("data") or []:
            if row.get("character_id") == char_id:
                stem = PERSONALITY_STEM.get(row.get("personality_type"), "pop")
                break

        # ★★★ 2026-11-09：用户报「胜利动画没有模型表演」—— 根因找到 ★★★
        #   win/lose 之前填的是**人格通用**动作：
        #       mot_wtg_pop_win-01_in   3754 B
        #       mot_wtg_sweet_win-01_in 3758 B
        #       mot_wtg_cool_win-01_in  3729 B
        #   这些只有 3.7 KB，是**空壳**（没有骨骼关键帧），所以模型站着不动。
        #   真正的胜利演出是**角色专属**的，体积 13~21 万 B：
        #       mot_wtg_nao_win-01_in   134155 B
        #       mot_wtg_mat_win-01_in   128411 B
        #       ...
        #   wave 动作没有角色专属版本，继续用人格版（那些有 15~22 万 B，是实的）。
        motion = {
            "win_motion_ids": ["mot_wtg_%s_win-01_in" % char_id,
                               "mot_wtg_%s_win-02_in" % char_id,
                               "mot_wtg_%s_win-03_in" % char_id],
            # ★★★ 2026-11-09：失败动作用**角色专属**（人格版是空壳）★★★
            #   实测 octo 资源大小：
            #     mot_wtg_<角色>_lose-01_in  27 个角色都有，66~86 KB（真实演出）
            #     mot_wtg_<人格>_lose-01_in  只有 cool/pop/sweet 三个，**4.0 KB 空壳**
            #   直美(nao) 的人格是 POP → 之前取 mot_wtg_pop_lose-01_in = 4,037 B，
            #   没有骨骼关键帧，模型站着不动 = 用户说的「失败动画没法正常播放」。
            #   ★ 手机上确认已缓存 mot_wtg_nao_lose-01_in：
            #     /data/data/.../octo/v1/32/B/4170726C6A576B/
            #       4eaeb2fb363a9756305515f79e58424b  = 86,018 B
            #   之前那次「进不去」是 _build_appearances 里 _m 未定义（已修），
            #   跟动作名无关。
            "lose_motion_ids": ["mot_wtg_%s_lose-01_in" % char_id],
            "wave_motion_ids": ["mot_wtg_%s_wave-01_in" % stem,
                                "mot_wtg_%s_wave-02_in" % stem],
        }

        # "@{timeline=200.0; vr_water_enemy_group_set_id=attack_11_1_set}"
        compact = _re.compile(r"timeline\s*=\s*([0-9.]+)")

        # ★★★ 敌人是「コンガリー」（紫外線），不是メロ ★★★
        #
        # 之前这里填的是 chr_melo_body_1501_01 —— 那是**吉祥物メロ**，
        # 水铁炮里只在フライング关（mot_wtg_melo_flyingear-01_lp）露面。
        # 普通关的敌人是「コンガリー」：锯齿边的太阳 + 墨镜，红/橙/蓝三色。
        #
        # 资源名来源（客户端 global-metadata.dat 的字符串表，
        # WaterShootingDefine..cctor 连续初始化的一串字面量）：
        #     chr_wartergunred_001_body  chr_uv01_00_body
        #     mot_bat_uv01_appr-10_in    mot_wtg_cmn_idle-10_lp
        # `uv` = 紫外線。octo 树里能扒到的整套：
        #     chr_uv01_00_body  三只合体（开场演出用，一个 prefab 里三副骨架）
        #     chr_uv01_01_body  黄
        #     chr_uv01_02_body  赤   ← 会攻击オルタナ、扣体力
        #     chr_uv01_03_body  橙
        #     chr_uv01_04_body  粉
        #     chr_uv01_05_body  青   ← 掉道具
        # 每个 bundle 里都有 J_Glass 骨骼（墨镜）+ obj_Body（锯齿太阳身）+ 512×512 贴图。
        # 动作只有两支：mot_bat_uv01_appr-10_in / mot_bat_uv01_idle-10_lp。
        #
        # 单位（反汇编 WaterShootingDataBuilder._CreateEnemies @0x249CDE0）：
        #     位置 / 位移  ÷100   → **厘米**
        #     时间类       ÷1000  → **毫秒**
        #
        # 为什么 ttl 必须是正数
        # （WaterShootingEnemy.Update @0x1DD3FB4）：
        #     0x1DD4024  ldr  s1, [x8, #0x18]    ; disappearTime = ttl/1000
        #     0x1DD4028  fcmp s0, s1
        #     0x1DD402C  b.ge #0x1dd404c         ; 到点就 _Disappear()
        # ttl=0 → 第一帧就超时 → SetModelActive(false) @0x1DD3E84
        # 把模型丢到 (1,1,1)*-10000，等于没出现。
        #
        # ★ ttl 与 action 的关系决定「会不会撞人」★
        #   Update 在「动作列表走完」时会走 0x1DD4098 `b _Attack()`：
        #     0x1DD4030  ldr x8, [x19, #0x58]   ; _nextAction
        #     0x1DD4074  cbz x8 → _Attack()
        #   也就是敌人只要把路径飞完就会去撞オルタナ、扣体力。
        #   · 赤系（attack）：action 6 s、ttl 20 s → 6 秒冲到面前撞人扣体力
        #   · 其余颜色：action 30 s、ttl 20 s → 飞不完，20 秒自己消失，不扣血
        #
        # 位置也不能给 {0,0,0}：EnemyHolder 是世界原点且无父节点，
        # 而战场在 −Z 方向（beachvolleyball_fixed 的相机 (1.5,1.5,1.5)、yaw 180）。
        # 原点在相机脚下，敌人会出现在镜头下沿外面。
        KONGARY_BY_SET = {
            "attack": "chr_uv01_02_body",   # 赤：原版会攻击、扣体力
            "bonus":  "chr_uv01_05_body",   # 青：掉道具
            "random": "chr_uv01_03_body",   # 橙：普通，自己会消失
        }
        KONGARY_MOTION = "mot_bat_uv01_idle-10_lp"

        def _kongary_group(kind="random", slot=0, ttl_ms=None, origin=(0.0, 0.0),
                           base_y=1.5, main_pos=(0.0, 1.0, 0.0),
                           ang0=None, r0_in=None, spawn_off=(0.0, 0.0, 0.0)):
            """一组コンガリー。kind 从主表 set id 的前缀来：
            attack_11_1_set / bonus_11_1_set / random_11_2_set。

            ★ origin = 这一波**相机**的位置 (x, z)，单位**米** ★
              WaterShootingEnemyManager.Initialize @0x1DD6C84 里
                  0x1DD6D94  new GameObject("EnemyHolder")
                  0x1DD6DE8  set_position(Vector3.zero)
              敌人容器是**世界原点、无父节点**，init_position 就是世界坐标。
              而相机在 vr_water_situation.camera_position.location：
                  beachvolleyball_fixed (1.5,1.5,1.5) / pickupshell_rotate (1.5,0.8,1.5)
              主角 main_character.location = (0,0,0) —— 这跟游戏画面吻合：
              女孩出现在画面右侧、离镜头 1~2 m，正是 (−1.5) 的方向。
              stage_position（如 77.7）是**背景海面 bg_1907_umi01_01 的摆放位置**，
              把它加进来会把太阳推到几十米外 —— 这就是之前「比较远」的原因。

            ★ 赤系（attack）必须会撞人扣体力 —— 原版就是这个行为 ★
              Update @0x1DD3FB4 里 `_nextAction == null` 就 `b _Attack()`，
              而 _Attack @0x1DD4448 会 InvokeSafe(OnEnemyAttack) 再起
              _AttackAnimation 协程。所以赤系要 **action 短、ttl 长**：
              6 秒飞到镜头/オルタナ面前撞上去，之后动画自己收场。
              其余颜色反过来（ttl < action），飘一会儿自行消失，不扣血。
            """
            # 配色/动作见上方 KONGARY_BY_SET / KONGARY_MOTION。
            # ★★★ 2026-11-08 18:5x：资源链路已打通，恢复正式版三色 ★★★
            #   之前的「客户端不会为水铁炮下载任何 bundle」结论是**错的**，
            #   判据失效的原因找到了：客户端本地 octo 数据库还停在 revision 470，
            #   里面没有 chr_uv01_* 这些条码，于是 IsAssetBundleExists 一律 false，
            #   预载什么都不下。18:52:52 客户端拉了 /v1/list/16/470（服务端 474 →
            #   下发全量），18:55:16 立刻发出 /v1/ab/yB06yp —— 链路是通的。
            #   服务端侧逐条核过：uv01_01/02/03/05、idle-10_lp、character_set
            #   全部有文件，GET /v1/ab/yB06yp 实测 200 / 64626 B。
            #
            #   所以按原版配色分开：赤(attack)=02 会撞人扣体力，橙(random)=03
            #   自然消失，青(bonus)=05 掉道具。动作统一 idle-10_lp（服务端有，
            #   预载会连同 resource_id 一起收集、一起下载）。
            rid = KONGARY_BY_SET.get(kind, "chr_uv01_03_body")
            motion_id = KONGARY_MOTION
            ox, oz = origin
            # ★★★ 2026-11-08 19:2x：用户实测「太阳是绕着 VR 相机攻击女孩的」★★★
            #   原来把它们排成一排放在镜头正前方（dx 线性摊开），所以只有
            #   正对镜头的那几只像太阳，其余全在视野外。原版是**环绕玩家一圈**
            #   再扑向女孩，所以改成极坐标 + 黄金角分布（137.5° 能把任意数量
            #   的点均匀铺满 360°）。相机朝 −Z（rotation.y=180）：
            #       角 0°   = 正前方 (0,−r)，90° = 屏幕右侧（世界 −X），
            #       180° = 背后 (0,+r)，270° = 屏幕左侧（世界 +X）。
            import math as _m
            # ★★★ 2026-11-08 19:5x：用户实测「太阳是从天上慢慢下来的，不是随机刷新的」★★★
            #   上一版把出生点放在镜头周围 3.5~5.5 m、高 1.75 m，还按黄金角绕一整圈
            #   —— 视觉上就是「凭空在你脸旁边刷出来」，和官方完全不一样。
            #
            #   官方（B 站向导 BV1LK4y1Z7Sd）：太阳在画面上方的天上一只只出现，
            #   用几秒钟斜着降下来飞向女孩/玩家。所以：
            #     · 高度抬到 5.5~7.3 m（天上）
            #     · 水平位置收进**前方 ±90° 扇形**，按 slot 均匀排开（不是随机角）
            #     · action 用 3.2 秒把它降下来 → 速度约 1.5 m/s，缓慢可见
            # ★★★ 2026-11-08 20:1x：用户实测「是**做圆周靠近**，而且速度很慢，
            #   不然水枪根本预瞄不了」★★★
            #   上一版是 3 段直线、4 秒，等于直接怼脸 —— 完全没法瞄。
            #
            #   原版行为 = **螺旋**：绕着玩家转，同时半径越缩越小、高度越降越低。
            #   action 是数组，每段一个 endPosition + duration，客户端接力执行，
            #   所以只要把圆周采样成 10 段就能拼出平滑圆周：
            #       · 起始角 = 前方 ±90° 扇形，每只错开（slot 决定）
            #       · 半径 5.0 → 1.8 m（逐渐贴近）
            #       · 高度 base_y+4.5 → 目标高度（从天上落下来）
            #       · 每段 1 秒，共 10 秒 → 弧长速度约 1.0 m/s，够慢
            #       · 左右交替转 180°（半圈），不会绕到背后看不见
            # ★★★ 2026-11-08 20:2x：用户给出官方完整规则 ★★★
            #   「太阳会从地图边缘的刷新点出现，简单模式下一次 2 个，
            #     困难模式下 3 个，以**匀速螺旋**接近的方式**绕角色两圈**后
            #     落到角色身上并对角色造成伤害。」
            #
            #   对应到 DTO：
            #     · 一次几个   → group.count（2 / 3），time_span=0 表示同时刷
            #     · 地图边缘   → 起始半径 r0 大（6 m），在相机前方扇形上
            #     · 匀速螺旋   → 半径**线性**收缩 + 角度**匀速**增加
            #     · 绕两圈     → sweep = 720°
            #     · 落到角色   → 最后一段的 endPosition 就是女孩的坐标
            #
            #   段数 30、每段 320 ms → 总 9.6 秒，两圈平均 4.8 秒/圈，
            #   弧长速度约 2.2 m/s（半径越缩越慢，肉眼可跟）。
            # ★★★ 2026-11-08 20:3x：用户补充完整官方规则 ★★★
            #   「刷新点高度与角色高度**齐平**，位于地图边缘。简单 1 个刷新点、
            #     普通 2 个、困难 3 个。简单/普通一组 2 个太阳，困难一组 3 个。
            #     红色太阳从刷新点转两圈到接触角色 = **4 次水枪锁定并开火**的时间，
            #     整个过程**连续匀速**、速度固定；黄色是红色的一半速度。」
            #
            #   于是：
            #     · 高度全程 = 角色高度（水平螺旋，不再从天而降）
            #     · 同批的几只从**同一个刷新点**出发，靠顺/逆时针分开避免重叠
            #     · 速度恒定 → 必须按**等弧长**采样，不能对半径/角度同时线性插值
            #       （那样半径大时弧长速度快，半径小时慢，肉眼能看出来）
            #     · 红 4 次锁定 ≈ 7 s，黄 = 14 s
            # ★★★ 2026-11-09：用户最终设想（桌面/设想.txt）★★★
            #   ① 太阳随机出生在半径 m 的球**外**
            #   ② 出生点 → 女孩（高度约 1 m）作 3D 向量，沿向量**匀速**前进
            #   ③ 「每行进一格太阳距离」→ 步长固定 = 1.52 m（模型最大边），
            #      客户端每帧自转，步长固定后视觉上就是「走一步转一点」
            #   ④ 到达女孩造成伤害；超时原地消失（ttl）
            #   ⑤ 30% 概率在下方一格 + xy 平面 5 点钟方向生成分身
            #   ⑥ 途中 30% 概率转向，转向后重新对女孩做向量继续匀速
            # ★★★ 2026-11-09 回退：确认「能看到太阳」的版本 ★★★
            #   圆锥螺旋 —— 圆心 = 女孩，半径 r0 → 0，高度 y0 → 头顶，
            #   角速度固定（720° 两圈），等弧长采样保证线速度恒定。
            #   这是用户确认能看到太阳的那一版；之前的「球外直线」版本
            #   让太阳直接消失，已撤销。
            import math as _m
            mx, my, mz = main_pos

            SUN_LENGTH = 1.52
            SPEED_FACTOR = 0.25
            # ★ 2026-11-09：用户「统一速度为黄青的速度，这是被确认过的」
            #   → 三种颜色统一用 1.52 × 0.25 × 0.5 = **0.19 m/s**
            #     （即之前黄/青被确认过的速度；红色跟着降到同一档）。
            kind_speed = 0.5
            speed = SUN_LENGTH * SPEED_FACTOR * kind_speed       # 全部 0.19 m/s

            # ★★★ 2026-11-09：出生方位 = 世界 **+Z**（用户实测确认）★★★
            #   用户 17:22「太阳还是在摄像机后面」→ 当时是 start_ang=0（世界 −Z）
            #   ⇒ **世界 −Z 才是摄像机后方，+Z 是前方**。
            #   我 04:0x 又把它改成 0° 试了一次，用户立刻反馈「你他妈又把
            #   太阳移到摄像头后面了」—— 同一个坑踩了第二次，别再动这个符号。
            #   螺旋公式 x = mx − r·sin(θ)、z = mz − r·cos(θ)：
            #     θ=180° → (0, +r) → 世界 +Z ✓ （相机前方）
            start_ang = ang0 if ang0 is not None else 180.0
            r0 = r0_in if r0_in is not None else 7.0
            r1 = 0.0                                              # 收到女孩正上方
            y0 = base_y + 2.0                                     # 起点高度 ≈3.5 m
            y1 = my + 0.5                                         # 终点 = 角色头顶
            sweep = 720.0 if (slot % 2 == 0) else -720.0          # 反向绕两圈
            th0 = _m.radians(start_ang)
            sw = _m.radians(sweep)

            # ★★★ 2026-11-09：用户「红色太阳从出生点到角色中心作切线向量
            #   匀速运动…其他太阳保持不变」+「太阳在运动的时候有概率直线转向
            #   并继续以转向后运动的端点为起点继续朝角色运动」★★★
            #
            #   做法：先生成**基础路径点**（红色=直线，黄/青=圆锥螺旋），
            #   再按 30% 概率在 35%~60% 处插一个「偏离点」Q：
            #       路径 → … → P（转向点）→ Q（偏离 1.5~2.5 m）→ 角色中心
            #   最后统一按固定步长 1.52 m 切分，保证每一段都匀速。
            # ★ 2026-11-09：目标点带上 spawn_off，和出生点用同一个平移量，
            #   这样同一批的太阳整条轨迹**完全平移 = 并排运动**（用户要求）。
            TARGET = (mx + spawn_off[0], my + spawn_off[1],
                      mz + spawn_off[2])
            TURN_P = 0.30                         # 转向触发概率
            TURN_OFF = (1.5, 2.5)                 # 偏离距离 m

            if kind == "attack":
                # 红色：直线，出生点 → 角色中心
                p0x = mx - r0 * _m.sin(th0) + spawn_off[0]
                p0z = mz - r0 * _m.cos(th0) + spawn_off[2]
                sy = y0 + spawn_off[1]
                path = [(p0x, sy, p0z), TARGET]
            else:
                # 黄/青：圆锥螺旋（等弧长采样成 SEGS+1 个点）
                def _pt(t):
                    rr = r0 + (r1 - r0) * t
                    th = th0 + sw * t
                    return (mx - rr * _m.sin(th) + spawn_off[0],
                            mz - rr * _m.cos(th) + spawn_off[2])

                _N = 1200
                cum = [0.0]
                _prev = _pt(0.0)
                for _k in range(1, _N + 1):
                    _cur = _pt(_k / float(_N))
                    cum.append(cum[-1] + _m.hypot(_cur[0] - _prev[0],
                                                  _cur[1] - _prev[1]))
                    _prev = _cur
                total_len = cum[-1] or 1.0
                SEGS = 40
                path = []
                _j = 0
                for i in range(0, SEGS + 1):
                    tgt = total_len * i / float(SEGS)
                    while _j < _N and cum[_j] < tgt:
                        _j += 1
                    if _j == 0:
                        tt = 0.0
                    else:
                        c0, c1 = cum[_j - 1], cum[_j]
                        f = (tgt - c0) / (c1 - c0) if c1 > c0 else 0.0
                        tt = (_j - 1 + f) / float(_N)
                    ax, az = _pt(tt)
                    ay = y0 + (y1 - y0) * (i / float(SEGS)) + spawn_off[1]
                    path.append((ax, ay, az))
                # ★ 2026-11-09 用户「难度增高的太阳组是并排运动的」：
                #   终点也必须带上同一个 spawn_off，整条轨迹才是**平移**
                #   （完全平行）。之前只带 y，x/z 收到角色中心，轨迹会收敛。
                path[-1] = (mx + spawn_off[0], my + spawn_off[1],
                            mz + spawn_off[2])

            # ── 概率转向：在 35%~60% 处甩出去，之后**恢复原来的运动方式** ──
            #   ★ 2026-11-09 用户「转向后和转向前的运动方式不变」：
            #     红色(直线) → 转向后继续直线到角色；
            #     黄/青(螺旋) → 从偏离点 Q **重新接上螺旋**：
            #       圆心仍是角色、半径 = |Q−角色| 收敛到 0、
            #       剩余转角按已走比例分配（720° × 剩余比例）。
            if _rnd.random() < TURN_P and len(path) >= 2:
                k = max(0, min(len(path) - 2,
                               int(round((len(path) - 1)
                                         * _rnd.uniform(0.35, 0.60)))))
                P = path[k]
                ang = _rnd.uniform(0.0, 2.0 * _m.pi)
                off = _rnd.uniform(*TURN_OFF)
                Q = (P[0] + off * _m.cos(ang), P[1], P[2] + off * _m.sin(ang))
                if kind == "attack":
                    # 直线：Q → 角色
                    path = path[:k + 1] + [Q, TARGET]
                else:
                    # 螺旋：Q 之后继续绕角色两圈的**剩余部分**
                    f_done = k / float(len(path) - 1) if len(path) > 1 else 1.0
                    remaining = sw * (1.0 - f_done)
                    rq = _m.hypot(Q[0] - mx, Q[2] - mz)
                    thq = _m.atan2(-(Q[0] - mx), -(Q[2] - mz))
                    tail = []
                    NTAIL = max(6, int(round(SEGS * (1.0 - f_done))))
                    for i in range(1, NTAIL + 1):
                        t = i / float(NTAIL)
                        rr = rq * (1.0 - t)
                        th = thq + remaining * t
                        tail.append((mx - rr * _m.sin(th),
                                     Q[1] + (my - Q[1]) * t,
                                     mz - rr * _m.cos(th)))
                    tail[-1] = TARGET
                    path = path[:k + 1] + [Q] + tail

            # ── 统一按固定步长切分（每步 ≈1.52 m，步时 = 步长/速度）──
            x = int(path[0][0] * 100)
            y_cm = int(path[0][1] * 100)
            z = int(path[0][2] * 100)
            action = []
            for k in range(len(path) - 1):
                a, b = path[k], path[k + 1]
                d = _m.dist(a, b)
                if d < 1e-6:
                    continue
                n = max(1, int(round(d / SUN_LENGTH)))
                step_ms = max(80, int(d / n / speed * 1000.0))
                for i in range(1, n + 1):
                    f = i / float(n)
                    action.append({
                        "to": {
                            "x": int((a[0] + (b[0] - a[0]) * f) * 100),
                            "y": int((a[1] + (b[1] - a[1]) * f) * 100),
                            "z": int((a[2] + (b[2] - a[2]) * f) * 100),
                        },
                        "time": step_ms,
                        "apex": 1,
                    })
            ttl = sum(a["time"] for a in action) + 300
            if ttl_ms:
                ttl = int(ttl_ms)
            return {
                "init_position": {"x": x, "y": y_cm, "z": z},
                "resource_id": rid,
                "motion_resource_id": motion_id,
                "count": 1,
                "time_span": 0,
                "ttl": ttl,
                "drop_items": [{"enemy_index": 0,
                                "vr_water_item_id": "item_score_bonus"}],
                "action": action,
            }

        # ★ 临时诊断（2026-10-14）：用户报「点捡贝壳进关卡变排球了」。
        #   handler 是从 stage["waves"][i].vr_water_situation_id 取的，
        #   所以要么客户端发的 stage_id 匹配不上（会兜底到 rows[0]=easy_1，
        #   而 easy_1 的 WAVE1 正是 beachvolleyball_fixed），要么表里那行不对。
        #   这行打出「请求的 id / 匹配到的关卡 / 每波的 situation」，一次看清。
        try:
            print("[vrwater] req=%r matched=%r waves=%s"
                  % (stage_id,
                     (stage or {}).get("vr_water_stage_id"),
                     [(w or {}).get("vr_water_situation_id")
                      for w in ((stage or {}).get("waves") or [])]),
                  flush=True)
        except Exception:
            pass

        # 每波的站位：vr_water_situation.stage_position + camera_position
        # （敌人容器在世界原点，所以必须自己换算成世界坐标）
        SITUATIONS = {}
        for _r in (master_config().get("vr_water_situation") or {}).get("data") or []:
            _sid = _r.get("vr_water_situation_id")
            if _sid:
                SITUATIONS[_sid] = _r

        waves = []
        for wi, w in enumerate((stage or {}).get("waves") or []):
            sit = SITUATIONS.get(w.get("vr_water_situation_id") or "") or {}
            _cp = (sit.get("camera_position") or {}).get("location") or {}
            # ★★★ 2026-11-08 19:2x：stage_position 是**背景舞台**的位置，不是玩家 ★★★
            #   实测反证：wave1 敌人 z=31.5 m（「出现了，比较远」）、
            #   wave0 敌人 z=75.7 m（完全不显示）。若相机真在
            #   stage_position + camera_offset，两波都该落在正前方 3.5 m、一样清楚；
            #   只有「相机/主角在场景组原点、stage_position 只是
            #   bg_1907_umi01_01 那块海面舞台的摆放位置」才能解释这个差异。
            #   而且 31.5 m 落在相机的 +Z 侧（背后）—— 正是用户说的「方向错误」。
            #   所以敌人坐标只跟 camera_position.location 走，朝 −Z 前方摆。
            # ★★★ 2026-11-09：「太阳还是在摄像机后面」—— 根因找到了 ★★★
            #   之前把 stage_position 从 origin 里去掉是**错的**。
            #   对照两次实测：
            #     19:06 用 stage+camera → 敌人 z=73.2 → 用户「出现了，比较远」
            #     19:2x 只用 camera    → 敌人 z=-2.0 → 用户「不显示/方向错误」
            #   只有「相机世界坐标 = stage_position + camera_location」才能同时解释：
            #   相机实际在 (3.7, 1.5, 79.2)，z=-2 就落到它背后 81 m。
            #   主角 main_character.location=(0,0,0) 也是相对 stage 的，
            #   所以女孩的世界坐标 = stage_position + main_character.location。
            _sp = sit.get("stage_position") or {}
            _spx = float(_sp.get("x") or 0)
            _spy = float(_sp.get("y") or 0)
            _spz = float(_sp.get("z") or 0)
            # ★★★ 2026-11-09 实测回退：origin **不加** stage_position ★★★
            #   stage_position 是背景海面的摆放位置，角色/相机都在场景组原点。
            #   加上 stage 后 easy_1 的敌人被推到 z=77.7，实测画面里连人带
            #   太阳全都看不见（用户 17:26「我连太阳都看不到了」就是这一版）。
            origin = (float(_cp.get("x") or 0),
                      float(_cp.get("z") or 0))
            base_y = float(_cp.get("y") or 1.5)
            # ★★★ 2026-11-09：main_pos **不加** stage_position（实测回退）★★★
            #   上面那段注释已经写明：stage_position 是**背景海面
            #   bg_1907_umi01_01 的摆放位置**，角色和相机都在场景组原点。
            #   这次不信邪又加了一次 stage，结果实测：
            #     敌人被送到 (2.2, 0.9, 77.7)，而角色在原点 → 画面里连人带
            #     太阳全看不见（正是用户 17:26「我连太阳都看不到了」那次）。
            #   vr_water_situation 表 20 条里也确实没有 main_character 字段，
            #   `_mp` 恒为空 —— 但这只说明「女孩在原点」，不能据此加 stage。
            _mp = (sit.get("main_character") or {}).get("location") or {}
            main_pos = (float(_mp.get("x") or 0),
                        float(_mp.get("y") or 0) + 0.9,   # 跪姿胸口 ≈0.9 m
                        float(_mp.get("z") or 0))
            # ★★★ 2026-11-09 用户规格（最终版）★★★
            #   简单难度：**红色(attack) 只有 1 个**；其他颜色是**组**，
            #            组的排布 = 「上方太阳的五点钟方向」上下排布 2 个。
            #   普通/困难：并排运动（水平错开），数量 2 / 3。
            _diff = str((stage or {}).get("difficulty") or "").upper()
            _is_easy = _diff not in ("HARD", "NORMAL")
            # ★ BATCH 依赖 kind（attack / bonus / random），只能放到
            #   _build_appearances 的循环里算，这里不再预设。
            # ★ 2026-11-09：官方刷新点数量 —— 简单 1 个 / 普通 2 个 / 困难 3 个。
            #   按批次轮流分配到这几个方位（以女孩背面 180° 为中心左右铺开，
            #   全部落在相机能看到的半球内）。
            if _diff == "HARD":
                SPAWN_OFFSETS = (-90.0, 0.0, 90.0)
            elif _diff == "NORMAL":
                SPAWN_OFFSETS = (-60.0, 60.0)
            else:
                SPAWN_OFFSETS = (0.0,)
            N_SPAWN = len(SPAWN_OFFSETS)
            # ★ 伙伴优先用客户端在**这一波**里指定的（玩家在「メンバー選択」
            #   里挑的 yui / hin），它没给才轮到 _pick_partners 兜底。
            #   同一处嵌套坑：客户端发的是 waves[i].sub.character_id。
            sub_char = ""
            if wi < len(waves_in) and isinstance(waves_in[wi], dict):
                sub = (waves_in[wi].get("sub")
                       if isinstance(waves_in[wi].get("sub"), dict) else {})
                sub_char = sub.get("character_id") or \
                    waves_in[wi].get("sub_character_id") or ""
            if not sub_char:
                sub_char = partners[wi % len(partners)] if partners else char_id
            appearances = []
            def _build_appearances(raw_list, slot0=0, ttl_ms=None, origin=(0.0, 0.0),
                                   _by=1.5, _mp=(0.0, 0.9, 0.0)):
                # ★ 2026-11-09：下面算「平行错开」的横向单位向量要用 math。
                #   之前漏了这个 import，导致 vrwaterStart 抛
                #   NameError("name '_m' is not defined") -> 返回
                #   {"success":false} -> 客户端 WaterShootingDataBuilder
                #   .OnConnectionResponse NRE -> VR水鉄砲 直接进不去。
                import math as _m
                entries = []
                for raw in raw_list or []:
                    # rows are objects: {"timeline":200.0,"vr_water_enemy_group_set_id":"..."}
                    # (PowerShell prints those as @{timeline=200.0; ...}, which is a
                    # display artifact -- do not go looking for that text in the data)
                    set_id = ""
                    if isinstance(raw, dict):
                        try:
                            timeline = int(float(raw.get("timeline") or 0))
                        except (TypeError, ValueError):
                            timeline = 0
                        set_id = str(raw.get("vr_water_enemy_group_set_id") or "")
                    else:
                        m = compact.search(str(raw))
                        timeline = int(float(m.group(1))) if m else 0
                        set_id = str(raw)
                    # set id 的前缀就是敌人种类：attack_/bonus_/random_
                    kind = "random"
                    for k in ("attack", "bonus", "random"):
                        if set_id.startswith(k):
                            kind = k
                            break
                    entries.append((timeline, kind))
                # ★ 按时间排好再编号：slot0/slot1 就是最早出现的那两只，
                #   诊断对照（メロ / uv01_00）才落在玩家一进关就能看到的位置。
                entries.sort(key=lambda x: x[0])
                out = []
                for i, (timeline, kind) in enumerate(entries):
                    # ★★★ 2026-11-09 用户规格（最终版，逐字落实）★★★
                    #   简单：红色 1 个，50% 概率成 2 个；
                    #         其他颜色 50% 概率成 2 个（否则 1 个）。
                    #   普通：红色 2 个，50% 概率成 3 个；
                    #         其他颜色 50% 概率成 2 个（否则 1 个）。
                    #   困难：红色 3 个，50% 概率成 4 个；
                    #         其他颜色**一定 3 个**。
                    _is_attack = (kind == "attack")
                    if _is_easy:
                        BATCH = 2 if _rnd.random() < 0.5 else 1
                    elif _diff == "NORMAL":
                        if _is_attack:
                            BATCH = 3 if _rnd.random() < 0.5 else 2
                        else:
                            BATCH = 2 if _rnd.random() < 0.5 else 1
                    else:                                  # HARD
                        if _is_attack:
                            BATCH = 4 if _rnd.random() < 0.5 else 3
                        else:
                            BATCH = 3
                    # ★ 一次刷 BATCH 个：客户端 _CreateEnemies 的 count 只错开
                    #   出现时间、**位置完全相同**（会重叠），所以必须放多个
                    #   group。同批共用**同一个随机刷新点**（整圈随机 + 稍远半径），
                    #   靠顺/逆时针分开。
                    # 每批按其序号轮流落到 1/2/3 个刷新点上
                    # ★★★ 2026-11-09 用户规格 ★★★
                    #   ① 出生点 = **摄像机面前的随机位置**（世界 +Z 半球里随机），
                    #      不是固定点、也不是同一个点。
                    #   ② 太阳刷新位置**以摄像机位置为常量**（用户 2026-11-09）：
                    #      WAVE2 的摄像机会移动，刷新点必须跟着相机走。
                    #      每个 wave 的 origin 已经是该 situation 的
                    #      camera_position.location，所以这里用「相机 → 角色」
                    #      的方向反推出螺旋起始角：
                    #        螺旋 x = mx − r·sin(θ)、z = mz − r·cos(θ)
                    #        要让出生点落在「角色远离相机的一侧」（= 相机前方），
                    #        θ = atan2(ox − mx, oz − mz)
                    #      再叠一个 ±30° 的随机偏移，保证不是同一个点。
                    #   ③ 同一批的多个太阳**完全平行**：角度完全相同（同一个
                    #      随机方位），只在**水平方向**错开一个太阳长度
                    #      SUN_LENGTH（竖直错开会让后面的太阳落不到角色身上）。
                    #   ⚠️ 方向符号：用户两次实测确认 **世界 +Z 才是摄像机前方**，
                    #   -Z 是背后（17:22「太阳还是在摄像机后面」/ 04:0x「你他妈
                    #   又把太阳移到摄像头后面了」）。所以这里取
                    #   atan2(mx − ox, mz − oz)，实测出生点 z 为正。
                    _base_deg = _m.degrees(_m.atan2(_mp[0] - origin[0],
                                                    _mp[2] - origin[1]))
                    _ang0 = _base_deg + _rnd.uniform(-30.0, 30.0)
                    _par = 1.52                       # = SUN_LENGTH
                    if _is_easy:
                        # 简单：从上一个太阳的**五点钟方向**往下拉一格
                        #   （5 点钟 = 顺时针 150°；水平偏移 + 下沉一格）
                        _a5 = _m.radians(150.0)
                        _off = lambda j: (j * _par * _m.sin(_a5),
                                          -j * _par,
                                          j * _par * _m.cos(_a5))
                    else:
                        # 普通/困难：并排 —— 沿该方位的横向单位向量错开
                        _nx = _m.cos(_m.radians(_ang0))
                        _nz = -_m.sin(_m.radians(_ang0))
                        _off = lambda j: (j * _par * _nx, 0.0, j * _par * _nz)
                    batch = [
                        _kongary_group(kind, (slot0 + i) * BATCH + j,
                                       ttl_ms=ttl_ms, origin=origin,
                                       base_y=_by, main_pos=_mp,
                                       ang0=_ang0,
                                       spawn_off=_off(j))
                        for j in range(BATCH)
                    ]
                    # ⑤ 30% 概率生成分身：下方一格 + xy 平面 5 点钟方向
                    #    「一格」= 一个太阳长度 1.52 m；5 点钟 = 顺时针 150°
                    if _rnd.random() < 0.30:
                        import math as _mm
                        _L = 1.52
                        _a5 = _mm.radians(150.0)
                        batch.append(_kongary_group(
                            kind, (slot0 + i) * BATCH + BATCH, ttl_ms=ttl_ms,
                            origin=origin, base_y=_by, main_pos=_mp,
                            spawn_off=(_L * _mm.sin(_a5), -_L, _L * _mm.cos(_a5))))
                    out.append({"timeline": timeline, "groups": batch})
                return out

            appearances = _build_appearances(w.get("enemy_appearance"), 0,
                                             origin=origin, _by=base_y,
                                             _mp=main_pos)
            if not appearances:
                appearances = [{"timeline": 0,
                                "groups": [_kongary_group("random", 0,
                                                          origin=origin,
                                                          base_y=base_y,
                                                          main_pos=main_pos)]}]

            # ★★★ rush = 这一波的「收尾清场」，不给就永远进不了下一波 ★★★
            #
            # 客户端（反汇编）：
            #   WaterShootingWave.Update @0x1E57DEC
            #     0x1E57F4C  ldr s0, [x8, #0x68]   ; rushStartTime
            #     0x1E57F54  b.le 0x1E57F6C        ; <=0 → 整段跳过，永远不触发 rush
            #     0x1E57F68  cbz w8, _PlayRush()   ; 到点且没开始 → 进 rush
            #   WaterShootingWave.<_PlayRush>d__35 @0x1E5AC58
            #     bl WaterShootingEnemyManager.EnemyAllKill()
            #        → 场上剩下的敌人全部 Kill()（0x1DD4FE8 清 enemyInfo.isEnabled）
            #
            # 而这一波是否结束，只看 EnemyManager.isAllDestroy（0x1E57EF0）——
            # 它数的是 WaterShootingEnemyInfo.isEnabled（0x1DD5E04 读 0x48）。
            # 自然超时消失的敌人**不会**清这个标志（_DisappearAnimation 只调
            # SetModelActive(false)），所以只要漏掉一只没打中，这一波就永远不结束，
            # WAVE 2 永远不出现、上面的 WAVE 计数器也不会跳。
            #
            # 官方主数据里 easy_1 第 1 波的 rush 是 start=0 / 空表（没有收尾），
            # 那种关就纯靠玩家把每一只都打掉。为免卡死，start<=0 时补一个
            # 「只清场、不刷怪」的 rush（enemy_appearance 空表）：
            # EnemyAllKill 清空之后场上没有敌人 → isAllDestroy → 正常进下一波。
            rush_raw = w.get("rush") if isinstance(w.get("rush"), dict) else {}
            try:
                rush_start = int(float(rush_raw.get("start") or 0))
            except (TypeError, ValueError):
                rush_start = 0
            # rush = 这一波的收尾刷怪/清场（官方表里有就照抄，没有就补清场）
            rush_apps = _build_appearances(rush_raw.get("enemy_appearance"), 20,
                                           ttl_ms=60000, origin=origin,
                                           _by=base_y, _mp=main_pos)
            if rush_start <= 0 and not rush_apps:
                # 官方有些关（easy_1 第 1 波就是）rush 是空的，纯靠玩家打完。
                # 漏一只就永远进不了 WAVE 2，所以补一个「只清场、不刷怪」的收尾。
                rush_start = 30000
            waves.append({
                "vr_water_situation_id": w.get("vr_water_situation_id") or "beachvolleyball_fixed",
                "enemy_appearance": appearances,
                "rush": {"start": rush_start, "enemy_appearance": rush_apps},
                # Must be a real character id.  WaterShootingResourceManager
                # ._CollectCharacterAssets walks each wave's characters to
                # preload their assets, and the empty string that used to be
                # here is what raised
                #   NullReferenceException
                #   WaterShooting.WaterShootingResourceManager._CollectCharacterAssets
                #   ...<RequestPreDownload>d__7.MoveNext
                # right after S-WaterShootingScene.  sub_char comes from the
                # caller when it knows better (userVrWaterCharacter), else we
                # fall back to the main character so the set is at least whole.
                "sub_character_id": w.get("sub_character_id") or sub_char,
            })
        if not waves:
            _sit0 = SITUATIONS.get("beachvolleyball_fixed") or {}
            _cp0 = (_sit0.get("camera_position") or {}).get("location") or {}
            _origin = (float(_cp0.get("x") or 0), float(_cp0.get("z") or 0))
            _by0 = float(_cp0.get("y") or 1.5)
            _mp0 = (_sit0.get("main_character") or {}).get("location") or {}
            _mpv = (float(_mp0.get("x") or 0), float(_mp0.get("y") or 0) + 0.9,
                    float(_mp0.get("z") or 0))
            waves = [{"vr_water_situation_id": "beachvolleyball_fixed",
                      "enemy_appearance": [{"timeline": 0,
                                            "groups": [_kongary_group(
                                                "random", 0, origin=_origin,
                                                base_y=_by0, main_pos=_mpv)]}],
                      "rush": {"start": 30000, "enemy_appearance": []},
                      "sub_character_id": ""}]

        # ★ 记住这次的阵容 ★
        #
        # 客户端不另发「保存我的选择」的调用 —— 实测时序就是这个提交点：
        #   userVrWaterCharacter（打开选择界面，拉配置）
        #   -> userDressFitting / dressChangeFavoriteStatus（玩家在里面挑人换装）
        #   -> vrwaterStart（带着挑好的人开打）
        # 把它写进 state，下次 userVrWaterCharacter 就能答对，
        # 「メンバー選択」界面和资源预载（_CollectCharacterAssets）才跟得上。
        try:
            if isinstance(state, dict):
                state["userVrWaterCharacter"] = {
                    "data": [{
                        "main_character_id": char_id,
                        "main_switch_character_id": "",
                        "waves": [{"sub_character_id": w.get("sub_character_id") or "",
                                   "sub_switch_character_id": ""} for w in waves],
                        "time": {"create": 0, "update": 0},
                    }]
                }
        except Exception:
            pass

        try:
            _w0 = waves[0] if waves else {}
            _apps0 = (_w0.get("enemy_appearance") or [])[:3]
            _dbg("vrwaterStart req=%r matched=%r waves=%d main=%r "
                 "w0=%r n_app=%d first=%s rush=%r"
                 % (stage_id, (stage or {}).get("vr_water_stage_id"), len(waves),
                    char_id, _w0.get("vr_water_situation_id"),
                    len(_w0.get("enemy_appearance") or []),
                    [(a["timeline"], a["groups"][0]["resource_id"],
                      a["groups"][0]["init_position"]) for a in _apps0],
                    _w0.get("rush")))
        except Exception:
            pass

        return {
            "vr_water_stage_id": stage_id or "easy_1",
            "main_character_id": char_id,
            "main_switch_character_id": "",
            "main_character_motion": motion,
            "waves": waves,
        }

    def user_vrwater_character(state, data):
        """UserVrWaterCharacterResponseDto -- who plays, and with whom.

            { string main_character_id, main_switch_character_id;
              { string sub_character_id, sub_switch_character_id; }[] waves;
              { ulong create, update; } time; }

        BUILT, not recovered: the offline build cached only the stage scores
        (userVrWater).  This is the pairing the water gun preloads assets for --
        WaterShootingResourceManager._CollectCharacterAssets walks it -- and it
        was being answered with `{}`, leaving main_character_id null.

        The account's own character comes from userBase when present.

        ★★ 伙伴必须是**不同的**角色，不能把主角复制几份 ★★
        「メンバー選択」界面按这个列表逐槽位显示角色（MAIN / WAVE1 / WAVE2），
        原来每个 wave 都填同一个 char，结果**三个槽位全是樱子** —— 这本身就是错的，
        用户 2026-10-04 直接指出「选择界面全是樱子，怎么可能没错」。
        正确来源是玩家真正拥有的角色表 userCharacter.characters
        （本存档 23 个：miy/sio/wak/yui/nao/sak/...），排除主角后按顺序取。
        """
        # ★★★ 玩家选过的阵容优先 ★★★
        #
        # vrwaterStart 会把那一次的 main + 每个 wave 的 sub 记进 state 的
        # userVrWaterCharacter（见那边的 _remember_lineup），这里先读它。
        # 老代码只从 userBase 读一个固定主角 —— 界面和资源预载都吃这个值，
        # 所以**无论玩家在「メンバー選択」里挑谁，回来还是 sak**，
        # 这正是用户报的「水铁炮无法自己选角色」的另一半。
        saved = {}
        try:
            rows = (state.get("userVrWaterCharacter") or {}).get("data") or []
            if rows and isinstance(rows[0], dict) and rows[0].get("main_character_id"):
                saved = rows[0]
        except Exception:
            saved = {}

        char = saved.get("main_character_id") or ""
        if not char:
            try:
                rows = (state.get("userBase") or {}).get("data") or []
                for r in rows:
                    char = r.get("character_id") or r.get("main_character_id")
                    if char:
                        break
            except Exception:
                char = None
        if not char:
            char = "sak"

        # 玩家拥有的角色，按存档顺序，排除主角
        # （和 vrwaterStart 共用 _pick_partners，保证"界面显示谁"与"战斗里建谁"一致）
        auto = _pick_partners(state, char)

        # 玩家自己挑过的副角排前面；站位表就是 main + 2 sub，所以恒补齐到 2 个。
        # 排除和主角同 id 的 —— 客户端按 id 去重，主角重复会让一个模型不建。
        subs = []
        for w in (saved.get("waves") or []):
            if isinstance(w, dict):
                s = w.get("sub_character_id") or ""
                if s and s != char and s not in subs:
                    subs.append(s)
        for p in auto:
            if len(subs) >= 2:
                break
            if p != char and p not in subs:
                subs.append(p)
        partners = subs[:2] or auto

        # ★★ 波数必须与 vr_water_stage 里的最多波数一致，不能随便给 ★★
        #
        # 客户端把 main + 每个 wave 的副角都做成一个模型，
        # 再按"该角色排第几"（UserVrWaterCharacterDetail.viewIndex）去索引**站位表**：
        #
        #   VRWaterShootingCharacterSelectModelController.UpdateCharacterModel @0x1A247CC
        #     0x1A24A38:  ldrsw x22, [x0, #0x10]   ; viewIndex
        #     0x1A24A3C:  ldr   w8,  [x23, #0x18]  ; 站位表长度
        #     0x1A24A40:  cmp   w8, w22
        #     0x1A24A44:  b.hi  #0x1A24A50         ; 无符号比较，越界就往下掉
        #     0x1A24A4C:  bl    #0x2434D08         ; ThrowArgumentOutOfRangeException
        #
        # 原来这里写 range(3)（1 主 + 3 副 = 4 个角色），而站位表放不下，
        # 于是**点角色选择时**抛 ArgumentOutOfRangeException、模型加载中断
        #（app_log 栈：_CreateCharacter>b__0 -> _OnCreateComplete -> UpdateCharacterModel）。
        #
        # 依据（两条独立证据都指向 2）：
        #   ① vr_water_stage 全部 16 关，waves 长度最大就是 2
        #      （2 波的有 6 关，1 波 5 关，0 波 5 关）
        #   ② vr_water_situation 的结构本身就是 main_character + sub_character 两个位置
        # 伙伴已在上面用 _pick_partners 取好（长度恒为 2，且与 vrwaterStart 同源）
        _dbg("userVrWaterCharacter main=%r subs=%r" % (char, partners))
        waves = [{"sub_character_id": p, "sub_switch_character_id": ""}
                 for p in partners]
        return {
            "main_character_id": char,
            "main_switch_character_id": "",
            "waves": waves,
            "time": {"create": 0, "update": 0},
        }

    def vrwater_start_flying(state, data):
        """VrwaterStartFlyingResponseDto (dump.cs:462981) —— フライング（飞行）关卡。

        哪几关走这条路：`vr_water_stage` 里 `vr_water_flying_id` 非空的那 5 关
        （special_flying_1..5 → flying1..5）。它们和普通关有两处不同：
          · `mode_list` = `[{mode: 2}]`，2 = VrWaterMode.FLYING
          · `waves` 是**空数组** —— 飞行模式的位置数据不在 waves 里，而在
            `vr_water_flying` 表（每行带 `situations[].location/rotation`
            和 `camera_motion_resource_id`）
        所以响应只要 5 个 string，没有 enemy_appearance 那套。

        请求（VrwaterStartFlyingRequest dump.cs:491578）：
            {string vr_water_stage_id;
             {string character_id; string switch_character_id; string[] dress_ids;} main;
             [{ {string character_id; string switch_character_id;} sub }] waves}

        HANDLER_GAPS.md:232 原本把它标成裸 `{}` —— 那样这份 DTO 的字符串全为
        null，客户端校验不过，这 5 关一个都进不去。
        """
        char_id = ""
        if isinstance(data, dict):
            main = data.get("main")
            if isinstance(main, dict):
                char_id = main.get("character_id") or ""
            if not char_id:
                char_id = data.get("character_id") or ""
        if not char_id:
            try:
                for r in ((state or {}).get("userBase") or {}).get("data") or []:
                    char_id = r.get("character_id") or r.get("main_character_id") or ""
                    if char_id:
                        break
            except Exception:
                char_id = ""
        if not char_id:
            char_id = "sak"

        # 飞行关只有一个副位（waves 为空是设计，不是缺数据），
        # 所以按 1 个伙伴取 —— 和 userVrWaterCharacter / vrwaterStart 同源，
        # 保证"界面显示谁"和"飞行里建谁"一致。
        partners = _pick_partners(state, char_id, 1)
        sub = partners[0] if partners else char_id

        stage_id = ""
        if isinstance(data, dict):
            stage_id = data.get("vr_water_stage_id") or ""

        _dbg("vrwaterStartFlying stage=%r main=%r sub=%r  (飞行关没有コンガリー，只有メロ)"
             % (stage_id or "special_flying_1", char_id, sub))
        return {
            "vr_water_stage_id": stage_id or "special_flying_1",
            "main_character_id": char_id,
            "main_switch_character_id": "",
            "sub_character_id": sub,
            "sub_switch_character_id": "",
        }

    def vrsleep_start(state, data):
        """VrsleepStartResponseDto (dump.cs:462660) —— VR添い寝的演出剧本。

        用户 2026-10-04：「vr换衣和vr睡觉都有vr演出，现在演出没有，只有一个不动的模型」

        客户端链路（反汇编 @0x1A1314C VRSleepPlayScriptManager.<LoadScript>d__15.MoveNext）：
            0x1A131E4  Dictionary<string,List<VRSleepCharacterScriptInfo>>.get_Item(characterId)
            0x1A13238  List.Find(x => x.vrSleepMotionType == type)
            0x1A1324C  x22 = info.content                       ; 就是剧本原文
            0x1A132E8  content.Replace("{nao_reaction1}", "mot_vr_cmn_bedreact-01_in")
            0x1A13314  engine.LoadScript(content)  ->  Parser.Parse
        —— 所以 `content` 是 **ScriptEngine 剧本原文**，占位符 `{<char>_<type 小写>}` 由
        客户端自己替换（服务端不用管）。`Engine.Play` 发现 commands 为空就打
        `Script is not loaded`（0x2160F9C）—— 正是设备日志里那条。

        响应结构（抓自真机的请求体 dump.cs:491353）：
            请求 {string vr_sleep_id; bool is_special; string[] dress_ids;
                  string sub_character_id; string[] sub_character_dress_ids;}
            响应 {main_character_motion_list[], sub_character_motion_list[]}
                 每项 {string content; VrSleepMotionType vr_sleep_motion_type;}

        ★ `vr_sleep_motion_type` 必须是**整数**（JsonUtility 只认整数）：
          INITIAL=0 / PRE_SLEEP=1 / REACTION1..5=2..6（dump.cs:812300）

        剧本来自 offline_stories.json 的 `vrs_<char>_01 / _02 / react_01..05`
        （21 角色 × 7 条 = 147 条，与枚举 7 项一一对应；映射依据是剧本里的
        `motions={nao_reaction1}` 占位符与客户端构造的替换名完全吻合）。
        """
        sleep_id = ""
        sub_id = ""
        if isinstance(data, dict):
            sleep_id = data.get("vr_sleep_id") or ""
            sub_id = data.get("sub_character_id") or ""

        main_id = ""
        sub_default = ""
        for r in (master_config().get("vr_sleep") or {}).get("data") or []:
            if isinstance(r, dict) and r.get("vr_sleep_id") == sleep_id:
                main_id = r.get("character_id") or ""
                sub_default = ((r.get("detail") or {}).get("default_sub_character_id")
                               or "")
                break
        if not main_id:
            # vr_sleep_<char>_<kind> 的兜底解析
            parts = sleep_id.split("_")
            if len(parts) >= 3:
                main_id = parts[2]
        if not main_id:
            main_id = "sak"
        if not sub_id:
            sub_id = sub_default          # double 模式主表里带的默认副角

        store = story_scripts.stories()

        def _list(cid):
            if not cid:
                return []
            out = [
                {"content": store.get("vrs_%s_01" % cid) or "",
                 "vr_sleep_motion_type": 0},                       # INITIAL
                {"content": store.get("vrs_%s_02" % cid) or "",
                 "vr_sleep_motion_type": 1},                       # PRE_SLEEP
            ]
            for n in range(1, 6):
                out.append({
                    "content": store.get("vrs_%s_react_%02d" % (cid, n)) or "",
                    "vr_sleep_motion_type": 1 + n,                 # REACTION1..5
                })
            return out

        return {
            "main_character_motion_list": _list(main_id),
            "sub_character_motion_list": _list(sub_id),
        }

    def vrsleep_get(state, data):
        """VrsleepGetResponseDto (dump.cs:462616) —— 选择界面的解锁状态。

            character_list[]     = {character_id, selected_sub_character_id,
                                    unlock_phase_single, unlock_phase_double}
            sub_character_list[] = {character_id, unlock_phase}
            VrSleepUnlockPhase { LOCK=0, UNLOCK_NORMAL=1, UNLOCK_SPECIAL=2 }

        ★ 枚举发**整数**（零售端真包缓存 1fd451b7…bin 里就是
          `"unlock_phase_single":0` 这种；字符串枚举名 JsonUtility 解析不了）。

        主表 `vr_sleep` 每角色 3 行（_single / _double / _sub），这里按角色汇总；
        解锁状态属于玩家进度，主表没有，一律给 UNLOCK_SPECIAL(2) —— 锁着的话
        玩家还是点不进去，等于没修。
        """
        rows = (master_config().get("vr_sleep") or {}).get("data") or []
        by_char = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            cid = r.get("character_id")
            if not cid:
                continue
            d = r.get("detail") or {}
            by_char.setdefault(cid, {})[d.get("type")] = d

        char_list = []
        sub_list = []
        for cid in sorted(by_char):
            dbl = by_char[cid].get(1) or {}
            char_list.append({
                "character_id": cid,
                "selected_sub_character_id": dbl.get("default_sub_character_id") or "",
                "unlock_phase_single": 2,
                "unlock_phase_double": 2,
            })
            if by_char[cid].get(2) is not None:
                sub_list.append({"character_id": cid, "unlock_phase": 2})

        return {"character_list": char_list, "sub_character_list": sub_list}

    def vrwater_get_popup(state, data):
        """VrwaterGetPopupResponseDto { string dress_id; }

        The "you unlocked a new water-gun outfit" popup.  Empty string is a
        valid value meaning there is nothing to show (this is a plain string
        field, so "" is safe -- unlike a null, which the client's validator
        rejects).
        """
        return {"dress_id": ""}

    def mypage_story_list(state, data):
        """MypageStoryListResponseDto (dump.cs:447339) —— VRラウンジ 的角色小故事。

        请求 `{"character_id":"non"}`（MypageStoryListRequest.CreateAPI @0x1C3DCE4，
        参数就是 character_id）。

        ★ 之前回的是 empty_responses.json 里的 `{"character_id":"","list":[]}`，
        两个问题：
          ① `character_id` 被丢成空串 —— 客户端发什么就该原样回什么；
          ② `list` 空 → VRラウンジ 里角色的「小故事」一条都没有。

        实测触发（一台 Android 15 平板，经隧道，2026-10-04 11:24 北京）：
        在 VRラウンジ 里连续切角色 tih / tum / non，
        每切一次发一条本调用。响应里 `list` 的用法见
        story_scripts.mypage_vr_stories 的注释。

        只有一条故事的角色（mom / yam 只有 `vr_01`）就只回 1 条，
        完全没有的角色回空 `list`。
        """
        char_id = ""
        if isinstance(data, dict):
            char_id = data.get("character_id") or ""
        return {
            "character_id": char_id,
            "list": story_scripts.mypage_vr_stories(char_id),
        }

    # ★★★ 2026-11-09：用户报「胜利数据存不进关卡」★★★
    #   dump.cs 里客户端有 vrwaterEnd / userVrWater 两套接口：
    #     VrwaterEndRequest {
    #         int sequence; string _vr_water_stage_id; int _score;
    #         int _remain_hp_percentage; VrWaterDifficulty _difficulty;
    #         VrWaterPlayType _play_type;
    #     }
    #     VrwaterEndResponseDto { released_modes[] }   // {stage_id, situation_id, mode}
    #     UserVrWaterResponseDto { stages[] }          // {stage_id, score,
    #                                                   released_modes[], is_new, time}
    #   但服务端两个都没注册 —— 通关请求直接 404，成绩无处落地。
    def _stage_rows(state):
        rows = (state or {}).get("userVrWaterStages")
        if isinstance(rows, list):
            return rows
        return []

    def user_vrwater(state, data):
        """关卡进度列表。首次进游戏时把所有关卡补成 score=0。"""
        rows = _stage_rows(state)
        if not rows:
            for r in (master_config().get("vr_water_stage") or {}).get("data") or []:
                sid = r.get("vr_water_stage_id")
                if not sid:
                    continue
                rows.append({
                    "vr_water_stage_id": sid,
                    "score": 0,
                    "released_modes": [],
                    "is_new": False,
                    "time": {"create": 0, "update": 0},
                })
            if isinstance(state, dict):
                state["userVrWaterStages"] = rows
        return {"stages": rows}

    def vrwater_end(state, data):
        """通关结算：写最高分 + 返回本次解锁的 modes。

        VrWaterMode: VIEW=0, TRICK=1, FLYING=2
        released_modes 里给每个 situation 的 VIEW；分数达标再解锁 TRICK。
        """
        d = data if isinstance(data, dict) else {}
        sid = (d.get("vr_water_stage_id")
               or d.get("stage_id") or "")
        try:
            score = int(d.get("score") or 0)
        except (TypeError, ValueError):
            score = 0

        # 解锁阈值沿用 AppMedia 攻略里各关卡的基准（10000 / 28000 / 30000 / 40000）
        TRICK_GATE = {"easy_1": 10000, "normal_1": 28000, "hard_1": 30000}

        rows = _stage_rows(state)
        cur = None
        for r in rows:
            if r.get("vr_water_stage_id") == sid:
                cur = r
                break
        if cur is None:
            cur = {"vr_water_stage_id": sid, "score": 0,
                   "released_modes": [], "is_new": False,
                   "time": {"create": 0, "update": 0}}
            rows.append(cur)

        if score > int(cur.get("score") or 0):
            cur["score"] = score
            cur["is_new"] = True
        cur["time"] = {"create": int(cur.get("time", {}).get("create") or 0),
                       "update": 0}
        # 已解锁的 mode 列表（int[]），供 userVrWater 回读
        _modes = set(cur.get("released_modes") or [])
        _modes.add(0)                                   # VIEW 必给
        if score >= {"easy_1": 10000, "normal_1": 28000,
                     "hard_1": 30000}.get(sid, 10000):
            _modes.add(1)                               # TRICK
        cur["released_modes"] = sorted(_modes)
        if isinstance(state, dict):
            state["userVrWaterStages"] = rows

        # 本次解锁：该关卡每个 situation 的 VIEW；分数够再给 TRICK
        released = []
        stage_row = None
        for r in (master_config().get("vr_water_stage") or {}).get("data") or []:
            if r.get("vr_water_stage_id") == sid:
                stage_row = r
                break
        if stage_row:
            gate = TRICK_GATE.get(sid, 10000)
            for w in stage_row.get("waves") or []:
                sit = w.get("vr_water_situation_id") or ""
                if not sit:
                    continue
                released.append({"vr_water_stage_id": sid,
                                 "vr_water_situation_id": sit,
                                 "mode": 0})          # VIEW
                if score >= gate:
                    released.append({"vr_water_stage_id": sid,
                                     "vr_water_situation_id": sit,
                                     "mode": 1})      # TRICK
        return {"released_modes": released}

    # ★★★ 2026-11-09：用户报「水铁炮关卡的好友排行榜没有显示」★★★
    #   字符串字面量里有 'vrwaterGetRanking'，但服务端没注册 → 404。
    #   VrwaterGetRankingRequest  { sequence, _vr_water_stage_id, _offset, _limit }
    #   VrwaterGetRankingResponseDto {
    #       int rank; int count; VrwaterGetRankingListResponseData[] list;
    #   }
    #   list[] { user_id, name, rank, score,
    #            honor {honor_id, vtc_rank},
    #            card  {card_id, user_card_id, attribute, card_type, rarity,
    #                   phase, level, skill_levels{skill1..3}, memory_board{...}} }
    #   没有好友系统 → 只返回玩家自己一条；card/honor 给最小完整结构避免 NRE。
    def vrwater_get_ranking(state, data):
        d = data if isinstance(data, dict) else {}
        sid = (d.get("vr_water_stage_id")
               or d.get("stage_id") or "")

        score = 0
        for r in (state or {}).get("userVrWaterStages") or []:
            if r.get("vr_water_stage_id") == sid:
                score = int(r.get("score") or 0)
                break

        name = "キャプテン"
        uid = "ag2-local-captain"
        try:
            uc = (state or {}).get("userCharacter") or {}
            for k in ("name", "user_name", "nickname"):
                if uc.get(k):
                    name = str(uc[k])
                    break
            if uc.get("user_id"):
                uid = str(uc["user_id"])
        except Exception:
            pass

        row = {
            "user_id": uid,
            "name": name,
            "rank": 1,
            "score": score,
            "honor": {"honor_id": "", "vtc_rank": 0},
            "card": {
                "card_id": "",
                "user_card_id": "",
                "attribute": 0,
                "card_type": 0,
                "rarity": 0,
                "phase": 0,
                "level": 0,
                "skill_levels": {"skill1": 0, "skill2": 0, "skill3": 0},
                "memory_board": {
                    "parameter": {},
                    "skills": {},
                    "skill_release_count": {},
                    "inherences": {},
                    "unlock": False,
                    "complete": False,
                },
            },
        }
        return {"rank": 1, "count": 1, "list": [row]}

    handlers["vrkaraokeStart"] = vrkaraoke_start
    handlers["vrdressingGetScriptList"] = vrdressing_get_script_list
    handlers["vrwaterStart"] = vrwater_start
    handlers["vrwaterStartFlying"] = vrwater_start_flying
    handlers["vrsleepStart"] = vrsleep_start
    handlers["vrsleepGet"] = vrsleep_get
    handlers["userVrWaterCharacter"] = user_vrwater_character
    handlers["vrwaterGetPopup"] = vrwater_get_popup
    handlers["userVrWater"] = user_vrwater
    handlers["vrwaterEnd"] = vrwater_end
    handlers["vrwaterGetRanking"] = vrwater_get_ranking
    handlers["mypageStoryList"] = mypage_story_list
