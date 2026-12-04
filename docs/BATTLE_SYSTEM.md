# AG2 战斗系统规格

> 来源：**以客户端自己的 DTO 为准**（`dump.cs` 反编译，权威且完整），
> 公式与语义参考日服/国服攻略站（AppMedia / Gamerch / 游民星空 / ai7）。
> 客户端版本 5.9.1(258)，IL2CPP。

---

## 一、总体架构

**战斗的输入数据全部由服务端下发。** 客户端不做任何关卡/敌人的本地定义，它只负责表现和结算上报。
这一点是理解整个系统的关键 —— `QuestStartResponseDto` 里带着**完整的波次、敌人参数、敌人技能、
敌人 AI、奖励表**，客户端拿到就能打。

```
客户端                             服务端
  │                                  │
  ├─ masterGet(stage) ───────────────►│  关卡主数据（含波次→敌人组引用）
  ├─ masterGet(skill/skill_effect/skill_ai/enemy…) ►│  技能、效果、AI 主数据
  │                                  │
  ├─ questStart(stage_id, deck_name, supporter_id, times)
  │                                  │  服务端组装：
  │                                  │   stage → mode.waves[].enemy_group_set_id
  │                                  │        → 敌人组 → 敌人（参数/技能/AI/奖励）
  │                                  │        + 玩家卡组（主卡+副卡+贴纸+能力板）
  │◄──── QuestStartResponseDto ──────┤  返回 token + waves[] + deck_cards[] + enemy_skills[]
  │                                  │
  │  本地跑战斗（纯客户端模拟，逐帧）  │
  │  记录 skillRecords / 伤害统计      │
  │                                  │
  ├─ questEnd(stage_id, token, waves[], 伤害统计…)
  │                                  │  服务端校验 token → 结算奖励
  │◄──── QuestEndResponseDto ────────┤  返回新状态 + 各类奖励 + 评分
```

**中断续行**：`questStart` 返回的 `token` 会被客户端连同战斗快照存到本地
（`MMDataManager.SaveFixedData` / `SaveExecuteData`）。下次登录时客户端把 token 带上来调
`/checkInterruptedData`，服务端回答这个 token 还能不能续（`is_valid`），
不能续就弹「他の端末でクエスト中のデータを破壊して、ログインしますか？」。

---

## 二、协议契约

### 2.1 `questStart`

**请求** `QuestStartRequest`

| 字段 | 类型 | 说明 |
|---|---|---|
| `stage_id` | string | 关卡 ID |
| `deck_name` | string | 卡组名 |
| `supporter_id` | string | 助战（好友/路人）ID，可空 |
| `times` | int | 连战次数（扫荡/连续挑战） |

**响应** `QuestStartResponseDto`

| 字段 | 类型 | 说明 |
|---|---|---|
| `token` | string | **本场战斗的会话令牌**，`questEnd` 要带回来 |
| `auto` | bool | 是否自动战斗 |
| `stage_id` | string | 回显 |
| `supporter` | `BattleDeckCardDto` | 助战卡 |
| `deck_cards` | `BattleDeckCardDto[]` | **我方队伍**（主卡 + 副卡） |
| `operator_id` | string | 操作角色 |
| `waves` | `BattleWaveDto[]` | **波次与敌人**（核心） |
| `enemy_skills` | `EnemySkillDto[]` | 本关用到的敌人技能库 |
| `stage_model` | `StageModelDto` | 舞台 3D 布局 |
| `return_stamina` | int | 返还体力 |
| `return_key_item` | int | 返还钥匙道具 |
| `default_ai` | `EnemyAiDto` | 默认敌人 AI |
| `siege` | `QuestStartSiegeResponseData` | 攻城战（大讨伐）数据 |

### 2.2 `questEnd`

**请求** `QuestEndRequest`

