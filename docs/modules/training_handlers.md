# `training_handlers.py`

**作用**：训练（トレーニング）

> 训练（トレーニング）的列表接口 —— 补上 `trainingList`。

| 项 | 值 |
|---|---|
| 规模 | 303 行 / 14.5 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（4 个）

`trainingList`, `trainingMultiEnd`, `trainingMultiStart`, `userTraining`

## 模块说明（源码 docstring）

```
训练（トレーニング）的列表接口 —— 补上 `trainingList`。

为什么需要
----------
客户端冷启动会 `masterGet` 一大堆表，但 `trainingList` **不是 masterGet**，
它是一个普通 API 调用（`{"trainingList":{"method":"trainingList","data":{}}}`），
实测被调 106 次。而主表那边 `trainingList` 是 **0 行**，dispatch 顺序
（RESPONSE_HANDLERS -> state -> cfg -> empty_responses）落到了 cfg，
于是客户端收到的是 `{"data": []}`。

问题是 `TrainingListResponseDto`（dump.cs:457959）的字段**不叫 data**：

    public TrainingListTrainingsResponseData[] trainings;   // 0x10
    public TrainingListCheersResponseData[]    cheers;      // 0x18
    public TrainingListFramesResponseData[]    frames;      // 0x20

`{"data": []}` 里三个字段一个都没有 → 全 null。同族的 `trainingStart` /
`trainingEnd` / `trainingCancel` / `trainingShortcut` 都已经在 `menu_handlers`
里实现了，只有 `List` 漏了 —— 和 `refleEnd` 是同一类「家族不完整」。

数据从哪来（哪些是真实的、哪些是构造的）
----------------------------------------
**真实的：**
  · 三个难度名 —— localization 原词条：
        training.menu.title.normal  通常トレーニング
        training.menu.title.hard    上級トレーニング
        training.menu.title.expert  超級トレーニング
  · `category` 取值 —— `TrainingCategory { STRETCH=0, HULAHOOP=1, ROPE=2, KENDO=3, YOGA=4 }`
  · `type` 取值 —— `TrainingType { NORMAL=0, HARD=1, EXPERT=2 }`
  · 动作资源 `mot_myr_cmn_training-01..06,09,11_lp` 在 Octo 树里全部存在

**构造的（原表随官方下线，离线包 102 个缓存里没有 trainingList）：**
  · `training_id` —— 客户端不校验格式（它只是拿去做字典键），所以取可读的名字
  · `need_time` / `point` —— 时长（秒）与亲密度点，按「难度越高越久越多」给
  · `consumptions` —— 给 9 个空数组。注意 `ConsumptionDto` 实现了
    ISerializationCallbackReceiver，空数组会被改写成 null；客户端对消费为空的
    情况有处理（`trainingConfirm` 是可选弹窗），所以安全。

    import training_handlers
    training_handlers.install(RESPONSE_HANDLERS, _master_config)
```

## 要点与坑

- 训练列表 / 多角色训练开始结束。
