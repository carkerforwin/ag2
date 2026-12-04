"""Server support for every button on the home screen's "≡ MENU".

WHAT THE MENU IS
    HomeMenuController.CreateMenu() builds HomeMenuWindow, whose content
    (HomeMenuContent -> HomeMenuRealCell) carries 22 buttons.  Tapping one calls
    HomeMenuRealCell.OnTapTask(MenuType) -> HomeMenuWindow.OnTapCallback(MenuType)
    (RVA 0x19C58FC), a jump table that either switches
    HomeSceneManager.DisplayState or opens a window directly:

        idx MenuType            target                                DisplayState
        --- ------------------- ------------------------------------- ------------
          0 HOME               MypageDisplay                         1  MY_PAGE
          1 QUEST              QuestTopDisplay                      63 QUEST_TOP
          2 CARD               CardTopDisplay                        4 CARD_TOP
          3 ANNOUNCE           InformationWindow (WebView)           -
          4 GIFT               GiftBoxDisplay / GiftBoxWindow       27 GIFT_BOX
          5 FRIEND             FriendTopDisplay                     14 FRIEND_TOP
          6 STORY              PlaybackDisplay                      32 PLAYBACK
          7 FAVORITE           FavoriteDisplay                      53 HOME_SETTING
          8 PROFILE            profile display                      16 MY_PROFILE
          9 SHOP               ShopDisplay                          15 SHOP
         10 ITEM               ItemCatalogDisplay                   28 ITEM_CATALOG
         11 EXCHANGE           ExchangeTopDisplay                   73 EXCHANGE_TOP
         12 HELP               HelpWindow (static)                   -
         13 OPTION             OptionDisplay                        25 OPTION
         14 CONTACT            ContractWindow (WebView)              -
         15 TRAINING           TrainingTopDisplay                   44 TRAINING_TOP
         16 ALARM              AlarmDisplay                         85 ALARM_SETTING
         17 MISSION            MissionDisplay                       58 MISSION
         18 DATA_TAKEOVER      MigrationDisplay                     59 MIGRATION
         19 INVITE_FRIEND      InvitationDisplay                    21 INVITATION
         20 SERIAL_CODE        (falls through to Close() - no-op)    -
         21 TITLE_BACK         ReturnToTitleScene()                  -
         22 MEDIA              MediaListWindow                       -
         23 ACHIEVEMENT        Achievement.CheckAchievement()        -
         24 PERMANENT_BOX_GACHA BoxGachaDisplay                    102 (box gacha)
         25 DRESSING           CharacterDisplay                     17 CHARACTER
         26 VR                 VRMenuWindow (6 more buttons)          -

    Screens already served elsewhere are deliberately NOT touched here: shop*
    (shop_handlers), gacha*/box gacha draws that gacha_handlers owns, the dress
    writes (dress_handlers), the room writes (room_handlers), storyStart*
    (story_handlers) and the VR scripts (vr_handlers).

WHY THIS MODULE EXISTS
    main.py answers any call it does not know with `{}`, and `{}` deserialises
    into a DTO whose arrays are null, which the client rejects as
    `client.validation_error` (the 通信エラー dialog).  Every call below was
    verified against the running server first - all of them returned `{}` before
    this module existed (tools/_menu_probe.py).

WHAT IS REAL AND WHAT IS NOT
    Fields marked RECOVERED come from master_config.json; fields marked BUILT are
    derived from the recovered story table (offline_stories.json, 3090 scripts);
    the rest are structurally valid placeholders, because the retail service
    closed on 2021-10-31 and the account data behind them (friends, gifts,
    invitations, box-gacha prize tables) was never captured.  Each handler says
    which it is.

Wiring (this module does NOT edit main.py):

    import menu_handlers
    menu_handlers.install(RESPONSE_HANDLERS, _master_config)
"""

import os
import re
import threading
import time

import friends

# ----------------------------------------------------------- 离线剧本库
# offline_stories.json（36 MB / 3090 条）是剧本 key -> 脚本文本的字典。
# 首次访问才加载，之后常驻；两个 uvicorn 进程各自持有一份。
_STORY_CACHE = None
_STORY_LOCK = threading.Lock()

# ----------------------------------------------------------- 资源名清单
# octocacheevai_raw 是客户端那份资源清单（明文 protobuf，~8 MB），里面能搜到
# 每个资源的名字（img_eve_1611_01_key 这种）。要判断某个封面资源名到底存不
# 存在只能查它。整个文件按字节扫一遍取候选词，建成 set 只做一次。
_RES_NAMES = [None]
_HERE = os.path.dirname(os.path.abspath(__file__))


def _resource_names():
    if _RES_NAMES[0] is not None:
        return _RES_NAMES[0]
    names = set()
    try:
        blob = open(os.path.join(_HERE, "octocacheevai_raw"), "rb").read()
        text = blob.decode("latin-1")
        names = set(re.findall(r"img_[A-Za-z0-9_\-]{4,}", text))
    except Exception as exc:                              # pragma: no cover
        print("[menu] resource name list unavailable:", repr(exc), flush=True)
    _RES_NAMES[0] = names
    return names


_EVENT_TITLE = [None]


def _event_titles():
    """event_id -> logo 图上印的活动名（来自 event_logo_map.txt）。

    ★ 2026-10-29 用户要求：活动故事的关卡列表要显示「实际活动名 + 第几章」，
      不要 `eve_1608_02_08` 这种原始资源 id。

      为什么用这份表而不是 eventList.name：后者的 152 条里绝大部分是
      「活动 1607-01」这种占位，剩下几条中文译名还和 logo 对不上
      （eve_1707_01 写「Alterna 剧团」，但它的 logo 是「逆襲のシュークリーム！」）。

      表里的文字是人工看图整理的 —— Windows 日语 OCR 认不出艺术字
      （实测 img_eve_1607_01_logo 只认出副标题）。
    """
    if _EVENT_TITLE[0] is not None:
        return _EVENT_TITLE[0]
    out = {}
    try:
        with open(os.path.join(_HERE, "event_logo_map.txt"), encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 3:
                    continue
                # 去掉整理时加的中文括注，如「（游戏 LOGO，非活动专属）」
                text = re.sub(r"（[^）]*[一-鿿][^）]*）", "", parts[2]).strip()
                out[parts[0]] = text
    except Exception as exc:                              # pragma: no cover
        print("[menu] event title table unavailable:", repr(exc), flush=True)
    _EVENT_TITLE[0] = out
    return out


def _nat_key(s):
    """自然排序键：`asm_air02_1` < `asm_air02_5` < `asm_air02_10`。

    ★ 2026-10-29 用户要求「季节性故事也一一对应」。
      原来用 `sorted(字符串)`，ASMR 那 110 条里
      `asm_air02_1 / asm_air02_10 / asm_air02_5` 会排成 1, 10, 5 ——
      10 跑到 5 前面去了。这里把数字段按数值比。
    """
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s)]


def _bd_key(s):
    """生日故事的排序键：同一角色的所有年份排在一起。

    剧本里混着两种命名：
        bd_2019_ren   （年 - 角色）
        bd_air_2017   （角色 - 年）
    单纯按字符串/自然序排会把同一角色拆到列表两头。
    这里统一成 (角色, 年份)。
    """
    m = re.match(r"^bd_(\d{4})_([a-z]+)$", s)
    if m:
        return (m.group(2), int(m.group(1)))
    m = re.match(r"^bd_([a-z]+)_(\d{4})$", s)
    if m:
        return (m.group(1), int(m.group(2)))
    return (s, 0)


def _chapter_no(sid, fallback):
    """`eve_1608_02_08` -> 8，`eve_1607_01_00` -> 0。不是数字就用 fallback。

    保留原编号（含 0）—— 用户要求「第1章还是第1章、第2章还是第2章，
    只有第0章改成序章」，所以 0 不能在函数里被吃掉，要留给调用方映射。
    """
    m = re.search(r"_(\d+)$", sid)
    return int(m.group(1)) if m else fallback


def _event_month(eid):
    """从活动 id 推年月。`eve_1611_01` -> (2016, 11)，`event_1802_xx` 同理。"""
    m = (re.match(r"^eve_(\d{2})(\d{2})_", eid)
         or re.match(r"^event_(\d{2})(\d{2})_", eid))
    if not m:
        return None
    return 2000 + int(m.group(1)), int(m.group(2))


def _jst_ms(y, mo, d):
    import datetime
    tz = datetime.timezone(datetime.timedelta(hours=9))
    return int(datetime.datetime(y, mo, d, tzinfo=tz).timestamp() * 1000)


def _event_term(eid, story=False):
    """活动期限。

    ★ 2026-10-29 用户要求「活动故事里显示活动日期」。
      eventList 的 term 全是占位 {start:0, end:0, close:4102444800000}，
      客户端拿它算不出日期，那一栏就一直空着。
      真实日期只编码在 id 里（eve_1611_01 = 2016 年 11 月），按整月补上。

      **close 必须保持 4102444800000（2100 年）**：EventTermInfo.IsClosed()
      是 `close < now`，填历史时间会让活动被判「已结束」而消失。
      start/end 只用于显示。
    """
    ym = _event_month(eid)
    if not ym:
        return {"start": 0, "end": 0, "close": 4102444800000}
    import calendar
    y, mo = ym
    last = calendar.monthrange(y, mo)[1]
    return {
        "start": _jst_ms(y, mo, 1),
        "end": _jst_ms(y, mo, last),
        "close": 4102444800000,
    }


def _event_cover_url(row, names):
    """返回**完整 URL** 形式的活动封面，用于实验客户端到底认哪种写法。

    服务端 `/banner/{prefix}/{name}` 路由本来就能吃下这个路径，
    所以只要客户端愿意按完整 URL 去取，图就能出来。
    """
    name = _event_cover(row, names)
    if not name:
        return ""
    return "http://ag2jp.xyz/banner/0000/" + name


def _event_cover(row, names):
    """活动的封面资源名 —— **logo 优先**。

    ★ 2026-10-29 用户明确要求：「你每次请求 key 图干什么？你请求把 top 给
      裁剪掉的 logo 图啊。」所以这里改成 **logo 优先**，key 只在 logo 为空
      时兜底。

      实测（D:\\ag2done\\_logo_audit.py）：159 个活动的 `logo_resource_id`
      **全部**已在 static/banner_cache 里，且**全部**已裁掉底部
      「イベントTOPへ」按钮条 —— 缺失 0、残留 0。所以单看 logo 就够，
      不必再去解析 asset_id 里那条完整 URL。

      历史：asset_id 存的是完整 URL（`http://ag2jp.xyz/banner/0000/...`），
      早先直接把它当资源名发出去过，客户端拿去拼 /v1/ab/ 全 404。
    """
    logo = str(row.get("logo_resource_id") or "")
    if logo:
        return logo
    url = str(row.get("asset_id") or "")
    return url.rsplit("/", 1)[-1] if "/" in url else url

# --------------------------------------------------------------- shared shapes
#
# RewardDto (dump.cs:452032) = {normal, intimacy, training}; each is a bag of the
# same 25 arrays (RewardNormalResponseData 453071 and friends).  Copied from
# dress_handlers.py, which is the module that first had to spell them out: `{}`
# leaves them null and the reward popup throws.
_REWARD_FIELDS = [
    "set", "point", "ability", "affinity_mypage", "affinity_photo",
    "affinity_story", "card", "character_story", "dress", "exchange_material",
    "festival_card", "floor", "furniture", "honor", "item", "key_item",
    "partner_pt", "photo_customise", "photo_directive", "photo_motion",
    "photo_posing", "photo_stage", "quartz", "subcard", "voice",
]

# ConsumptionDto (dump.cs) - 9 arrays, same story.
_CONSUMPTION_FIELDS = [
    "point", "set", "item", "multi_item", "quartz", "exchange_material",
    "paid_quartz", "key_item", "partner_pt",
]


def _bag(fields):
    return {f: [] for f in fields}


def _reward():
    """A structurally complete, empty RewardDto."""
    return {k: _bag(_REWARD_FIELDS) for k in ("normal", "intimacy", "training")}


def _consumptions():
    return _bag(_CONSUMPTION_FIELDS)


def _now_ms():
    return int(time.time() * 1000)


def _data(cfg, table):
    """Rows of a master table, or [] - master_config stores {"data": [...]}."""
    v = (cfg or {}).get(table)
    if isinstance(v, dict):
        rows = v.get("data")
        return rows if isinstance(rows, list) else []
    return v if isinstance(v, list) else []


def _wrap(cfg, table):
    """The whole stored payload of a master table (some are not {"data": []})."""
    v = (cfg or {}).get(table)
    return v if isinstance(v, dict) else {}


def _card_rarity_by_story(cfg):
    """card_story_id -> rarity，用于卡牌故事按星级排序。

    `card` 表的 `card_story_id` 字段**全是空的**（实测 1611 行全空），
    所以卡牌故事挂在哪张卡上只能反过来查：`card_story.card_id` -> `card.rarity`。
    实测 rarity 取值只有 1/2/3/4，`card_story` 里只出现 3 和 4
    （215 张三星 + 432 张四星），没有五星。
    """
    rarity = {c.get("card_id"): (c.get("rarity") or 0)
              for c in _data(cfg, "card")}
    out = {}
    for r in _data(cfg, "card_story"):
        sid = r.get("card_story_id")
        if sid:
            out[sid] = rarity.get(r.get("card_id")) or 0
    return out