| 字段 | 类型 | 说明 |
|---|---|---|
| `stage_id` | string | |
| `token` | string | `questStart` 发的令牌 |
| `waves` | `QuestEndWavesDto[]` | `{ enemies: string[] }` —— 每波实际击破的敌人 ID |
| `max_damage` | int | 最大单击伤害 |
| `average_damage` | int | 平均伤害 |
| `battle_turn` | int | 实际回合数 |
| `max_boss_damage` | int | 对 Boss 最大伤害 |
| `total_damage` | int | 总伤害 |

**响应** `QuestEndResponseDto`

| 字段 | 类型 | 说明 |
|---|---|---|
| `user` | `QuestEndUserResponseData` | 玩家状态（经验/体力/BP/等级…） |
| `card` | `QuestEndCardResponseData[]` | 卡牌变化（获得/升级/突破） |
| `character` | `QuestEndCharacterResponseData[]` | 角色变化（亲密度等） |
| `status` | `QuestEndStatus` | |
| `enemy_rewards` | `RewardDto` | 敌人掉落 |
| `luna_rewards` | `RewardDto` | ルナ（通用素材）掉落 |
| `first_time_rewards` | `RewardDto` | 首次通关奖励 |
| `intimacy_rewards` | `RewardDto` | 亲密度奖励 |
| `score_event_result` | `QuestEndScoreEventResultResponseData` | 计分活动结果 |
| `grade_reward_list` | `QuestEndGradeRewardListResponseData[]` | 评级奖励 |
| `score_reward_list_all` | `QuestEndScoreRewardListAllResponseData[]` | 分数档奖励 |
| `supporter` | `QuestEndSupporterResponseData` | 助战反馈 |
| `supporter_status` | `SupporterStatus` | |
| `score` / `bonus_score` / `defense_point` | int | 得分 / 加成分 / 防卫点 |
| `remain_hp_percentage` | int | 剩余血量百分比 |
| `stage_grade` / `before_stage_grade` | `QuestStageGrade` | 本次评级 / 之前评级 |
| `before_data` | `QuestEndBeforeDataResponseData` | |
| `current` | string | |
| `challenge_count` | int | 挑战次数 |
| `new_dresses` | `QuestEndNewDressesResponseData[]` | 新获得的服装 |
| `new_characters` | `QuestEndNewCharactersResponseData[]` | 新角色 |

### 2.3 中断数据

| 路由 | 响应 | 语义 |
|---|---|---|
| `POST /checkInterruptedData` | `BattleCheckInterruptedResponseDto { bool is_valid }` | **裸 DTO，不要套 `MeloResponseDto` 信封**。`true` = 提交的 token 还能续 → 客户端不弹框；`false` → 弹销毁确认框 |
| `POST /removeInterruptedData` | 同形 | 销毁中断数据 |

> ⚠️ 客户端里还有一套 `Melo.Api.UserCheckInterruptedData`（响应是 `MeloResponseDto` 信封，
> DTO 在 `+0xFC0`），**和这条路由不是一回事**，别搞混。

---

## 三、数据模型

### 3.1 卡牌（`BattleCardDto`）

```
BattleCardDto
  user_card_id        string     玩家持有卡实例 ID
  card_id             string     卡定义 ID
  name                string
  level / phase       int        等级 / 突破阶段
  skill_levels        BattleCardSkillLevelsResponseData   各技能等级
  parameter           BattleParameterDto      主卡参数
  ability_parameter   BattleParameterDto      能力板加成
  memory_board        MemoryBoardDto          记忆板
  partner_skill       BattleCardPartnerSkillResponseData  搭档技能
  resource_ids        string[]    资源（模型/图标）
  voice[]             BattleCardVoiceResponseData
```

**`BattleParameterDto`**（= `BattleCharacterParameterData`）

```
attribute              Attribute      属性
weapon                 WeaponType     武器种
characterId            string
health / attack / defense / speed / dexterity / evasion   int
criticalProbability    float          暴击率
```

### 3.2 卡组（`BattleDeckCardDto`）

