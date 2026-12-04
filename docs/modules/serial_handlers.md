# `serial_handlers.py`

**作用**：序列码

> 序列码：接受任意码，发免费水晶。

| 项 | 值 |
|---|---|
| 规模 | 92 行 / 4.0 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（4 个）

`serialList`, `serialRegister`, `userQuartz`, `userSerialUsed`

## 模块说明（源码 docstring）

```
序列码：接受任意码，发免费水晶。

用户 2026-10-03 的决定：**接受任意码**（原来的实现是一律返回 success=false）。

为什么需要两个接口，而不是改一个
--------------------------------
客户端的序列码界面（`SerialCodeDisplay : HomeDisplayBase`）是**先拉列表**的：

    private SerialCodeCampaignListContainer _container;   // 0x58
    private UIWidget _noCampaign;                         // 0x60
    private IEnumerator CampaignListRequest()
    private bool _ValidationAndUpdateInfo(SerialListResponseDto dto)

`serialList` 返回空时走 `_noCampaign` 分支显示「没有活动」，**输入框根本不出现** ——
这就是为什么真实设备的流量里从来没有 `serialRegister`。所以要让「接受任意码」
有意义，`serialList` 必须至少有一条。

奖励不在响应里
--------------
    SerialRegisterResponseDto { bool success; }      <- dump.cs:450785，就一个字段

所以拿到 `success: true` 只是让客户端显示成功窗口，**奖励必须由服务端自己写进
存档**，客户端事后重拉 `userQuartz` 才看得到。这里两头都做。

发多少 / 能不能重复
------------------
水晶分 `paid`（付费）和 `earned`（免费）两个池子，序列码发的算 earned。
同一个码**只发一次**（记在 state 的 `userSerialUsed` 里），否则输入框可以无限刷。
不同码各发一次。想改数量就改 REWARD_EARNED。

    import serial_handlers
    serial_handlers.install(RESPONSE_HANDLERS)
```

## 要点与坑

- 序列码：接受任意码，发免费水晶。
