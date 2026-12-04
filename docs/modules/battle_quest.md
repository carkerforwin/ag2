# `battle_quest.py`

**作用**：关卡与战斗数据装配（questStart / questEnd）

> Assemble the battle payloads the client expects from questStart / questEnd.

| 项 | 值 |
|---|---|
| 规模 | 2018 行 / 95.8 KB |
| 依赖模块 | `battle_model`, `battle_voice` |
| 被依赖 | `exploration_handlers`, `gap_handlers`, `main`, `menu_handlers`, `pvp_handlers`, `tower_handlers` |

## 公开函数（17 个）

`load_boss_table`, `load_card_params`, `load_stage_models`, `card_max_level`, `player_parameters`, `memory_board_dto`, `asset_names`, `load_dresses`, `pick_deck`, `deck_cards_from_user_deck`, `load_mob_table`, `build_enemy`, `default_ai`, `enemy_ai_dto`, `pick_exploration_stage`, `build_quest_start`, `build_quest_end`

## 模块说明（源码 docstring）

```
Assemble the battle payloads the client expects from questStart / questEnd.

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
```

## 要点与坑

- **questStart**：装配队伍卡（`deck_cards_from_user_deck`）、敌人（`build_enemy`）、支援者（`_build_supporter_dto`）。
- **敌人数量**：`count = 1 if (_boss_stage and _is_last_wave) else 3` —— 教程关不许放 boss（用户明确要求）。
- `_card_parts` 对 1★ 卡补 HAIR/FACE 部件（修 4 号位模型错位）。
- `OVERRIDE_DIR = HERE/stage_override`：关卡覆盖文件，存在时优先读。