```
BattleDeckCardDto
  main        BattleCardDto     主卡
  sub         BattleCardDto[]   副卡（3 张）
  skill_ai_id string            自动战斗用的技能 AI
  formation   TeamFormationType 阵型：NONE / FRONT / BACK / ASSIST
```

### 3.3 波次与敌人

```
BattleWaveDto
  enemies                  BattleWaveEnemiesResponseData[]
  bgm                      string
  character_position_list  BattleWaveCharacterPositionListResponseData[]

BattleWaveEnemiesResponseData
  enemy_id                 string
  attribute                string
  weak_weapon_types        int[]          弱点武器种
  enemy_ai                 EnemyAiDto
  level                    int
  name                     string
  is_boss                  bool
  parameter                BattleParameterDto
  idle_camera_resource_id  string
  model                    BattleWaveEnemiesModelResponseData
  skills                   BattleEnemySkillDto[]
  skill_wrapper_ids        string[]
  charge_skill_ids         string[]        蓄力技
  charge_skills            BattleWaveEnemiesChargeSkillsResponseData[]
  inherences               string[]        固有特性
  exp / luna               int             击杀给的经验 / ルナ
  rewards                  BattleWaveEnemiesRewardsResponseData[]
  shader                   EnemyShader
  big_boss                 BattleWaveEnemiesBigBossResponseData
  siege                    BattleWaveEnemiesSiegeResponseData
  animation_type           BattleAnimationType   NORMAL / BIGBOSS
  drop_model_type          QuestDropType         BOX / BAG
```

### 3.4 技能

**主数据**（服务端下发）

```
SkillMasterResponseData
  skill_id, name, description
  skill_type          SkillType           LEADER / ACTIVE / GROUP / PVP_ACTIVE / PVP_PASSIVE
  battle_target       SkillBattleTarget   ENEMY / USER / ALL / SELF / GROUP
  resource_id         string              演出资源
  sub_motion_list     SkillSubMotionListResponseData[]
  icon_resource_id / icon_effect_resource_id / icon_all_resource
  hide_parts          SkillHidePartsResponseData
  reset_scale         bool
  skill_level_list    SkillSkillLevelListResponseData[]    ★ 各等级的具体数值
  max_level           int
  ai_action           AiAction
  stage_model_id      string
  is_hidden_shadow / weapon_resource_id / is_hidden_weapon / sub_model_id
```

**效果**

```
SkillEffectMasterResponseData
  skill_effect_id, name
  rank              int
  target            SkillEffectTarget   单体/全体/按属性/按武器/前后卫…
  target_num        int
  is_main_group     bool
  probability       int                  发动概率
  detail            SkillEffectDetailResponseData   ★ 效果本体
```

**战斗中的技能实例** `BattleCharacterSkillData`

```
  skillId, name, description, overrideCooldownDescription
  level / maxLevel
  type            BattleSkillType
  passiveTarget   BattlePassiveSkillTarget   FIRST_WAVE / ALL_WAVE
  target          BattleTargetGroup
  effects         BattleCharacterSkillEffectData[]
  resourceId / iconResourceId / iconEffectResourceId / iconAllResource / iconAttributeResource
  subMotions      BattleCharacterSkillSubMotionData[]
  coolDown        int                     冷却
  releaseCount    int                     解禁所需次数
  useLimit        int                     使用次数上限
  useLimitType    BattleSkillUseLimitType USE_COUNT / PLAYER_REFERENCE_CHANGE_COUNT
  condition       BattleSkillConditionData
  remainCoolDown / useCount / activatedCount
  aiAction        AiAction
  stageModelId    string
```

**技能 AI** `SkillAiMasterResponseData`

```
  skill_ai_id     string
  name            string
  pattern         SkillAiPatternResponseData[]   出招模式
```

### 3.5 敌人 AI（`EnemyAiDto`）

```
EnemyAiDto
  enemy_ai_id   string
  is_default    bool
  hate_rate     EnemyAiHateRateResponseData   ★ 仇恨权重表
```

