# `pvp_handlers.py`

**作用**：实时 PVP（对手池 / 对战 / 排行）

> 实时 PVP —— 真人对手池 + 对战链路（阶段 1）。

| 项 | 值 |
|---|---|
| 规模 | 2679 行 / 128.8 KB |
| 依赖模块 | `battle_quest`, `battle_voice`, `gap_handlers`, `profiles`, `user_index` |
| 被依赖 | `gap_handlers`, `main` |

## 公开函数（5 个）

`pvp_get_gp_histories`, `pvp_get_season_histories`, `build_season_ranking`, `build_gp_ranking`, `install`

## 注册的 API（14 个）

`arenaEnd`, `arenaGetRivals`, `arenaStart`, `pvpEnd`, `pvpEndGp`, `pvpEndSimulation`, `pvpGetGpHistories`, `pvpGetRivals`, `pvpGetSeasonHistories`, `pvpGetSimulationRivals`, `pvpStart`, `pvpStartGp`, `pvpStartSimulation`, `userBase`

## 模块说明（源码 docstring）

```
实时 PVP —— 真人对手池 + 对战链路（阶段 1）。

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
```

## 要点与坑

- **对手池**：启动时预热（27~28 个可匹配玩家，约 6 秒）。
- `_extract_deck` 会过滤不可参赛卡。
- 依赖 `battle_quest` / `battle_voice` / `gap_handlers` / `profiles` / `user_index`。
