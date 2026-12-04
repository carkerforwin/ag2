# `battle_model.py`

**作用**：战斗数值模型（从 master settings 恢复）

> Battle numbers, recovered from the `settings` master rather than guessed.

| 项 | 值 |
|---|---|
| 规模 | 325 行 / 13.9 KB |
| 依赖模块 | 无 |
| 被依赖 | `battle_quest` |

## 主要类

- `BattleParams`

## 公开函数（2 个）

`attribute_relation`, `params_from_config`

## 模块说明（源码 docstring）

```
Battle numbers, recovered from the `settings` master rather than guessed.

`settings` (320 rows of key / int_value / str_value / bool_value) turns out to be
the game's whole balance table, and it holds the battle constants verbatim:

    battle.parameter.attack_coefficient                 50
    battle.parameter.defense_coefficient                33
    battle.parameter.critical_hit_probability           10
    battle.parameter.near_miss_damage_rate              25
    battle.parameter.damage_range                        5
    battle.parameter.weak_weapon_coefficient            30
    battle.parameter.weak_character_coefficient         30
    battle.parameter.advantage_attribute.damage_fluctuation    50
    battle.parameter.disadvantage_attribute.damage_fluctuation 25
    battle.parameter.sub_card.effect_rate               30
    battle.parameter.sub_card.same_weapon_effect_rate   20

Those two sub_card rows are the interesting ones: they confirm, in official data,
what the Chinese strategy guides describe by hand - a sub card contributes 30% of
its stats, and 36% when it shares the main card's weapon type (30 x 1.2).

WHAT IS AUTHORITATIVE vs. INFERRED
    authoritative - every constant in this file is read from `settings`
    authoritative - the sub-card percentages, crit rate, attribute/weakness
                    multipliers, and the card-power coefficients
    inferred      - the exact way attack_coefficient and defense_coefficient are
                    combined. The names and magnitudes pin it down to
                    `attack*50 - defense*33`, scaled by 1/100, but the original
                    may order the operations slightly differently.
Anything inferred is marked INFERRED at the point of use, so a later correction
is a one-line change rather than a rewrite.
```

## 要点与坑

- 战斗数值从 `master_config.json` 的 settings 表恢复，不是猜的。
- `BattleParams` 提供 `attack_coefficient()` 等；`attribute_relation()` 算属性克制。
