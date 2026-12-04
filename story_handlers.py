"""Story playback: hand the client the script body it asked for.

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

Registered the same way as the other handler modules:

    import story_handlers
    story_handlers.install(RESPONSE_HANDLERS, _master_config)
"""

STORY_START_CALLS = [
    "storyStartAsmr",
    "storyStartBirthday",
    "storyStartCaptainBirthday",
    "storyStartCard",
    "storyStartCharacter",
    "storyStartChoice",
    "storyStartColosseum",
    "storyStartDirectStory",
    "storyStartEcStory",
    "storyStartEvent",
    "storyStartFestival",
    "storyStartForce",
    "storyStartMain",
    "storyStartPickup",
    "storyStartSeasonalStory",
    "storyStartSpMotion",
    "storyStartTower",
]


# (master table, its id field) -> the row's story_data_id is the script key.
# Every table in the config whose rows carry story_data_id is listed here; the
# hit rate against the recovered script table is 100% for all four.
STORY_ID_TABLES = (
    ("character_story", "character_story_id"),
    ("card_story", "card_story_id"),
    ("ec_story", "ec_story_id"),
    ("vr_karaoke", "vr_karaoke_id"),
)


def install(handlers, master_config=None):
    """master_config is optional so an existing 1-arg install() keeps working;
    without it the master-table hop is simply unavailable."""
    import story_scripts

    _index = {}
    _built = [False]

    def _build():
        """story id -> script key, built once from the master tables.

        The flag rather than a truthiness check on _index: a table set that
        resolves to nothing would otherwise be re-scanned on every request.
        """
        if _built[0] or master_config is None:
            return
        _built[0] = True
        try:
            cfg = master_config()
        except Exception:
            return
        for table, id_field in STORY_ID_TABLES:
            for row in (cfg.get(table) or {}).get("data") or []:
                if isinstance(row, dict):
                    sid = row.get(id_field)
                    key = row.get("story_data_id")
                    if sid and key:
                        _index[sid] = key

    # ---------------------------------------------------------- stage -> story
    # ★ 2026-10-29：主线剧情关的 storyStartMain 发的是 **stage_id**
    #   （StoryStartMainRequest(string stage_id, int seq)，dump.cs:485479），
    #   而剧本表按 story_data_id 存（main_01_01）。中间的桥是
    #   stage.<id>.mode.story_data_id —— main1_01_story -> main_01_01。
    #   没有这一步，点开剧情关 content 是空串，脚本界面开了就自己关。
    _stage_story = {}
    _stage_built = [False]

    def _stage_story_index():
        if _stage_built[0] or master_config is None:
            return
        _stage_built[0] = True
        try:
            cfg = master_config()
        except Exception:
            return
        for row in (cfg.get("stage") or {}).get("data") or []:
            if not isinstance(row, dict):
                continue
            sid = row.get("stage_id")
            mode = row.get("mode")
            key = mode.get("story_data_id") if isinstance(mode, dict) else None
            if sid and key:
                _stage_story[sid] = key

    def story_start(state, data):
        table = story_scripts.stories()
        if not isinstance(data, dict):
            return {"content": ""}
        _build()
        _stage_story_index()
        for value in data.values():
            if not isinstance(value, str) or not value:
                continue
            # 1) the value is already a script key (storyStartMain sends
            #    story_id verbatim, which is why that one always worked)
            if value in table:
                return {"content": table[value]}
            # 2) it is a story id -- resolve it through the master table
            key = _index.get(value)
            if key and key in table:
                return {"content": table[key]}
            # 2b) it is a stage id -- resolve through stage.mode.story_data_id
            skey = _stage_story.get(value)
            if skey and skey in table:
                return {"content": table[skey]}
            # 3) the client sometimes prefixes an id the table stores bare.
            #    refle_situation.direct_story_id is `eve_2006_refle_002` while
            #    the script table keys it `2006_refle_002`; other families
            #    (eve_1811_01_01) keep the prefix, so the mapping is not
            #    uniform and this is a fallback, not a rewrite.  Verified safe:
            #    across all 3090 keys, no `X` collides with `<prefix>_X`.
            for pfx in ("eve_", "ec_", "bd_", "asm_", "gacha_", "myr_",
                        "vrs_", "vrd_", "card_", "chr_"):
                if value.startswith(pfx) and value[len(pfx):] in table:
                    return {"content": table[value[len(pfx):]]}
        return {"content": ""}

    # ------------------------------------------------------------- questStory
    # 关卡选择「剧情」标签 → 点条目 → questStory（不是 storyStart*）。
    #
    #   QuestStoryResponseDto {                       // dump.cs:449966
    #       string content;                           // 0x10
    #       RewardDto first_time_rewards;             // 0x18
    #       QuestStoryNewDressesResponseData[] new_dresses;      // 0x20
    #       QuestStoryNewCharactersResponseData[] new_characters; // 0x28
    #   }
    #
    # 之前没有 handler → 落到 empty_responses 的 `{}` → 客户端 client.validation_error
    # → 直接回标题（2026-10-20 14:56:50 实测，点 2-1 复现）。
    #
    # 请求里给的是 stage_id（main2_01_story），剧本 key 在 stage.mode.story_data_id。
    # `_stage_story` / `_stage_story_index()` 已提到上面与 storyStart* 共用。

    def quest_story(state, data):
        import time as _time
        table = story_scripts.stories()
        _build()
        _stage_story_index()
        content = ""
        stage_id = ""
        if isinstance(data, dict):
            # QuestStoryRequest 的字段就是 stage_id / exploration_id
            # （dump.cs:481701），直接取。
            stage_id = str(data.get("stage_id") or "")
            for value in data.values():
                if not isinstance(value, str) or not value:
                    continue
                if not stage_id and value in _stage_story:
                    stage_id = value
                key = _stage_story.get(value) or value
                if key in table:
                    content = table[key]
                    break
                mapped = _index.get(key)
                if mapped and mapped in table:
                    content = table[mapped]
                    break

        # ★★★ 2026-11-07 用户报「活动任务的活动剧情在播放完后不会解锁下一关」。
        #
        #   根因：剧情关走的是 `questStory`，这个 handler 只回 content，
        #   **从来没有把通关写进 userStage**。而下一关的
        #   stage.conditions.stage_cleared 查的就是 userStage.stages ——
        #   没有记录 → 条件不满足 → 关卡永远锁着。
        #
        #   这和 2026-11-04 修的「boss 战通关了打不了」是同一类问题：
        #   那次只在 questEnd（战斗）补了写入（main.py:_h_quest_end），
        #   **剧情这条路漏了**。整个活动关卡列表是按 stage_cleared 串起来的
        #   （eve_1611_01: story_001 → story_002 → btl_001 → …），
        #   所以只要第一步剧情没写，后面 32 关全部锁死。
        #
        #   记录结构照抄 _h_quest_end 里那条（字段名取自存档里的真记录），
        #   不要自创。content 为空时不写 —— 那是剧本没找到，不是玩家看过。
        first = False
        if stage_id and content:
            us = state.get("userStage")
            if not isinstance(us, dict):
                us = {"stages": []}
                state["userStage"] = us
            arr = us.get("stages")
            if not isinstance(arr, list):
                arr = []
                us["stages"] = arr
            now_ms = int(_time.time() * 1000)
            row = None
            for x in arr:
                if isinstance(x, dict) and x.get("stage_id") == stage_id:
                    row = x
                    break
            if row is None:
                row = {
                    "stage_id": stage_id,
                    "time": {"create": now_ms, "update": now_ms,
                             "complete": now_ms, "latest_start": now_ms},
                    "score": 0, "turn": 0, "max_boss_damage": 0,
                    "remain_hp_percentage": 100, "defense_point": 0,
                    "total_damage": 0, "grade": 0, "count": 0,
                    "siege": {"current_battle_point": 0,
                              "current_challenge_count": 0},
                }
                arr.append(row)
                first = True
            _t = row.get("time")
            if not isinstance(_t, dict):
                _t = {"create": now_ms}
                row["time"] = _t
            _t["update"] = now_ms
            _t["complete"] = now_ms
            row["count"] = int(row.get("count") or 0) + 1
            print("[story] questStory %s 剧情看完 -> userStage 写入（%s）"
                  % (stage_id, "首次" if first else "重复"), flush=True)

        return {
            "content": content,
            "first_time_rewards": None,
            "new_dresses": None,
            "new_characters": None,
        }

    handlers["questStory"] = quest_story

    for name in STORY_START_CALLS:
        handlers[name] = story_start
