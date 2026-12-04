"""Serve the VR scripts recovered from the community offline build.

WHERE THESE CAME FROM
    The offline release ("妃十三学园6.0.3安卓离线数据") was assembled by MITM-ing
    the game's API and baking the captured responses into local data.  One of
    those cached payloads is the game's whole story table:

        D:\\ag2work\\offline_saves\\b682170e0a32222cebf8a1fad2664d77.bin
            {"hash": "...", "saved": true, "data": [
                {"story_data_id": "myr_sak_vr-sng_01", "content": "[vr]\\n..."},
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
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
STORIES = os.path.join(HERE, "offline_stories.json")

# 自定义剧本（自己写的演出放这里）。它**覆盖**官方同名条目，
# 所以改演出不用去动那份 34 MB 的 offline_stories.json ——
# 想恢复官方版本，把这里的条目删掉即可。
#
# 格式就是普通 JSON 对象：{"剧本id": "剧本正文", ...}
# 剧本 id 用官方没有的名字（比如 myr_non_vr_01 是官方的，
# 你要改就写同名的覆盖它；要新增就用没被占用的名字）。
CUSTOM_STORIES = os.path.join(HERE, "custom_stories.json")

# VrDressingMotionType (dump.cs:811335), in the order the offline data stores
# them: vrd_<char>_00_01 .. 04.
DRESSING_TYPES = ["INITIAL", "IN_DRESSING", "ANGRY", "FINISH"]

_stories = None
_stories_sig = None


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def stories():
    """story_data_id -> script text（官方 + 自定义，自定义优先）。

    ★ 按 mtime 热重载（照抄 main.py:_master_config 的做法）。
      原来这里是「只加载一次」，改一句台词都要重启服务端等 30 秒，
      而自定义演出是个反复试错的过程 —— 那条路走不通。
    """
    global _stories, _stories_sig

    sig = (_mtime(STORIES), _mtime(CUSTOM_STORIES))
    if _stories is not None and sig == _stories_sig:
        return _stories

    base = {}
    try:
        with open(STORIES, "r", encoding="utf-8") as f:
            base = json.load(f)
    except Exception as exc:
        print("[story] cannot read %s: %r" % (STORIES, exc), flush=True)

    custom = {}
    if os.path.exists(CUSTOM_STORIES):
        try:
            with open(CUSTOM_STORIES, "r", encoding="utf-8") as f:
                custom = json.load(f)
            if not isinstance(custom, dict):
                print("[story] custom_stories.json 顶层必须是对象，已忽略", flush=True)
                custom = {}
            else:
                # 下划线开头的是给写剧本的人看的说明，不是剧本
                custom = {k: v for k, v in custom.items()
                          if not k.startswith("_") and isinstance(v, str)}
        except Exception as exc:
            print("[story] cannot read %s: %r" % (CUSTOM_STORIES, exc), flush=True)

    merged = dict(base)
    merged.update(custom)          # 自定义覆盖官方同名条目
    _stories = merged
    _stories_sig = sig
    print("[story] (re)loaded %d scripts  (官方 %d + 自定义 %d)"
          % (len(merged), len(base), len(custom)), flush=True)
    return _stories


def karaoke_content(cfg, vr_karaoke_id):
    """The karaoke script for one song, or "" when we have no row for it."""
    rows = (cfg.get("vr_karaoke") or {}).get("data") or []
    for row in rows:
        if row.get("vr_karaoke_id") == vr_karaoke_id:
            sid = row.get("story_data_id") or ""
            text = stories().get(sid)
            if text is None:
                print("[story] no script for %s (id %r)" % (vr_karaoke_id, sid),
                      flush=True)
                return ""
            return text
    print("[story] unknown vr_karaoke_id %r" % (vr_karaoke_id,), flush=True)
    return ""


def dressing_scripts(character_id):
    """VrdressingGetScriptListResponseDto: one entry per motion type.

    ★★ `type` 必须是**整数**，不能写枚举名 ★★

    客户端用 Unity 的 JsonUtility 反序列化这份 DTO
    （MeloJsonUtilitySerializer.Deserialize @0x1815084 -> JsonUtility.FromJson @0x2DC5748），
    而 **JsonUtility 的枚举字段只接受整数**。发 `"type":"INITIAL"` 会让该字段解析失败、
    **整条记录进不了 list**，于是 VrDressingScriptListInfo.scriptTable 是空的：

        VRDressingEngineController.LoadScript @0x1D50CE4
            0x1D50D34  mov w1, w22        ; 只传 type（characterId/modelIndex 不进查表）
            0x1D50D3C  bl  0x1F77E4C      ; GetScriptContent(type)
            0x1D50D48  mov x22, x0        ; 无判空
            0x1D50D6C  blr x9             ; LoadScript(null) -> Parser.Parse NRE
        GetScriptContent @0x1F77E4C
            0x1F77EBC  cbz x0, →null      ; 字典缺键
            0x1F77EC8  cbz w8, →null      ; 该 type 的 List 为空

    表现就是「模型出来了但演出不播放」（设备日志
    `[Parser] Object reference not set` at VRDressingEngineController.LoadScript）。

    ⚠️ 别和 FACT 里那条「枚举字段必须写成员名」搞混 —— 那条针对的是
    `GameEnumExtend.Parse<T>(string)` 主动解析字符串的场合。**JSON 反序列化的枚举
    必须发整数**；零售端真包（saves_decrypted/1fd451b7…json）里的
    `"unlock_phase": 2` 也是整数。

    每 type 恰好一条就够了，**不要**按 modelIndex 拆 —— modelIndex 只是剧本里的
    表达式变量名（`[actorregister id=nao index={nao1}]`，LoadScript 里
    `String.Concat(characterId, "1"/"2")` 拼出来）。
    """
    out = []
    for i, motion in enumerate(DRESSING_TYPES, start=1):
        sid = "vrd_%s_00_%02d" % (character_id, i)
        out.append({
            "story_data_id": sid,
            "content": stories().get(sid, ""),
            # ★★★ 2026-11-09 修正：data_id 的编号顺序 ≠ 枚举顺序 ★★★
            #   VrDressingMotionType (dump.cs:811335)
            #       INITIAL=0, IN_DRESSING=1, ANGRY=2, FINISH=3
            #   官方真实响应（D:\downlaod\バトル、VR着替えの通信データ 抓包）
            #   里 _03 / _04 是反的：
            #       vrd_<char>_00_03  type = 3 (FINISH)  「…どや～！似合ってる～？」
            #       vrd_<char>_00_04  type = 2 (ANGRY)   「きゃっ！なにしてんねん！」
            #   原先写 "type": i - 1 是凭编号猜的，导致 19 个角色全部
            #   「换完」和「被看到生气」两段演出对调。抓包对比 0/19 一致。
            "type": [0, 1, 3, 2][i - 1],
        })
    return {"list": out}


def mypage_vr_stories(character_id):
    """MypageStoryListResponseDto.list —— VRラウンジ 里该角色的「小故事」。

    每个角色最多两条：`myr_<char>_vr_01` / `_02`（共 40 条，21 个角色有）。
    内容是 ScriptEngine 剧本原文，用 MypageVRSetting 命令集
    （actorregister / actormotion / timeline / message / seplay）；正文里就带着
    动作名 `mot_myr_<char>_vr-NN_in` 和语音 id `vo_scn_myr_<char>_vrNN-<char>001..`,
    所以服务端不用另外给动作表。

    客户端链路（MypageVRDisplay）：
        <_GetVRResourceNames>b__67_0 @0x1ADEE58 遍历 response.list，把每项包成
        MypageStoryInfo 存进 _scriptDatas（偏移 0x98），并用它的 gadget 预载道具
        （_RemoveOtherProps @0x1ADD510 负责移除其余道具）。

    ⚠️ `gadget` 给 `[]`，不编造。mypage_idle_motion 表里 `<char>_vridle-01_lp`
    那行确实带一个道具，而且一部分角色和故事对得上 —— tih 是 prop_apple_001_red
    （对应 myr_tih_vr_01 的「リンゴ食べますか？」），non 是 prop_1510_01_tcup01
    （对应「紅茶どうですか？」），koh 是 prop_creampuff_001_plane（泡芙）。
    **但只有一部分对得上**：say / air 的故事主题与该行的道具无关，
    且每个角色的 gadget 行数与故事数也不一致（tih 3 行 vs 2 个故事）。
    给错道具会让角色手里出现无关模型，比不给更糟。
    `MypageStoryInfo.get_gadget` @0x1AE2054 与 `get_content` @0x1AE1010
    都有 `cbz` 判空，空数组是安全值。
    """
    store = stories()
    out = []
    for n in (1, 2):
        sid = "myr_%s_vr_%02d" % (character_id, n)
        text = store.get(sid)
        if text:
            out.append({
                "story_data_id": sid,
                "gadget": [],
                "content": text,
            })
    return out