**仇恨权重**（决定敌人打谁）

| 权重字段 | 含义 |
|---|---|
| `weakening_character_hate` | 身上有弱体（デバフ）的角色 |
| `danger_health_character_hate` | 濒死角色 |
| `advantage_attribute_character_hate` | 属性克制自己的角色 |
| `disadvantage_attribute_chracter_hate` | 被自己克制的角色 |
| `half_health_character_hate` | 血量过半以下 |
| `attack_card_hate` / `defense_card_hate` / `health_card_hate` / `support_card_hate` | 按卡牌类型（攻/防/血/辅） |
| `skill_select_rate` | 选择技能 vs 普攻的比率 |
| `state_abnormal.poison/paralys/sleep/confusion/darkness/charm/deadly_poison/gravity/burn` | 按敌人自身所中的状态异常加权 |
| `logic_key[]` | `EnemyAiLogicKey`：`RELEASE_MULTI` = 被多人瞄准时反击 |

**客户端侧的 AI 数据** `BattleCharacterAIData` 是同构的简化版
（`hateRate` 用的是 `sleepingCharacterHate` / `poisonCharacterHate` 这种逐项命名）。

### 3.6 属性 / 武器 / 队伍

| 枚举 | 值 |
|---|---|
| `Attribute` | `RED=0` `BLUE=1` `GREEN=2` `BLACK=3` `WHITE=4` `MIX=5` `ULTIMA=6` |
| `WeaponType` | `SWORD=0` `LANCE=1` `HAMMER=2` `SHOTEL=3` `SATELLITE=4` `GUN=5` |
| `CardType` | `ATTACK=0` `DEFENSE=1` `HEALTH=2` `SUPPORT=3` |
| `Team` | `DOG=0` `CAT=1` `RABBIT=2` `OTHER=3` |
| `TeamFormationType` | `NONE=0` `FRONT=1` `BACK=2` `ASSIST=3` |
| `Difficulty` | `NORMAL=0` `HARD=1` `HELL=2` |
| `PersonalityType` | `POP=0` `SWEET=1` `COOL=2` |

属性克制关系（`RED`→`GREEN`→`BLUE`→`RED`，`BLACK`↔`WHITE`，`ULTIMA` 独立）。

### 3.7 关卡主数据

```
StageMasterResponseData
  stage_id, name, sub_title, area_id
  sequence        int
  difficulty      Difficulty
  mode            StageModeResponseData   ★ 难度分支
  conditions      ConditionDto            开放条件
  first_time_rewards  RewardDto
  background      string
  stage_model_id  string
  intimacy        int
  stamina         int                     消耗体力
  attribute       int[]
  weapon_type     int[]
  is_tower_stage  bool
  quest_type      StageQuestType          NORMAL/TOWER/EVENT/SCORE_EVENT/EC/BIG_BOSS/
                                          TOWER_BB/COLOSSEUM/SIEGE/TOWER_SIEGE/
                                          FIXED_SCORE_EVENT/TOWER_BEGINNER/TOWER_HP
  stage_mag       int
  required_battle_point  int
  challenge_bonus StageChallengeBonusResponseData
  challenge_limit int
  max_battle_turn int
  fixed_score     int
  quest_missions  StageQuestMissionsResponseData[]
  skip_conditions ConditionDto
  initial_defense_point  int
  is_hide_lock    bool
  max_score_turn  int

StageModeResponseData               ★ 服务端用它生成 waves
  type                  string     ← 客户端按 StageMode 枚举解析
  appropriate_level     int        推荐等级
  exp                   int
  stamina               int
  waves                 StageModeWavesResponseData[]   { enemy_group_set_id }
  story_data_id         string
  lose_tip / lose_tip_id
  is_no_continue / is_no_support
  key_item_quantity     int
  has_no_support_bonus  bool
```

