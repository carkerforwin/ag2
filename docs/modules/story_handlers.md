# `story_handlers.py`

**作用**：剧情播放

> Story playback: hand the client the script body it asked for.

| 项 | 值 |
|---|---|
| 规模 | 275 行 / 11.4 KB |
| 依赖模块 | `story_scripts` |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（2 个）

`questStory`, `userStage`

## 模块说明（源码 docstring）

```
Story playback: hand the client the script body it asked for.

Every `storyStart*` call returns a DTO whose payload is a script string:

    StoryStartMainResponseDto      { string content; }
    StoryStartCardResponseDto      { string content; }
    StoryStartCharacterResponseDto { string content; RewardDto first_time_rewards; }
    ... (same shape, rewards optional)

The script text lives in the story table recovered from the community offline
build -- see story_scripts.py.

WHY THIS MATCHES ON THE VALUE, NOT THE KEY
    Each call names its script with a different field:

        storyStartCard       card_story_id
        storyStartCharacter  character_story_id
        storyStartChoice     choice_story_id
        ...                  (main / event / festival / tower / ... vary too)

    rather than enumerate them all and get one wrong, this looks for any
    string value that exists as a key in the story table.  The ids are
    distinctive (`main2_02_07`, `chr_nao_00_01`, `myr_sak_vr-sng_01`), so a
    false positive is not a realistic concern, and an unmatched call still
    answers the right shape.

WHY THERE IS ALSO A MASTER-TABLE HOP
    Matching on the value alone is not enough, because for two of the calls the
    value the client sends is NOT a key in the story table:

        storyStartCard       sends card_story_id       myu_04_green_388_01
        storyStartCharacter  sends character_story_id  chr_say_01_13

    while the table is keyed by `story_data_id` (card_myu_04_388, chr_say_13).
    Only the master tables know those are the same story, and every row of
    character_story (249) and card_story (647) carries both ids -- verified
    100% resolvable against offline_stories.json.  storyStartMain never needed
    this hop because it sends `story_id`, which IS the table key.

    Without the hop the card and character stories answered {"content": ""},
    which is the "script screen opens and closes itself" symptom.

Registered the same way as the other
```

## 要点与坑

- 剧情播放：把客户端请求的脚本正文给它；依赖 story_scripts。
