# `ec_handlers.py`

**作用**：试炼（EC / 天月试炼）

> 试炼（EC / エクストラコンテンツ / 天月试炼）的关卡列表接口。

| 项 | 值 |
|---|---|
| 规模 | 284 行 / 10.3 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（2 个）

`ecProgress`, `ecTop`

## 模块说明（源码 docstring）

```
试炼（EC / エクストラコンテンツ / 天月试炼）的关卡列表接口。

**「天月试炼关卡没有」的根因**：`ecTop` / `ecProgress` 这两个响应压根没有
handler，一直吃 `empty_responses.json` 里的空桩：

    "ecProgress": {"ecs": []},
    "ecTop": {"default_ec_id": "", "details": []},

客户端拿到两个空列表 → 试炼界面一个关卡都不列。

DTO（dump.cs:440262 起）：

    EcTopResponseDto
        string default_ec_id
        EcTopDetailsResponseData[] details
            string ec_id; bool unlock;
            { string card_id; } evolution
            { string ec_stage_id; bool cleared; }[] stages
            bool cleared

    EcProgressResponseDto
        EcProgressEcsResponseData[] ecs
            string ec_id; bool unlock;
            { string ec_stage_id; bool cleared; bool unlock; int progress;
              { string ec_mission_id; bool cleared; bool unlock; int progress; }[] missions;
            }[] stages
            bool cleared

数据源（现成的，一张都不用补）：

    ec                19 行   每个角色一个试炼（有村诗音的试炼 / 吉良小百合的试炼 …）
    ec_stage         114 行   19 角色 × 6 层
    ec_mission       779 行   每个 stage 2~9 条任务
    ec_reincarnation 114 行   转生用的卡

★★★ 2026-11-05：原来这里把 `cleared` / `progress` 全部写死 False / 0，
   导致「打完关卡试炼界面仍显示未通关、任务进度永远 0」。现在全部从存档算：

       cleared(stage)  <- 该层 area 里**所有**关卡都在 userStage 里
       progress(stage) <- 该层已通关的关卡数
       mission         <- 按 ec_mission.detail.category 分 7 类，见 _mission_state
       cleared(ec)     <- 该角色 6 层全部通关

`unlock` 仍然一律 True（宁可全开也别锁，和 refle 那边同一个教训）。

    import ec_handlers
    ec_handlers.install(RESPONSE_HANDLERS, _master_config)
```

## 要点与坑

- 试炼（EC）关卡列表 / 进度 / 详情。