> **注意**：`stage.mode.type` 是**字符串**，客户端用 `GameEnumExtend.Parse<StageMode>()` 解析。
> 我们现在的数据里它是**空字符串**，日志会刷 `Enum Parse Failed! type:StageMode value:`。
> `MissionType` / `MissionCategory` / `DeckType` 同理。

---

## 四、战斗数值

> **2026-09-30 更新：官方数值已找到。** 下面 4.1~4.2 原本是从中文攻略实测反推的，
> 后来在 `settings` 主数据（320 行 key/int_value/str_value/bool_value）里发现了
> **完整的官方平衡表**，攻略的数字被逐条证实。实现在 `battle_model.py`。
> **以官方数值为准**，4.1~4.2 保留作为交叉验证。

### 4.0 官方数值表（`settings` 主数据，权威）

```
攻击系数/防御系数
battle.parameter.attack_coefficient                   = 50
battle.parameter.defense_coefficient                  = 33
battle.parameter.pvp_attack_coefficient                = 50
battle.parameter.pvp_defense_coefficient               = 33

暴击与命中
battle.parameter.critical_hit_probability              = 10   (%)
battle.parameter.critical_defense_down_percent         = 0
battle.parameter.pvp_critical_damage_up_percent        = 30   (%)
battle.parameter.near_miss_damage_rate                 = 25   (%)  擦伤伤害
battle.parameter.damage_range                          = 5    (%)  伤害浮动 ±5%
battle.parameter.default_agility                       = 5
battle.parameter.default_accuracy                      = 100

属性克制
battle.parameter.advantage_attribute.damage_fluctuation        = 50  (%)
battle.parameter.advantage_attribute.pvp_damage_fluctuation     = 20
battle.parameter.disadvantage_attribute.damage_fluctuation      = 25  (%)
battle.parameter.disadvantage_attribute.pvp_damage_fluctuation  = 10

弱点
battle.parameter.weak_weapon_coefficient               = 30   (%)
battle.parameter.weak_character_coefficient            = 30   (%)

★ 副卡 —— 攻略说的 30%/36% 在官方数据里得到证实
battle.parameter.sub_card.effect_rate                  = 30   (%)
battle.parameter.sub_card.same_weapon_effect_rate      = 20   (%)

效果命中（附着效果）
battle.parameter.attach_effect_accuracy.base_unit_dexterity           = 100
battle.parameter.attach_effect_accuracy.base_unit_evasion             = 5
battle.parameter.attach_effect_accuracy.dexterity_calibration_percent = 10
battle.parameter.attach_effect_accuracy.evasion_calibration_percent   = 10

战力计算
card.parameter_coefficient                             = 4000
card.skill_lv_coefficient                              = 200000
card.skill_coefficient                                 = 500
card.rarity_coefficient.1 / .2 / .3 / .4               = 10000 / 10000 / 12252 / 17899
card.skill_position_coefficient.skill1/2/3             = 10500 / 11000 / 11500
card.category_coefficient.event / .other               = 9000 / 10000
deck.subcard_power_coefficient                         = 3000
deck.adjustment_coefficient                            = 16500
card.deck_recommend_bias.hp / atk / def                = 40 / 100 / 100

卡牌上限
card.max_level.1 / .2 / .3 / .4                        = 20 / 30 / 40 / 50
card.max_phase                                         = 2
card.max_limit_per_phase                               = 10
card.max_sub_card                                      = 3

战斗开关
battle.enable_card_cutin                               = true
battle.enable_retry                                    = true
battle.legacy_mode.buff_turn / buff_turn_v2 / profile  = true
battle.colosseum.bigboss.play_dead_camera_motion       = true

竞技场
arena.turn_limit                                       = 144

其他
ability.limit / ability.storage_limit                  = 750 / 750
ability.max_continuous_fail_count                      = 99
```

**注意**：`battle.parameter.attach_effect_accuracy` 那一组说明附着类效果（异常状态、增减益）
的命中率是**独立于普通伤害命中**的另一套公式，用 dexterity / evasion 对算。

### 4.0.1 伤害公式（`battle_model.py` 实现）

