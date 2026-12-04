# `battle_voice.py`

**作用**：战斗语音 DTO 构造

> 战斗语音：构造 BattleCardDto.voice。

| 项 | 值 |
|---|---|
| 规模 | 324 行 / 12.5 KB |
| 依赖模块 | 无 |
| 被依赖 | `battle_quest`, `main`, `pvp_handlers` |

## 公开函数（2 个）

`set_master_config`, `build`

## 模块说明（源码 docstring）

```
战斗语音：构造 BattleCardDto.voice。

客户端链路（全部反汇编实测）：

    BattleCardDto.voice            : BattleCardVoiceResponseData[]
        { scene: BattleVoiceScene, voices: BattleCardVoiceVoicesResponseData[] }
            BattleCardVoiceVoicesResponseData { type: BattleVoiceType, voice_id: string }

    CreateCharacterData @0x197650C
        ldr   x26, [x21, #0x50]      ; card.voice
        cbz   x26, <跳过整段>         ; ★ null / 空数组 = 这场战斗没有语音
        ldr   w8,  [x19, #0x10]      ; voice[i].scene
        str   w8,  [x21, #0x10]      ; BattleCharacterVoiceListData.scene
        ldr   w8,  [x28, #0x10]      ; voices[j].type
        str   w8,  [x20, #0x10]      ; BattleCharacterVoiceData.type
        ldr   x8,  [x28, #0x18]      ; voices[j].voice_id
        str   x8,  [x20, #0x18]      ; BattleCharacterVoiceData.assetName

    BattleCharacterVoiceListInfo.GetVoice(scene) @0x2072E18
        Dictionary.TryGetValue(scene) -> BattleCharacterVoiceGroupInfo.DrawVoice() @0x2072B38

    BattleCharacterVoiceGroupInfo.DrawVoice
        按 TYPE_TABLE 的权重加权抽一条：
            .cctor @0x2072D3C
                mov w1, #0 ; mov w2, #1   CRITICAL  1
                mov w1, #1 ; mov w2, #5   SPECIAL   5
                mov w1, #2 ; mov w2, #3   INTIMACY  3
                mov w1, #3 ; mov w2, #2   OTHER     2
        —— type 只决定抽取概率，不决定播不播。

    BattleVoice.PlayVoice @0x17CDFE0
        -> GetVoiceAssetName @0x17CDF50
        -> 0x18235EC = string.Concat(前缀, voice_id)
        -> Octo bundle: vo_bat_sio_04_green_007_start-01

★ 数据源为什么是 Octo bundle 而不是 master 的 `voice` 表：

    实测对比（2026-10-25）：
        master voice 表 BATTLE  702 个卡段 / 3134 条
        Octo vo_bat_* bundle    787 个卡段 / 4197 条
    两边都有 696 个卡段，其中 640 个完全一致；octo 独有 91 个（含
    sio_04_green_007 的 ATTACK —— master 表里没有，所以攻击时没声音）。

    master 的 voice 表是从抓包恢复的，本身不完整；而 bundle 存在就等于
    一定能播。所以以 bundle 为准，master 只在 bundle 索引不可用时兜底。

没有语音的卡返回 None —— 客户端 `cbz` 直接跳过，和以前 `voice: null` 行为一致。
```

## 要点与坑

- `BattleVoiceScene` 的 12 个枚举值由反汇编确认（见文件头注释）。
- 没有语音的卡返回 None，客户端 `cbz` 直接跳过。
