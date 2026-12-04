# `fitness_handlers.py`

**作用**：健身（フィットネス）

> フィットネス（健身）的三个动作接口。

| 项 | 值 |
|---|---|
| 规模 | 112 行 / 4.2 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（3 个）

`fitnessEnd`, `fitnessGet`, `fitnessStart`

## 模块说明（源码 docstring）

```
フィットネス（健身）的三个动作接口。

用户 2026-10-04：「夏活的最后一个链接没有任务列表」。
夏活第三个入口 = フィットネス（`summer_vacation_contents` 里 type=2、sequence=3）。

这三个调用原本都落裸 `{}`（`fitnessGet` 在 master_config 里是个 0 行空桩）：

    fitnessGet    -> FitnessGetResponseDto
                     {int score; int daily_score;
                      string fitness_class_id; string next_fitness_class_id;}
    fitnessStart  -> FitnessStartResponseDto { bool success; }
    fitnessEnd    -> FitnessEndResponseDto (dump.cs:443701)
                     {string fitness_id; int times; int score; int daily_score;
                      string fitness_class_id; string next_fitness_class_id;
                      FitnessEndNewHonorsResponseData[] new_honors;}

fitnessGet 的**真实响应**来自离线包缓存（社区众测版玩家跑出来的）：

    D:\ag2work\offline_saves\317e2caa89d8398c97628f8b29ebd8dc.bin  (108 B)
        {"score":0,"daily_score":0,
         "fitness_class_id":"fitness_class_00",
         "next_fitness_class_id":"fitness_class_01"}

四个字段与 dump.cs:443733 完全对齐，所以默认进度直接用这一份。

★ 进度存在 state 的 `userFitness` 键下 —— 服务端 `owns_state()` 只放行
  `user*` 前缀的键进 per-device overlay，用 "fitness" 会写不进存档。
★ FitnessEndResponseDto **没有**实现 ISerializationCallbackReceiver
  （dump.cs:443701 只有 [Serializable]），所以 new_honors 给空数组安全，
  不会像 RewardDto 那样被 OnAfterDeserialize 翻成 null。

    import fitness_handlers
    fitness_handlers.install(RESPONSE_HANDLERS, _master_config)
```

## 要点与坑

- 健身三个动作：fitnessGet / fitnessStart / fitnessEnd。