```
基础伤害 = max(1, (攻击 × 50 − 防御 × 33) / 100)          ← 系数官方，组合方式为推断
最终伤害 = 基础 × 属性系数 × 弱点武器 × 弱点角色 × 暴击 × 浮动
    属性系数  = 1.50（克制）/ 1.00（中性）/ 0.75（被克）
    弱点武器  = 1.30（武器种在该敌人 weak_weapon_types 里）
    弱点角色  = 1.30
    暴击      = 1.30（PVP 伤害加成系数）
    浮动      = 1 ± 0.05
```

实测：攻 1000 / 防 500 → 基础 335；属性克制 + 弱点武器命中 → **673**。

### 4.1 副卡（被动）加成 —— 攻略实测

副卡把自己能力值的 **30%** 加到主卡上；**武器种相同**时是 **36%**（30% × 1.2）。

```
主卡 つむぎ 攻击 219
副卡 つむぎ 攻击 231  →  231 × 36% = 84（同武器种）
合计 303
```

贴纸同理：本体 73，同武器种 +20% → 87。

### 4.2 队长技

**队长技会同时作用在主卡和副卡上**，但副卡要和**队长同属性**才吃得到。

攻略给出的经验公式：

```
总攻击 ≈ (主卡 + 贴纸) × 队长技加成
        + Σ(三张副卡) × (同武器种 ? 1.2 : 1.0) × 队长技加成 × 0.3
```

实测结论：**同属性 > 同武器种**，即使攻击力低 100 多也更强。

### 4.3 战斗参数

```csharp
BattleCharacterParameterData {
    Attribute attribute; WeaponType weapon; string characterId;
    int health, attack, defense, speed, dexterity, evasion;
    float criticalProbability;
}
```

- `speed` 决定行动顺序（`speedSortKey`、`attackGauge` / `initialAttackGauge` —— 行动条）
- `dexterity` 影响命中
- `evasion` 影响闪避
- 伤害同时受 `BattleCharacterWeaponCoefficientData`（按武器种的系数）和
  `BattleCharacterTeamCoefficientData`（按队伍 DOG/CAT/RABBIT 的系数）影响
- 还有月相系数：`redMoonOffense` / `blueMoonOffense` / `greenMoonOffense` /
  `fullMoonOffense` / `newMoonOffense` / `ultimaMoonOffense`

### 4.4 战斗流程

```
BattleState:  NONE → START → MAIN → END
```

- `BattleSituationData` 描述整场：`battleType`（STORY/EVENT/ARENA/…）、
  `turnLimit`、`continueLimit`（接关次数）、`canAutoMode` / `forceAutoMode`、
  `actionPoint`、`initialDefensePoint`
- `BattleCurrentWaveData { waveState, currentWave, turnInWave }`
- `BattleUserPlayingData` 统计：伤害最高/累计、指令数、死亡数、接关数、
  `autoAttackCount`、`zkStone`（复活石）、`playerCommandCount`
- 语音场景 `BattleVoiceScene` 揭示了流程节点：
  `START` → `WAVE_CLEAR` → `WIN` / `LOSE`，另有 `DAMAGE` / `CRITICAL_DAMAGE` /
  `ATTACK` / `CRITICAL` / `COME_TURN` / `DYING` / `LONG_WAIT`

---

## 五、异常状态与附着效果

`BattleState` 之外，战斗中的增益/减益统一建模为 **`AttachEffectData`**：

```csharp
AttachEffectData {
    AttachEffectType type;       // 效果种类（见下表）
    int rank;                    // 等级
    int value, value2, value3;   // 数值
    List<int> values;
    SkillEffectValueType valueType;      // FIXED_VALUE / RATED_VALUE
    int valueCap; SkillEffectValueCapType valueCapType;
    int probability;             // 发动概率
    int turn;                    // 持续回合
    int useCount, remainUseCount;
    BattleTargetType targetType; BattleTargetGroup groupType;
    int atkValue, defValue, spdValue, dexValue, evaValue, crtValue, hateValue;
    List<AttachEffectType> targetEffectTypes;   // 与之交互的效果
    int executedCharacterIndex; string executedSkillId; int executedTurn;
    Attribute attribute;
    int remainTurn, attachNumber;
    bool destroyed, destroyedEffect;
    int mergedCount;             // 叠加层数
}
```

