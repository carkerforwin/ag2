# `exploration_handlers.py`

**作用**：晓之圣域（探索 / survival）

> 「晓之圣域」（探索 / survival）—— 完整逻辑实现。

| 项 | 值 |
|---|---|
| 规模 | 1282 行 / 60.1 KB |
| 依赖模块 | `battle_quest` |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（10 个）

`explorationBattleEnd`, `explorationBattleStart`, `explorationGet`, `explorationOccurEvent`, `explorationRetire`, `explorationStart`, `explorationUseItem`, `explorationinformationGetInfo`, `storyCheckExploration`, `userExploration`

## 模块说明（源码 docstring）

```
「晓之圣域」（探索 / survival）—— 完整逻辑实现。

客户端里 survivalAreaDto / survivalStageDto 的类型就是
ExplorationAreaMasterResponseDto / ExplorationMasterResponseDto。

主数据（构造）：exploration_scheduler / exploration_area / exploration(3 层)
    D:\ag2work\_build_exploration_master.py
    D:\ag2work\_upgrade_exploration_master.py   （map_count=3 + 首通奖励）

会话状态放在存档的 `_explorationSession`（客户端不读）：

    {
      "exploration_id": "sv_1_1", "level": 30, "map_count": 3, "floor": 1,
      "teams": {"TEAM1": {x, y, ap, cards[{user_card_id,hp,max_hp,...}]}, ...},
      "floor_cleared": {"1": [event_id, ...], "2": [], "3": []},
      "turn_count": 0, "win_count": 0,
      "floor_rewards": [], "total_rewards": [], "drop_items": [],
      "started_at": <ms>,
    }

## 逻辑

* **AP**：移动扣掉实际距离的 AP；AP 不够就原地不动。
* **事件**：TRAP 扣血 / HEAL 回血 / ITEM 进 drop_items / REWARD 进 floor_rewards；
  ENEMY 不立即结算，等 explorationBattleStart。
* **层**：一层的事件清完后自动进下一层；最后一层清完 = COMPLETE。
* **首通**：第一次到达某一层时给 first_time_rewards。
* **全灭**：三队所有卡 HP 归零 → ANNIHILATION。
* **撤退**：status=RETIRE，已拿到的 total_rewards 按层折成 result_rewards。
* **道具**：bp-3 加 AP，从存档的 itemList 真扣。
* **时间**：userExploration.time 用毫秒时间戳。

## 接口（dump.cs:426360 起）

explorationStart / explorationGet / explorationOccurEvent /
explorationBattleStart / explorationBattleEnd / explorationRetire /
explorationUseItem / explorationinformationGetInfo /
userExploration / storyCheckExploration
```

## 要点与坑

- 「晓之圣域」完整逻辑：地图 5×6、行动点 100、两队 TEAM1/TEAM2。
- `_retire_status_zero.txt` 是实验开关文件，存在时强制 retire status=0。
