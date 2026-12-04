# `vr_handlers.py`

**作用**：VR（水铁炮 / 沙滩排球 / 卡拉OK）

> VR replies that need the recovered story table.

| 项 | 值 |
|---|---|
| 规模 | 1373 行 / 73.8 KB |
| 依赖模块 | `story_scripts` |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（13 个）

`mypageStoryList`, `userVrWater`, `userVrWaterCharacter`, `userVrWaterStages`, `vrdressingGetScriptList`, `vrkaraokeStart`, `vrsleepGet`, `vrsleepStart`, `vrwaterEnd`, `vrwaterGetPopup`, `vrwaterGetRanking`, `vrwaterStart`, `vrwaterStartFlying`

## 模块说明（源码 docstring）

```
VR replies that need the recovered story table.

Two calls were being answered with an empty script, which is what made the VR
screens unusable:

    vrkaraokeStart           -> {"content": ""}
        Parser.Parse("") returns an empty command list, Play() has nothing to
        run, and VRKaraokeSelectDisplay closes about two seconds later.

    vrdressingGetScriptList  -> four entries whose content was ""
        Same effect for the wardrobe talks.

Both now return the retail scripts, recovered from the community offline
build - see story_scripts.py for where they came from and how they were
extracted.

Registered the same way as the other handler modules:

    import vr_handlers
    vr_handlers.install(RESPONSE_HANDLERS, _master_config)
```

## 要点与坑

- 水铁炮 / 沙滩排球 / 卡拉OK 等 VR 内容。
- 调试日志写 `logs/vrwater_debug.log`（可通过删除文件停记）。