**异常状态**（`EnemyAiHateRateStateAbnormalResponseData` 里逐个列了）：
`poison` 毒 / `deadly_poison` 猛毒 / `paralys` 麻痹 / `sleep` 睡眠 / `confusion` 混乱 /
`darkness` 暗闇 / `charm` 魅了 / `gravity` 重力 / `burn` 燃烧

**クリスタル系**（更强版本）：`CRYSTAL_POISON` / `CRYSTAL_CHARM` / `CRYSTAL_CONFUSION` /
`CRYSTAL_DARKNESS` / `CRYSTAL_DEATH` / `CRYSTAL_IMPREGNABLE`

**`AttachEffectType` 是最大的枚举（280+ 项）**，涵盖：
属性攻击强化（`RED_ATK_UP` / `BLUE_ATK_UP` / …）、月相（`*_MOON_WAVE_EFFECT`）、
无敌（`IMPREGNABLE`）、反射（`DAMAGE_REFLECTION`）、护盾（`INVALIDATION_BARRIER`）、
复活（`RESURRECTION`）、自动回复（`AUTO_RECOVERY`）、
条件型强化（`ATK_UP_BY_*` 系列，按 HP / 层数 / 队伍人数 / 自身攻击等）、
技能强化（`ENHANCE_SKILL_BY_*`）。

完整的枚举清单见 `D:\ag2work\battle_dtos.txt`（`tools/extract_battle_dtos.py` 生成，317 个类型 / 58 个枚举）。

---

## 六、Boss / 大讨伐 / 攻城

- `BattleBigBossModeData { BigBossMode mode, modeIndex, statusIndex, maxModeTurn, remainModeTurn, bgm }`
  —— `BigBossMode`: `NORMAL` / `DOWN`（击倒状态）
- `BattleBigBossChildData` —— 部位/子目标，各自有 `targetBigBossPhase` / `statusIndex`
- `BattleSiegeData` / `BattleSiegeModeData` —— 攻城战：
  `SiegeMode`: `COOL` / `HEAT`；`SiegeStatus`: `NEUTRAL` / `SMALL` / `MEDIUM` / `LARGE`
  `BattleSituationSiegeData` 计分：`maxChallengeCount` / `currentBattleScore` / `requiredBattleScore` / `damageCoefficient`

---

## 七、客户端本地战斗状态

战斗中断续行靠这两份本地数据（`MeloDataManager`，写在
`/sdcard/Android/data/jp.co.cyberagent.alternajp/files/`）：

```csharp
BattleFixedData {              // 开战时固定下来的
    bool isInitialized; string stageId, deckId, additionalId, token;
    ulong loginTime, nextLoginTime;
    BattleSituationData situation; BattleBackgroundData background;
    List<BattleWaveData> waves; List<BattleCharacterData> characters;
    List<BattleCharacterSkillData> groupSkills;
}

BattleExecuteData {            // 战斗中不断变化的
    BattleRecorderData recorder; int dataHash; BattleApiCacheData apiCache;
    int turnSeed; BattleState battleState;
    BattleUserPlayingData userPlayingData; BattleCurrentWaveData currentWave;
    List<BattleCharacterData> characters;
    List<BattleUnstableAttachEffectsData> …;
    List<BattleRewardData> foundRewards;
    List<BattleBigBossData> bigBosses; List<BattleBigBossChildData> bigBossChildren;
    List<BattleSiegeData> sieges; List<BattleSiegeChildData> siegeChildren;
    int turnCount; List<AttachEffectData> waveEffects;
}
```

