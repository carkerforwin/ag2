# `story_scripts.py`

**作用**：VR / 剧情脚本数据

> Serve the VR scripts recovered from the community offline build.

| 项 | 值 |
|---|---|
| 规模 | 212 行 / 9.6 KB |
| 依赖模块 | 无 |
| 被依赖 | `menu_handlers`, `story_handlers`, `vr_handlers` |

## 公开函数（4 个）

`stories`, `karaoke_content`, `dressing_scripts`, `mypage_vr_stories`

## 模块说明（源码 docstring）

```
Serve the VR scripts recovered from the community offline build.

WHERE THESE CAME FROM
    The offline release ("妃十三学园6.0.3安卓离线数据") was assembled by MITM-ing
    the game's API and baking the captured responses into local data.  One of
    those cached payloads is the game's whole story table:

        D:\ag2work\offline_saves\b682170e0a32222cebf8a1fad2664d77.bin
            {"hash": "...", "saved": true, "data": [
                {"story_data_id": "myr_sak_vr-sng_01", "content": "[vr]\n..."},
                ... 3090 rows ...]}

    tools/decrypt_offline_saves.py produced it (AES-128-CBC, the local-save
    scheme) and tools/extract_story_data.py split it into offline_stories.json.

    That text used to be delivered by the retail server; it is not in the APK,
    not in the Octo tree and not in any master table, which is why the karaoke
    screen used to close after two seconds with an empty `content`.

WHAT THIS MODULE ANSWERS
    vrkaraokeStart          -> the song's script, looked up through the
                               vr_karaoke master row's `story_data_id`
    vrdressingGetScriptList -> four entries per character, one per
                               VrDressingMotionType, from `vrd_<char>_00_NN`

    Both used to be answered from empty_responses.json with `content: ""`.

THE SCRIPT LANGUAGE (for reference; Parser.Symbols @ 0x2169684)
    @command k=v ...        single line          [command k=v ...]  one line
    // and /* */ comments   "..." quoted values  {expr} runtime expression
    `[vr]` at the top switches the engine into VR mode, after which the Story
    command set applies (actor / camera / stage / message / timeline / ...),
    not just the five in MypageVRSetting.
```

## 要点与坑

- 数据来自社区离线包（`offline_saves/*.bin`，AES-128-CBC 解密）。
- `stories()` / `karaoke_content()` / `dressing_scripts()` / `mypage_vr_stories()`。
