# `tower_handlers.py`

**作用**：虚拟塔（tower）

> 「虚拟塔」（tower）的 5 个接口 —— 官方蓝塔（vtc2 / eve_vtc_2006_01）。

| 项 | 值 |
|---|---|
| 规模 | 312 行 / 13.0 KB |
| 依赖模块 | `battle_quest` |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（6 个）

`towerGetByTowerId`, `towerGetHistory`, `towerGetLeagueRanking`, `towerGetLeagueResetStatus`, `towerGetRanking`, `userTower`

## 模块说明（源码 docstring）

```
「虚拟塔」（tower）的 5 个接口 —— 官方蓝塔（vtc2 / eve_vtc_2006_01）。

2026-11-19 用户拍板：虚拟塔入口切到**官方蓝塔**（area vtc_all_05，
11 层：FLOOR 01..10 + EX FLOOR，stage vtc2_btl_001..011）。
官方抓包 D:\downlaod\バトル、VR着替えの通信データ 已确认：
    蓝塔 3~5 波、场景 vtc_1608、敌人/技能/AI 与 stage_override/vtc2_btl_*.json 一致。

主数据（master_config 里现成，不用改文件）：
    tower                 eve_vtc_2006_01  (rank_reward 26 档 / display_tab 5 档 /
                          how_to_play 5 张图；term 已过期 → _slim_master 下发时改活)
    tower_league_ranking  eve_vtc_2006_01  (11 个联赛，升降级条件齐全)
    tower_league          vt_league_ten01 / s01 / a01 … (名称+图标)
    area                  vtc_all_05  (type=3 TOWER, stages = vtc2_btl_001..011)
    stage                 vtc2_btl_*  (is_tower_stage=true)
    quest_chapter         vtc_all_05

战斗沿用 questStart/questEnd：vtc2_btl_* 会在 battle_quest._load_override
命中官方模板（waves / enemy_skills / stage_model / default_ai 全官方）。
分数由 main._h_quest_end 写入 userStage（每层最佳分），这里汇总。

接口（dump.cs:457555 起）：
    towerGetByTowerId         塔详情（总分 / 排名 / 联赛 / 领取状态）
    towerGetRanking           总榜
    towerGetLeagueRanking     联赛榜
    towerGetLeagueResetStatus 联赛重置分数表
    towerGetHistory           历史（display_type 0/1/3）
```

## 要点与坑

- 虚拟塔 5 个接口，官方蓝塔 `vtc2 / eve_vtc_2006_01`。