`BattleExecuteData.TOKEN_SECRET` 是个 `static readonly string` —— 战斗上报的签名密钥。

---

## 八、服务端现状与缺口

### 8.1 已具备

- 协议框架（`/api` 批量、`/checkInterruptedData`、`/removeInterruptedData`）
- **无状态 → 已加持久化覆盖层** `user_state.json`
- 卡牌主数据 `card`（1611 行）、`card_parameter`、`card_evolution`、`card_material`、
  `character`（23）、`weapon`（41）、`stage_model_master`（229）、
  `memory_board`（702）、`character_ability`（3125）、`inherence`（200）
- **资源侧完整**：80,993 个 bundle，审计 0 缺失

### 8.2 缺口（战斗跑不起来的原因）

| 表 | 现状 | 影响 |
|---|---|---|
| `skill` | **1 行占位** | 技能无法解析 |
| `skill_effect` | **1 行占位** | 效果无法解析 |
| `skill_ai` | **1 行占位** | AI 出招不可用 |
| `stage` | **1 行占位**，且 `mode.type` 为空串 | 关卡列表空、`Enum Parse Failed` |
| `mission` / `mission_event` | 1 行 | 任务面板空 |
| `item` / `shop_item` / `exchange*` | 1 行 | 商店/交换空 |
| `gacha` / `gacha_series` | 1 行 | 抽卡空 |
| `enemy*` 敌人主数据 | **完全不存在** | 无法生成波次 |
| `area` | 1 行 | 章节空 |

**这九张表在本地任何备份里都没有**（已核实：104 个存档、12.45 GB 钛备份 tar、
13.3 GB 的 6.0.3 RAR —— RAR 里装的就是同一个 tar.gz）。

### 8.3 可用的重建素材

资源树里敌人的**模型和动作是齐的**：

| 资源 | 数量 | 说明 |
|---|---|---|
| `chr_bos*` | 332 | Boss 模型，**70 组**编号（`01_01` … `50_04`），每组含 `body`/`face`/`hair`/`head`/`wpn` |
| 属性变体 | 每部位 5 色 | `black` / `blue` / `green` / `red` / `white` ← 正好对应 5 属性 |
| `mot_bat_bos*` | 1879 | Boss 战斗动作 |
| `ef_bos*` | 635 | Boss 特效 |
| `vo_bat_bos*` | 301 | Boss 战斗语音 |
| `stage_model_master` | 229 | 舞台 3D 布局（已有主数据） |

**70 组 Boss × 5 属性 = 350 个敌人变体**，可以据此生成敌人主数据骨架，
再按关卡难度曲线补数值。

---

## 九、实现优先级建议

1. **补 `stage` 主数据**（至少让 quest 列表非空、`mode.type` 填上合法枚举）——
   顺手消掉 `Enum Parse Failed!` 和 `_SetTraningTime` 的 `OverflowException`
2. **补 `enemy` 主数据**（从 70 组 `chr_bos` 资源反向生成骨架）
3. **补 `skill` / `skill_effect` / `skill_ai`** ——
   卡牌主数据里 `skills` 字段是 ID 引用（`non_04_green_175_01` 这种），
   可以先按 ID 命名规则批量生成占位，再逐张补真数值
4. **实现 `questStart`** —— 组装 `QuestStartResponseDto`（token + waves + deck_cards）
5. **实现 `questEnd`** —— 校验 token、按 `QuestEndWavesDto` 结算奖励、写回 `user_state.json`

---

## 附：分析工具

| 工具 | 用途 |
|---|---|
| `tools/extract_battle_dtos.py` | 从 dump.cs 递归抽取战斗 DTO 图谱 → `D:\ag2work\battle_dtos.txt` |
| `tools/analyze_battle.py` | 打印 master_config 里各战斗表的行数与字段 |
| `tools/audit_assets.py` | 核对资源树完整性 |
| `tools/check_masters.py` / `check_api_calls.py` | 对比客户端请求与服务端供给 |
