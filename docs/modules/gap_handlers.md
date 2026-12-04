# `gap_handlers.py`

**作用**：兜底补漏接口（arena / ability / colosseum 等）

> Answers for calls that were falling through to the bare `{}` fallback.

| 项 | 值 |
|---|---|
| 规模 | 1741 行 / 90.6 KB |
| 依赖模块 | `battle_quest`, `main`, `pvp_handlers` |
| 被依赖 | `main`, `pvp_handlers` |

## 公开函数（1 个）

`install`

## 注册的 API（21 个）

`abilityMove`, `abilitySell`, `abilitySellWithStorage`, `apicachekeyGet`, `arenaCheckRival`, `arenaGetInfo`, `colosseumEnd`, `colosseumGet`, `colosseumGetNotificationTerm`, `colosseumGetRanking`, `colosseumGetRewards`, `colosseumStart`, `exchangeGetCurrentItemList`, `pvpGetGp`, `pvpGetGpGroupRanking`, `pvpGetGpRanking`, `pvpGetSeason`, `pvpGetSeasonRanking`, `pvpList`, `userAbility`, `userAbilityStorage`

## 模块说明（源码 docstring）

```
Answers for calls that were falling through to the bare `{}` fallback.

`tools/handler_gap_audit.py` found 436 unanswered calls; 206 of them get a bare
`{}`, which is the one reply the client cannot survive -- the DTO's array
fields deserialize as null, its validator rejects the response, and the player
gets a 通信エラー dialog.  These are the four the real client has actually
called (per logs/requests.jsonl), so they are the ones worth fixing first.

Every shape is taken from dump.cs.  Two of the choices look wrong at a glance
and are deliberate:

  * `term` is three ulong timestamps and all three are 0.  Inside SetupGp()
    each one is tested with `cbz` before being formatted:

        0x1CA9D84  bl   #0x18746AC     ; get_termStart()
        0x1CA9D8C  cbz  x0, #0x1CA9E10 ; == 0 -> skip the whole date path
        0x1CA9DF8  bl   #0x220B3A8     ; DateTime ConvertUnixToJST(ulong unix)

    so 0 means "no date to show" and skips ConvertUnixToJST outright.  A
    made-up timestamp would be the *riskier* answer: it takes the formatting
    path, and a bad time value is exactly what once broke the home screen with
    `TimeSpan overflowed` (MypageDisplayTraningIcon._SetTraningTime).

  * `yell_rewards` / `defense_rewards` are RewardDto and are left null.  There
    is no "safely empty" reward to give -- every container inside RewardDto is
    an ISerializationCallbackReceiver, so an empty array becomes null anyway,
    and a fabricated structure would be read as real loot.  battle_quest.py
    answers QuestEndResponseDto the same way for first_time_rewards and
    intimacy_rewards, and that path is verified working in-game.

`is_maintenance` is true because it is true: the official service ended
2021-10-31, so no Grand Prix has run since.

Registered like the other handler modules:

    import gap_handlers
    gap_handlers.install(RESPONSE_HANDLERS, _master_config)
```

## 要点与坑

- 兜底补漏：250 个键，覆盖 arena / ability / colosseum / 各种原来落到 `{}` 的调用。
- `_colo_override.json` 是实验开关（存在时覆盖竞技场逻辑）。
