# `gacha_handlers.py`

**作用**：扭蛋抽卡

> Make the gacha actually draw cards, so the draw animation can run.

| 项 | 值 |
|---|---|
| 规模 | 354 行 / 14.2 KB |
| 依赖模块 | `shop_handlers` |
| 被依赖 | `main` |

## 公开函数（4 个）

`bind_config`, `gacha_draw`, `gacha_appearance_rate`, `install`

## 注册的 API（2 个）

`gachaAppearanceRate`, `gachaDraw`

## 模块说明（源码 docstring）

```
Make the gacha actually draw cards, so the draw animation can run.

The animation was failing like this (app_log_2026-10-02.log):

    Display: GachaDisplay -> GachaAnimationDisplay
    NullReferenceException
    Home.GachaAnimation.GachaAnimationDisplay._SetupAnimationSelectParam ()
    Home.GachaAnimation.GachaAnimationDisplay+<OnHomeEnableStartCoroutine>d__27.MoveNext ()

with a follow-on storm of `_OnSwipe` / `_OnTouchScreen` NREs (both read fields
that the aborted setup left unset) and the screen frozen on the opening frame
of the 4-star star field. Four screenshots 3s/7s/13s/23s apart were byte
identical (951,282 B), i.e. the animation never advanced.

The cause was upstream, not in the animation. `gachaDraw` was being answered by
the generic skeleton reply:

    "gachaDraw": { "gacha_id": "",
      "result": { "cards": [], "others": [] }, ... }

_SetupAnimationSelectParam (0x1EA68A8) walks the drawn cards:

    0x1EA68E0  ldr  x20, [x19, #0x98]   ; _cardInfos
    0x1EA68E4  str  xzr, [x19, #0xC0]   ; _selectParam = null
    0x1EA68E8  cbz  x20, #0x1EA6984     ; == null -> ThrowNullReferenceException
    0x1EA68EC  ldrsw x21, [x19, #0xA0]  ; _maxRarityCardIndex
    0x1EA6918  bl   get_rarity()
    0x1EA696C  bl   _GetRandomParam(...)

and 0x1EA6984 is the null trap. With `cards` empty there is nothing to index,
so `_cardInfos`/`_maxRarityCardIndex` never get set and the very first null
check throws.

Nothing on the client side can fix that -- the draw result is server data. The
animation assets themselves are all present in the tree (1024 gacha bundles,
including ef_out_gacha_space_00..03, impact, kira, light, rot, whiteout, and
gacha_cut_in_chr_* for all 21 characters), so this is purely a data problem.

Shapes from dump.cs:

    GachaDrawResponseDto (444362)
        string gacha_id
        GachaDrawResultResponseData result          { cards[], others[] }
        GachaDrawNewDressesResponseData[] new_dresses
        GachaDrawNewCharactersResponseData[] new_ch
```

## 要点与坑

- `gachaDraw` 真正抽卡（客户端动画能跑），概率从 master 读。