# --------------------------------------------------------------------- install
def install(handlers, master_config):
    """Register every call the ≡ MENU can reach that main.py cannot answer.

    Signature matches vr_handlers.install(handlers, master_config); `handlers` is
    main.py's RESPONSE_HANDLERS and each fn is fn(state, data) -> reply value.
    """

    def cfg():
        return master_config()

    def log(*a):
        print("[menu]", *a, flush=True)

    # =====================================================================
    # STORY  (MenuType.STORY -> PlaybackDisplay, DisplayState PLAYBACK=32)
    #
    # PlaybackDisplay has five sub-views, and each one issues its own call:
    #   _OnClickMainStoryBtn    storyMainStories
    #   _OnClickEndContentStoryBtn storyEcStories
    #   _OnClickSeasonalStoryBtn   storyGetSeasonalStories
    #   _OnClickCharaStoryBtn      storyCharacterStories
    #   _OnClickEventStoryBtn      storyEventStories
    # plus storyGetCaptainBirthdayStories for the captain's birthday tab.
    # All six answered `{}` before this module.
    # =====================================================================

    def _recovered():
        """The 3090 recovered scripts (story_data_id -> text), or {}."""
        try:
            import story_scripts
            return story_scripts.stories()
        except Exception as exc:                          # pragma: no cover
            log("story table unavailable:", repr(exc))
            return {}

    def story_main_stories(state, data):
        """StoryMainStoriesResponseDto { normals: [{area_id, stages:[{stage_id,
        story_data_id}]}] }

        ★ 2026-10-29 重写。旧实现把**剧本 id**（main_01_01）当成 stage_id 发
          出去，客户端拿它去查 stage master，查不到就抛 NullReferenceException：

              MainStoryVirtualCell..ctor(int, UserMainStoryInfo)  0x1D9FE64
              0x1D9FF48  bl  0x15BC45C    ; master.Get<StageInfo>(storyInfo.stageId)
              0x1D9FF54  str x8, [x19, #0x48]   ; this.StageId = storyInfo.stageId
              0x1D9FF60  cbz x0, 0x1D9FFAC      ; stageInfo == null
              0x1D9FFAC  bl  0x15481A4          ; -> ThrowNullReferenceException

          异常一出，CreateStoryCells 整个中断 —— 实测点开「第 1 章」整片空白，
          一个关卡格子都没有（截图 _s_ch1.png，810,973 B）。

          stage 表用的 id 是 main1_01（战斗关）/ main1_01_story（剧情关），
          剧本 key 挂在 stage.<id>.mode.story_data_id。所以正确数据源是
          area.<area_id>.stages.NORMAL —— 71 行 area、15 个 main 章，全部关卡
          在 stage 表里都能查到（缺失 0 条）。
        """
        stages = {}
        for row in _data(cfg(), "stage"):
            sid = row.get("stage_id")
            if sid:
                stages[sid] = row

        def story_stages(row):
            """该 area 的**剧情关**（mode.type == STORY），战斗关一律不列。

            ★ 2026-10-29 用户要求：故事界面只显示剧情关卡。
              STORY 关的 mode.story_data_id 才是剧本 key；QUEST 关是空串，
              列出来也没东西可播。
            """
            out = []
            for sid in ((row.get("stages") or {}).get("NORMAL")) or []:
                srow = stages.get(sid)
                if srow is None:
                    # 没有 stage 行 -> MainStoryVirtualCell..ctor 抛
                    # NullReferenceException，整页空白，宁可不列
                    continue
                mode = srow.get("mode")
                if not isinstance(mode, dict) or mode.get("type") != "STORY":
                    continue
                out.append({"stage_id": sid,
                            "story_data_id": mode.get("story_data_id") or ""})
            return out

        normals = []
        # 第 2/3/4 部的一章在 area 表里拆成 f（前半）/ s（后半）两行，
        # name / sub_title 相同。合并成一个条目，area_id 取 f 那行
        # （真实存在，客户端要靠它查 area master 拿标题和缩略图）。
        #
        # ★ 2026-10-29 用户要求：`main1`..`main14` 那 14 行「第N章」不要列。
        #   它们的名字是汉化时改的中文，stages 也不全（main2 只有 6 个剧情关，
        #   而 main_02_* 剧本有 12 条）。第 1 部走「主线任务」界面（QuestTop），
        #   故事界面只放第 2/3/4 部的日文章节。
        merged = {}
        for row in sorted(_data(cfg(), "area"),
                          key=lambda r: r.get("sequence") or 0):
            aid = str(row.get("area_id") or "")
            # 两套命名，同一个正则可以都吃下：
            #   第 1 部  main_001f / main_001s   （main 后面直接下划线，部号缺省 = 1）
            #   第 2-4 部 main2_001f / main2_001s
            m = re.match(r"^main(\d*)_(\d+)[fs]$", aid)
            if not m:
                continue                            # main1..main14 / main_000 / main_delete_00 不列
            part = int(m.group(1)) if m.group(1) else 1
            key = "p%d_%s" % (part, m.group(2))
            out = story_stages(row)
            if not out:
                continue
            slot = merged.get(key)
            if slot is None:
                slot = {"area_id": aid, "stages": []}
                merged[key] = slot
                normals.append(slot)                # 用 f 的 sequence 排序
            slot["stages"].extend(out)

        # ★ 2026-10-29 用户要求「把章节的顺序排列好」。
        #   一章在 area 表里被拆成 f（前半）/ s（后半）两行，两边靠
        #   stage.sequence 连续编号。实测第 2 章：s 区第一关
        #   n_002_story_009 是 sequence=35，而 f 区最后一关
        #   n_002_btl_022 是 36 —— 直接按 area 行拼接会把 36 排到 35 前面。
        #   所以合并之后按 stage.sequence 重排一次（area 内本来就是升序，
        #   这一步只影响 f/s 交界处，不会打乱别的）。
        for _n in normals:
            _n["stages"].sort(
                key=lambda s: (stages.get(s["stage_id"]) or {}).get("sequence") or 0)

        log("storyMainStories: %d areas, %d stages"
            % (len(normals), sum(len(n["stages"]) for n in normals)))
        return {"normals": normals}

    def story_character_stories(state, data):
        """StoryCharacterStoriesResponseDto { character_id, main:[...], card:[...] }

        RECOVERED: the `character_story` (249 rows) and `card_story` (647 rows)
        masters carry the ids the client expects.  Requested with
        `character_id`; an empty one means "every character".
        """
        cid = (data or {}).get("character_id") if isinstance(data, dict) else None
        # ★ 2026-10-29 用户报「角色个人的第几话排序有问题」。
        #   `character_story` 表的物理顺序是乱的 —— 实测 21 个角色里
        #   19 个乱序，比如 hin 的 13 话在表里是
        #   11 / 01 / 07 / 06 / 04 / 02 / 05 / 03 / 08 / 09 / 10 / 12 / 13。
        #   这里按 (chapter_number, episode_number) 排。
        # ★★ 2026-10-30 第三次修（用户报「还是反的」）。
        #   前两轮改的是 master 表的**物理行顺序**和 `sequence` 字段，全都没用
        #   —— 因为**下面这个 sorted() 每次都把顺序强行拉回升序**，把表改了个寂寞。
        #   客户端 CreateStoryCells (libil2cpp.so 0x1785460) 直接按服务端返回的
        #   `main[]` 数组顺序建 cell，自己不做任何排序，所以只改这里就够。
        #   期望：第 13 话排最上、第 1 话排最下 -> 用负数键拿到降序。
        cs_rows = sorted(
            (r for r in _data(cfg(), "character_story")
             if not cid or r.get("character_id") == cid),
            key=lambda r: (-(r.get("chapter_number") or 0),
                           -(r.get("episode_number") or 0)))
        main = []
        for row in cs_rows:
            sid = row.get("character_story_id")
            if sid:
                main.append({"character_story_id": sid,
                             "is_new_story": False, "locked": False})
        card = []
        for row in _data(cfg(), "card_story"):
            sid = row.get("card_story_id")
            if not sid:
                continue
            # ★ 2026-10-29 用户报「角色故事的回忆页显示的是别的角色的卡面」。
            #   这里原来完全没按角色过滤，`storyCharacterStories('miy')`
            #   返回了全部 647 张卡（日志实测），所以悠木美弥花的回忆页里
            #   混进了玲 / 千穗 / 未幸 / 樱子的卡。
            #   归属角色 = card_id 的前缀（myu_04_red_175 -> myu），
            #   这套代码和 character_story.character_id 完全对应：
            #   21 个前缀 vs 21 个 character_id，交集 21、差集 0。
            owner = str(row.get("card_id") or sid).split("_", 1)[0]
            if cid and owner != cid:
                continue
            card.append({"card_story_id": sid, "is_new_story": False,
                         "is_affinity_story": False})
        # ★★ 2026-10-30 用户报「金卡故事最上面，应该是四星卡故事在上面」。
        #   这半段原来**没有排序**，直接用 card_story 表的物理行顺序，而那个顺序
        #   是 card_id 升序 -> `xxx_03_*` 在前、`xxx_04_*` 在后，也就是三星在上。
        #   现在按 rarity 降序：四星在上、三星在下（同星级内按 card_story_id 升序）。
        _rar = _card_rarity_by_story(cfg())
        card.sort(key=lambda x: (-_rar.get(x["card_story_id"], 0),
                                 x["card_story_id"]))
        log("storyCharacterStories(%r): %d main, %d card"
            % (cid, len(main), len(card)))
        return {"character_id": cid or "", "main": main, "card": card}

    def story_character_stories_list(state, data):
        """StoryCharacterStoriesListResponseDto { list: [{character_id,
        main:[{character_story_id,is_new_story,locked}],
        card:[{card_story_id,is_new_story,is_affinity_story}]}] }

        The *list* variant -- same three leaf fields as the single-character
        call above, but wrapped one per character.  The client asks for this
        one separately (it was still answering `{}` after the menu module went
        in, which is the only call left unsupported in the whole log).

        Grouping: `character_story` carries a real `character_id`.  `card_story`
        does NOT -- it only has `card_id`/`card_ids`, whose leading segment is
        the character code (`myu_04_red_175` -> `myu`), so the cards are bucketed
        on that.  Cards whose prefix matches no character are dropped rather
        than dumped into an empty-id bucket.
        """
        chars = []
        main_by = {}
        # ★★ 2026-10-30 同上：改成降序，第 13 话在最上（负数键）。
        for row in sorted(
                _data(cfg(), "character_story"),
                key=lambda r: (-(r.get("chapter_number") or 0),
                               -(r.get("episode_number") or 0))):
            cid = row.get("character_id")
            sid = row.get("character_story_id")
            if not cid or not sid:
                continue
            if cid not in main_by:
                main_by[cid] = []
                chars.append(cid)
            main_by[cid].append({"character_story_id": sid,
                                 "is_new_story": False, "locked": False})

        card_by = {}
        for row in _data(cfg(), "card_story"):
            sid = row.get("card_story_id")
            card_id = str(row.get("card_id") or sid or "")
            if not sid or "_" not in card_id:
                continue
            prefix = card_id.split("_", 1)[0]
            if prefix not in main_by:
                continue
            card_by.setdefault(prefix, []).append(
                {"card_story_id": sid, "is_new_story": False,
                 "is_affinity_story": False})

        # ★★ 2026-10-30 卡牌故事按星级降序（四星在上），同星级按 id 升序。
        _rar = _card_rarity_by_story(cfg())
        for _c in card_by:
            card_by[_c].sort(key=lambda x: (-_rar.get(x["card_story_id"], 0),
                                            x["card_story_id"]))

        out = [{"character_id": c,
                "main": main_by[c],
                "card": card_by.get(c, [])} for c in sorted(chars)]
        log("storyCharacterStoriesList: %d characters, %d main, %d card"
            % (len(out), sum(len(e["main"]) for e in out),
               sum(len(e["card"]) for e in out)))
        return {"list": out}

    def story_ec_stories(state, data):
        """StoryEcStoriesResponseDto { ecs: [{ec_id, stories:[{ec_story_id}]}] }

        RECOVERED from the `ec_story` master, grouped by its ec_id.

        ★ 2026-10-29 用户报「天月试炼故事第几话排列顺序有问题」。
          `ec_story` 表的物理顺序是乱的 —— 实测 20 个 ec_id 里 18 个乱序：
              air: 01 / 03 / 02 / 05 / 04
              hin: 03 / 02 / 01 / 04 / 05
          表里带 `sequence` 字段（1..5），按它排。
        """
        grouped = {}
        for row in sorted(_data(cfg(), "ec_story"),
                          key=lambda r: (r.get("ec_id") or "",
                                         r.get("sequence") or 0)):
            ec = row.get("ec_id") or ""
            sid = row.get("ec_story_id") or row.get("story_data_id") or ""
            if ec and sid:
                grouped.setdefault(ec, []).append({"ec_story_id": sid})
        ecs = [{"ec_id": k, "stories": v} for k, v in sorted(grouped.items())]
        log("storyEcStories: %d ec groups" % len(ecs))
        return {"ecs": ecs}

    def story_event_stories(state, data):
        """StoryEventStoriesResponseDto { events: [{event_id, image_path,
        sequence, term{start,end,close}, stages[], story_term}] }

        ★ 2026-10-21 修复：`stages` 以前恒为 []，于是活动回想页只能列出
        活动名、点进去什么都没有 —— 而 offline_stories.json 里躺着 766 条
        活动剧本（`eve_<活动id>_NN`）没有任何入口。

        穷举结果（154 个活动 area + eventList 157 行 + 3090 条剧本）：
          - eventList 里每个活动都有 asset_id，且**全部存在于 Octo 资源树**
            （img_eve_*_key / img_eve_*_cp_key / img_bg_ui-eve-*）
          - 剧本用 `eve_<event_id>_` 前缀就能精确归属到活动
          - DTO 的 stages 元素有 `is_direct_story` 字段 —— 纯剧情关卡，
            不需要 questStart，点进去直接播 storyStartEvent
          - 7 个活动（eve_1608_01 / _1609_03 / _2009_03 / _2010_03 /
            _2011_03 / _2012_03 / _2101_03）确实没有剧本，跳过 stages 即可

        所以这里按前缀把剧本铺成 stages，`stage_id` 和 `story_data_id`
        都填剧本 id —— story_handlers.story_start 是按值匹配的，
        客户端无论发哪一个都能命中。
        """
        events = _wrap(cfg(), "eventList").get("list")
        if not isinstance(events, list) or not events:
            return {"events": []}
        stories = _recovered()
        names = _resource_names()
        titles = _event_titles()
        out = []
        for row in events:
            eid = row.get("event_id") or ""
            # ★ 2026-10-29 用户要求：关卡名用「实际活动名 + 第几章」，
            #   不要再显示 `eve_1608_02_08` 这种资源 id。
            title = titles.get(eid) or str(row.get("name") or eid)
            # 该活动的全部剧本。
            # ★ 2026-10-29 用户报「天悦试炼故事第几话排列顺序有问题」。
            #   根因两个：
            #   ① `story_scripts.stories()` 里混进了**图片资源名** ——
            #      `eve_1611_01_key` / `_logo` / `_op` / `_wanted` / `_gacha_op`
            #      这些不是剧本，却被当成章节列出来了。扫全库，
            #      153 个活动的 stage 列表都有这种杂质。
            #   ② 原来用 `sorted(字符串)`，遇到不带前导零的编号
            #      （_1 / _2 / ... / _10）会排成 _1, _10, _2。
            #   所以这里只留 `_<数字>` 结尾的，并按**数值**排序。
            prefix = eid + "_"
            ids = sorted(
                (k for k in stories
                 if k.startswith(prefix) and re.search(r"_\d+$", k)),
                key=lambda s: int(re.search(r"_(\d+)$", s).group(1)))
            stages = []
            for sid in ids:
                stages.append({
                    "stage_id": sid,
                    "exploration_id": "",
                    "story_data_id": sid,
                    # ★ 2026-10-29 用户要求：「第几章」放到左边那个深色控件里
                    #   （就是书图标右边那条黑框），右边只留活动名。
                    #   这两个字段分别对应 EventStoryVirtualCell.Title(0x48)
                    #   和 .SubTitle(0x70)。
                    #   sub_title 先留空，循环结束后统一按位置编号 ——
                    #   见下方 `for _i, _s in enumerate(stages, 1)`。
                    "name": title,
                    "sub_title": "",
                    "background": "",
                    "sequence": len(stages) + 1,
                    "is_tower": False,
                    "is_colosseum": False,
                    # ★ 纯剧情：不打战斗，直接播脚本
                    "is_direct_story": True,
                    "is_festival": False,
                })
            # ★ 2026-10-21：`event_<YYMM>_*`（80 条，每年 2 月那批活动）用的是
            #   另一套命名，和 `eve_<YYMM>_NN_*` 并列。挂到当年同月的 `_01`
            #   活动下（1802/1902/2002/2102 的 _01 都存在）。
            parts = eid.split("_")
            if (len(parts) == 3 and parts[0] == "eve"
                    and parts[1].isdigit() and parts[2] == "01"):
                for sid in sorted(
                        (k for k in stories
                         if k.startswith("event_%s_" % parts[1])
                         and re.search(r"_\d+$", k)),
                        key=lambda s: int(re.search(r"_(\d+)$", s).group(1))):
                    if any(s["stage_id"] == sid for s in stages):
                        continue
                    stages.append({
                        "stage_id": sid,
                        "exploration_id": "",
                        "story_data_id": sid,
                        "name": title,
                        "sub_title": "",
                        "background": "",
                        "sequence": len(stages) + 1,
                        "is_tower": False,
                        "is_colosseum": False,
                        "is_direct_story": True,
                        "is_festival": False,
                    })
            # ★ 2026-10-29 用户指出：日本人习惯从下往上数 —— 第 1 章在
            #   最下面，越新的越靠上。客户端按 sequence 降序渲染正好符合
            #   这个习惯（stages 顺序 01/02/03/gacha，界面显示
            #   gacha/03/02/01），**不要反转**。

            # ★ 2026-10-29 用户要求：**只把「第0章」改成「序章」**，
            #   第1章还是第1章、第2章还是第2章。所以保留 stage id 末尾的
            #   原编号，只把 0 这一个值映射成「序章」。
            #   `eve_1607_01_00` -> 序章 / `_01` -> 第1章 / `_02` -> 第2章。
            #   末尾不是数字（`_gacha`）的用列表位置 + 1 兜底。
            for _k, _s in enumerate(stages):
                _n = _chapter_no(_s["stage_id"], _k + 1)
                _s["sub_title"] = "序章" if _n == 0 else "第%d章" % _n

            # ★ 2026-10-29 用户要求：剧本表里没有对应活动的（stages 为空）
            #   不要在活动故事列表里出现 —— 点进去是空列表，没有意义。
            #   实测 7 个：eve_1608_01 / eve_1609_03 / eve_2009_03 /
            #   eve_2010_03 / eve_2011_03 / eve_2012_03 / eve_2101_03。
            if not stages:
                continue
            out.append({
                "event_id": eid,
                # ★ 2026-10-29：封面资源名见 _event_cover()。原来这里发的是
                #   asset_id 里那条完整 URL，客户端当成资源名去取 → 全部 404。
                "image_path": _event_cover_url(row, names),
                "sequence": int(row.get("sequence") or 0),
                # close 必须是大数：EventTermInfo.IsClosed() @0x1B1BEFC 是
                # `close < now`，close=0 会恒判「已结束」。
                # ★ 2026-10-29：`term`（举办期间）必须保持 {0,0,大数}。
                #   实测把它填成真实历史日期后，客户端判定活动「已结束」，
                #   连封面图都不再请求了（整页空白框）。
                #   日期走 `story_term`（阅览期间），那个字段只负责显示。
                # ★ 2026-10-29 用户要求：不要把日期显示出来。
                #   `story_term` 非空时客户端会在封面上画一条
                #   「阅览期间 至 2016/11/30 00:00」的粉色标签，遮住封面。
                #   两个时限字段都保持占位值。
                "term": {"start": 0, "end": 4102444800000, "close": 4102444800000},
                "stages": stages,
                "story_term": {"start": 0, "end": 0},
            })
        # ★ 2026-10-29 用户要求：故事界面按编号重新排序。
        #   原来 `sequence` 直接取 eventList 的 sequence 字段，实测**全是 None**
        #   （`int(... or 0)` → 全 0）。客户端拿到 152 个 sequence=0，
        #   显示顺序和编号毫无关系 —— 实测第一屏是
        #   1611 / 1707 / 1708 / 1808 / 1902 / 1607，完全乱跳。
        #   这里按 event_id 里的 `YYMM_NN` 数值升序排，再把 sequence 写成 1..N，
        #   客户端按 sequence 排就一定是编号顺序。
        def _ev_key(e):
            m = re.match(r"^eve_(\d{4})_(\d+)$", e["event_id"])
            return (int(m.group(1)), int(m.group(2))) if m else (999999, 999)

        out.sort(key=_ev_key)
        for _i, _e in enumerate(out, 1):
            _e["sequence"] = _i

        log("storyEventStories: %d events, %d stages"
            % (len(out), sum(len(e["stages"]) for e in out)))
        return {"events": out}

    # ★ 2026-11-11：季节故事条目的 title 原来直接填剧本 id（bd_air_2017），
    #   界面上显示的就是资源名。这里按 id 规则生成官方风格的日文名。
    _char_short_cache = {}

    _CHAR_ALIAS = {"ari": "air", "my": "myu"}   # asm_ari02_10 → vo_scn_asm_air_02_*；cap_bd_2020-my → actor myu（未幸）

    def _char_short(cid):
        """character_id -> 日文短名（愛梨 / 詩音 / …）。"""
        if not _char_short_cache:
            for r in _data(cfg(), "character"):
                n = ((r.get("short_name") or {}).get("ja")
                     or (r.get("name") or {}).get("ja")
                     or r.get("character_id") or "")
                if r.get("character_id"):
                    _char_short_cache[r["character_id"]] = str(n)
        return _char_short_cache.get(_CHAR_ALIAS.get(cid, cid), cid)

    def _seasonal_title(sid):
        """bd_air_2017 / bd_2019_ren / xmas_2016_op / asm_air02_1 / cap_bd_2020-air"""
        m = re.match(r"^bd_([a-z]{2,4})_(\d{4})(?:_.+)?$", sid)
        if m:
            return "%s的生日%s" % (_char_short(m.group(1)), m.group(2))
        m = re.match(r"^bd_(\d{4})_([a-z]{2,4})$", sid)
        if m:
            return "%s的生日%s" % (_char_short(m.group(2)), m.group(1))
        m = re.match(r"^cap_bd_(\d{4})-(.+)$", sid)
        if m:
            return "%s的生日%s" % (_char_short(m.group(2)), m.group(1))
        m = re.match(r"^xmas_(\d{4})", sid)
        if m:
            return "圣诞节%s" % m.group(1)
        m = re.match(r"^asm_([a-z]{2,4})(\d+)(?:_(\d+))?$", sid)
        if m:
            sub = (".%s" % m.group(3)) if m.group(3) else ""
            return "%s ASMR %s%s" % (_char_short(m.group(1)), m.group(2), sub)
        return sid

    def story_seasonal_stories(state, data):
        """StoryGetSeasonalStoriesResponseDto { categories: [{type, name,
        stories:[{title, story_id, background}], categories:[...]}] }

        BUILT from the recovered scripts that are not main/character/card/event:
        the seasonal one-shots (xmas_*, bd_* birthday, cap_* captain birthday).
        One category per kind; `story_id` is the recovered id so the tap resolves
        through storyStartSeasonalStory.
        """
        stories = _recovered()
        # ★ 2026-11-11：type 就是背景图后缀。客户端
        #   SeasonalStoryVirtualCell..ctor(int, UserSeasonalStoriesInfo) @0x1BCF000
        #   算的是 "img_ui_list_" + type.ToLower()；type == "CAPTAIN_BIRTHDAY"
        #   时特判成 img_ui_list_birthday。旧值 xmas / asm 在资源树里不存在
        #   （img_ui_list_xmas / img_ui_list_asm），所以分类标题没背景图。
        kinds = [("christmas", "圣诞节", "xmas_", "img_ui_list_christmas"),
                 ("birthday_year", "生日", "bd_", "img_ui_list_birthday_year"),
                 ("asmr_on", "ASMR", "asm_", "img_ui_list_asmr_on")]
        categories = []
        for kind, name, prefix, bg in kinds:
            key_fn = _bd_key if kind.startswith("birthday") else _nat_key
            rows = [{"title": _seasonal_title(sid), "story_id": sid,
                     "background": bg}
                    for sid in sorted((k for k in stories if k.startswith(prefix)),
                                      key=key_fn)]
            if rows:
                categories.append({"type": kind, "name": name,
                                   "stories": rows, "categories": []})
        log("storyGetSeasonalStories: %d categories" % len(categories))
        return {"categories": categories}

    def story_captain_birthday(state, data):
        """StoryGetCaptainBirthdayStoriesResponseDto { name, categories:[{id,
        stories:[{title, captain_birthday_story_id, background}]}] }

        BUILT from the recovered `cap_*` scripts.  This is the captain's own
        birthday, registered through userRegisterCaptainBirthday.
        """
        stories = _recovered()
        # ★ 2026-11-11：客户端对 CAPTAIN_BIRTHDAY 特判用 img_ui_list_birthday
        #   （SeasonalStoryVirtualCell..ctor 0x1BCF0F8），这里保持一致。
        rows = [{"title": _seasonal_title(sid),
                 "captain_birthday_story_id": sid,
                 "background": "img_ui_list_birthday"}
                for sid in sorted((k for k in stories if k.startswith("cap_")),
                                  key=_nat_key)]
        log("storyGetCaptainBirthdayStories: %d stories" % len(rows))
        return {"name": "队长生日",
                "categories": [{"id": "captain", "stories": rows}] if rows else []}

    def story_check_birthday(state, data):
        """StoryCheckBirthdayResponseDto { content } - plain string, "" is safe."""
        return {"content": ""}

    def story_check_force_direct(state, data):
        """StoryCheckForceDirectStoryResponseDto { content, first_time_rewards }"""
        return {"content": "", "first_time_rewards": _reward()}

    def story_check_memory_board(state, data):
        """StoryCheckMemoryBoardResponseDto { content, first_time_rewards }"""
        return {"content": "", "first_time_rewards": _reward()}

    # =====================================================================
    # GIFT BOX  (MenuType.GIFT -> GiftBoxDisplay, DisplayState GIFT_BOX=27)
    # =====================================================================

    def gift_sort_list(state, data):
        """GiftSortListResponseDto { list, page, converted_list }

        BUILT as an empty box.  There is no `gift` master table and the offline
        capture holds no gift payload, so no real gifts exist to list; the point
        of this handler is the Page object, whose card_rarities/ability_rarities
        are arrays that `{}` would leave null.
        """
        req = data if isinstance(data, dict) else {}
        page = {
            "limit": int(req.get("limit") or 0),
            "offset": int(req.get("offset") or 0),
            "total": 0,
            "is_empty": True,
            "gift_type": 0,
            "card_rarities": [],
            "ability_rarities": [],
            "sort_type": 0,
            "order": 0,
        }
        return {"list": [], "page": page, "converted_list": []}

    def gift_open(state, data):
        """GiftOpenResponseDto { err_code, total, opened[], new_dresses[],
        new_characters[], new_honors[], new_switch_character_ids[], link }

        The requested gift ids are echoed back as opened rows so the client's
        "N gifts opened" popup has something consistent to show; no rewards are
        granted because none were captured.
        """
        ids = (data or {}).get("gift_ids") if isinstance(data, dict) else None
        ids = ids if isinstance(ids, list) else []
        log("giftOpen: %d ids (no rewards granted)" % len(ids))
        return {
            "err_code": "",
            "total": len(ids),
            "opened": [],
            "new_dresses": [],
            "new_characters": [],
            "new_honors": [],
            "new_switch_character_ids": [],
            "link": {"type": 0, "item_id": "", "furniture_id": "",
                     "has_floors": False},
        }

    def gift_sell(state, data):
        """GiftSellResponseDto { rewards } - RewardDto required, may be empty."""
        ids = (data or {}).get("gift_ids") if isinstance(data, dict) else None
        log("giftSell: %d ids (no rewards granted)" % len(ids or []))
        return {"rewards": _reward()}

    # ------------------------------------------------------------ affinityUpdate
    #
    # ★★★ 2026-11-09 用户报「交流页面的好亲密界面的好友赠送礼物没有图标和物品名，
    #   并且无法使用」★★★
    #
    #   两件事叠在一起：
    #     ① 图标 / 物品名 —— item 表 category=16 里混了 5 个占位道具
    #        （affinity_sak_175_01 之类，resource_id=""、name="sak_175_01的亲密度"、
    #         effect.value=0），加上 8 个 frd_* 的 resource_id 是空的。
    #        已由 D:\脚本\fix_gift_items.py 修好（补 resource_id / 删占位）。
    #     ② 「无法使用」—— 送礼物走 affinityUpdate，而服务端**从来没实现它**，
    #        请求落到空骨架，客户端读不到 rewards 就判定失败。
    #
    #   请求（dump.cs:469601）：AffinityUpdateRequest
    #       { string affinity_id; [{ string item_id; int quantity; }] items }
    #   响应（dump.cs:437733）：AffinityUpdateResponseDto { RewardDto rewards }
    #
    #   加成规则（item 表 effect）：
    #       effect.value                     —— 通用加成（frd_cmn 是 10）
    #       effect.additional_effect         —— 特定组合加成
    #           { affinity_key: "mey_ber", value: 90 }
    #         只有 affinity_key 与本次 affinity_id 对应的 key 一致时才生效。
    def affinity_update(state, data):
        d = data if isinstance(data, dict) else {}
        aid = d.get("affinity_id") or ""
        items = d.get("items") if isinstance(d.get("items"), list) else []

        cfg = master_config() if callable(master_config) else {}
        aff_rows = _data(cfg, "affinity")
        item_rows = {r.get("item_id"): r for r in _data(cfg, "item")
                     if isinstance(r, dict) and r.get("item_id")}

        # affinity_id -> affinity_key
        akey = ""
        for r in aff_rows:
            if isinstance(r, dict) and r.get("affinity_id") == aid:
                akey = r.get("affinity_key") or ""
                break

        # 玩家親密度表
        ua = state.get("userAffinity")
        if not isinstance(ua, dict):
            ua = state["userAffinity"] = {"affinities": []}
        arr = ua.get("affinities")
        if not isinstance(arr, list):
            arr = ua["affinities"] = []
        row = next((x for x in arr
                    if isinstance(x, dict) and x.get("affinity_key") == akey), None)
        if row is None and akey:
            row = {"affinity_key": akey, "level": 1, "exp": 0,
                   "time": {"create": _now_ms(), "update": _now_ms()}}
            arr.append(row)

        # 扣道具 + 算加成
        inv = ((state.get("itemList") or {}).get("list")) or []
        by_id = {e.get("item_id"): e for e in inv if isinstance(e, dict)}
        gained = 0
        used = []
        for it in items:
            if not isinstance(it, dict):
                continue
            iid = it.get("item_id") or ""
            try:
                qty = int(it.get("quantity") or 0)
            except (TypeError, ValueError):
                qty = 0
            if not iid or qty <= 0:
                continue
            slot = by_id.get(iid)
            master = item_rows.get(iid) or {}
            eff = master.get("effect") or {}
            if eff.get("category") != 16 and master:
                continue                      # 不是親密度道具，忽略
            if slot is not None:
                try:
                    have = int(slot.get("quantity") or 0)
                except (TypeError, ValueError):
                    have = 0
                use = min(qty, have)
                if use <= 0:
                    continue
                slot["quantity"] = have - use
                qty = use
            per = int(eff.get("value") or 0)
            add = eff.get("additional_effect") or {}
            if isinstance(add, dict) and akey and add.get("affinity_key") == akey:
                per += int(add.get("value") or 0)
            if per <= 0:
                per = 10                      # 没有 master 时的保守保底
            gained += per * qty
            used.append((iid, qty, per))

        if row is not None and gained:
            row["exp"] = int(row.get("exp") or 0) + gained
            row.setdefault("time", {})["update"] = _now_ms()

        log("affinityUpdate: %s (key=%s) 用 %s -> +%d exp, 现 exp=%s"
            % (aid, akey, used, gained,
               (row or {}).get("exp")))
        return {"rewards": _reward()}

    # =====================================================================
    # FRIEND  (MenuType.FRIEND -> FriendTopDisplay, FRIEND_TOP=14)
    #
    # FriendTopDisplay reads FriendListResponseDto, FriendCountResponseDto
    # (already served from master_config) and CardGetResponseDto.
    # =====================================================================

    def _my_uid(state):
        """当前玩家的 user_id —— 联机身份，由 main._ensure_user_id 分配。"""
        ub = state.get("userBase") if isinstance(state, dict) else None
        return (ub.get("user_id") or "") if isinstance(ub, dict) else ""

    def _profile_of(uid):
        """按 user_id 取**别人**的存档（只读）。查不到返回 None。

        延迟 import main：main 在模块级 import 本模块并调用 install()，
        模块级互相 import 会成环；放在函数体里就只在真正调用时解析。
        """
        if not uid:
            return None
        try:
            import main
            key = main.user_index.lookup(uid)
            if not key:
                return None
            st = main._load_foreign_state(key)
            return st or None
        except Exception as exc:
            print(f"[friend] 取 {uid[:12]}... 的资料失败: {exc!r}", flush=True)
            return None

    def _ace_card(other):
        """对方的「看板卡」—— 当前卡组的第一张，从它自己的 userCard 取。"""
        cards = {}
        for c in ((other.get("userCard") or {}).get("cards") or []):
            if isinstance(c, dict) and c.get("user_card_id"):
                cards[c["user_card_id"]] = c
        decks = ((other.get("userDeck") or {}).get("deck")) or []
        cur = (other.get("userDeck") or {}).get("current") or "DECK1"
        picked = None
        for d in decks:
            if isinstance(d, dict) and d.get("deck_name") == cur:
                picked = d
                break
        if picked is None and decks:
            picked = decks[0]
        ref = None
        if isinstance(picked, dict):
            for slot in (picked.get("cards") or []):
                if isinstance(slot, dict) and (slot.get("main") or {}).get("user_card_id"):
                    ref = slot["main"]
                    break
        row = cards.get((ref or {}).get("user_card_id") or "")
        if not isinstance(row, dict):
            row = {}
        cid = row.get("card_id") or ""
        # ★★★ 2026-10-31 用户报「黑屏」。客户端栈：
        #     NullReferenceException
        #       UserCardInfoHelper.GetCardEnhanceStep(CardInfo master, ...)
        #       FriendListRealCellBase._UpdateCardThumb(FriendCardInfo)
        #   根因：好友列表里有**读不出存档的僵尸账号**（实测 f0fadc52、f8b12341），
        #   这里 cid 会是空串，客户端拿 "" 查 master 得到 null 直接 NRE，
        #   整个好友列表的 LateUpdate 每帧都炸 → 页面黑屏。
        #   给一张 master 里一定存在的初始卡兜底（已核实：miy_01_red_001，rarity=1）。
        if not cid:
            return {
                "card_id": "miy_01_red_001",
                "user_card_id": "",
                "attribute": 0,
                "card_type": 0,
                "rarity": 1,
                "phase": 0,
                "level": 1,
            }
        return {
            "card_id": cid,
            "user_card_id": row.get("user_card_id") or "",
            "attribute": row.get("attribute") or 0,
            "card_type": row.get("card_type") or 0,
            "rarity": row.get("rarity") or 1,
            "phase": row.get("phase") or 0,
            "level": row.get("level") or 1,
        }

    def _friend_entry(uid, me=""):
        """One FriendListFollowsResponseData.

        ★ 联机版：user 块从**对方的存档**里读真实资料。
          原来这里所有字段都是空的（只有个 uid），因为单机时代压根没有
          「别人」—— 现在有了 user_index + _load_foreign_state 就能填上。
          查不到（索引没建好 / 对方存档读不出来）就退回空骨架，
          至少列表不会因此崩掉。
        """
        entry = {
            "user": {
                "user_id": uid, "name": "", "message": "", "birthday": "",
                "grade_id": "", "friend_status": 0, "rank": 0,
                "honor": {"honor_id": "", "vtc_rank": 0},
                "last_login": 0, "is_favorite": False, "is_new_friend": False,
                "is_top_tower_league": False,
                "is_top_tower_league_all": False,
            },
            "card": {
                "card_id": "", "user_card_id": "", "attribute": 0,
                "card_type": 0, "rarity": 0, "phase": 0, "level": 0,
                "skill_levels": {"skill1": 0, "skill2": 0, "skill3": 0},
                "memory_board": {
                    "parameter": {"speed": 0, "health": 0, "attack": 0,
                                  "defense": 0},
                    "skills": {"skill0": "", "skill1": "", "skill2": "",
                               "skill3": "", "leader": ""},
                    "skill_release_count": {"skill0": 0, "skill1": 0,
                                            "skill2": 0, "skill3": 0,
                                            "leader": 0},
                    "inherences": {"inherence1": "", "inherence2": "",
                                   "inherence3": "", "inherence4": ""},
                    "unlock": False, "complete": False,
                },
            },
        }
        other = _profile_of(uid)
        if other:
            ub = other.get("userBase") or {}
            u = entry["user"]
            u["name"] = ub.get("name") or ""
            u["message"] = ub.get("message") or ""
            try:
                u["rank"] = int(ub.get("rank") or 0)
            except (TypeError, ValueError):
                u["rank"] = 0
            u["honor"] = {"honor_id": ub.get("honor_id") or "", "vtc_rank": 0}
            cb = ub.get("captain_birthday")
            if isinstance(cb, dict) and cb.get("month") and cb.get("date"):
                u["birthday"] = "%02d-%02d" % (cb["month"], cb["date"])
            # ★★★ 2026-11-05 用户要求「好友界面显示角色最晚下线时间」：
            #   FriendListFollowersUserResponseData.last_login 是 **毫秒**时间戳
            #   （客户端 ConvertAccessTime 0x1DC1064 用 now - access 和
            #   0x36EE7F = 3,599,999ms 比较，判断「1 小时内」）。
            #   服务端原来写死 0 —— 好友页那一栏永远显示 1970 或空白。
            #   这里取对方存档文件的 mtime：玩家在线时每次 _save_state()
            #   都会刷新它，退出游戏后就定格，正好是「最后下线时间」。
            try:
                import main as _m_friend
                _key = _m_friend.user_index.lookup(uid)
                # ★ 2026-11-14：优先用 saves.last_seen（每次 /api 刷新，60 秒节流）。
                #   原来只读存档文件 mtime —— 服务端一旦批量改写存档
                #   （比如今天的账号映射迁移），所有好友的「最后登录」
                #   会被统一刷成改写时刻，全部对不上。
                _ls = 0
                try:
                    _row = _m_friend.accounts.get_save(_key) if _key else {}
                    _ls = float((_row or {}).get("last_seen") or 0)
                except Exception:
                    _ls = 0
                if _ls > 0:
                    u["last_login"] = int(_ls * 1000)
                else:
                    _path = _m_friend.state_path(_key) if _key else ""
                    if _path and os.path.exists(_path):
                        u["last_login"] = int(os.path.getmtime(_path) * 1000)
            except Exception as _exc:
                print(f"[friend] 取 {uid[:12]}... 的 last_login 失败: {_exc!r}",
                      flush=True)
            entry["card"].update(_ace_card(other))
        # ★★ 2026-10-31：`_profile_of` 返回 None（读不出对方的存档，实测
        #   f0fadc52 / f8b12341 这两个僵尸账号）时，上面整块 if 被跳过，
        #   `card` 保持默认空骨架里的 `card_id: ""` —— 客户端
        #   GetCardEnhanceStep(CardInfo master=null) 直接 NRE，
        #   好友列表 LateUpdate 每帧都炸，页面黑屏。
        #   在**外层**兜底（不是 _ace_card 里，那条路 other 为 None 时根本不会走）。
        if not (entry["card"].get("card_id") or ""):
            entry["card"].update({
                "card_id": "miy_01_red_001",      # master 里一定存在的初始卡
                "user_card_id": "",
                "attribute": 0,
                "card_type": 0,
                "rarity": 1,
                "phase": 0,
                "level": 1,
            })
        u = entry["user"]
        u["friend_status"] = friends.status_between(me, uid)
        u["is_favorite"] = friends.is_favorite(me, uid)
        return entry

    def friend_list(state, data):
        """FriendListResponseDto { follows[], followers[], follow_limit,
        follower_limit }

        ★ 联机版：关系从全局 friends 表读，不再用存档里的
          `_friend_follows` / `_friend_followers`。

          原来的做法是两份列表都存自己的 overlay：A 关注 B 时只往 A 的
          列表塞一个 id，B 那边毫无变化 —— 于是 B 的 followers 永远是空的，
          而 A 列表里的 B 只有一个光秃秃的 uid、没有名字。
          关系是 A -> B 这一个有向边，「谁关注我」必须反查全局表才有答案。
        """
        me = _my_uid(state)
        f_ids = friends.follows_of(me)[:friends.LIMIT]
        r_ids = friends.followers_of(me)[:friends.LIMIT]
        # 打开好友列表 = 看过通知 → 记下当前关注者数量，红点随之熄灭。
        friends.set_seen(me, friends.count_of(me))
        return {
            "follows": [_friend_entry(u, me) for u in f_ids if u],
            "followers": [_friend_entry(u, me) for u in r_ids if u],
            "follow_limit": friends.LIMIT,
            "follower_limit": friends.LIMIT,
        }

    def friend_count(state, data):
        """FriendCountResponseDto { count }

        客户端主页好友入口的红点判据只有 count > 0。这里只在
        **出现了上次没见过的关注者**时返回真实数量，看过好友页后归零 ——
        于是「点一次红点就消失」，有新关注者时再亮。
        """
        me = _my_uid(state)
        n = friends.count_of(me)
        return {"count": n if n > friends.seen_count(me) else 0}

    def friend_follow(state, data):
        """FriendFollowResponseDto { target_user_id, friend_status, list[] }

        关注（支持 user_id 单个 / user_ids 批量）。关系写进全局 friends 表，
        返回**真实**状态 —— 原来一律硬编码 friend_status=0（= FRIEND 互关），
        刚点下关注就显示成好友，对方那边更是完全不知情。
        """
        me = _my_uid(state)
        data = data or {}
        ids = []
        if data.get("user_id"):
            ids.append(data["user_id"])
        if isinstance(data.get("user_ids"), list):
            ids.extend(x for x in data["user_ids"] if x)
        # 去重、丢掉空值和「关注自己」
        ids = [x for x in dict.fromkeys(ids) if x and x != me]
        for uid in ids:
            friends.follow(me, uid)
        return {
            "target_user_id": ids[0] if ids else "",
            "friend_status": (friends.status_between(me, ids[0]) if ids
                              else friends.UNRELATED),
            "list": [{"target_user_id": u,
                      "friend_status": friends.status_between(me, u)}
                     for u in ids],
        }

    def friend_remove(state, data):
        """FriendRemoveResponseDto { target_user_id, friend_status, list[] }

        FriendRemoveRequest{user_id, user_ids, mode}（dump.cs:476195），
        mode 是 FriendRemoveMode（dump.cs:810558）：

            FOLLOW   = 0   解除「我关注他」   —— 动我的 follows 列表
            FOLLOWER = 1   解除「他关注我」   —— 动**对方**的 follows 列表

        ★ 原来不分 mode，只把自己存档里的两个列表清一遍。关系现在存在
          全局 friends 表里，那两句等于什么也没删；而不分方向的后果是
          「移除粉丝」会把「我关注的人」一起删掉。
        """
        me = _my_uid(state)
        data = data or {}
        ids = []
        if data.get("user_id"):
            ids.append(data["user_id"])
        if isinstance(data.get("user_ids"), list):
            ids.extend(x for x in data["user_ids"] if x)
        ids = [x for x in dict.fromkeys(ids) if x and x != me]
        try:
            mode = int(data.get("mode") or 0)
        except (TypeError, ValueError):
            mode = 0
        for uid in ids:
            if mode == 1:
                friends.remove_follower(me, uid)     # 他 -> 我
            else:
                friends.unfollow(me, uid)            # 我 -> 他
        return {
            "target_user_id": ids[0] if ids else "",
            "friend_status": (friends.status_between(me, ids[0]) if ids
                              else friends.UNRELATED),
            "list": [{"target_user_id": u,
                      "friend_status": friends.status_between(me, u)}
                     for u in ids],
        }

    def friend_favorite(state, data):
        """FriendFavoriteResponseDto { success } —— 加入特别关注。"""
        uid = (data or {}).get("user_id") or ""
        if uid:
            friends.set_favorite(_my_uid(state), uid, True)
        return {"success": True}

    def friend_unfavorite(state, data):
        """FriendUnfavoriteResponseDto { success } —— 取消特别关注。

        ★ 这个调用名原来和 friendFavorite 注册的是**同一个函数** ——
        handlers 字典里两行都写着 friend_favorite，所以「取消特别关注」
        永远是空操作，而且返回的形状也不对（那个函数返回的是
        FavoriteResponseDto，这个要的是 UnfavoriteResponseDto）。
        """
        uid = (data or {}).get("user_id") or ""
        if uid:
            friends.set_favorite(_my_uid(state), uid, False)
        return {"success": True}

    def friend_search(state, data):
        """FriendSearchResponseDto { user, card }

        FriendSearchRequest{search_id}（dump.cs:476251）。字段名没说清是
        「用户 ID」还是「昵称」，两种都试：先当 user_id 精确匹配，再当昵称比。
        联机之前这里永远是「查无此人」（单机没有别人可查）。

        找不到时**不能**返回 {} —— user / card 这两个嵌套对象会被 null 掉，
        而结果画面会直接解引用它们。返回一条空记录让客户端按「无此人」渲染。
        """
        me = _my_uid(state)
        sid = ((data or {}).get("search_id") or "").strip() if isinstance(data, dict) else ""
        hit = ""
        if sid:
            try:
                import main
                if main.user_index.lookup(sid):
                    hit = sid                      # 直接就是 user_id
                else:
                    for uid, key in main.user_index.all_pairs():
                        st = main._load_foreign_state(key)
                        nm = ((st.get("userBase") or {}).get("name") or "")
                        if nm and nm == sid:       # 按昵称找
                            hit = uid
                            break
            except Exception as exc:
                print(f"[friend] 搜索 {sid!r} 失败: {exc!r}", flush=True)
        entry = _friend_entry(hit, me)
        return {"user": entry["user"], "card": entry["card"]}

    def card_get(state, data):
        """CardGetResponseDto - the friend screen uses it to render the friend's
        ace card.  RECOVERED from the overlay's own userCard row when the
        requested user_card_id belongs to this account, else the owned card at
        that index, else a zeroed row.
        """
        req = data if isinstance(data, dict) else {}
        want = req.get("user_card_id") or ""
        cards = ((state.get("userCard") or {}).get("cards")) or []
        row = None
        for c in cards:
            if isinstance(c, dict) and c.get("user_card_id") == want:
                row = c
                break
        if row is None and cards and not want:
            row = cards[0]
        row = row or {}
        return {
            "user_card_id": row.get("user_card_id") or want,
            "card_id": row.get("card_id") or "",
            "level": int(row.get("level") or 0),
            "exp": int(row.get("exp") or 0),
            "phase": int(row.get("phase") or 0),
            "locked": bool(row.get("locked") or False),
            "skill_levels": {
                "skill1": int(((row.get("skill_levels") or {}).get("skill1")) or 0),
                "skill2": int(((row.get("skill_levels") or {}).get("skill2")) or 0),
                "skill3": int(((row.get("skill_levels") or {}).get("skill3")) or 0),
            },
            "memory_board": {
                "parameter": {"speed": 0, "health": 0, "attack": 0,
                              "defense": 0},
                "skills": {"skill0": "", "skill1": "", "skill2": "",
                           "skill3": "", "leader": ""},
                "skill_release_count": {"skill0": 0, "skill1": 0, "skill2": 0,
                                        "skill3": 0, "leader": 0},
                "inherences": {"inherence1": "", "inherence2": "",
                               "inherence3": "", "inherence4": ""},
                "unlock": False, "complete": False,
            },
            "spirit_board": {
                "parameter": {}, "pvp_active_skills": {},
                "pvp_active_skill_release_count": {}, "pvp_passive_skills": {},
                "pvp_passive_skill_release_count": {}, "pvp_inherences": {},
                "parameter_cap": {}, "progress": 0, "unlock": False,
                "complete": False,
            },
            "time": {"create": 0, "update": 0},
        }

    # =====================================================================
    # MEDIA  (MenuType.MEDIA -> MediaListWindow)
    # =====================================================================

    def user_media(state, data):
        """UserMediaResponseDto { media: [{media_id, time}] }

        RECOVERED from the `media` master (1 row: media_notice_version).
        MediaListWindow then calls mediaMark on what the user opened.
        """
        media = [{"media_id": r.get("media_id") or "", "time": 0}
                 for r in _data(cfg(), "media") if r.get("media_id")]
        return {"media": media}

    def media_mark(state, data):
        """MediaMarkResponseDto { success }"""
        return {"success": True}

    # =====================================================================
    # EXCHANGE  (MenuType.EXCHANGE -> ExchangeTopDisplay -> ExchangeItemDisplay)
    #
    # ExchangeTopDisplay is only a category chooser; the list itself is
    # ExchangeItemDisplayBase, which reads exchangeGetCurrentItemList (already
    # served) and, per row, exchangeGetItemList + exchangeExecute.
    # =====================================================================

    def exchange_get_item_list(state, data):
        """ExchangeGetItemListResponseDto { list: [{exchange_item_id, stock,
        monthly_stock, daily_stock, materials[], already_has}] }

        RECOVERED from the `exchange` master, whose single row
        (exchange_cmn) carries `exchange_items`; the request names the exchange.
        """
        want = (data or {}).get("exchange_id") if isinstance(data, dict) else None
        out = []
        for ex in _data(cfg(), "exchange"):
            if want and ex.get("exchange_id") != want:
                continue
            for item in ex.get("exchange_items") or []:
                if not isinstance(item, dict):
                    continue
                out.append({
                    "exchange_item_id": item.get("exchange_item_id") or "",
                    "stock": int(item.get("stock") or 0),
                    "monthly_stock": int(item.get("monthly_stock") or 0),
                    "daily_stock": int(item.get("daily_stock") or 0),
                    "materials": [{
                        "exchange_material_id":
                            m.get("exchange_material_id") or "",
                        "quantity": int(m.get("quantity") or 0),
                        "stock": int(m.get("stock") or 0),
                        "consumption_type": m.get("consumption_type") or 0,
                        "type": m.get("type") or 0,
                        "item_id": m.get("item_id") or "",
                        "key_item_id": m.get("key_item_id") or "",
                    } for m in (item.get("materials") or [])
                        if isinstance(m, dict)],
                    "already_has": bool(item.get("already_has") or False),
                })
        log("exchangeGetItemList(%r): %d rows" % (want, len(out)))
        return {"list": out}

    def exchange_execute(state, data):
        """ExchangeExecuteResponseDto { success, rewards, consumptions,
        new_dresses, new_characters, is_upper_limit, link, festival_cards }

        The exchange stock lives in the master table and is not decremented;
        nothing is granted, but every array/object the result popup reads is
        present and non-null.
        """
        req = data if isinstance(data, dict) else {}
        log("exchangeExecute: %s/%s x%s (no rewards granted)"
            % (req.get("exchange_id"), req.get("exchange_item_id"),
               req.get("amount")))
        return {
            "success": True,
            "rewards": _reward(),
            "consumptions": _consumptions(),
            "new_dresses": [],
            "new_characters": [],
            "is_upper_limit": False,
            "link": {"type": 0, "item_id": "", "furniture_id": "",
                     "has_floors": False},
            "festival_cards": [],
        }

    # =====================================================================
    # BOX GACHA  (MenuType.PERMANENT_BOX_GACHA -> BoxGachaDisplay)
    # =====================================================================

    def boxgacha_list(state, data):
        """BoxgachaListResponseDto { list: [...] }

        No box-gacha master was recovered, so the list is empty; the DTO has no
        scalar the screen needs before it can render an empty state.
        """
        return {"list": []}

    def boxgacha_get(state, data):
        """BoxgachaGetResponseDto - one box's prize table.

        BUILT empty: prize_list/display are arrays and a zeroed box is a valid
        "nothing to draw" state.  Every scalar is present so the screen's header
        (image_path, term, draw_limit, consumption) renders instead of throwing.
        """
        return {
            "box_gacha_group_id":
                (data or {}).get("box_gacha_group_id") or ""
                if isinstance(data, dict) else "",
            "current_box_gacha_id": "",
            "draw_limit": 0,
            "image_path": "",
            "is_next": False,
            "is_reset": False,
            "num_of_gacha": 0,
            "current_gacha_index": 0,
            "term": {"start": 0, "end": 0},
            "prize_list": [],
            "consumption": {"type": 0, "exchange_material_id": "",
                            "quantity": 0, "possession_count": 0,
                            "consumption_display_name": ""},
            "display": [],
            "background_resource_id": "",
            "disable_reset": False,
            "header_banner_image_path": "",
            "link": {"exchange_id": "", "gacha_series_id": "", "event_id": ""},
        }

    def boxgacha_get_appearance_list(state, data):
        """BoxgachaGetAppearanceListResponseDto { list, disable_reset }"""
        return {"list": [], "disable_reset": False}

    def boxgacha_draw(state, data):
        """BoxgachaDrawResponseDto { is_empty, is_next, rewards, gift,
        changed_rewards[], consumptions, new_dresses[], new_characters[] }

        No prize table exists, so the draw reports an empty box rather than
        inventing cards.  gacha_handlers owns the *normal* gacha; this is the
        separate permanent box gacha.
        """
        req = data if isinstance(data, dict) else {}
        log("boxgachaDraw %r x%s (empty box)"
            % (req.get("box_gacha_id"), req.get("draw_count")))
        return {
            "is_empty": True,
            "is_next": False,
            "rewards": _reward(),
            "gift": _reward(),
            "changed_rewards": [],
            "consumptions": _consumptions(),
            "new_dresses": [],
            "new_characters": [],
        }

    def boxgacha_proceed(state, data):
        """BoxgachaProceedResponseDto { success }"""
        return {"success": True}

    def _event_mission_group(eid):
        """event_id -> 该活动的 mission_event_id。

        ★ 2026-11-05 用户报「活动界面进不去」：eventGet 原来把
          mission_event_id 硬编码成 ""，客户端拿空串找不到任务组，
          活动页直接打不开。这里按「id 相等或 event_id + '_' 前缀」匹配，
          同一活动有多个任务组时取 sequence 最小的那个。
        """
        if not eid:
            return ""
        best = None
        for r in _data(cfg(), "mission_event"):
            mid = str(r.get("mission_event_id") or "")
            if not mid.startswith("eve_"):
                continue
            if mid == eid or mid.startswith(eid + "_"):
                seq = int(r.get("sequence") or 0)
                if best is None or seq < best[0]:
                    best = (seq, mid)
        return best[1] if best else ""

    def _event_start_ms(eid):
        """eve_YYMM_NN -> 该月 1 日 00:00 JST 的毫秒时间戳。

        EventTermInfo.start 是 ulong 毫秒，会直接印在活动页顶部
        （「2020/11/01 00:00 ~ …」）。以前一直回 0，客户端就把它当
        1970/01/01 09:00 显示。end/close 仍然回大数（见下面的注释），
        否则 IsFinished/IsClosed 会把活动判成已结束、按钮全灰。
        """
        import re as _re
        import datetime as _dt
        m = _re.match(r"^eve_(\d{2})(\d{2})_", str(eid or ""))
        if not m:
            return 0
        yy, mm = int(m.group(1)), int(m.group(2))
        if not 1 <= mm <= 12:
            return 0
        try:
            jst = _dt.timezone(_dt.timedelta(hours=9))
            return int(_dt.datetime(2000 + yy, mm, 1,
                                    tzinfo=jst).timestamp() * 1000)
        except Exception:
            return 0

    def event_get(state, data):
        """EventGetResponseDto - the box-gacha screen links to an event.

        RECOVERED event_id/name from the `eventList` master (5 rows); everything
        an event *detail* screen reads (key visuals, promotion texts, exchange
        list, score rewards) was never captured, so those come back as the
        correct empty containers rather than `{}`.
        """
        want = (data or {}).get("event_id") if isinstance(data, dict) else None
        import json as _json
        for row in _wrap(cfg(), "eventList").get("list") or []:
            if want and row.get("event_id") != want:
                continue
            # 从 event_assets.json 取 logo / 背景 / BGM。
            # 该文件由 _build_event_assets.py 从 D:\agdc\ag\db_rev0.json 生成。
            _assets = {}
            try:
                _assets = (_json.load(open(
                    os.path.join(_HERE, "event_assets.json"), encoding="utf-8"))
                    .get(row.get("event_id") or "", {}) or {})
            except Exception:
                pass
            _bgs = _assets.get("backgrounds") or []
            _bgms = _assets.get("bgm") or []
            # ★ 2026-11-07 用户指出「有些的背景应该不是这样的」：
            #   event_assets.backgrounds 里混着两类资源 ——
            #     img_bg_ui-eve-XXXX_XX  活动专属的「全屏场景背景」
            #     img_eve_XXXX_XX_key    活动横幅（中间那张 key visual）
            #   而 area 表的 background 是「关卡列表里那一行的小图」，
            #   铺满整屏会糊；而且有些活动在 area 表里配的还是别的活动的图
            #   （eve_1811_03 配成 1609_01、eve_2001_03 配成 1807_02、
            #    eve_1902_01 是 bg_1902_piroti_bersp154）。
            #   所以：全屏背景优先取 img_bg_ui*；没有专属背景时才退回
            #   area.background（eve_2006_01 / eve_2011_01 属于这种）。
            _kv = list(_assets.get("key_visuals") or [])
            if not _kv:
                _kv = [n for n in _bgs if "_key" in str(n)]
            if not _kv:
                # 兜底：key_visuals 绝不能为空，否则 StartKeyVisualLoad 的
                # WaitUntil 永远等不到回调，整页黑屏。
                _kv = list(_bgs)
            # ★ 先信 event_assets.json（它已经按 octo 资源库重建过，
            #   每个活动配的是自己的图）；只有那里空着才回退 area 表。
            #   反过来做会把 eve_1908_03 这种「自己的列表图」又覆盖成
            #   area 表里配错的别人的图。
            _bg_ui = [n for n in _bgs if str(n).startswith("img_bg_ui")]
            _area_bg = _bg_ui[0] if _bg_ui else (_bgs[0] if _bgs else "")
            if not _area_bg:
                for _a in _data(cfg(), "area"):
                    if isinstance(_a, dict) and \
                            _a.get("area_id") == (row.get("area_id") or ""):
                        _area_bg = _a.get("background") or ""
                        break
            # ★ 2026-11-07 补齐兑换所：exchange 表里活动兑换是按复刻编号
            #   re_YYMM_NN 存的（对应 eve_YYMM_NN 的复刻），按它取商品，
            #   再把 consumptions 展平成 EventGetExchangeListResponseData
            #   要的 materials 数组。
            _ex_list = []
            _rid = "re_" + str(row.get("event_id") or "").replace("eve_", "")
            for _ex in _data(cfg(), "exchange"):
                if not isinstance(_ex, dict):
                    continue
                if (_ex.get("detail") or {}).get("area_id") != _rid:
                    continue
                for _it in _ex.get("exchange_items") or []:
                    if not isinstance(_it, dict):
                        continue
                    _mats = []
                    _cons = _it.get("consumptions") or {}
                    for _c in (_cons.get("item") or []):
                        _mats.append({
                            "exchange_material_id": str(_c.get("item_id") or ""),
                            "quantity": int(_c.get("quantity") or 0),
                            "stock": int(_c.get("stock") or 0),
                        })
                    for _c in (_cons.get("exchange_material") or []):
                        _mats.append({
                            "exchange_material_id": str(
                                _c.get("exchange_material_id") or ""),
                            "quantity": int(_c.get("quantity") or 0),
                            "stock": int(_c.get("stock") or 0),
                        })
                    _ex_list.append({
                        "exchange_item_id": str(_it.get("exchange_item_id") or ""),
                        "stock": int(_it.get("stock") or 0),
                        "monthly_stock": 0,
                        "daily_stock": 0,
                        "materials": _mats,
                    })
            # ★ 2026-11-07 活动简介：mission_event.message.before 是官方给
            #   每个活动写的一句话介绍（例：「玲解开的谜题，是恐怖开始的信号。」）。
            #   EventGetResponseDto.promotion_texts 每项是 { text, start, end }，
            #   客户端会把它显示在活动页的宣传条上。
            _promo = []
            _g = _event_mission_group(row.get("event_id") or "")
            if _g:
                for _mer in _data(cfg(), "mission_event"):
                    if not isinstance(_mer, dict):
                        continue
                    if str(_mer.get("mission_event_id") or "") != _g:
                        continue
                    _t = str((_mer.get("message") or {}).get("before") or "").strip()
                    if _t:
                        _promo = [{"text": _t,
                                   "start": 1767193200000,
                                   "end": 1798729199000}]
                    break
            return {
                "event_id": row.get("event_id") or "",
                "event_type": 0, "name": row.get("name") or "",
                # ★ 2026-11-07 用户要求「时间和进行任务都把时间调整一下」：
                #   活动期统一成 2026-01-01 00:00 ~ 2026-12-31 23:59（JST），
                #   当前就在区间内，客户端顶部会显示
                #   「01/01 00:00 ~ 12/31 23:59」，不再是 1970 或 2100。
                #   end/close 必须是未来时间，否则 IsFinished/IsClosed 判死。
                "term": {"start": 1767193200000,
                         "end": 1798729199000, "close": 1798729199000},
                # area_id 必须回真实值，否则 EventSettingDisplay 选完活动
                # 找不到任何关卡（0x17E3E28 SelectArea 会拿到空串）。
                "area_id": row.get("area_id") or "",
                "exploration_area_id": row.get("exploration_area_id") or "",
                "logo_resource_id": (row.get("logo_resource_id")
                                     or _assets.get("logo") or ""),
                # ★ 2026-11-07 活动页黑屏根因：EventTopScrollController.
                #   StartKeyVisualLoad 会 WaitUntil(kvfinish)，而 kvfinish 只由
                #   TextureAssetLoader 的加载回调置 true。key_visuals 为空数组时
                #   根本没有加载任务 → 回调永不触发 → 协程死等 → 整页黑屏且
                #   返回键失效。这里必须回至少一张图，用活动 key visual。
                "key_visuals": _kv,
                "background": _area_bg,
                "particle": "",
                "bgm": _bgms[0] if _bgms else "",
                "promotion_texts": _promo, "help_path": "",
                "how_to_ids": [], "hints_and_tips_ids": [],
                "mission_event_id": _event_mission_group(row.get("event_id") or ""),
                "exchange_list": _ex_list,
                "box_gacha": {"box_gacha_group_id": "",
                              "material": {"exchange_material_id": "",
                                           "quantity": 0,
                                           "possession_count": 0}},
                "score_reward": {"score": 0, "reward_list": []},
                "card_promotion": {"card_id": "", "user_card_id": "",
                                   "text": "", "transition": 0},
                "event_abilities": [], "is_collaboration": False,
                "rank": 0, "rank_max_display_count": 0,
            }
        return {
            "event_id": want or "", "event_type": 0, "name": "",
            # close 必须是大数：EventTermInfo.IsClosed() @0x1B1BEFC 是
            # `close < now`，close=0 会恒判「已结束」。
            "term": {"start": 1767193200000,
                     "end": 1798729199000, "close": 1798729199000},
            "area_id": "", "exploration_area_id": "", "logo_resource_id": "",
            "key_visuals": [], "background": "", "particle": "", "bgm": "",
            "promotion_texts": [], "help_path": "", "how_to_ids": [],
            "hints_and_tips_ids": [], "mission_event_id": "",
            "exchange_list": [],
            "box_gacha": {"box_gacha_group_id": "",
                          "material": {"exchange_material_id": "", "quantity": 0,
                                       "possession_count": 0}},
            "score_reward": {"score": 0, "reward_list": []},
            "card_promotion": {"card_id": "", "user_card_id": "", "text": "",
                               "transition": 0},
            "event_abilities": [], "is_collaboration": False, "rank": 0,
            "rank_max_display_count": 0,
        }

    def event_get_event_ability(state, data):
        """EventGetEventAbilityResponseDto (dump.cs 9815)。

        客户端 EventStatus 更新链：
            UpdateEventStatus(eventGet, eventGetEventAbility, missionList)
        `sub_effects` 是数组 —— 回 `{}` 时它是 null，客户端遍历直接 NRE，
        活动页就进不去。这里始终给合法空容器。
        """
        return {
            "event_ability_id": "",
            "sub_effects": [],
            "step": 0,
            "time": {"create": 0, "update": 0, "received": 0},
        }

    # =====================================================================
    # FESTIVAL  (紅白戦 / 大奖赛)
    #
    # ★★★ 2026-11-07 用户报「活动任务的大奖赛开场点不开」。
    #
    #   根因：master 的 festivalList 只有一条
    #       festival_id = fes_local_01
    #       name       = 「2019年10月 大奖赛开场 · 纺 × 樱子」
    #   而 festivalGet **从来没有 handler**，一直落到 empty_responses.json
    #   里的 DTO 空桩 —— festival_id=""、name=""、term 全 0、
    #   mission_event_id=""、festival_teams=[]。
    #
    #   客户端拿到 festival_id 为空就认为「这个大会不存在」，页面根本不打开：
    #   实测日志里点「大奖赛开场」时**唯一的请求就是 festivalGet**，之后
    #   一个 /api 都不发 —— 这就是用户看到的「点不开」。空桩的字段形状没
    #   问题（DTO 能解析），坏的是**内容全是空串/0**。
    # =====================================================================

    def festival_get(state, data):
        """FestivalGetResponseDto (dump.cs 9946) —— 大会首页。

        按客户端请求的 festival_id 回真实数据：id / name 从 master 的
        festivalList 取，term 用 2026 全年（和 eventList / mission_event /
        pvpGetGp 的下发区间一致）。
        """
        fid = ""
        if isinstance(data, dict):
            fid = str(data.get("festival_id") or "")
        _fl = ((cfg().get("festivalList") or {}).get("list") or [])
        row = next((x for x in _fl
                    if isinstance(x, dict) and str(x.get("festival_id")) == fid),
                   None)
        if row is None:
            row = _fl[0] if _fl else {}
            fid = str(row.get("festival_id") or fid or "fes_local_01")
        log("festivalGet festival=%s -> %s" % (fid, row.get("name")))
        # 素材实测都在 Octo 缓存里，/banner/0000/... 全部 HTTP 200：
        #   img_ui_fes_event_logo   59318 B  ← 大会 logo（这里当 key_visual）
        #   img_bg_ui_eve_fes_00   396518 B  ← 大会背景
        return {
            "festival_id": fid,
            "name": str(row.get("name") or ""),
            "term": {"start": 1767193200000, "end": 1798729199000,
                     "aggr_comp": 1798729199000, "close": 1798729199000},
            "key_visual": "banner/0000/img_ui_fes_event_logo",
            "help_path": "",
            "how_to_play_list": [],
            "hints_and_tips_ids": [],
            # 紅白戦任务组：fes_local_01 的 start_story_data_id 是
            # fes_1910_03_01，对应 1910 期，任务组取 fes_mission_1910_02
            # （54 条任务，master 里存在）。
            "mission_event_id": "fes_mission_1910_02",
            "max_battle_count": 5,
            "daily_recovery_battle_count": 1,
            "exchange_list": [],
            "battle_ai_list": [],
            # RewardDto 不能是 {}（否则 rewards 子对象全 null，奖励框解引用
            # 直接 NRE —— 见 _reward 的注释）。阶梯点数递增，客户端按它渲染。
            "event_point_rewards": [
                {"rewards": _reward(), "required_point": 100, "is_special": False},
                {"rewards": _reward(), "required_point": 300, "is_special": False},
                {"rewards": _reward(), "required_point": 600, "is_special": False},
            ],
            "team_rewards": {"win": _reward(), "lose": _reward()},
            "festival_point": 0,
            "max_festival_point": 100000,
            "event_point": 0,
            "festival_level": 1,
            "complete_boost": 0.0,
            "current_battle_ai_id": "",
            "current_level_festival_points": {"min": 0, "max": 1000},
            "remaining_battle_count": 5,
            "win_num": 0,
            "win_rate": 0.0,
            "normal_win_rate": 0.0,
            "rival_win_rate": 0.0,
            "max_rival_required_count": 3,
            "rival_required_count": 3,
            "current_matching_type": 0,
            "rival_end_time": 0,
            "sp_rival_end_time": 0,
            "has_cleared_event_mission": False,
            "exists_drawable_gachas": False,
            "festival_teams": [],
        }

    # =====================================================================
    # MISSION  (MenuType.MISSION -> MissionDisplay, MISSION=58)
    #
    # missionList / missionCheck are already served from master_config; these are
    # the write side MissionDisplay and MissionEventDisplay call on a tap.
    # =====================================================================

    def mission_proceed(state, data):
        """MissionProceedResponseDto { success }

        Progress is real client-side state (mission progress comes back in
        missionList); a private server has no mission runner, so accepting the
        call and answering success keeps the list from re-rendering as an error.
        """
        return {"success": True}

    def mission_mark_event(state, data):
        """MissionMarkEventResponseDto { success }"""
        return {"success": True}

    def mission_provide_rewards(state, data):
        """MissionProvideRewardsResponseDto { total, opened[], new_dresses[],
        new_characters[], new_honors[], is_upper_limit, link }

        Claiming rewards: no mission reward table is trusted here, so nothing is
        granted, but the popup's arrays are all present.
        """
        ids = (data or {}).get("mission_ids") if isinstance(data, dict) else None
        log("missionProvideRewards: %d ids (no rewards granted)" % len(ids or []))
        return {
            "total": 0,
            "opened": [],
            "new_dresses": [],
            "new_characters": [],
            "new_honors": [],
            "is_upper_limit": False,
            "link": {"type": 0, "item_id": "", "furniture_id": "",
                     "has_floors": False},
        }

    def mission_get_receivable_count(state, data):
        """MissionGetReceivableCountResponseDto { receivable_count }"""
        return {"receivable_count": 0}

    # =====================================================================
    # TRAINING  (MenuType.TRAINING -> TrainingTopDisplay, TRAINING_TOP=44)
    #
    # trainingList and userTraining are already served; these are the taps.
    # =====================================================================

    def _training_rows(state):
        """The device's in-progress sessions, writable in place.

        `userTraining` is state (not a master table), so answering these four
        taps has to change it -- otherwise the client re-reads an empty list and
        every training screen stays blank no matter what the response said.
        """
        node = state.get("userTraining")
        if not isinstance(node, dict):
            node = {}
            state["userTraining"] = node
        rows = node.get("training")
        if not isinstance(rows, list):
            rows = []
            node["training"] = rows
        return rows

    def _training_drop(rows, character_id="", training_id=""):
        """Remove sessions matching whichever key was given."""
        def keep(r):
            if not isinstance(r, dict):
                return False
            if character_id and r.get("character_id") == character_id:
                return False
            if training_id and r.get("training_id") == training_id:
                return False
            return True
        rows[:] = [r for r in rows if keep(r)]

    def training_start(state, data):
        """TrainingStartResponseDto { success }

        The response carries nothing but `success`, yet the **state change is
        the whole point**: the training screen and the home timer icon
        (MypageDisplayTraningIcon) both re-read `userTraining`. Answering
        success without recording the session is why nothing ever showed up.

        Request (TrainingStartRequest, dump.cs:486663):
            {training_id, character_id, frame_id}

        `time.start` must be a real timestamp. The old placeholder shipped
        start=0; `_GetShortestTime()` then computed a negative remaining time
        that wrapped around ulong and `TimeSpan.FromMilliseconds` threw
        OverflowException -- that was the black home screen, see
        tools/fix_user_training.py.
        """
        tid = cid = fid = ""
        if isinstance(data, dict):
            tid = data.get("training_id") or ""
            cid = data.get("character_id") or ""
            fid = data.get("frame_id") or ""

        rows = _training_rows(state)
        # One session per character: starting a second one replaces the first.
        _training_drop(rows, character_id=cid)
        rows.append({
            "character_id": cid,
            "frame_id": fid,
            "training_id": tid,
            "time": {"start": _now_ms(), "shortcut": 0},
        })
        return {"success": True}

    def training_cancel(state, data):
        """TrainingCancelResponseDto { success }

        Request carries the session being cancelled (same three keys as start),
        so drop it from the list the client will re-read.
        """
        cid = tid = ""
        if isinstance(data, dict):
            cid = data.get("character_id") or ""
            tid = data.get("training_id") or ""
        _training_drop(_training_rows(state), character_id=cid, training_id=tid)
        return {"success": True}

    def training_shortcut(state, data):
        """TrainingShortcutResponseDto { success, consumptions }

        consumptions is a ConsumptionDto of nine arrays - `{}` would null them
        and the "you need N stamina" dialog throws on the first one it reads.

        Shortcut means "finish it now": move `time.start` back far enough that
        the remaining time is already gone, instead of leaving the timer
        running. Kept as a real timestamp (see training_start for why 0 is
        dangerous).
        """
        cid = tid = ""
        if isinstance(data, dict):
            cid = data.get("character_id") or ""
            tid = data.get("training_id") or ""
        for r in _training_rows(state):
            if not isinstance(r, dict):
                continue
            if cid and r.get("character_id") != cid:
                continue
            if tid and r.get("training_id") != tid:
                continue
            t = r.get("time")
            if not isinstance(t, dict):
                t = {}
                r["time"] = t
            # a full day back is comfortably past any need_time in trainingList
            t["start"] = _now_ms() - 24 * 3600 * 1000
            t["shortcut"] = (t.get("shortcut") or 0) + 1
        return {"success": True, "consumptions": _consumptions()}

    def training_end(state, data):
        """TrainingEndResponseDto { rewards } - RewardDto required.

        Collecting the reward also ends the session, so drop it here -- the
        client re-reads `userTraining` right after.
        """
        cid = tid = ""
        if isinstance(data, dict):
            cid = data.get("character_id") or ""
            tid = data.get("training_id") or ""
        _training_drop(_training_rows(state), character_id=cid, training_id=tid)
        return {"rewards": _reward()}

    # =====================================================================
    # INVITE FRIEND  (MenuType.INVITE_FRIEND -> InvitationDisplay,
    #                 INVITATION=21; on a CBT build this opens a beta popup)
    # =====================================================================

    def invitation_get(state, data):
        """InvitationGetResponseDto { invitation_id, invitation_count, banners[] }"""
        return {"invitation_id": "", "invitation_count": 0, "banners": []}

    def invitation_registration_status(state, data):
        """InvitationGetRegistrationStatusResponseDto { already_registered }"""
        return {"already_registered": False}

    def invitation_register(state, data):
        """InvitationRegisterResponseDto { success }"""
        return {"success": True}

    # =====================================================================
    # SERIAL CODE  (MenuType.SERIAL_CODE -> falls through in the dispatcher,
    #              but SerialCodeDisplay is reachable from the title/mypage)
    # =====================================================================

    def serial_list(state, data):
        """SerialListResponseDto { list: [{serial_id, name, conditions}] }"""
        return {"list": []}

    def serial_register(state, data):
        """SerialRegisterResponseDto { success }

        Real codes were never published for this account, so nothing is granted;
        the input screen checks `success` and shows its own "invalid code" path.
        """
        req = data if isinstance(data, dict) else {}
        log("serialRegister: id=%r code=%r (nothing granted)"
            % (req.get("serial_id"), req.get("serial_code")))
        return {"success": False}

    # =====================================================================
    # DATA TAKEOVER  (MenuType.DATA_TAKEOVER -> MigrationDisplay, MIGRATION=59)
    # =====================================================================

    def check_migration(state, data):
        """CheckMigrationResponseDto { success, idp_connected }

        There is no external identity provider behind this server, so the
        takeover screen correctly reports "not connected" instead of erroring.
        """
        return {"success": True, "idp_connected": False}

    def user_reset(state, data):
        """UserResetResponseDto { success }

        Deliberately does NOT wipe the overlay - the account here is a rescued
        save and losing it would be worse than refusing.  The screen closes.
        """
        log("userReset requested (ignored: the overlay is a rescued account)")
        return {"success": True}

    # =====================================================================
    # PROFILE edits  (MenuType.PROFILE -> profile display, MY_PROFILE=16)
    # profileGet / honorSet already exist; these are the edit dialogs.
    # =====================================================================

    def _mirror_userbase(state, **fields):
        """把改动写回 userBase（个人资料保存的唯一落点）。

        ★ 这里原来写着
              rows = ub.get("data")
              if isinstance(rows, list) and rows: rows[0][k] = v
        但 userBase 在服务端是**扁平的**对象：

            {"user_id":..., "parrot_user_id":..., "name":"キャプテン",
             "birthday":"1976-01-01", "rank":160, ..., "captain_birthday":{"month":1,"date":1}}

        没有 "data" 那一层（对比 userCharacter 才是 {"characters":[...]}）。
        于是 ub.get("data") 恒为 None，整段 if 从不执行 —— 改名 / 改签名 /
        设生日全都「返回 success 但什么都没存」，界面上看着保存成功、重进就复原。
        """
        ub = state.get("userBase")
        if not isinstance(ub, dict):
            src = cfg().get("userBase")
            if isinstance(src, dict):
                import json as _json
                state["userBase"] = ub = _json.loads(_json.dumps(src))
        if isinstance(ub, dict):
            for k, v in fields.items():
                ub[k] = v
            # ★ 同步到**独立资料区**（profiles.json）—— 联机时别人读的是那份，
            #   不读这里的存档。漏了这一步，「自己改的」和「别人看到的」就会不一致。
            try:
                import main as _m
                _m._sync_profile(ub)
            except Exception as exc:
                print(f"[menu] 同步资料区失败: {exc!r}", flush=True)

    def user_change_name(state, data):
        """UserChangeNameResponseDto { success } - echoed into userBase"""
        name = (data or {}).get("name") if isinstance(data, dict) else None
        if isinstance(name, str):
            _mirror_userbase(state, name=name)
        return {"success": True}

    def _default_dresses(cfg, cid):
        """给新角色挑 BODY/HAIR/FACE 三件默认服（master dress 表）。"""
        rows = _data(cfg, "dress")
        ids = [r.get("dress_id") for r in rows
               if isinstance(r, dict) and r.get("character_id") == cid
               and r.get("dress_id")]

        def pick(name):
            return name if name in ids else ""

        body = pick(cid + "_01_red_001") or pick(cid + "_00_cmn_01")
        if not body:
            body = next((i for i in ids if i.startswith(cid + "_")
                         and "_hair" not in i and "_face" not in i), "")
        hair = pick(cid + "_hair_001") or next(
            (i for i in ids if i.startswith(cid + "_hair")), "")
        face = pick(cid + "_face_01") or next(
            (i for i in ids if i.startswith(cid + "_face")), "")
        return [{"dress_type": "BODY", "dress_id": body},
                {"dress_type": "HAIR", "dress_id": hair},
                {"dress_type": "FACE", "dress_id": face}]

    _INITIAL_CARD_IDS = ["wak_01_black_001", "sio_01_green_001", "non_01_blue_001",
                         "myu_01_white_001", "tih_01_black_001", "tum_01_black_001"]

    def _new_card_row(cid):
        import uuid as _uuid
        now = int(time.time() * 1000)
        zero = {"speed": 0, "health": 0, "attack": 0, "defense": 0}
        return {
            "user_card_id": str(_uuid.uuid4()),
            "card_id": cid,
            "exp": 0, "level": 1, "phase": 0, "locked": False,
            "skill_levels": {"skill1": 0, "skill2": 0, "skill3": 0},
            "memory_board": {
                "parameter": dict(zero), "skills": None,
                "skill_release_count": None,
                "inherences": {"inherence1": "", "inherence2": "",
                               "inherence3": "", "inherence4": ""},
                "time": {"reset": 0},
            },
            "spirit_board": {
                "parameter": dict(zero),
                "pvp_active_skills": {"skill0": "", "skill1": "", "skill2": "", "skill3": ""},
                "pvp_active_skill_release_count": {"skill0": 0, "skill1": 0, "skill2": 0, "skill3": 0},
                "pvp_passive_skills": {"skill1": "", "skill2": ""},
                "pvp_passive_skill_release_count": {"skill1": 0, "skill2": 0},
                "pvp_inherences": {"inherence1": "", "inherence2": "",
                                   "inherence3": "", "inherence4": ""},
                "parameter_cap": {"speed": 0, "critical_rate": 0,
                                  "agility": 0, "accuracy": 0},
            },
            "time": {"create": now, "update": now},
        }

    def _grant_initial_cards(state):
        """教程发放 6 张初始 1★ 卡（玩家已有的跳过），返回新加的 card_id。"""
        uc = state.get("userCard")
        if not isinstance(uc, dict):
            uc = {"limit": 50, "cards": []}
            state["userCard"] = uc
        cards = uc.get("cards")
        if not isinstance(cards, list):
            cards = []
            uc["cards"] = cards
        have = {c.get("card_id") for c in cards if isinstance(c, dict)}
        added = []
        for cid in _INITIAL_CARD_IDS:
            if cid in have:
                continue
            cards.append(_new_card_row(cid))
            added.append(cid)
        return added

    def tutorial_proceed(state, data):
        """TutorialProceedResponseDto —— 教程推进；**新号改名也走这里**。

        ★★★ 2026-10-31：这个 handler **一直不存在**。模板存档把
          `userBase.tutorial` 里每一条都设成 `is_cleared: True`，正是为了
          绕开它 —— 教程一旦真的开始，客户端调 tutorialProceed 拿到空桩，
          success 默认 false，流程就卡住了。

          用户要求「新设备注册时强制弹出更改昵称」：改名正是教程的一步，
          客户端把玩家输入的昵称放在本请求的 `name` 字段里。
          `TutorialProceedRequest`（dump.cs:486772）：
              tutorial_id / step / character_id / name

        DTO（dump.cs:458117）：
            bool success
            RewardDto rewards
            TutorialProceedNewDressesResponseData[]   new_dresses
            TutorialProceedNewCharactersResponseData[] new_characters

        语义（2026-11-01 按反汇编修正）：
          · `step` 是客户端要去的**目标 step**（TutorialProceedCroutine
            0x1957798: `add w2, w23, #1` = 当前 step + 1），服务端**原样存**，
            不要再 +1 —— 多推一步会让客户端跳过中间步骤（实测发 1 存成 2）。
          · `name` 非空就写进 userBase（和 userChangeName 同一条路）
          · neomain 的目标 step 到 7 时置 is_cleared=True。客户端从不写这个
            字段（TutorialProceedResponseDto 没有 user，dump.cs:458117），只能
            服务端维护；不置位的话 ResolveFirstScene(0x19CDFDC) 永远进 TUTORIAL。
        """
        d = data if isinstance(data, dict) else {}
        tid = d.get("tutorial_id") or ""
        try:
            step = int(d.get("step") or 0)
        except (TypeError, ValueError):
            step = 0
        raw_name = d.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        # ★ 2026-11-15 诊断用：记录客户端每次推进的 step，定位教程 8 段流程里
        #   改名（step 5→7）跳步的问题。
        print("[tutorial] proceed id=%r step=%r name=%r char=%r"
              % (tid, step, name, d.get("character_id") or ""), flush=True)

        if name:
            _mirror_userbase(state, name=name)
            print("[tutorial] %s 改名 -> %r" % (tid or "?", name), flush=True)

        # ★ 2026-11-01 用户要求「获取角色，角色会改变」。
        #   教程 Step1StoryCoroutine 把玩家在选角界面选的角色放进
        #   tutorialProceed.character_id（TutorialProceedRequest dump.cs:486772）。
        #   服务端原来忽略这个字段，userCharacter 永远是模板那 23 个（或零资源档
        #   的 0 个），客户端也就不会播「新角色获取」。
        char_id = d.get("character_id") or ""
        new_characters = []
        if char_id:
            uc = state.get("userCharacter")
            if not isinstance(uc, dict):
                uc = {"characters": []}
                state["userCharacter"] = uc
            chars = uc.get("characters")
            if not isinstance(chars, list):
                chars = []
                uc["characters"] = chars
            if not any(isinstance(c, dict) and c.get("character_id") == char_id
                       for c in chars):
                cfg = master_config()
                dress = _default_dresses(cfg, char_id)
                now = int(time.time() * 1000)
                entry = {
                    "character_id": char_id,
                    "feeling": "NORMAL",
                    "is_new": True,
                    "has_new_character_story": False,
                    "has_new_card_story": False,
                    "has_new_dress": True,
                    "intimacy": {"level": 1, "exp": 0, "min": 0, "max": 0},
                    "time": {"create": now, "update": now},
                    "dresses": dress,
                    "photo_dresses": dress,
                    "vr_dresses": dress,
                    "vr_water_dresses": dress,
                    "refle_dresses": dress,
                    "vr_sleep_dresses": dress,
                    "fitness_dresses": dress,
                    "battle_dresses": dress,
                    "ar_dresses": dress,
                    "sub_card_count": 3,
                    "weapon_effect": {"value_type": "RATE", "value": 20},
                    "partner_pt": 0,
                    "operator_pt": 0,
                    "is_operator": False,
                }
                chars.append(entry)
                ud = state.get("userDress")
                if not isinstance(ud, dict):
                    ud = {"dresses": []}
                    state["userDress"] = ud
                ds = ud.get("dresses")
                if not isinstance(ds, list):
                    ds = []
                    ud["dresses"] = ds
                seen = {x.get("dress_id") for x in ds if isinstance(x, dict)}
                for row in dress:
                    did = row.get("dress_id")
                    if did and did not in seen:
                        ds.append({"dress_id": did, "time": {"create": now},
                                   "is_favorite": False})
                        seen.add(did)
                new_characters.append({"character_id": char_id})
                print("[tutorial] 获取角色 %s -> userCharacter %d 人、userDress %d 件"
                      % (char_id, len(chars), len(ds)), flush=True)

        cleared_now = False
        if tid:
            ub = state.get("userBase") if isinstance(state, dict) else None
            if not isinstance(ub, dict):
                ub = {}
                state["userBase"] = ub
            rows = ub.get("tutorial")
            if not isinstance(rows, list):
                rows = []
                ub["tutorial"] = rows
            hit = None
            for r in rows:
                if isinstance(r, dict) and r.get("tutorial_id") == tid:
                    hit = r
                    break
            if hit is None:
                hit = {"tutorial_id": tid, "step": 0, "is_cleared": False}
                rows.append(hit)
            try:
                cur = int(hit.get("step") or 0)
            except (TypeError, ValueError):
                cur = 0
            hit["step"] = max(cur, step)
            # ★★★ 2026-11-16 用户拍板「把教程修改的东西全部不要 / 不需要调用训练，
            #   正常按顺序播放就可以了」：回退成最初（2026-11-13）的判定 ——
            #   neomain 进度到 7 就是教程通过，不检查 training_main、
            #   也不再自动给 training_sub / vr_dressing 置 is_cleared。
            if tid == "neomain" and hit["step"] >= 7 and not hit.get("is_cleared"):
                hit["is_cleared"] = True
                cleared_now = True
                print("[tutorial] neomain 完成 -> is_cleared=True", flush=True)

        import battle_quest as _bq
        cfg = master_config()
        reward = _bq._empty_reward(cfg)
        # ★ 2026-11-03 用户要求补齐缺口：教程流程真正发放 6 张初始 1★ 卡。
        #   原来只靠手写存档，教程流程本身不发卡；这里在第一次 tutorialProceed
        #   时补进 userCard，并通过 rewards.normal.card 让客户端播「获得卡片」。
        granted = _grant_initial_cards(state)
        if granted:
            normal = reward.get("normal")
            if not isinstance(normal, dict):
                normal = {}
                reward["normal"] = normal
            normal["card"] = [{
                "card_id": cid, "quantity": 1, "level": 1, "skill_level": 0,
                "spirit_board_memories": [], "probability": 100.0,
            } for cid in granted]
            print("[tutorial] 发放初始卡 -> %s" % (granted,), flush=True)
        # ★ 2026-11-01 用户要求「获取资源资源也会改变」。
        #   教程完成那一次发一笔石英，并写回 userQuartz / userQuartzAll。
        #   ★ 1500 是自定值（客户端没有教程奖励的主数据），要改只改这个数。
        if cleared_now:
            qty = 1500
            normal = reward.get("normal")
            if not isinstance(normal, dict):
                normal = {}
                reward["normal"] = normal
            normal["quartz"] = [{
                "quantity": qty,
                "description": "教程奖励",
                "probability": 100.0,
            }]
            uq = state.get("userQuartz")
            if not isinstance(uq, dict):
                uq = {"paid": 0, "earned": 0}
            uq["earned"] = int(uq.get("earned") or 0) + qty
            state["userQuartz"] = uq
            uq_all = state.get("userQuartzAll")
            if isinstance(uq_all, dict):
                for v in uq_all.values():
                    if isinstance(v, dict):
                        v["earned"] = int(v.get("earned") or 0) + qty
            print("[tutorial] 教程完成奖励 quartz=%d -> userQuartz %r"
                  % (qty, uq), flush=True)

        return {
            "success": True,
            "rewards": reward,
            "new_dresses": [],
            "new_characters": new_characters,
        }

    def tutorial_story_start(state, data):
        """TutorialStoryStartResponseDto { content } —— 教程剧情脚本文本。

        ★★★ 2026-10-31 用户报「黑屏了」。反汇编链：

            HomeTutorialManager.TotorialStoryStartCoroutine.MoveNext (0x19572E8)
              → TutorialStoryStartConnection  (POST tutorialStoryStart)
              → dto.content                    (TutorialStoryStartResponseDto 偏移 0x10)
              → ScriptDisplayParameter.ScriptText (0x1ABBA90 .ctor 写入偏移 0x18)
              → HomeSceneManager.SwitchDisplayBlack(0x13, param)
              → Engine.LoadScript → Parser.Parse → List<AbstractCommand>

        **返回空串不行**（试过，还是黑屏）：Engine.Execute 的 MoveNext
        (0x2161638) 在 `commands.Count == 0` 时直接 `b.ge` 返回，
        根本不调用 End()(0x21611E0)，onScriptEnd 永不触发 → 停在黑屏。

        所以必须给一份**真实脚本**。剧本库在 offline_stories.json
        （36 MB，3090 条），格式是每行一条 `[命令 参数=值 ...]`，例如：

            [fadeout time=0]
            [bg src=img_bg_captainroom_nig]
            [fadein]
            [message name={user} color=#a1a1a1 text=……。]

        用户指示「调用主线剧情第一章第一话」→ 直接下发 main_01_01。
        首次读取 36 MB 有点慢，用模块级缓存兜住。
        """
        d = data if isinstance(data, dict) else {}
        key = d.get("tutorial_id") or ""
        print("[tutorial] storyStart tutorial_id=%r sequence=%r"
              % (key, d.get("sequence")), flush=True)

        import json
        import os
        import threading

        global _STORY_CACHE
        if _STORY_CACHE is None:
            with _STORY_LOCK:
                if _STORY_CACHE is None:
                    p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "offline_stories.json")
                    try:
                        _STORY_CACHE = json.load(open(p, encoding="utf-8"))
                        print("[tutorial] 剧本库已加载 %d 条" % len(_STORY_CACHE),
                              flush=True)
                    except Exception as exc:
                        print("[tutorial] 剧本库加载失败: %r" % (exc,), flush=True)
                        _STORY_CACHE = {}

        # ★★★ 2026-10-31 用户问「主线的正常流程是怎么样的，能把开头的按顺序塞进去吗」。
        #   答：教程**不用主线**。offline_stories.json 里有 6 段教程专用剧本
        #   tuto_00_00 ~ tuto_00_05，这才是原本要下发的：
        #       tuto_00_00  开场「血の掟は月への覚醒」       2474 字符
        #       tuto_00_01  若菜登场                        6519 字符
        #       tuto_00_02  メロ登场                        1496 字符
        #       tuto_00_03  日常                            1934 字符
        #       tuto_00_04  队长室「さあ、書いてメロ」← 改名前的剧情  1490 字符
        #       tuto_00_05  ラウンジ                         718 字符
        #   客户端请求里 sequence 恒为 0（TutorialStoryStartConnection..ctor
        #   0x16F9C34 是 `mov w2, wzr`），所以只能服务端自己记「第几段」。
        #   用 userBase.tutorial_story_index 递增，按顺序下发。
        # ★★★ 2026-11-15 用户拍板的教程剧情顺序（按客户端
        #   TutorialDisplay.PlayTutorial 的 step 分发顺序排列）：
        #     0 序章第一话
        #     1 序章第二话
        #     2 序章第四话（选择队伍界面后，固定美弥花）
        #     3 第九话（战斗教程后）
        #     4 第十话        （cn.52：b__17_0 播完 progress 0→1，黑幕回教程）
        #     5 第十二话 VR   （cn.52：progress 1→2，剧本独立结束→VR 状态随场景重建清除）
        #     6 第17话        （cn.52：progress 2→8，下次 PlayTutorial 走写名字）
        #     7 第18话 + 休息室（写名字 step6 之后）
        #   超出列表的调用一律给过渡剧本，不重复播最后一段。
        #
        # ★ cn.52 客户端补丁把 <Step5StoryCoroutine>b__17_0 (0x1956D84)
        #   改成 b 0x12E00C0 的 cave：读 GetProgress(MAIN) 后按 0→1→2→8
        #   递增，而不是一次设 8。这样第十话/第十二话/第17话各自独立
        #   播完、独立黑幕回教程——VR 剧本结束时的场景重建会把 VR 摄像机
        #   状态清掉，第17话就不会在残留 VR 视角下播放。
        # ★★★ 2026-11-16 用户拍板「把教程修改的东西全部不要 / 不需要调用训练，
        #   正常按顺序播放就可以了」：回退成最初（2026-11-13）的扁平分段表。
        _TUTORIAL_STORIES = ["tuto_00_00", "tuto_00_01", "tuto_00_02",
                             "tuto_00_03", "tuto_00_04", "tuto_00_05"]
        # 最小剧本：content 不能是空串 —— Engine.Execute.MoveNext
        # (0x2161638) 在 commands.Count == 0 时直接返回、End() 不触发，
        # onScriptEnd 永不回调，教程界面黑屏卡死。
        _TUTORIAL_EMPTY = "[fadeout time=0]\n[end]"

        ub = state.get("userBase") if isinstance(state, dict) else None
        if not isinstance(ub, dict):
            ub = {}
            state["userBase"] = ub
        try:
            idx = int(ub.get("tutorial_story_index") or 0)
        except (TypeError, ValueError):
            idx = 0
        if idx < 0:
            idx = 0
        if idx >= len(_TUTORIAL_STORIES):
            idx = len(_TUTORIAL_STORIES) - 1
        key = _TUTORIAL_STORIES[idx]
        content = _STORY_CACHE.get(key) or ""
        # 兜底（用户 2026-11-16 确认保留）：不给空串，避免引擎不触发 End 而黑屏。
        if not content:
            content = _TUTORIAL_EMPTY
        ub["tutorial_story_index"] = idx + 1
        print("[tutorial] storyStart 第 %d 段 -> %s，%d 字符"
              % (idx, key, len(content)), flush=True)
        return {"content": content}

    def gacha_read_tutorial(state, data):
        """GachaReadTutorialResponseDto { success } —— 教程扭蛋「已读」标记。

        ★ 2026-11-03：原来没有 handler，教程里如果走到抽卡步骤会落到空桩。
        这个接口本身不带抽卡结果（DTO 只有 success），真正的卡由流程奖励
        或存档下发，所以这里只需回 success。
        """
        d = data if isinstance(data, dict) else {}
        print("[gacha] gachaReadTutorial series=%r -> success"
              % (d.get("gacha_series_id"),), flush=True)
        return {"success": True}

    def tutorial_asset_list(state, data):
        """TutorialAssetListResponseDto { list: string[] } —— 教程要预加载的角色模型。

        ★★★ 2026-10-31 用户报「卡白屏」。日志里出现了
            -> {"success":true,"tutorialAssetList":{}}
        说明走到了 TutorialDisplay.DownloadCoroutine（_progress == 2 的分支）。

        DownloadCoroutine.MoveNext (0x1D447B4) 拿到 dto.list 后逐个处理：
            0x1C30AA8  CharacterModelSet..ctor()
            0x1C30B1C  CreateModelSetBase(item)     ← item 就是 list 的元素
            0x1C31148  get_Body()    → List.Add
            0x1C31158  get_Hair()    → List.Add
            0x1C31150  get_Face()    → List.Add
            0x1C31160  get_Accessaries() → List.Add
        所以 list 里放的是 **card_id**（如 hin_04_red_155），
        客户端按 card 表拆出 body/hair/face/accessory 再下载。

        数据来源就是 master 的 `tutorial_load` 表（328 行，327 张卡）。
        TutorialAssetListRequest 带 sequence，按它过滤。

        ★★★ 2026-10-31 第二次改错：原本「过滤后为空就退回全部」，
        结果客户端 sequence=None → 下发 327 张卡 → 每张拆 4 个部件
        （body/hair/face/accessaries）→ 上千个资源，下载界面永远下不完。
        `tutorial_load` 里 sequence=0 只有一条空 card_id，说明
        sequence 缺省时的正确回包就是**空列表**。按过滤结果原样返回。
        """
        d = data if isinstance(data, dict) else {}
        seq = d.get("sequence")
        rows = _data(master_config(), "tutorial_load")
        out = []
        if seq is not None:
            try:
                want = int(seq)
            except (TypeError, ValueError):
                want = None
            if want is not None:
                for r in rows:
                    cid = r.get("card_id")
                    if not cid:
                        continue
                    try:
                        if int(r.get("sequence") or 0) == want:
                            out.append(cid)
                    except (TypeError, ValueError):
                        continue
        # ★ 2026-11-05 用户报「4号位模型错位」：教程预加载列表原来只有
        #   tutorial_load 里 2020 年的活动卡，玩家自己队伍 6 张卡的模型
        #   （body/hair/face）不在列表里，客户端缓存被清过的情况下第 4 格
        #   模型就加载不全。这里把出战队伍用到的 card_id 追加进来。
        #
        # ★★★ 2026-11-05 二次修正：第一版追加的是**整个 userCard 卡池**。
        #   新号只有 6 张卡所以没暴露，换成模板存档（1611 张）后
        #   tutorialAssetList 直接返回 1611 张 → 客户端每张拆 4 个部件
        #   （body/hair/face/accessaries）→ 6000+ 资源 → 下载界面永远下不完，
        #   真机表现就是白屏。和 2026-10-31 那次「327 张卡导致卡白屏」同一个坑。
        #   只取当前卡组（DECK1）的 5 张主卡 + 5 张副卡，上限 10 张。
        _ud = state.get("userDeck") or {}
        _want = _ud.get("current") or "DECK1"
        _deck = None
        for _d in (_ud.get("deck") or []):
            if isinstance(_d, dict) and (_d.get("deck_name") or "DECK1") == _want:
                _deck = _d
                break
        if _deck is None and (_ud.get("deck") or []):
            _first = _ud["deck"][0]
            _deck = _first if isinstance(_first, dict) else None
        for _slot in ((_deck or {}).get("cards") or []):
            if not isinstance(_slot, dict):
                continue
            _parts = [_slot.get("main")] + list(_slot.get("sub") or [])
            for _c in _parts:
                cid = (_c or {}).get("card_id") if isinstance(_c, dict) else ""
                if cid and cid not in out:
                    out.append(cid)
        print("[tutorial] assetList sequence=%r -> %d 张卡" % (seq, len(out)),
              flush=True)
        return {"list": out}

    def supporter_list(state, data):
        r"""SupporterListResponseDto { supporters[] } -- 战斗前的支援者列表。

        ★★★ 2026-11-04 用户说明支援者的语义：
          「支援者是可以代替主队伍死亡一名成员后代替参战的其他玩家的贡献的
            卡片队伍」-- 支援者是**其他玩家贡献的完整编成格**（1 main + 副卡），
            主队阵亡一名成员时顶上去。
          「melo 是新手教程中系统提供给玩家的」「melo 是镜像其他玩家的高质量卡」
            -- MELO 不是固定初始卡，而是**从其他玩家存档里挑出来的最高质量那张**。

        所以列表构成：
          1) melo  -- 全服最高质量卡（按 master rarity、再按 level 排序）
          2) 各玩家 -- 各自 userDeck.deck[*].cards[*] 里第一个 main+sub 都齐的格子

        客户端约束（全部反汇编确认）：
          SupporterInfo..ctor 0x15E4960: dto.card / dto.card.main 不能 null。
          BattleSupporterRealCell.UpdateSub 0x173F344: subCards 数量不能超过
            prefab 的 subThumbParents 槽数，否则 ThrowArgumentOutOfRangeException
            把整个列表的 LateUpdate 打断 -> 队伍界面卡死。存档标准编成格是
            1 main + 2 sub，统一裁到 2。
          BattleStartDataBuilder.CreateModelPartsData 0x18836EC 内部 0x1889F60
            把第 2 参数当 **dress_id** 查 dress 表；调用方传进去的正是
            data.main.resource_ids（0x1883164 → 0x1883180 → 0x1883278）。
            所以支援者卡的 resource_ids 必须是 dress_id，不能是 drs_xxx 资源名
            （_fix_res 负责转换）。
          UserCardInfo.get_masterCard 0x1704034 只用 cardId 查静态 master，
            不碰本地 userCard -- 别人的 user_card_id 是安全的。

        性能：一份存档 6.7MB，24 份全解析约 4 秒。按 (路径, mtime, size)
          缓存提取结果，第二次起 < 1 秒。
        """
        d = data if isinstance(data, dict) else {}
        import battle_quest as _bq
        import os as _os
        import glob as _glob
        import json as _json

        cfg = master_config()
        _bq.load_card_params(cfg)
        _bq.load_dresses(cfg)

        state = state if isinstance(state, dict) else {}
        ub = state.get("userBase") or {}
        me_uid = str(ub.get("user_id") or ub.get("userId") or "")

        master_by_id = {c.get("card_id"): c for c in
                        ((cfg.get("card") or {}).get("data") or [])
                        if isinstance(c, dict) and c.get("card_id")}
        # dress 表的 `type` 才是装配顺序：0=BODY / 1=HAIR / 2=FACE / 6=ACCE_*
        _dress_by_id = {r.get("dress_id"): r
                        for r in ((cfg.get("dress") or {}).get("data")) or []
                        if isinstance(r, dict) and r.get("dress_id")}
        _DRESS_ORDER = {0: 0, 1: 1, 2: 2}

        def _supporter(name, uid, rank, card, avg_level):
            return {
                "name": name,
                "user_id": uid,
                "rank": int(rank or 1),
                "honor": {"honor_id": "emb_default_cmn", "vtc_rank": 0},
                "grade_id": "grade_1",
                "average_level": int(avg_level or 1),
                "access": 0,
                "status": 4,          # SupporterStatus.BOT
                "card": card,
                "operator_id": "",
                "partner_skill": {"partner_skill_id": "", "sub_effects": []},
                "is_top_tower_league": False,
                "is_top_tower_league_all": False,
            }

        def _dress_ids(master_row):
            """按 body -> hair -> face -> 配饰 返回 dress_id。

            ★★★ 2026-11-05 用户报「支援者的模型错位」：卡 master 的 dresses
              数组顺序不是装配顺序（1558 张里 653 张第一件是 HAIR）。
              排序看 dress 表的 type：0=BODY / 1=HAIR / 2=FACE。
              卡 master 不带 FACE（1558/1558），补角色默认脸。
            """
            rows = []
            for x in (master_row.get("dresses") or []):
                if not isinstance(x, dict):
                    continue
                did = x.get("dress_id")
                if not did:
                    continue
                _t = (_dress_by_id.get(did) or {}).get("type")
                rows.append((_DRESS_ORDER.get(_t, 3), did))
            rows.sort(key=lambda r: r[0])
            ids = [did for _, did in rows]
            _ch = master_row.get("character_id") or ""

            def _types(xs):
                return [(_dress_by_id.get(i) or {}).get("type") for i in xs]

            # 没有 BODY：卡自身的 card_id 往往就是那条 BODY 的 dress_id
            if 0 not in _types(ids):
                _own = master_row.get("card_id") or ""
                _cands = [_own]
                # ★ 03 系 19 张卡 dresses 为空且 card_id 不在 dress 表，
                #   借同名 04 版本（和 battle_quest._card_parts 一致）。
                _p = _own.split("_")
                if len(_p) >= 4 and _p[1] == "03":
                    _cands.append("%s_04_%s_%s" % (_p[0], _p[2], _p[3]))
                for _cand in _cands:
                    if (_dress_by_id.get(_cand) or {}).get("type") == 0:
                        ids.append(_cand)
                        break
            # 缺 HAIR / FACE 用角色默认补
            for _want, _cands in (
                    (1, ("%s_hair_001" % _ch, "%s_hair_01" % _ch)),
                    (2, ("%s_face_01" % _ch, "%s_face_001" % _ch))):
                if not _ch or _want in _types(ids):
                    continue
                for _cand in _cands:
                    if _cand in _dress_by_id:
                        ids.append(_cand)
                        break
            # 补齐后按装配顺序重排：BODY -> HAIR -> FACE -> 配饰
            ids.sort(key=lambda i: _DRESS_ORDER.get(
                (_dress_by_id.get(i) or {}).get("type"), 3))
            return ids

        def _fix_res(dto):
            """resource_ids 必须填 dress_id（见函数头 CreateModelPartsData 说明）。"""
            m = dto.get("main") or {}
            mrow = master_by_id.get(m.get("card_id")) or {}
            m["resource_ids"] = _dress_ids(mrow) or [m.get("card_id")]
            for s in (dto.get("sub") or []):
                srow = master_by_id.get(s.get("card_id")) or {}
                s["resource_ids"] = _dress_ids(srow) or [s.get("card_id")]
            return dto

        def _card_of_slot(slot, by_ucid):
            main_ref = slot.get("main") if isinstance(slot, dict) else None
            if not isinstance(main_ref, dict):
                return None
            m_owned = by_ucid.get(main_ref.get("user_card_id")) or {}
            m_cid = main_ref.get("card_id") or m_owned.get("card_id")
            m_master = master_by_id.get(m_cid)
            if not m_master:
                return None
            subs = []
            for s in (slot.get("sub") or []):
                if not isinstance(s, dict):
                    continue
                s_owned = by_ucid.get(s.get("user_card_id")) or {}
                s_cid = s.get("card_id") or s_owned.get("card_id")
                s_master = master_by_id.get(s_cid)
                if not s_master:
                    continue
                subs.append(_bq._card_dto(
                    s_owned, s_master,
                    int(s_owned.get("level") or 1),
                    int(s_owned.get("phase") or 0), None))
            if not subs:
                return None
            return _fix_res({
                "main": _bq._card_dto(
                    m_owned, m_master,
                    int(m_owned.get("level") or 1),
                    int(m_owned.get("phase") or 0), None),
                # ★ 2026-11-04 用户问「副卡位不能加到三张吗」—— 实测中。
                #   UpdateSub 0x173F344 的边界是 prefab 的 subThumbParents
                #   槽数；之前 1~5 张都崩、2 张稳，现在试 3 张。
                #   若日志出现 ArgumentOutOfRangeException at UpdateSub，
                #   说明槽数就是 2，立刻回退。
                "sub": subs[:3],
                "skill_ai_id": "",
                "formation": 0,
            })

        def _extract(st):
            """(uid, name, rank, card_dto) / None。"""
            _ub = st.get("userBase") or {}
            _uid = str(_ub.get("user_id") or _ub.get("userId") or "")
            if not _uid:
                return None
            ud = st.get("userDeck") or {}
            decks = ud.get("deck") if isinstance(ud, dict) else None
            uc = (st.get("userCard") or {}).get("cards") or []
            by_ucid = {c.get("user_card_id"): c for c in uc
                       if isinstance(c, dict) and c.get("user_card_id")}
            for dk in (decks or []):
                if not isinstance(dk, dict):
                    continue
                for slot in (dk.get("cards") or []):
                    if not isinstance(slot, dict):
                        continue
                    card = _card_of_slot(slot, by_ucid)
                    if card:
                        return (_uid,
                                str(_ub.get("name") or _ub.get("user_name")
                                    or "Player"),
                                int(_ub.get("rank") or 1),
                                card)
            return None

        _cache = globals().setdefault("_SUPPORTER_CACHE", {})
        _by_uid = globals().setdefault("_SUPPORTER_BY_UID", {})

        # ---- 1) 扫描各玩家存档 ----------------------------------------
        entries = []
        _base = _os.path.join(_HERE, "user_states")
        try:
            for _p in _glob.glob(_os.path.join(_base, "*.json")):
                _fn = _os.path.basename(_p)
                if ".bak" in _fn or ".before" in _fn or _fn.startswith("."):
                    continue
                try:
                    _stt = _os.stat(_p)
                except OSError:
                    continue
                _key = (_p, _stt.st_mtime_ns, _stt.st_size)
                _hit = _cache.get(_key)
                if _hit is None:
                    try:
                        with open(_p, "r", encoding="utf-8") as _f:
                            _st = _json.load(_f)
                    except Exception:
                        continue
                    _hit = _extract(_st) or (None,)
                    _cache[_key] = _hit
                if len(_hit) < 4:
                    continue
                entries.append(_hit)
        except Exception as _exc:
            print("[supporter] 玩家存档扫描失败: %r" % (_exc,), flush=True)

        # ---- 2) melo = 镜像其他玩家的高质量卡 -------------------------
        def _quality(card):
            m = card.get("main") or {}
            mrow = master_by_id.get(m.get("card_id")) or {}
            return (int(mrow.get("rarity") or 0), int(m.get("level") or 0))

        # ★★★ 2026-11-05 用户指出「melo 没有排在教程第一位」：
        #   教程请求 supporterList 时带 is_tutorial_bot=true（另外还有
        #   is_force_bot）。我们一直返回全部玩家存档（25 个），客户端在
        #   教程里选到的可能是一个 skill3 是单体技的支援者
        #   （sio_04_blue_202 / エターナルミッドナイト，battle_target=1），
        #   4 号位阵亡后由他顶替就没有全屏技能，教程 .19「用强力技能收尾」
        #   收不掉最后一个怪 —— 表现就是锁血。
        #   教程请求只返回教程专用的 melo（melo 的 skill3 都是全体攻击）。
        if d.get("is_tutorial_bot") or d.get("is_force_bot"):
            if entries:
                _best = max(entries, key=lambda e: _quality(e[3]))
                _bc = _best[3]
                _by_uid[me_uid] = _bc
                # 教程请求返回的 user_id 是 "melo"，questStart 会原样传回来，
                # 所以缓存必须同时按 "melo" 存一份。
                _by_uid["melo"] = _bc
                _melo = _supporter(
                    "melo", me_uid or "melo", 1, _bc,
                    int((_bc.get("main") or {}).get("level") or 1))
                print("[supporter] 教程请求(is_tutorial_bot=%r, is_force_bot=%r)"
                      " -> 只返回 melo %r"
                      % (d.get("is_tutorial_bot"), d.get("is_force_bot"),
                         (_bc.get("main") or {}).get("card_id")), flush=True)
                return {"supporters": [_melo]}
            return {"supporters": []}

        supporters = []
        seen = set()
        if entries:
            _best = max(entries, key=lambda e: _quality(e[3]))
            _bc = _best[3]
            supporters.append(_supporter(
                "melo", me_uid or "melo", 1, _bc,
                int((_bc.get("main") or {}).get("level") or 1)))
            seen.add(me_uid)
            _by_uid[me_uid] = _bc

        # ---- 3) 各玩家真实编成格 --------------------------------------
        for _uid, _name, _rank, _card in entries:
            if not _uid or _uid in seen:
                continue
            supporters.append(_supporter(
                _name, _uid, _rank, _card,
                int((_card.get("main") or {}).get("level") or 1)))
            seen.add(_uid)
            _by_uid[_uid] = _card

        print("[supporter] supporterList deck=%r tut=%r -> %d 人 (melo=%s)"
              % (d.get("deck_name"), d.get("is_tutorial_bot"),
                 len(supporters),
                 ((entries and max(entries, key=lambda e: _quality(e[3]))[3]
                   .get("main") or {}).get("card_id")) if entries else None),
              flush=True)
        return {"supporters": supporters}

    def user_change_message(state, data):
        """UserChangeMessageResponseDto { success }"""
        msg = (data or {}).get("message") if isinstance(data, dict) else None
        if isinstance(msg, str):
            _mirror_userbase(state, message=msg)
        return {"success": True}

    def user_change_birthday(state, data):
        """UserChangeBirthdayResponseDto { success } —— 设定队长生日。

        ★ 键必须是 captain_birthday，不能是 birthday。userBase 里这两个是不同的东西：

            birthday          "1976-01-01"        玩家**自己**的生日（字符串）
            captain_birthday  {month:1, date:1}   队长生日（对象，dump.cs:459070）

        原来写 birthday=bd，就算 _mirror_userbase 修好了也只会覆盖玩家自己的生日，
        队长生日纹丝不动 —— 生日剧情(StoryStartCaptainBirthday)照旧不触发。

        请求给的是字符串，userBase 要的是对象；格式没有字面量可核对，
        按 YYYY-MM-DD / MM-DD / MM/DD / MMDD 宽松解析，
        解析不出来就原样存字符串（宁可存个看不懂的，也不要写成 0 月 0 日）。
        """
        import re as _re
        bd = (data or {}).get("birthday") if isinstance(data, dict) else None
        if isinstance(bd, str) and bd.strip():
            m = _re.match(r"^(?:\d{4}[-/])?(\d{1,2})[-/]?(\d{1,2})$", bd.strip())
            if m:
                _mirror_userbase(state, captain_birthday={
                    "month": int(m.group(1)), "date": int(m.group(2))})
            else:
                _mirror_userbase(state, captain_birthday=bd)
        return {"success": True}

    def user_register_captain_birthday(state, data):
        """UserRegisterCaptainBirthdayResponseDto { success }

        ★★★ 2026-11-05 用户问「生日设置上传服务端了吗」。
          handler 是有的（教程的生日输入走这个接口，不是 userChangeBirthday），
          但原来直接把请求里的字符串塞进 userBase.captain_birthday ——
          而 userBase 里这个字段要的是 {month, date} 对象（dump.cs:459070）。
          和 user_change_birthday 一样按 YYYY-MM-DD / MM-DD / MM/DD / MMDD
          宽松解析，解析不出来才原样存字符串。
        """
        import re as _re
        bd = (data or {}).get("birthday") if isinstance(data, dict) else None
        if isinstance(bd, str) and bd.strip():
            m = _re.match(r"^(?:\d{4}[-/])?(\d{1,2})[-/]?(\d{1,2})$", bd.strip())
            if m:
                _mirror_userbase(state, captain_birthday={
                    "month": int(m.group(1)), "date": int(m.group(2))})
            else:
                _mirror_userbase(state, captain_birthday=bd)
        return {"success": True}

    # =====================================================================
    # Mypage banner / marks  (MenuType.HOME -> MypageDisplay)
    # =====================================================================

    def mypage_banner_list(state, data):
        """MypageBannerListResponseDto { list: [...] }"""
        return {"list": []}

    def mypage_read_new_banners(state, data):
        """MypageReadNewBannersResponseDto { success }"""
        return {"success": True}

    def mypage_mark_mypage_icon(state, data):
        """MypageMarkMypageIconResponseDto { success }"""
        return {"success": True}

    def mypage_get_mypage_icon(state, data):
        """MypageGetMypageIconResponseDto { list }

        ★★★ 2026-11-07 用户要求「把主页右上角 5 个图标隐藏掉」。
        客户端日志（adb logcat）直接定位到驱动它们的调用链：

            Home.MyPage.<OnHomeEnableStartCoroutine>d__46:MoveNext()
              -> Home.HomeTopRightIconContainer:SetupNotiIcons()
                 -> _SetupMypageMediaIcon(UserMypageGetMypageIconInfo)
                    -> Home.Mypage.MypageMediaIcon:Initalize(...)

        数据源就是本接口的 `list`。master.mypageGetMypageIcon.list 里
        正好 5 条（icon_gacha / icon_event / icon_campaign / icon_otoku /
        icon_summer），和截图右上角竖排的 5 个图标一一对应。
        客户端还在对第一条报 `Unsupported MypageIconMypageIconType.GACHA`
        —— 回空 list 同时把这个报错一起消掉。

        ★ 这是覆盖 master 的 handler（不是改 master 文件）：
          改 master_config.json 会触发客户端全量重拉 120 张表（约 75 MB，
          5~10 分钟），而这里只是让这一个接口回空，重启即生效，
          客户端下次回主页就会重新拉一次（日志里每次回主页都调）。
        """
        return {"list": []}

    def user_mark_allow_random(state, data):
        """UserMarkAllowRandomResponseDto { success }"""
        return {"success": True}

    def user_mark_vr_rounge(state, data):
        """UserMarkVrRoungeResponseDto { success }"""
        return {"success": True}

    def character_mark(state, data):
        """CharacterMarkResponseDto { success }"""
        return {"success": True}

    # =====================================================================
    # ITEM CATALOG / SHOP sub-actions
    # =====================================================================

    def item_use(state, data):
        """ItemUseResponseDto { stamina, bp, consumptions }

        The two resource blocks are the same shape the item screen animates;
        they are read from userBase when present so using a stamina item does
        not reset the bar to zero.
        """
        base = {}
        rows = (state.get("userBase") or {}).get("data") or []
        if rows and isinstance(rows[0], dict):
            base = rows[0]

        def bar(key):
            src = base.get(key) if isinstance(base.get(key), dict) else {}
            return {
                "current": int(src.get("current") or 0),
                "max": int(src.get("max") or 0),
                "min": int(src.get("min") or 0),
                "last_decreased": int(src.get("last_decreased") or 0),
                "last_recovered": src.get("last_recovered") or 0,
            }

        req = data if isinstance(data, dict) else {}
        log("itemUse: item=%r x%s (no consumption applied)"
            % (req.get("item_id"), req.get("quantity")))
        return {"stamina": bar("stamina"), "bp": bar("bp"),
                "consumptions": _consumptions()}

    def _shop_resource(state, key):
        rows = (state.get("userBase") or {}).get("data") or []
        src = {}
        if rows and isinstance(rows[0], dict):
            src = rows[0].get(key) if isinstance(rows[0].get(key), dict) else {}
        return {"current": int(src.get("current") or 0),
                "max": int(src.get("max") or 0),
                "min": int(src.get("min") or 0),
                "last_recovered": src.get("last_recovered") or 0,
                "last_decreased": src.get("last_decreased") or 0}

    def shop_expand_card(state, data):
        """ShopExpandCardResponseDto { card_limit, card_storage_limit,
        consumptions }"""
        limit = int((state.get("userCard") or {}).get("limit") or 0)
        storage = int((state.get("userCardStorage") or {}).get("limit") or 0)
        return {"card_limit": limit, "card_storage_limit": storage,
                "consumptions": _consumptions()}

    def shop_stamina(state, data):
        """ShopStaminaResponseDto { stamina, consumptions }"""
        return {"stamina": _shop_resource(state, "stamina"),
                "consumptions": _consumptions()}

    def shop_bp(state, data):
        """ShopBpResponseDto { bp, consumptions }"""
        return {"bp": _shop_resource(state, "bp"),
                "consumptions": _consumptions()}

    def shop_revive(state, data):
        """ShopReviveResponseDto { consumptions }

        The revive that happens mid-battle is built by battle_quest; this is the
        shop-page entry point and only has to answer the consumption quote.
        """
        return {"consumptions": _consumptions()}

    def shop_colosseum_count(state, data):
        """ShopColosseumCountResponseDto { consumptions }"""
        return {"consumptions": _consumptions()}

    def shop_set_checked_notification(state, data):
        """ShopSetCheckedNotificationResponseDto { success }"""
        return {"success": True}

    # =====================================================================
    # QUEST / CARD footer buttons - same MENU-family screens
    # =====================================================================

    def quest_banner_list(state, data):
        """QuestBannerListResponseDto { list: [{banner_id, image_path, link}] }"""
        return {"list": []}

    def user_quest(state, data):
        """UserQuestResponseDto { quest: {stage_id, ..., waves:[{enemies[]}]} }

        MIRRORS what questStart returned: the client re-reads userQuest to decide
        whether a quest is still in progress, so it is served from the same
        `_quest_tokens` / `_quest_decks` the battle module already persists.
        """
        tokens = state.get("_quest_tokens") or {}
        decks = state.get("_quest_decks") or {}
        if not isinstance(tokens, dict) or not tokens:
            return {"quest": {
                "stage_id": "", "supporter_id": "", "supporter_status": "",
                "supporter_user_card_id": "", "supporter_card_id": "",
                "quest_token": "", "deck_cards": [], "waves": [], "time": 0,
            }}
        stage_id = next(iter(tokens))
        return {"quest": {
            "stage_id": stage_id,
            "supporter_id": "",
            "supporter_status": "",
            "supporter_user_card_id": "",
            "supporter_card_id": "",
            "quest_token": tokens.get(stage_id) or "",
            "deck_cards": decks.get(stage_id) or [],
            "waves": [],
            "time": _now_ms(),
        }}

    def banner_get(state, data):
        """BannerGetResponseDto { banner_id, image_path, link }"""
        bid = (data or {}).get("banner_id") if isinstance(data, dict) else ""
        return {"banner_id": bid or "", "image_path": "",
                "link": {"category": 0, "notice_id": "", "event_id": "",
                         "gacha_series_id": "", "large_category_id": "",
                         "small_category_id": "", "mission_id": "",
                         "festival_id": ""}}

    def banner_list(state, data):
        """BannerListResponseDto { list: [...] }

        The notice/banner table was never recovered (`bannerGet`/`bannerList`
        have no master), so the announcement tab renders empty instead of the
        client rejecting a null list.
        """
        return {"list": []}

    def common_settings(state, data):
        """CommonSettingsResponseDto { review }"""
        return {"review": False}

    # ============================== registration ==========================
    #
    # Grouped exactly as the report lists them.  install() never clobbers an
    # existing handler, so a later fix elsewhere still wins.
    table = {
        # --- STORY (PlaybackDisplay) ---
        "storyMainStories": story_main_stories,
        "storyCharacterStories": story_character_stories,
        "storyCharacterStoriesList": story_character_stories_list,
        "storyEcStories": story_ec_stories,
        "storyEventStories": story_event_stories,
        "storyGetSeasonalStories": story_seasonal_stories,
        "storyGetCaptainBirthdayStories": story_captain_birthday,
        "storyCheckBirthday": story_check_birthday,
        "storyCheckForceDirectStory": story_check_force_direct,
        "storyCheckMemoryBoard": story_check_memory_board,
        # --- GIFT ---
        "giftSortList": gift_sort_list,
        "giftOpen": gift_open,
        "giftSell": gift_sell,
        # 2026-11-09：送親密度礼物（frd_*）——之前完全没实现，见函数注释
        "affinityUpdate": affinity_update,
        # --- FRIEND ---
        "friendList": friend_list,
        "friendCount": friend_count,
        "friendFollow": friend_follow,
        "friendRemove": friend_remove,
        "friendFavorite": friend_favorite,
        # ★ 原来这行写的是 friend_favorite —— 取消特别关注和加上它是同一个
        #   函数，等于点了没反应。
        "friendUnfavorite": friend_unfavorite,
        "friendSearch": friend_search,
        "cardGet": card_get,
        # --- MEDIA ---
        "userMedia": user_media,
        "mediaMark": media_mark,
        # --- EXCHANGE ---
        "exchangeGetItemList": exchange_get_item_list,
        "exchangeExecute": exchange_execute,
        # --- BOX GACHA ---
        "boxgachaList": boxgacha_list,
        "boxgachaGet": boxgacha_get,
        "boxgachaGetAppearanceList": boxgacha_get_appearance_list,
        "boxgachaDraw": boxgacha_draw,
        "boxgachaProceed": boxgacha_proceed,
        "eventGet": event_get,
        # ★ 2026-11-05：客户端进活动页会同时发 eventGetEventAbility，
        #   原来没有 handler → 吃默认 `{}`，sub_effects 为 null，
        #   UpdateEventStatus 遍历它时 NRE，整页打不开。
        "eventGetEventAbility": event_get_event_ability,
        # ★★★ 2026-11-07：大会（紅白戦 / 大奖赛）首页。原来没 handler，
        #   落到全零空桩 —— festival_id 是空串，客户端直接不打开页面，
        #   点「大奖赛开场」毫无反应且不发后续请求。
        "festivalGet": festival_get,
        # --- MISSION ---
        "missionProceed": mission_proceed,
        "missionMarkEvent": mission_mark_event,
        "missionProvideRewards": mission_provide_rewards,
        "missionGetReceivableCount": mission_get_receivable_count,
        # --- TRAINING ---
        "trainingStart": training_start,
        "trainingEnd": training_end,
        "trainingCancel": training_cancel,
        "trainingShortcut": training_shortcut,
        # --- INVITE FRIEND ---
        "invitationGet": invitation_get,
        "invitationGetRegistrationStatus": invitation_registration_status,
        "invitationRegister": invitation_register,
        # --- SERIAL CODE ---
        "serialList": serial_list,
        "serialRegister": serial_register,
        # --- DATA TAKEOVER ---
        "checkMigration": check_migration,
        "userReset": user_reset,
        # --- PROFILE edits ---
        "userChangeName": user_change_name,
        # ★ 2026-10-31：教程推进（新号改名走这里）。原来整条缺失，
        #   模板靠把所有 tutorial 设成 is_cleared=True 绕开它。
        "tutorialProceed": tutorial_proceed,
        # ★ 2026-10-31：教程序章/4/6 步都会走这里要剧本文本，
        #   原来没有 handler → content 缺失 → 客户端切黑屏剧情后卡死。
        "tutorialStoryStart": tutorial_story_start,
        "tutorialAssetList": tutorial_asset_list,
        # ★ 2026-11-03：教程扭蛋已读标记
        "gachaReadTutorial": gacha_read_tutorial,
        # ★ 2026-11-01：教程战斗前的支援者列表。原来落到空桩
        #   {"supporters":[]}，界面没有待选。
        "supporterList": supporter_list,
        "userChangeMessage": user_change_message,
        "userChangeBirthday": user_change_birthday,
        "userRegisterCaptainBirthday": user_register_captain_birthday,
        # --- mypage banners / marks ---
        "mypageBannerList": mypage_banner_list,
        "mypageReadNewBanners": mypage_read_new_banners,
        # ★ 2026-11-07：主页右上角那 5 个浮动图标由它驱动，回空 list 即隐藏。
        "mypageGetMypageIcon": mypage_get_mypage_icon,
        "mypageMarkMypageIcon": mypage_mark_mypage_icon,
        "userMarkAllowRandom": user_mark_allow_random,
        "userMarkVrRounge": user_mark_vr_rounge,
        "characterMark": character_mark,
        # --- item / shop sub-actions ---
        "itemUse": item_use,
        "shopExpandCard": shop_expand_card,
        "shopStamina": shop_stamina,
        "shopBp": shop_bp,
        "shopRevive": shop_revive,
        "shopColosseumCount": shop_colosseum_count,
        "shopSetCheckedNotification": shop_set_checked_notification,
        # --- quest / card / banner ---
        "questBannerList": quest_banner_list,
        "userQuest": user_quest,
        "bannerGet": banner_get,
        "bannerList": banner_list,
        "commonSettings": common_settings,
    }

    added, kept = [], []
    for name, fn in table.items():
        if name in handlers:
            kept.append(name)
            continue
        handlers[name] = fn
        added.append(name)
    log("install: registered %d handlers, left %d alone"
        % (len(added), len(kept)))
    if kept:
        log("install: already handled ->", sorted(kept))
    return added
