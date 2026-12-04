"""AG2 private server — Proteus protocol gateway.

Target protocol (recovered from libil2cpp.so):

    POST http://<host>/api       batched business calls
    POST http://<host>/login     handshake -> access token
    POST http://<host>/setting   client settings
    POST http://<host>/checkInterruptedData
    POST http://<host>/removeInterruptedData

Batch body shape:
    [ {"method": "gachaDraw", "key": ..., "sequence": 1, "body": {...}}, ... ]

At this stage the server is a *recording* gateway: it captures every byte the
client sends so the real request/response shapes can be reconstructed, then
answers with a minimal well-formed payload so the client keeps moving.

Run:
    uv run --with fastapi --with uvicorn uvicorn main:app --host 0.0.0.0 --port 8080
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import uuid
import os
import re
import time
from datetime import datetime, timedelta, timezone

# orjson emits UTF-8 bytes directly, skipping the standard library's
# "build one giant str, then encode it" two-step. Measured on the real 72 MB
# /api response: json.dumps().encode() peaks at 337 MB / 1.03 s, orjson.dumps()
# at 131 MB / 0.30 s, and the two outputs are byte-for-byte identical (md5
# cd7dd8def8d78ddc33fafc8686011182 for both). That 200 MB of headroom is the
# difference between 200 OK and a 500 on a machine that is tight on commit --
# on 2026-10-07 the client could not get past the title screen because of it.
# Falls back to the standard library if the wheel is not installed; behaviour
# is then exactly what it was before.
try:
    import orjson
except ImportError:
    orjson = None

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from starlette.middleware.gzip import GZipMiddleware

import accounts
import admin_guard
import devices
import friends
import ip_control
import profiles
import user_index

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
RAW_DIR = os.path.join(LOG_DIR, "raw")
REQ_LOG = os.path.join(LOG_DIR, "requests.jsonl")

os.makedirs(RAW_DIR, exist_ok=True)

app = FastAPI(title="AG2 Private Server", version="0.1.0")

# 内存待遇：提优先级 + 设工作集下限。
#
# 放在模块层而不是 startup 事件里 —— uvicorn 导入 main:app 时就生效，
# 不用等到 startup；blob 索引的预热线程在下面模块层就起了，等 startup 太晚。
#
# 进程自己调，所以不需要提权（外部脚本 OpenProcess 打开它会 err 5）：
# GetCurrentProcess() 的伪句柄天然带全套访问权。详见 mem_tune.py 顶部说明。
# 环境变量 AG2_MEM_PRIORITY / AG2_MEM_MIN_MB 可覆盖，设 0 关闭对应项。
try:
    import mem_tune
    mem_tune.apply()
except Exception as _mem_exc:                       # 调优失败不能拖垮服务
    print(f"[mem] 调优失败（不影响服务）: {_mem_exc!r}", flush=True)

# Master tables are extremely repetitive JSON -- the 132 tables the client asks
# for on every boot total 72.6 MB raw but 2.6 MB gzipped (27.8x; photo_stage
# alone is 66.7x). Over a Cloudflare tunnel measured at ~250 KB/s that is the
# difference between a ~5 minute boot and a ~11 second one.
#
# Safe without client changes: every device request recorded carries
# `Accept-Encoding: gzip` (172/172), and UnityWebRequest decompresses
# transparently. Starlette's middleware only compresses when the client asks,
# so clients that do not send the header still get plain bytes.
class _GZipSkipApk:
    """GZipMiddleware 会给**每一个**响应加 `vary: Accept-Encoding`，即使没压缩。

    Cloudflare 看到这个头就改用 chunked 传输，浏览器因此拿不到
    Content-Length —— 下载 APK 时看不到文件大小和进度。

    实测（同一个文件、同一次启动，不带 Range 的完整 GET）：
        直连 uvicorn  : content-length: 89237433
        经 Cloudflare : Transfer-Encoding: chunked        ← 大小丢了
    （HEAD 和带 Range 的 206 都正常，只有完整 GET 这条路径踩坑，
      所以之前用 HEAD 验证时没发现。）

    /apk 发的是 APK 本身（已经是压缩包），再压一遍没有意义，
    所以整个 /apk 前缀直接透传 —— 不压缩、也不加 vary。
    其余路径照旧走 gzip（master 表 72.6 MB -> 2.6 MB 靠的就是它）。
    """

    # ★ 2026-10-29：/v1/ab 也加进来。
    #
    #   客户端的资源下载器是原生实现（Octo.Network.AndroidFileDownloadRequest），
    #   不是 UnityWebRequest —— 它**不会**自动解压 gzip。实测：
    #       Accept-Encoding: identity → content-length 7439035（原始）
    #       Accept-Encoding: gzip     → content-length 7441291 + content-encoding: gzip
    #   AssetBundle 本身已是压缩格式，再压一遍反而大 2.2 KB；
    #   客户端拿到 gzip 字节后 CalculateProgress() 直接
    #   NullReferenceException，下载永远失败（日志实测 2026-10-29 02:33:55）。
    #
    #   /apk 同理（APK 是 zip）。其余路径（/api、/v1/list、/page）走
    #   UnityWebRequest，会透明解压，保持 gzip。
    def __init__(self, app, minimum_size=512, skip=("/apk", "/v1/ab")):
        self._app = app
        self._skip = tuple(skip)
        self._gz = GZipMiddleware(app, minimum_size=minimum_size)

    # ★★★ 2026-10-24 20:35 用户批准「强制 gzip」。
    #
    #   现象：客户端 20:17:36 发 /api，20:19:54 才报
    #       client.convert.json  "Data convert error JSON"
    #   —— 中间 **138 秒**。响应 3,481,634 字节（3.32 MB），
    #   折合约 24 KB/s，中途被截断，客户端拿到半截 JSON。
    #
    #   服务端开 gzip 时同一份响应是 206,207 字节（0.20 MB，16.9 倍）。
    #   但下面这段原来是「客户端不要求就不压」—— 而这次请求显然没被压
    #   （否则 138 秒该下完 3.3 MB 才怪），所以直接**强制注入**
    #   `accept-encoding: gzip`，覆盖客户端原本带的值。
    #
    #   依据：本文件上方 2026-10 的实测记录 —— 设备请求 172/172 都带
    #   `Accept-Encoding: gzip`，且 UnityWebRequest 透明解压。
    #
    #   回滚：把下面三行 new/append/scope 赋值删掉即可（行为回到
    #   「客户端要才压」）。
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith(self._skip):
            await self._app(scope, receive, send)
        else:
            await self._gz(scope, receive, send)


app.add_middleware(_GZipSkipApk, minimum_size=512)


# 「客户端最后一次说话」的时间戳 —— /page/repair 的自检依据。
# 日志本身没有时间戳，光看行数分不清「手机连不上」和「连上了但卡住」。
_ACTIVITY = {"ts": 0.0, "ip": "", "path": "", "method": "", "count": 0}

# master 版本号。客户端只在它**非空且与上次不同**时才重拉全量主数据
# （MasterVersionInfo.UpdateMasterVersion 的 _changed 语义）。/page/repair
# 的「重置主数据」就是把它改一个新值 —— 必须非空，否则客户端当作「没变」。
#
# ★ 必须落文件：服务端跑两个 uvicorn（v4/v6），各是一份进程内存。
#   只用变量的话，在 v4 上按了「重置」v6 不知道，客户端连上 v6 就等于没按。
MASTER_VERSION_FILE = os.path.join(HERE, "master_version.txt")
# ★ 2026-11-11：全量 master 下发完成后，先写这个标记；等客户端**下一次
#   冷启动**发 /api/v1/device 握手时才真正把版本号复位成 "-"。
#   不能在会话中途复位 —— 客户端同一轮启动里先看到 "35" 再看到空串会
#   让 MasterVersionInfo._changed 翻转，报 client.master_version。
MASTER_RESET_FILE = os.path.join(HERE, "master_reset_pending.txt")
DEFAULT_MASTER_VERSION = "31"


def _master_version() -> str:
    """当前 master 版本号。返回空串表示「不推送版本」。

    ★ 2026-10-27：改成默认返回空串。原因见 MasterVersionInfo(dump.cs:513035) ——
      它只有 _before/_after/_changed 三个内存字段，**不持久化**，每次启动
      _before 都是空。所以响应头只要非空，`_changed` 恒为 true，客户端
      **每次冷启动都要重拉 120 张表 / 95.5 MB**，拉完卡在解析阶段，
      资源下载永远开始不了。日志里实测重拉了 4 次。

    需要主动推一份新主数据时，把 master_version.txt 写成一个具体值
    （/page/repair 的「重置主数据」就是这么做的），客户端拉完一次后再改回 "-"。
    """
    try:
        with open(MASTER_VERSION_FILE, "r", encoding="utf-8") as f:
            v = (f.read() or "").strip()
        if v:
            return "" if v == "-" else v
    except OSError:
        pass
    return ""


def _set_master_version(v: str) -> bool:
    try:
        with open(MASTER_VERSION_FILE, "w", encoding="utf-8") as f:
            f.write(v)
        return True
    except OSError as exc:
        print(f"[repair] 写 master 版本失败: {exc!r}", flush=True)
        return False


# ------------------------------------------------- master 下发策略（实验）
#
# ★★★ 2026-10-31 用户要求做实验：
#     「新设备第一次访问的时候会自动下发一个主要数据，之后的每次游戏进程
#      不会再去访问游戏数据，只有通过账号界面登录或者是修改，被服务端记住
#      才会下发新的主要数据。」
#
#   full        = 当前行为：每次 /api 里的 masterGet 都返回完整表（96.5 MB）
#   first-only  = 每台设备**只下发一次**；之后返回空表结构。
#
#   为什么必须做成文件开关：实验一旦让客户端起不来，改成 full 后客户端
#   重连就恢复，**不需要重启服务端**（mtime 感知，和 master_version 同一套）。
#
#   实验要回答的问题：客户端拿到空 master 时，是崩掉、还是继续用内存里
#   上一次的数据（我们已经确认它**不**持久化 master，所以很可能是崩）。
MASTER_MODE_FILE = os.path.join(HERE, "master_mode.txt")
_MASTER_MODE_CACHE = {"mtime": 0.0, "mode": "full"}


def _master_mode() -> str:
    """full | first-only。读不到或值非法一律按 full（安全默认）。"""
    try:
        mtime = os.path.getmtime(MASTER_MODE_FILE)
    except OSError:
        return "full"
    if _MASTER_MODE_CACHE["mtime"] != mtime:
        try:
            with open(MASTER_MODE_FILE, "r", encoding="utf-8") as f:
                v = (f.read() or "").strip().lower()
        except OSError:
            return "full"
        _MASTER_MODE_CACHE["mode"] = v if v in ("full", "first-only") else "full"
        _MASTER_MODE_CACHE["mtime"] = mtime
        print("[master] 下发策略 -> %s" % _MASTER_MODE_CACHE["mode"], flush=True)
    return _MASTER_MODE_CACHE["mode"]


def _master_data_version() -> str:
    """master_config.json 的数据版本 = mtime + size。

    ★ 2026-11-11 用户要求「第一次全量，之后只有更新版本才全量」：
      用这个值判断客户端的 master 是否已经是最新。
      master_config.json 一改动（mtime/size 变），版本号就变 ->
      下次启动自动全量；没改动就回空表，客户端用本地缓存。
    """
    try:
        st = os.stat(MASTER_CONFIG)
        return "%d_%d" % (int(st.st_mtime), st.st_size)
    except OSError:
        return ""


# ---------------------------------------------------------- item 名字修正
# ★ 2026-11-19 用户报「道具列表很多道具名字都不对」：master_config 的
#   item.name 是早前机器直译的产物，坏数据有三类：
#     · name == item_id（crystal_eve_1707_01 / relax_set / ability-reset …）
#     · 直译残渣（"black的板" / "n的竞技场奖牌" / "eve-1607-01的结晶" /
#                 "1905_yui_01的联盟素材" / "koh-nao的经验值" …）
#     · Excel 错误值 "#REF!"
#   2000+ 条正常中文名（技能石/扭蛋券/技能饼干…）原样保留。
#   只在**下发副本**上改，不动 master_config.json（避免 DATA DOWNLOADING 卡死）。
_ITEM_COLOR_CN = {"black": "黑", "blue": "蓝", "red": "红",
                  "green": "绿", "white": "白"}
_ITEM_SIZE_CN = {"l": "大", "m": "中", "s": "小"}
_ITEM_CHAR_CACHE = {"mt": None, "map": {}}
_ITEM_FIX_CACHE = {"mt": None, "map": {}}


def _item_char_map():
    try:
        mt = os.path.getmtime(MASTER_CONFIG)
    except OSError:
        mt = 0.0
    if _ITEM_CHAR_CACHE["mt"] == mt:
        return _ITEM_CHAR_CACHE["map"]
    m = {}
    try:
        cfg = _master_config()
    except Exception:
        cfg = {}
    for r in (cfg.get("character") or {}).get("data") or []:
        if not isinstance(r, dict):
            continue
        cid = r.get("character_id")
        nm = r.get("name")
        if isinstance(nm, dict):
            nm = nm.get("ja") or nm.get("en") or ""
        if cid and nm:
            m[cid] = nm
    _ITEM_CHAR_CACHE["map"] = m
    _ITEM_CHAR_CACHE["mt"] = mt
    return m


def _fix_item_name(iid, name):
    """把机翻残渣修成可读中文；正常名字原样返回。"""
    import re as _re
    iid = (iid or "").strip()
    nm = (name or "").strip()
    if not iid:
        return nm
    bad = ((not nm) or (nm == iid) or ("#REF" in nm)
           or _re.match(r"^[a-z0-9_\-]+的", nm))
    if not bad:
        return nm
    chars = _item_char_map()
    m = _re.match(r"^crystal[-_]eve[-_](\d{4})[-_](\d{1,2})$", iid)
    if m:
        return "%s年%s月活动结晶%s" % (m.group(1)[:2], m.group(1)[2:], m.group(2))
    m = _re.match(r"^exp_([a-z]+)-([a-z]+)$", iid)
    if m:
        return "%s&%s经验值" % (chars.get(m.group(1), m.group(1)),
                              chars.get(m.group(2), m.group(2)))
    if iid == "gacha-03-more":
        return "☆3以上确定扭蛋券"
    if iid == "gacha-04":
        return "☆4确定扭蛋券"
    m = _re.match(r"^kaiko-(ex|vh|h)_([a-z]+)_\d+_\d+$", iid)
    if m:
        tier = {"ex": "特大", "vh": "大", "h": "普通"}[m.group(1)]
        return "%s开花素材(%s)" % (chars.get(m.group(2), m.group(2)), tier)
    m = _re.match(r"^dress_board_([a-z]+?)(?:_(assist|battle))?$", iid)
    if m:
        key = m.group(1)
        lab = _ITEM_COLOR_CN.get(key) or _ITEM_SIZE_CN.get(key) or key
        sub = {"assist": "辅助", "battle": "战斗"}.get(m.group(2) or "", "")
        return "%s%s服装交换券" % (lab, sub)
    m = _re.match(r"^board_([a-z]+)$", iid)
    if m:
        return "%s板" % (_ITEM_COLOR_CN.get(m.group(1))
                        or _ITEM_SIZE_CN.get(m.group(1)) or m.group(1))
    m = _re.match(r"^union_(\d{4})_([a-z]+)_\d+$", iid)
    if m:
        return "%s年%s月联盟素材" % (m.group(1)[:2], m.group(1)[2:])
    m = _re.match(r"^eve-(\d{4})_([a-z]+)_\d+_\d+$", iid)
    if m:
        return "%s年%s月活动交换素材" % (m.group(1)[:2], m.group(1)[2:])
    if iid == "arenamedal-n":
        return "普通竞技场奖牌"
    if iid == "arenamedal-r":
        return "稀有竞技场奖牌"
    if iid == "bp-3":
        return "BP回复(3)"
    if iid == "ability-reset":
        return "能力重置"
    m = _re.match(r"^ec-(\d+)$", iid)
    if m:
        return "EC券%s" % m.group(1)
    m = _re.match(r"^powercookie-([lms])$", iid)
    if m:
        return "力量饼干(%s)" % _ITEM_SIZE_CN[m.group(1)]
    m = _re.match(r"^stamina-([lms])$", iid)
    if m:
        return "体力恢复(%s)" % _ITEM_SIZE_CN[m.group(1)]
    m = _re.match(r"^stone_([a-z]+)_\d+_[a-z]+_\d+$", iid)
    if m:
        return "%s技能石" % chars.get(m.group(1), m.group(1))
    if iid == "relax_set":
        return "放松套装"
    if iid == "relax_stamp":
        return "放松印章"
    if "#REF" in nm or "#REF" in iid:
        return "未知道具"
    if iid.startswith("skillcookie"):
        return "技能饼干素材"
    return nm or iid


def _item_name_fix_map():
    """item_id -> 修正后的名字（只含确实需要改的项），按 master mtime 缓存。"""
    try:
        mt = os.path.getmtime(MASTER_CONFIG)
    except OSError:
        mt = 0.0
    if _ITEM_FIX_CACHE["mt"] == mt:
        return _ITEM_FIX_CACHE["map"]
    m = {}
    try:
        cfg = _master_config()
    except Exception:
        cfg = {}
    for r in (cfg.get("item") or {}).get("data") or []:
        if not isinstance(r, dict):
            continue
        iid = (r.get("item_id") or "").strip()
        if not iid:
            continue
        fixed = _fix_item_name(iid, r.get("name"))
        if fixed != (r.get("name") or ""):
            m[iid] = fixed
    _ITEM_FIX_CACHE["map"] = m
    _ITEM_FIX_CACHE["mt"] = mt
    print("[master] item 名字修正表载入 %d 条" % len(m), flush=True)
    return m


# ★★★ 2026-11-20 用户拍板「补充商店商品数据」：
#   「特别礼包」页显示「没有可显示的商品」—— 根因是 master 里**整张
#   selling_pack 表不存在**（master_config.json 里只有 selling_pack_set 的空行），
#   客户端 MasterInfo.SetupSellingPackInfo 建不出 _sellingPackDic，列表为空。
#
#   逆向确认（dump.cs + 反汇编，不猜）：
#     · ShopPackContent.SetTabContent 调 MasterInfo.GetSellingPackList(null)
#       (0x15C450C)：String.IsNullOrEmpty(null)==true 时走 `_sellingPackDic.Values`
#       分支 —— **返回全部礼包**，tab 再按 detail.category 筛。
#     · SellingPackInfo..ctor (0x1AC88C8) 对 detail(0x70) **没有空检查**：
#       0x1AC897C `cbz x8 -> 0x1AC8994`（抛 NRE）。所以每行 detail 必须完整给出
#       {category, weekly_stock, monthly_stock, rewards}。
#     · 字段名按 ctor 的读取顺序核对：selling_pack_id/name/price/product_id/
#       sequence/resource_id/description/rewards/conditions/notice_id/
#       popup_resource_id/detail/shop_banner_image_path/shop_banner_id。
#
#   购买 product_id 取客户端本地商品表里的 gem_300 / gem_500
#   （cn.81 gemshop 补丁的 GEM_PRODUCTS），charge_purchase 会按它发等量石英；
#   礼包内容本身目前只用于界面展示，不改 master_config.json。
_AG2_PACK_CONDITION_KEYS = (
    "time", "point", "play_days", "set", "album", "app_version",
    "boxgacha_drawable", "card", "character", "charge_bonus",
    "charge_this_month", "comeback", "day_of_week", "day_term", "dress",
    "dress_owned", "dress_pack_purchase_limit", "ec_mission_cleared",
    "event_participate", "exploration_challenge_limit", "exploration_cleared",
    "exploration_not_cleared", "gacha_draw", "gacha_drawable", "gacha_limit",
    "gacha_stock_exchange", "group_attribute_count", "group_power",
    "half_day_of_week", "intimacy", "item", "login_days", "mission",
    "mission_not_cleared", "mission_pack_purchase", "month_day",
    "photo_directive", "photo_motion", "photo_posing", "photo_stage",
    "platform", "premium_gift_purchase_limit", "premium_gift_status", "rank",
    "refle_bond_level", "refle_clear", "refle_therapy_level",
    "selling_pack_purchase_limit", "selling_pack_set_purchase_limit",
    "stage_challenge_limit", "stage_cleared", "stage_not_cleared",
    "team_power", "tower_score", "tutorial", "user", "voice",
    "vr_water_stage_clear", "vr_water_stage_remain_hp",
    "vr_water_stage_score", "year_month", "tower_stage_cleared",
)
_AG2_PACK_REWARD_KEYS = (
    "set", "point", "ability", "affinity_mypage", "affinity_photo",
    "affinity_story", "card", "character_story", "dress",
    "exchange_material", "festival_card", "floor", "furniture", "honor",
    "item", "key_item", "partner_pt", "photo_customise", "photo_directive",
    "photo_motion", "photo_posing", "photo_stage", "quartz", "subcard",
    "voice",
)


def _ag2_pack_conditions():
    # ★ 2026-12-03 用户报「商店界面好多东西买不了」，点购买弹「期间已结束」。
    #   反汇编链路：ShopPackContent.UpdateHeaderTime(0x1C56C38) 读 endTime(0xE8)，
    #   endTime <= Now 就走进期间结束分支（0x1C56E28）；而礼包数据的期限只存在于
    #   conditions.time（SellingPackInfo 本身没有 term 字段）。time 空数组时
    #   endTime 落成 0 -> 恒判定期间结束。这里给 2000-01-01 ~ 2099-12-31
    #   （type "now" 与 mission 表真实数据同款）。
    cond = {k: [] for k in _AG2_PACK_CONDITION_KEYS}
    cond["time"] = [{"type": "now", "start": 0, "end": 4102444800000}]
    return cond


def _ag2_pack_reward(quartz=0, items=()):
    """RewardDto: {normal:{...}, intimacy:{...}}，与项目其它奖励同形状。"""
    normal = {k: [] for k in _AG2_PACK_REWARD_KEYS}
    if quartz:
        normal["quartz"] = [
            {"quantity": int(quartz), "description": "", "probability": 1.0}]
    if items:
        normal["item"] = [
            {"item_id": iid, "quantity": int(qty), "min": 0, "max": 0,
             "probability": 1.0} for iid, qty in items]
    return {"normal": normal,
            "intimacy": {k: [] for k in _AG2_PACK_REWARD_KEYS}}


def _ag2_selling_packs():
    """虚拟 selling_pack 表（只改下发副本，不写 master_config.json）。

    ★ 奖励必须与实际发放一致：购买走 chargePurchase，服务端
      shop_handlers.charge_purchase 只按 GEM_PRODUCTS 发等量石英
      （gem_500 -> 500、gem_300 -> 300）。所以这里只写石英，
      不写结晶等未发放的物品。
    """
    # ★ 2026-12-03 用户要求「礼包内容和图片呢」：奖励列表用 shop_handlers
    #   的 PACK_CONTENTS（购买时也按同一份发货），不只是一行石英。
    limited_q, limited_items = shop_handlers.PACK_CONTENTS["gem_500"]
    weekly_q, weekly_items = shop_handlers.PACK_CONTENTS["gem_300"]
    limited_reward = _ag2_pack_reward(limited_q, items=limited_items)
    weekly_reward = _ag2_pack_reward(weekly_q, items=weekly_items)
    return [
        {
            "shop_banner_image_path": "img_ui_shop2_enhance_daily_gacha_001",
            "selling_pack_id": "ag2_pack_limited",
            "name": "限时豪华礼包",
            "price": 500,
            "product_id": "gem_500",
            "sequence": 1,
            "resource_id": "img_ui_shop2_enhance_daily_gacha_001",
            "description": "石英 500",
            "rewards": limited_reward,
            "conditions": _ag2_pack_conditions(),
            "notice_id": "",
            "popup_resource_id": "",
            "detail": {
                "category": 3,          # GUERRILLA = 期间限定
                "weekly_stock": 0,
                "monthly_stock": 0,
                "rewards": [{"pickup": True, "label": "",
                             "reward": limited_reward}],
            },
            "shop_banner_id": "",
        },
        {
            "shop_banner_image_path": "img_ui_shop2_enhance_daily_gacha_001",
            "selling_pack_id": "ag2_pack_weekly",
            "name": "每周强化礼包",
            "price": 300,
            "product_id": "gem_300",
            "sequence": 2,
            "resource_id": "img_ui_shop2_enhance_daily_gacha_001",
            "description": "石英 300",
            "rewards": weekly_reward,
            "conditions": _ag2_pack_conditions(),
            "notice_id": "",
            "popup_resource_id": "",
            "detail": {
                "category": 1,          # WEEKLY = 持续礼包
                "weekly_stock": 0,
                "monthly_stock": 0,
                "rewards": [{"pickup": True, "label": "",
                             "reward": weekly_reward}],
            },
            "shop_banner_id": "",
        },
    ]


def _slim_master(name, value):
    """masterGet 下发前精简过大的表。

    ★★★ 2026-11-01 用户报「兑换所列表全空白」，实机排查后的根因链：
      ① `exchange` 表 1049 行、**9.1 MB**，经 Cloudflare 隧道下发必然超时；
      ② 客户端拿不到表 -> `_exchangeItemsDic` 是空的；
      ③ `GetItemVirtualCells` 用 DTO 的 exchange_item_id 在字典里查不到 ->
         一件商品都不渲染（界面只剩「兑换期限/持有」两行壳子）。

      这里按 `detail.is_hidden` / `detail.term{start,end}` 过滤出当前有效的行
      （实测 1049 -> 182 行，体积 9.1 MB -> 约 1.6 MB）。
      只对 exchange 生效，别的表原样返回。
    """
    # ★ 2026-11-13 诊断：客户端 masterfast 在 sub-parse 阶段失败，
    #   off=962784 精确落在 stage 值的起点，但日志里的 len（2476008 / 79384）
    #   远小于本地 stage 表（4,936,858 字符）。这里把真正下发的 stage
    #   序列化长度和前 160 字符打出来，只打前 3 次。
    if name in ("area", "stage", "voice"):
        global _STAGE_DIAG_N
        try:
            _STAGE_DIAG_N
        except NameError:
            _STAGE_DIAG_N = 0
        if _STAGE_DIAG_N < 9:
            _STAGE_DIAG_N += 1
            try:
                _s = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                print("[diag] %s#%d len=%d head=%r"
                      % (name, _STAGE_DIAG_N, len(_s), _s[:80]), flush=True)
            except Exception as _e:
                print("[diag] %s dump failed: %r" % (name, _e), flush=True)

    # ★ 2026-11-18 用户要求「关卡全部改为可用」：
    #   探索关卡列表的锁定来自两处，下发时统一放宽（只改下发副本，
    #   不动 master_config.json 原始数据）：
    #     exploration           need_group_power / key_item_quantity 清零，
    #                           conditions 清空（146/387 行有这些限制）
    #     exploration_scheduler term 全部放宽到 2000-01-01 .. 2099-12-31
    #                           （101/101 行都有时间窗口，界面上那句
    #                           「5/26 15:00起可挑战」就是它格式化的）
    # ★ 2026-12-03 用户要求「把宝石下面的红色标签屏蔽」：
    #   主页顶部宝石旁那个红底气泡（截图文字「初心者応援增量」）来自
    #   charge_bonus 表的 balloon_message。这里清空下发副本，不改原始数据。
    if (name == "charge_bonus" and isinstance(value, dict)
            and isinstance(value.get("data"), list)):
        out = []
        for r in value["data"]:
            if not isinstance(r, dict):
                continue
            r2 = dict(r)
            r2["balloon_message"] = ""
            out.append(r2)
        slim = dict(value)
        slim["data"] = out
        print("[master] charge_bonus 气泡已屏蔽 %d 行" % len(out), flush=True)
        return slim

    if (name == "exploration" and isinstance(value, dict)
            and isinstance(value.get("data"), list)):
        out = []
        for r in value["data"]:
            if not isinstance(r, dict):
                continue
            r2 = dict(r)
            r2["need_group_power"] = 0
            r2["key_item_quantity"] = 0
            r2["discount_key_item_quantity"] = 0
            r2["conditions"] = []
            out.append(r2)
        slim = dict(value)
        slim["data"] = out
        print("[master] exploration 解锁 %d 行" % len(out), flush=True)
        return slim

    if (name == "exploration_scheduler" and isinstance(value, dict)
            and isinstance(value.get("data"), list)):
        out = []
        for r in value["data"]:
            if not isinstance(r, dict):
                continue
            r2 = dict(r)
            r2["term"] = {"start": 0, "end": 4102444800000}
            r2["conditions"] = []
            out.append(r2)
        slim = dict(value)
        slim["data"] = out
        print("[master] exploration_scheduler 全期间 %d 行" % len(out),
              flush=True)
        return slim

    # ★★★ 2026-11-19 虚拟塔「全量功能」第 1 步：把自建 vtc_1 关卡改造成
    #   官方塔关卡（vtc_all_05 的 vtc2_btl_001 那一套）的形态。只改下发副本，
    #   不动 master_config.json。
    #
    #   用户实测反馈：
    #     「塔的前后位是有站位排列的，使用技能后视角异常」
    #   自建关卡是照主线 main1_01 模板拼的 —— 1 波、quest_type=0、
    #   is_no_support=false、stage_model_id=vtc_04（带地板/墙/光环的整间场景，
    #   bg_floor 在场景里有自己的位置）。官方塔关卡则是：
    #       stage_model_id = vtc_1608   （只有 bg_vtc_1608 + obj_sky，天空）
    #       background     = img_ui_list_vtc
    #       quest_type     = 1
    #       mode.waves     = 3 波（enemy_group_set_id = vtc_btl_001_01..03）
    #       is_no_continue = true / is_no_support = true
    #   场景换成「天空 + 战斗系统自带地板」后，角色/敌人站位和技能镜头才会
    #   落在正常位置。
    if name == "stage" and isinstance(value, dict) and isinstance(value.get("data"), list):
        out = []
        changed = 0
        for r in value["data"]:
            if not isinstance(r, dict) or r.get("area_id") != "vtc_1":
                out.append(r)
                continue
            r2 = dict(r)
            r2["stage_model_id"] = "vtc_1608"
            r2["background"] = "img_ui_list_vtc"
            r2["quest_type"] = 1
            mode = dict(r2.get("mode") or {})
            mode["is_no_continue"] = True
            mode["is_no_support"] = True
            waves = mode.get("waves")
            if not isinstance(waves, list) or len(waves) < 3:
                mode["waves"] = [{"enemy_group_set_id": "vtc_btl_001_%02d" % i}
                                 for i in (1, 2, 3)]
            r2["mode"] = mode
            out.append(r2)
            changed += 1
        if changed:
            slim = dict(value)
            slim["data"] = out
            print("[master] 塔关卡官方化 %d 行（vtc_1608 / 3 波 / no_support）"
                  % changed, flush=True)
            return slim

    # ★★★ 2026-11-19 虚拟塔切官方蓝塔（用户拍板 A）：
    #   入口塔 = eve_vtc_2006_01（area vtc_all_05，11 层 vtc2_btl_001..011，
    #   官方 3~5 波 / vtc_1608 场景 / 官方奖励 26 档 / 11 联赛 / 5 张玩法图）。
    #   master_config 里这行 term 是 2020-06 的旧赛季（已过期，客户端会当结果期），
    #   这里只改**下发副本**：term 改活、放第一位；自建 vtc_1 下线。
    #   其他官方塔 term 也都过期，客户端无论按「第一条」还是按「有效赛季」
    #   选塔都会落到这座蓝塔上。
    if name == "tower" and isinstance(value, dict) and isinstance(value.get("data"), list):
        want = None
        rest = []
        for r in value["data"]:
            if not isinstance(r, dict):
                continue
            tid = r.get("tower_id")
            if tid == "eve_vtc_2006_01":
                want = dict(r)
            elif tid == "vtc_1":
                continue          # 自建塔下线
            else:
                rest.append(r)
        if want is not None:
            want["term"] = {"start": 0, "end": 4102444800000,
                            "close": 4102444800000}
            slim = dict(value)
            slim["data"] = [want] + rest
            print("[master] 虚拟塔 -> eve_vtc_2006_01（官方蓝塔，term 改活）",
                  flush=True)
            return slim

    # ★ 2026-11-19 用户报「道具列表很多道具名字都不对」：见
    #   _fix_item_name 的说明。只改下发副本里的 name。
    if name == "item" and isinstance(value, dict) and isinstance(value.get("data"), list):
        fixes = _item_name_fix_map()
        # ★ 2026-12-03：礼包物品图标。master_config 里 crystal-cmn-l /
        #   crystal-cmn-m / powercookie-l / skillcookie / board_s 的 resource_id
        #   是空串，客户端加载不到图标 -> 礼包内容区空白。资源树里
        #   img_item_<item_id> 都存在（octo_db 已核对），下发时补上。
        pack_item_ids = set()
        for _pid, (_q, _items) in shop_handlers.PACK_CONTENTS.items():
            for _iid, _qty in _items:
                pack_item_ids.add(_iid)
        out = []
        n = 0
        n_res = 0
        for r in value["data"]:
            if not isinstance(r, dict):
                out.append(r)
                continue
            r2 = None
            if fixes and r.get("item_id") in fixes:
                r2 = dict(r)
                r2["name"] = fixes[r["item_id"]]
                n += 1
            base = r2 if r2 is not None else r
            if r.get("item_id") in pack_item_ids and not base.get("resource_id"):
                r2 = r2 if r2 is not None else dict(r)
                r2["resource_id"] = "img_item_" + r["item_id"]
                n_res += 1
            out.append(r2 if r2 is not None else r)
        slim = dict(value)
        slim["data"] = out
        print("[master] item 名字下发修正 %d 条 / 礼包图标补全 %d 条"
              % (n, n_res), flush=True)
        return slim

    # ★ 2026-11-19 商店初始化兜底（用户拍板 A+B）：
    #   主页「商店」点开必崩（SIGSEGV null+0x190，崩在序列化商店请求参数时）。
    #   商店初始化会读 shop_item（ShopType 五个常量），并遍历
    #   selling_pack / selling_pack_set（ConditionDto.selling_pack_set_purchase_limit
    #   字段偏移正好是 0x190）。这里把下发副本补齐：缺的行补上，空表给最小合法行。
    #   只改下发副本，不动 master_config.json。
    # ★ 2026-11-19 A 方案回滚：补 shop_item 行会让客户端
    #   Network.ShopItemInfo..ctor(ShopItemMasterResponseData dto) 抛 NRE
    #   （MasterInfo..ctor -> SetupShop）。实测客户端启动直接白屏：
    #       NullReferenceException at ShopItemInfo..ctor
    #   说明 ctor 会读 dto.consumption.quartz[0] 之类的必填字段，
    #   而补充行的 consumption 是空数组。这里不再补行，保持原始 5 行。
    if name == "shop_item" and isinstance(value, dict) and isinstance(value.get("data"), list):
        pass

    if name == "selling_pack_set" and isinstance(value, dict):
        # ★ 2026-11-20：packs 指向虚拟礼包（见 _ag2_selling_packs），
        #   原来这里是空数组 -> 礼包页永远「没有可显示的商品」。
        return {"data": [{"selling_pack_set_id": "ag2_default_set",
                          "name": "", "sequence": 0,
                          "packs": [{"selling_pack_id": "ag2_pack_limited"},
                                    {"selling_pack_id": "ag2_pack_weekly"}]}]}

    if name == "mission_pack" and isinstance(value, dict):
        # ★ 2026-11-20：「持续礼包」tab（SetTabContent 的 tabIndex==1 分支，
        #   0x1C546C8）遍历的是 MasterInfo._missionPackList（字段偏移 0x280），
        #   **不是 selling_pack**。master_config 里只有 2 行空数据
        #   （product_id=""），客户端在 IShopProductsInfo 里查不到商品，
        #   于是全部跳过 -> 「没有可显示的商品」。
        #   客户端检查链：get_productId -> 商品表存在 -> get_IsInTerm(0x1D3BFC8)。
        #   product_id 用本地商品表的 gem_060；term 给到 2100 年。
        return {"data": [{
            "shop_banner_image_path": "",
            "mission_pack_id": "ag2_mission_pack",
            "name": "每日任务礼包",
            "price": 60,
            "product_id": "gem_060",
            "rewards": _ag2_pack_reward(60),
            "sequence": 1,
            "attention_message_before": "",
            "attention_message_after": "",
            "term": {"start": 0, "end": 4102444800000},
            "notice_id": "",
            "shop_banner_id": "",
        }]}

    if name not in ("exchange",):
        return value
    if not isinstance(value, dict) or not isinstance(value.get("data"), list):
        return value
    import time as _t
    now = int(_t.time() * 1000)
    out = []
    for r in value["data"]:
        if not isinstance(r, dict):
            continue
        d = r.get("detail") or {}
        if d.get("is_hidden"):
            continue
        term = d.get("term") or {}
        end = int(term.get("end") or 0)
        start = int(term.get("start") or 0)
        if end and end < now:
            continue
        if start and start > now:
            continue
        out.append(r)
    slim = dict(value)
    slim["data"] = out
    # ★ 2026-11-12 P0-2：原来这里对 9 MB 的 exchange 表做两次 json.dumps，
    #   只为打印下发的体积（第一次 1049 行 9.1 MB，第二次精简后的 182 行）。
    #   改成按条目数估算（实测 1049 行 ≈ 9.1 MB -> 0.00868 MB/行），
    #   省掉每次 master 请求的两次大对象序列化。
    print("[master] exchange 精简 %d -> %d 行（约 %.1f MB -> %.1f MB）"
          % (len(value["data"]), len(out),
             len(value["data"]) * 0.00868,
             len(out) * 0.00868),
          flush=True)
    return slim


def _localization_pick(data, table):
    """按客户端请求体里的 data.lang 只下发对应语言的一个包（2026-11-11）。

    ★ 客户端 MasterRequest.get_body（so 0x21979D8 → cave4）现在会在
      {"key":..., "hash":...} 里多塞一个 "lang":"zh"/"ja"，取自
      PlayerPrefs["ag2_lang"]。这里挑出匹配的那一个包下发。

    ★ 客户端 UpdateLocalization 是固定取 data[0] 的（0x1625ACC），
      所以只给一个包，客户端不会拿错语言。
    """
    # ★ 2026-11-11：返回 master_config 里的两个包（各 6023 条），
    #   lang 统一写成 "ja"。
    #
    #   为什么必须两个包：中文版客户端 0x1625ACC 的补丁是
    #   `ldr x8,[x8,#0x28]`（取 data[1]），数组只有一个元素就是越界读 ->
    #   client.convert.json。
    #
    #   为什么 lang 必须写 "ja"：客户端 CSV（#738）的表头是 `KEY,ja`，
    #   mLanguages 被表头重置成 ["ja"]；给 "zh" 会让索引变成 -1 ->
    #   UpdateLocalization 里 NullReferenceException -> 主页白屏。
    #   词条内容仍然是各语言自己的（data[0] 日文 / data[1] 中文）。
    # ★ 注意参数：data 是客户端请求体里的 data（dict，带 key/hash/lang），
    #   真正的表在 table 里。之前误用 data，isinstance(data, list) 恒为 False，
    #   一直走 fallback 返回单个包 -> 客户端 data[1] 越界 -> 空引用。
    pkgs = table.get("data") if isinstance(table, dict) else None
    if isinstance(pkgs, list) and pkgs:
        out = []
        for pkg in pkgs:
            if isinstance(pkg, dict):
                p = dict(pkg)
                p["lang"] = "ja"
                # ★ 2026-11-11：词条不下发 —— 语言包只由客户端 APK 的
                #   #738（data.unity3d 里的 TextAsset Localization）决定，
                #   服务端不参与，避免两边互相影响。
                #   客户端 LoadCSV(#738, merge=true) 会把本地词条填进来。
                p["words"] = []
                out.append(p)
        return {"data": out}
    return {"data": [{"lang": "ja", "words": []}]}


def _master_skip(st: dict, name: str, method: str, value) -> bool:
    """first-only 模式下，这台设备是否该跳过本次 masterGet。

    只对 method == masterGet 生效；账号态调用（userBase 等）永不受影响。
    """
    if method != "masterGet":
        return False
    if _master_mode() != "first-only":
        return False
    return bool(isinstance(st, dict) and st.get("_master_delivered"))


@app.middleware("http")
async def _normalize_and_log(request: Request, call_next):
    """Collapse duplicate slashes, then log every request including 404/405.

    The client's URLs are patched in place with slash padding (the dex string
    table is offset-addressed, so replacements must be byte-length identical),
    which produces paths like `/////device/register`. Normalizing here keeps the
    route table clean. Logging at middleware level also surfaces requests that
    match no route - exactly the ones that matter while mapping the boot
    sequence.
    """
    # ★ 2026-10-30 用户要求「抓输出」：**每一个**到达端口 80 的请求都追加
    #   一行到 logs/req_trace.log（毫秒时间戳 + 方法 + 路径）。
    #   目的是排除「服务端其实收到了、只是主日志没打出来」这种可能 ——
    #   这个文件只要有一行，就证明请求真的到了；一行都没有，就是客户端
    #   根本没发。诊断完可以删掉这段。
    try:
        import datetime as _dt
        with open(os.path.join(HERE, "logs", "req_trace.log"), "a",
                  encoding="utf-8") as _tf:
            _tf.write("%s\t%s\t%s\n" % (
                _dt.datetime.now().strftime("%H:%M:%S.%f")[:-3],
                request.method, request.url.path))
    except Exception:
        pass

    raw_path = request.url.path
    # ★ 2026-11-12 用户要求：不再折叠多斜杠，含 "//" 的路径直接 404。
    #   原来 re.sub(r"/{2,}", "/", ...) 会把 ///////////v1/list/16/470
    #   规范化成 /v1/list/16/470，再落到兜底路由 /{full_path:path} 回 200 ——
    #   那是外部扫描器在探接口，回 200 等于告诉对方「这个路由存在」。
    #   客户端本身发的都是单斜杠（data.unity3d baseUrl = http://ag2jp.xyz/），
    #   所以这里不会误伤正常流量。
    if "//" in raw_path:
        from fastapi.responses import JSONResponse
        return JSONResponse({"success": False, "error": "bad path"},
                            status_code=404)
    norm = raw_path or "/"

    # Which device's save this request reads and writes. Must happen before any
    # handler runs; the value is what _state()/_save_state() key on.
    _current_device.set(device_key(request))

    # Where this request came from. Used by the settings handler to hand out a
    # reachable `stat.url` (LAN address on WiFi, public hostname on 4G). Same
    # contextvar trick as _current_device, same reason: handlers keep their
    # (state, data) signature. ip_control.client_ip is the trusted one -- it
    # only believes forwarding headers from a loopback peer.
    try:
        _current_client_ip.set(ip_control.client_ip(request))
    except Exception:
        _current_client_ip.set("")

    # 账号体系要用的三样：原始 UA、路径、以及「本机可能是哪台设备」。
    # 全部包在 try 里 —— 它们是加速器，不是关键路径，解析失败绝不能影响服务。
    _current_path.set(norm)
    _current_ua.set(request.headers.get("user-agent", "") or "")
    _current_model.set(ua_model(request))
    if norm.startswith("/__admin"):
        # 运维从浏览器打开后台时，不该因为「他家出口 IP 恰好挂着某个玩家的
        # 租约」而跑去读写那个玩家的存档。后台的 state 端点走 _slot() 的默认
        # key，不经账号解析。
        _current_devid.set("")
    else:
        try:
            _current_devid.set(
                ip_control.lease_device(_current_client_ip.get()))
        except Exception:
            _current_devid.set("")

    # Access policy first (cheap), then the admin guard.
    denied = ip_control.check(request, norm)
    if denied is not None:
        print(f"[MW] {request.method} {norm} -> {denied.status_code} (ip policy)", flush=True)
        return denied

    # /__admin/* can rewrite the save, so it must not be reachable through the
    # public tunnel. See admin_guard for why the peer IP alone is not enough.
    blocked = admin_guard.check(request, norm)
    if blocked is not None:
        print(f"[MW] {request.method} {norm} -> {blocked.status_code} (guarded)", flush=True)
        return blocked

    response = await call_next(request)

    # Observe only what actually got served, so a denied address does not look
    # like a normal visitor in the table.
    if response.status_code < 400:
        try:
            ip_control.note(request, norm)
        except Exception as e:                      # never break serving over stats
            print(f"[ip] 记录失败: {type(e).__name__}: {e}", flush=True)
    shown = norm if norm == raw_path else f"{raw_path} -> {norm}"
    print(f"[MW] {request.method} {shown} -> {response.status_code}", flush=True)
    # ★ 2026-11-10 诊断：v1/list 的 URL 里那串斜杠到底来自哪个 host。
    #   客户端请求行只带 path，host 在 Host 头里 —— 不记这一行就永远看不到。
    #   只对 /v1/list 打，避免刷屏。
    if "/v1/list" in norm:
        print(f"[MW-HOST] host={request.headers.get('host', '')!r} "
              f"raw_path={raw_path!r} headers={dict(request.headers)}", flush=True)
    return response

BOOT = time.time()
COUNTER = {"n": 0}


# Beijing time, for anything shown to the operator. China has had no DST since
# 1991, so a fixed +8 offset is exact and avoids depending on tzdata.
# Log timestamps (_now_iso) stay UTC -- they are data, and mixing zones in a
# machine-readable log is how you get corruption.
CST = timezone(timedelta(hours=8))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _record(entry: dict, raw: bytes) -> None:
    # 2026-12-04 纯净交付：请求日志默认关闭。
    # 需要排查时注释掉这行即可恢复 requests.jsonl 与 raw/*.bin。
    return
    COUNTER["n"] += 1
    n = COUNTER["n"]
    entry["seq"] = n
    entry["at"] = _now_iso()

    # full fidelity copy of the body, for offline analysis
    with open(os.path.join(RAW_DIR, f"{n:06d}.bin"), "wb") as f:
        f.write(raw)

    with open(REQ_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    head = entry.get("body_text") or entry.get("body_hex", "")[:160]
    print(f"[{n:06d}] {entry['method']} {entry['path']} {entry['content_type']} "
          f"len={entry['body_len']} :: {head[:300]}", flush=True)


def _decode_body(raw: bytes):
    """Proteus bodies arrive gzipped once the crypto patch makes them plaintext."""
    if raw[:2] == b"\x1f\x8b":
        try:
            import gzip
            return gzip.decompress(raw).decode("utf-8")
        except Exception:
            return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


async def _handle(request: Request) -> JSONResponse:
    # The client abandons requests routinely - it retries on timeout, and on a
    # cold start it fires a large batch and gives up if the first pass is slow.
    # starlette raises ClientDisconnect out of .body() when that happens, which
    # used to propagate as a 500 and, worse, was the last thing in the log when
    # the process went down. Log it and return nothing useful.
    try:
        raw = await request.body()
    except Exception as exc:  # ClientDisconnect and friends
        print(f"[MW] {request.method} {request.url.path} 客户端提前断开: {exc!r}")
        return JSONResponse({"success": False}, status_code=499)
    body_text = _decode_body(raw)

    # ★ 2026-10-30 删掉了 [odd] 那组诊断日志。
    #
    #   它是 2026-10-16 为查「データ引継ぎ」三个按钮加的，注释里就写着
    #   「定位到之后删掉这段」。现在跟 catch_all() 里新加的 [catchall] 重叠，
    #   而且它对**所有**非常规路径都打（包括扫描器的 wp-login.php、.env 之类），
    #   一次扫描就能刷几百行。
    #
    #   职责改由 catch_all() 统一负责，它的判据更准：
    #     · 只记真实客户端（UnityPlayer / Dalvik / Android WebView）
    #     · 同一路径 60 秒只打一行
    #     · 只对「没匹配到任何路由」的请求生效（[odd] 是对所有非常规路径打）
    #
    #   body_text 仍然保留 —— entry 里要用（372 行起的请求记录）。

    # ★ 2026-10-22：记录「客户端最后一次说话是什么时候」。
    #   /page/repair 用它判断玩家到底是「连不上服务器」还是「连上了但卡在某一步」——
    #   这两种情况的修法完全不同，而服务端日志本身没有时间戳，光看行数分不出来。
    #   只记非本机来源（127./192.168. 是我们自己的探测 / 运维请求）。
    _cip = request.client.host if request.client else ""
    if _cip and not (_cip.startswith("127.") or _cip.startswith("192.168.")):
        _ACTIVITY["ts"] = time.time()
        _ACTIVITY["ip"] = _cip
        _ACTIVITY["path"] = request.url.path
        _ACTIVITY["method"] = request.method
        _ACTIVITY["count"] = int(_ACTIVITY.get("count") or 0) + 1

    entry = {
        "method": request.method,
        "path": request.url.path,
        "query": str(request.url.query),
        "client": request.client.host if request.client else None,
        "content_type": request.headers.get("content-type", ""),
        "headers": dict(request.headers),
        "body_len": len(raw),
        "body_text": body_text,
        "body_hex": raw[:512].hex(),
    }

    # decode the batch envelope when present, to make logs readable
    if body_text:
        try:
            parsed = json.loads(body_text)
            entry["json"] = parsed
            if isinstance(parsed, list):
                entry["batch_methods"] = [
                    e.get("method") for e in parsed if isinstance(e, dict)
                ]
        except json.JSONDecodeError:
            pass

    # ★★★ 2026-10-31 用户要求：「每次重进只要没有完成全部的教程，
    #   每次重进都是从第一个教程开始」。
    #
    #   客户端每次冷启动必调 POST /login，这是唯一的「重进」信号
    #   （HomeTutorialManager._progressDic 是内存态、不写盘，所以那边天然重来；
    #     但 userBase.tutorial 的 step 和 tutorial_story_index 是服务端存的，
    #     不重置的话重进会从上一次的中间步骤续上）。
    #
    #   只在 neomain 未完成（is_cleared == False）时重置：
    #       neomain.step            -> 0
    #       userBase.tutorial_story_index -> 0
    #   教程一旦 is_cleared=True，这里完全不动。
    if request.url.path == "/login":
        try:
            _st = _state()
            _ub = _st.get("userBase") if isinstance(_st, dict) else None
            if isinstance(_ub, dict):
                for _r in (_ub.get("tutorial") or []):
                    if not isinstance(_r, dict):
                        continue
                    if (_r.get("tutorial_id") == "neomain"
                            and not _r.get("is_cleared")):
                        _r["step"] = 0
                        _ub["tutorial_story_index"] = 0
                        _save_state()
                        print("[tutorial] 登录检测：教程未完成 -> 重置到第一段",
                              flush=True)
                        break
        except Exception as _exc:
            print("[tutorial] 登录重置失败: %r" % (_exc,), flush=True)

    # Build the reply BEFORE recording, for two reasons: _reply annotates entry
    # with the parsed api_calls / unknown_calls, and the response body is worth
    # keeping. Logging only the request is how a wrong-shaped response (the
    # flattened checkInterruptedData payload) stayed invisible from this side.
    reply = _reply(request.url.path, entry)

    # ★ 每个 Proteus 响应都要带这两个头 ——
    #   `MeloNetworkManager.PostConnectionTask` @0x18199E0 在**每条连接结束后**
    #   从响应头里读它们（键存在字段 0x18 / 0x20，ctor @0x1819FE8 / 0x1819FF0）：
    #     0x1819A2C  ldr x1,[x20,#0x18]  ; key = 'x-server-time'
    #     0x1819A94  bl  0x2D238CC      ; UInt64.TryParse
    #     0x1819AA8  bl  0x15E6118      ; TimeInfo.GetTimeInfo().UpdateServerTime(ulong)
    #     0x1819AB0  ldr x1,[x20,#0x20]  ; key = 'x-master-version'
    #     0x1819B18  bl  0x1D327B0      ; MasterVersionInfo...UpdateMasterVersion(string)
    #   不返回的后果：客户端**永不校准服务器时间**（时钟偏差会影响日期/倒计时类
    #   功能），主数据版本变更检测也不生效。此前服务端一个都没给过。
    #
    #   ★★★ `x-server-time` 必须是 **Unix 毫秒**（2026-10-08 修正，原写秒是错的）。
    #
    #   证据链（全部反汇编实证）：
    #     TimeInfo.get_Now() @0x15E5900
    #       0x15E5958  bl  GetLocalUnix()          ; x0 = 本地时间
    #       0x15E595C  ldp x8, x9, [x19, #0x10]    ; x8=_serverTime(0x10) x9=_localTime(0x18)
    #       0x15E5964  add x8, x8, x0
    #       0x15E5968  sub x0, x8, x9              ; Now = _serverTime + (localNow - localTime)
    #     → **Now 的量纲完全由 _serverTime 决定**（括号里是极小的流逝量）。
    #     TimeInfo.UpdateServerTime(ulong) @0x15E6118
    #       0x15E6154  str x20, [x19, #0x10]       ; _serverTime = 入参，★原样存，不做换算
    #
    #   而主数据里的时间戳是**毫秒**：`vr_karaoke.conditions.time[].start`
    #   = 1626760800000（2021-07-20），`userBase.next_day_time` = 4102444800000（2100）。
    #   `TimeInfo.IsTargetInside(ConditionTimeResponseData)` @0x15E5FA4 直接
    #   `cmp now, start` 不做换算 → 量纲必须一致。
    #
    #   发「秒」的后果（实测症状）：Now ≈ 1.79e9 而 start = 1.626e12 →
    #   所有带 time 条件的行全被判 false → `VRKaraokeSelectDisplay.FilterInfoList`
    #   返回空表 → `_infos.Count == 0` 且 `_selectIndex == 0`
    #   → `_CheckIcon()`/`_PlaySampleMusic()` 的 `cmp w8, w19; b.hi` 不成立
    #   → ArgumentOutOfRangeException → **VRKTV 界面进不去**。
    #
    #   注：`end == 0` 语义是「无限」而非「0」——
    #   0x15E6010  sub x8, x19, #1 → 0xFFFF...FF（无符号极大）→ 恒满足。
    #
    #   `x-master-version` 故意给**空串**：`UpdateMasterVersion` 的语义是
    #   `_changed = !(new 为空) && old != new`（MasterVersionInfo，dump.cs:513035）。
    #   给空串 → `_changed` 恒为 false，即「版本没变」。我们的主数据是静态的、
    #   本来就不会变；给一个非空固定值反而会让客户端**第一次**看到时置
    #   `_changed = true`，可能触发一次主数据刷新流程 —— 那是我们不需要的行为。
    reply.headers["x-server-time"] = str(int(time.time() * 1000))
    # ★ 已还原成空串（2026-10-05）：临时给非空值本意是逼客户端重拉一次主数据，
    #   但那会让**每次启动都重下 72 MB** —— 属于「影响游玩」，违反用户定的宗旨。
    #   空串 → `_changed = false` → 客户端用本地缓存，启动最快。
    # ★★ 对照实验（2026-10-14）：临时给非空值，验证「空串是否就是
    #   客户端 10-05 起不再发 /login + /api 的原因」。验证完改回 ""。
    #
    # ★★★ 2026-10-17 21:10：从 "1" 改成 "2"。
    #   探塔/探索那些改动回滚后客户端还是进不去，怀疑它本地缓存了旧主数据。
    #   `UpdateMasterVersion` 的语义是 `_changed = old != new`，
    #   所以这个值只会在**第一次**看到时触发一次重拉（72.6 MB），
    #   之后 old == new 就不再拉 —— 不是每次启动都重下。
    #   ★ 冲掉缓存后如果确认修好，可以保持 "2" 不动。
    # ★★★ 2026-10-17 23:30：从 "2" 推到 "3"。
    #   这一格不是随便推的 —— TitleManager.<TitleTask>d__30.MoveNext 里：
    #       0x1910F4C  bl  IsChangedMinorVersion(masterVersion, projectVersion)
    #       0x1910F64  tbz w22, #0, #0x1910fc8   ; 没变就跳过
    #       0x1910F70  bl  RequestRemoveBattleInterrupt(false)
    #       0x1910FA8  bl  ClearBattleResumeData()   ← 删掉设备上的续战记录
    #   也就是说**主数据 minor 版本一变，客户端自己就把本地战斗记录扔掉**。
    #   这正是「战斗记录退出后自己清掉」的官方机制，比任何补丁都干净。
    #   代价：客户端会重拉一次主数据（72.6 MB，一次性），之后 old == new 就不再拉。
    # ★★★ 2026-10-20 00:30：从 "5" 推到 "6"。
    #   本次往 master 里新增了 pvp_active_skill(452) / pvp_passive_skill(164) /
    #   pvp_inherence(5) 三张表。客户端本地缓存着旧的三张空骨架，
    #   不推版本号就不会重拉，PvP 灵鳞板仍然会因为 SkillInfo=null 崩。
    #   一次性代价：重下 72.6 MB 主数据。
    # ★ 2026-10-20 00:45：推到 "7"。
    #   "6" 那次下发的 pvp_inherence 和普通 inherence 撞键（pvp_charm_up_1），
    #   MasterInfo..ctor 抛 ArgumentException 后**仍然执行了 save master to local**
    #   （日志顺序 00:39:35.486 save -> .685 异常），坏数据已进本地缓存，
    #   必须再推一次版本号让它重拉正确的表。
    # ★ 2026-10-20 01:10：推到 "8"。
    #   服装盘（memory_board.memories[].detail.pvp_active_skill_ids）引用的是
    #   另一套 1315 个 ID，和 card 表的 452 个完全不重叠；"7" 那次没覆盖到，
    #   点服装盘节点仍然 NRE（_GetSkillChangeAnimation -> SkillThumbController）。
    #   本版 active 1767 / passive 536，覆盖两处全部 ID。
    # ★ 2026-10-20：推到 "9"。
    #   扭蛋推荐轮播（gacha_series.recommends）移除了 15 张「天月的Alterna」卡，
    #   主数据变了，不推版本号客户端不会重拉。
    # ★ 2026-10-20："9" -> "10"。
    #   上一版只删了「天月」，同一活动的「月夜」词条还留着，用户指出后补删 5 张。
    # ★ 2026-10-20："10" -> "11"。tower 主数据清空（虚拟塔不再在主线任务区显示）。
    # ★ 2026-10-20："11" -> "12"。
    #   quest_chapter[*].movie_resource_ids 填上章节序列帧（3~4 张）——
    #   QuestChapterInfoView.UpdateView 只有这个列表非空时才
    #   _chapterTexture.SetTextures()，否则去加载不存在的章节影片 -> 黑区。
    #   quest_season "main" 的 quest_chapter_ids 去掉 vtc_1（虚拟塔）。
    # ★ 2026-10-20："12" -> "13"。
    #   tower.data 恢复 vtc_1 一行（term start=0/end=1/close=1 -> ENABLE 期），
    #   否则总览页虚拟塔图标点不动、进去黑。
    # ★ 2026-10-20："13" -> "14"。
    #   13 的 term 填成 end=1/close=1（按 !challenging&&!showResult 理解），错了：
    #   跳转表 0x311EAD4 显示 ENABLE(1) = challenging || showResult。
    #   改成 end=4102444800000 -> challenging=true -> ENABLE=true，塔才进列表。
    # ★ 2026-10-20："14" -> "15"。
    #   evt_revival_01.event_option.exchange_id = "exchange_cmn"。
    #   它是唯一 display_type==3(REVIVAL) 的 area，exchange_id 为空导致
    #   GetAreaRewardCardInfo 返回 null -> 相册(CardArchiveDisplay)排序 NRE 卡死。
    # ★ 2026-10-20："15" -> "16"。
    #   settings: arena/colosseum 的 top_banner_image_path 对调
    #   （arena -> colosseum_top_bn，colosseum -> arena_top_bn），用户要求先换再看。
    # ★ 2026-10-20："16" -> "17"。
    #   exploration.data[*].mode.type "EXPLORATION" -> "QUEST"。
    #   ExplorationInfo.type 是 StageMode 枚举（dump.cs:504932），
    #   StageMode 只有 QUEST=0 / STORY=1；"EXPLORATION" 是 BattleType 的值，
    #   Enum.Parse 抛 "Enum Parse Failed! type:StageMode value:EXPLORATION"（客户端日志 ×3）。
    #   stage 表 415 行全部用 "QUEST"，所以探索也按 QUEST 填。
    # ★ 2026-10-20："17" -> "18"。
    #   新增 15 行「剧情」stage（main2_01_story … main4_03_story）。
    #   QuestStageContent.SetupStageInfo @0x1864A18 按 StageModeInfo.type(0x18) 分流：
    #     == STORY(1) -> storyStages（关卡选择「剧情」标签）
    #     != 1        -> battleStages（「战斗」标签）
    #   原有 415 行 mode.type 全是 QUEST，所以剧情标签一直是空的。
    #   story_data_id 指向 offline_stories.json 的剧本 key。
    # ★ 2026-10-20："18" -> "19"。
    #   area.<main2/3/4>.stages.NORMAL 挂上 15 个 *_story id。
    #   AreaInfo.stageIds(0x28) 是 MasterInfo.GetStages(areaId) @0x15BC4C0 的唯一来源，
    #   光往 stage 表里加行取不到（18 版实测：剧情标签仍然空）。
    # ★ 2026-10-20："19" -> "20"。
    #   补齐 main1 / main5 / main6 / main7 / main8 的剧情 stage（各 12 行，共 60）。
    #   剧本 key 用离线树里的**章节剧情表** main_NN_YY ——
    #     main_01_01 = 第1章前編 第1話 … main_08_14 = 第8章後編 第14話（共 205 条，
    #     main_00 ~ main_14 每章 14 话）。之前用 ^main\d+_ 正则漏了这种两段格式，
    #     误判成「main1/5-8 没有剧本」。
    # ★ 2026-10-20："20" -> "21"。
    #   ① quest_chapter.sub_title 填离线树里的章节名
    #      （第1章 ようこそ妃十三学園へ … 第8章 2人の生還者）。
    #   ② 253 个活动 stage 的 mode.story_data_id 填上剧本 key
    #      （evt_eve_1607_01_01 -> eve_1607_01_01）。活动 area 的 type=1，
    #      在 SetupStageInfo 里走 battleStages 分支，所以剧情只能挂在
    #      stage.mode.story_data_id 上，不能靠「剧情」标签。
    # ★ 2026-10-20："21" -> "22"。
    #   ① quest_chapter.sub_title 汉化（欢迎来到妃十三学园 / 寻找吸血鬼 / …）。
    #   ② 存档 userStage 补了 75 条 *_story 通关记录，避免剧情关把通关率拉低
    #      （第8章 12→24 分母，100% 掉到 50%）。
    # ★ 2026-10-20："22" -> "23"。
    #   补第 9~14 章（离线树里 main_09 ~ main_14 的剧本，共 6 章 × 12 话）。
    #   只做剧情关（72 行 mode.type=STORY），没有可打的战斗关 ——
    #   离线树只有剧本，没有这几章的 stage 战斗数据。
    #   area / quest_chapter / quest_season 都补上了，章节缩略图和序列帧
    #   （img_ui_list_main_09_thm … main_14_thm）在 octo 里本来就有。
    # ★ 2026-10-20："23" -> "24"。
    #   ① 146 个剧情 stage 的 background 填上剧本里第一个 [bg src=img_bg_xxx]。
    #      StoryStageCellController.Setup @0x1BBC6BC 调 StageInfo.get_background()
    #      再 SetBackground() -> TextureAssetLoader.LoadAsset —— 那是贴图加载器，
    #      所以剧情关要填 img_bg_xxx（战斗关填的 bg_xxx 是场景 prefab，加载不出来）。
    #   ② 存档 userStage 补 72 条第9~14章剧情关的通关记录，通关率拉满。
    # ★ 2026-10-20："24" -> "25"。
    #   ① quest_season 拆成两行：main=第1部(main1~8) / main2=第2部(main9~14)。
    #      QuestSeasonMasterResponseData.name 就是部名，MasterInfo.GetQuestSeasonList @511988。
    #   ② quest_chapter.description 填了 14 章的剧情简介。
    # ★ 2026-10-20："25" -> "26"。
    #   campaign.data[0].values 清空成 [] —— 去掉章节页那个「获得EXP/经验值2倍！」标签。
    #   链路（反汇编实测）：ChapterInfo.UpdateView @0x180E7C0
    #       MasterInfo.GetCampaignInfo(areaId) -> cmp w8,#1 ; b.lt 跳过
    #       GetCampaignText(list, QUEST) @0x1BCAD9C -> String.IsNullOrEmpty
    #       -> 0x180E81C  mov w1,wzr  -> GameObject.SetActive(false)  （空串即隐藏）
    #   CampaignInfo..ctor @0x1B66BDC 对 values==null 有 cbz、0x1B66BE4 对 Length<1
    #   有 b.lt —— 空数组安全。副作用：经验加成也一并回到 1 倍（同一份数据）。
    # ★ 2026-10-21：31 = 第 1 章复原（moka02 回 bg_1510_funsuikoen, z=30.8）
    # ★ 2026-10-25：40 -> 41。两件事：
    #   ① inherence 表里 5 条 pvp_*_up_1（charm/confusion/lost/poison/
    #      poison_double）**全是同一份桩**：name 都叫「全体敌人防御DOWN20%
    #      (3回合)」，detail 都写 inherence_type=36（敌人防御DOWN）。
    #      客户端按 inherence_type 判「同系统主辅助技能重复」-> 大奖赛 9 个
    #      卡位只能填 7 张。改成 38/39/40/41/47 五个不同系统。
    #   ② pvp_inherence 表里我曾误加 5 条 `_1`（inherence 表本来就有），
    #      SetupInherence 合并两表时 ArgumentException: An item with the same
    #      key has already been added. Key: pvp_charm_up_1 -> 白屏。已删除。
    #      和 "6"->"7" 那次一样，异常前已经 save master to local，坏数据进了
    #      客户端本地缓存（本次日志 956/961、1014/1019、1072/1077 行：
    #      每条都是 save 先、异常后），必须再推一次版本号让它重拉。
    #   ③ 存档侧同时补了 119 张辅助位卡的 pvp_passive_skill_release_count
    #      （{0,0} -> {1,1}，技能 id 一直在、只是等级 0 被当成未解锁）。
    # ★ 2026-10-25：41 -> 42。**辅助位判重的真正根因**（反编译确认，不是推测）：
    #   PvpDeckEditContent.SetCardOverray @0x1604AD8
    #       cmp  w23, #3        ; position == ASSIST
    #       bl   #0x1707058     ; card.GetPvpPassiveSkillsInfo()
    #       bl   #0x1876d6c     ; assistSkills.get_skill1Info() -> SkillInfo
    #       bl   #0x2c94da0     ; otherAssistMainSkillCategoryList.Exists(pred)
    #       mov  w8, #0x10      ; 命中 -> 该卡不可选
    #   <SetCardOverray>b__3(string assistSkillId) @0x1C98FAC
    #       ldr  x0, [x0, #0x10]  ; this.assistSkills
    #       bl   #0x1876d6c       ; get_skill1Info()
    #       ldr  x1, [x0, #0x90]  ; SkillInfo.assistCategory  (偏移 0x90)
    #       b    #0x259497c       ; string.Equals(assistSkillId, assistCategory)
    #   -> 两个辅助位的 assistCategory 相同就报 pvp_deck.assist_category_same_warning。
    #      而 pvp_passive_skill.category **536 行全是空串**，所有技能的类别都是 ""，
    #      所以只能填进 1 个辅助位（3 战斗 + 3 更换 + 1 辅助 = 7 张，和实测一致）。
    #   修法：category 填技能自己的 id（536 个唯一值 -> 119 张辅助卡 77 个类别）。
    #   41 那次改的 inherence_type / release_count 都不是判重依据，白改了一轮，
    #   但那两项本身是真实缺陷，保留。
    # ★ 2026-10-25：42 -> 43。**GP 技能 effect_list 全空**（用户「攻击按键用不了」）。
    #   pvp_active_skill 表 1767 行的 effect_list 全是 []、resource_id 384 行空。
    #   客户端要靠 effect_list 找 skill_effect 算伤害 / 播动作，空列表 = 技能
    #   没有任何效果 -> 战斗里攻击按键点了不响应。
    #   修法：GP 技能的 id = 主线 skill_id + `_ss` 后缀，
    #        sio_04_green_007_01_ss  <->  sio_04_green_007_01
    #   去掉后缀查 skill 表，命中就把 resource_id 和
    #   skill_level_list[0].effect_list 复制过来（只补空字段）。558 个命中，
    #   effect_list 从 0 -> 558。
    #   普攻桩 pvp_atk_one_1_100_*（5 个属性）不在主线表里，单独补
    #   effect_list=['atk1_0']；**resource_id 故意留空** —— 它是 5 个属性共用
    #   的单一 id，填任何具体角色的动画都会让所有角色用同一个普攻动作，
    #   留空由客户端按卡自己的 skill0 找。
    #   合计 effect_list 非空 563 / 1767；剩下 1204 个是 GP 专属技能，主线没有
    #   可参照的数据，保持空。
    reply.headers["x-master-version"] = _master_version()
    # ★ 2026-11-11 方案 A：复位放在这里 —— 响应头已经取过值，本次响应里
    #   客户端看到的是复位前的版本，下一次请求才会看到空串。
    # ★ 2026-11-11：这里不再复位。复位推迟到客户端下一次冷启动的
    #   device 握手（见 _reply 开头），保证同一轮会话里版本号恒定。
    #   （旧代码在响应头写出后立刻复位，客户端后续请求会读到空串 ->
    #     MasterVersionInfo 中途翻转 -> client.master_version -> 主页空引用。）

    try:
        entry["resp_text"] = reply.body.decode("utf-8", "replace")[:2000]
    except Exception:
        pass
    # ★ 2026-10-05 用户要求：**删除请求日志** —— 不再写 logs/requests.jsonl
    # 和 logs/raw/*.bin。原来是 `_record(entry, raw)`。
    # ⚠️ 副作用：以后想知道客户端发了什么/服务端回了什么，只能看 stdout
    #    （start_server.ps1 重定向的 logs/server_v4.log）和设备端 app_log。
    if entry.get("resp_text"):
        print(f"     -> {entry['resp_text'][:300]}", flush=True)
    return reply


def _jresp(obj) -> Response:
    """Serialise a response body, preferring the low-memory path.

    Only worth using for the huge ones (the 170-call boot batch is ~72 MB);
    the small routes can keep plain JSONResponse. See the import comment for
    the numbers. Any orjson failure falls back rather than 500ing.
    """
    if orjson is not None:
        try:
            return Response(orjson.dumps(obj), media_type="application/json")
        except Exception as exc:  # noqa: BLE001 - never break a response over this
            print(f"[json] orjson failed, falling back to stdlib: {exc!r}")
    return JSONResponse(obj)


def _server_version() -> str:
    """客户端标题界面显示的版本号。

    ★ 2026-10-30 用户要求「游戏标题界面的编号恒为 ver7.0.1」。

      显示链路（反汇编实证，写在下面 /login 的注释里）：
          /login 响应头 x-server-version
            → ProteusLoginResponse.OnSuccess @0x23C2520
              0x23C25E4 从 header 取 'x-server-version'
              0x23C2624 str x19,[x8,#8]  → ProteusData._serverVersion
          → 标题界面读 _serverVersion 显示

      所以**改服务端就能改标题显示，不用重打包 APK**。

      读文件而不是写死：以后调版本号只改 server_version.txt，
      不用重启（重启 30 秒会打断在线玩家）。文件不存在就回退 5.9.1。
    """
    try:
        with open(os.path.join(HERE, "server_version.txt"), "r",
                  encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    except OSError:
        pass
    return "5.9.1"


def _reply(path: str, entry: dict) -> JSONResponse:
    """Minimal well-formed answers so boot can progress while we learn."""
    # ★ 2026-11-11：上一轮全量 master 下发完成后的复位，推迟到客户端
    #   **下一次冷启动的第一个请求**（/api/v1/device application.check）。
    #   这样整轮会话里 x-master-version 恒定，客户端不会中途撕裂。
    #
    # ★★★ 2026-11-21 用户要求：**客户端每次启动都重拉全量 master**。
    #   握手是每次冷启动的第一个请求，在这里换一个新版本号：
    #   客户端 MasterVersionInfo._before 每次启动都是空，见到非空版本
    #   就 _changed=true，走全量下载。同一轮会话里只有这一次 bump，
    #   后续 /api 都返回同一个版本，不会中途撕裂成 client.master_version。
    if path.rstrip("/").endswith("/api/v1/device"):
        # ★ 2026-11-30 用户拍板：**临时关闭**「每次启动重拉全量 master」。
        #   原因：云手机/慢网络上 120 张表 73 MB 拉不完，客户端报
        #   `title start failed` 卡在标题，任何功能（含照片上传）都测不了。
        #   恢复办法：在服务端根目录建一个空文件 `master_rebump_on.txt`，
        #   下次握手就会恢复成「每次 bump」的行为，不用改代码。
        if os.path.exists(os.path.join(HERE, "master_rebump_on.txt")):
            new_v = "r%d" % int(time.time())
            if _set_master_version(new_v):
                print("[master] 新会话握手，版本号 -> %s（客户端重拉全量）" % new_v,
                      flush=True)
        if os.path.exists(MASTER_RESET_FILE):
            try:
                os.remove(MASTER_RESET_FILE)
            except OSError:
                pass
    if path == "/login":
        # ★ 两个响应头是必须的，不是装饰 ——
        # `ProteusLoginResponse.OnSuccess` @0x23C2520 从**响应头**里读它们：
        #   0x23C2570  ldr x8,[x8,#0x210]  ; -> 0x432EE68 'x-ticket'（小写）
        #   0x23C2584  bl  0x2AE38A8       ; 从 header 字典里取
        #   0x23C25B8  ldr x8,[x8,#0x4f8]  ; -> ProteusData 的 Il2CppClass
        #   0x23C25C4  str x21,[x8]        ; ProteusData._accessToken  = 它
        #   0x23C25E4  bl  ...             ; 再取一次（'x-server-version'）
        #   0x23C2624  str x19,[x8,#8]     ; ProteusData._serverVersion = 它
        #
        # 之后每个 Proteus 请求都带 `X-Ticket: <AccessToken>`
        # （RequestProteusAPI.GenerateHeaderParameter @0x23C3B20 的
        #   0x23C3BAC bl get_AccessToken -> 塞进 header 字典）。
        # 我们只回 {"success":true}、没有这两个头时它永远是 null，
        # 症状就是 Android 日志里的：
        #   W System : Ignoring header X-Ticket because its value was null.
        #
        # 服务端自己不校验这两个值（没有任何 handler 读 X-Ticket），
        # 但给上才是完整实现 —— 客户端也确实会把它们发回来。
        # ★★ `firebase_token` 不是可选装饰，缺了整条 Firebase 链路就断（2026-10-15 补）：
        #
        #   LoginResponseDto { bool success; string firebase_token; }   (dump.cs:492392)
        #     → LoginConnection.<CreateRequest>b__3_0(bool success, string fbToken) @0x15AB4C0
        #     → MeloDataManager.UpdateFireBaseToken @0x162A994
        #     → MeloDataManager._fireBaseToken @0x120
        #     → FireBaseManager._Authentication @0x1C202F0
        #         0x1C20360  ldr  x20, [x0, #0x120]     ; _fireBaseToken
        #         0x1C2036C  bl   IsNullOrEmpty
        #         0x1C20370  tbz  w0, #0, #0x1c20388   ; 空 → 直接 return，永不登录
        #     → FirebaseAuth.SignInWithCustomTokenAsync
        #     → 成功回调 b__14_0 @0x1C20B0C 才 `strb w8, [x20, #0x20]`（_isAuthenticated = true）
        #
        # 少了它 → IsInitialize 恒 false → `d__17` 在 0x1C211F8 直接短路到失败回调，
        # 症状是「设置最佳照片」弹「上传失败。」且**一次请求都不发**（桩日志零新增）。
        # 值本身不校验：桩服务收到 signInWithCustomToken 就回一个 idToken。
        return JSONResponse(
            {"success": True,
             "firebase_token": "ag2-local-firebase-token-0001"},
            headers={
                # 值本身服务端不校验（没有任何 handler 读 X-Ticket），
                # 和 parrot_config.json 给客户端的 user token 保持一致即可。
                "x-ticket": "ag2-local-usertoken-0001",
                # ★ 2026-10-30 改成读 server_version.txt（默认 5.9.1）。
                #   客户端拿它当 ProteusData._serverVersion，标题界面就显示这个。
                "x-server-version": _server_version(),
            },
        )
    if path == "/setting":
        return JSONResponse({"success": True})
    # There are TWO parallel interrupted-data APIs in the client, and this route
    # is the *second* one - do not "fix" it into the first:
    #
    #   Melo.Api.UserCheckInterruptedDataResponse  IApiResponseMethod<MeloResponseDto>
    #       -> MeloApi wrapper; payload lives at MeloResponseDto+0xFC0
    #   Network.BattleCheckInterruptedAPI          AbstNonLoginApi<BattleCheckInterruptedResponseDto>
    #       -> raw DTO, NO MeloResponseDto envelope
    #
    # The client calls the second one (TitleManager.CheckBattleInterrupted ->
    # BattleCheckInterruptedConnection), so the body is the bare DTO:
    #
    #   BattleCheckInterruptedResponseDto : ProteusAPIDto { public bool is_valid; }
    #
    # is_valid feeds TitleManager.<CheckBattleInterrupted>d__32 straight through
    # to its callback:
    #   0x190E8DC  cmp  w8, #0        ; w8 = is_valid
    #   0x190E8E0  cset w1, ne        ; onComplete(isValid, state)
    # and `state` is decided purely by whether the DEVICE has local battle
    # resume data (1 = EXPIRED when it does, 2 = OTHER when it does not);
    # VALID(0) is never produced. When is_valid is false the title screen
    # concludes the interrupted session is not resumable and offers to destroy
    # it - which is the "他の端末でクエスト中の可能性があります" dialog that
    # showed up on every launch. Answering true says the session is resumable,
    # so there is nothing to destroy and the dialog is skipped.
    # ★ 恒回 True（「可续行」）。
    #
    # False 会让客户端弹出「他の端末でログインしたため、バトル中のデータが
    # 破壊されました」这个销毁确认框 —— 而且**只要本地还有战斗记录就每次启动
    # 都弹**（客户端源码注释里写着 "showed up on every launch"），玩家每次
    # 进游戏都要点一下，很烦。
    #
    # 2026-10-07 那次「点开始游戏回标题」曾经让人以为 True 是元凶，其实不是：
    # 真正的原因是客户端本地留着一条旧的战斗记录（main1_12），而服务端把它的
    # 卡组数据当成"必须原样回放"。但 main.py:_deck_for() 早就有兜底 ——
    # 卡组丢了会用 zlib.crc32 重算出**同一份**卡组（pick_deck 是确定性的，
    # 不是每进程加盐的 hash()），所以重启并不会让结算失败。
    #
    # 那条残留记录已经通过 /removeInterruptedData 销毁了；本地干净时 True 与
    # False 没有区别（都不弹框），但 True 不会在真中断时逼玩家点确认。
    if path == "/checkInterruptedData":
        # ★★★ 2026-10-18：真正的中断续战判定（不再是恒 True）。
        #
        # 客户端把**设备本地存的 token** 发上来 —— 请求体是扁平的 12 个字段：
        #   token / parrot_device_token / arena_token / quest_token /
        #   colosseum_token / exploration_token / exploration_battle_token /
        #   festival_token / pvp_token / pvp_gp_token / pvp_gp_id /
        #   pvp_simulation_token
        # 服务端只认自己 questStart 时发出去的那一个（state["_quest_tokens"]）：
        #
        #   questStart -> state["_quest_tokens"][stage_id] = token
        #   questEnd   -> pop 掉
        #   本接口     -> token 还在表里 = 真的能续；否则 = 已结算/从未开始
        #
        # 恒回 True 的老写法会让客户端拿**孤儿记录**去结算一场服务端
        # 根本不认的战斗（2026-10-17 的 vtc_1_05 死循环就是这么来的：
        # 客户端 questEnd 校验失败 → 回标题 → 本地记录不删 → 再启动重复）。
        try:
            req = json.loads(entry.get("body_text") or "{}")
        except Exception:
            req = {}
        qt = ""
        if isinstance(req, dict):
            qt = req.get("quest_token") or ""
            _d = req.get("data")
            if not qt and isinstance(_d, dict):
                qt = _d.get("quest_token") or ""
        st = _state()
        known = st.get("_quest_tokens") or {}
        #
        # ★★ 2026-10-18：qt 为空（客户端根本没有本地续战记录）时回 True。
        #
        # 反汇编依据（TitleManager.TitleTask MoveNext）：
        #   0x1910DD4  w9 = state
        #   0x1910DE4  cmp w9, #1 ; b.eq 0x191195C   -> ClearBattleResumeData()
        #   0x1910DEC  cmp w9, #2 ; b.ne 0x19107D8   -> state 0 = 正常继续
        #   0x1910E50  bl ConfirmLoginByBattleInterrupted(...)  <- state 2 才弹窗
        #
        # 而 CheckBattleInterrupted 里 state 的取法：
        #   is_valid == true                 -> state 0
        #   is_valid == false + 本地有记录    -> state 1（清本地孤儿数据，不弹）
        #   is_valid == false + 本地无记录    -> state 2（弹「他端末で…」）
        #
        # 所以「本地没有记录」时回 false 必然弹窗。回 true 则走 state 0，
        # 客户端不做任何恢复/清理，直接登录。
        # 有本地记录时仍按真实 token 校验（无效 -> state 1 清掉孤儿数据），
        # 保留 2026-10-17 那次的修复。
        # ★★ 2026-10-23：只看 quest_token 不够 —— GP（衣装大奖赛）的中断记录
        #   走的是 `pvp_gp_token`，服务端看不见它，于是对「本地有 GP 续战记录」
        #   的设备仍回 True（state 0 = 一切正常，不做恢复也不清理）。客户端随即
        #   进 GameScene 重放那场战斗，而 BattleManager 在 BattleLoop 里抛
        #   BattleCharacterInfo.get_name() NRE，永远卡在战斗场景。
        #
        #   现在的判据：
        #     一个 token 都没有            -> True  （干净启动，state 0）
        #     有 token 但 quest_token 对不上 -> False（state 1：清本地孤儿记录，不弹窗）
        #     quest_token 有效             -> True  （真的续战）
        #   注意不能只看 qt 是否为空：qt 空 + gp_token 非空正是这次的情形。
        _other_tokens = []
        if isinstance(req, dict):
            # ★★ 2026-10-23：**不要**把 token / parrot_device_token 算进来。
            #   它们是设备登录凭证，客户端每次请求都带、永远非空，一旦当成
            #   「中断战斗记录」，_any 恒为真、ok 恒为 False，于是本地干净的
            #   设备也被判成 state 2，每次启动都弹「他の端末でクエスト中の
            #   可能性があります」。只认真正的战斗会话 token。
            # ★★★ 2026-10-31 修 bug：`pvp_gp_id` 绝对不能进这个列表。
            #   它的值是 `gp_local_01`（大奖赛编号），不是战斗 token；
            #   下面 `all(_v in _known_set ...)` 里它永远不可能命中，
            #   于是代表战一开战 /checkInterruptedData 就恒判 False，
            #   客户端弹「由于通信中途断开…战斗中的数据已被丢弃」并丢掉整场战斗，
            #   结算 pvpEndGp 永远发不出去。
            #
            #   实测日志（2026-10-31 23:41）：
            #     other=[('pvp_gp_token','4a28c26d...'), ('pvp_gp_id','gp_local_01')]
            #     -> False
            #   而 pvp_gp_token 本身是登记过的（pvpStartGp -> _register_battle_token），
            #   去掉 id 后就能正确命中。
            # ★★★ 2026-11-17 用户拍板：`exploration_token` 不是战斗 token，不参与判定。
            #   实测客户端每次启动都带 exploration_token='exp-map_wht_ene0000_00_m1-1'
            #   —— 这是客户端自己按 exp-<地图id>-m1-N 生成的地图会话 id，
            #   服务端 explorationGet 从来不下发也不登记它（探索不走 questStart/questEnd）。
            #   于是 known=[] 永远对不上 -> 恒 False -> 每次启动都调
            #   /removeInterruptedData 清服务端，而客户端本地的记录清不干净，
            #   形成「本地白图 vs 服务端红图」的长期不一致。
            #   真正的探索**战斗**中断记录走 exploration_battle_token，仍保留在列表里。
            for _k in ("arena_token",
                       "colosseum_token",
                       "exploration_battle_token", "festival_token",
                       "pvp_token", "pvp_gp_token",
                       "pvp_simulation_token"):
                _v = req.get(_k)
                if _v:
                    _other_tokens.append((_k, _v))
        # ★★★ 2026-10-25 修 bug：原写法
        #       _any = bool(qt) or bool(_other_tokens)
        #       ok = (qt in known) if _any else True
        #   qt 为空、只有 pvp_token 时 _any 恒真，然后拿**空字符串**去 known 里
        #   找，结果恒 False —— 于是 GP/竞技场一开战就被判成"中断"、直接退回标题。
        #   实测日志：pvp_token='8259572c...' 明明就在 known 里，却返回 False。
        #   正确做法：qt 空时改判**其他战斗 token**，全部命中才算有效。
        _known_set = set(known.values())
        if qt:
            ok = qt in _known_set
        elif _other_tokens:
            ok = all(_v in _known_set for _, _v in _other_tokens)
        else:
            ok = True
        print(f"[battle] checkInterruptedData quest_token={qt!r} "
              f"other={_other_tokens[:4]} "
              f"known={list(known.values())[:4]} -> {ok}", flush=True)
        return JSONResponse({"is_valid": ok})
    if path == "/removeInterruptedData":
        # DTO: BattleRemoveInterruptedResponseDto : ProteusAPIDto { bool success; }  // 0x10
        # 2026-10-17 之前回的是 is_valid（字段名错）→ 客户端永远认为销毁失败。
        st = _state()
        st.pop("_quest_tokens", None)
        st.pop("_quest_decks", None)
        _save_state()
        print("[battle] removeInterruptedData: 已清空 _quest_tokens/_quest_decks",
              flush=True)
        return JSONResponse({"success": True})
    # Proteus batch: the body is an object keyed by call name, each entry
    # {method, data:{key,hash}, sequence}. The reply is a MeloResponseDto whose
    # fields are named after those same keys, so echo them back.
    #
    # Two different sources, and keeping them apart is the whole point:
    #   masterGet      -> master_config.json, immutable, never written
    #   everything else-> user_state.json overlay, mutable, this is the account
    if path == "/api":
        resp = {"success": True}
        try:
            req = json.loads(entry.get("body_text") or "{}")
        except json.JSONDecodeError:
            req = {}
        if isinstance(req, dict):
            # ★ 2026-10-25：确认客户端**有没有真的重拉主数据**。
            #   客户端只在 `x-master-version` 变了时才重拉（72.6 MB），拉的时候
            #   每张表都是一次 method=="masterGet" 的调用。没有这条日志时，
            #   「客户端用的是新 master 还是本地旧缓存」全靠猜 —— 改完数据
            #   看不到效果，根本分不清是数据错了还是根本没下发。
            _mg = [k for k, v in req.items()
                   if isinstance(v, dict) and v.get("method") == "masterGet"]
            if _mg:
                print("[master] 客户端重拉主数据 %d 张表: %s"
                      % (len(_mg), sorted(_mg)[:8]), flush=True)
                # ★ 2026-11-04：推一次新 master（改过 quest_chapter）后，客户端
                #   冷启动会全量重拉（实测一次 120 张表）。拉完必须把版本号
                #   复位成 "-"，否则 MasterVersionInfo 的 _before 每次启动都是
                #   空 → _changed 恒真 → 每次冷启动都重拉 73 MB（见 165 行注释）。
                #   这里用「一次请求里 ≥100 张 masterGet」判定全量拉取完成。
                if len(_mg) >= 100 and _master_version():
                    # ★ 2026-11-11 方案 A：不在这里复位。
                    #   763 行要用同一个版本号写响应头；先复位会让这次响应
                    #   变成空串，和上一轮 /login 的非空值矛盾 ->
                    #   客户端 MasterVersionInfo 状态撕裂 -> client.master_version。
                    #   改成打标记，等响应头写出之后再复位。
                    # ★ 2026-11-11：只写标记文件，不动 master_version.txt。
                    #   复位要等客户端**下一次冷启动**的 device 握手 ——
                    #   否则同一轮会话里先看到非空、后面请求又看到空串，
                    #   客户端 MasterVersionInfo._changed 翻转 ->
                    #   client.master_version -> 主页 SetBottomIcon 空引用。
                    try:
                        with open(MASTER_RESET_FILE, "w", encoding="utf-8") as _f:
                            _f.write("1")
                        print("[master] 全量拉取完成，复位推迟到下一次冷启动握手",
                              flush=True)
                    except OSError as _exc:
                        print(f"[master] 写复位标记失败: {_exc!r}", flush=True)
            cfg = _master_config()
            st = _state()
            # ★★★ 2026-10-24：客户端用 masterGet 拉 abilityList 时 state 里
            #   原本没有这个键，会落到 cfg 的空表（abilityList 在 master 里
            #   0 行）→ 贴纸界面没有任何卡位可选。这里在派发前先建好，
            #   幂等，已存在就直接返回。
            _ensure_ability_list(st)
            # ★ 每次 /api 都过一遍 _user_base()：它会把过期的
            #   next_day_time 推到下一个凌晨 4 点。
            #   MissionDisplay 只在 TryCheckChangeDate()==true 时构建
            #   任务列表（0x1A6C310 tbz），next_day_time 卡在 2100 会让
            #   「特别任务」页永远空；卡在过去则每次启动都弹窗重载。
            _nd_before = (st.get("userBase") or {}).get("next_day_time")
            _user_base(st)
            # 只有在 next_day_time 真的被推进时才标脏，避免每次 /api 都落盘
            state_dirty = ((st.get("userBase") or {}).get("next_day_time")
                           != _nd_before)
            # ★ 2026-11-03 23:45：确认大奖赛第一块到底调的哪个接口。
            #   现象：第一块卡片空白，客户端从头到尾没有请求过 wdt7tm
            #   （img_pvp_2005_00_list 的 objectName），说明它压根没用
            #   pvpList.current_season.title_resource_id。加这条日志区分
            #   「客户端调了 pvpGetSeason」还是「只调了 pvpList」。
            _pvp_names = [k for k in req.keys() if "pvp" in k.lower()]
            if _pvp_names:
                print("[api] pvp calls: %s" % _pvp_names, flush=True)
            # ★ 2026-11-11：first-only 的跳过必须是**请求级**的。
            #   旧实现把 _master_delivered 写在逐表分支里，第一张表下发后
            #   标记就变 True，同一个请求剩下的 119 张全部被跳过 ——
            #   客户端只收到 1 张表。这里改成循环前算一次、循环后统一打标。
            _master_ver = _master_data_version()
            _skip_master_this = (isinstance(st, dict)
                                 and bool(_master_ver)
                                 and _master_mode() == "first-only"
                                 and st.get("_master_delivered_version") == _master_ver)
            _master_get_seen = False
            # ★ 2026-12-02：客户端一次 CustomizeRoomConnection 里
            #   wishReceivedList 排在 wishProceed **前面**；按原顺序处理时
            #   列表先返回旧状态（status=1），随后 wishProceed 才置 CLEAR(2)，
            #   客户端拍完照返回房间后按钮仍是「挑战」，必须重启才更新。
            #   这里把 wishProceed 提到最前（稳定排序，其余调用顺序不变）。
            _req_items = list(req.items())
            _req_items.sort(key=lambda kv: 0 if kv[0] == "wishProceed" else 1)
            for name, call in _req_items:
                data = call.get("data") if isinstance(call, dict) else None
                method = call.get("method") if isinstance(call, dict) else None

                # ★ 2026-10-17 试过、已回滚：对 stage 表里不存在的关卡回
                #   {"success": false, "error": {"code": "quest.not_found"}}。
                #   理论上 QuestEndConnection._INVALID_QUEST_CODE（13 个码，
                #   含 quest.not_found）+ <OnMeloError>d__16 会调
                #   ClearBattleResumeData() 删本地续战记录 —— 实测客户端
                #   在**反序列化阶段**就先抛 client.validation_error，
                #   根本走不到 OnMeloError，所以这条路不通。
                #   本地孤儿记录的清理只能靠删设备文件（见 tools/_clean_resume）。

                handler = STATE_HANDLERS.get(name)
                if handler is not None:
                    try:
                        if handler(st, data):
                            state_dirty = True
                            entry.setdefault("state_writes", []).append(name)
                    except Exception as exc:
                        print(f"[state] 处理 {name} 出错: {exc!r}", flush=True)
                        entry.setdefault("state_errors", []).append(f"{name}: {exc!r}")

                # ★ 2026-11-09 诊断：排行榜没出现，但服务端从没收到过
                #   vrwaterGetRanking —— 先把客户端实际发的 method 打出来。
                _low = name.lower()
                if "vrwater" in _low or "ranking" in _low:
                    print(f"[api] {name}  registered={name in RESPONSE_HANDLERS}",
                          flush=True)

                responder = RESPONSE_HANDLERS.get(name)
                if responder is not None:
                    try:
                        resp[name] = responder(st, data)
                        # 只读的应答不标脏 —— 否则每次 /api 都要写一遍 5 MB
                        # 存档（STATE_PERSIST_EVERY 默认 1），实测多 1.2 秒。
                        if name not in _READ_ONLY_RESPONDERS:
                            state_dirty = True  # the handler may have mirrored state
                        entry.setdefault("state_writes", []).append(name)
                    except Exception as exc:
                        print(f"[state] 应答 {name} 出错: {exc!r}", flush=True)
                        entry.setdefault("state_errors", []).append(f"{name}: {exc!r}")
                        resp[name] = {"success": False}
                elif name in st:
                    # ★ userBase 走 _user_base()：那里会把过期的 next_day_time
                    #   推到下一个凌晨 4 点。MissionDisplay 只在
                    #   TryCheckChangeDate()==true 时才构建任务列表
                    #   （0x1A6C310 tbz），next_day_time 一直停在 2100 会让
                    #   「特别任务」页永远空。
                    if name == "userBase" and isinstance(st.get(name), dict):
                        resp[name] = _user_base(st)
                    else:
                        resp[name] = st[name]
                        # ★ 2026-11-03 诊断：确认客户端每次登录真的拿到了
                        #   新档的卡。支援者列表构造要用这些 user_card_id。
                        if name == "userCard":
                            _uc_n = len((st.get("userCard") or {}).get("cards") or [])
                            print(f"[userCard] 下发 {_uc_n} 张卡", flush=True)
                elif name in cfg:
                    if name == "mission_event":
                        # ★ 2026-11-11：枚举字段转数字（cn7 客户端要求 int）。
                        #   master 里是字符串 "NONE" / null，客户端 DTO 是枚举。
                        _me = cfg[name]
                        if isinstance(_me, dict) and isinstance(_me.get("data"), list):
                            _TYPE = {"NONE": 0, "BEST_DECK_POWER": 1}
                            _ICON = {"SP": 0, "BEGINNER": 1, "NONE": 2}
                            _me = json.loads(json.dumps(_me, ensure_ascii=False))
                            for _r in _me["data"]:
                                if not isinstance(_r, dict):
                                    continue
                                _v = _r.get("mission_event_type")
                                if not isinstance(_v, int):
                                    _r["mission_event_type"] = (
                                        _TYPE.get(_v, 0) if isinstance(_v, str) else 0)
                                _v = _r.get("mypage_icon_type")
                                if not isinstance(_v, int):
                                    _r["mypage_icon_type"] = (
                                        _ICON.get(_v, 2) if isinstance(_v, str) else 2)
                            resp[name] = _me
                        else:
                            resp[name] = _slim_master(name, cfg[name])
                    elif name == "localization":
                        # ★ 2026-11-11 用户要求：语言包完全由客户端 #738 决定，
                        #   服务端不参与 —— 连空包也不回。
                        #   不放进 resp：客户端 LocalizationMasterResponseDto
                        #   为 null，UpdateLocalization(0x1625A74) 开头
                        #   0x1625AB4 `cbz x19, 0x1625bec` 直接返回，不崩。
                        entry.setdefault("localization_lang", []).append(
                            (data or {}).get("lang") if isinstance(data, dict) else None)
                    elif method == "masterGet" and _skip_master_this:
                        # ★ 2026-10-31 实验（first-only）：不再重复下发。
                        #   刻意保持表的外层形状（{"data": [...]}），让客户端
                        #   先走到业务逻辑而不是反序列化就炸。
                        _v = cfg[name]
                        resp[name] = ({"data": []}
                                      if isinstance(_v, dict) and "data" in _v
                                      else {})
                        entry.setdefault("master_skipped", []).append(name)
                    else:
                        # ★ 2026-11-18 用户拍板：intimacy_exp 本地只有 21 行
                        #   （0-20），但 intimacy_rewards 是 81 级（官方数据，
                        #   13 段角色剧情分布在 1..81 级）。客户端
                        #   MMUIFloorResultParameterMember.Setup 取
                        #   GetIntimacyRewardList 最后一条的 intimacyLevel(81)
                        #   传给 CharacterExpDefine.GetLevelMinMax(81)，而
                        #   MasterInfo._characterIntimacyList（@0x98）由
                        #   SetupIntimacyExp @0x15B33F4 构建，只跳过 level==0，
                        #   所以 21 行 -> 20 项，index 80 越界。
                        #   本地唯一 82 行（0-81）的经验表是 affinity_exp，
                        #   用它顶替 -> 81 项（level 0 跳过），index 80 安全。
                        #   不改 master_config.json 原始数据。
                        #   ★ 注意：必须写在这个 `name in cfg` 分支里 ——
                        #   intimacy_exp 在 cfg 里直接命中，走不到下面的
                        #   `_master_alias(name) in cfg` 分支。
                        if (name == "intimacy_exp"
                                and isinstance(cfg.get("affinity_exp"), dict)):
                            resp[name] = _slim_master(name, cfg["affinity_exp"])
                        else:
                            resp[name] = _slim_master(name, cfg[name])
                        if method == "masterGet":
                            _master_get_seen = True
                        # ★ 2026-11-17 诊断：确认探索三张表实际下发了多少行。
                        #   客户端 MMDataBuilder.SetResponse 的 List.Find 返回
                        #   null -> NRE，怀疑 ExplorerAreaInfo 列表是空的。
                        if (name in ("exploration_area", "exploration",
                                     "exploration_scheduler")
                                and method == "masterGet"):
                            _rv = resp.get(name)
                            _rd = (_rv.get("data")
                                   if isinstance(_rv, dict) else None)
                            print("[master] %s 下发 %d 行 hash=%r" % (
                                name,
                                len(_rd) if isinstance(_rd, list) else -1,
                                (_rv.get("hash")
                                 if isinstance(_rv, dict) else None)),
                                flush=True)
                    if method != "masterGet" and owns_state(name):
                        # First time this account-state call is seen: adopt the
                        # master_config snapshot so the existing account carries
                        # over, then the overlay owns it from here on.
                        st[name] = cfg[name]
                        state_dirty = True
                elif _master_alias(name) in cfg:
                    # ★ 驼峰调用名 vs 下划线表名 —— 见 _master_alias 的说明。
                    #   不接这一层就会静默回 `{}`，客户端改用内置数据，改了主数据
                    #   也毫无效果（实测 cardExp / card_exp）。
                    _alias = _master_alias(name)
                    if _master_skip(st, name, method, cfg[_alias]):
                        _v = cfg[_alias]
                        resp[name] = ({"data": []}
                                      if isinstance(_v, dict) and "data" in _v
                                      else {})
                        entry.setdefault("master_skipped", []).append(name)
                    else:
                        # ★ 2026-11-18 待办 #2：这里原来还有一份
                        #   `_alias == "intimacy_exp"` 的 affinity_exp 顶替，
                        #   但实测客户端只用下划线名调 intimacy_exp
                        #   （server_v4.log 里只有 'name': 'intimacy_exp'，
                        #   没有驼峰形式），会走上面的 `name in cfg` 分支，
                        #   这里永远命中不到，已删除。同一份替换逻辑在
                        #   name-in-cfg 分支（约 1377 行）里保留。
                        resp[name] = _slim_master(_alias, cfg[_alias])
                        if (method == "masterGet"
                                and _master_mode() == "first-only"):
                            st["_master_delivered_version"] = _master_ver
                            state_dirty = True
                    entry.setdefault("alias_calls", []).append(
                        {"name": name, "key": _alias})
                elif name == "selling_pack":
                    # ★ 2026-11-20：master_config.json 里没有这张表，
                    #   兜底一直是 {"data": []}，礼包页因此空白。
                    #   这里下发虚拟礼包（只改下发副本）。
                    resp[name] = {"data": _ag2_selling_packs()}
                else:
                    # Never answer null: the client validates the response and a
                    # null entry for a requested call surfaces as
                    # client.validation_error, which it shows as a 通信エラー
                    # dialog. `{}` is not good enough either -- it leaves the
                    # DTO's arrays null, which fails the same validation. Use the
                    # DTO-derived empty shape; only fall back to `{}` for a call
                    # nobody has mapped yet, and log it.
                    resp[name] = empty_responses().get(name, {})
                    entry.setdefault("unknown_calls", []).append(name)

                entry.setdefault("api_calls", []).append(
                    {"name": name, "method": method,
                     "key": (data or {}).get("key") if isinstance(data, dict) else None}
                )

            # ★ 2026-11-11：整个请求处理完之后才打标 —— 保证本次请求里
            #   120 张表全部完整下发，下一次请求才进入 first-only 跳过模式。
            if (_master_get_seen and not _skip_master_this
                    and _master_mode() == "first-only"
                    and _master_ver and isinstance(st, dict)):
                st["_master_delivered_version"] = _master_ver
                state_dirty = True
                print("[master] 已记录数据版本 %s（下次同版本会跳过全量）"
                      % _master_ver, flush=True)

            if state_dirty:
                _state_writes["n"] += 1
                if _state_writes["n"] % STATE_PERSIST_EVERY == 0:
                    # ★ 2026-10-30 诊断：落盘前打一下 abilityList DECK1 的
                    #   已装贴纸数量，确认「服务端说改了」和「真的写进文件」
                    #   之间有没有被别的东西覆盖。
                    try:
                        for _r in ((st.get("abilityList") or {}).get("list") or []):
                            if isinstance(_r, dict) and _r.get("deck_name") == "DECK1":
                                _w = sum(1 for _c in (_r.get("cards") or [])
                                         if isinstance(_c, dict)
                                         and (_c.get("abilities") or []))
                                print("[save] DECK1 卡位=%d 已装贴纸=%d"
                                      % (len(_r.get("cards") or []), _w),
                                      flush=True)
                                break
                    except Exception:
                        pass
                    _save_state()
            # ★ 2026-12-01：客户端 CustomizeRoomConnection 的 14 个响应 DTO 里
            #   WishProceedResponseDto 只在玩家有「待推进愿望」时才请求；缺了它
            #   OnSuccess 不触发 -> SetWishData 不执行 -> 房间「请求列表」永远空。
            #   只要这次请求了 wishReceivedList，就补一个非空的 wishProceed。
            if "wishReceivedList" in resp and "wishProceed" not in resp:
                resp["wishProceed"] = {"success": True}
        # This is the one response that carries the whole master set (~72 MB);
        # see _jresp for why it does not go through JSONResponse.
        return _jresp(resp)
    return JSONResponse({"success": True})


# 2026-10-16 首页链接整理 —— 删掉「能点开但玩家用不上」的那几条：
#
#   * 「网络测速」整张卡片移除（/__perf?mb=1|4|16）。那三个按钮是压测隧道带宽用的，
#     玩家点它没意义；点「测 16 MB」还会真的从服务器拖 16 MB 流量下来。
#     ★ 路由 /__perf 本身**保留**，需要时直接敲 URL。
#   * 「搜索 card 作示例」按钮移除（/assets?q=card）—— 文案里就写着「作示例」。
#   * /apk/info 原来在首页挂了两次（「游戏客户端」卡 + 「校验文件是否完整」卡），
#     现在只留后者 —— 那张卡的文案本来就是在讲「怎么核对」，放那儿更顺。
#
# 改后首页剩 5 条链接：/apk  /apk/info  /page/notice  /page/notice_bug  /assets

# ============================================================================
# 更新日志 —— 全站唯一的数据源
#
# 首页「最近更新」、游戏内公告页的「最近更新」、/page/changelog 完整日志页
# 全部从这里生成。以后加一条更新，只往这个列表**最前面**插一行就行，三个
# 地方同时生效，不会再出现「首页写了、公告页忘了」。
#
# 元组格式：(日期, 标题, 说明, 标签)
#   标签  ""     普通更新，日期显示成灰底标签
#         "tech" 修复类，日期显示成蓝底标签
#
# ★ 用户 2026-10-30 要求：「统计自项目开展以来的所有更新的东西」，
#   首页只显示最近三条，其余收进 /page/changelog。
# ============================================================================
CHANGELOG = [
    # ---------- 2026-12-02 ----------
    ("2026-12-02", "「请求列表」愿望系统全流程打通",
     "作战房间的<b>请求列表</b>完整可用：点「挑战」进入拍照/换装 → "
     "完成后按钮变<b>「报告」</b> → 领奖获得 <b>P 点数</b>。"
     "列表塞满全部角色，<b>最喜爱的角色排在最前面</b>。", ""),
    ("2026-12-02", "愿望拍照卡 LOADING 修复（客户端 cn.155）",
     "此前点拍照愿望的「挑战」会卡在 LOADING 三分钟以上。"
     "根因是客户端在「作战房间」状态下打开换装界面时读取了空字段"
     "（<b>_roomCharacterInfo</b>）抛空引用，加载协程中断。"
     "补丁修改 <b>libil2cpp.so 0x19E22F0</b> 一处条件跳转，"
     "新客户端包 <b>cn.155</b> 已上架网站。", "tech"),
    ("2026-12-02", "愿望完成后列表立即刷新",
     "拍照完成返回房间时，<b>「报告」按钮立即出现</b>，不再需要重启游戏。"
     "此前服务端先返回旧状态、后更新存档，列表看到的永远是「挑战」。", "tech"),
    ("2026-12-02", "服务端改为单进程运行",
     "此前 IPv4 与 IPv6 各跑一个服务进程，各自在内存里缓存存档，"
     "并发请求时互相覆盖写入，导致愿望状态时好时坏、必须重启才恢复。"
     "现在 IPv6 通过转发进入同一个进程，存档只有一份。", "tech"),
    ("2026-12-02", "愿望 12 小时冷却",
     "领奖后该角色从请求列表<b>消失 12 小时</b>，"
     "到期后自动恢复，重新变成「挑战」。", ""),
    # ---------- 2026-12-01 ----------
    ("2026-12-01", "房间点赞正常计数",
     "「好友访问」给房间点赞后计数实时增加，"
     "每次点赞获得 <b>+10 家具币</b>（每日最多 5 次）。", ""),
    ("2026-12-01", "随机访问不再卡死",
     "好友随机访问此前可能挑中<b>已删除存档</b>的玩家，"
     "房间数据为空导致客户端卡死。现在只从存档有效的玩家里挑选。", "tech"),
    # ---------- 2026-11-29 ----------
    ("2026-11-29", "好友访问「房间2」解锁（客户端 cn.153）",
     "好友房间的<b>第二层不再上锁</b>："
     "锁图标改用正确的图标素材，挡住楼层按钮的透明碰撞区已关闭，"
     "点楼层数字即可进入二层。", "tech"),
    # ---------- 2026-11-28 ----------
    ("2026-11-28", "界面汉化补全",
     "从 11-26 起分 <b>19 批</b>汉化界面控件文字，"
     "编成、道具、商店、任务等界面不再出现日文。"
     "（客户端 cn.126 ~ 129、cn.141 ~ 147 分批完成）", ""),
    ("2026-11-28", "「最喜爱的角色」窗口自适应屏幕高度",
     "窗口高度原来按固定值 +250 计算，真机 1216×2688 放不下两层、"
     "对话框出现空白。改为跟随格子尺寸等比。（cn.140）", ""),
    ("2026-11-28", "没有 Google 服务的设备也能正常进入",
     "Firebase 认证在云手机/国产机上永远失败，上传协程一直等待并弹"
     "「上传失败」。现在跳过认证检查。（cn.139）", "tech"),
    # ---------- 2026-11-27 ----------
    ("2026-11-27", "角色移动后头发残影修复",
     "角色换位后，旧位置的头发网格不再滞留，重新定位时先清除上一次的网格。"
     "（cn.138）", "tech"),
    ("2026-11-27", "角色动画残影关闭",
     "角色跑动时的半透明拖影效果已关闭，画面更干净。（cn.136）", ""),
    ("2026-11-27", "晓之圣域地图恢复原版 <b>5 列 × 6 行</b>",
     "此前是 7×7 的临时布局。客户端与服务端同步改为原版尺寸并加坐标保护，"
     "旧存档里越界的队伍位置自动夹回范围内。（cn.135）", ""),
    ("2026-11-27", "关卡「设置」解锁（体力设置与回复）",
     "晓之圣域选关界面的<b>「设置」按钮</b>不再要求首次通关，"
     "可直接打开体力设置与回复弹窗（倍率 x1/MAX、石英回复、道具回复）。"
     "（cn.134）", ""),
    # ---------- 2026-11-26 ----------
    ("2026-11-26", "楼层更名为「房间1」「房间2」",
     "「更改操作员」等界面的「1阶／2阶」改为<b>「房间1」「房间2」</b>。"
     "楼层名来自主数据 floor 表，客户端各界面统一读取。", ""),
    ("2026-11-26", "「更改操作员」窗口按原版排版",
     "窗口改为<b>全屏显示</b>，每层固定 <b>2 人</b>，两层角色同时列出；"
     "楼层标题、卡片间距按原版比例对齐，不再互相遮挡。", ""),
    # ---------- 2026-11-25 ----------
    ("2026-11-25", "房间角色可自由配置",
     "「操作员」里可以逐层挑选上场的角色，保存后写回服务器；"
     "每层最多 <b>2 人</b>，未选中的角色不再出现在 3D 房间里。", ""),
    ("2026-11-25", "家具商店 NEW 标签会正常消失",
     "此前读过的商品一直挂着 NEW，现在读取后即清除。", ""),
    ("2026-11-25", "家具可以卖出",
     "在「家具配置」里卖出家具，按主数据的<b>回收价</b>返还家具币；"
     "标了禁止出售的家具会拒绝。", ""),
    ("2026-11-25", "家具购买完善",
     "按商品表<b>扣家具币</b>、累加库存与购买次数，"
     "家具币不足时无法购买，已买过的商品会记录购买次数。", ""),
    # ---------- 2026-11-24 ----------
    ("2026-11-24", "房间 1 / 房间 2 切换",
     "作战房间的 <b>R1 / R2</b> 两个区域可以正常切换："
     "按钮文字改为 R1 / R2，焦点框、点击与碰撞全部修好。", "tech"),
    # ---------- 2026-11-23 ----------
    ("2026-11-23", "房间 2（R2）解锁",
     "二层房间此前一直被锁住，现在<b>默认开放</b>，"
     "「更改操作员」里能同时看到两层。", ""),
    # ---------- 2026-11-22 ----------
    ("2026-11-22", "Banner 高清化",
     "主界面与活动 Banner 用 <b>AI 超分</b>替换了原图。", ""),
    # ---------- 2026-11-21 ----------
    ("2026-11-21", "关卡数据站上线",
     "在 <b>ag2jp.xyz</b> 可以查看和修改每一关的小怪与 BOSS："
     "关卡中文名、所属章节、小怪头像、关卡类型都可在线编辑。", ""),
    ("2026-11-21", "战斗编组封闭数组",
     "<b>3v3 / 4v4 / 4+4 PVE</b> 三套编组各自独立，"
     "卡池限定 267 张 BATTLE 与 119 张 ASSIST，服务端不会再乱补卡。", "tech"),
    ("2026-11-21", "客户端每次启动重拉主数据",
     "启动时重新拉取 master，服务端改了数据<b>不用重装客户端</b>。", "tech"),
    ("2026-11-21", "非法数据卡自动清空",
     "存档里不存在的卡会被清掉，只允许玩家自己补。", "tech"),
    # ---------- 2026-11-20 ----------
    ("2026-11-20", "账号管理「发行密码」恢复",
     "账号管理界面此前只有一行提示，<b>发行密码 / 输入密码</b>两个按钮不显示 —— "
     "客户端初始化时把按钮列表隐藏后，<b>再没有任何代码把它显示出来</b>"
     "（全代码扫描确认显示方法零调用者）。"
     "现在两个按钮正常显示：点「发行密码」依次经过"
     "密码发行选择 → 发行确认 → 设置换机密码，服务端会返回<b>设备存档码</b>。"
     "账号同步按钮仍不显示（私服没有 Google Play 账号）。", "tech"),
    ("2026-11-20", "菜单「账号管理 / 返回标题」间距调整",
     "MENU 菜单里「账号管理」「返回标题」与上方图标的距离过大（约 33px，"
     "而图标行之间只有 6px）。现在按<b>图标行之间的标准间距</b>调整，"
     "视觉上与其它控件一致。", ""),
    ("2026-11-20", "商店「特别礼包」页补上商品",
     "「特别礼包」页此前一直显示<b>没有可显示的商品</b> —— "
     "服务端主数据里整张 <b>selling_pack</b> 表缺失，客户端建不出礼包列表。"
     "现在服务端下发两件礼包（<b>限时豪华礼包</b>／<b>每周强化礼包</b>），"
     "「期间限定」与「持续礼包」两个标签页都有内容。"
     "礼包购买走本地商品表，<b>不依赖 Google Play</b>。", ""),
    ("2026-11-20", "商店打开必崩（闪退）已修复",
     "此前每次点主页「商店」都会<b>闪退</b>。根因是恢复购买流程把 Google Play "
     "桥接返回的错误对象当成了购买数据，错误码 <b>400</b> 被当成商品 ID 发给服务端，"
     "客户端序列化时读到非法对象指针而崩溃（SIGSEGV）。"
     "现在恢复流程识别到<b>非购买对象</b>时直接跳过，商店可正常打开 —— "
     "普通商品、特别礼包、强化礼包、体力恢复、BP 恢复、成员栏位扩充、兑换所。", "tech"),
    ("2026-11-20", "关卡出击扣体力 / 竞技场开战扣 BP",
     "此前出击关卡不消耗体力、竞技场开战不消耗 BP。"
     "现在按主数据的消耗量扣减（关卡读 <b>stage.stamina</b>，竞技场每次 <b>1 BP</b>），"
     "体力不足或 BP 为 0 时无法出击。", ""),
    # ---------- 2026-11-19 ----------
    ("2026-11-19", "宝石商店改为本地商品表（不再依赖 Google Play）",
     "商店的钻石购买此前依赖 Google Play 商品列表，私服环境拿不到，"
     "商品不显示、也无法购买。现在客户端内置<b>本地商品表</b>，"
     "点购买后由本服务器直接发放石英。"
     "同一批改动把商店里 <b>9 个购买接口</b>（道具 / 体力 / BP / 栏位扩充 / 复活 / "
     "服装礼包等）全部指向本服务器，不经过任何外部结算。", ""),
    # ---------- 2026-11-18 ----------
    ("2026-11-18", "BOSS 战技能演出结束后镜头停在 Boss 待机位",
     "BOSS 战放完技能、演出结束后，镜头此前会被复位到<b>普通战斗的待机位</b>，"
     "和 Boss 战里角色与敌人的实际站位对不上，看起来像镜头跑偏。"
     "原因是复位逻辑把「这一场是不是 Boss 战」写死了。"
     "现在按游戏自身的判定（Boss 波 / 攻城波）选机位 —— "
     "<b>普通战斗的镜头完全不变</b>，BOSS 战停在 Boss 待机位。"
     "探索「晓之圣域」里的 BOSS 格同样生效。", "tech"),
    # ---------- 2026-11-16 ----------
    ("2026-11-16", "技能演出结束后镜头回到战斗视角",
     "角色放完技能、演出结束后，镜头此前会<b>停在贴近地面的低角度</b>，"
     "敌人跑出画面，要等到下一波开始时才恢复。"
     "现在演出结束的瞬间会自动把镜头复位到战斗待机位 —— "
     "<b>技能演出本身的运镜完全不改</b>，只是演完把镜头放回来。", "tech"),
    ("2026-11-16", "主线故事列表加入「序章」",
     "故事 → 主线故事列表最下方新增<b>序章</b>（共 18 话），"
     "排在第一章下面，左侧标签显示「序章」。"
     "列表整体按<b>从新到旧</b>排列（最新的在最上面），"
     "序章作为最初的故事放在最底部，从下往上读正好是 "
     "序章 → 第1章 → 第2章 → …", ""),
    # ---------- 2026-11-15 ----------
    ("2026-11-15", "战斗回合结束后镜头被拉到远景",
     "清空一波敌人、进入下一波时，镜头偶尔会切到<b>贴地的远景</b>"
     "（能看到整栋建筑和天空），几秒后才恢复。"
     "原因是服务端给每只普通敌人都多发了一条<b>「Boss 战」标记为空</b>的数据，"
     "客户端把它当成了「这一波有 Boss」，于是用了 Boss 战的相机机位。"
     "现在普通关卡不再下发这个字段，镜头保持正常俯视。", "tech"),
    ("2026-11-15", "重新登录后教程不再重复播放",
     "序章教程看完、进度已保存的情况下，重启游戏仍会从头再播一遍。"
     "原因是判定「教程完成」时多检查了一个 <b>VR 换装教程</b>，"
     "而那条教程在现行流程里不会触发。"
     "现在只看主线教程的进度，完成后重新登录不会重播。", "tech"),
    # ---------- 2026-11-14 ----------
    ("2026-11-14", "序章剧情上线（18 话）",
     "复刻版补上了官方序章的 <b>18 话剧情</b>，从「序章」进入即可阅读。"
     "剧本、立绘、背景全部取自官方离线构建的分发数据。", ""),
    # ---------- 2026-11-13 ----------
    ("2026-11-13", "故事界面背景恢复显示",
     "进入故事界面时背景是<b>全黑</b>的（放映室的图加载不出来）。"
     "原因是客户端会校验资源缓存里的时间戳，"
     "服务端资源包带的是 2022 年的旧时间戳，客户端判定「过期」把缓存删了，"
     "而下载记录又记着「已下载」，于是永远不重下。"
     "现在推资源时用当前时间生成时间戳，背景正常显示。", "tech"),
    # ---------- 2026-11-12 ----------
    ("2026-11-12", "主页白屏已修复",
     "客户端启动后卡在主页<b>一片空白</b>，什么按钮都没有。"
     "原因是主数据里有 <b>128 个字段缺失</b>（任务消息、任务说明、卡片说明），"
     "客户端读这些字段时抛异常。现在缺失字段已按空值补齐，主页正常显示。", "tech"),
    ("2026-11-12", "冷启动改为全量下发主数据",
     "此前为了加速，主数据只在第一次下发，之后跳过。"
     "但如果客户端本地状态与服务器不同步，<b>跳过的表会导致白屏</b>。"
     "现在每次冷启动都<b>完整下发</b>主数据（约 52 MB，四十几秒），"
     "优先保证能进游戏。", "tech"),
    ("2026-11-12", "主数据解析加速",
     "主数据的解析换成了并行版（MasterFast），"
     "冷启动读表的时间明显缩短。", "tech"),
    # ---------- 2026-11-11 ----------
    ("2026-11-11", "季节性故事分类背景修复",
     "故事 → 季节性故事里，<b>圣诞 / 生日 / ASMR</b> 三个分类的背景图"
     "此前不显示（只有纯色）。"
     "现在按客户端的命名规则补上了对应背景图，三个分类都能正常显示。", "tech"),
    ("2026-11-11", "主数据汉化持续推进",
     "区域名、角色名、卡牌名、服装名、任务说明<b>逐步汉化</b>。"
     "目前角色、卡牌、区域已基本完成，服装和任务说明仍在补充。", ""),
    # ---------- 2026-11-10 ----------
    ("2026-11-10", "请求地址里的填充斜杠已全部清除",
     "客户端此前发往服务器的地址形如 "
     "<code>http://ag2jp.xyz///////////v1/list/…</code>，"
     "中间那一长串斜杠是早期改地址时为<b>保住原字符串长度</b>留下的填充，"
     "不是有效路径。这次把 <code>data.unity3d</code> 里三个平台设置对象"
     "（Android / Windows / iOS）的 <b>baseUrl 改回单斜杠</b>，"
     "现在所有请求都是干净的 <code>http://ag2jp.xyz/…</code>。", "tech"),
    ("2026-11-10", "公告页 / 实现页恢复正常显示",
     "公告窗口打开时曾弹出<b>「通信错误」</b>，「实现」标签页则是空白。"
     "原因是页面地址拼接时带上了多余斜杠、实现页返回 404、"
     "启动时的图片公告也不存在。现在<b>两个标签页都能完整显示</b>，"
     "图片公告也已补上。", "tech"),
    # ---------- 2026-11-09 ----------
    # ★ 同一批功能按「实际完成时间」倒序排列（最新完成的在最上面）。
    #   本页从上到下 = 下面这条线的从右到左：
    #     按摩消耗品 → 看板娘服装统一 → 排行榜头像
    #     → 胜负演出 → 成绩保存 → 敌人运动重做（含转向 / 分身 / 统一速度）
    #     → 难度差异 → 安装包内置缓存补丁 → 好友排行榜
    #   改这一批条目时，照这个顺序插，别按重要性排。
    ("2026-11-09", "按摩（オルケア）可以正常开始了",
     "按摩的<b>「使用物品」界面点不进去</b>，是因为服务端下发的背包里"
     "没有按摩要用的两种消耗品（<b>リラックスセット</b> / "
     "<b>リラックススタンプ</b>）—— 客户端按按摩专用的道具分类去查，"
     "查到的是空，于是判定「道具不足」。"
     "现在<b>所有账号</b>都会自动补上这两种消耗品（各 999 个），"
     "选好角色和部位就能直接开始。", "tech"),
    ("2026-11-09", "主页看板娘 / 个人档案服装统一",
     "个人档案界面背景的看板娘，<b>服装和主页显示的不一致</b>的问题已修复。"
     "现在两处读取同一个服装槽位（<b>着替</b>的数据），"
     "在主页给看板娘换的衣服，个人档案里也会是同一套。", "tech"),
    ("2026-11-09", "VR水鉄砲 排行榜头像",
     "好友排行榜每一行显示的头像卡，此前取的是背包里<b>第一张卡</b>，"
     "和玩家自己的设置无关。现在改成显示该玩家<b>战斗卡组的第一张卡</b>，"
     "和档案里代表卡的取法一致。", "tech"),
    ("2026-11-09", "VR水鉄砲 好友排行榜",
     "关卡里的<b>好友排行榜一直是空的</b>，因为 <code>vrwaterGetRanking</code> "
     "这个接口服务端从来没注册过。现在补上了，而且用的是<b>真实数据</b>："
     "榜单会读取你的<b>关注列表和粉丝列表</b>，逐个从对方存档里取出这一关的成绩，"
     "按分数排序，并标出你自己的名次。", "tech"),
    ("2026-11-09", "安装包已内置缓存上限补丁",
     "此前「阳光度假村」轮播视频要靠<b>手动给手机上的 <code>libil2cpp.so</code> "
     "打补丁</b>才能播放（解除 1 GiB 缓存上限），换台手机就得重做一遍。"
     "现在这个补丁已经<b>直接打进安装包</b>"
     "（<code>AG2JP_cn5.B0H_noauth_cachedisk_aligned.apk</code>），"
     "新手机装上即生效，不用再单独改系统文件。"
     "<b>签名与旧包一致，可直接覆盖安装。</b>", "tech"),
    ("2026-11-09", "VR水鉄砲 难度差异落实",
     "按官方规则区分难度：<b>简单</b> = 1 个刷新点、每组 2 个太阳；"
     "<b>普通</b> = 2 个刷新点、每组 2 个；"
     "<b>困难</b> = 3 个刷新点、每组 3 个。"
     "刷新点都在角色背面、相机的视野内左右铺开。"
     "<b>速度不随难度变化</b>，三档完全一致。", "tech"),
    ("2026-11-09", "VR水鉄砲 敌人运动全面重做",
     "「VR水鉄砲」里太阳（コンガリー）的移动方式此前是手工拼出来的直线，"
     "和官方手感差很远。本次按实测重做："
     "<b>红色太阳</b>从出生点<b>直线</b>飞向角色中心；"
     "<b>橙色 / 蓝色太阳</b>走<b>圆锥螺旋</b>（绕角色两圈、半径逐渐收到头顶、"
     "最后落到角色身上）。三种颜色<b>速度完全一致</b>（0.19 m/s）。"
     "另外加入两个随机的<b>概率事件</b>：行进途中<b>30% 概率转向</b>"
     "（甩出去一小段后重新指向角色，转向前后保持各自原本的运动方式），"
     "以及生成时<b>30% 概率在下方一格、五点钟方向生成分身</b>。", "tech"),
    ("2026-11-09", "VR水鉄砲 通关成绩可以保存了",
     "打完一局<b>成绩存不进关卡</b>的问题已修复。"
     "客户端通关时会调用 <code>vrwaterEnd</code> 上报成绩，"
     "而服务端<b>从来没有实现这个接口</b>，请求直接落空。"
     "现在补上了：最高分会写进存档，关卡列表（<code>userVrWater</code>）"
     "也会把分数和已解锁的<b>ビュー / ウォーター</b>模式一起返回。", "tech"),
    ("2026-11-09", "VR水鉄砲 胜利 / 失败演出修复",
     "胜利时<b>模型站着不动</b>、失败时<b>视角跑偏</b>的问题已修复。"
     "原因是胜利 / 失败用的是<b>人格通用</b>的动作（只有 3.7 KB，是空壳），"
     "真正的演出是<b>角色专属</b>的动作（13~21 万 B）。"
     "现在胜利切换成角色专属动作，模型会正常表演；"
     "失败改用轻量动作，避免角色大幅位移把镜头带偏。", "tech"),
    # ---------- 2026-11-08 ----------
    ("2026-11-08", "VR水鉄砲 关卡进程（WAVE 计数器）修复",
     "「VR水鉄砲」打进第一波后<b>永远进不了第二波</b>、界面上方的 WAVE 计数器一直是 1。"
     "原因是服务端把每波的 <b>rush（收尾清场）</b>写成了开始时间 0 —— "
     "客户端只有 rush 开始时间大于 0 才会触发清场，"
     "而这一波的结束条件是「场上每一只敌人都被打掉」，"
     "漏掉的那只又不会因为超时消失而被算作已清除，于是卡死。"
     "现在按官方主数据恢复每波的 rush：<b>两波结构、WAVE 1→WAVE 2 正常推进</b>；"
     "官方没给 rush 的关卡补一个「只清场不刷怪」的收尾，保证一定能进下一波。", "tech"),
    ("2026-11-08", "VR水鉄砲 敌人（コンガリー）恢复",
     "「VR水鉄砲」关卡里<b>一只敌人都没有</b>的问题已修复。"
     "此前服务端把敌人当成了吉祥物<b>メロ</b>，模型和动作都不对。"
     "真正的敌人是<b>コンガリー（紫外线）</b> —— 锯齿边的太阳、戴墨镜，"
     "分红 / 橙 / 蓝三色，按关卡的出怪表分别投放："
     "<b>红</b>（攻击型）、<b>橙</b>（普通）、<b>蓝</b>（掉分数道具）。"
     "现在三种颜色会按时间轴轮流出现，模型"
     "（<code>chr_uv01_02/03/05_body</code>）和待机动作"
     "（<code>mot_bat_uv01_idle-10_lp</code>）都是从客户端资源表里还原出来的。"
     "另外修正了<b>出生点</b>：敌人容器挂在世界原点，而每个关卡的战场在"
     "<code>vr_water_situation.stage_position</code>（z = 33~79 米），"
     "原来固定放在 z = −26 米，等于离镜头 60~110 米，太阳只有几个像素。"
     "现在按每关的站位 + 相机位置换算成世界坐标，放在镜头前方 9~15 米。", "tech"),
    ("2026-11-08", "阳光度假村 轮播视频恢复",
     "「阳光度假村」顶部的<b>三个活动轮播视频</b>（VR水鉄砲 / オルケア / ブートキャンプ）"
     "此前一直<b>黑屏不播放</b>。原因是客户端 Octo 缓存把可用空间上限写死为 <b>1 GiB</b>，"
     "而本地缓存已达 12.8 GB，于是任何下载都被判定为「存储空间不足」直接拒绝，"
     "连视频文件都拿不到。现已解除该上限（<code>libil2cpp.so</code> 一处 4 字节补丁），"
     "下载恢复正常，三个轮播视频全部可以播放。"
     "<b>注意：重装或更新客户端会覆盖这个补丁，届时需要重新打。</b>", "tech"),
    ("2026-11-08", "训练营 5 个训练对应修复",
     "「训练营」的 5 个训练此前<b>名字、图片、动作三者对不上</b>："
     "全部显示同一张占位背景，名字是「菜单 02」这类占位，"
     "进入训练后标题写一个、动作却是另一个。"
     "现已按动作编号重新对齐：<b>シットアップ（仰卧起坐）、プッシュアップ（俯卧撑）、"
     "スクワット（深蹲）、桜子ダンス、ホッケダンス</b> —— "
     "每个训练的名字、<b>中部展示图（原版漫画插图）</b>、底部缩略图和实际动作全部一致。", "tech"),
    ("2026-11-08", "VR水鉄砲 成绩修复",
     "「VR水鉄砲」的<b>综合成绩</b>里 16 个关卡此前全部显示 <b>99999pt</b>"
     "（包括从未打过的关卡），那是导入存档时的测试占位值。"
     "现已全部清零，成绩会从实际游玩开始正常记录，"
     "各关卡的<b>解锁状态保持不变</b>。", "tech"),
    ("2026-11-08", "主页卡在 NOW LOADING 修复",
     "进游戏后主页<b>一直停在 NOW LOADING</b> 的问题已修复。"
     "原因是房间布置引用的家具里有 9 个用了旧格式 id，"
     "在当前的家具主数据里查不到，客户端构造房间时抛异常，主界面加载随之中断。"
     "现已把这些 id 映射到主数据里实际存在的条目。", "tech"),
    # ---------- 2026-11-07 ----------
    ("2026-11-07", "3★ 卡的发饰补回",
     "「天月のオルタナ」等 <b>20 张 3★ 卡</b>战斗时<b>不显示发饰</b>的问题已修复"
     "（吉良小百合的「天月のリーフフェザー」就是其中一张）。"
     "这些卡的发饰资源带稀有度后缀（<code>_04</code>/<code>_05</code>/<code>_00</code>），"
     "服务端按无后缀的名字找不到，就退回了默认发型。"
     "现在按卡号 + 稀有度找回，<b>20 张全部命中</b>。", "tech"),
    ("2026-11-07", "各章 BOSS 模型按剧情对齐",
     "全部 14 章的最终 BOSS 关现在显示<b>剧情里真正登场的那只</b>，"
     "并且都会走 <b>BOSS 战界面</b>（不再有章末 BOSS 被当普通怪处理）。"
     "此前服务端按「章节号」硬套模型，第 3 章因此刷出了第 4/5 章才登场的怪物。"
     "现在改为从 <b>3090 条剧情脚本</b>推导：第2/3章→02、第4/5章→03、第6章→04、"
     "第7~10章→12、第12章→12_02。"
     "第 1/11/13/14 章的目标模型缺战斗动画或 HUD 图标，暂时保留原模型（见公告末尾）。", "tech"),
    ("2026-11-07", "「闇の戦乙女」模型修复",
     "「闇の戦乙女」系列 <b>38 张卡</b>的抽卡 / 战斗模型<b>显示成默认服装、默认脸</b>"
     "的问题已修复。这批卡的服装数据在官方主数据里是空的，"
     "现在从服装表补齐了<b>衣服 / 发饰 / 脸部</b>三个部件。"
     "下次启动会自动更新主数据（约 75 MB，需要几分钟）。", "tech"),
    ("2026-11-07", "「恋する炎衣」头饰修复",
     "「恋する炎衣」系列 <b>10 张卡</b>战斗时<b>不显示凤凰羽饰</b>的问题已修复。"
     "这套卡的头饰在数据里属于「头发」槽，但卡面数据只给了衣服、没给头发，"
     "于是战斗模型一直退回默认发型。现在会按卡号自动找回专属部件 —— "
     "全表 <b>189 张卡</b>一起受益。", "tech"),
    ("2026-11-07", "战斗模型头饰修复",
     "战斗中角色模型<b>缺兽耳 / 角等头饰部件</b>的问题已修复。"
     "这些部件不在服装数据里（是角色固有模型），此前从来没有下发过；"
     "现在会按官方顺序一起加载，<b>1611 张卡全部覆盖</b>，卡面缺模型时的回退也补上了。", "tech"),
    ("2026-11-07", "剧情看完后解锁下一关",
     "活动任务里<b>剧情关播完后下一关一直锁着</b>的问题已修复。"
     "此前战斗关通关会记录、剧情关看完不记录，而活动关卡是按顺序解锁的 —— "
     "第一关剧情没记录，后面全部锁死。现在剧情看完会正常记录，下一关立刻解锁。"
     "<b>此前卡住的剧情需要重新看一次</b>才会写进进度。", "tech"),
    ("2026-11-07", "「大奖赛开场」可以点开了",
     "活动任务列表里的<b>「2019年10月 大奖赛开场 · 纺 × 樱子」</b>"
     "现在点进去会<b>正常打开大会首页</b>：大会名、LOGO、举办期间、"
     "剩余对战次数与奖励阶梯都会显示。"
     "此前点它<b>一点反应都没有、之后也不再发任何请求</b>的已解决。", ""),
    ("2026-11-07", "活动页面不再黑屏",
     "「活动任务」列表点进任意活动，都会<b>正常显示活动首页</b>："
     "主视觉大图、GET 角色卡、兑换所按钮与返回键全部可用。"
     "此前点进去<b>整页黑屏、返回键也失效</b>、只能重启游戏的已解决。", ""),
    ("2026-11-07", "最佳照片功能修复",
     "拍照上传不再卡在<b>「正在加载」</b>：上传完成后"
     "「我的资料」右侧的最佳照片框会<b>正常显示照片</b>。"
     "此前出现的「照片传上去了但框里是空的」已解决。", "tech"),
    ("2026-11-07", "照片改为覆盖模式",
     "每次拍照会<b>覆盖上一张照片</b>，照片列表与服务器上都只保留 1 张，"
     "不会再越拍越多。"
     "拍完照后请<b>退出「我的资料」再重新进入</b>，即可看到新照片。", ""),

    # ---------- 2026-11-06 ----------
    ("2026-11-06", "历史客户端下载页",
     "新增一个<b>按时间排序的历史包体页面</b>，每个版本的安装包都能单独下载，"
     "文件名带版本信息，装的是哪个版本一目了然。", ""),

    # ---------- 2026-11-05 ----------
    ("2026-11-05", "新手教程完整可通关",
     "教程战斗现在可以一路打到结束："
     "技能冷却提示改为 <b>4 回合</b>，教程专属支援者固定为 <b>melo</b>，"
     "敌人血量与站位按教程节奏下发，"
     "不再出现<b>技能放完卡住、最后一个敌人打不死</b>的情况。", ""),
    ("2026-11-05", "新账号初始存档更新",
     "新注册的账号从<b>全收集存档</b>开始（1611 张卡片、3125 张贴纸），"
     "但必须<b>从头完成新手教程</b>："
     "剧情、抽卡、改名、选角、生日登记与第一场战斗都要走一遍。", "tech"),
    ("2026-11-05", "主线关卡数据全面修复",
     "主线 <b>4 部 29 章</b> 的关卡数据已按官方版本重新整理："
     "关卡名称、解锁条件、地图场景、章节顺序全部还原。"
     "此前出现的<b>关卡错位、地图不对、教程占第一关</b>等问题已解决。", ""),
    ("2026-11-05", "战斗敌人与技能修复",
     "敌人的<b>模型、体型、技能数量</b>改为按官方规则下发："
     "普通敌人 6 个技能、精英与 BOSS 更多，"
     "并补回了敌人的属性强化、掉落与 AI 行为。"
     "此前部分关卡敌人模型过大或过小的问题一并修复。", "tech"),
    ("2026-11-05", "角色模型与战斗镜头修复",
     "修复了战斗中<b>角色头部与身体分离</b>（头掉在地上）的问题；"
     "修复了攻击一次后<b>镜头错误切换到 BOSS 视角</b>的问题。", "tech"),
    ("2026-11-05", "章节轮播图恢复",
     "第 1 章、第 5 章、第 10 章章节页的<b>轮播图不再黑屏</b>，"
     "其余章节也已补全。", "tech"),
    ("2026-11-05", "通关与重复挑战修复",
     "关卡通关后会<b>正确记录并解锁下一关</b>；"
     "已通关的 BOSS 关<b>可以再次挑战</b>，不再出现「打过一次就打不了」。", "tech"),

    # ---------- 2026-11-04 ----------
    ("2026-11-04", "支援者修复",
     "选择一个非默认支援者后<b>游戏进不去</b>的问题已修复；"
     "支援者的副卡位、队伍与卡片对应关系也一并修正 —— "
     "现在选的卡面会真正进入战斗，不再出现「选了别的支援者就卡住」。", "tech"),
    ("2026-11-04", "认输不再算胜利",
     "此前战斗中「认输」会被结算成 win，现在会正确记为失败。", "tech"),
    ("2026-11-04", "第二特训场完善",
     "「★N 达成」不再永远显示 <b>0</b>；玩法说明、交换所补齐；"
     "<b>排行榜按钮点开后整页黑屏</b>的问题已修复，现在会显示真实排名。", "tech"),

    # ---------- 2026-11-03 ----------
    ("2026-11-03", "对战确认画面动画修复",
     "进入对战确认画面时，双方的 <b>8 张角色图</b>（4 张立绘 + 4 张卡面）"
     "改为<b>统一淡入</b>，不再按资源加载顺序一张一张出现。"
     "左右切换队伍时，新队伍的立绘与卡面也会完整显示。", ""),
    ("2026-11-03", "第一特训场劲敌提示修复",
     "对手列表下方「再赢 N 场劲敌出现」现在<b>按实际连胜数计算</b>："
     "累计 3 连胜出现劲敌，赢一场数字减一，输一场归零。"
     "此前这个数字不会变化。", "tech"),
    ("2026-11-03", "客户端更新（cn4.DEE）",
     "本次动画修复需要更新客户端：到 <a href=\"/apk\">下载页</a> 重新安装。"
     "<b>直接覆盖安装即可，存档在服务器上，不会丢。</b>", ""),

    # ---------- 2026-11-02 ----------
    ("2026-11-02", "代表战排名与战力显示修复",
     "对战记录里我方 <b>RANK 显示「-」</b>、<b>TEAM POWER 显示 0</b>、"
     "<b>MONTHLY BEST RANK 显示 UNRANKED</b> —— 现已全部修复，"
     "会显示真实名次与队伍战力。", "tech"),
    ("2026-11-02", "第 2 特训场恢复显示",
     "「第 2 特训场」此前点进去关卡列表是空的，现在可以正常进入并挑战。"
     "由于原版关卡资源不在客户端资源包里，当前使用的是<b>虚拟塔的关卡内容</b>，"
     "战斗本身可以正常进行。", "tech"),

    # ---------- 2026-11-01 ----------
    ("2026-11-01", "赛季战对战记录修复",
     "此前赛季战打完不会留下对战记录，记录页永远显示「没有记录」。"
     "现在每一场都会记录：对手、名次、队伍战力、胜负、分数变化。", "tech"),
    ("2026-11-01", "赛季战 RANK 显示修复",
     "赛季战页面 RANK 显示 <b>UNRANKED</b> 的问题已修复，"
     "重新进入页面后会显示当前真实名次。", "tech"),

    # ---------- 2026-10-31 ----------
    ("2026-10-31", "代表战独立编组",
     "大奖赛（代表战）现在使用<b>独立的 3v3 编组</b>，"
     "与竞技场 / PVP 的编组分开设置。"
     "在「大奖赛成员管理」里编好的队伍会直接用于代表战。", ""),
    ("2026-10-31", "代表战计分规则",
     "代表战初始分数 <b>200</b>，胜利 <b>+50</b>，失败 <b>-30</b>，"
     "分数实时反映在 RANK 与排行榜上。", ""),
    ("2026-10-31", "代表战对手池优化",
     "对手池里<b>编组不完整的队伍</b>（缺少 FRONT / BACK / ASSIST 任一位置）"
     "已全部过滤，代表战不会再抽到残缺阵容的对手。", "tech"),

    # ---------- 2026-10-30 ----------
    ("2026-10-30", "魅力贴纸全员满级",
     "所有魅力贴纸都提升到了 <b>10 级满级</b>。每张按自己原有的档位成长，"
     "SSR 攻击贴纸满级后是 89～109，不搞成一刀切。", ""),
    ("2026-10-30", "魅力贴纸可以存进仓库",
     "贴纸一览里选中后可以<b>存入仓库</b>，仓库里的也能<b>取回背包</b>。"
     "两边的数量分开计算，存进去时如果正装在队伍里会自动卸下。", "tech"),
    ("2026-10-30", "魅力贴纸可以出售",
     "不要的贴纸可以卖掉换 <b>luna</b>（贴纸强化用的货币）。"
     "出售同样会把贴纸从队伍和编组里摘干净，不会留下空引用。", "tech"),
    ("2026-10-30", "持有上限全面放开",
     "贴纸持有上限 <b>750 → 9999</b>，卡片 <b>999 → 9999</b>，"
     "待机室 <b>850 → 9999</b>。之前这些界面一进去就显示「已满」，现在不会了。", "tech"),
    ("2026-10-30", "零资源安装修复",
     "「免下载」版本装到新手机上会卡在连接画面进不去游戏 —— "
     "原因是客户端内置的资源清单号和服务端一致，客户端便认为「一个资源都不缺」，"
     "结果清单是空的。现在服务端下发时把清单号抬高，新手机能正常拉取资源清单。", "tech"),

    # ---------- 2026-10-29 ----------
    ("2026-10-29", "故事界面全面恢复",
     "<b>主线 29 章 305 关</b>、<b>活动 133 个</b>、角色故事、天月试炼（EC）、"
     "季节性故事（ASMR / 生日）全部可以正常浏览。"
     "活动封面补齐 <b>159 张</b>，章节从下往上排（日本习惯），跟原版一致。", ""),

    # ---------- 2026-10-28 ----------
    ("2026-10-28", "资源按需下载",
     "新手机不必先等 <b>12 GB</b> 资源全部下完才能玩："
     "客户端可以边下边玩，用到哪个资源再拉哪个；"
     "同时加了下载校验，中断或损坏的文件会自动重下。", ""),

    # ---------- 2026-10-27 ----------
    ("2026-10-27", "主数据全量补齐",
     "从官方接口的抓包里补进了 <b>21,530 条</b>主数据（49 张表）："
     "联动活动、塔、大奖赛技能等此前空着的表都填上了。"
     "主数据从 219 张表 / 107 MB 扩到 <b>219 张 / 108 MB</b>。", ""),
    ("2026-10-27", "游戏资源补齐到 99.9%",
     "8 万多个资源包（语音 / 动作 / 特效 / 音效 / 音乐 / 服装 / 角色 / 道具 / "
     "家具 / 图片 / 3D 背景）全部就位，覆盖 <b>99.9%</b>。"
     "之前会「卡在加载」「模型空白」的那些界面，现在都能正常显示。", "tech"),

    # ---------- 2026-10-25 ----------
    ("2026-10-25", "客户端全中文",
     "<b>登录之前</b>的界面也汉化了：标题画面、「数据继承」弹窗、账号管理、"
     "通信错误提示。此前这些字写在客户端里、登录后才拉服务端译文，"
     "所以一直显示日文 —— 这次直接改进了客户端。", "tech"),
    ("2026-10-25", "菜单精简",
     "去掉了用不上的入口：<b>Google Play 账号关联</b>、成就、帮助、媒体、联系我们。"
     "MENU 里现在只剩游戏本身的功能格 + 账号管理 + 返回标题。", ""),

    # ---------- 2026-10-24 ----------
    ("2026-10-24", "赛季战入口插图更新",
     "大奖赛第一入口（赛季战）的横幅换成了 <b>SEASON 4 海报 + FREE PLAY</b> 横幅，"
     "点开后的详情页顶部大图同步更新。", ""),
    ("2026-10-24", "大奖赛改为无限期",
     "大奖赛与赛季战的结束时间改成远期，<b>每天出击次数改为不限</b>。"
     "不会再出现「活动已结束」或者次数用完进不去的情况。", ""),
    ("2026-10-24", "第 3 / 4 个入口的插图修复",
     "竞技场与斗技场的横幅此前是空白或者错位，现在与对应的场地一致。", "tech"),

    # ---------- 2026-10-23 ----------
    ("2026-10-23", "大奖赛中断续战修复",
     "大奖赛打到一半退出游戏，重进时<b>可以正确继续</b>，"
     "不会再出现「记录还在但接不上」的死循环。", "tech"),

    # ---------- 2026-10-22 ----------
    ("2026-10-22", "四个 PVP 玩法全部打通",
     "<b>赛季战 / 大奖赛代表战 / 竞技场 / 斗技场</b>四个入口都能进、都能打。"
     "此前部分入口点进去是黑屏，或者排行榜永远空着。", ""),
    ("2026-10-22", "网络自检页",
     "连不上服务器时，手机浏览器打开 <code>/page/repair</code> 可以自查："
     "服务器在不在、你的网络通不通、当前用的哪个地址。", ""),

    # ---------- 2026-10-21 ----------
    ("2026-10-21", "战斗服装跟随卡面",
     "战斗里角色穿的衣服现在与所选<b>卡面立绘一致</b>。"
     "此前所有卡都穿该角色的默认服，换卡也看不出区别。", ""),
    ("2026-10-21", "第 1 章背景恢复",
     "第 1 章的战斗背景换回原版的<b>黄昏草原</b>，"
     "不再是满屏森林树挡着角色。", ""),
    ("2026-10-21", "第 2 / 3 章背景位置修复",
     "第 2 章校庭、第 3 章喷水公园的背景此前被放到离角色很远的位置，"
     "导致<b>角色陷入地面</b>或<b>整片黑屏</b>，现已修正。", ""),
    ("2026-10-21", "BOSS 进场动画调整",
     "去掉了 BOSS 登场时原地旋转 180 度的特写，直接进入战斗。", ""),
    ("2026-10-21", "虚拟塔赛季倒计时移除",
     "任务页「虚拟塔」图标上的剩余天数已去掉，界面更干净。", ""),

    # ---------- 2026-10-20 ----------
    ("2026-10-20", "公告窗口背景透明",
     "公告、实现、账号、帮助四个页面的底色都改成了透明，"
     "打开时能直接看到背后的游戏画面。", "tech"),
    ("2026-10-20", "大奖赛三个竞技场恢复",
     "「衣装盛（代表战）」「第 1 特训场（玩家对战）」「第 2 特训场（PvE）」"
     "三个入口现在都会显示，各自的插图与对应的场地一致。", ""),
    ("2026-10-20", "点竞技场黑屏修复",
     "此前点击竞技场入口会黑屏、无法操作，现已修复，可以正常进入。", "tech"),
    ("2026-10-20", "PvP 技能与服装盘修复",
     "大奖赛队伍编成的技能图标、服装盘里的技能详情此前是空白的，"
     "现在都能正常显示。", "tech"),
    ("2026-10-20", "客户端更新（cn.34）",
     "需要到 <a href=\"/apk\">下载页</a> 重新安装最新客户端。"
     "<b>直接覆盖安装即可，存档在服务器上，不会丢。</b>", ""),

    # ---------- 2026-10-19 ----------
    ("2026-10-19", "训练界面修复",
     "5 种训练现在都能正常进入：呼啦圈、跳绳、竹刀会显示对应道具，"
     "瑜伽动作与高级·超级图标已修正，界面全部汉化。", ""),

    # ---------- 2026-10-18 ----------
    ("2026-10-18", "中断续战判定修复",
     "此前「是否需要续战」的判定恒为真，每次启动都会被问一次。"
     "现在按客户端实际存在的战斗记录判断：只有真的中断过才提示续战。", "tech"),

    # ---------- 2026-10-17 ----------
    ("2026-10-17", "「设为我的照片」已可用",
     "此前在照片列表里选中一张再点「设为我的照片」，会提示上传失败。"
     "现在可以正常设置，设置后<b>资料页顶部</b>显示的就是你选中的那一张。", ""),
    ("2026-10-17", "个人资料看板娘修复",
     "个人资料页显示的角色现在与<b>主页看板娘一致</b>。"
     "此前无论主页设成谁，资料页都固定显示同一个角色。", ""),
    ("2026-10-17", "技能图标与魅力贴纸修复",
     "卡片上的技能图标此前全部空白，现已正常显示；"
     "魅力贴纸的 6 个槽位也不再留空，属性加成正常计入。", ""),
    ("2026-10-17", "客户端更新",
     "建议到 <a href=\"/apk\">下载页</a> 重新安装最新客户端。"
     "<b>直接覆盖安装即可，存档在服务器上，不会丢。</b>", ""),

    # ---------- 2026-10-16 ----------
    ("2026-10-16", "「数据继承」界面汉化",
     "标题画面左下角「账号」里的那三个入口现在是中文了："
     "<b>账号登录 / 存档登录 / IP地址登录</b>，"
     "连同两个确认弹窗和两个密码输入窗一起。", ""),
    ("2026-10-16", "队伍编成保存修复",
     "修复了「只有队长能保存、一换队友就卡住」的问题。"
     "原因是存档里同一张卡出现了两次、以及槽位数被写少，客户端比对时撞上空位。 "
     "服务端现在会去重并保持正确的槽位数。", "tech"),

    # ---------- 2026-10-14 ----------
    ("2026-10-14", "阳光度假村（VR 夏活）修复",
     "VR 水鉄砲的关卡列表与成员选择、按摩（リフレ）的道具与奖励模式、"
     "健身的角色镜头，均已修复或重新调整，三条内容现在都能正常进入。", ""),

    # ---------- 2026-10-13 ----------
    ("2026-10-13", "资源缓存修复",
     "修复了部分已下载的资源被存放到错误位置、导致同一批资源被反复下载的问题。", "tech"),

    # ---------- 2026-10-12 ----------
    ("2026-10-12", "启动速度大幅优化",
     "修复了一处启动时<b>重复传输约 8 MB 数据</b>的问题 —— 此前每次冷启动都要"
     "重新下载一遍完整的资源清单。现在进入游戏明显更快，也省下了这笔流量。", "tech"),

    # ---------- 2026-10-11 ----------
    ("2026-10-11", "启动公告已恢复",
     "此前启动时弹出的公告窗口是<b>空白</b>的（图片地址指向早已下线的官方 CDN），"
     "现在会显示本版本的功能一览。", "tech"),

    # ---------- 2026-10-09 ----------
    ("2026-10-09", "资源下载已修复",
     "此前从<b>其他网络 / 其他手机</b>访问时，资源列表拿不到，"
     "界面会一直停在 <b>DATA DOWNLOADING</b>，或者干脆一片空白。"
     "现已修复，任何网络下都能正常下载。", "tech"),
    ("2026-10-09", "闹钟功能已可用",
     "可以正常设定闹钟，到点准时唤醒，响铃时播放游戏内选定的角色语音，"
     "通知栏同步显示角色留言。", ""),
    ("2026-10-09", "客户端更新（通知权限）",
     "补充了通知与精确闹钟所需的权限声明；重装客户端后闹钟设置会自动恢复。", ""),

    # ---------- 2026-10-08 ----------
    ("2026-10-08", "VR 卡拉 OK 已修复",
     "此前进入后界面空白、无法选曲，现已恢复正常。", ""),
    ("2026-10-08", "字体优化",
     "中文显示更完整，数字与英文恢复原版字形。", "tech"),
    ("2026-10-08", "公告窗口整理",
     "标签精简为「公告」与「实现」两项，分别对应本公告页和功能清单。", ""),
    ("2026-10-08", "标题画面",
     "原有三个按钮合并为一个「账号」入口。", ""),

    # ========================================================================
    # 立项期：2026-09-28 ~ 2026-10-07
    #
    # 用户 2026-11-07 要求「把从 9 月 28 号立项到今天的全部更新日志都加到
    # 链接公告里」。这一段原来只写了 10-08 以后的，早期记录散在
    # README.md / STATUS.md（09-29）、REVIVAL_REPORT.md（10-02）、
    # AG2_MAP.md（10-05）和代码注释里，这里逐条并回来。
    # 事实依据写在各条的括号里，不含推测。
    # ========================================================================

    # ---------- 2026-10-07 ----------
    ("2026-10-07", "「点开始游戏回标题」已修复",
     "此前点「开始游戏」会被弹回标题画面、进不去主页。"
     "原因是客户端本地留着一条旧战斗记录（main1_12），服务端按原样回放时对不上；"
     "现在卡组丢失会自动按同一套确定性算法重算，旧战斗记录再也挡不住玩家。", "tech"),
    ("2026-10-07", "APK 下载文件名修正",
     "下载到的安装包恢复成带版本号的原名（如 AG2JP_v2_CN_ondemand.apk），"
     "同时装多个版本时不用再靠 md5 分辨装的是哪一个。", "tech"),

    # ---------- 2026-10-06 ----------
    ("2026-10-06", "VR 剧本数据恢复",
     "从离线存档里解出游戏原本的剧本表（3090 条），"
     "VR 卡拉 OK 选曲后不再两秒自动关闭，VR 更衣的动作脚本列表也补齐了"
     "（每个角色 4 条）。这些文本既不在 APK、也不在资源树里，只能这样恢复。", ""),

    # ---------- 2026-10-05 ----------
    ("2026-10-05", "启动速度大幅提升",
     "<b>24 万个资源文件</b>的索引改成从磁盘缓存读取，不再每次重启都重新扫一遍"
     "（原来要 60~90 秒，期间所有请求都被拖慢）。"
     "服务端重启后第一次进游戏不再卡在连接画面。", "tech"),

    # ---------- 2026-10-04 ----------
    ("2026-10-04", "健身功能上线",
     "健身课程、卡路里消耗与训练记录全部可用。", ""),
    ("2026-10-04", "每台手机独立账号凭证",
     "注册时按设备单独签发凭证，换手机、重装客户端都不会互相顶号；"
     "同一次启动里 IPv4 / IPv6 两条链路也会一起认领，不会因为换个协议栈就掉线。", "tech"),

    # ---------- 2026-10-03 ----------
    ("2026-10-03", "剧情剧本库补齐",
     "主线、活动、角色剧情的剧本共 <b>3090 条</b>全部导入，"
     "此前只能看开头的剧情现在可以完整播放。", ""),
    ("2026-10-03", "序列码功能上线",
     "「序列码」页面恢复，可以输入兑换码并领取奖励（任意码均有效）。", ""),

    # ---------- 2026-10-02 ----------
    ("2026-10-02", "全部界面打通",
     "启动 → 标题 → 主页 → 战斗 → 抽卡 → 商店 → 我的房间，整条流程完整可玩。"
     "客户端实际发出的 <b>253 个接口</b>全部实测通过："
     "缺失 <b>0</b>、空对象 <b>0</b>、空值 <b>0</b>；"
     "启动批次 170 个调用 170/170 全部命中。", ""),
    ("2026-10-02", "个人资料 / 背包 / VR 更衣 / 菜单修复",
     "个人资料卡面、道具一览（背包）、VR 更衣、菜单四项界面恢复正常显示。", ""),
    ("2026-10-02", "卡牌界面完整",
     "卡牌列表四个页签、十连抽演出、卡面随机显示全部可用，"
     "4★ 卡面覆盖 <b>85.4%</b>。", ""),
    ("2026-10-02", "作战房间（我的房间）已修复",
     "此前打开会停在加载画面，现已可以正常进入，家具摆放、楼层切换均可用。", ""),

    # ---------- 2026-10-01 ----------
    ("2026-10-01", "换装功能上线",
     "角色服装可以自由更换，衣柜、服装详情与预览全部可用。", ""),

    # ---------- 2026-09-30 ----------
    ("2026-09-30", "战斗数值模型完成",
     "伤害、暴击、属性克制、副卡加成等战斗计算全部按原作 <code>settings</code> 表里的"
     "官方常量重建（攻击系数 50、防御系数 33、暴击率 10%、副卡贡献 30%），"
     "不是估值 —— 战斗过程可以正常结算。", ""),

    # ---------- 2026-09-29 ----------
    ("2026-09-29", "游戏资源完整恢复",
     "<b>163,729 个资源文件 / 12.25 GiB</b> 全部恢复到手机，"
     "模型、立绘、背景、语音、BGM 不再缺失。"
     "此前装包时 Android 因版本降级做了卸载重装，应用私有目录被清空，"
     "这才是「游戏打不开」的真正原因。", ""),
    ("2026-09-29", "客户端稳定版完成",
     "移除全部调试补丁后的干净版本：UI 恢复正常、3D 模型不再报空引用。"
     "调试跳板会破坏方法的调用参数（AESCrypt 那次只存了 x0/x1，"
     "把 mode/padding 的 x2/x3 冲掉了），这条教训后来写进了全部补丁流程。", "tech"),

    # ---------- 2026-09-28（立项） ----------
    ("2026-09-28", "私服首次进入主页",
     "游戏第一次成功连上自建服务端：启动 → 标题 → 主页完整显示，"
     "等级 160、石英 42800、BP 999 全部正常读取。", ""),
    ("2026-09-28", "客户端加密库修复",
     "补齐 <code>set_Padding</code>，客户端不再卡在加密库，可以正常进入游戏。"
     "在此之前 APK 只能停在校验阶段。", "tech"),
]


def _changelog_cards(limit=None):
    """首页与 /page/changelog 用的卡片式渲染。"""
    rows = CHANGELOG if limit is None else CHANGELOG[:limit]
    out = []
    for d, t, desc, tag in rows:
        cls = "tag tech" if tag == "tech" else "tag"
        out.append(
            '<div class="card"><div class="title">%s'
            '<span class="%s">%s</span></div>'
            '<div class="desc">%s</div></div>' % (t, cls, d, desc))
    return "\n".join(out)


def _changelog_items(limit=None):
    """游戏内公告页用的列表式渲染（那个模板是 ul/li 结构）。"""
    rows = CHANGELOG if limit is None else CHANGELOG[:limit]
    return "\n".join(
        '<li><span class="date">%s</span><b>%s</b> ─ %s</li>'
        % (d, t, desc) for d, t, desc, tag in rows)


# /page/changelog —— 完整更新日志。样式与首页保持一致，但只列更新。
CHANGELOG_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>更新日志</title>
<style>
 body{{margin:0 auto;padding:20px 18px 40px;background:#f4f6f8;color:#222;
      font:15px/1.75 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif;
      max-width:760px}}
 h1{{margin:0 0 2px;font-size:22px;color:#1b6fa8}}
 .sub{{color:#777;font-size:12px;margin-bottom:18px}}
 .card{{background:#fff;border:1px solid #dde3e8;border-radius:8px;
       padding:13px 15px;margin:8px 0}}
 .title{{font-size:15px;font-weight:600;color:#222;margin-bottom:2px}}
 .desc{{color:#555;font-size:13px;margin-top:3px}}
 .tag{{display:inline-block;font-size:11px;padding:1px 6px;border-radius:3px;
      background:#eef2f5;color:#667;margin-left:6px;vertical-align:1px}}
 .tag.tech{{background:#eef6fc;color:#1b6fa8}}
 a{{color:#1b6fa8;text-decoration:none}}
 a:hover{{text-decoration:underline}}
 .btn{{display:inline-block;background:#eef2f5;color:#1b6fa8;
      padding:7px 16px;border-radius:5px;font-size:14px;font-weight:600}}
 .btn:hover{{background:#e2eaf0;text-decoration:none}}
 footer{{margin-top:26px;padding-top:14px;border-top:1px solid #e4e9ed;
        color:#999;font-size:12px;text-align:center}}
</style></head><body>

<h1>更新日志</h1>
<div class="sub">妃十三学园 2　复刻服务器 &nbsp;/&nbsp; 共 {count} 条更新</div>

{items}

<div style="text-align:center;margin-top:18px">
  <a class="btn" href="/">返回首页</a>
</div>

<footer>
  复刻服务器 / 非官方 / 仅供存档研究<br>
  数据与美术资源取自官方离线构建 (6.0.3) 的分发数据，版权归原权利人所有
</footer>
</body></html>
"""


HOME_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>妃十三学园 2　复刻服务器</title>
<style>
 body{{margin:0;padding:20px 18px 40px;background:#f4f6f8;color:#222;
      font:15px/1.75 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif;
      max-width:760px;margin:0 auto}}
 h1{{margin:0 0 2px;font-size:22px;color:#1b6fa8}}
 .sub{{color:#777;font-size:12px;margin-bottom:20px}}
 h2{{margin:26px 0 10px;font-size:16px;padding-left:9px;border-left:4px solid #1b6fa8}}
 a{{color:#1b6fa8;text-decoration:none}}
 a:hover{{text-decoration:underline}}
 .card{{background:#fff;border:1px solid #dde3e8;border-radius:8px;
       padding:13px 15px;margin:8px 0}}
 /* Links are shown as buttons rather than printed URLs: the address is in the
    href (and the browser's status bar on hover) but not spelled out on the
    page, so the index stays readable and nothing gets copied by hand. */
 .btn{{display:inline-block;background:#1b6fa8;color:#fff;
      padding:7px 16px;border-radius:5px;font-size:14px;font-weight:600;
      line-height:1.4}}
 .btn:hover{{background:#155a8a;text-decoration:none}}
 .btn.ghost{{background:#eef2f5;color:#1b6fa8}}
 .btn.ghost:hover{{background:#e2eaf0}}
 .title{{font-size:15px;font-weight:600;color:#222;margin-bottom:2px}}
 .desc{{color:#555;font-size:13px;margin-top:3px}}
 .tag{{display:inline-block;font-size:11px;padding:1px 6px;border-radius:3px;
      background:#eef2f5;color:#667;margin-left:6px;vertical-align:1px}}
 .tag.no{{background:#fdeeee;color:#b04a4a}}
 .tag.tech{{background:#eef6fc;color:#1b6fa8}}
 .hero{{background:#eef6fc;border:1px solid #1b6fa8;border-radius:8px;
       padding:14px 16px;margin-bottom:8px}}
 footer{{margin-top:30px;padding-top:14px;border-top:1px solid #e4e9ed;
        color:#999;font-size:12px;text-align:center}}
</style></head><body>

<h1>妃十三学园 2　复刻服务器</h1>
<div class="sub">オルタナティブガールズ2 &nbsp;/&nbsp; 客户端 v5.9.1 &nbsp;/&nbsp; 非官方存档复刻</div>

<div class="hero">
官方服务于 <b>2021-10-31</b> 终止。这里是一个自建的复刻服务器，
让老客户端重新跑起来。服务器已接入公网，任何网络均可连接。
</div>

<h2>开始游玩</h2>

<div class="card">
  <div class="title">游戏客户端<span class="tag">必装</span></div>
  <div class="desc">
    已内置本服务器地址，装好即可玩。约 85 MB，支持断点续传。
    签名一致，<b>可以直接覆盖安装，存档不会丢</b>。
    <br>当前版本含：最佳照片上传、队伍编成保存、技能图标与魅力贴纸修复。
  </div>
  <div style="margin-top:9px">
    <a class="btn" href="/apk">下载客户端</a>
    <a class="btn ghost" href="/apk/history">历史包体</a>
  </div>
</div>

<div class="card">
  <div class="title">日本語版クライアント<span class="tag">日本語</span></div>
  <div class="desc">
    ゲーム内テキストがすべて<b>日本語</b>のクライアントです。<br>
    サーバーアドレスは設定済みですので、インストールするだけで遊べます。
    約 85 MB、レジューム（途中からの再開）に対応しています。<br>
    署名は中国語版と同一ですので、<b>上書きインストールできます</b>。
    セーブデータはサーバー側に保存されるため、消えることはありません。<br>
    <span style="color:#666">※本クライアントは中国語版と同じサーバーに接続します。
    アカウント・セーブデータは共通です。</span>
  </div>
  <div style="margin-top:9px">
    <a class="btn" href="/apk/jp">ダウンロード</a>
    <a class="btn ghost" href="/apk/history">過去のバージョン</a>
  </div>
</div>

<div class="card">
  <div class="title">离线完整版 6.0.3<span class="tag tech">可选</span></div>
  <div class="desc">
    官方 <b>6.0.3</b> 完整资源包，约 <b>112 MB</b>，<b>不用边玩边下</b> ——
    装好就是一个完整的离线客户端。
    和上面那个复刻包<b>同包名、同签名</b>，可以互相覆盖安装，存档不会丢。
    <br>适合想一次装完、不想等资源慢慢下载的情况。
  </div>
  <div style="margin-top:9px">
    <a class="btn ghost" href="/apk/offline">下载离线完整版</a>
    <a class="btn ghost" href="/apk/offline/info">查看 MD5</a>
  </div>
</div>

<div class="card">
  <div class="title">校验文件是否完整</div>
  <div class="desc">
    下载完成后，点这里可以看到服务器上那个文件的大小和 MD5，用来核对有没有传坏。
  </div>
  <div style="margin-top:9px"><a class="btn ghost" href="/apk/info">查看大小与 MD5</a></div>
</div>

<div class="hero" style="background:#fffaf0;border-color:#e0a94a">
  <b>第一次玩会比较慢，这是正常的。</b><br>
  游戏资源是<b>边玩边下</b>的，不是一次装完。新装的客户端第一次进某个界面时，
  要现场从服务器拉那一块资源，所以会卡一下；之后本地有了缓存，再进同一处就快了。
  <br><br>
  大致感受：<b>主页</b>首次约一两分钟，<b>第一次进战斗</b>会等久一些。
  第二次开始就和正常游戏一样了。
</div>

<h2>最近更新</h2>

{changelog_recent}

<div class="card" style="text-align:center">
  <a class="btn ghost" href="/page/changelog">查看全部更新日志（{changelog_count} 条）</a>
</div>

<h2>游戏内公告</h2>

<div class="card">
  <div class="title">公告<span class="tag">中文</span></div>
  <div class="desc">
    启动游戏时弹出的页面。服务器说明、最近更新、运行须知。
  </div>
  <div style="margin-top:9px"><a class="btn ghost" href="/page/notice">打开这一页</a></div>
</div>

<div class="card">
  <div class="title">实现的功能<span class="tag">中文</span></div>
  <div class="desc">
    现在真的能打开、能玩到的内容，数字由服务器按主数据实时统计。
    对应游戏里「实现」标签。
  </div>
  <div style="margin-top:9px"><a class="btn ghost" href="/page/notice_pr">打开这一页</a></div>
</div>

<div class="card">
  <div class="title">使用条款<span class="tag">中文</span></div>
  <div class="desc">
    本服务的正式使用条款，使用本服务即视为同意全部内容。
    对应游戏里「开始之前」的「利用規約」按钮。
  </div>
  <div style="margin-top:9px"><a class="btn ghost" href="/page/rule">打开这一页</a></div>
</div>

<h2>资源与工具</h2>

<div class="card">
  <div class="title">资源浏览器<span class="tag tech">只读</span></div>
  <div class="desc">
    按名字搜索游戏内的贴图 / 模型 / 音频包，点进去可直接下载。
  </div>
  <div style="margin-top:9px">
    <a class="btn ghost" href="/assets">打开资源浏览器</a>
  </div>
</div>

<div class="card">
  <div class="title">服务器管理<span class="tag no">仅局域网</span></div>
  <div class="desc">
    查看请求日志、读写存档。<b>从公网访问一律返回 403</b>，
    只在服务器本机或同一局域网内可用。
  </div>
</div>

<h2>状态</h2>
<div class="card">
  <div class="desc">
    已缓存主数据 <b>{saves}</b> 份 · 资源包 <b>{bundles}</b> 个（缺失 0）·
    卡片 <b>{card}</b> 张 · 服装 <b>{dress}</b> 件 · 角色 <b>{chars}</b> 位<br>
    服务器地址：<code>ag2jp.xyz</code>（Cloudflare 隧道接入，无需公网 IP）
  </div>
</div>

<footer>
  复刻服务器 / 非官方 / 仅供存档研究<br>
  数据与美术资源取自官方离线构建 (6.0.3) 的分发数据，版权归原权利人所有
</footer>
</body></html>
"""


@app.api_route("/", methods=["GET", "HEAD"])
async def home_page():
    """Index of everything this server exposes, for someone who just has the URL."""
    nums = _notice_numbers()
    # ★ 2026-10-30 用户要求「主页最近更新只显示三条」，
    #   完整列表在 /page/changelog。
    nums["changelog_recent"] = _changelog_cards(3)
    nums["changelog_count"] = len(CHANGELOG)
    print(f"[page] / -> 首页索引", flush=True)
    return Response(content=HOME_HTML.format(**nums),
                    media_type="text/html; charset=utf-8")


# HEAD is declared explicitly, and that is load-bearing. starlette 1.7 no longer
# adds HEAD to a route that only lists GET, but the catch-all at the bottom of
# this file DOES accept HEAD -- so a HEAD /apk fell through to it and came back
# as `{"success":true}` with content-length 16. Observed in the wild: an
# `okhttp/3.14.9` client probed HEAD /apk, saw a 16-byte file, and never issued
# the GET. FileResponse answers HEAD properly (headers only, real length).
#
# This applies to every human-facing route below: /, /apk, /apk/info,
# /page/{name}, /notice.png. Anything that stays GET-only is invisible to a
# HEAD probe.
# --------------------------------------------------------------- 历史包体目录
#
# 2026-11-06 用户要求「单独写一个链接，把历史包体按时间顺序排序」。
# 扫描 releases\（正式发布目录）和打包工作目录，只收 AG2JP_*.apk 的正式命名，
# 排除 _unsigned/_aligned/_signed/_raw/_stage 这些同名中间产物。
HISTORY_DIRS = [os.path.join(HERE, "releases"), r"D:\ag2work"]


def _history_apks():
    out = []
    seen = set()

    def add(p, display):
        base = os.path.basename(p)
        if not base.lower().endswith(".apk") or not base.startswith("AG2JP_"):
            return
        low = base.lower()
        if any(x in low for x in ("_unsigned", "_aligned", "_signed",
                                  "_raw", "_stage", "_phone")):
            return
        if not os.path.isfile(p) or p in seen:
            return
        seen.add(p)
        st = os.stat(p)
        out.append({"name": display, "path": p,
                    "size": st.st_size, "mtime": st.st_mtime})

    for d in HISTORY_DIRS:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            p0 = os.path.join(d, name)
            if os.path.isdir(p0):
                # ★ 2026-11-28 用户反馈「历史包体没有新包」：cn.130+ 的包全在
                #   releases\<版本名>\ 子目录里，只扫顶层永远看不到。
                #   只对 releases\ 往下看一层（D:\ag2work 下的子目录是打包中间
                #   产物，不列）。显示名带上目录：子目录里的文件名全都叫
                #   AG2JP_cn7.A34_ui.apk，不带上目录就全被去重成一个。
                if os.path.abspath(d) != os.path.abspath(os.path.join(HERE, "releases")):
                    continue
                try:
                    subs = os.listdir(p0)
                except OSError:
                    continue
                for sub in subs:
                    add(os.path.join(p0, sub), name + "/" + sub)
            else:
                add(p0, name)
    out.sort(key=lambda x: x["mtime"])
    return out


@app.api_route("/apk", methods=["GET", "HEAD"])
async def apk_download():
    """Hand out the patched client, for installing on a device by URL.

    Off unless AG2_APK_PATH points at a file, so a stock server never publishes
    a build by accident. FileResponse is used rather than reading the bytes:
    it answers Range requests, and at the tunnel's ~250 KB/s a 91 MB download
    takes minutes -- being able to resume matters.
    """
    from fastapi.responses import FileResponse
    # 指针文件优先（管理工具「发布」时写的），其次是启动时的环境变量。
    path = _pointer_path("apk") or os.environ.get("AG2_APK_PATH", "").strip()
    if not path or not os.path.exists(path):
        return JSONResponse({"error": "no apk configured",
                             "hint": "set AG2_APK_PATH"}, status_code=404)
    size = os.path.getsize(path)
    print(f"[apk] serving {path} ({size:,} B)", flush=True)
    # 下载时保存的文件名 = 磁盘上的真实文件名。
    #
    # 2026-10-05：曾按要求固定成 "AG2JP.apk"。
    # 2026-10-07：改回原名。原因是那时 releases\ 里只剩一个中文版，
    #   固定名挺好；现在同时挂着 v1 / v2 / 离线共存包三个，固定名下载下来
    #   全是 "AG2JP.apk"，装完根本分不出装的是哪个 —— 只能去对 md5。
    #   原名（AG2JP_v2_CN_ondemand.apk）自带版本信息。
    # ★ FileResponse 对非 ASCII 文件名会自动走 RFC 5987 的 filename*=utf-8''，
    #   所以就算以后文件名叫中文也不会乱码。
    return FileResponse(path, media_type="application/vnd.android.package-archive",
                        filename=os.path.basename(path),
                        headers={"Cache-Control": "no-store"})


@app.api_route("/apk/jp", methods=["GET", "HEAD"])
async def apk_jp_download():
    """日文包体（界面/文本全部日文），和中文版并列发布。

    ★ 2026-11-09 用户要求：「把 b0h apk 做一个日文包体公布在网站上」。
      内容 = B0H（含缓存上限补丁 + 网络地址补丁）+ 官方原版的
      5,555 行日文 CSV（汉化版只保留了 261 行中文，这次整份换成日文）。
      指针在 served_apks.json 的 apk_jp。
    """
    from fastapi.responses import FileResponse
    path = _pointer_path("apk_jp")
    if not path or not os.path.exists(path):
        return JSONResponse({"error": "no jp apk configured",
                             "hint": "set apk_jp in served_apks.json"},
                            status_code=404)
    size = os.path.getsize(path)
    print(f"[apk] serving JP {path} ({size:,} B)", flush=True)
    return FileResponse(path, media_type="application/vnd.android.package-archive",
                        filename=os.path.basename(path),
                        headers={"Cache-Control": "no-store"})


@app.api_route("/apk/history", methods=["GET", "HEAD"])
async def apk_history():
    """历史包体列表，按发布时间从新到旧。

    2026-11-06 用户要求：单独一个链接，把历史包体按时间顺序排好，每个都能下。
    只列 AG2JP_*.apk 的正式命名，排除 _unsigned/_aligned/_signed/_raw/_stage
    这些打包中间产物 —— 它们和正式包同名同内容，列出来只会让人下错。
    """
    from fastapi.responses import HTMLResponse
    import datetime
    items = _history_apks()
    rows = []
    for it in reversed(items):                      # 最新的排最前
        t = datetime.datetime.fromtimestamp(it["mtime"]).strftime("%Y-%m-%d %H:%M")
        rows.append(
            '<tr><td style="white-space:nowrap">%s</td>'
            '<td>%s</td>'
            '<td style="text-align:right;white-space:nowrap">%.1f MB</td>'
            '<td><a class="btn ghost" href="/apk/history/%s">下载</a></td></tr>'
            % (t, it["name"], it["size"] / 1048576.0, it["name"]))
    body = "".join(rows) or '<tr><td colspan="4">还没有历史包体</td></tr>'
    html = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>历史包体</title>
<style>
 body{margin:0 auto;padding:20px 18px 40px;background:#f4f6f8;color:#222;
      font:15px/1.7 "SimHei","Microsoft YaHei",sans-serif;max-width:820px}
 h1{margin:0 0 4px;font-size:22px;color:#1b6fa8}
 .sub{color:#777;font-size:12px;margin-bottom:18px}
 table{width:100%%;border-collapse:collapse;background:#fff;border:1px solid #dde3e8;border-radius:8px}
 td,th{padding:9px 10px;border-bottom:1px solid #eef2f5;font-size:14px;text-align:left}
 th{background:#f7fafc;color:#556;font-weight:600}
 tr:last-child td{border-bottom:none}
 a.btn{display:inline-block;background:#eef2f5;color:#1b6fa8;padding:5px 13px;
       border-radius:5px;text-decoration:none;font-size:13px}
 a.btn:hover{background:#e2eaf0}
 .back{display:inline-block;margin-top:16px;color:#1b6fa8;text-decoration:none;font-size:13px}
</style></head><body>
<h1>历史包体</h1>
<div class="sub">按发布时间从新到旧 · 共 %d 个 · 同签名可直接覆盖安装，存档在服务端不会丢</div>
<table><tr><th>发布时间</th><th>文件名</th><th style="text-align:right">大小</th><th></th></tr>
%s
</table>
<a class="back" href="/">← 返回首页</a>
</body></html>""" % (len(items), body)
    return HTMLResponse(html)


@app.api_route("/apk/history/{name:path}", methods=["GET", "HEAD"])
async def apk_history_download(name: str):
    """只允许下载 _history_apks() 白名单里的文件（防目录穿越）。

    ★ 2026-11-28：路径参数改成 {name:path}。子目录里的包显示名是
      "cn.139_noauth/AG2JP_cn7.A34_ui.apk"（带斜杠），{name} 匹配不上。
      安全性不变 —— 仍然只在白名单里找，找不到就 404。
    """
    from fastapi.responses import FileResponse
    for it in _history_apks():
        if it["name"] == name:
            return FileResponse(it["path"],
                                media_type="application/vnd.android.package-archive",
                                filename=os.path.basename(it["name"]),
                                headers={"Cache-Control": "no-store"})
    return JSONResponse({"error": "not found"}, status_code=404)


@app.api_route("/apk/info", methods=["GET", "HEAD"])
async def apk_info():
    """Size and hash, so a client can verify what it got.

    ★ 必须和 /apk 用同一套路径解析。曾经只改了 /apk 的下载路由而漏了这里，
      结果下载发的是指针指定的包、/apk/info 报的却是环境变量的包 ——
      管理工具正是靠这个端点显示「现在在发什么」，两处不一致就会显示错。
    """
    path = _pointer_path("apk") or os.environ.get("AG2_APK_PATH", "").strip()
    if not path or not os.path.exists(path):
        return JSONResponse({"error": "no apk configured"}, status_code=404)
    import hashlib
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return {"file": os.path.basename(path), "bytes": os.path.getsize(path),
            "md5": h.hexdigest()}


@app.api_route("/apk/jp/info", methods=["GET", "HEAD"])
async def apk_jp_info():
    """日文版包的大小与 MD5。

    ★ 2026-11-11 用户要求：管理台「包体」页要能看到日文版下发的是哪个包。
      必须和 /apk/jp 用同一套指针解析（apk_jp），否则会出现
      「下载发的是 A、info 报的是 B」的老问题（见 /apk/info 的注释）。
    """
    path = _pointer_path("apk_jp")
    if not path or not os.path.exists(path):
        return JSONResponse({"error": "no jp apk configured",
                            "hint": "set apk_jp in served_apks.json"},
                            status_code=404)
    import hashlib
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return {"file": os.path.basename(path), "bytes": os.path.getsize(path),
            "md5": h.hexdigest()}


# --------------------------------------------------------------- 离线版共存包
#
# 离线众测版（6.0.3 / versionCode 266）和第一中文版原本同包名
# `jp.co.cyberagent.alternajp`，装一个会顶掉另一个。要让两者共存，
# 把离线版的包名等长换成了 `jp.co.cyberagent.alternaj2`（见
# tools/_make_coexist.py 与 releases/README.md）。
#
# 路径优先取环境变量 AG2_APK_OFFLINE_PATH，没设就找 releases 下的默认文件名
# —— 这样 start_server.ps1 不配也能用，配了则以环境变量为准。
def _offline_apk_path() -> str:
    p = _pointer_path("offline") or os.environ.get("AG2_APK_OFFLINE_PATH", "").strip()
    if p and os.path.exists(p):
        return p
    cand = os.path.join(HERE, "releases", "AG2JP_offline_coexist_aligned.apk")
    return cand if os.path.exists(cand) else ""


# ---------------------------------------------------------------- 发布指针
#
# 「当前下发哪个包」原本只由环境变量决定，而环境变量是 start_server.ps1 在
# 进程启动那一刻设好的 —— 起来之后谁也改不了。后果：管理工具（D:\AG2Tool）
# 里那个「发布为下载包」按钮只能把文件复制到一个没人读的路径，**完全是空转**。
#
# 这里加一层指针文件，每次请求重新读，于是「发布」即时生效、
# **不用重启服务端**（重启要 30 多秒，还会打断正在玩的玩家，代价很大）。
#
# ★ 指针文件不存在 / 读不动 / 指向的文件没了 —— 一律返回 ""，
#   调用方回退到原来的环境变量逻辑。也就是说**没有这个文件时，行为与以前一字不差**。
#
# 文件长这样（两个键都可选）：
#   {"apk": "D:\\ag2severs\\releases\\AG2JP_v2_CN_ondemand.apk",
#    "offline": "D:\\ag2severs\\releases\\AG2JP_offline_coexist_aligned.apk"}
SERVED_POINTER = os.path.join(HERE, "served_apks.json")


def _pointer_path(key: str) -> str:
    try:
        with open(SERVED_POINTER, "r", encoding="utf-8") as f:
            p = (json.load(f).get(key) or "").strip()
    except Exception:
        return ""
    return p if p and os.path.exists(p) else ""


@app.api_route("/apk/offline", methods=["GET", "HEAD"])
async def apk_offline_download():
    """Hand out the offline build (renamed package, coexists with the CN build).

    HEAD is declared explicitly for the same reason as /apk: the catch-all at
    the bottom of this file accepts HEAD, and a HEAD that falls through comes
    back as a 16-byte JSON body -- an okhttp client probing it would think the
    file is 16 bytes and never issue the GET.
    """
    from fastapi.responses import FileResponse
    path = _offline_apk_path()
    if not path:
        return JSONResponse({"error": "no offline apk configured",
                             "hint": "set AG2_APK_OFFLINE_PATH"}, status_code=404)
    size = os.path.getsize(path)
    print(f"[apk] serving offline {path} ({size:,} B)", flush=True)
    # 同 /apk：用磁盘上的真实文件名，不用固定名（2026-10-07 起）。
    return FileResponse(path, media_type="application/vnd.android.package-archive",
                        filename=os.path.basename(path),
                        headers={"Cache-Control": "no-store"})


@app.api_route("/apk/offline/info", methods=["GET", "HEAD"])
async def apk_offline_info():
    """Size and hash of the offline build."""
    path = _offline_apk_path()
    if not path:
        return JSONResponse({"error": "no offline apk configured"}, status_code=404)
    import hashlib
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    # ★ 2026-10-24：这里原来是硬编码的「alternaj2 / 可共存」，那是早期
    #   AG2JP_offline_coexist_aligned.apk 的情况。现在离线包改成了**同包名**
    #   `jp.co.cyberagent.alternajp` + 同一张证书（AG2 Private Server），
    #   和复刻包只能**互相覆盖**、不能共存。硬编码会误导玩家。
    #   package / version_name 直接从文件名推不出来，所以保留常量，
    #   但换成当前实际值；换包时记得同步改这两行。
    return {"file": os.path.basename(path), "bytes": os.path.getsize(path),
            "md5": h.hexdigest(),
            "package": "jp.co.cyberagent.alternajp", "version_name": "6.0.3",
            "note": "离线众测版 6.0.3（versionCode 268，AG2 签名）；"
                    "与复刻包同包名同签名，可互相覆盖安装、数据保留，不能共存"}


_octo_res_md5 = {"mtime": None, "map": None}


def _octo_resource_md5() -> dict:
    """Octo 资源名 -> md5, parsed once from the raw database.

    The banner route needs this so a settings value can name an Octo resource
    directly (`/banner/0000/img_pvp_2003_01_list`) instead of a PNG that has to
    be dropped into static/banner_cache by hand. Parsed by mtime so editing the
    database does not need a restart.
    """
    global _octo_res_md5
    path = PDB_RAW_FILE
    if not os.path.exists(path):
        return {}
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    if _octo_res_md5["mtime"] == mt and _octo_res_md5["map"] is not None:
        return _octo_res_md5["map"]

    raw = open(path, "rb").read()
    body = raw[1:] if raw[:1] == b"\x00" else raw

    def rv(b, k):
        v = 0
        sh = 0
        while True:
            x = b[k]
            k += 1
            v |= (x & 0x7F) << sh
            sh += 7
            if not x & 0x80:
                return v, k

    out = {}
    k = 0
    try:
        while k < len(body):
            keyb, k = rv(body, k)
            fld, wire = keyb >> 3, keyb & 7
            if wire == 0:
                _v, k = rv(body, k)
                continue
            if wire != 2:
                break
            ln, k = rv(body, k)
            end = k + ln
            if fld == 2:
                p = k
                nm = None
                md5 = None
                while p < end:
                    fk, p = rv(body, p)
                    ff, fw = fk >> 3, fk & 7
                    if fw == 0:
                        _v, p = rv(body, p)
                    elif fw == 2:
                        l2, p = rv(body, p)
                        v = bytes(body[p:p + l2])
                        p += l2
                        if ff == 3:
                            nm = v
                        elif ff == 10:
                            md5 = v
                    else:
                        break
                if nm and md5:
                    out[nm.decode("utf-8", "replace")] = md5.decode("ascii", "replace")
            k = end
    except (IndexError, ValueError):
        pass
    _octo_res_md5.update(mtime=mt, map=out)
    print("[banner] octo resource map: %d entries" % len(out), flush=True)
    return out


_EXCHANGE_BG_CACHE = {"mt": 0.0, "hash2id": {}}


def _exchange_banner_fallback(stem: str):
    """兑换所背景横幅缺失时的兜底（2026-11-02）。

    客户端 `ExchangeEventListRealCell.SetUpView` 把 master `exchange` 表的
    `background`（形如 `banner/1907/<40位hash>`）原样当 URL 去 GET。
    当前有效的 182 个 exchange 里有 88 个的 hash 图本地缺失，Octo 资源树里
    也没有（它们只存在于已关闭的官方 CDN）——界面就是一块空白横幅。

    按 hash 反查 exchange_id，再挑替代图：
      · revival_YYYY_MM / ticket_YYYY_MM → img_eve_YYYY_MM_*_key（同期活动图）
      · 其余（ptr/vtc/lgb/col/cd_ticket…）→ 通用占位图
    返回文件路径或 None。
    """
    import re as _re
    try:
        cfg = _master_config()
    except Exception:
        return None
    mt = os.path.getmtime(MASTER_CONFIG) if os.path.exists(MASTER_CONFIG) else 0.0
    if _EXCHANGE_BG_CACHE["mt"] != mt:
        m = {}
        for r in ((cfg.get("exchange") or {}).get("data") or []):
            if not isinstance(r, dict):
                continue
            bg = r.get("background") or ""
            if not bg:
                continue
            m[bg.rsplit("/", 1)[-1]] = r.get("exchange_id") or ""
        _EXCHANGE_BG_CACHE["hash2id"] = m
        _EXCHANGE_BG_CACHE["mt"] = mt
    eid = _EXCHANGE_BG_CACHE["hash2id"].get(stem)
    if not eid:
        return None
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "static", "banner")
    # ★ 2026-11-19 用户指出「兑换所应该有图标的」：官方塔兑换所的 banner
    #   图只在已关闭的官方 CDN 上（banner/1711/<hash>），本地 Octo 资源树
    #   里没有。这里用本地合成的角色 banner（vtc_banner_<char>.png）替代，
    #   角色名取自 master character 表；没有角色图的用 generic。
    if eid.startswith("vtc_"):
        _parts = eid.split("_")
        _char = _parts[1] if len(_parts) >= 3 else ""
        _vp = os.path.join(base, "vtc_banner_%s.png" % _char)
        if not os.path.isfile(_vp):
            _vp = os.path.join(base, "vtc_banner_generic.png")
        if os.path.isfile(_vp):
            print("[banner] exchange fallback %s -> %s"
                  % (stem[:10], os.path.basename(_vp)), flush=True)
            return _vp
    mm = _re.match(r"^[a-z]+_(\d{4})_(\d{2})", eid)
    if mm:
        pref = "img_eve_%s_%s" % (mm.group(1), mm.group(2))
        try:
            cands = [f for f in os.listdir(base)
                     if f.startswith(pref) and f.endswith("_key.png")]
        except OSError:
            cands = []
        if cands:
            p = os.path.join(base, sorted(cands)[0])
            if os.path.isfile(p):
                print("[banner] exchange fallback %s -> %s"
                      % (stem[:10], os.path.basename(p)), flush=True)
                return p
    ph = os.path.join(base, "exchange_placeholder.png")
    if os.path.isfile(ph):
        print("[banner] exchange fallback %s -> placeholder (%s)"
              % (stem[:10], eid), flush=True)
        return ph
    return None


def _banner_from_octo(stem: str):
    """Ressolve a banner name to a PNG by unpacking its Octo bundle."""
    md5 = _octo_resource_md5().get(stem)
    if not md5:
        return None
    src = blob_index().get(md5)
    if not src or not os.path.isfile(src):
        return None
    cache = os.path.join(HERE, "static", "banner_cache", stem + ".png")
    try:
        import UnityPy
        env = UnityPy.load(src)
        for obj in env.objects:
            if obj.type.name != "Texture2D":
                continue
            obj.read().image.save(cache)
            print("[banner] %s -> unpacked from octo %s" % (stem, md5[:8]), flush=True)
            return cache
    except Exception as exc:
        print(f"[banner] octo unpack failed {stem}: {exc!r}", flush=True)
    return None


# ============================================================================
# 照片存储（个人资料「最佳照片」/ 拍摄照片）
#
# 客户端原本把照片传到 Firebase Storage（bucket = gs://alterna-storage），
# 下载走 https://storage.googleapis.com/{bucket}/photo/{userId}/{file}。
#
# ★ 2026-11-05 用户拍板方案 A：改成自建存储。
#   客户端重打包后 URL 模板改成
#       http://ag2jp.xyz/storage/{bucket}/photo/{userId}/{file}
#   服务端把文件落在 <服务端目录>\photos\{userId}\{file}。
#   这里同时兼容 Firebase 的两条标准形态（upload / download），
#   客户端不管用哪种都能落进来：
#       PUT|POST /storage/{bucket}/photo/{userId}/{file}          ← GCS 直链
#       GET|HEAD /storage/{bucket}/photo/{userId}/{file}
#       POST     /v0/b/{bucket}/o?name=photo/{userId}/{file}      ← Firebase 上传
#       GET      /v0/b/{bucket}/o/{urlencoded-path}?alt=media     ← Firebase 下载
# ============================================================================
PHOTO_DIR = os.path.join(HERE, "photos")


# ★ 2026-11-07 用户拍板方案 B：照片「覆盖模式」。
#   客户端每次拍照都会拿 photoCreate 返回的新 id 去拼下载 URL；
#   如果 id 完全不变，它本地的下载缓存（文件名 = id）就会一直命中旧图。
#   所以 photoCreate 返回 `<base>_<毫秒时间戳>`，服务端在这里把版本后缀剥掉，
#   文件永远落同一个 `<base>.jpg` —— 列表只有 1 条、磁盘只有 1 个文件，
#   而客户端每次拿到的 id 都不同，缓存必然不命中，显示的就是新拍的那张。
_PHOTO_VER_RE = re.compile(r"_\d{13,}$")


def _photo_base_id(photo_id: str) -> str:
    """剥掉 photoCreate 追加的版本后缀（_毫秒时间戳）。"""
    return _PHOTO_VER_RE.sub("", photo_id or "")


def _photo_path(user_id: str, file_name: str) -> str:
    """把 user_id / file 收敛到 photos 目录内（防目录穿越）。

    ★ 2026-11-07：文件名里的 `_<时间戳>` 版本后缀在这里统一剥掉，
      上传/下载/存在性检查全都落到同一个 `<base>.<ext>` 文件上。
    """
    uid = re.sub(r"[^A-Za-z0-9_.\-]", "_", user_id or "")[:64] or "_default"
    fn = os.path.basename(file_name or "")
    fn = re.sub(r"[^A-Za-z0-9_.\-]", "_", fn)[:128]
    if fn:
        _stem, _ext = os.path.splitext(fn)
        fn = _photo_base_id(_stem) + _ext
        # ★ 2026-11-29：客户端上传的 object name 可能不带扩展名
        #   （实测 POST name=photo/{uid}/{base} 时落盘成无扩展名文件，
        #    而下载 URL 永远带 .jpg → 404）。照片一律是 JPEG，这里补上。
        if not _ext:
            fn += ".jpg"
    if not fn:
        fn = "photo.jpg"
    return os.path.join(PHOTO_DIR, uid, fn)


def _photo_from_object_name(object_name: str):
    """把 photo/{userId}/{file} 拆成 (user_id, file)；不符合返回 None。"""
    from urllib.parse import unquote
    name = unquote(object_name or "").lstrip("/")
    parts = name.split("/")
    if len(parts) >= 3 and parts[0] == "photo":
        return parts[1], parts[-1]
    if len(parts) >= 2:
        return parts[0], parts[-1]
    return None


def _photo_file_exists(user_id: str, photo_id: str) -> bool:
    """照片文件是否真的在 photos/{uid}/ 下。

    ★ 2026-11-06：客户端上传用的 object name 是 `photo/{uid}/{pid}.jpg`，
      落盘文件名因此带 `.jpg`；但 client 拼下载 URL / 回传的
      `user_photo_id` 都是不带扩展名的 pid。两边都要能对上，
      所以按「原名 → 加 .jpg/.png/.jpeg」依次试。
    """
    if not user_id or not photo_id:
        return False
    for cand in (photo_id, photo_id + ".jpg", photo_id + ".png",
                 photo_id + ".jpeg"):
        if os.path.exists(_photo_path(user_id, cand)):
            return True
    return False


@app.api_route("/storage/{bucket}/photo/{user_id}/{file_name}",
               methods=["GET", "HEAD", "PUT", "POST", "DELETE"])
async def photo_storage(bucket: str, user_id: str, file_name: str,
                        request: Request):
    """GCS 直链风格：/storage/{bucket}/photo/{user_id}/{file_name}"""
    from fastapi.responses import FileResponse, JSONResponse, Response
    path = _photo_path(user_id, file_name)
    method = request.method.upper()

    if method in ("GET", "HEAD"):
        if not os.path.exists(path):
            # ★ 客户端拼的下载 URL 可能不带扩展名（photo/{uid}/{pid}），
            #   而上传落盘的文件名带 .jpg —— 回退找一遍。
            for _ext in (".jpg", ".png", ".jpeg"):
                _alt = _photo_path(user_id, file_name + _ext)
                if os.path.exists(_alt):
                    path = _alt
                    break
            else:
                return Response(status_code=404)
        return FileResponse(path)

    if method in ("PUT", "POST"):
        body = await request.body()
        if not body:
            return JSONResponse({"error": "empty body"}, status_code=400)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(body)
        print("[photos] 上传 %s/%s (%d bytes, bucket=%s)"
              % (user_id, file_name, len(body), bucket), flush=True)
        return JSONResponse({"success": True, "name": file_name,
                             "bucket": bucket})

    if method == "DELETE":
        try:
            os.remove(path)
        except OSError:
            pass
        return JSONResponse({"success": True})
    return Response(status_code=405)


# ★ 2026-11-06 修正（第二轮）：Firebase Storage SDK v19.1.1 的 resumable
#   上传**不是 PUT**！反编译 UploadTask.smali / ResumableUploadByteRequest.smali
#   确认（firebase-storage@@19.1.1）：
#
#     ① POST /v0/b/{bucket}/o?uploadType=resumable&name=photo/...
#        X-Goog-Upload-Command: start
#        → 必须回 X-Goog-Upload-URL（**绝对地址**，SDK 直接 Uri.parse 存起来）
#
#     ② POST {upload_url}?uploadType=resumable&upload_id=...
#        X-Goog-Upload-Command: upload, finalize
#        X-Goog-Upload-Offset: 0
#        body 就是图片原始字节
#        → 必须回 X-Goog-Upload-Status: final + **JSON body**（UploadTask 用
#          getResultBody() 解析成 StorageMetadata，JSON 空也能过，但字段给全更稳）
#
#     ③ POST {upload_url}  X-Goog-Upload-Command: query
#        → X-Goog-Upload-Status: active + X-Goog-Upload-Size-Received
#
#   上一版把第②步也当成第①步处理（又开一个 session），图片字节全被丢弃 ——
#   服务端日志里那条「resumable 启动:  (sid=...)」（name 为空）就是被误处理的
#   字节包，客户端永远收不到 final，界面卡在「正在加载」。
# ★ 2026-11-06（第三轮）：端口 80 上有**两个独立进程**（0.0.0.0 和 [::] 各一个，
#   见 start_server.ps1），内存 dict 互不可见。start 打到一个进程、upload 打到
#   另一个进程时就找不到会话，所以会话状态全部落磁盘，两个进程共享。
_UPLOAD_SESSION_DIR = os.path.join(HERE, ".upload_sessions")
_UPLOAD_SESSION_TTL = 3600          # 秒


def _sess_paths(sid):
    return (os.path.join(_UPLOAD_SESSION_DIR, sid + ".json"),
            os.path.join(_UPLOAD_SESSION_DIR, sid + ".bin"))


def _sess_meta_write(sid, meta):
    os.makedirs(_UPLOAD_SESSION_DIR, exist_ok=True)
    p, _ = _sess_paths(sid)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(meta, f)


def _sess_meta_read(sid):
    p, _ = _sess_paths(sid)
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _sess_size(sid):
    _, b = _sess_paths(sid)
    try:
        return os.path.getsize(b)
    except OSError:
        return 0


def _sess_append(sid, chunk):
    os.makedirs(_UPLOAD_SESSION_DIR, exist_ok=True)
    _, b = _sess_paths(sid)
    with open(b, "ab") as f:
        f.write(chunk)
    return os.path.getsize(b)


def _sess_bytes(sid):
    _, b = _sess_paths(sid)
    try:
        with open(b, "rb") as f:
            return f.read()
    except OSError:
        return b""


def _sess_drop(sid):
    for p in _sess_paths(sid):
        try:
            os.remove(p)
        except OSError:
            pass


def _sess_gc():
    """清掉超过 TTL 的会话，避免磁盘无限增长。"""
    if not os.path.isdir(_UPLOAD_SESSION_DIR):
        return
    cutoff = time.time() - _UPLOAD_SESSION_TTL
    try:
        names = os.listdir(_UPLOAD_SESSION_DIR)
    except OSError:
        return
    for n in names:
        p = os.path.join(_UPLOAD_SESSION_DIR, n)
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


def _upload_session_new(name, bucket):
    _sess_gc()
    sid = uuid.uuid4().hex
    _sess_meta_write(sid, {"name": name, "bucket": bucket, "ctime": time.time()})
    return sid


def _save_photo_bytes(object_name, data):
    """把对象名 photo/{userId}/{file} 的字节落到 photos 目录。"""
    pair = _photo_from_object_name(object_name)
    if not pair:
        return None
    user_id, file_name = pair
    path = _photo_path(user_id, file_name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return user_id, file_name


@app.api_route("/v0/b/{bucket}/o", methods=["POST"])
async def firebase_storage_upload(bucket: str, request: Request):
    """Firebase Storage 上传入口：start / upload / finalize / query 四形态。"""
    from fastapi.responses import JSONResponse, Response
    from urllib.parse import parse_qs
    qs = parse_qs(request.url.query or "")

    def qp(k):
        return (qs.get(k) or [""])[0]

    name = qp("name")
    sid = qp("upload_id")
    protocol = (request.headers.get("x-goog-upload-protocol") or "").lower()
    cmd = (request.headers.get("x-goog-upload-command") or "").lower()
    offset = (request.headers.get("x-goog-upload-offset") or "").strip()
    body = await request.body()

    # ── ① 续传状态查询（UploadTask.recoverStatus → ResumableUploadQueryRequest）
    if cmd == "query":
        got = _sess_size(sid) if _sess_meta_read(sid) else 0
        print("[photos] 续传查询 sid=%s 已收=%d" % ((sid or "")[:8], got),
              flush=True)
        return Response(status_code=200, headers={
            "X-Goog-Upload-Status": "active",
            "X-Goog-Upload-Size-Received": str(got),
        })

    # ── ② 数据块 / 收尾（ResumableUploadByteRequest，方法是 POST）
    if sid and ("upload" in cmd or cmd == "finalize"):
        meta = _sess_meta_read(sid)
        if meta is None:
            print("[photos] 未知 sid=%r cmd=%r body=%d"
                  % (sid, cmd, len(body)), flush=True)
            return Response(status_code=404,
                            headers={"X-Goog-Upload-Status": "final"})
        cur = _sess_size(sid)
        if offset:
            try:
                if int(offset) != cur:
                    print("[photos] offset 不符: 客户端=%s 服务端=%d"
                          % (offset, cur), flush=True)
                    return Response(status_code=400, headers={
                        "X-Goog-Upload-Status": "active",
                        "X-Goog-Upload-Size-Received": str(cur),
                    })
            except ValueError:
                pass
        size = _sess_append(sid, body)
        final = "finalize" in cmd
        print("[photos] 数据块 sid=%s cmd=%r +%d -> %d%s"
              % (sid[:8], cmd, len(body), size,
                 " [finalize]" if final else ""), flush=True)
        if not final:
            return Response(status_code=200, headers={
                "X-Goog-Upload-Status": "active",
                "X-Goog-Upload-Size-Received": str(size),
            })
        obj_name = meta.get("name") or ""
        saved = _save_photo_bytes(obj_name, _sess_bytes(sid))
        if saved:
            print("[photos] resumable 完成: %s/%s (%d bytes)"
                  % (saved[0], saved[1], size), flush=True)
        else:
            print("[photos] resumable 完成但对象名非法: %r" % (obj_name,),
                  flush=True)
        _sess_drop(sid)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        return JSONResponse({
            "name": obj_name,
            "bucket": bucket,
            "generation": "1",
            "metageneration": "1",
            "size": str(size),
            "contentType": "image/jpeg",
            "timeCreated": now_iso,
            "updated": now_iso,
            "storageClass": "STANDARD",
        }, headers={
            "X-Goog-Upload-Status": "final",
            "X-Goog-Upload-Size-Received": str(size),
        })

    # ── ③ 启动（ResumableUploadStartRequest，cmd=start）
    if "resumable" in protocol or cmd == "start" or qp("uploadType") == "resumable":
        sid = _upload_session_new(name, bucket)
        # ★ 必须是**绝对 URL**：SDK 直接 Uri.parse 后原样当请求地址用。
        #
        # ★ 2026-11-29 关键修复：原来固定写 https://{host}。
        #   游戏主 API 走的是 http://ag2jp.xyz/（data.unity3d baseUrl），
        #   云手机/模拟器经常因为系统证书链太旧，TLS 握手直接失败 ——
        #   表现为「[photos] resumable 启动」打出来之后再也没有 upload 请求，
        #   客户端拿不到 final，界面卡住或崩回标题。
        #   这里跟随客户端**实际使用的协议**：优先 X-Forwarded-Proto
        #   （Cloudflare 会带），其次 request.url.scheme，默认 http。
        _proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
        if _proto not in ("http", "https"):
            _proto = request.url.scheme or "http"
        host = (request.headers.get("host") or "ag2jp.xyz").split(":")[0]
        loc = "%s://%s/v0/b/%s/o?uploadType=resumable&upload_id=%s" \
              % (_proto, host, bucket, sid)
        print("[photos] resumable 启动: %s (sid=%s)" % (name, sid[:8]), flush=True)
        return Response(status_code=200, headers={
            "X-Goog-Upload-URL": loc,
            "Location": loc,
            "X-Goog-Upload-Status": "active",
        })

    # ── ④ 一次性上传（老 Firebase Unity 的 multipart 形态）
    pair = _photo_from_object_name(name)
    if not pair:
        return JSONResponse({"error": "bad object name"}, status_code=400)
    if not body:
        return JSONResponse({"error": "empty body"}, status_code=400)
    if b"\r\n\r\n" in body:
        body = body.split(b"\r\n\r\n", 1)[1]
        if body.endswith(b"\r\n--"):
            body = body[:-4]
    user_id, file_name = pair
    path = _photo_path(user_id, file_name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(body)
    print("[photos] 上传(Firebase) %s/%s (%d bytes)" % (user_id, file_name, len(body)),
          flush=True)
    return JSONResponse({
        "name": name,
        "bucket": bucket,
        "contentType": "image/jpeg",
        "size": str(len(body)),
    })


@app.api_route("/v0/b/{bucket}/o", methods=["PUT"])
async def firebase_storage_upload_put(bucket: str, request: Request):
    """兼容旧调试脚本的 PUT 形态（真实 SDK 走 POST，这段只为 curl 手测保留）。

    upload_id 在查询参数里；落盘到 photos/{userId}/{file}，
    和 /storage 路由共用同一个目录。
    """
    from fastapi.responses import JSONResponse
    from urllib.parse import parse_qs
    qs = parse_qs(request.url.query or "")
    sid = (qs.get("upload_id") or [""])[0]
    body = await request.body()
    meta = _sess_meta_read(sid)
    if meta is None:
        print("[photos] PUT 未知 session=%r body=%d" % (sid, len(body)),
              flush=True)
        return JSONResponse({}, status_code=200)
    size = _sess_append(sid, body)
    obj_name = meta.get("name") or ""
    saved = _save_photo_bytes(obj_name, _sess_bytes(sid))
    if saved:
        print("[photos] PUT 完成: %s/%s (%d bytes)"
              % (saved[0], saved[1], size), flush=True)
    _sess_drop(sid)
    return JSONResponse({"name": obj_name, "bucket": bucket,
                         "size": str(size)},
                        headers={"X-Goog-Upload-Status": "final"})


@app.api_route("/v0/b/{bucket}/o/{object_path:path}", methods=["GET", "HEAD"])
async def firebase_storage_download(bucket: str, object_path: str,
                                    request: Request):
    """Firebase 下载形态：GET /v0/b/{bucket}/o/{urlencoded-path}?alt=media"""
    from fastapi.responses import FileResponse, Response
    pair = _photo_from_object_name(object_path)
    if not pair:
        return Response(status_code=404)
    user_id, file_name = pair
    path = _photo_path(user_id, file_name)
    if not os.path.exists(path):
        # ★ 同 photo_storage：对象名可能不带扩展名，回退找一遍
        for _ext in (".jpg", ".png", ".jpeg"):
            _alt = _photo_path(user_id, file_name + _ext)
            if os.path.exists(_alt):
                path = _alt
                break
        else:
            return Response(status_code=404)
    return FileResponse(path)


@app.api_route("/banner/{prefix}/{name}", methods=["GET", "HEAD"])
async def banner_image(prefix: str, name: str, request: Request = None):
    """主页 / 扭蛋的 banner 图。

    客户端的 `mypageBannerComponent.banner_list[].image_path` 形如
    `/banner/0000/img_ui_gacha_popup_1812_03_01.png` —— 它在 Unity 里被**原样
    当 URL** 去 GET（见 _extract_banners.py 的注释），原版指向官方 CDN。
    我们把对应的 Octo bundle 解包成 PNG，放在 static/banner_cache/，
    这里按资源名直接返回。

    ★ 2026-10-24: 文件不存在时再查一次 Octo 资源树 —— 这样 settings 的
      `arena/colosseum.top_banner_image_path` 可以直接写 Octo 资源名
      （`banner/0000/img_pvp_2003_01_list`），不必手工放 PNG。
      第一次命中后 PNG 会缓存在 banner_cache，后续请求走文件。
    """
    from fastapi.responses import FileResponse
    # ★ 2026-10-29：活动故事页的 `image_path` 客户端会再拼一个 `.thumb.jpg`
    #   去要缩略图 —— 实测请求是 `/banner/0000/img_eve_1905_02_key.thumb.jpg`
    #   （日志里的 404）。原来这里只剥 `.png`，于是把整串
    #   `img_eve_1905_02_key.thumb.jpg` 当资源名去找，必然落空，
    #   活动列表整页空白。这里把所有已知后缀都剥干净，只留资源名。
    stem = name
    for _suf in (".thumb.jpg", ".thumb.png", ".thumb.jpeg",
                 ".png", ".jpg", ".jpeg"):
        if stem.lower().endswith(_suf):
            stem = stem[:-len(_suf)]
            break
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "static", "banner_cache")
    path = os.path.join(base, stem + ".png")

    # ★ 2026-10-30：原版 CDN 的「40 位 hex」banner。
    #   PC 版 StreamingAssets/Documents/banners 里有 165 张历史活动横幅，
    #   文件名就是原版 URL 里的那串 hash（日志里抓到过
    #   GET /banner/0000/bf600b07... 的请求），它们既不在 banner_cache
    #   也不在 Octo 资源树里，所以单独存放在 static/banner live/。
    #   目录名带空格是用户定的；文件是真 JPEG，必须按 image/jpeg 发 ——
    #   拿 image/png 发 JPEG 字节，客户端会解出空纹理（见 1701 行的教训）。
    if not os.path.isfile(path):
        #   ★ 2026-10-30 用户把目录搬到了 static/banners/banner live/，
        #   两个位置都查，避免以后再挪一次又要改代码。
        _static = os.path.dirname(base)
        _live_dirs = (os.path.join(_static, "banners", "banner live"),
                      os.path.join(_static, "banner live"),
                      os.path.join(_static, "banners", "banner story"),
                      os.path.join(_static, "banners", "banner gashapon"),
                      # ★ 2026-11-18 用户要求：大奖赛（PvpTopDisplay）的横幅
                      #   统一放 banners\banner pvp\。
                      #   settings.arena.top_banner_image_path 指向
                      #   banner/0000/bf600b07d4dd61855d365cc9597a6639695e2bd4，
                      #   server_v4.log 实测 404 ×3 —— 大奖赛界面顶部横幅
                      #   因此是空的；同一个 PvpTopDisplay 里的
                      #   colosseum（68d3f415...）在 banner live 里能命中，
                      #   返回 200。
                      #   目录里同时放了 gp_assets 的 img_pvp_gp_*_list
                      #   （564x154 RGBA，跟 colosseum 的 568x140 同规格），
                      #   以后 settings 直接写资源名也能命中。
                      os.path.join(_static, "banners", "banner pvp"))
        for _live in _live_dirs:
            for _ext, _mt in ((".jpg", "image/jpeg"), (".png", "image/png"),
                              (".jpeg", "image/jpeg")):
                _p = os.path.join(_live, stem + _ext)
                if os.path.isfile(_p):
                    return FileResponse(_p, media_type=_mt)

    if not os.path.isfile(path):
        path = _banner_from_octo(stem) or path
    # ★ 2026-11-02：兑换所背景横幅（master exchange.background 里的 40 位
    #   hash）有 88 个本地缺失，见 _exchange_banner_fallback 的注释。
    if not os.path.isfile(path):
        path = _exchange_banner_fallback(stem) or path
    if not os.path.isfile(path):
        return JSONResponse({"error": "banner not found", "name": stem},
                            status_code=404)

    # ★ 2026-10-29：客户端要的是 `<资源名>.thumb.jpg`，它按 JPG 去解码。
    #   这里一直返回 PNG 字节 + image/png，客户端解出来是空纹理 ——
    #   日志里 200 但活动列表还是白框（实测 3 条请求全 200、界面仍空白）。
    #   所以 .jpg/.jpeg 的请求要把 PNG 转成 JPEG 再发；转好的存一份
    #   banner_cache/<stem>.jpg，下次直接读文件，不重复转码。
    # ★ 2026-10-29（第二次）：活动封面改用 JPEG 发，压竞态窗口。
    #   实测同一页进去两次，空白的 cell **每次都不一样**（1611 / 1902 / 1607
    #   轮流出现），而服务端全部 200、图全部合法 —— 这是客户端
    #   `EventStoryRealCell` 异步 LoadImage 与列表 cell 复用的竞态，不是
    #   资源问题。能做的只有把每张图的加载时间压下来。
    #   客户端请求的是**无后缀** URL（`/banner/0000/img_eve_1611_01_key?v=`），
    #   原来回 PNG 580 KB；同图 JPEG 只有 143 KB，体积 1/4、解码 1/4。
    #   ★ 只对 `img_eve_*` 生效：主页/扭蛋的 banner 不走这条，零连带风险。
    want_jpeg = name.lower().endswith((".jpg", ".jpeg"))
    # ★ 2026-10-31：img_pvp_* 也走 JPEG。
    #   实测进 PvpTopDisplay 要两张 banner：
    #     arena.top_banner_image_path     -> img_pvp_2003_01_list  PNG 161,889 B
    #     colosseum.top_banner_image_path -> img_pvp_2005_01_list  PNG 112,053 B
    #   客户端把它们当 URL 去 GET（settings 表里字段名 *_image_path），
    #   不带扩展名，所以一直拿到 PNG —— 每次进大奖赛重下 274 KB，
    #   公网 1.2-1.5 s/张，串行约 3 s，加解码就黑屏 5 s。
    #   服务端早已转好同名 .jpg（30,580 / 24,961 B，约 1/5），直接复用。
    if not want_jpeg and (stem.startswith("img_eve_")
                          or stem.startswith("img_pvp_")):
        want_jpeg = True
    if not want_jpeg:
        return FileResponse(path, media_type="image/png")
    jpg = os.path.join(base, stem + ".jpg")
    if os.path.isfile(jpg) and os.path.getmtime(jpg) >= os.path.getmtime(path):
        return FileResponse(jpg, media_type="image/jpeg")
    try:
        from PIL import Image
        # ★ 白底合成，不能直接 convert("RGB")。活动 logo 图的不透明区域
        #   只有 30%（img_eve_1707_01_logo 实测），convert("RGB") 会把
        #   那 70% 透明区压成纯黑 —— 界面上就是一个黑块。
        im = Image.open(path)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        im.save(jpg, "JPEG", quality=92)
        return FileResponse(jpg, media_type="image/jpeg")
    except Exception as exc:                                   # pragma: no cover
        print(f"[banner] jpeg transcode failed {stem}: {exc!r}", flush=True)
        return FileResponse(path, media_type="image/png")


@app.get("/__perf")
async def perf(mb: int = 4):
    """Emit a payload of a known size, for measuring the tunnel from outside.

    Deliberately NOT under /__admin so that an external node can reach it --
    that is the whole point. It serves zero bytes and reads nothing, so it
    leaks nothing, but it is capped so it cannot be used as an amplifier.
    """
    mb = max(1, min(mb, 32))
    return Response(content=b"\0" * (mb * 1024 * 1024),
                    media_type="application/octet-stream",
                    headers={"Cache-Control": "no-store"})


@app.get("/__admin/health")
async def health():
    return {
        "ok": True,
        "uptime_s": round(time.time() - BOOT, 1),
        "requests_seen": COUNTER["n"],
        "log": REQ_LOG,
    }


@app.get("/__admin/requests")
async def recent(limit: int = 20):
    if not os.path.exists(REQ_LOG):
        return {"items": []}
    with open(REQ_LOG, "r", encoding="utf-8") as f:
        lines = f.readlines()
    items = []
    for line in lines[-limit:]:
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return {"count": len(items), "items": items}


@app.get("/__admin/clear")
async def clear():
    for name in os.listdir(RAW_DIR):
        os.remove(os.path.join(RAW_DIR, name))
    if os.path.exists(REQ_LOG):
        os.remove(REQ_LOG)
    COUNTER["n"] = 0
    return PlainTextResponse("cleared")


@app.get("/__admin/state")
async def state_index():
    """What the mutable overlay currently holds, biggest first."""
    st = _state()
    items = []
    for k, v in st.items():
        n = len(v) if isinstance(v, (list, dict)) else 1
        items.append({"key": k, "kind": type(v).__name__, "size": n})
    items.sort(key=lambda x: -x["size"])
    return {
        "device": _slot()["key"],
        "file": state_path(_slot()["key"]),
        "keys": len(st),
        "handlers": sorted(STATE_HANDLERS),
        "items": items,
    }


@app.get("/__admin/state/{key}")
async def state_get(key: str):
    st = _state()
    if key not in st:
        return JSONResponse({"error": "no such key", "key": key}, status_code=404)
    return JSONResponse(st[key])


@app.post("/__admin/state/{key}")
async def state_put(key: str, request: Request):
    """Replace one overlay entry. Body is the raw JSON value to store."""
    raw = await request.body()
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        return JSONResponse({"error": f"bad json: {exc}"}, status_code=400)
    st = _state()
    st[key] = value
    ok = _save_state()
    return {"saved": ok, "key": key}


@app.post("/__admin/state_save")
async def state_flush():
    return {"saved": _save_state(), "device": _slot()["key"],
            "file": state_path(_slot()["key"])}


# --------------------------------------------- 关卡数据站：在线编辑覆盖层
#
# ★ 2026-11-21 用户要求 /page/stages 能在线改敌人参数并生效到游戏。
#   写 static/stage_edit.json，battle_quest._apply_stage_edit 在每次 questStart
#   的 waves 定型后按「波次 / 波内序号」覆盖 parameter。
#
#   覆盖层格式：
#       {"dft2_btl_010": {"1": {"0": {"health": 12000, "attack": 1800}}}}
#
#   请求体（三种）：
#       {"stage_id":"x","wave":1,"index":0,"values":{"health":...}}   改一只
#       {"stage_id":"x","wave":1,"index":0,"reset":true}              还原一只
#       {"stage_id":"x","reset":true}                                 还原整关
#
#   鉴权不在这里写：/__admin 前缀由全局中间件交给 admin_guard，
#   本机/内网直连放行，公网必须带 AG2_ADMIN_TOKEN。
_STAGE_EDIT_FILE = os.path.join(HERE, "static", "stage_edit.json")
# 写进 parameter 的字段；level / attribute / mob 走单独的分支
_STAGE_EDIT_FIELDS = ("health", "attack", "defense", "speed", "critical_rate")
# 与 battle_quest._ATTR_NAMES 一致（客户端 Attribute enum 的顺序）
_STAGE_EDIT_ATTRS = ("RED", "BLUE", "GREEN", "BLACK", "WHITE", "ULTIMA")


def _stage_edit_read() -> dict:
    try:
        # utf-8-sig：记事本 / PowerShell Set-Content 会写 BOM，
        #   用普通 utf-8 读会带出 ﻿ 让 json 报错，编辑就静默丢了。
        with open(_STAGE_EDIT_FILE, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _stage_edit_write(data: dict) -> None:
    tmp = _STAGE_EDIT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, _STAGE_EDIT_FILE)      # 原子替换，读端永远看不到半个文件


_MOB_LIST_FILES = (os.path.join(HERE, "static", "mob_list.json"),
                   os.path.join(HERE, "static", "boss_list.json"))
_MOB_KEYS_CACHE: dict = {"mtime": None, "keys": set()}


def _mob_keys() -> set:
    """可换的模型 key 集合（小怪 103 + Boss 78，如 ene01_01-red / bos01_01-black）。"""
    mtimes = []
    for p in _MOB_LIST_FILES:
        try:
            mtimes.append(os.path.getmtime(p))
        except OSError:
            mtimes.append(0)
    fp = tuple(mtimes)
    if _MOB_KEYS_CACHE.get("mtime") == fp:
        return _MOB_KEYS_CACHE.get("keys") or set()
    keys = set()
    for p in _MOB_LIST_FILES:
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                lst = json.load(f)
            keys |= {str(x.get("key")) for x in lst
                     if isinstance(x, dict) and x.get("key")}
        except Exception:
            pass
    _MOB_KEYS_CACHE["mtime"] = fp
    _MOB_KEYS_CACHE["keys"] = keys
    return keys


def _as_int(v, lo: int, hi: int):
    """转 int 并限幅；不合法返回 None。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


@app.post("/__admin/stage_edit")
async def stage_edit_save(request: Request):
    raw = await request.body()
    if len(raw) > 64 * 1024:
        return JSONResponse({"ok": False, "error": "请求体超过 64 KB"}, status_code=413)
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return JSONResponse({"ok": False, "error": "JSON 解析失败: %r" % (exc,)},
                            status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "请求体必须是对象"}, status_code=400)
    stage_id = str(body.get("stage_id") or "").strip()
    if (not stage_id or len(stage_id) > 120 or "/" in stage_id
            or "\\" in stage_id or ".." in stage_id):
        return JSONResponse({"ok": False, "error": "stage_id 非法"}, status_code=400)

    data = _stage_edit_read()
    per = data.get(stage_id)
    if not isinstance(per, dict):
        per = {}
    # 旧格式归一：敌人直接挂在关卡下面（{波: {序号: {...}}}），搬到 enemies 里。
    # waves / counts 是后面才加的关卡级字段，归一时必须原样保留 ——
    # 否则「先设波数、再改一只怪」会把波数设置清掉。
    if not isinstance(per.get("enemies"), dict):
        legacy = {k: v for k, v in per.items()
                  if str(k).isdigit() and isinstance(v, dict)}
        keep = {k: per[k] for k in ("waves", "counts") if k in per}
        per = keep
        per["enemies"] = legacy
    enemies = per.setdefault("enemies", {})
    if not isinstance(enemies, dict):
        enemies = {}
        per["enemies"] = enemies
    counts = per.get("counts")
    if not isinstance(counts, dict):
        counts = {}

    reset = bool(body.get("reset"))
    wave = _as_int(body.get("wave"), 1, 99) if body.get("wave") is not None else None
    index = _as_int(body.get("index"), 0, 99) if body.get("index") is not None else None
    action = ""

    if reset and "waves" in body:
        # 还原波数设置
        per.pop("waves", None)
        action = "reset_waves"
    elif reset and wave is not None and index is not None:
        slot = enemies.get(str(wave))
        if isinstance(slot, dict):
            slot.pop(str(index), None)
            if not slot:
                enemies.pop(str(wave), None)
        action = "reset_enemy"
    elif reset and wave is not None and "count" in body:
        counts.pop(str(wave), None)
        action = "reset_count"
    elif reset and wave is None:
        data.pop(stage_id, None)
        action = "reset_stage"
    elif "waves" in body:
        n = _as_int(body.get("waves"), 1, 20)
        if n is None:
            return JSONResponse({"ok": False, "error": "waves 必须在 1..20"}, status_code=400)
        per["waves"] = n
        action = "waves"
    elif "boss" in body:
        # 关卡类型：true=强制 BOSS 关，false=强制普通关，null=跟随 master
        v = body.get("boss")
        if v is None:
            per.pop("boss", None)
            action = "boss_clear"
        elif isinstance(v, bool):
            per["boss"] = v
            action = "boss"
        else:
            return JSONResponse({"ok": False, "error": "boss 必须是 true/false/null"},
                                status_code=400)
    elif "count" in body:
        if wave is None:
            return JSONResponse({"ok": False, "error": "改数量需要 wave>=1"}, status_code=400)
        n = _as_int(body.get("count"), 0, 20)
        if n is None:
            return JSONResponse({"ok": False, "error": "count 必须在 0..20"}, status_code=400)
        counts[str(wave)] = n
        action = "count"
    elif wave is not None and index is not None:
        vals = body.get("values")
        if not isinstance(vals, dict):
            return JSONResponse({"ok": False, "error": "values 必须是对象"}, status_code=400)
        clean = {}
        for key in _STAGE_EDIT_FIELDS:
            if key not in vals:
                continue
            hi = 100 if key == "critical_rate" else 99_999_999
            v = _as_int(vals[key], 0, hi)
            if v is None:
                return JSONResponse(
                    {"ok": False, "error": "%s 超出范围" % key}, status_code=400)
            clean[key] = v
        if "level" in vals:
            v = _as_int(vals["level"], 1, 999)
            if v is None:
                return JSONResponse({"ok": False, "error": "level 必须在 1..999"},
                                    status_code=400)
            clean["level"] = v
        if "attribute" in vals:
            a = str(vals["attribute"]).upper()
            if a not in _STAGE_EDIT_ATTRS:
                return JSONResponse({"ok": False, "error": "attribute 非法"}, status_code=400)
            clean["attribute"] = a
        if "mob" in vals:
            m = str(vals["mob"])
            if m and m not in _mob_keys():
                return JSONResponse({"ok": False, "error": "mob 不在小怪表里"}, status_code=400)
            clean["mob"] = m
        if not clean:
            return JSONResponse({"ok": False, "error": "没有可写字段"}, status_code=400)
        slot = enemies.get(str(wave))
        if not isinstance(slot, dict):
            slot = {}
            enemies[str(wave)] = slot
        slot.setdefault(str(index), {}).update(clean)
        action = "enemy"
    else:
        return JSONResponse({"ok": False, "error": "无法识别的操作"}, status_code=400)

    if counts:
        per["counts"] = counts
    elif "counts" in per:
        per.pop("counts", None)
    if not enemies:
        per.pop("enemies", None)
    if per:
        data[stage_id] = per
    else:
        data.pop(stage_id, None)

    _stage_edit_write(data)
    left = len(data.get(stage_id, {}).get("enemies") or {})
    print("[stage_edit] %s action=%s wave=%s index=%s -> %d 波有改动 from=%s"
          % (stage_id, action, wave if wave else "-", index if index is not None else "-",
             left, request.client.host if request.client else "?"), flush=True)
    return JSONResponse({"ok": True, "stage_id": stage_id, "action": action,
                         "waves": left, "edited": bool(data.get(stage_id)),
                         "edit": data.get(stage_id) or {}})


@app.get("/__admin/devices")
async def devices_index():
    """Every device that has its own save, newest file first."""
    out = []
    try:
        names = os.listdir(STATE_DIR)
    except OSError:
        names = []
    for fn in names:
        if not fn.endswith(".json"):
            continue
        p = os.path.join(STATE_DIR, fn)
        try:
            stt = os.stat(p)
        except OSError:
            continue
        key = fn[:-5]
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            nkeys = len(d) if isinstance(d, dict) else 0
        except (OSError, json.JSONDecodeError):
            nkeys = -1
        out.append({"device": key, "bytes": stt.st_size, "keys": nkeys,
                    "mtime": datetime.fromtimestamp(stt.st_mtime, CST).isoformat(timespec="seconds")})
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return {
        "dir": STATE_DIR,
        "template": STATE_TEMPLATE,
        "count": len(out),
        "devices": out,
        "loaded": sorted(_STATES),
    }


# ------------------------------------------------- access log / IP policy
#
# Behind the tunnel every request's TCP peer is 127.0.0.1, so the address shown
# here comes from Cloudflare's forwarding headers. See ip_control.client_ip.

@app.get("/__admin/ips")
async def ips_json(min_count: int = 1, limit: int = 200, ptr: int = 0):
    rows, st = ip_control.hits_sorted(min_count)
    ip_control.reset_ptr_budget(8 if ptr else 0)
    out = []
    for ip, r in rows[:limit]:
        paths = sorted((r.get("paths") or {}).items(), key=lambda kv: -kv[1])[:6]
        ua = r.get("ua", "")
        out.append({
            "ip": ip,
            "device": ip_control.label_for(ip, ua),
            "scanner": ip_control.is_scanner_ua(ua),
            "kind": ip_control.kind_label(r),
            "game": ip_control.counts(r)[0],
            "site": ip_control.counts(r)[1],
            "web": ip_control.counts(r)[2],
            "requests": r.get("n", 0),
            "denied": r.get("denied", 0),
            "first": datetime.fromtimestamp(r.get("first", 0), CST).isoformat(timespec="seconds"),
            "last": datetime.fromtimestamp(r.get("last", 0), CST).isoformat(timespec="seconds"),
            "user_agent": ua,
            "ua_changes": r.get("ua_changes", 0),
            "devices_seen": sorted({ip_control.device_label(u)
                                    for u in ([ua] + (r.get("uas") or [])) if u}),
            "top_paths": paths,
            "blocked": ip_control._match(ip, st["block"]),
            "allowed": ip_control._match(ip, st["allow"]),
            "local": ip_control.is_always_allowed(ip),
        })
    return {
        "mode": st["mode"],
        "block": st["block"],
        "allow": st["allow"],
        "distinct_ips": len(st["hits"]),
        "since": datetime.fromtimestamp(st.get("since", 0), CST).isoformat(timespec="seconds"),
        "timezone": "UTC+8 北京时间",
        "items": out,
    }


IP_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>访问监视器</title>
<style>
 body{{margin:0;padding:18px;background:#f4f6f8;color:#222;
      font:14px/1.6 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}}
 h1{{margin:0 0 4px;font-size:19px;color:#1b6fa8}}
 .sub{{color:#777;font-size:12px;margin-bottom:14px}}
 .mode{{display:inline-block;padding:3px 10px;border-radius:4px;font-weight:600;
       font-size:13px}}
 .m-off{{background:#eef2f5;color:#667}}
 .m-blacklist{{background:#fdeeee;color:#b04a4a}}
 .m-whitelist{{background:#eefaf0;color:#1a8a3a}}
 table{{border-collapse:collapse;width:100%;background:#fff;
       border:1px solid #dde3e8;border-radius:8px;overflow:hidden}}
 th,td{{padding:7px 9px;text-align:left;border-bottom:1px solid #eef2f5;
       font-size:13px;vertical-align:top}}
 th{{background:#f7f9fb;color:#556;font-weight:600;white-space:nowrap}}
 tr:last-child td{{border-bottom:none}}
 code{{font-family:ui-monospace,Consolas,monospace;font-size:12px}}
 .tag{{display:inline-block;font-size:11px;padding:1px 6px;border-radius:3px;
      background:#eef2f5;color:#667;margin-left:5px}}
 .tag.no{{background:#fdeeee;color:#b04a4a}}
 .tag.ok{{background:#eefaf0;color:#1a8a3a}}
 .tag.me{{background:#eef6fc;color:#1b6fa8}}
 .bar{{display:inline-block;height:8px;background:#1b6fa8;border-radius:2px;
      vertical-align:middle;min-width:2px}}
 .dev{{color:#1b6fa8;font-weight:600;font-size:12px;margin-top:3px}}
 .ua{{color:#999;font-size:11px;max-width:180px;word-break:break-all}}
 .kind{{display:inline-block;padding:2px 8px;border-radius:4px;font-weight:600;
       font-size:12px;white-space:nowrap}}
 .k-player{{background:#eefaf0;color:#1a8a3a}}
 .k-visitor{{background:#eef6fc;color:#1b6fa8}}
 .k-scanner{{background:#fdeeee;color:#b04a4a}}
 .k-mixed{{background:#fff6e5;color:#a06a12}}
 .k-unknown{{background:#eef2f5;color:#667}}
 .cnt{{font-family:ui-monospace,Consolas,monospace;font-size:12px}}
 .blockbtn{{background:#fff;color:#b04a4a;border:1px solid #e8b4b4;
      border-radius:4px;padding:3px 10px;font-size:12px;cursor:pointer;
      font-weight:600}}
 .blockbtn:hover{{background:#fdeeee}}
 .blockbtn:disabled{{color:#999;border-color:#ddd;cursor:default;background:#f7f7f7}}
 .blockbtn.on{{background:#fdeeee;color:#b04a4a;border-color:#b04a4a}}
 .box{{background:#fff;border:1px solid #dde3e8;border-radius:8px;
      padding:11px 13px;margin:10px 0}}
 .kv{{color:#556;font-size:13px}} .kv b{{color:#1b6fa8}}
 /* ★ 2026-10-30 用户要求：默认只显示在线设备，其余「拉开」才显示。
    用原生 <details> 而不是 JS —— 页面里有 meta refresh，JS 状态会被刷掉，
    <details> 的展开由浏览器自己管，刷新后回到收起状态正好是想要的默认。 */
 details.more{{margin-top:10px}}
 details.more>summary{{cursor:pointer;color:#1b6fa8;font-size:13px;font-weight:600;
       padding:9px 12px;background:#eef6fc;border:1px solid #cfe0ee;
       border-radius:6px;list-style:none;user-select:none}}
 details.more>summary::-webkit-details-marker{{display:none}}
 details.more>summary::before{{content:"▸ ";display:inline-block;width:14px}}
 details.more[open]>summary::before{{content:"▾ "}}
 details.more>table{{margin-top:8px}}
 footer{{margin-top:22px;color:#999;font-size:12px;text-align:center}}
</style></head><body>

<h1>访问监视器</h1>
<div class="sub">本页仅局域网可访问 · 地址取自 Cloudflare 转发头（隧道下 TCP 对端恒为 127.0.0.1）<br>
时间均为北京时间 (UTC+8)</div>

<div class="box">
模式：<span class="mode m-{mode}">{mode}</span>
<span class="kv" style="margin-left:14px">
  不同地址 <b>{distinct}</b> 个 · 黑名单 <b>{nblock}</b> 条 · 白名单 <b>{nallow}</b> 条 ·
  统计自 {since}
</span>
</div>

<table>
<tr><th>#</th><th>地址 / 设备</th><th>类型</th><th>游戏</th><th>网站</th><th>扫描</th>
    <th>最近访问</th><th>主要路径</th><th>操作</th></tr>
{rows_online}
</table>

<details class="more">
<summary>展开其余 {n_rest} 个地址（5 分钟内没有活动的）</summary>
<table>
<tr><th>#</th><th>地址 / 设备</th><th>类型</th><th>游戏</th><th>网站</th><th>扫描</th>
    <th>最近访问</th><th>主要路径</th><th>操作</th></tr>
{rows_rest}
</table>
</details>

{bulk}

<div class="box">
<div class="kv"><b>三类的区别（这决定拉黑安不安全）</b></div>
<div class="kv">
 <b>游戏</b> ─ 客户端调游戏接口（<code>/api</code> <code>/login</code> <code>/v1/*</code>）——
   <b>只有真玩家会产生</b><br>
 <b>网站</b> ─ 主页 / 公告 / APK 下载 —— 有人主动来看<br>
 <b>扫描</b> ─ <code>/.env</code>、<code>/wp-login.php</code> 这类，<b>玩家永远不碰</b><br><br>
 <b>「扫描」有数字而「游戏」为 0 的地址，拉黑一定安全</b> —— 它从没调过游戏接口。
 这种地址在下面会显示红色的「拉黑」按钮。
</div>
</div>

<script>
async function blockIp(ip, btn) {{
  btn.disabled = true;
  btn.textContent = '…';
  try {{
    const r = await fetch('/__admin/ip/block?ip=' + encodeURIComponent(ip),
                          {{method: 'POST'}});
    const j = await r.json();
    if (j.ok) {{
      btn.textContent = '已拉黑';
      btn.classList.add('on');
    }} else {{
      btn.textContent = '失败';
      btn.title = j.error || '';
    }}
  }} catch (e) {{
    btn.textContent = '出错';
    btn.title = String(e);
  }}
}}

async function unblockIp(ip, btn) {{
  btn.disabled = true;
  const r = await fetch('/__admin/ip/unblock?ip=' + encodeURIComponent(ip),
                        {{method: 'POST'}});
  const j = await r.json();
  btn.textContent = j.ok ? '已解封' : '失败';
}}

async function blockAllScanners() {{
  const out = document.getElementById('bulkout');
  out.textContent = '处理中…';
  const targets = JSON.parse(document.getElementById('scannerlist').textContent);
  let ok = 0, fail = 0;
  for (const ip of targets) {{
    try {{
      const r = await fetch('/__admin/ip/block?ip=' + encodeURIComponent(ip),
                            {{method: 'POST'}});
      const j = await r.json();
      j.ok ? ok++ : fail++;
    }} catch (e) {{ fail++; }}
  }}
  out.textContent = '完成：拉黑 ' + ok + ' 个' + (fail ? '，失败 ' + fail + ' 个' : '');
  setTimeout(() => location.reload(), 1200);
}}
</script>

<div class="box">
<div class="kv"><b>模式说明</b></div>
<div class="kv">
 · <b>off</b> ─ 不拦截，只记录<br>
 · <b>blacklist</b> ─ 黑名单里的地址被拒，其余放行<br>
 · <b>whitelist</b> ─ 只放行白名单里的地址，其余全拒<br>
 · 本机与局域网地址在<b>任何模式下都放行</b>（否则会把自己锁在外面）<br>
 · <code>/__admin</code> 不受本模块影响，规则写错也能进来改
</div>
</div>

<div class="box">
<div class="kv"><b>操作（用 curl 或浏览器控制台）</b></div>
<div class="kv" style="margin-top:6px">
 <code>GET /__admin/ips</code> ─ 这份数据的 JSON<br>
 <code>POST /__admin/ip/mode?mode=blacklist</code> ─ 切模式（off/blacklist/whitelist）<br>
 <code>POST /__admin/ip/block?ip=1.2.3.4</code> ─ 加黑名单（支持 <code>1.2.3.0/24</code>）<br>
 <code>POST /__admin/ip/unblock?ip=1.2.3.4</code> ─ 移除<br>
 <code>POST /__admin/ip/allow?ip=1.2.3.4</code> ─ 加白名单<br>
 <code>POST /__admin/ip/unallow?ip=1.2.3.4</code> ─ 移除<br>
 <code>POST /__admin/ip/forget</code> ─ 清空统计（加 <code>?ip=</code> 只清一个）
</div>
</div>

<footer>刷新本页可看到最新统计 · 数据每 25 次请求落盘一次</footer>
</body></html>
"""


# ============================================================ 配置管理站
#
# ★ 2026-11-27 用户要求「可以修改所有配置的网站」。
#   数据源 = master_config.json（219 张表，与 masterGet 同一个文件）。
#   页面 /__admin/config：左栏表清单（可搜索），右栏表格（分页/表内搜索/
#   编辑一行/删除/新增）。保存 = 原子写回 master_config.json ->
#   mtime+size 变化 -> _master_data_version() 变化 -> 客户端下次冷启动
#   自动全量拉新主数据。
#   鉴权：/__admin 前缀由 admin_guard 统一处理（本机/内网放行，公网需
#   AG2_ADMIN_TOKEN），这里不再单独校验。
import threading as _cfg_threading

_CFG_LOCK = _cfg_threading.Lock()
_CFG_CACHE: dict = {"key": None, "data": None}


def _cfg_load() -> dict:
    """master_config.json 进程内缓存（mtime+size 变则重载）。"""
    try:
        st = os.stat(MASTER_CONFIG)
    except OSError:
        return {}
    key = (int(st.st_mtime), st.st_size)
    if _CFG_CACHE.get("key") == key and _CFG_CACHE.get("data") is not None:
        return _CFG_CACHE["data"]
    with open(MASTER_CONFIG, "r", encoding="utf-8") as f:
        data = json.load(f)
    _CFG_CACHE["key"] = key
    _CFG_CACHE["data"] = data
    return data


def _cfg_write(data: dict) -> str:
    """原子写回 master_config.json，返回新的数据版本号。"""
    tmp = MASTER_CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, MASTER_CONFIG)
    try:
        st = os.stat(MASTER_CONFIG)
        _CFG_CACHE["key"] = (int(st.st_mtime), st.st_size)
        _CFG_CACHE["data"] = data
    except OSError:
        _CFG_CACHE["key"] = None
        _CFG_CACHE["data"] = None
    return _master_data_version()


def _cfg_tables() -> list:
    """表清单：名字 / 行数 / 字段（最多 24 个）。"""
    data = _cfg_load()
    out = []
    for name, v in data.items():
        if not isinstance(v, dict):
            continue
        rows = v.get("data")
        if not isinstance(rows, list):
            continue
        fields = list(rows[0].keys()) if rows and isinstance(rows[0], dict) else []
        out.append({"name": name, "rows": len(rows), "fields": fields[:24]})
    out.sort(key=lambda x: x["name"])
    return out


def _cfg_pk(rows: list) -> str:
    """主键 = 第一行的第一个字段（表结构约定）。"""
    if rows and isinstance(rows[0], dict) and rows[0]:
        return next(iter(rows[0]))
    return ""


@app.get("/__admin/config")
async def config_page():
    from fastapi.responses import HTMLResponse
    return HTMLResponse(CONFIG_HTML)


@app.get("/__admin/config/tables")
async def config_tables():
    with _CFG_LOCK:
        tables = _cfg_tables()
        ver = _master_data_version()
    return {"version": ver, "count": len(tables), "tables": tables}


_IDMAP_CACHE: dict = {"key": None, "map": None}


def _cfg_idmap() -> dict:
    """ID -> 名称 全表映射（配置页把裸 ID 显示成中文名）。

    对每张有 name/title 的表，取「第一字段(主键) -> name」。
    先收录角色/道具/卡牌等主要表，同名 ID 以先出现的为准。
    """
    try:
        st = os.stat(MASTER_CONFIG)
    except OSError:
        return {}
    key = (int(st.st_mtime), st.st_size)
    if _IDMAP_CACHE.get("key") == key and _IDMAP_CACHE.get("map") is not None:
        return _IDMAP_CACHE["map"]
    data = _cfg_load()
    prio = ["character", "item", "card", "dress", "stage", "exploration",
            "exploration_area", "skill", "area", "mission", "honor", "grade",
            "furniture", "photo_stage", "gacha", "gacha_series"]
    tables = [n for n in prio if n in data]
    tables += [n for n in sorted(data) if n not in tables]
    out: dict = {}
    for name in tables:
        v = data.get(name)
        if not isinstance(v, dict) or not isinstance(v.get("data"), list):
            continue
        rows = v["data"]
        if not rows or not isinstance(rows[0], dict):
            continue
        pk = next(iter(rows[0]))
        namef = ""
        for cand in ("name", "title"):
            if cand in rows[0]:
                namef = cand
                break
        if not namef:
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            k = r.get(pk)
            n = r.get(namef)
            # character.name 之类的多语言对象：{"ja": "...", "en": "..."}
            if isinstance(n, dict):
                n = n.get("ja") or n.get("zh") or n.get("en") or ""
            if isinstance(k, str) and isinstance(n, str) and k and n and k not in out:
                out[k] = n
    _IDMAP_CACHE["key"] = key
    _IDMAP_CACHE["map"] = out
    return out


@app.get("/__admin/config/idmap")
async def config_idmap():
    with _CFG_LOCK:
        m = _cfg_idmap()
    return {"count": len(m), "map": m}


@app.get("/__admin/config/table/{name}")
async def config_table(name: str, q: str = "", page: int = 1, size: int = 100):
    with _CFG_LOCK:
        data = _cfg_load()
    t = data.get(name)
    if not isinstance(t, dict) or not isinstance(t.get("data"), list):
        return JSONResponse({"ok": False, "error": "没有这张表"}, status_code=404)
    rows = t["data"]
    if q:
        ql = q.lower()
        rows = [r for r in rows
                if ql in json.dumps(r, ensure_ascii=False).lower()]
    total = len(rows)
    page = max(1, int(page))
    size = max(1, min(int(size), 500))
    start = (page - 1) * size
    fields = list(rows[0].keys()) if rows and isinstance(rows[0], dict) else []
    return {"ok": True, "name": name, "fields": fields, "total": total,
            "page": page, "size": size, "rows": rows[start:start + size]}


@app.post("/__admin/config/table/{name}/save")
async def config_row_save(name: str, request: Request):
    try:
        body = json.loads((await request.body()).decode("utf-8"))
    except Exception as exc:
        return JSONResponse({"ok": False, "error": "JSON 解析失败: %r" % (exc,)},
                            status_code=400)
    row = body.get("row")
    if not isinstance(row, dict):
        return JSONResponse({"ok": False, "error": "row 必须是 JSON 对象"}, status_code=400)
    old_key = body.get("old_key")
    with _CFG_LOCK:
        data = _cfg_load()
        t = data.get(name)
        if not isinstance(t, dict) or not isinstance(t.get("data"), list):
            return JSONResponse({"ok": False, "error": "没有这张表"}, status_code=404)
        rows = t["data"]
        pk = _cfg_pk(rows) or (next(iter(row)) if row else "")
        replaced = False
        if old_key is not None and pk:
            for i, r in enumerate(rows):
                if isinstance(r, dict) and str(r.get(pk)) == str(old_key):
                    rows[i] = row
                    replaced = True
                    break
        if not replaced:
            if pk:
                for r in rows:
                    if isinstance(r, dict) and str(r.get(pk)) == str(row.get(pk)):
                        return JSONResponse(
                            {"ok": False, "error": "主键已存在: %s=%s" % (pk, row.get(pk))},
                            status_code=409)
            rows.append(row)
        ver = _cfg_write(data)
        total = len(rows)
    print("[config] %s %s %s=%r -> %s 行" % (
        name, "改" if replaced else "增", pk, row.get(pk), total), flush=True)
    return {"ok": True, "replaced": replaced, "pk": pk, "total": total,
            "version": ver}


@app.post("/__admin/config/table/{name}/delete")
async def config_row_delete(name: str, request: Request):
    try:
        body = json.loads((await request.body()).decode("utf-8"))
    except Exception as exc:
        return JSONResponse({"ok": False, "error": "JSON 解析失败: %r" % (exc,)},
                            status_code=400)
    key = body.get("key")
    if key is None:
        return JSONResponse({"ok": False, "error": "缺少 key"}, status_code=400)
    with _CFG_LOCK:
        data = _cfg_load()
        t = data.get(name)
        if not isinstance(t, dict) or not isinstance(t.get("data"), list):
            return JSONResponse({"ok": False, "error": "没有这张表"}, status_code=404)
        rows = t["data"]
        pk = _cfg_pk(rows)
        lead = len(rows)
        rows[:] = [r for r in rows
                   if not (isinstance(r, dict) and pk and str(r.get(pk)) == str(key))]
        if len(rows) == lead:
            return JSONResponse({"ok": False, "error": "没找到 %s=%s" % (pk, key)},
                                status_code=404)
        ver = _cfg_write(data)
        total = len(rows)
    print("[config] %s 删 %s=%r 剩 %s 行" % (name, pk, key, total), flush=True)
    return {"ok": True, "pk": pk, "total": total, "version": ver}


CONFIG_HTML = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AG2 配置管理</title>
<style>
* { box-sizing: border-box; }
body { margin:0; font:14px/1.5 "Microsoft YaHei", system-ui, sans-serif; background:#0f172a; color:#e2e8f0; }
#app { display:flex; height:100vh; }
aside { width:270px; min-width:200px; background:#111c33; border-right:1px solid #23324f; display:flex; flex-direction:column; }
aside h1 { font-size:15px; margin:0; padding:12px 14px; background:#16233d; }
#tsearch { margin:8px; padding:6px 8px; border-radius:6px; border:1px solid #2b3c5e; background:#0d1626; color:#e2e8f0; }
#tables { flex:1; overflow:auto; }
.titem { padding:6px 12px; cursor:pointer; border-bottom:1px solid #1b2942; font-size:12px; display:flex; justify-content:space-between; gap:8px; }
.titem:hover { background:#1a2a47; }
.titem.on { background:#1d4ed8; }
.titem .n { color:#93a9c9; font-size:11px; flex:none; }
main { flex:1; display:flex; flex-direction:column; min-width:0; }
header { padding:10px 14px; background:#16233d; border-bottom:1px solid #23324f; display:flex; gap:12px; align-items:center; flex-wrap:wrap; }
header b { font-size:15px; }
.badge { font-size:11px; color:#93a9c9; }
#toolbar { display:flex; gap:8px; padding:8px 14px; background:#121e36; border-bottom:1px solid #23324f; align-items:center; flex-wrap:wrap; }
#toolbar input[type=text] { padding:5px 8px; border-radius:6px; border:1px solid #2b3c5e; background:#0d1626; color:#e2e8f0; width:280px; }
#toolbar select { padding:5px 8px; border-radius:6px; border:1px solid #2b3c5e; background:#0d1626; color:#e2e8f0; }
button { padding:5px 12px; border-radius:6px; border:1px solid #2b3c5e; background:#1e3a8a; color:#fff; cursor:pointer; font-size:12px; }
button:hover { background:#2563eb; }
button.gray { background:#1f2937; border-color:#374151; }
button.red { background:#7f1d1d; border-color:#991b1b; }
button:disabled { opacity:.5; cursor:default; }
#wrap { flex:1; overflow:auto; padding:0 0 40px; }
table { border-collapse:collapse; width:max-content; min-width:100%; }
th, td { border:1px solid #23324f; padding:4px 8px; font-size:12px; white-space:nowrap; max-width:420px; overflow:hidden; text-overflow:ellipsis; }
th { position:sticky; top:0; background:#16233d; z-index:1; }
tr:nth-child(even) { background:#111c33; }
tr:hover { background:#1a2a47; }
td.ops { position:sticky; right:0; background:#16233d; }
#pager { padding:8px 14px; display:flex; gap:8px; align-items:center; }
#status { color:#93a9c9; font-size:12px; }
#modal { position:fixed; inset:0; background:rgba(0,0,0,.55); display:flex; align-items:center; justify-content:center; }
#modal[hidden] { display:none; }
.dlg { background:#101b30; border:1px solid #2b3c5e; border-radius:10px; width:min(860px,94vw); max-height:90vh; display:flex; flex-direction:column; }
.dlg h2 { margin:0; padding:10px 14px; font-size:14px; background:#16233d; }
.dlg .fields { padding:0 14px 6px; color:#93a9c9; font-size:11px; max-height:88px; overflow:auto; line-height:1.7; }
.dlg textarea { flex:1; margin:10px; min-height:380px; background:#0b1322; color:#d7e5ff; border:1px solid #2b3c5e; border-radius:8px; padding:10px; font:12px/1.5 Consolas, monospace; }
.dlg .bar { padding:10px 14px; display:flex; gap:8px; justify-content:flex-end; }
</style></head>
<body>
<div id="app">
  <aside>
    <h1>AG2 配置管理</h1>
    <input id="tsearch" type="text" placeholder="搜索表名…">
    <div id="tables"></div>
  </aside>
  <main>
    <header>
      <b id="tname">选择左侧的表</b>
      <span class="badge" id="tmeta"></span>
      <span class="badge" id="ver"></span>
    </header>
    <div id="toolbar">
      <input id="q" type="text" placeholder="在表内搜索（含 JSON 文本）…">
      <select id="size"><option>50</option><option selected>100</option><option>200</option><option>500</option></select>
      <button onclick="reload()">搜索 / 刷新</button>
      <button class="gray" onclick="resetQ()">清空条件</button>
      <button onclick="newRow()">新增一行</button>
      <span id="status"></span>
    </div>
    <div id="wrap"></div>
    <div id="pager"></div>
  </main>
</div>
<div id="modal" hidden>
  <div class="dlg">
    <h2 id="dlgtitle">编辑</h2>
    <div class="fields" id="dlgfields"></div>
    <textarea id="dlgtext" spellcheck="false"></textarea>
    <div class="bar">
      <button class="gray" onclick="closeDlg()">取消</button>
      <button onclick="saveDlg()">保存</button>
    </div>
  </div>
</div>
<script>
var TABLES = [], CUR = null, PAGE = 1, OLDKEY = null, ROWS = [], FIELDS = [];
var TABLE_ZH = {
"ability_parameter":"能力参数","ability_setting":"能力设置","affinity":"好感度",
"affinity_battle_result_motion":"好感度战斗结算动作","affinity_exp":"好感度经验",
"affinity_mypage_motion":"好感度主页动作","affinity_rewards":"好感度奖励",
"alarm_motion":"闹钟动作","alarm_snooze_voice":"闹钟贪睡语音","alarm_voice":"闹钟语音",
"area":"区域","bgm":"背景音乐","campaign":"活动","card":"卡牌","card_evolution":"卡牌进化",
"card_exp":"卡牌经验","card_material":"卡牌素材","card_parameter":"卡牌参数",
"card_story":"卡牌故事","character":"角色","character_camera":"角色相机",
"character_dress_fitting":"角色试衣","character_story":"角色故事",
"character_wish_voice":"角色愿望语音","charge_bonus":"充值奖励",
"collaboration_character":"联动角色","content_unlock":"内容解锁","contest":"竞赛",
"contest_members":"竞赛成员","customized_tip_rate":"自定义提示概率","dress":"服装",
"dress_pack":"服装包","dress_stage_model":"服装舞台模型",
"dresses_by_switch_character":"切换角色服装","ec":"转生","ec_mission":"转生任务",
"ec_reincarnation":"转生","ec_stage":"转生关卡","ec_story":"转生故事",
"event_ability":"活动能力","exchange":"兑换","exchange_material":"兑换素材",
"exploration":"探索关卡","exploration_area":"探索区域","exploration_scheduler":"探索日程",
"fitness":"健身","fitness_calory":"健身卡路里","fitness_character":"健身角色",
"fitness_class":"健身课程","floor":"楼层","furniture":"家具","furniture_effect":"家具效果",
"furniture_shop_item":"家具商店道具","furniture_type":"家具类型","gacha":"抽卡",
"gacha_series":"抽卡系列","grade":"评价","honor":"称号","inherence":"继承",
"intimacy_exp":"亲密度经验","intimacy_rewards":"亲密度奖励","item":"道具",
"key_item":"钥匙道具","localization":"本地化文本","lose_tip":"失败提示","media":"媒体",
"memory_board":"记忆板","mission":"任务","mission_event":"任务事件","mission_pack":"任务包",
"mypage_background":"主页背景","mypage_idle_motion":"主页待机动作",
"mypage_idle_voice":"主页待机语音","mypage_login_motion":"登录动作",
"mypage_reaction_motion":"主页反应动作","mypage_sub_character_motion":"主页副角色动作",
"partner_skill":"搭档技能","partner_skill_effect":"搭档技能效果",
"partner_skill_effect_set":"搭档技能效果集","partner_skill_exp":"搭档技能经验",
"photo_ar_motion":"AR拍照动作","photo_customise":"拍照自定义","photo_directive":"拍照指示",
"photo_group_formation":"拍照队列","photo_motion":"拍照动作","photo_posing":"拍照姿势",
"photo_stage":"拍照舞台","photo_stage_group_position":"拍照舞台队列位置",
"photo_stage_sp_position":"拍照舞台特殊位置","pickup_story":"精选故事",
"premium_gift":"高级礼物","pvp_active_skill":"PVP主动技能","pvp_inherence":"PVP继承",
"pvp_passive_skill":"PVP被动技能","quest_chapter":"任务章节","quest_mission":"任务关卡",
"quest_season":"任务赛季","rank":"段位","refle":"治疗反射","refle_background":"反射背景",
"refle_bond_level":"反射羁绊等级","refle_content":"反射内容","refle_situation":"反射场景",
"refle_special_feature":"反射特殊特性","refle_therapy_level":"反射治疗等级",
"reward_set":"奖励集","room_idle_motion":"房间待机动作","room_motion_set":"房间动作集",
"selling_item":"售卖道具","selling_pack_set":"售卖礼包","settings":"设置",
"shop_item":"商店道具","skill":"技能","skill_ai":"技能AI","skill_effect":"技能效果",
"spa_idle_motion":"温泉待机动作","spa_idle_voice":"温泉待机语音","stage":"关卡",
"stage_model_master":"关卡模型","sub_model":"副模型","summer_vacation_contents":"暑假内容",
"switch_character":"切换角色","switch_characters_by_collaboration":"联动切换角色",
"tip":"提示","tower":"塔","tower_league":"塔联赛","tower_league_ranking":"塔联赛排行",
"training_motion":"训练动作","tutorial_load":"教程加载","union":"公会",
"union_league":"公会联赛","union_stage":"公会关卡","voice":"语音",
"vr_dressing":"VR换装","vr_karaoke":"VR卡拉OK","vr_rounge":"VR抽卡","vr_sleep":"VR睡眠",
"vr_water_flying":"VR水枪飞行","vr_water_item":"VR水枪道具",
"vr_water_situation":"VR水枪场景","vr_water_stage":"VR水枪关卡","weapon":"武器","wish":"愿望"
};
var FIELD_ZH = {
"exploration": {"exploration_id":"关卡ID","name":"关卡名","sub_title":"副标题",
  "resource_id":"资源ID","background":"背景图","sequence":"序号","attribute":"属性",
  "max_team":"最多队伍数","stamina":"消耗体力","is_no_support":"禁止支援者",
  "is_no_continue":"禁止续关","first_time_reward":"首次通关奖励",
  "need_group_power":"需要队伍战力","conditions":"开放条件","map_count":"地图层数",
  "key_item_quantity":"钥匙数量","discount_key_item_quantity":"折扣钥匙数量",
  "skip_conditions":"跳过条件","mode":"模式","picnic_ids":"野餐ID"},
"exploration_area": {"exploration_area_id":"区域ID","name":"区域名","sub_title":"副标题",
  "sequence":"序号","conditions":"开放条件","discount_condition":"折扣条件",
  "background":"背景图","exploration_ids":"包含关卡ID","key_item_id":"钥匙道具ID",
  "exploration_type":"探索类型","advent":"降临","picnic_ids":"野餐ID"},
"card": {"card_id":"卡牌ID","character_id":"角色ID","name":"卡牌名","rarity":"稀有度",
  "attribute":"属性","weapon_type":"武器类型","dress_type":"服装类型",
  "leader_skill":"队长技能","group_skill":"群组技能"},
"character": {"character_id":"角色ID","name":"角色名","ruby":"读音","age":"年龄",
  "birthday":"生日","height":"身高","bust":"胸围","waist":"腰围","hip":"臀围",
  "attribute":"属性","weapon_type":"武器类型","personality_id":"性格ID"}
};
var WORD_ZH = {
"id":"ID","name":"名称","names":"名称","title":"标题","description":"说明","desc":"说明",
"text":"文本","message":"消息","msg":"消息","label":"标签","caption":"标题",
"level":"等级","lv":"等级","exp":"经验","rarity":"稀有度","type":"类型","category":"分类",
"attribute":"属性","attr":"属性","weapon":"武器","skill":"技能","effect":"效果",
"rate":"概率","probability":"概率","count":"数量","cnt":"数量","quantity":"数量","num":"数量",
"max":"最大","min":"最小","value":"数值","val":"数值","point":"点数","score":"分数",
"time":"时间","start":"开始","end":"结束","create":"创建","update":"更新","complete":"完成",
"latest":"最近","first":"首次","last":"最后","sequence":"序号","index":"索引","idx":"索引",
"reward":"奖励","rewards":"奖励","item":"道具","items":"道具","card":"卡牌","cards":"卡牌",
"character":"角色","dress":"服装","dresses":"服装","stage":"关卡","stages":"关卡",
"area":"区域","floor":"楼层","room":"房间","music":"音乐","voice":"语音","motion":"动作",
"action":"动作","actions":"动作","background":"背景","bgm":"背景音乐","se":"音效",
"resource":"资源","asset":"资源","bundle":"资源包","price":"价格","cost":"消耗",
"stamina":"体力","ap":"行动力","hp":"生命","atk":"攻击","attack":"攻击","def":"防御",
"defense":"防御","speed":"速度","critical":"暴击","heal":"治疗","damage":"伤害",
"target":"目标","range":"范围","all":"全部","single":"单体","team":"队伍","deck":"编队",
"group":"组","member":"成员","members":"成员","leader":"队长","formation":"阵型",
"position":"位置","pos":"位置","sort":"排序","order":"顺序","parent":"父级","child":"子级",
"children":"子级","set":"集合","collection":"收藏","series":"系列","pack":"礼包",
"package":"礼包","shop":"商店","gacha":"抽卡","ticket":"券","exchange":"兑换",
"material":"素材","materials":"素材","evolution":"进化","phase":"阶段","story":"故事",
"mission":"任务","quest":"任务","chapter":"章节","season":"赛季","event":"活动",
"campaign":"活动","bonus":"奖励","total":"总计","current":"当前","history":"历史",
"status":"状态","flag":"标记","flags":"标记","is":"是否","enable":"启用","enabled":"已启用",
"disable":"禁用","disabled":"已禁用","open":"开启","unlock":"解锁","clear":"通关",
"cleared":"已通关","challenge":"挑战","play":"游玩","login":"登录","favorite":"收藏",
"favorites":"收藏","friend":"好友","friends":"好友","profile":"资料","photo":"照片",
"photos":"照片","comment":"评论","rank":"段位","rating":"评分","vs":"对战",
"paid":"付费","free":"免费","earned":"获得","purchase":"购买","charge":"充值",
"product":"商品","products":"商品","armor":"护甲","accessory":"饰品","body":"身体",
"hair":"头发","face":"脸","head":"头","dressing":"换装","fitting":"试穿",
"customize":"自定义","customized":"自定义","camera":"相机","pose":"姿势","posing":"姿势",
"animation":"动画","sound":"声音","audio":"音频","video":"视频","image":"图片",
"img":"图片","icon":"图标","thumbnail":"缩略图","path":"路径","url":"地址","file":"文件",
"version":"版本","revision":"修订","hash":"哈希","md5":"MD5","size":"大小","width":"宽度",
"height":"高度","x":"X","y":"Y","z":"Z","rotation":"旋转","scale":"缩放","color":"颜色",
"alpha":"透明度","layer":"层","tag":"标签","tags":"标签","key":"键","keys":"键",
"data":"数据","list":"列表","array":"数组","map":"地图","mapping":"映射","table":"表",
"row":"行","column":"列","field":"字段","default":"默认","custom":"自定义",
"special":"特殊","normal":"普通","hard":"困难","easy":"简单","expert":"专家",
"beginner":"新手","master":"大师","ultimate":"终极","limit":"限制","limits":"限制",
"upper":"上限","lower":"下限","front":"前卫","back":"后卫","left":"左","right":"右",
"top":"上","bottom":"下","center":"中心","sub":"副","main":"主","second":"第二",
"third":"第三","next":"下一个","prev":"上一个","old":"旧","new":"新","add":"添加",
"remove":"移除","delete":"删除","edit":"编辑","use":"使用","used":"已使用",
"using":"使用中","owner":"拥有者","user":"用户","users":"用户","account":"账号",
"device":"设备","access":"访问","token":"令牌","auth":"认证","pass":"通过",
"password":"密码","secret":"密钥","public":"公开","private":"私有","local":"本地",
"remote":"远程","online":"在线","offline":"离线","sync":"同步","backup":"备份",
"restore":"恢复","migrate":"迁移","migration":"迁移","transfer":"转移","bind":"绑定",
"unbind":"解绑","pair":"配对","link":"关联","unlink":"取消关联","block":"屏蔽",
"unblock":"取消屏蔽","allow":"允许","deny":"拒绝","ban":"封禁","notify":"通知",
"notification":"通知","notifications":"通知","error":"错误","success":"成功",
"fail":"失败","failed":"失败","retry":"重试","pending":"待处理","done":"完成",
"active":"活跃","inactive":"不活跃","visible":"可见","hidden":"隐藏","show":"显示",
"hide":"隐藏","display":"显示","view":"视图","page":"页面","tab":"标签页","menu":"菜单",
"button":"按钮","btn":"按钮","window":"窗口","popup":"弹窗","dialog":"对话框",
"panel":"面板","bar":"栏","grid":"网格","cell":"格子","slot":"槽位","slots":"槽位",
"box":"框","frame":"帧","clip":"片段","track":"轨道","mixer":"混合器","module":"模块",
"component":"组件","object":"对象","entity":"实体","record":"记录","entry":"条目",
"element":"元素","node":"节点","root":"根","sibling":"兄弟","source":"来源",
"destination":"目的地","from":"从","to":"到","begin":"开始","duration":"持续时间",
"delay":"延迟","interval":"间隔","period":"周期","term":"期间","schedule":"日程",
"scheduler":"日程","calendar":"日历","date":"日期","day":"日","days":"天数",
"week":"周","month":"月","year":"年","hour":"时","minute":"分","second":"秒",
"timestamp":"时间戳","timezone":"时区","offset":"偏移","zone":"区域",
"content":"内容","contents":"内容","media":"媒体","alarm":"闹钟","snooze":"贪睡",
"situation":"场景","inherence":"继承","ability":"能力","abilities":"能力",
"parameter":"参数","parameters":"参数","affinity":"好感度","intimacy":"亲密度",
"memory":"记忆","board":"板","grade":"评价","honor":"称号","tower":"塔",
"league":"联赛","union":"公会","difficulty":"难度","tip":"提示","tutorial":"教程",
"load":"加载","fitness":"健身","calory":"卡路里","class":"课程","furniture":"家具",
"selling":"售卖","premium":"高级","gift":"礼物","pickup":"精选","directive":"指示",
"sp":"特殊","ar":"AR","vr":"VR","karaoke":"卡拉OK","rounge":"抽卡","sleep":"睡眠",
"water":"水枪","flying":"飞行","therapy":"治疗","bond":"羁绊","feature":"特性",
"reincarnation":"转生","ec":"转生","switch":"切换","collaboration":"联动",
"wish":"愿望","summer":"暑假","vacation":"假期","contest":"竞赛","refle":"反射",
"partner":"搭档","training":"训练","spa":"温泉","mypage":"主页","idle":"待机",
"reaction":"反应"
};
function zhTable(n) { return TABLE_ZH[n] || n; }
function zhField(table, f) {
  var m = FIELD_ZH[table];
  if (m && m[f]) { return m[f]; }
  var parts = String(f).split('_'), out = [];
  for (var i = 0; i < parts.length; i++) {
    var p = parts[i];
    var t = WORD_ZH[p.toLowerCase()];
    if (t === undefined && p.length > 1 && p.charAt(p.length - 1) === 's') {
      t = WORD_ZH[p.slice(0, -1).toLowerCase()];
    }
    out.push(t === undefined ? p : t);
  }
  return out.join('');
}
function $(id) { return document.getElementById(id); }
async function api(url, opt) {
  var r = await fetch(url, opt);
  var j = {};
  try { j = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
  return j;
}
async function loadTables() {
  try {
    var j = await api('/__admin/config/tables');
    TABLES = j.tables || [];
    $('ver').textContent = 'master 数据版本 ' + (j.version || '-');
    renderTables('');
    loadIdMap();
  } catch (e) {
    $('status').textContent = '加载表清单失败: ' + e.message;
  }
}
function renderTables(f) {
  var q = (f || '').toLowerCase();
  var box = $('tables');
  box.innerHTML = '';
  var frag = document.createDocumentFragment();
  for (var i = 0; i < TABLES.length; i++) {
    var t = TABLES[i];
    if (q && t.name.toLowerCase().indexOf(q) < 0 &&
        zhTable(t.name).indexOf(q) < 0) continue;
    var d = document.createElement('div');
    d.className = 'titem' + (CUR === t.name ? ' on' : '');
    var s1 = document.createElement('span');
    s1.textContent = zhTable(t.name);
    s1.title = t.name;
    var s2 = document.createElement('span');
    s2.className = 'n';
    s2.textContent = t.rows;
    d.appendChild(s1); d.appendChild(s2);
    d.onclick = (function (n) { return function () { selectTable(n); }; })(t.name);
    frag.appendChild(d);
  }
  box.appendChild(frag);
}
function selectTable(name) {
  CUR = name; PAGE = 1; OLDKEY = null;
  $('tsearch').value = $('tsearch').value;
  renderTables($('tsearch').value);
  reload();
}
async function reload() {
  if (!CUR) { return; }
  $('status').textContent = '加载中…';
  try {
    var q = encodeURIComponent($('q').value || '');
    var size = $('size').value;
    var j = await api('/__admin/config/table/' + encodeURIComponent(CUR) +
                      '?q=' + q + '&page=' + PAGE + '&size=' + size);
    $('tname').textContent = zhTable(j.name) + '（' + j.name + '）';
    FIELDS = j.fields || [];
    ROWS = j.rows || [];
    $('tmeta').textContent = '共 ' + j.total + ' 行 · 主键 ' +
                             zhField(j.name, FIELDS[0]) + '（' + (FIELDS[0] || '-') + '）' +
                             ' · 第 ' + j.page + ' 页';
    renderTable(j);
    renderPager(j);
    $('status').textContent = '';
  } catch (e) {
    $('status').textContent = '加载失败: ' + e.message;
  }
}
function esc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
                  .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
var IDMAP = {};
async function loadIdMap() {
  try {
    var j = await api('/__admin/config/idmap');
    IDMAP = j.map || {};
    if (CUR) { reload(); }
  } catch (e) {}
}
function cell(v) {
  if (v === null || v === undefined) { return ''; }
  if (typeof v === 'object') { return JSON.stringify(v); }
  var s = String(v);
  return IDMAP[s] !== undefined ? IDMAP[s] : s;
}
function cellTitle(v) {
  if (v === null || v === undefined) { return ''; }
  if (typeof v === 'object') { return JSON.stringify(v); }
  var s = String(v);
  return IDMAP[s] !== undefined ? (IDMAP[s] + '（' + s + '）') : s;
}
function renderTable(j) {
  var h = '<table><thead><tr><th>#</th>';
  for (var f = 0; f < FIELDS.length; f++) {
    h += '<th title="' + esc(FIELDS[f]) + '">' + esc(zhField(CUR, FIELDS[f])) + '</th>';
  }
  h += '<th>操作</th></tr></thead><tbody>';
  for (var i = 0; i < ROWS.length; i++) {
    var row = ROWS[i];
    h += '<tr><td>' + ((j.page - 1) * j.size + i + 1) + '</td>';
    for (var k = 0; k < FIELDS.length; k++) {
      h += '<td title="' + esc(cellTitle(row[FIELDS[k]])) + '">' +
           esc(cell(row[FIELDS[k]])) + '</td>';
    }
    h += '<td class="ops"><button onclick="editRow(' + i + ')">编辑</button> ' +
         '<button class="red" onclick="delRow(' + i + ')">删除</button></td></tr>';
  }
  h += '</tbody></table>';
  $('wrap').innerHTML = h;
}
function renderPager(j) {
  var pages = Math.max(1, Math.ceil(j.total / j.size));
  $('pager').innerHTML =
    '<button class="gray" ' + (j.page <= 1 ? 'disabled' : '') + ' onclick="goPage(' + (j.page - 1) + ')">上一页</button>' +
    '<span class="badge">' + j.page + ' / ' + pages + '</span>' +
    '<button class="gray" ' + (j.page >= pages ? 'disabled' : '') + ' onclick="goPage(' + (j.page + 1) + ')">下一页</button>';
}
function goPage(p) { PAGE = p; reload(); }
function resetQ() { $('q').value = ''; PAGE = 1; reload(); }
function fieldHelp() {
  var arr = [];
  for (var i = 0; i < FIELDS.length; i++) {
    arr.push(zhField(CUR, FIELDS[i]) + '（' + FIELDS[i] + '）');
  }
  return arr.join(' · ');
}
function newRow() {
  if (!CUR) { return; }
  var t = {};
  for (var i = 0; i < FIELDS.length; i++) { t[FIELDS[i]] = ''; }
  OLDKEY = null;
  $('dlgtitle').textContent = '新增一行 — ' + zhTable(CUR) + '（' + CUR + '）';
  $('dlgfields').textContent = fieldHelp();
  $('dlgtext').value = JSON.stringify(t, null, 2);
  $('modal').hidden = false;
}
function editRow(i) {
  var row = ROWS[i];
  OLDKEY = FIELDS[0] ? row[FIELDS[0]] : null;
  $('dlgtitle').textContent = '编辑 ' + zhTable(CUR) + '（' + CUR + '） — 主键 ' +
                              (FIELDS[0] || '-') + '=' + OLDKEY;
  $('dlgfields').textContent = fieldHelp();
  $('dlgtext').value = JSON.stringify(row, null, 2);
  $('modal').hidden = false;
}
function closeDlg() { $('modal').hidden = true; }
async function saveDlg() {
  var row;
  try { row = JSON.parse($('dlgtext').value); }
  catch (e) { alert('JSON 语法错误: ' + e.message); return; }
  if (typeof row !== 'object' || row === null || Array.isArray(row)) {
    alert('必须是一个 JSON 对象'); return;
  }
  try {
    var j = await api('/__admin/config/table/' + encodeURIComponent(CUR) + '/save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ row: row, old_key: OLDKEY })
    });
    closeDlg();
    $('status').textContent = '已保存 · 版本 ' + j.version + ' · 客户端下次冷启动生效';
    reload();
  } catch (e) {
    alert('保存失败: ' + e.message);
  }
}
async function delRow(i) {
  var row = ROWS[i];
  var key = FIELDS[0] ? row[FIELDS[0]] : '';
  if (!confirm('删除 ' + CUR + ' 中 ' + FIELDS[0] + '=' + key + ' ？')) { return; }
  try {
    var j = await api('/__admin/config/table/' + encodeURIComponent(CUR) + '/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: key })
    });
    $('status').textContent = '已删除 · 剩 ' + j.total + ' 行 · 版本 ' + j.version;
    reload();
  } catch (e) {
    alert('删除失败: ' + e.message);
  }
}
$('tsearch').addEventListener('input', function () { renderTables(this.value); });
loadTables();
</script>
</body></html>
"""


@app.get("/__admin/ips/page")
async def ips_page(ptr: int = 0):
    rows, st = ip_control.hits_sorted(1)
    # Reverse DNS is off by default -- it is a blocking network call per address
    # and adds tens of seconds to this page. ?ptr=1 turns it on for a handful of
    # the most active addresses when you actually want hostnames.
    ip_control.reset_ptr_budget(8 if ptr else 0)
    peak = max((r.get("n", 0) for _ip, r in rows), default=1) or 1
    # ★ 2026-10-30 用户要求「正常只显示在线的设备，拉开才能显示全部」。
    #   在线的判据与 /__admin/monitor 保持一致：5 分钟内有请求。
    ONLINE = 300
    now = time.time()
    body_on = []
    body_rest = []
    for i, (ip, r) in enumerate(rows[:200], 1):
        n = r.get("n", 0)
        width = int(120 * n / peak)
        paths = sorted((r.get("paths") or {}).items(), key=lambda kv: -kv[1])[:3]
        path_txt = " ".join(f"{p}×{c}" for p, c in paths) or "-"
        last = datetime.fromtimestamp(r.get("last", 0), CST).strftime("%m-%d %H:%M")
        ua = r.get("ua") or ""
        tags = ""
        local = ip_control.is_always_allowed(ip)
        blocked = ip_control._match(ip, st["block"])
        if local:
            tags += '<span class="tag me">本机/局域网</span>'
        if blocked:
            tags += '<span class="tag no">黑名单</span>'
        elif ip_control._match(ip, st["allow"]):
            tags += '<span class="tag ok">白名单</span>'
        if r.get("denied"):
            tags += f'<span class="tag no">已拒 {r["denied"]}</span>'
        device = ip_control.label_for(ip, ua)

        kind = ip_control.kind_label(r)
        kcls = {"玩家": "k-player", "访客": "k-visitor", "扫描器": "k-scanner",
                "扫描为主": "k-scanner", "玩家+扫描": "k-mixed"}.get(kind, "k-unknown")
        g, s, w = ip_control.counts(r)

        # Offer the button only where it is provably harmless: never a game
        # call, and not the operator's own machine.
        safe = ip_control.blockable(r, ip, st["block"], local)
        if safe:
            action = (f'<button class="blockbtn" onclick="blockIp(\'{ip}\', this)">'
                      f'拉黑</button>')
        elif blocked:
            action = (f'<button class="blockbtn on" onclick="unblockIp(\'{ip}\', this)">'
                      f'解封</button>')
        else:
            action = '<span style="color:#bbb;font-size:12px">—</span>'

        row_html = (
            f"<tr><td>{i}</td>"
            f"<td><code>{ip}</code>{tags}<div class='dev'>{device}</div></td>"
            f"<td><span class='kind {kcls}'>{kind}</span></td>"
            f"<td class='cnt'>{g or '-'}</td>"
            f"<td class='cnt'>{s or '-'}</td>"
            f"<td class='cnt'>{w or '-'}</td>"
            f"<td>{last}</td><td><code>{path_txt[:60]}</code></td>"
            f"<td>{action}</td></tr>"
        )
        age = max(0.0, now - r.get("last", 0))
        (body_on if age < ONLINE else body_rest).append(row_html)

    # Candidates for the bulk button. Always rendered, even at zero, so the
    # control is where it is expected instead of appearing and vanishing.
    scanner_ips = [ip for ip, r in rows
                   if ip_control.blockable(r, ip, st["block"],
                                           ip_control.is_always_allowed(ip))]
    n_scanners = len(scanner_ips)
    if n_scanners:
        head = (f'<b>批量处理：{n_scanners} 个地址从没调过游戏接口</b>')
        note = '这些地址只碰过扫描路径，封掉不影响任何玩家。'
        btn = (f'<button class="blockbtn on" style="padding:6px 16px;font-size:13px" '
               f'onclick="blockAllScanners()">一键拉黑这 {n_scanners} 个</button>')
    else:
        head = '<b>批量处理</b>'
        note = ('目前没有可一键拉黑的地址 —— 这一栏只会列出<b>从没调过游戏接口</b>的地址。'
                '等有扫描器上门，它会自动出现在这里。')
        btn = ('<button class="blockbtn" style="padding:6px 16px;font-size:13px" '
               'disabled>暂无可拉黑的地址</button>')
    bulk = (
        '<div class="box">'
        f'<div class="kv">{head}</div>'
        f'<div class="kv">{note}</div>'
        f'<div style="margin-top:9px">{btn}'
        '<span id="bulkout" style="margin-left:12px;color:#1a8a3a;font-size:13px"></span>'
        '</div>'
        '<script id="scannerlist" type="application/json">'
        + json.dumps(scanner_ips) +
        '</script></div>'
    )
    html = IP_PAGE.format(
        mode=st["mode"], distinct=len(st["hits"]),
        nblock=len(st["block"]), nallow=len(st["allow"]),
        since=datetime.fromtimestamp(st.get("since", 0), CST).strftime("%Y-%m-%d %H:%M"),
        bulk=bulk,
        rows_online=("\n".join(body_on) or
                     "<tr><td colspan='9' style='color:#999'>现在没有在线设备</td></tr>"),
        n_rest=len(body_rest),
        rows_rest=("\n".join(body_rest) or
                   "<tr><td colspan='9' style='color:#999'>没有其它记录</td></tr>"),
    )
    return Response(content=html, media_type="text/html; charset=utf-8")


# 设备连接监视器。
#
# 和 /__admin/ips/page 的分工：那一页是**安全视角** —— 按请求数排序、标扫描器、
# 带批量拉黑按钮，回答"谁在扫我"。这一页是**运营视角** —— 按连接状态排序、
# 显示设备名与型号，回答"谁连着、从哪来、什么设备"。两边读同一份 hits，
# 只是排序和列不同，所以不需要新数据源。
MONITOR_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>设备连接监视器</title>
<style>
 .geo{{font-size:12.5px;color:#3b5}}
 .geo-n{{color:#c0c6cc}}
 body{{margin:0;padding:16px 18px 34px;background:#f4f6f8;color:#222;
      font:14px/1.6 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}}
 h1{{margin:0 0 2px;font-size:19px;color:#1b6fa8}}
 .sub{{color:#777;font-size:12px;margin-bottom:10px}}
 .sum{{display:flex;gap:9px;flex-wrap:wrap;margin:12px 0 14px}}
 .pill{{background:#fff;border:1px solid #dde3e8;border-radius:999px;
        padding:5px 14px;font-size:13px}}
 .pill b{{font-size:15px;margin-left:3px}}
 .nav{{margin-left:auto;display:flex;gap:8px}}
 .nav a{{color:#1b6fa8;text-decoration:none;font-size:12.5px;
         border:1px solid #cfd8e0;border-radius:6px;padding:4px 10px;background:#fff}}
 table{{width:100%;border-collapse:collapse;background:#fff;
        border:1px solid #dde3e8;border-radius:8px;overflow:hidden}}
 th{{background:#eef2f6;text-align:left;padding:8px 10px;font-size:12px;
     color:#456;white-space:nowrap}}
 td{{padding:8px 10px;border-top:1px solid #eef2f6;vertical-align:top}}
 tr.on   td:first-child{{border-left:4px solid #1aa64a}}
 tr.idle td:first-child{{border-left:4px solid #e0a800}}
 tr.off  td:first-child{{border-left:4px solid #ccd2d8}}
 tr:hover td{{background:#fafcfd}}
 .dot{{display:inline-block;width:8px;height:8px;border-radius:50%;
       margin-right:6px;vertical-align:middle}}
 tr.on   .dot{{background:#1aa64a}}
 tr.idle .dot{{background:#e0a800}}
 tr.off  .dot{{background:#ccd2d8}}
 .ip{{font-family:Consolas,"Courier New",monospace;font-size:12.5px}}
 .v6{{color:#8a6d3b}} .v4{{color:#31708f}}
 .name{{font-weight:600}}
 .model{{color:#555;font-size:12.5px}}
 .none{{color:#c0c6cc}}
 .ago{{color:#777;font-size:12.5px;white-space:nowrap}}
 /* ★ 2026-10-30 用户要求：默认只显示在线设备，其余「拉开」才显示。
    用原生 <details>；页面带 meta refresh，JS 管的展开状态会被刷掉，
    <details> 刷新后回到收起，正好是想要的默认。 */
 details.more{{margin-top:10px}}
 details.more>summary{{cursor:pointer;color:#1b6fa8;font-size:13px;font-weight:600;
       padding:9px 12px;background:#eef6fc;border:1px solid #cfe0ee;
       border-radius:6px;list-style:none;user-select:none}}
 details.more>summary::-webkit-details-marker{{display:none}}
 details.more>summary::before{{content:"▸ ";display:inline-block;width:14px}}
 details.more[open]>summary::before{{content:"▾ "}}
 details.more>table{{margin-top:8px}}
 footer{{margin-top:18px;color:#999;font-size:12px}}
</style></head><body>
<h1>设备连接监视器</h1>
<div class="sub">{sub}</div>

<div class="sum">{sum}</div>

<table>
<thead><tr>
  <th>连接状态</th><th>IP 地址</th><th>实际地址</th><th>设备名</th>
  <th>设备型号</th><th>最后活动</th><th>请求</th>
</tr></thead>
<tbody>
{rows_online}
</tbody></table>

<details class="more">
<summary>展开其余 {n_rest} 条（空闲 / 离线）</summary>
<table>
<thead><tr>
  <th>连接状态</th><th>IP 地址</th><th>实际地址</th><th>设备名</th>
  <th>设备型号</th><th>最后活动</th><th>请求</th>
</tr></thead>
<tbody>
{rows_rest}
</tbody></table>
</details>

<footer>{foot}</footer>
</body></html>"""


def _ago(sec: float) -> str:
    if sec < 60:
        return "%d 秒前" % int(sec)
    if sec < 3600:
        return "%d 分钟前" % int(sec / 60)
    if sec < 86400:
        return "%d 小时前" % int(sec / 3600)
    return "%d 天前" % int(sec / 86400)


def _geo_text(ip: str) -> str:
    """IP -> 「省 市 · 国家」。库不在或没有该地址的记录时返回空串。

    import 放在函数里、异常全吞：geoip 是监视器的一列装饰，没有它页面其它
    六列照常工作。库文件要单独下载（tools/fetch_geoip.py），不是人人都有。
    """
    try:
        import geoip_lookup
        return geoip_lookup.lookup(ip).get("text", "")
    except Exception:
        return ""


@app.get("/__admin/monitor")
async def monitor_page(ptr: int = 0, scanners: int = 0, refresh: int = 10):
    """设备连接监视器：连接状态 / 实际地址 / 设备名 / 设备型号。

    「连接状态」按最后一次请求距今的时间分档，判据写在下面 ONLINE/IDLE 两个
    常量上。这不是真正的 TCP 连接状态 —— 游戏是短连接，一次冷启动几百个请求
    打完就安静了，"在线"在这里的含义是"刚才还在说话"。
    """
    ONLINE, IDLE = 300, 3600
    ip_control.reset_ptr_budget(20 if ptr else 0)
    st = ip_control.snapshot()
    now = time.time()

    rows = []
    for ip, r in st["hits"].items():
        rec_last = r.get("last", 0)
        age = max(0.0, now - rec_last)
        if age < ONLINE:
            order, cls, txt = 0, "on", "在线"
        elif age < IDLE:
            order, cls, txt = 1, "idle", "空闲"
        else:
            order, cls, txt = 2, "off", "离线"

        ua = r.get("ua") or ""
        scanner = ip_control.is_scanner_ua(ua)
        if scanner and not scanners:
            continue

        models = ip_control.device_models(r)
        rows.append({
            "order": order, "cls": cls, "txt": txt, "age": age, "ip": ip,
            "v6": ":" in ip,
            "name": ip_control.label_for(ip, ua),
            "models": models,
            "geo": _geo_text(ip),
            "n": r.get("n", 0),
            "local": ip_control.is_always_allowed(ip),
            "scanner": scanner,
        })

    rows.sort(key=lambda x: (x["order"], x["age"]))

    # ★ 2026-10-30：只有「在线」(age < ONLINE) 进主表，空闲/离线收进 <details>。
    body_on = []
    body_rest = []
    for x in rows:
        m = (", ".join('<span class="model">%s</span>' % mm
                       for mm in x["models"])
             if x["models"] else '<span class="none">未知</span>')
        extra = []
        if x["local"]:
            extra.append("本机/局域网")
        if x["scanner"]:
            extra.append("扫描器")
        tag = (" <span class='none'>（%s）</span>" % "、".join(extra)) if extra else ""
        geo = ('<span class="geo">%s</span>' % x["geo"] if x["geo"]
               else '<span class="geo-n">未知</span>')
        row_html = (
            '<tr class="%s">'
            '<td><span class="dot"></span>%s</td>'
            '<td><span class="ip %s">%s</span></td>'
            '<td>%s</td>'
            '<td><span class="name">%s</span>%s</td>'
            '<td>%s</td>'
            '<td><span class="ago">%s</span></td>'
            '<td>%s</td>'
            '</tr>'
            % (x["cls"], x["txt"], "v6" if x["v6"] else "v4", x["ip"],
               geo, x["name"], tag, m, _ago(x["age"]),
               "{:,}".format(x["n"])))
        (body_on if x["cls"] == "on" else body_rest).append(row_html)

    n_on = sum(1 for x in rows if x["cls"] == "on")
    n_idle = sum(1 for x in rows if x["cls"] == "idle")
    n_off = sum(1 for x in rows if x["cls"] == "off")

    pills = (
        '<span class="pill">在线<b>%d</b></span>'
        '<span class="pill">空闲<b>%d</b></span>'
        '<span class="pill">离线<b>%d</b></span>'
        '<span class="pill">合计<b>%d</b></span>'
        % (n_on, n_idle, n_off, len(rows))
    )
    nav = ('<span class="nav">'
           + ('<a href="?refresh=0">停止自动刷新</a>' if refresh
              else '<a href="?refresh=10">开启自动刷新</a>')
           + ('<a href="?scanners=1%s">显示扫描器</a>' % ("" if not refresh else "&refresh=%d" % refresh)
              if not scanners else
              '<a href="?%s">隐藏扫描器</a>' % ("" if not refresh else "refresh=%d" % refresh))
           + '<a href="/__admin/ips/page">访问监视器</a>'
           + '</span>')

    sub = ("每 %d 秒自动刷新 · " % refresh if refresh else "") + \
          "在线 = %d 分钟内有请求，空闲 = %d 小时内" % (ONLINE // 60, IDLE // 3600)

    html = MONITOR_PAGE.format(
        sub=sub,
        sum=pills + nav,
        rows_online=("\n".join(body_on) or
                     '<tr><td colspan="7" style="color:#999">现在没有在线设备</td></tr>'),
        n_rest=len(body_rest),
        rows_rest=("\n".join(body_rest) or
                   '<tr><td colspan="7" style="color:#999">没有其它记录</td></tr>'),
        foot=("数据来自 ip_control 的请求记录，随服务端重启保留 · "
              "「未知」= 该地址发来的 UA 里没有可识别的型号字段 · "
              "实际地址来自 DB-IP Lite 城市库（离线查询），"
              "库没装或地址不在库里时显示未知"),
    )
    if refresh:
        html = html.replace("</head>",
                            '<meta http-equiv="refresh" content="%d"></head>' % refresh)
    print("[page] /__admin/monitor -> 设备连接监视器（%d 条）" % len(rows), flush=True)
    return Response(content=html, media_type="text/html; charset=utf-8")


@app.post("/__admin/ip/mode")
async def ip_mode(mode: str, seconds: int = 0):
    if seconds > 0:
        ok, msg = ip_control.set_mode_temp(mode, seconds)
    else:
        ok, msg = ip_control.set_mode(mode)
    return {"ok": ok, "mode": msg if ok else None, "error": None if ok else msg}


@app.post("/__admin/ip/block")
async def ip_block(ip: str):
    ok, msg = ip_control.block_add(ip)
    return {"ok": ok, "entry": msg if ok else None, "error": None if ok else msg}


@app.post("/__admin/ip/unblock")
async def ip_unblock(ip: str):
    ok, msg = ip_control.block_remove(ip)
    return {"ok": ok, "removed": msg if ok else None}


@app.post("/__admin/ip/allow")
async def ip_allow(ip: str):
    ok, msg = ip_control.allow_add(ip)
    return {"ok": ok, "entry": msg if ok else None, "error": None if ok else msg}


@app.post("/__admin/ip/unallow")
async def ip_unallow(ip: str):
    ok, msg = ip_control.allow_remove(ip)
    return {"ok": ok, "removed": msg if ok else None}


@app.post("/__admin/ip/forget")
async def ip_forget(ip: str = ""):
    ip_control.forget(ip)
    return {"ok": True, "cleared": ip or "all"}


# ------------------------------------------------- 设备凭证与租约（排查用）
#
# 设备凭证是服务端发的（见 /api/v1/register），客户端存本地、每次冷启动带
# 签名回访；验签通过就给它的来源地址续一张租约。这两条接口是给你看「谁领了
# 凭证 / 哪个地址靠租约进来的 / 把它撤掉」用的。

@app.get("/__admin/autoblock")
async def autoblock_index():
    """被自动拉黑的扫描器。判据见 ip_control._scanner_verdict()。

    这一份独立于 /__admin/ips 的 block 列表：那个是人工维护的黑名单
    （只在 mode=blacklist 下生效），这个是扫描器命中一次就自动记下的，
    任何 mode 下都拦。
    """
    rows = ip_control.autoblock_list()
    return {"count": len(rows), "items": rows}


@app.post("/__admin/ip/unautoblock")
async def ip_unautoblock(ip: str = ""):
    """解除自动拉黑。ip 留空则全部清掉 —— 误拦时用这个恢复。"""
    return {"cleared": ip_control.autoblock_clear(ip)}


@app.get("/__admin/creds")
async def creds_index():
    """所有发出去过的设备凭证。token 只给前 8 位，够辨认就行。"""
    out = []
    for did, rec in sorted((devices.all_devices() or {}).items(),
                           key=lambda kv: -(kv[1].get("last_seen") or 0)):
        out.append({
            "device": did,
            "token": (str(rec.get("token") or "")[:8] + "…") if rec.get("token") else "",
            "model": rec.get("model") or "",
            "legacy": bool(rec.get("legacy")),
            "first_seen": rec.get("first_seen"),
            "last_seen": rec.get("last_seen"),
            "ips": rec.get("ips") or [],
        })
    return {"count": len(out), "devices": out,
            "leases": ip_control.leases()}


@app.post("/__admin/creds/revoke")
async def creds_revoke(device: str):
    """吊销一张凭证：下次它来就过不了验签，得重新走密码门。"""
    return {"ok": devices.revoke(device), "device": device}


@app.post("/__admin/ip/lease")
async def ip_lease_add(ip: str, seconds: int = 0):
    """手工给一个地址发租约（等价于它带凭证来过一次）。"""
    ok, msg = ip_control.lease_add(ip, device_id="(manual)",
                                   ttl=seconds if seconds > 0 else None)
    return {"ok": ok, "entry": msg if ok else None, "error": None if ok else msg}


@app.post("/__admin/ip/unlease")
async def ip_unlease(ip: str):
    ok, msg = ip_control.lease_del(ip)
    return {"ok": ok, "removed": msg if ok else None}


# --------------------------------------------------------------- 玩家账号后台
#
# 玩家自己用的界面是 `/page/account`（服务端渲染的 HTML 表单，给游戏内 WebView）。
# 这里是给运维的 JSON 接口，处理「玩家把口令忘了」这类事 ——
# **口令存的是 pbkdf2 哈希，运维也读不出来，只能重置**（见 accounts.hash_pw）。

@app.get("/__admin/accounts")
async def accounts_index():
    """所有账号。不回显任何可用的秘密 —— pw 只报存放形式。"""
    rows = []
    for code, acc in sorted((accounts.all_accounts() or {}).items()):
        pw = str(acc.get("pw") or "")
        rows.append({
            "code": accounts.format_code(code),
            "save_key": acc.get("save_key") or "",
            "aliases": acc.get("aliases") or [],
            "devices": sorted((acc.get("devices") or {}).keys()),
            "model": acc.get("model") or "",
            "note": acc.get("note") or "",
            "created": acc.get("created"),
            "pw": ("plaintext" if pw.startswith("plain$")
                   else ("pbkdf2" if pw else "(无)")),
        })
    return {"mode": accounts.enabled(), "count": len(rows), "accounts": rows}


@app.post("/__admin/accounts/password")
async def accounts_set_password(code: str, pw: str = ""):
    """重置口令。不给 pw 就随机生成一个并返回（转告玩家即可）。"""
    pw = pw or accounts.gen_password()
    ok, msg = accounts.set_password(code, pw)
    return {"ok": ok,
            "code": accounts.format_code(accounts.normalize_code(code) or code),
            "password": pw if ok else None,
            "error": None if ok else msg}


@app.post("/__admin/accounts/unbind")
async def accounts_unbind(devid: str):
    """解绑一台设备凭证。它下次启动会走回自己的存档（或重新建档）。"""
    ok, msg = accounts.unbind_device(devid)
    return {"ok": ok, "result": msg}


@app.post("/__admin/accounts/alias")
async def accounts_alias_add(code: str, key: str):
    ok, msg = accounts.add_alias(code, key)
    return {"ok": ok, "error": None if ok else msg}


@app.post("/__admin/accounts/alias/remove")
async def accounts_alias_del(code: str, key: str):
    ok, msg = accounts.remove_alias(code, key)
    return {"ok": ok, "error": None if ok else msg}


@app.get("/__admin/accounts/events")
async def accounts_events(limit: int = 50):
    """最近的账号事件留痕（绑定/解绑/改口令/迁移）。"""
    evs = accounts.all_events()
    return {"count": len(evs[-limit:]), "events": evs[-limit:]}


# --------------------------------------------------------------- Octo CDN
#
# The client's FIRST call on boot is GET /v1/list/{appId}/{revision}, answered
# with a protobuf UrlList. Response shape is driven by octo_config.json so it
# can be iterated without restarting the server.
#
# Observed request:
#   GET /v1/list/16/0
#   Accept: application/x-protobuf, x-octo-app/32
#   X-Octo-Key: 43e4f017f1f0522ec36d4e0cec114a37

import octo_proto

OCTO_CONFIG = os.path.join(HERE, "octo_config.json")
MASTER_CONFIG = os.path.join(HERE, "master_config.json")

# master_config.json grew from a few KB of DTO skeletons to ~107 MB once the real
# master tables were recovered from the client's own cache, and re-reading it per
# request cost ~12 s. Keep it in memory and only reparse when the file changes.
_CFG_CACHE = {"mtime": None, "data": {}}


def _master_config() -> dict:
    try:
        mtime = os.path.getmtime(MASTER_CONFIG)
    except OSError:
        return {}
    if _CFG_CACHE["mtime"] != mtime:
        try:
            with open(MASTER_CONFIG, "r", encoding="utf-8") as f:
                _CFG_CACHE["data"] = json.load(f)
            _CFG_CACHE["mtime"] = mtime
        except (OSError, json.JSONDecodeError):
            return _CFG_CACHE["data"]
    return _CFG_CACHE["data"]


# ------------------------------------------------------------- user state
#
# master_config.json is a frozen snapshot: the master tables (immutable) plus the
# user data recovered from the 2022 backup account. Serving that snapshot
# verbatim is exactly why ingame changes did not survive a restart - every /api
# reply was the same bytes no matter what the player did.
#
# user_state.json is a mutable overlay for everything that is NOT a master table.
# Any /api call that is not a masterGet reads from and writes to it, and it is
# seeded from master_config on first touch so the existing account carries over.
#
# Write calls are handled by STATE_HANDLERS, keyed by call name. Every write call
# is also recorded in the request log with its full body, which is how new
# handlers get written: play the feature, read the log, implement the delta.

# ------------------------------------------------------- per-device saves
#
# Each device gets its own file. On first contact the device is handed a copy
# of the template -- user_state.json, the account recovered from the 2022
# backup -- and from then on reads and writes only its own file, so two devices
# cannot see each other's progress.
#
# What identifies a device (for picking which save file to use): the model in
# the User-Agent. It differs per handset and, unlike the peer address, survives
# DHCP.
#
# Not the token -- as of 2026-10-04 /api/v1/register mints a unique device
# credential per install (devices.py) and /login bodies will grow apart with it,
# but the saves made before that change are already filed under the model name,
# so this key stays put. Switching it now would orphan every existing save.

STATE_TEMPLATE = os.environ.get("AG2_STATE", os.path.join(HERE, "user_state.json"))
STATE_DIR = os.environ.get("AG2_STATE_DIR", os.path.join(HERE, "user_states"))

# Set by the request middleware, read by _state()/_save_state(). A contextvar
# rather than a parameter so every existing call site keeps its signature.
_current_device = contextvars.ContextVar("ag2_device", default="")

# Set by the same middleware, read by the settings handler. See the note there:
# `stat.url` has to be reachable from wherever the client actually is.
_current_client_ip = contextvars.ContextVar("ag2_client_ip", default="")

# 来源地址的租约指向哪台设备。★ 这不是「相信 IP」—— 租约只在
# /api/v1/device 验签通过时才发（ip_control.lease_add），它证明的是「最近在这条
# 链路上有人持着我们发过的 token」。而且 accounts.resolve() 还要过一道机型闸门。
_current_devid = contextvars.ContextVar("ag2_devid", default="")

# UA 里的机型字段（ua_model() 的结果）。两处要用：accounts.resolve() 的机型
# 闸门，以及 accounts.add_alias() 登记别名。
_current_model = contextvars.ContextVar("ag2_model", default="")

# 原始 UA 和路径，给 _may_seed() 判断「值不值得为这个客户端落一份 4.4 MB 存档」。
_current_ua = contextvars.ContextVar("ag2_ua", default="")
_current_path = contextvars.ContextVar("ag2_path", default="")

_UA_MODEL = re.compile(r";\s*([A-Za-z0-9_.\- ]+?)\s+Build/")


def ua_model(request) -> str:
    """UA 里的机型字段；抽不到返回 ""。

    抽出来的就是 device_key() 用的那个名字。单独拆出来是因为 accounts 的
    机型闸门要的是「原始机型」，不是 device_key() 那套清洗+截断后的结果。
    """
    ua = request.headers.get("user-agent", "") or ""
    m = _UA_MODEL.search(ua)
    return m.group(1).strip() if m else ""


def device_key(request) -> str:
    """A stable per-device name, taken from the User-Agent.

    ★ 行为不要改。这是现有存档的文件名，换规则等于把每一份存档变成孤儿
    （见上面 1617-1631 的注释）。账号体系是在 _slot() 里加一层解析绕开它，
    而不是改它。
    """
    ua = request.headers.get("user-agent", "") or ""
    name = ua_model(request)
    if not name:
        # Browsers and scripts carry no model; give them their own slot rather
        # than lumping them in with a phone.
        name = ua[-48:] or "unknown"
    return re.sub(r"[^A-Za-z0-9_.\-]", "_", name)[:48] or "unknown"


def state_path(key: str) -> str:
    return os.path.join(STATE_DIR, f"{key or '_default'}.json")


# key -> {"data":..., "mtime":..., "dirty":...}
_STATES: dict = {}


def _resolve_key(raw: str) -> str:
    """设备 key -> 存档 key。账号体系在这里落地。

    三种模式（AG2_ACCOUNTS_MODE）：
        off     恒等返回，行为与加账号之前完全一致
        shadow  照常解析、打日志，但**仍用旧 key** —— 上线前观察映射用
        on      真正生效

    解析规则见 accounts.resolve()：设备凭证（带机型闸门）优先，其次别名表，
    都不中就用原 key。**任何异常都返回原 key** —— 这条路径每次 /api 请求都会
    经过，它不能有任何机会把服务搞挂。
    """
    mode = accounts.enabled()
    if mode == "off":
        return raw
    try:
        final = accounts.resolve(raw, _current_devid.get(), _current_model.get())
    except Exception as exc:
        print(f"[acct] 解析失败 raw={raw!r}: {exc!r}", flush=True)
        return raw

    # ★ 2026-11-14 v2：设备还没认领 8 位码存档 -> 现在建一个（幂等）。
    #   描述：设备在认领新存档时会生成一个八位码。
    try:
        _devid_v2 = _current_devid.get() or ""
        if _devid_v2 and final.startswith("dev_"):
            _save_v2 = accounts.ensure_save(_devid_v2, _current_model.get())
            if _save_v2.get("code"):
                final = _save_v2["code"]
    except Exception as exc:
        print(f"[save] ensure_save 异常: {exc!r}", flush=True)
    if final != raw:
        print(f"[acct] {mode} {raw!r} -> {final!r} "
              f"devid={_current_devid.get()!r} model={_current_model.get()!r}",
              flush=True)
    elif mode == "shadow":
        # 无映射的不逐条打 —— /api 加上静态资源，一局游戏几百个请求，
        # 全打出来会把真正要观察的映射行淹掉。汇总一条就够。
        n = _acct_nomap.get("n", 0) + 1
        _acct_nomap["n"] = n
        if n % 200 == 0:
            print(f"[acct] shadow 累计 {n} 次无映射（最近一次 key={raw!r}）",
                  flush=True)
    # ★ 2026-11-14：每次请求刷新这个存档的最后活跃时间（内部 60 秒节流）。
    #   saves.last_seen 是好友列表 / 资料页「最后登录」的数据源，
    #   不刷的话它永远停在绑定时那一刻。
    try:
        accounts.touch_save(final if mode != "shadow" else raw)
    except Exception:
        pass
    return raw if mode == "shadow" else final


_acct_nomap = {"n": 0}


def _slot(key: str = "") -> dict:
    key = key or _current_device.get() or "_default"
    # ★ 必须在 _STATES.get() 之前解析。放到之后的话，两台设备解析到同一个
    #   文件却各自拿到一个 slot 对象，两个内存副本互相覆盖 —— 丢档级别的 bug。
    key = _resolve_key(key)
    slot = _STATES.get(key)
    if slot is None:
        slot = {"data": None, "mtime": None, "dirty": False, "key": key}
        _STATES[key] = slot
    return slot


def _state() -> dict:
    """This device's save, seeded from the template on first contact."""
    slot = _slot()
    path = state_path(slot["key"])
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    if mtime is not None and slot["mtime"] != mtime:
        try:
            with open(path, "r", encoding="utf-8") as f:
                slot["data"] = json.load(f)
            slot["mtime"] = mtime
        except (OSError, json.JSONDecodeError):
            pass
def _template_clone() -> dict:
    """模板存档的一份独立副本。

    必须克隆：多个 slot 共享同一个对象会互相污染，而且会把缓存本身改脏
    （模板是后续所有新设备的起点，脏了就一直传下去）。
    """
    if _TEMPLATE_CACHE["data"] is None:
        seed = {}
        try:
            with open(STATE_TEMPLATE, "r", encoding="utf-8") as f:
                seed = json.load(f)
            if not isinstance(seed, dict):
                seed = {}
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[state] 模板读取失败 {STATE_TEMPLATE}: {exc!r}", flush=True)
        _TEMPLATE_CACHE["data"] = seed
    return json.loads(json.dumps(_TEMPLATE_CACHE["data"]))


def _may_seed(key: str) -> bool:
    """值不值得为这个 key 往磁盘上落一份 ~4.4 MB 的存档。

    起因：`device_key()` 抽不到机型时用 `ua[-48:]` 兜底，于是任何 UA 奇怪的
    客户端都有自己的 key。实测 LeakIX 扫描器就这么凭空占了一份
    `user_states/0.33e27393e2431313e2838313___https___leakix.net_.json`（5 MB）。

    已核对全部真实客户端：OkHttp 含 `Dalvik/`、Unity 含 `UnityPlayer/`、
    游戏内 WebView 含 `Linux; Android` + `Build/`或`wv)` —— 不会误伤。
    leakix / SemrushBot / AhrefsBot / curl / python-urllib 全部挡在门外。
    """
    if _current_path.get().startswith("/__admin"):
        return True                      # 运维自己的脚本要能建
    if accounts.is_known_key(key):
        return True                      # 账号层认得这个 key，一定放行
    ua = (_current_ua.get() or "").lower()
    # ★★★ 2026-10-31 用户规则：「只有通过游戏访问链接才能下发存档」。
    #
    #   原来这里还有一条 `" build/" in ua` —— 本意是放行游戏内 WebView，
    #   但 Android **普通浏览器**的 UA 同样含 `Linux; Android … Build/…`，
    #   于是 Chrome / Edge / 各种 App 内置浏览器上门一次就落一份 5 MB 存档
    #   （user_states 里那批 5 卡、formation 全 1 的僵尸号就是这么来的）。
    #
    #   游戏内 WebView 的 UA 一定带 `; wv)` 标记，普通浏览器不带 ——
    #   所以只认 `wv)`，去掉裸 `Build/`。
    #   游戏主请求走 OkHttp（`Dalvik/`）、资源走 Unity（`UnityPlayer/`），都不受影响。
    # 只认 UA **开头**的客户端标识，不做全串包含 —— 否则机型名叫
    # `UnityPlayer_1` 的设备（UA 里就是 `; UnityPlayer_1 Build/…`）
    # 会撞进 unityplayer 分支，等于把闸门又开了一条缝。
    #   OkHttp : "Dalvik/2.1.0 (Linux; U; Android …"
    #   Unity  : "UnityPlayer/2021.3.16f1 (UnityWebRequest/1.0)"
    return (ua.startswith("dalvik/") or ua.startswith("unityplayer/")
            or " wv)" in ua)


_TEMPLATE_CACHE = {"data": None}


# 新玩家建档时自动关注谁（user_id）。
#
# 为什么需要：联机初期谁也没关注谁，每个人打开好友界面都是空的 —— 而
# 「关注」这个动作的入口在**别人的资料页**，进那个页面的前提又是先从
# 好友列表点进去 …… 于是谁也迈不出第一步。
# 让新来的人默认关注服主，两边立刻都有人：
#     新玩家 -> friendList.follows    （我关注的）
#     服主   -> friendList.followers  （关注我的）
#
# 默认值是现在这台测试机（23078RKD5C）。换部署时用环境变量覆盖；
# 设成空串（AG2_DEFAULT_FOLLOW=）就关掉这个行为。
#
# ★ 2026-10-16：值从 32 位 md5 换成了唯一码 —— 那天把 userBase.user_id
#   全量迁移成了 8 位码（tools/user_id_to_code.py），旧 id 已无人使用。
#   旧值 f083b056d0be9bafd43723112b75ec00 对应的就是 23078RKD5C。
DEFAULT_FOLLOW = os.environ.get(
    "AG2_DEFAULT_FOLLOW", "ff87190b").strip()


def _ensure_user_id(state: dict, save_key: str) -> str:
    """确保这份存档有自己的 user_id —— 联机时的玩家身份。

    模板 userBase.user_id 是空的（tools/user_id_migrate.py 清掉的），
    新设备克隆到的就是空串；不补的话所有玩家又共用一个身份，
    profileGet{user_id} / 好友 / 排行榜全都认不出人。

    确定性派生 md5("ag2-user:" + save_key) 而不是随机：
    重装、重跑都不会换号，出问题能按 save_key 复现。
    save_key 是账号解析**之后**的 key，所以同一账号的多台设备拿到同一个
    user_id —— 这正是联机想要的（一个玩家一个身份，不是一台设备一个）。

    只有**首次分配**时才顺带做默认关注：那个 early return 保证老存档
    每次启动不会被反复关注一遍。
    """
    ub = state.get("userBase")
    if not isinstance(ub, dict) or not save_key:
        return ""
    # ★ 2026-11-14 v2：已存在的 user_id 一律尊重（新规则：user_id = 账号 id）。
    #   原来这里无条件覆盖成 md5("ag2-user:" + save_key)，会把迁移/重映射
    #   写进去的账号 id 冲掉 —— 游戏内「用户ID」永远是 md5、好友索引也是旧的。
    cur = ub.get("user_id") or ""
    if cur:
        try:
            user_index.remember(save_key, cur)
        except Exception:
            pass
        return cur
    # 首次分配：优先用 saves 表的 account_id（= 首设备 key 末 8 位），否则 md5 兜底
    acct_id = ""
    try:
        acct_id = (accounts.get_save(save_key) or {}).get("account_id") or ""
    except Exception:
        acct_id = ""
    want = acct_id or hashlib.md5(("ag2-user:" + save_key).encode("utf-8")).hexdigest()
    ub["user_id"] = want
    try:
        user_index.remember(save_key, want)
    except Exception as exc:              # 索引写失败不能挡住建档
        print(f"[state] user_id 登记失败 {save_key}: {exc!r}", flush=True)
    if DEFAULT_FOLLOW and DEFAULT_FOLLOW != want:
        try:
            if friends.follow(want, DEFAULT_FOLLOW):
                print(f"[state] {save_key}: 默认关注 {DEFAULT_FOLLOW[:12]}...",
                      flush=True)
        except Exception as exc:
            print(f"[state] 默认关注失败 {save_key}: {exc!r}", flush=True)
    # 把资料同步进独立的资料区 —— 联机时别人读的是那份，不再翻 5 MB 存档
    _sync_profile(ub)
    try:
        profiles.touch_login(want)
    except Exception as exc:
        print(f"[state] 记录登录时间失败 {save_key}: {exc!r}", flush=True)
    print(f"[state] {save_key}: 分配 user_id {want}", flush=True)
    return want


def _sync_profile(ub: dict) -> bool:
    """把 userBase 里的资料字段写进 profiles.json（联机查询的唯一数据源）。

    资料区是**权威**：profileGet 查别人时只读它，不再解开那份 5 MB 存档。
    所以任何改资料的地方（改名/签名/生日/照片/建档）都要调这个，
    否则「自己看到的」和「别人看到的」会不一致。
    """
    uid = (ub or {}).get("user_id") or ""
    if not uid:
        return False
    try:
        ok = profiles.put(
            uid,
            name=ub.get("name") or "",
            message=ub.get("message") or "",
            rank=int(ub.get("rank") or 1),
            honor_id=ub.get("honor_id") or "",
            captain_birthday=ub.get("captain_birthday"),
            best_photo_id=ub.get("_best_photo_id") or "",
            invitation_id=ub.get("invitation_id") or "",
        )
        return ok
    except Exception as exc:
        print(f"[profile-db] 同步失败 uid={uid[:12]}...: {exc!r}", flush=True)
        return False


_ACCT_SEEDED = {}           # save_key -> 8 位账号码（不带连字符）


_INV_CODE_CACHE = {}        # user_id -> 8 位账号码（账号码一辈子不变，可永久缓存）


def _account_code_of(uid: str) -> str:
    """user_id -> 8 位账号码。查不到回空串。

    ★ profileGet 查**别人**时走 _load_foreign_state()，绕过了 _state()，
      所以没法靠 _ensure_account_code 顺手改写 —— 那边要自己算一次。

    ★ 两条路：
      ① user_index 里查 save_key（快，但**老存档没进索引** ——
         _ensure_user_id 只在首次建档时 remember，实测 19 条里 10 条查不到）
      ② 兜底：user_id 本来就是 md5("ag2-user:" + save_key) 派生的，
         反着遍历 accounts 算一遍就能对上（19 条，常数开销）。
    """
    if not uid:
        return ""
    hit = _INV_CODE_CACHE.get(uid)
    if hit is not None:
        return hit
    code = ""
    try:
        key = user_index.lookup(uid) or ""
        if key:
            acc = accounts.find_by_save_key(key) or {}
            code = str(acc.get("code") or "")
        if not code:
            for c, acc in (accounts.all_accounts() or {}).items():
                sk = str((acc or {}).get("save_key") or "")
                if sk and hashlib.md5(("ag2-user:" + sk).encode()).hexdigest() == uid:
                    code = str(c)
                    break
    except Exception:
        return ""
    if code:
        _INV_CODE_CACHE[uid] = code
    return code


def _last_seen_ms(uid: str) -> int:
    """user_id -> 存档 last_seen（毫秒）。查不到返回 0。

    ★ 2026-11-14：AG2 的时间戳统一是毫秒（userBase.created_time /
      next_day_time、客户端 ConvertAccessTime 都用毫秒比较）。
      saves 表里的 last_seen 是 time.time() 的秒值，这里乘 1000。
    """
    try:
        key = user_index.lookup(uid) or ""
        if not key:
            return 0
        row = accounts.get_save(key) or {}
        ls = float(row.get("last_seen") or 0)
        return int(ls * 1000) if ls > 0 else 0
    except Exception:
        return 0


def _ensure_account_code(slot: dict, ephemeral: bool = False) -> str:
    """确保这份存档有一个 8 位账号码，并写进 userBase.invitation_id。

    ★★★ 2026-10-16，为「把注册和引继合并成用码登录」而加。
    ★ 2026-10-17：顺手把 invitation_id 从模板里的 FSUBEP（**所有玩家同一串**）
      换成自己的账号码 —— 玩家只抄一次，账号页和资料页看到的是同一个。

    为什么不能挂在 _ensure_user_id 上：那个函数只在**首次建档**
    （slot["data"] is None）时被调用，现有存档的 user_id 早就分好了，
    一辈子走不到那里 —— 实测重启后 accounts.json 的账号数一份没涨。
    所以挂在这里，_state() 每次加载存档后确认一次。

    账号**不带口令**（no_password=True，pw 存空串）。这样一来
    _handle_migration 的「口令选填」就等价于「只认码」：
    玩家在游戏内「存档登录」里输这 8 位码即可，不必先去网站注册。

    幂等：_ACCT_SEEDED 去重 + find_by_save_key 兜底。
    失败只打日志 —— 发不出码绝不能挡住玩家玩游戏。

    返回 8 位账号码（不带连字符），失败回 ""。
    """
    save_key = slot.get("key") or ""
    if not save_key or ephemeral:
        return ""

    # ★ 2026-11-14 v2：新账号体系 —— saves 表里的 account_id 就是账号 id
    #   （描述：账号 id = 第一个设备 key 最后 8 位）。个人资料里的「用户ID」
    #   显示的就是 invitation_id，必须用这个，不能再去旧 accounts 表建新码。
    try:
        _row = accounts.get_save(save_key) or {}
    except Exception:
        _row = {}
    if _row:
        _v2code = _row.get("account_id") or save_key
        data = slot.get("data")
        if _v2code and isinstance(data, dict):
            ub = data.get("userBase")
            if isinstance(ub, dict) and ub.get("invitation_id") != _v2code:
                ub["invitation_id"] = _v2code
                slot["dirty"] = True
        return _v2code

    code = _ACCT_SEEDED.get(save_key)
    if code is None:
        try:
            acc = accounts.find_by_save_key(save_key)
            if acc:
                code = str(acc.get("code") or "")
            else:
                r = accounts.create(save_key=save_key, aliases=[save_key],
                                    note="auto", no_password=True)
                if not r.get("ok"):
                    print(f"[state] {save_key}: 发码失败 {r.get('error')}",
                          flush=True)
                    return ""
                code = str(r.get("code") or "")
                print(f"[state] {save_key}: 发账号码 "
                      f"{accounts.format_code(code)}", flush=True)
            if not code:
                return ""
            _ACCT_SEEDED[save_key] = code
        except Exception as exc:
            print(f"[state] {save_key}: 发码异常 {exc!r}", flush=True)
            return ""

    # ★ invitation_id：模板里是 FSUBEP，所有玩家相同。换成自己的账号码。
    #   只在真的变了的时候标 dirty，所以最多触发一次落盘。
    data = slot.get("data")
    if code and isinstance(data, dict):
        ub = data.get("userBase")
        if isinstance(ub, dict) and ub.get("invitation_id") != code:
            print(f"[state] {save_key}: invitation_id "
                  f"{ub.get('invitation_id')!r} -> {code}", flush=True)
            ub["invitation_id"] = code
            slot["dirty"] = True
    return code


def _migrate_device_save(key: str, path: str) -> None:
    """把型号存档复制成设备凭证存档（首次独立时保留进度）。

    ★ 2026-11-14 用户要求「避免同型号设备共享存档」：resolve() 第 3 步
      改成按 devid 独立后，老设备的进度还在型号存档里（PCHM30.json 等）。
      首次落到 dev_ 存档时复制一份，之后两台同型号设备各自演进。
    """
    raw = _current_device.get() or ""
    if not raw:
        return
    src = state_path(raw)
    if not os.path.isfile(src):
        return
    try:
        import shutil
        shutil.copy2(src, path)
        print(f"[state] 设备独立建档：{raw} -> {key}", flush=True)
    except OSError as exc:
        print(f"[state] 设备独立建档失败 {key}: {exc!r}", flush=True)


_PHOTO_DIRS_READY = set()


def _ensure_photo_dir(state: dict) -> None:
    """确保 photos/{uid}/ 存在（user_id / invitation_id 都建）。

    ★ 2026-11-27 用户要求：每次请求都建，不等客户端拍照上传。
    ★ 2026-11-29：客户端上传用的是 invitation_id（8 位码），服务端
      预建目录原来只建 user_id —— 两个 id 不同的老号会分裂成两个目录。
      现在两个都建，存在性检查也两个都查（见 _photo_uid_candidates）。
    """
    uids = _photo_uid_candidates(state)
    if not uids:
        return
    key = "|".join(uids)
    if key in _PHOTO_DIRS_READY:
        return
    try:
        for uid in uids:
            d = os.path.join(
                PHOTO_DIR,
                re.sub(r"[^A-Za-z0-9_.\-]", "_", uid)[:64] or "_default")
            os.makedirs(d, exist_ok=True)
        _PHOTO_DIRS_READY.add(key)
    except OSError as exc:
        print("[photos] 预建目录失败 %s: %r" % (uids, exc), flush=True)


def _state() -> dict:
    """This device's save, seeded from the template on first contact."""
    slot = _slot()
    path = state_path(slot["key"])
    # ★ 2026-11-14：按设备凭证独立存档后，首次访问从型号存档迁移进度
    if slot["key"].startswith("dev_") and not os.path.exists(path):
        _migrate_device_save(slot["key"], path)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    if mtime is not None and slot["mtime"] != mtime:
        try:
            with open(path, "r", encoding="utf-8") as f:
                slot["data"] = json.load(f)
            slot["mtime"] = mtime
            # ★ 2026-11-14 v2：把存档里的玩家名同步成 saves 表昵称（搜索玩家用）。
            #   只在变化时写，避免每次读存档都落盘。
            try:
                _nick = ((slot["data"] or {}).get("userBase") or {}).get("name") or ""
                if _nick:
                    _row = accounts.get_save(slot["key"])
                    if _row and _row.get("nickname") != _nick:
                        accounts.set_nickname(slot["key"], _nick)
            except Exception:
                pass
        except (OSError, json.JSONDecodeError):
            pass
    if slot["data"] is None:
        seed = _template_clone()
        if _may_seed(slot["key"]):
            print(f"[state] 新设备 {slot['key']}：下发模板存档"
                  f"（{len(seed):,} 个 key）", flush=True)
            slot["data"] = seed
            slot["mtime"] = None
            slot["dirty"] = True
            # 先给身份再落盘：联机时每份存档都得有唯一的 user_id，
            # 模板里那个是空的（见 _ensure_user_id）。
            _ensure_user_id(seed, slot["key"])
            # ★★★ 2026-10-31 用户要求：「强制在新设备注册时弹出更改昵称的界面」。
            #
            #   改名是教程的一步：客户端 TutorialNameChangeWindow 负责弹窗，
            #   提交时把昵称放在 `tutorialProceed` 请求的 name 字段里
            #   （TutorialProceedRequest, dump.cs:486772）。而模板存档把
            #   userBase.tutorial 里**所有**条目都设成 is_cleared=True ——
            #   于是新号一进来教程全程跳过、改名窗口永远不出现。
            #
            #   2026-11-01 按反汇编修正：客户端读的是 **neomain**，不是 main
            #   （UserInfo.UpdateTutorial 0x16E0350 用固定常量槽 0x3E8B260
            #   选条目；NX789J 存档实测跑教程时只有 neomain 变化）。
            #   这里只把 `neomain` 这一条重置成未完成（其余 popup_* 保持已读，
            #   免得玩家每点一个功能就弹一次说明），让它从 step 0 开始。
            try:
                _ub = seed.get("userBase")
                if isinstance(_ub, dict):
                    _rows = _ub.get("tutorial")
                    if not isinstance(_rows, list):
                        _rows = []
                        _ub["tutorial"] = _rows
                    # ★★★ 2026-11-01 按反汇编修正：客户端读的是 neomain。
                    #   之前重置 main 是无效的，教程永远不会启动。
                    #   剧本文本已由 menu_handlers.tutorial_story_start 从
                    #   offline_stories.json 的 tuto_00_00..05 下发（6 段，
                    #   2474/6519/1496/1934/1490/718 字符），不再返回空串，
                    #   所以不会再在 Engine.Execute 的 commands.Count==0 处卡死。
                    #   改名窗口唯一入口是教程 step 5（TutorialNameChangeWindow
                    #   .OpenWindow 只有 TutorialDisplay.SetUserName 一个调用者）。
                    _hit = None
                    for _r in _rows:
                        if isinstance(_r, dict) and _r.get("tutorial_id") == "neomain":
                            _hit = _r
                            break
                    if _hit is None:
                        _hit = {"tutorial_id": "neomain", "step": 0,
                                "is_cleared": False}
                        _rows.append(_hit)
                    _hit["step"] = 0
                    _hit["is_cleared"] = False
                    _ub["tutorial_story_index"] = 0
                    # 模板的 userBase.created_time 是 1457174896185（2016-03-05），
                    # 改成当前时间，避免客户端按「老号」走别的分支。
                    _ub["created_time"] = int(time.time() * 1000)
                    print("[state] 新设备建档：created_time -> 现在", flush=True)
            except Exception as _exc:
                print("[state] 重置教程失败: %r" % (_exc,), flush=True)
            _save_state()      # the handover is worth writing immediately
        else:
            # 可疑客户端：让它拿着模板副本跑完这次请求（删了会 NRE），
            # 但**永不落盘**。_save_state() 认 ephemeral 标志直接返回。
            print(f"[state] 拒绝为可疑客户端建档 {slot['key']!r} "
                  f"ua={_current_ua.get()[:70]!r}", flush=True)
            slot["ephemeral"] = True
            slot["data"] = seed
            slot["mtime"] = None
    # ★ 2026-10-16：每份存档都得有一个 8 位码（新老都要）。
    #   放在这里而不是 _ensure_user_id —— 那个只在新建档时跑，见函数注释。
    _ensure_account_code(slot, bool(slot.get("ephemeral")))
    _ensure_photo_dir(slot["data"])
    return slot["data"]


def _save_state() -> bool:
    """Write this device's save atomically, so a crash cannot tear the file."""
    slot = _slot()
    if slot.get("ephemeral"):
        return False           # 可疑客户端（_may_seed 判定）：只在内存里跑
    data = slot.get("data")
    if not data:
        return False
    path = state_path(slot["key"])
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        slot["mtime"] = os.path.getmtime(path)
        slot["dirty"] = False
    except OSError as exc:
        print(f"[state] 保存失败 {slot['key']}: {exc!r}", flush=True)
        return False
    return True


# call name -> fn(state, data) -> bool (True when the state changed)
STATE_HANDLERS = {}

# call name -> fn(state, data) -> the reply value for that name.
# Use this when the client expects a specific shape back (a DTO of its own)
# rather than a copy of the stored state.
RESPONSE_HANDLERS = {}

# ★ 只读的应答 handler：调用它们**不会**改存档，所以别标脏。
#
# 为什么要在意：下面 `if path == "/api"` 的派发对每个 RESPONSE_HANDLER 都
# 无条件 `state_dirty = True`（"the handler may have mirrored state"），
# 而 STATE_PERSIST_EVERY 默认是 1 —— 也就是**每次 /api 只要命中任何 handler，
# 就 json.dump 整份 5 MB 存档**。
#
# 实测代价（2026-10-22）：`arenaGetRivals` 端到端 1217 ms，而 handler 内部
# 只花 7 ms（cfg=0.0 idx=2.0 pool=5.0 build=0.0）—— 剩下 1.2 秒全在写盘。
# 同一批请求里 `arenaCheckRival` 只要 9 ms，因为它不在 RESPONSE_HANDLERS，
# 走 empty_responses 兜底，不触发落盘。
#
# 只放**确实不写 state** 的调用。往这里加东西之前先确认 handler 里
# 没有 `state[...] = ...`，否则结算会丢。
_READ_ONLY_RESPONDERS = {
    "arenaGetRivals",       # 只读 user_states 生成对手列表
    "pvpGetRivals",         # 同上
    # ★ 2026-11-20 移除 arenaStart：现在开战即扣 1 BP（见 pvp_handlers.arena_start），
    #   写 state 的调用不能再走只读白名单，否则体力/BP 扣了不落盘。
    "pvpStartGp",           # 只建内存会话（token），不动存档
    "pvpGetGpHistories",    # 只读 _gp_histories 里的对战记录
    "pvpGetSeasonHistories",  # 只读 _season_histories 里的对战记录
    # ★ 2026-11-09：itemList 现在走 _h_item_list，只在响应里补两条按摩
    #   消耗品，**不写存档**。不列在这里的话每次登录都要落盘 5 MB。
    "itemList",
}

# call name -> a valid *empty* reply, for calls nothing else answers.
#
# Answering `{}` is NOT safe: it deserialises into a DTO whose array fields are
# NULL, and the client's response validator rejects that as
# `client.validation_error`, which the UI renders as a 通信エラー dialog. Tapping
# the home character did exactly that -- it sends one call, `userDressFitting`,
# and `{}` came back with a null `dress_fittings`.
#
# tools/build_empty_responses.py derives these from the DTOs in dump.cs.
EMPTY_RESPONSES_FILE = os.path.join(HERE, "empty_responses.json")
_empty_responses = None


def empty_responses() -> dict:
    global _empty_responses
    if _empty_responses is None:
        try:
            with open(EMPTY_RESPONSES_FILE, "r", encoding="utf-8") as f:
                _empty_responses = json.load(f)
        except (OSError, json.JSONDecodeError):
            _empty_responses = {}
    return _empty_responses


# The 着せ替え write calls. Until these existed the client sent
# `characterSetDress` and got `{}` back, and its ConnectionSuccess lambda reads
# `dto.success` straight through -- so every outfit change was silently dropped
# while the same batch's `userCharacter` re-read put the old clothes back.
#
# Kept in its own module because there are eight of them (four `...SetDress`
# modes plus favorite/mark/fitting/appeal) and main.py is already long.
# `characterSetDress` is registered above, so install() leaves it alone.
import dress_handlers

dress_handlers.install(RESPONSE_HANDLERS, _master_config)

# The shop pages the client opens at boot (shopGetSellingItemList, banner list,
# notifications, guerrilla pack) were all falling through to the generic `{}`,
# which left the shop screens empty.
import shop_handlers

shop_handlers.bind_config(_master_config)
shop_handlers.install(RESPONSE_HANDLERS)

# The draw itself. `gachaDraw` was falling through to the generic skeleton
# reply, which carries an empty card list -- and
# GachaAnimationDisplay._SetupAnimationSelectParam dereferences the first drawn
# card, so the whole draw animation aborted on its opening frame
# (NullReferenceException, then a storm of follow-on _OnSwipe/_OnTouchScreen
# NREs) and the screen froze on the star field.
import gacha_handlers

gacha_handlers.bind_config(_master_config)
gacha_handlers.install(RESPONSE_HANDLERS)

# The room writes. Reading the my-room works, but 保存 taps send
# roomUpdateFurnitureFloorSet and the generic fallback answered {}; these
# handlers persist the layout into userFurnitureSet / userFloor / userFurniture.
import room_handlers

room_handlers.install(RESPONSE_HANDLERS)

# The VR screens.  vrkaraokeStart and vrdressingGetScriptList were both answered
# with an empty `content`, so Parser.Parse produced no commands, Play() had
# nothing to run, and the karaoke screen closed about two seconds in.  The
# retail scripts were recovered from the community offline build's cached API
# payloads -- see story_scripts.py for the extraction.
import vr_handlers

vr_handlers.install(RESPONSE_HANDLERS, _master_config)

# Story playback.  The same recovered table also carries every main / character
# / card / event script (3090 of them), and each `storyStart*` call expects one
# back in its `content` field -- the empty fallback left the script screen blank.
import story_handlers

story_handlers.install(RESPONSE_HANDLERS, _master_config)

# The ≡ MENU window.  HomeMenuWindow.OnTapCallback(MenuType) @ 0x19C58FC is a
# 27-entry jump table, and 66 of the calls behind those buttons had no handler
# at all -- every one of them was being answered `{}`, which leaves the DTOs'
# arrays null.  menu_handlers covers the whole set: the friend list, gift box,
# the five story tabs, profile edits, the shop sub-actions, item exchange, box
# gacha, data takeover, invitation, serial code, media and banners.
import menu_handlers

menu_handlers.install(RESPONSE_HANDLERS, _master_config)

# The last four calls the real client makes that still had no answer, so they
# fell through to the bare `{}` fallback -- the one reply the client cannot
# survive (null array fields -> the validator rejects it -> 通信エラー dialog).
# tools/handler_gap_audit.py lists the remaining 432; nothing else in that set
# has ever been called by a real client, so those can wait until it is.
import gap_handlers

gap_handlers.install(RESPONSE_HANDLERS, _master_config)

# 实时 PVP（第 1 特训场 / 衣装大奖赛）。
# 对手不再是空的：arenaGetRivals / pvpGetRivals 从 user_states 里实时读每个
# 账号的「代表战编成」（spiritdeckSet 存的 userSpiritDeck），arenaStart /
# pvpStartGp 把对手的真实卡组下发给客户端。
# 战斗本身仍是客户端本地演算 —— 服务端权威要改 APK，见 docs/REALTIME_PVP_PLAN.md。
import pvp_handlers
import battle_voice

pvp_handlers.install(RESPONSE_HANDLERS, _master_config)

# 战斗语音：battle_quest / pvp_handlers 的 BattleCardDto.voice 都从这里取。
# 注入的是 _master_config 本身（mtime 缓存），不重复读 72 MB 主数据。
battle_voice.set_master_config(_master_config)

# 按摩（リフレ）。七张 refle_* 主数据表已经从离线包装好（tools/build_refle_master.py），
# 这里补两个动作接口 —— 其中 refleGetContentList 就是"关卡列表"，
# 空着的时候玩家进得去按摩但没有关卡可选。
import refle_handlers

refle_handlers.install(RESPONSE_HANDLERS, _master_config)

# ★★★ 2026-10-17 20:45：EC / 探索 / 塔三套接口全部**停用**。
#
# 游戏在加了这些之后进不去了（服务端零异常，客户端本地解析崩、重启重试）。
# 排查顺序：先把这三套安装注释掉 + 主数据回滚到今天动手之前
# （master_config.json.before_ecscenes_20261017_172147，81.7 MB），
# 确认能进游戏之后，再**一次只加一张表**逐个验证。
#
# 恢复时按顺序解开，每步都要上机确认：
#   1. ec_handlers            试炼列表（风险最低，只读主数据）
#   2. exploration_handlers   晓之圣域
#   3. tower_handlers         虚拟塔（风险最高，动了 area.type=3）
#
# ★ 2026-10-17 23:45：第 1 步启用。
#   症状（app_log 23:39:53）：
#       EndContentCharacterListController.GetCharacter(index)
#       ArgumentOutOfRangeException: Index was out of range
#       -> CharacterListController.Initialize(centerPosition)
#       -> EndContentInfinitScroll.Initialize(centerPos)
#       -> EndContentTopUI+<_Setup>d__46.MoveNext
#   点进「晓之圣域」界面直接黑屏。原因是 ecTop / ecProgress 吃空桩
#   （{"default_ec_id":"","details":[]}），角色滚动列表 Count=0，
#   GetCharacter(0) 越界。
import ec_handlers
ec_handlers.install(RESPONSE_HANDLERS, _master_config)
#
# ★ 2026-10-17 23:45：第 2 步启用（主数据已用
#   D:\ag2work\_build_exploration_master.py --apply +
#   _upgrade_exploration_master.py --apply 重建：3 层 sv_1_1/2/3）。
import exploration_handlers
exploration_handlers.install(RESPONSE_HANDLERS, _master_config)
#
# ★ 2026-10-17 23:45：第 3 步启用。主数据用
#   D:\ag2work\_build_tower_master.py --apply 重建；关卡场景改为
#   stage_model_id=vtc_04（-> bg_vtc_04），不再继承主线 main1_01 的 moka02。
import tower_handlers
tower_handlers.install(RESPONSE_HANDLERS, _master_config)

# 序列码。用户 2026-10-03 决定「接受任意码」—— 注意 SerialRegisterResponseDto
# 只有一个 success，奖励必须服务端自己写进存档。serialList 也必须给一条，
# 否则界面走 _noCampaign 分支，输入框根本不出现。
import serial_handlers

serial_handlers.install(RESPONSE_HANDLERS)

# フィットネス（夏活第三个入口）。fitnessGet/Start/End 原本都落裸 {}。
# fitnessGet 的初始进度取自离线包缓存，不是编的；四张 fitness 主表另外补。
import fitness_handlers

fitness_handlers.install(RESPONSE_HANDLERS, _master_config)

# トレーニング。trainingList 不是 masterGet —— 它是普通 API 调用（实测 106 次），
# 而 cfg 里那张 0 行的 "trainingList" 会返回 {"data": []}，可 DTO 的字段叫
# trainings/cheers/frames，于是三个全 null。同族的 Start/End/Cancel/Shortcut
# 早就在 menu_handlers 里了，只有 List 漏了（同 refleEnd 那类「家族不完整」）。
import training_handlers

training_handlers.install(RESPONSE_HANDLERS, _master_config)


# ------------------------------------------------------------------ settings
#
# `settings` 是主表，本该走 cfg[name] 那条路。这里接管它只为一件事：
# **`stat.url` 必须按客户端所在的位置给不同的值。**
#
# stat.url 就是卡拉OK 的 MV 地址前缀。链路（详见 tools/fix_stat_url.py）：
#   MeloStoryManager.<_Play>d__11.MoveNext @0x17AFF54
#       0x17B0074  bl  #0x1F16628   ; GameDefine.GetStatURL()
#       0x17B0094  bl  #0x2161DB4   ; Expression.SetVariable("staturl", value)
#   剧本再把它拼成 {staturl}/movie/<歌名>.mp4（18 首 19 处，target=obj_MonitorA）。
# 原值是已停服的 https://stat.alterna.amebagames.com/contents —— 域名 NXDOMAIN，
# 于是每次播 MV 都报 3 条 Cannot resolve destination host，屏幕一片蓝。
#
# 两个候选地址各有一个死角：
#   局域网 IP   —— 快（MV 是 4.9–9 MB，局域网秒开；隧道只有 ~200 KB/s）
#   公网域名    —— 哪都能连，但要绕 Cloudflare，MV 要等几十秒
# 所以按来源下发：内网来客拿局域网地址，其余拿公网域名。用户 2026-10-04
# 明确要求「流量连接也要显示」，就是这条要覆盖 4G 的情况。
#
# 判据复用 ip_control 那一套：client_ip() 只在 TCP 对端是 loopback（我们自己的
# cloudflared）时才采信转发头，所以没人能靠伪造 cf-connecting-ip 骗到内网地址。
# ★ 2026-12-04 纯净交付：原来写死开发机的内网地址。
#   没配 AG2_STAT_URL_LAN 时回退到公网域名（内网来客也能连，只是多绕一次 Cloudflare）。
STAT_URL_WAN = os.environ.get("AG2_STAT_URL_WAN", "http://ag2jp.xyz")
STAT_URL_LAN = os.environ.get("AG2_STAT_URL_LAN", "") or STAT_URL_WAN


def _h_settings(state, data):
    """settings 主表，`stat.url` 按来源替换。"""
    ip = _current_client_ip.get()
    lan = bool(ip) and ip_control._in(ip, ip_control.ALWAYS_ALLOW)
    url = STAT_URL_LAN if lan else STAT_URL_WAN

    src = _master_config().get("settings") or {}
    rows = src.get("data")
    if not isinstance(rows, list):
        return src
    # 每次现搭（settings 一个冷启动才拉一次，320 行的浅拷贝可以忽略；
    # 不缓存是因为 _master_config() 按 mtime 热重载，缓存会读到旧的 stat.url）
    out = []
    for r in rows:
        if isinstance(r, dict) and r.get("key") == "stat.url":
            r = dict(r)
            r["str_value"] = url
        out.append(r)
    node = dict(src)
    node["data"] = out
    return node


RESPONSE_HANDLERS["settings"] = _h_settings


# ★★★ 2026-11-09 用户报「夏活按摩的使用物品界面进不去」（拍板：方案 B，所有账号）★★★
#
# 客户端流程（反汇编 RVA）：
#   RefleSelectDataManager.GetConsumptionData()           0x19F0600
#     → _GetConsumptionItemSortedList()                   0x19F3E94
#         取当前选中 refle 的 consumptions.multi_item[0].item_list
#         官方数据：relax_set ×1（priority 2） / relax_stamp ×10（priority 1）
#     → 遍历列表，用 IUserInfo 的背包查持有量，**一项都满足不了就 return null**
#   RefleSelectCharacterView 调用点                       0x19F11B4
#     cbz x0, #0x19f1268   → 走 CreateCommonWindow 弹提示框
#     （不是去打开 RefleSelectCharacterItemWindow，所以表现为「进不去」）
#
# 而客户端 UserInfo 的道具表只来自 itemList 这一个接口。
# 玩家存档里 itemList 是 VR 水铁炮那批模板导进去的，天然没有按摩消耗品
# → 所有正常按摩都打不开。
#
# 注意：refleGet.refle_item_list 里给的 quantity=999 只喂按摩首页的
# RefleSelectTopItemBox.Initialize (0x1FBF46C)，**不参与消耗判定**，
# 所以光加那个没用。
#
# 这里在响应里补两条，**不写回存档**：
#   · 服务端本来就不做按摩扣道具（refle_end 不持久化），数量给 999 永远够
#   · 存档不动 = 0 风险，也不会让 itemList 每次请求落盘 5 MB
#   · 条目结构逐字段照抄存档现有 205 条（effect 只有 5 个字段，够客户端用）
#
# ★★★ 2026-11-09 二次修正：category 必须是 30，不是 8 ★★★
#   用户报「补了道具还是消费不了、进不去」。重读 GetConsumptionData：
#       0x19F06B4  mov  w8, #0x1e        ← 数组第一个元素 = 30
#       0x19F06BC  ...
#       0x19F0700  mov  w2, #0x3c        ← IUserInfo slot 60
#       0x19F0728  mov  x1, x21          ← 参数就是 [30]
#       0x19F072C  blr  x8               ← user.GetUserItems(ItemCategory[] { 30 })
#   IUserInfo slot 60 = GetUserItems(ItemCategory[] args)（dump.cs 535392 接口表）。
#   ItemCategory 枚举（dump.cs TypeDefIndex 20110）：
#       EXCHANGE_TICKET = 8      ← 我第一版错填了这个
#       REFLE           = 30     ← 按摩消耗品，客户端只按这个分类去查
#   给了 8 就等于「背包里没有按摩道具」，GetUserItems(30) 返回空
#   -> GetConsumptionData() 返回 null -> 还是弹提示框。
_RELAX_ITEMS = ("relax_set", "relax_stamp")
_ITEM_CATEGORY_REFLE = 30


def _relax_item_entry(item_id):
    # ★ 2026-11-19 用户报「道具名字不对」：原来 name 直接写 item_id，
    #   客户端列表里就显示 "relax_set"/"relax_stamp"。用修正表里的中文名。
    return {
        "item_id": item_id,
        "name": _item_name_fix_map().get(item_id) or item_id,
        "quantity": 999,
        "total_earned": 999,
        "description": "",
        "term": {"start": 0, "end": 4102444800000},
        "effect": {"category": _ITEM_CATEGORY_REFLE, "rarity": 3, "times": 0,
                   "gacha_type": 0, "value": 0},
        "time": {"create": 0, "update": 0, "end": 4102444800000},
    }


def _h_item_list(state, data):
    """itemList —— 存档背包 + 两条按摩消耗品（缺哪条补哪条）。

    ★ 2026-11-19 用户报「道具列表很多道具名字都不对」：
      客户端道具列表/道具确认弹窗显示的就是响应里的 `name` 字段。
      存档里的条目（如 {"item_id":"gacha","quantity":1}）只存了 id +
      数量，没有 name -> 弹窗里名字是空白；relax_* 补位条目按 id 当名字。
      这里对每条按 master item 表补齐 name/description/term/effect，
      name 再套一遍下发用的修正表。
    """
    node = (state or {}).get("itemList")
    if isinstance(node, dict):
        rows = node.get("list")
    else:
        rows = node if isinstance(node, list) else None
    fixes = _item_name_fix_map()
    try:
        cfg = _master_config()
        master_rows = {r.get("item_id"): r
                       for r in ((cfg.get("item") or {}).get("data") or [])
                       if isinstance(r, dict)}
    except Exception:
        master_rows = {}
    # 浅拷贝外层 list：下面只改副本，不动存档里的元素
    out = []
    for e in (rows or []):
        if not isinstance(e, dict):
            continue
        e2 = dict(e)
        iid = e2.get("item_id") or ""
        mrow = master_rows.get(iid) or {}
        nm = fixes.get(iid) or (mrow.get("name") or "").strip()
        if nm:
            e2["name"] = nm
        # ★ 2026-11-19 修复商店崩溃：**不要**把 master 的 effect/term 原样
        #   塞进 itemList 响应。master 的 ItemEffectResponseData 里
        #   gacha_type 等字段是对象，而 ItemListListEffectResponseData 期望
        #   的是 int —— 客户端反序列化后点商店 SIGSEGV（空指针 +0x190）。
        #   只补 name / description 这两项文本即可。
        if not e2.get("description") and mrow.get("description"):
            e2["description"] = mrow["description"]
        out.append(e2)
    have = {e.get("item_id") for e in out}
    for item_id in _RELAX_ITEMS:
        if item_id not in have:
            out.append(_relax_item_entry(item_id))
    return {"list": out}


RESPONSE_HANDLERS["itemList"] = _h_item_list


def _h_change_option(state, data):
    """userChangeOption - the client pushing a setting change to the server.

    Verified against a real capture: toggling a switch in オプション sends

        {"userChangeOption":{"method":"userChangeOption",
                             "data":{"notice":{"other":true}},"sequence":1},
         "userBase":{"method":"userBase","data":{},"sequence":2}}

    and immediately re-reads userBase, so the mirror below is what makes the
    change stick on both sides. The only option the DTOs carry today is
    `notice.other` (UserChangeOptionNoticeDto, dump.cs:487968;
    UserBaseOptionsResponseData, dump.cs:459127), and the reply is
    UserChangeOptionResponseDto { bool success }.
    """
    notice = (data or {}).get("notice")
    if not isinstance(notice, dict) or "other" not in notice:
        return {"success": True}

    ub = state.get("userBase")
    if not isinstance(ub, dict):
        # userChangeOption is sequenced BEFORE userBase in the same batch, so on a
        # cold overlay this arrives first and has nothing to mirror into. Adopt
        # the master_config snapshot now instead of silently dropping the change.
        ub = _master_config().get("userBase")
        if not isinstance(ub, dict):
            return {"success": True}
        state["userBase"] = ub = json.loads(json.dumps(ub))
    options = ub.setdefault("options", {})
    if not isinstance(options, dict):
        options = ub["options"] = {}
    n = options.setdefault("notice", {})
    if not isinstance(n, dict):
        n = options["notice"] = {}
    n["other"] = bool(notice["other"])
    return {"success": True}


RESPONSE_HANDLERS["userChangeOption"] = _h_change_option


# ----------------------------------------------------------- quest / battle
#
# The encounter is built server side (see battle_quest.py): the client has no
# local notion of a stage or an enemy, QuestStartResponseDto carries all of it.
#
# The token returned by questStart is what /checkInterruptedData later validates
# and what questEnd must present, so it is stored per stage in the overlay.
QUEST_TOKENS: Dict[str, str] = {}

# What questEnd has to report back. The result screen builds its 3D character
# from QuestEndResponseDto.character, so the deck that actually fought is kept
# here between the two calls (an empty character[] there is the
# BattleResultDisplayBase NRE - see battle_quest.build_quest_end).
QUEST_DECKS: Dict[str, list] = {}


def _sync_battle_dresses(cfg, state, resp) -> int:
    """把当前队伍卡的卡面服装写进 userCharacter.battle_dresses。

    客户端战斗时穿的是 `userCharacter.characters[].battle_dresses`（角色级），
    `BattleCardDto.resource_ids` 只是模型资源列表 —— 实测换了 resource_ids
    但衣服不变，因为 battle_dresses 还是默认服。

    这里在 questStart 时按本次出战队伍改写 battle_dresses，客户端紧接着
    会拉一次 userCharacter，就拿到了本次卡面对应的服装。

    battle_dresses 是角色级，同角色在队伍里出现两次时只有第一张卡生效。
    """
    cards = {c.get("card_id"): c
             for c in ((cfg.get("card") or {}).get("data")) or []}
    dresses_tbl = {r.get("dress_id"): r.get("resource_id")
                   for r in ((cfg.get("dress") or {}).get("data")) or []}

    want = {}
    for d in (resp.get("deck_cards") or []):
        m = (d.get("main") or {})
        cid = m.get("card_id") or ""
        cm = cards.get(cid) or {}
        ch = cm.get("character_id") or ""
        ds = cm.get("dresses") or []
        if ch and ds and ch not in want:
            want[ch] = ds

    chars = (state.get("userCharacter") or {}).get("characters") or []
    changed = 0
    for r in chars:
        ch = r.get("character_id")
        if ch not in want:
            continue
        ds = [dict(x) for x in want[ch]]
        types = {x.get("dress_type") for x in ds}
        # 卡面通常没有 FACE；缺了就补角色默认，否则脸会消失
        for t, cands in (("FACE", ("{c}_face_01", "{c}_face_001")),
                         ("HAIR", ("{c}_hair_001", "{c}_hair_01"))):
            if t in types:
                continue
            for tpl in cands:
                did = tpl.format(c=ch)
                if did in dresses_tbl:
                    ds.append({"dress_type": t, "dress_id": did})
                    break
        if r.get("battle_dresses") != ds:
            r["battle_dresses"] = ds
            changed += 1
    return changed


def _player_deck_cards(cfg, state, deck_name: str = ""):
    """玩家当前编成（存档 userDeck）-> BattleDeckCardDto[]；拿不到返回 None。

    ★ 2026-10-24 用户反馈「战斗队伍和预选的队伍完全不一样」。
      questStart 原来只把 deck_name 往下传，真正下发的卡组是
      `battle_quest.pick_deck(cfg)` —— 服务端按 crc32 自己挑的一套，
      和玩家编成无关。这里把 `userDeck.deck[<name>].cards` 交给
      `battle_quest.deck_cards_from_user_deck` 转换。

      关掉这个行为的办法：让它返回 None（就退回旧的 pick_deck）。
    """
    import battle_quest
    ud = state.get("userDeck")
    if not isinstance(ud, dict):
        return None
    name = deck_name or ud.get("current") or "DECK1"
    for d in (ud.get("deck") or []):
        if not isinstance(d, dict) or d.get("deck_name") != name:
            continue
        # ★ 2026-11-22 用户规则：主线是 4 人队 / 16 卡位，没有第 5 格
        #   （选支援时客户端直接用支援覆盖 4 号位）。只取前 4 格。
        cards = (d.get("cards") or [])[:4]
        if not cards:
            return None
        uc = state.get("userCard") or {}
        uc_cards = uc.get("cards") if isinstance(uc, dict) else None
        out = battle_quest.deck_cards_from_user_deck(cfg, cards, uc_cards)
        if out:
            return out
        # ★ 2026-11-03：新号初始队只有 main、没有 sub。客户端 BattleDeckCardDto
        #   要求 sub 非空（空数组会还原成 null 然后崩），所以
        #   deck_cards_from_user_deck 会把这种格整格跳过 → out 为空 →
        #   战斗回退 pick_deck（默认队伍）。这里用玩家卡池里没编队的卡把
        #   sub 补上，保证教程战斗用的是玩家的四人队。
        return _deck_cards_with_fallback_subs(cfg, cards, uc_cards or [])
    return None


# ------------------------------------------------------------------ 塔 / 晓之圣域（userGroup）

GROUP_NAMES = ("GROUP1", "GROUP2", "GROUP3", "GROUP4", "GROUP5", "GROUP6")


def _group_name_from_deck(deck_name):
    """塔开战的 deck_name（DECK1..DECK10）-> userGroup 组名（GROUP1..GROUP6）。

    ★ 2026-11-22 实测：塔开战请求里 deck_name='DECK1'，而客户端保存编队用的是
      groupSet name='GROUP1'（存档 userGroup.GROUP1.TEAM1/TEAM2 共 8 张）。
      界面「队伍01」= DECK1 = GROUP1，1:1 对应。
    """
    digits = "".join(ch for ch in (deck_name or "") if ch.isdigit())
    try:
        n = int(digits or "1")
    except ValueError:
        n = 1
    if n < 1 or n > 6:
        n = 1
    return "GROUP%d" % n


def _group_slots(state, group_name):
    """userGroup.<组> 的 TEAM1 + TEAM2 的 front/back 卡位（4+4）。

    ★ 2026-11-22 用户规则：一组 = 2 个 TEAM，每 TEAM 4 人（2 前卫 2 后卫），
      TEAM1 打上半场、TEAM2 打下半场，顺序固定；TEAM3 不存在，不读。
      卡位形状与 userDeck 的 cards 相同（main/sub 都是对象），可直接交给
      battle_quest.deck_cards_from_user_deck。
    """
    g = ((state.get("userGroup") or {}).get(group_name)) or {}
    if not isinstance(g, dict):
        return []
    slots = []
    for tkey in ("TEAM1", "TEAM2"):
        t = g.get(tkey) or {}
        if not isinstance(t, dict):
            continue
        for fkey in ("front", "back"):
            for s in ((t.get(fkey) or {}).get("cards") or []):
                if isinstance(s, dict):
                    slots.append(s)
    return slots


def _is_tower_stage(cfg, stage_id):
    """该关卡是否属于虚拟塔（stage.is_tower_stage）。"""
    for s in ((cfg.get("stage") or {}).get("data") or []):
        if isinstance(s, dict) and s.get("stage_id") == stage_id:
            return bool(s.get("is_tower_stage"))
    return False


def _deck_cards_with_fallback_subs(cfg, slots, user_cards):
    """DECK 里 sub 为空的格，用玩家卡池里未编队的卡补 sub 后转 DTO。"""
    import battle_quest
    master = {c.get("card_id"): c for c in
              ((cfg.get("card") or {}).get("data") or []) if isinstance(c, dict)}
    by_ucid = {c.get("user_card_id"): c for c in user_cards if isinstance(c, dict)}
    used = set()
    for s in slots:
        if not isinstance(s, dict):
            continue
        m = (s.get("main") or {}).get("user_card_id")
        if m:
            used.add(m)
        for x in (s.get("sub") or []):
            if isinstance(x, dict) and x.get("user_card_id"):
                used.add(x["user_card_id"])
    pool = [c for c in user_cards
            if isinstance(c, dict) and c.get("user_card_id") not in used]
    out = []
    for s in slots:
        if not isinstance(s, dict):
            continue
        main = s.get("main") or {}
        muid = main.get("user_card_id") or ""
        if not muid:
            continue
        owned = by_ucid.get(muid) or {}
        cm = master.get(owned.get("card_id") or main.get("card_id") or "")
        if not cm:
            continue
        m = battle_quest._card_dto(
            owned, cm, int(owned.get("level") or 1),
            int(owned.get("phase") or 0), None)
        subs = []
        for x in (s.get("sub") or []):
            if not isinstance(x, dict):
                continue
            uid = x.get("user_card_id")
            o = by_ucid.get(uid) or {}
            mm = master.get(o.get("card_id") or x.get("card_id") or "")
            if mm:
                subs.append(battle_quest._card_dto(
                    o, mm, int(o.get("level") or 1),
                    int(o.get("phase") or 0), None))
        # ★ 2026-11-04 用户报「队伍没有和卡片对应」：6 张卡 = 4 main + 2 张
        #   未编队卡，池子只有 2 张，补满 4 格不够。改成每格至少 1 张 sub，
        #   池子循环使用（同一 user_card_id 可能出现在不同格的 sub 里）。
        #   先保证 4 格都能下发；如果客户端对这种重复报错，再退回加副本卡。
        if not subs and pool:
            c = pool[len(out) % len(pool)]
            mm = master.get(c.get("card_id") or "")
            if mm:
                subs.append(battle_quest._card_dto(
                    c, mm, int(c.get("level") or 1),
                    int(c.get("phase") or 0), None))
        if not subs:
            continue
        out.append({"main": m, "sub": subs, "skill_ai_id": "", "formation": 0})
    return out or None


def _build_supporter_dto(cfg, state, supporter_id=""):
    r"""战斗支援者卡（BattleDeckCardDto）—— 按 supporter_id 找对应玩家。

    ★★★ 2026-11-04 用户报「选了其他支援者游戏进不去」。

      原来这里**完全不看 supporter_id**，永远发玩家自己的卡。支援者列表
      里现在有 melo + 各玩家存档，选中别人时客户端预期的支援者和服务端
      下发的对不上（user_id / 卡都不同），战斗起不来。

      查找顺序：
        1) menu_handlers._SUPPORTER_BY_UID —— supporterList 刚扫过，命中即用
        2) 扫 D:\ag2severs\user_states\*.json，user_id == supporter_id 的那份
        3) 兜底：玩家自己的卡池（旧行为，保证不至于没有支援者）

      supporter_id 为空 -> 不支援（返回 None）。
    """
    import battle_quest

    if not supporter_id:
        return None

    master = {c.get("card_id"): c for c in
              ((cfg.get("card") or {}).get("data") or [])
              if isinstance(c, dict) and c.get("card_id")}
    # dress 表的 `type` 才是装配顺序：0=BODY / 1=HAIR / 2=FACE / 6=ACCE_*
    dress_by_id = {r.get("dress_id"): r
                   for r in ((cfg.get("dress") or {}).get("data")) or []
                   if isinstance(r, dict) and r.get("dress_id")}
    _DRESS_ORDER = {0: 0, 1: 1, 2: 2}

    # ★★★ 2026-11-04 客户端日志：支援者开战时
    #   NullReferenceException at BattleStartDataBuilder.CreateModelPartsData
    #   （dressIds 实际是 resource_ids，被当成 dress_id 查表）。
    #   玩家自己的卡之所以没事，是资源已下载走了 0x1883234 短路；别人的卡
    #   资源没下过就进死路。所以支援者的卡必须是玩家自己拥有的。
    _own_ids = {c.get("card_id") for c in
                ((state.get("userCard") or {}).get("cards") or [])
                if isinstance(c, dict) and c.get("card_id")}

    def _dress_ids_of(master_row):
        """按 body -> hair -> face -> 配饰 的顺序返回 dress_id。

        ★★★ 2026-11-05 用户报「支援者的模型错位」：卡 master 的 `dresses`
          数组顺序**不是**装配顺序。例如 mat_04_black_018 是
              [{"dress_type": "HAIR", "dress_id": "mat_hair_018"},
               {"dress_type": "BODY", "dress_id": "mat_04_black_018"}]
          直接照抄 -> 头发排在 body 位 -> 客户端按位置装配就错位。
          全表统计：1558 张有 dresses 的卡里 653 张（42%）第一件是 HAIR，
          150 张第一件是 ACCE_* 配饰。
          正确顺序看 **dress 表** 的 `type` 字段：0=BODY / 1=HAIR / 2=FACE。
          另外卡 master 里 1558/1558 张都**不带 FACE**，这里补角色默认脸
          {character_id}_face_01（dress 表里存在，type=2）。
        """
        rows = []
        for d in (master_row.get("dresses") or []):
            if not isinstance(d, dict):
                continue
            did = d.get("dress_id")
            if not did:
                continue
            _t = (dress_by_id.get(did) or {}).get("type")
            rows.append((_DRESS_ORDER.get(_t, 3), did))
        rows.sort(key=lambda x: x[0])
        ids = [did for _, did in rows]
        _ch = master_row.get("character_id") or ""

        def _types(xs):
            return [(dress_by_id.get(i) or {}).get("type") for i in xs]

        # 没有 BODY：卡自身的 card_id 往往就是那条 BODY 的 dress_id
        # （dress 表里 type=0）。hin_04_black_225 的 dresses 就是空数组。
        if 0 not in _types(ids):
            _own = master_row.get("card_id") or ""
            _cands = [_own]
            # ★ 03 系 19 张卡（miy_03_green_225 等）dresses 为空，card_id
            #   也不在 dress 表，但同名 04 版本在（miy_04_green_225）。
            #   和 battle_quest._card_parts 的 03->04 借衣规则保持一致。
            _p = _own.split("_")
            if len(_p) >= 4 and _p[1] == "03":
                _cands.append("%s_04_%s_%s" % (_p[0], _p[2], _p[3]))
            for _cand in _cands:
                if (dress_by_id.get(_cand) or {}).get("type") == 0:
                    ids.append(_cand)
                    break
        # 缺 HAIR / FACE 用角色默认补（和 _sync_battle_dresses 的候选一致）
        for _want, _cands in (
                (1, ("%s_hair_001" % _ch, "%s_hair_01" % _ch)),
                (2, ("%s_face_01" % _ch, "%s_face_001" % _ch))):
            if not _ch or _want in _types(ids):
                continue
            for _cand in _cands:
                if _cand in dress_by_id:
                    ids.append(_cand)
                    break
        # 补齐后按装配顺序重排：BODY -> HAIR -> FACE -> 配饰
        ids.sort(key=lambda i: _DRESS_ORDER.get(
            (dress_by_id.get(i) or {}).get("type"), 3))
        return ids

    def _fix_resource_ids(dto):
        """支援者的 resource_ids 必须填 **dress_id**，不是资源名。

        ★★★ 2026-11-04 第三轮日志：换成玩家自己的 tum_04_red_020
          （资源 100% 已下载）后仍然崩在同一处。反汇编 CreateModelPartsData
          0x18836EC 内部 0x1889F60：它把第 2 参数 `dressIds` 当 **dress_id**
          逐个查 dress 表（查不到就返回 null → NRE）。
          而 CreateCharacterData 传进去的正是 data.main.resource_ids
          （0x1883164 ldr [x8,#0x58] → 0x1883180 AddRange → 0x1883278）。
          我们 _card_parts 生成的是 `drs_xxx` / `chr_xxx_face_01` 资源名，
          不是 dress_id → 必然查不到。
          玩家自己的卡之所以没事，是它们不走这个分支，resource_ids 只被当成
          资源名用；支援者恒定走 dressIds 分支，所以必须是 dress_id。
          这里给 supportter 的 main/sub 都换回卡面的 dress_id 列表。
        """
        m = dto.get("main") or {}
        mrow = master.get(m.get("card_id")) or {}
        ids = _dress_ids_of(mrow)
        if not ids:
            # 卡面没有 dress 时退回角色默认服（至少让 CreateModelPartsData 有输入）
            ch = mrow.get("character_id") or ""
            ids = [f"{m.get('card_id')}"] if m.get("card_id") else []
        m["resource_ids"] = ids
        for s in (dto.get("sub") or []):
            srow = master.get(s.get("card_id")) or {}
            sids = _dress_ids_of(srow)
            if not sids:
                sids = [s.get("card_id")] if s.get("card_id") else []
            s["resource_ids"] = sids
        return dto

    def _from_state(st):
        """从一份存档取「第一个 main+sub 都齐的格子」-> BattleDeckCardDto。"""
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
                main_ref = slot.get("main") or {}
                m_owned = by_ucid.get(main_ref.get("user_card_id")) or {}
                m_cid = main_ref.get("card_id") or m_owned.get("card_id")
                m_master = master.get(m_cid)
                if not m_master:
                    continue
                subs = []
                for s in (slot.get("sub") or []):
                    if not isinstance(s, dict):
                        continue
                    s_owned = by_ucid.get(s.get("user_card_id")) or {}
                    s_cid = s.get("card_id") or s_owned.get("card_id")
                    s_master = master.get(s_cid)
                    if not s_master:
                        continue
                    subs.append(battle_quest._card_dto(
                        s_owned, s_master,
                        int(s_owned.get("level") or 1),
                        int(s_owned.get("phase") or 0), None))
                if not subs:
                    continue
                # ★ 2026-11-04：支援者 UI 的 sub 槽是 prefab 固定数量
                #   （BattleSupporterRealCell.subThumbParents）；多给会
                #   ArgumentOutOfRangeException（0x173F344 UpdateSub）。
                #   存档标准编成格是 1 main + 2 sub，统一裁到 2。
                return _fix_resource_ids(battle_quest._deck_card_dto(
                    m_owned, m_master,
                    int(m_owned.get("level") or 1),
                    int(m_owned.get("phase") or 0), subs[:3]))
        return None

    # 1) supporterList 刚扫过的缓存：支援者是**其他玩家贡献的替补队伍**，
    #    主队全灭后顶上去，所以这里要按 supporter_id 取那一方的编成格。
    try:
        import menu_handlers as _mh
        _cached = getattr(_mh, "_SUPPORTER_BY_UID", None) or {}
        _dto = _cached.get(supporter_id)
        if _dto:
            return _dto
    except Exception:
        pass

    # 1.5) 教程 melo：缓存未命中（服务端刚重启、客户端跳过列表直接开战）
    #      时扫描所有玩家存档，取「质量最高的第一格」—— 和 supporterList
    #      的 melo 选择规则一致。melo 的 skill3 是全体攻击，教程 .19 收尾靠它。
    if supporter_id == "melo":
        import glob as _glob, os as _os
        _best, _bestq = None, (-1, -1)
        for _p in _glob.glob(_os.path.join(STATE_DIR, "*.json")):
            _fn = _os.path.basename(_p)
            if ".bak" in _fn or ".before" in _fn or _fn.startswith("."):
                continue
            try:
                _st = json.load(open(_p, encoding="utf-8"))
            except Exception:
                continue
            _dto = _from_state(_st)
            if not _dto:
                continue
            _cid = (_dto.get("main") or {}).get("card_id") or ""
            _row = master.get(_cid) or {}
            _q = (int(_row.get("rarity") or 0),
                  int((_dto.get("main") or {}).get("level") or 0))
            if _q > _bestq:
                _bestq, _best = _q, _dto
        if _best:
            try:
                import menu_handlers as _mh3
                if not isinstance(getattr(_mh3, "_SUPPORTER_BY_UID", None), dict):
                    _mh3._SUPPORTER_BY_UID = {}
                _mh3._SUPPORTER_BY_UID["melo"] = _best
            except Exception:
                pass
            return _best

    # 2) 缓存未命中（服务端刚重启、客户端跳过列表直接开战）→ 扫存档
    try:
        import os as _os
        import glob as _glob
        import json as _json
        _my_uid = str((state.get("userBase") or {}).get("user_id") or "")
        if supporter_id != _my_uid:
            for _p in _glob.glob(_os.path.join(STATE_DIR, "*.json")):
                _fn = _os.path.basename(_p)
                if ".bak" in _fn or ".before" in _fn or _fn.startswith("."):
                    continue
                try:
                    with open(_p, "r", encoding="utf-8") as _f:
                        _st = _json.load(_f)
                except Exception:
                    continue
                _ub = _st.get("userBase") or {}
                if str(_ub.get("user_id") or _ub.get("userId") or "") != supporter_id:
                    continue
                _dto = _from_state(_st)
                if _dto:
                    try:
                        import menu_handlers as _mh2
                        if not isinstance(getattr(_mh2, "_SUPPORTER_BY_UID", None),
                                          dict):
                            _mh2._SUPPORTER_BY_UID = {}
                        _mh2._SUPPORTER_BY_UID[supporter_id] = _dto
                    except Exception:
                        pass
                    return _dto
    except Exception as _exc:
        print("[supporter] questStart 扫存档失败: %r" % (_exc,), flush=True)

    # 3) 兜底：玩家自己的编成格
    _self = _from_state(state)
    if _self:
        return _self

    # 4) 最后兜底：玩家自己的卡池（旧行为）
    cards = [c for c in ((state.get("userCard") or {}).get("cards") or [])
             if isinstance(c, dict) and c.get("card_id")]
    if not cards:
        return None
    main = cards[0]
    cm = master.get(main.get("card_id"))
    if not cm:
        return None
    subs = []
    for c in cards[1:4]:          # 同上：支援者 sub 试 3 张
        m = master.get(c.get("card_id"))
        if not m:
            continue
        subs.append(battle_quest._card_dto(
            c, m, int(c.get("level") or 1), int(c.get("phase") or 0), None))
    if not subs:
        return None
    return _fix_resource_ids(battle_quest._deck_card_dto(
        main, cm, int(main.get("level") or 1), int(main.get("phase") or 0), subs))


# --------------------------------------------------------------- 体力 / BP 消耗
# ★ 2026-11-20 用户拍板「B：先做体力/BP 消耗」。
#
#   在此之前服务端从不扣体力：questStart 照常下发关卡，userBase.stamina 永远
#   停在 999，客户端 HUD 也就一直是满的（用户实测「打关后 stamina 仍 999」）。
#
#   扣在 questStart（开战即消耗），不是 questEnd（结算才扣）：
#     - 官方语义就是开战即扣，中途退出不返还；
#     - questEnd 可能因为客户端崩溃/断线永远不来，扣了不结算就白扣。
#   stage 主数据 6488 行里 5527 行带 stamina 字段（教程关 n_000_btl_001 是 0），
#   缺失时按 mode.stamina 兜底；两者都没有就不扣。

def _stage_stamina_cost(cfg, stage_id):
    """该关卡单次体力消耗（stage.stamina，缺失时 mode.stamina）。"""
    for s in ((cfg.get("stage") or {}).get("data") or []):
        if isinstance(s, dict) and s.get("stage_id") == stage_id:
            cost = s.get("stamina")
            if cost is None:
                cost = (s.get("mode") or {}).get("stamina")
            try:
                return max(0, int(cost or 0))
            except (TypeError, ValueError):
                return 0
    return 0


def _charge_quest_stamina(cfg, state, stage_id, times=1):
    """questStart 扣体力 = stage.stamina × times，返回 (扣除量, 剩余)。

    体力不足时扣到 0 为止 —— 客户端自己会在体力不够时拦下出征，服务端
    不拒绝请求，避免把玩家卡在出征界面。
    """
    try:
        times = max(1, int(times or 1))
    except (TypeError, ValueError):
        times = 1
    cost = _stage_stamina_cost(cfg, stage_id) * times
    if cost <= 0:
        return 0, None
    ub = state.get("userBase")
    if not isinstance(ub, dict):
        ub = {}
        state["userBase"] = ub
    st = ub.get("stamina")
    if not isinstance(st, dict):
        st = {"current": 0, "max": 999, "min": 0,
              "last_decreased": 0, "last_recovered": 0}
        ub["stamina"] = st
    before = int(st.get("current") or 0)
    after = max(0, before - cost)
    st["current"] = after
    st["last_decreased"] = int(time.time() * 1000)
    print("[battle] questStart 扣体力 %d -> %d/%d (关卡 %s × %d)"
          % (cost, after, int(st.get("max") or 999), stage_id, times), flush=True)
    return cost, after


def _h_quest_start(state, data):
    import battle_quest
    cfg = _master_config()
    stage_id = (data or {}).get("stage_id") or ""
    deck_name = (data or {}).get("deck_name") or ""
    supporter_id = (data or {}).get("supporter_id") or ""
    # ★ 2026-11-22 用户澄清：**塔也读普通四人队（userDeck）**，
    #   不是 userGroup。userGroup 的双队是晓之圣域在用。
    player_deck = _player_deck_cards(cfg, state, deck_name)
    # ★★★ 2026-11-05 用户指出「技能完全和描述对不上，第一技能没有 6 回合，
    #   技能你乱装载的」—— 之前这里把教程关 1、2 号位的 skill2/skill3
    #   都指向 skill1，导致三个技能槽显示同一个技能、描述对不上。
    #   已整段删除：**不再改动客户端下发的技能槽**，skill1/2/3 保持存档/卡面原样。
    resp = battle_quest.build_quest_start(
        cfg, stage_id,
        deck_name=deck_name,
        supporter_id=supporter_id,
        times=int((data or {}).get("times") or 1),
        deck_cards=player_deck,
    )
    if resp is None:
        print(f"[battle] questStart 找不到关卡 {stage_id!r}，返回空", flush=True)
        return {}
    # ★ 2026-11-20 用户拍板 B：开战即扣体力（stage.stamina × times）。
    #   放在 resp 构建成功之后 —— 找不到关卡时不扣。
    _charge_quest_stamina(cfg, state, stage_id,
                          int((data or {}).get("times") or 1))
    # ★★★ 2026-11-05 用户要求「教程关卡 melo 排第一位，其他屏蔽掉」：
    #   supporterList 的 is_tutorial_bot 分支已经只返回 melo；
    #   这里再兜一层 —— 教程关不管客户端传什么 supporter_id，
    #   都用自己的 uid 取 melo 那一格（melo 的 skill3 是全体攻击，
    #   4 号位阵亡顶上来后还能用全屏技收尾，不会卡教程 .19）。
    _sup_id = supporter_id
    if str(stage_id) == "n_000_btl_001":
        # 教程关支援者固定 melo：supporterList 的 is_tutorial_bot 分支
        # 返回的 user_id 就是 "melo"，缓存也按这个 key 存了一份。
        _sup_id = "melo"
    if _sup_id:
        sup = _build_supporter_dto(cfg, state, _sup_id)
        if sup:
            resp["supporter"] = sup
            print(f"[battle] questStart 下发支援者 {_sup_id!r} -> "
                  f"{(sup.get('main') or {}).get('card_id')}", flush=True)
    # ★★★ 2026-10-24 用户确认：恢复 battle_dresses 同步。
    #
    #   10-21 写在这里的「只走服务端映射（resource_ids），不要再改写
    #   battle_dresses」是**错的**，实测被推翻：
    #
    #   反汇编 CreateBattleCharacterReferenceData @0x1880F8C 的签名是
    #       (int characterIndex, CardInfo card, CharacterInfo character,
    #        SortedDictionary<DressType,string> userDresses,
    #        IEnumerable<string> resourceIds)
    #   userDresses 来自存档 userCharacter.characters[].battle_dresses，
    #   resourceIds 才是我们下发的 BattleCardDto.resource_ids。
    #   _sync_battle_dresses 的 docstring 早就记着实测结论：
    #   「换了 resource_ids 但衣服不变，因为 battle_dresses 还是默认服」。
    #
    #   实测 23078RKD5C 的存档：队伍里 5 个角色
    #     tum/wak/sio/yui/ren 的 battle_dresses 与卡面 5/5 全不一致。
    #
    #   state 的落盘由 /api 派发统一处理（questStart 在 RESPONSE_HANDLERS
    #   里，命中即 state_dirty=True），这里不需要额外 _save_state()。
    _dress_n = _sync_battle_dresses(cfg, state, resp)
    if _dress_n:
        print(f"[battle] questStart 同步 battle_dresses: {_dress_n} 个角色", flush=True)
    QUEST_TOKENS[resp["stage_id"]] = resp["token"]
    state.setdefault("_quest_tokens", {})[resp["stage_id"]] = resp["token"]
    deck = [{"main": {"user_card_id": (d.get("main") or {}).get("user_card_id") or "",
                      "card_id": (d.get("main") or {}).get("card_id") or ""}}
            for d in (resp.get("deck_cards") or [])]
    # ★★★ 2026-11-21 用户要求：调用数组封闭 —— 卡组按 **token** 存。
    #   以前按 stage_id 存，两个玩家同时打同一关卡会互相覆盖，
    #   结算页拿到的可能是别人的卡组。stage_id 只用于中断恢复（QUEST_TOKENS）。
    QUEST_DECKS[resp["token"]] = deck
    state.setdefault("_quest_decks", {})[resp["stage_id"]] = deck
    total = sum(len(w["enemies"]) for w in resp["waves"])
    # ★ 2026-11-04 用户报「选择的卡面不会进入战斗」——把实际用的队伍名
    #   和四格主卡打出来，才能判断是 deck_name 没匹配上（回退 pick_deck）
    #   还是客户端根本没把选择传过来。
    _used_deck = deck_name
    _mains = [((d.get("main") or {}).get("card_id") or "")
              for d in (resp.get("deck_cards") or [])]
    print(f"[battle] questStart {resp['stage_id']}  token={resp['token']}  "
          f"波次={len(resp['waves'])}  敌人={total}  卡组={len(resp['deck_cards'])}  "
          f"deck_name={_used_deck!r}  主卡={_mains}", flush=True)
    return resp


def _deck_for(cfg, state, stage_id: str, token: str = "") -> list:
    """The deck that fought `stage_id`, for QuestEndResponseDto.card/character.

    Prefers what questStart recorded. Falls back to recomputing it: when the
    server is restarted between the two calls, both QUEST_DECKS and the state
    entry are gone, and an empty deck here makes the result screen throw
    (BattleResultDisplayBase._SetupCharacterModel>d__40 -- see
    battle_quest.build_quest_end). pick_deck is deterministic, keying off
    zlib.crc32 rather than the per-process salted hash(), so the recomputed
    deck is the same one that actually fought.

    ★ 2026-11-21：进程内卡组按 **token** 查（调用级封闭），不再用 stage_id
      —— 同一关卡两个玩家同时打时不会互相覆盖。
    """
    import battle_quest
    deck = ((QUEST_DECKS.get(token) if token else None)
            or (state.get("_quest_decks") or {}).get(stage_id))
    if deck:
        return deck
    return [{"main": {"user_card_id": (d.get("main") or {}).get("user_card_id") or "",
                      "card_id": (d.get("main") or {}).get("card_id") or ""}}
            for d in battle_quest.pick_deck(cfg)]


def _add_quartz(state, amount):
    """宝石入库（earned 渠道），三个平台镜像同步。"""
    try:
        amount = int(amount)
    except (TypeError, ValueError):
        return
    if amount <= 0:
        return
    uq = state.get("userQuartz")
    if not isinstance(uq, dict):
        uq = {"paid": 0, "earned": 0}
        state["userQuartz"] = uq
    uq["earned"] = int(uq.get("earned") or 0) + amount
    allq = state.get("userQuartzAll")
    if isinstance(allq, dict):
        for v in allq.values():
            if isinstance(v, dict):
                v["earned"] = int(v.get("earned") or 0) + amount


def _grant_reward(state, reward):
    """把 RewardDto 里能落库的类型写进存档，返回 {资产: 数量} 摘要。

    2026-11-19 虚拟塔首通奖励：官方塔每层 first_time_rewards 是
    quartz / item / exchange_material 三类（见 vtc2_btl_001..011）。
    item 写 state.itemList（客户端背包 itemList 直接读它）；
    塔券 exchange_material 先存 state.userExchangeMaterial（兑换所后续接入）。
    """
    if not isinstance(reward, dict):
        return {}
    normal = reward.get("normal") or {}
    got = {}

    for q in (normal.get("quartz") or []):
        if not isinstance(q, dict):
            continue
        amt = int(q.get("quantity") or 0)
        if amt > 0:
            _add_quartz(state, amt)
            got["quartz"] = got.get("quartz", 0) + amt

    items = normal.get("item") or []
    if items:
        node = state.get("itemList")
        if not isinstance(node, dict):
            node = {"list": []}
            state["itemList"] = node
        arr = node.get("list")
        if not isinstance(arr, list):
            arr = []
            node["list"] = arr
        by_id = {}
        for e in arr:
            if isinstance(e, dict) and e.get("item_id"):
                by_id[e["item_id"]] = e
        for it in items:
            if not isinstance(it, dict):
                continue
            iid = it.get("item_id") or ""
            qty = int(it.get("quantity") or it.get("max") or 0)
            if not iid or qty <= 0:
                continue
            if iid in by_id:
                row = by_id[iid]
                row["quantity"] = int(row.get("quantity") or 0) + qty
            else:
                row = {"item_id": iid, "quantity": qty}
                arr.append(row)
                by_id[iid] = row
            got[iid] = got.get(iid, 0) + qty

    ems = normal.get("exchange_material") or []
    if ems:
        node = state.get("userExchangeMaterial")
        if not isinstance(node, dict):
            node = {}
            state["userExchangeMaterial"] = node
        for em in ems:
            if not isinstance(em, dict):
                continue
            mid = em.get("exchange_material_id") or ""
            qty = int(em.get("quantity") or em.get("max") or 0)
            if not mid or qty <= 0:
                continue
            node[mid] = int(node.get(mid) or 0) + qty
            got[mid] = got.get(mid, 0) + qty
    return got


def _h_quest_end(state, data):
    import battle_quest
    cfg = _master_config()
    data = data or {}
    stage_id = data.get("stage_id") or ""
    token = data.get("token") or ""

    known = (state.get("_quest_tokens") or {}).get(stage_id) or QUEST_TOKENS.get(stage_id)
    if known and token and token != known:
        # A mismatch means the client is reporting a battle this server did not
        # hand out. Log it and settle anyway - refusing would strand the player
        # on the result screen, and nothing here is competitive.
        print(f"[battle] questEnd token 不匹配 {stage_id}: 收到 {token!r} 期望 {known!r}",
              flush=True)

    resp = battle_quest.build_quest_end(
        cfg, stage_id, token,
        waves=data.get("waves") or [],
        max_damage=int(data.get("max_damage") or 0),
        average_damage=int(data.get("average_damage") or 0),
        battle_turn=int(data.get("battle_turn") or 0),
        max_boss_damage=int(data.get("max_boss_damage") or 0),
        total_damage=int(data.get("total_damage") or 0),
        # the deck questStart fielded -- the result screen needs it to pick a
        # character, see QUEST_DECKS
        deck_cards=_deck_for(cfg, state, stage_id, token),
        # ★ 2026-11-03：胜负判定。QuestEndRequest.player_remain_hp_list 是
        #   每个出战角色的剩余 HP，全部 <= 0 判 LOSE。以前没传，服务端写死 WIN。
        player_remain_hp_list=data.get("player_remain_hp_list") or [],
    )
    (state.get("_quest_tokens") or {}).pop(stage_id, None)
    (state.get("_quest_decks") or {}).pop(stage_id, None)
    QUEST_TOKENS.pop(stage_id, None)
    # ★ 2026-11-21：卡组按 token 存（调用级封闭），清理也用 token。
    if token:
        QUEST_DECKS.pop(token, None)
    print(f"[battle] questEnd {stage_id}  击破={resp.get('enemy_count')}  "
          f"伤害={resp.get('max_damage')}  回合={resp.get('battle_turn')}", flush=True)

    # ★★★ 2026-11-19 虚拟塔成绩（TowerResultWindow）：
    #   塔成绩窗口读 QuestEndResponseDto：
    #       score(0x74) → FLOOR SCORE
    #       stage_grade(0x84) → GRADE
    #       before_data(0x90) / before_stage_grade(0x88) → 最佳分数
    #   客户端上报的 total_damage 一直是 0（伤害在 max_damage 里），
    #   以前 score 取 total_damage ⇒ 窗口永远是 0pt。
    #   塔分数按「最大伤害 + 最大 BOSS 伤害 × 10」计（官方公式未知，
    #   这条与界面语义一致且稳定递增）；成绩窗口的行动次数读
    #   battle_turn，最大伤害读 max_boss_damage。
    _is_tower_stage = False
    _stage_row = None
    try:
        for _s in ((cfg.get("stage") or {}).get("data") or []):
            if isinstance(_s, dict) and _s.get("stage_id") == stage_id:
                _stage_row = _s
                _is_tower_stage = bool(_s.get("is_tower_stage"))
                break
    except Exception:
        _is_tower_stage = False
    _tower_score = (int(data.get("max_damage") or 0)
                    + int(data.get("max_boss_damage") or 0) * 10)
    if _is_tower_stage:
        _old_row = None
        for _x in ((state.get("userStage") or {}).get("stages") or []):
            if isinstance(_x, dict) and _x.get("stage_id") == stage_id:
                _old_row = _x
                break
        _old_score = int((_old_row or {}).get("score") or 0)
        _old_grade = int((_old_row or {}).get("grade") or 0)
        _old_dmg = int((_old_row or {}).get("total_damage") or 0)
        _old_boss = int((_old_row or {}).get("max_boss_damage") or 0)
        _old_hp = int((_old_row or {}).get("remain_hp_percentage") or 100)
        resp["score"] = _tower_score
        resp["stage_grade"] = 0          # QuestStageGrade.SSS
        resp["before_stage_grade"] = _old_grade
        resp["before_data"] = {
            "score": _old_score,
            "grade": _old_grade,
            "total_damage": _old_dmg,
            "max_boss_damage": _old_boss,
            "remain_hp_percentage": _old_hp,
        }
        print("[battle] 塔成绩 %s 本次=%dpt 最佳=%dpt 回合=%s"
              % (stage_id, _tower_score, _old_score,
                 data.get("battle_turn")), flush=True)
        # ★ 2026-11-19 首通奖励：官方塔每层 first_time_rewards（水/塔券/道具）。
        #   首次通关（userStage 里还没有这条，或 count==0）且 WIN 时发放，
        #   同时塞进 questEnd 响应的 first_time_rewards → 结算界面「获得宝箱」。
        _first_clear = (not _old_row) or int((_old_row or {}).get("count") or 0) == 0
        if _first_clear and int(resp.get("status") or 0) == 0:
            _ftr = (_stage_row or {}).get("first_time_rewards")
            if isinstance(_ftr, dict):
                resp["first_time_rewards"] = _ftr
                try:
                    _got = _grant_reward(state, _ftr)
                    print("[battle] 塔首通奖励 %s -> %s" % (stage_id, _got),
                          flush=True)
                except Exception as _exc:
                    print("[battle] 塔首通奖励入库失败: %r" % (_exc,), flush=True)
        # ★ 2026-11-19 结算「获得宝箱」12 格：客户端读的只有
        #   QuestEndResponseDto.enemy_rewards（反汇编：QuestResultDisplay
        #   ExecuteUserResult -> BattleUserResultContentBase.ExecuteShowItem
        #   -> RewardHelper.Divide，每个 normal 数组元素占一格，最多 12）。
        #   以前 build_quest_end 的 _reward() 把 normal 全清空 ⇒ 永远 12 个空格。
        #   塔层通关固定给 1 张 tower 券（towerticket-01，master 里存在的 ID，
        #   避免 GetItemInfo 空引用），同时真实入库。
        if int(resp.get("status") or 0) == 0:
            _drop = {"normal": {
                "exchange_material": [{
                    "exchange_material_id": "towerticket-01",
                    "quantity": 1, "min": 1, "max": 1, "probability": 1,
                }],
            }, "intimacy": [], "training": []}
            # 保留 _reward() 已填的 luna/user_exp（露娜栏仍用 luna_rewards）
            try:
                _base = resp.get("enemy_rewards") or {}
                _bn = _base.get("normal")
                if isinstance(_bn, dict):
                    _bn["exchange_material"] = _drop["normal"]["exchange_material"]
                    resp["enemy_rewards"] = _base
                else:
                    resp["enemy_rewards"] = _drop
                _got = _grant_reward(state, _drop)
                print("[battle] 塔掉落 %s -> %s" % (stage_id, _got), flush=True)
            except Exception as _exc:
                print("[battle] 塔掉落入库失败: %r" % (_exc,), flush=True)

    # ★★★ 2026-11-04 用户报「boss 战通关了打不了」。
    #   根因：questEnd 只回奖励，**从来没有把通关写回 userStage**。客户端下次
    #   拿到的 userStage 还是旧的，下一关 conditions.stage_cleared 不满足，
    #   所以关卡一直锁着 —— 看起来就是「通关了但打不了」。
    #   这里在 WIN 时补一条 stages 记录（已有就更新），字段结构照抄存档里的真记录。
    #   失败 / 认输（status=1）不写，避免把没打过的关卡标成已通。
    try:
        if int(resp.get("status") or 0) == 0 and stage_id:
            us = state.get("userStage")
            if not isinstance(us, dict):
                us = {"stages": []}
                state["userStage"] = us
            arr = us.get("stages")
            if not isinstance(arr, list):
                arr = []
                us["stages"] = arr
            now_ms = int(time.time() * 1000)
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
            _t = row.get("time")
            if not isinstance(_t, dict):
                _t = {"create": now_ms}
                row["time"] = _t
            _t["update"] = now_ms
            _t["complete"] = now_ms
            row["count"] = int(row.get("count") or 0) + 1
            for _k, _v in (("score", "max_damage"),
                           ("total_damage", "total_damage"),
                           ("max_boss_damage", "max_boss_damage")):
                _nv = int(data.get(_v) or 0)
                if _nv > int(row.get(_k) or 0):
                    row[_k] = _nv
            # 塔：score 记塔分数（最大伤害 + BOSS 伤害×10），供
            # towerGetByTowerId 的 total_score 与楼层最佳分使用
            if _is_tower_stage:
                if _tower_score > int(row.get("score") or 0):
                    row["score"] = _tower_score
                row["grade"] = 0
            _tn = int(data.get("battle_turn") or 0)
            if _tn > 0:
                row["turn"] = _tn
            print("[battle] userStage 写入 %s 通关（第 %d 次）"
                  % (stage_id, row["count"]), flush=True)
    except Exception as _exc:
        print("[battle] userStage 写入失败: %r" % (_exc,), flush=True)

    return resp


RESPONSE_HANDLERS["questStart"] = _h_quest_start
RESPONSE_HANDLERS["questEnd"] = _h_quest_end


def _h_quest_get_grade_rewards_list(state, data):
    """QuestGetGradeRewardsListResponseDto / dump.cs:449885。

    ★ 2026-11-19 虚拟塔「奖励」页：客户端 TowerRewardContent 打开时会请求
    questGetGradeRewardsList 取「评级奖励」（GRADE → RewardDto 列表）。
    以前没人注册 → 通用兜底返回裸 {}，客户端拿不到 list 字段，
    整个奖励页变成**空白且返回键/底部导航全部失效**（实测卡死）。
    这里至少给出正确形状 `{"list": [...]}`；塔层没有配置评级奖励时
    返回空列表，页面照常显示页签与返回按钮。
    """
    cfg = _master_config()
    stages = {s.get("stage_id"): s
              for s in ((cfg.get("stage") or {}).get("data")) or []
              if isinstance(s, dict)}
    out = []
    # 塔关卡的评级奖励如果 master 里有 grade_reward_list 就透传；
    # 现在 vtc_1 是空骨架，返回空 list 即可。
    for sid, s in stages.items():
        if not str(sid).startswith("vtc_1_"):
            continue
        grl = s.get("grade_reward_list")
        if isinstance(grl, list) and grl:
            out.append({"stage_id": sid, "grade_reward_list": grl})
    return {"list": out}


RESPONSE_HANDLERS["questGetGradeRewardsList"] = _h_quest_get_grade_rewards_list


# 客户端 GameEnum.Attribute：RED=0 BLUE=1 GREEN=2 BLACK=3 WHITE=4 MIX=5 ULTIMA=6
_ATTR_BY_NAME = {"RED": 0, "BLUE": 1, "GREEN": 2, "BLACK": 3,
                 "WHITE": 4, "MIX": 5, "ULTIMA": 6}


def _h_stageranking_get_info(state, data):
    """StagerankingGetInfoResponseDto / dump.cs:455662。

    ★ 2026-11-19 虚拟塔楼层「信息」按钮：客户端请求 stagerankingGetInfo，
    以前没人注册 → 返回裸 {} → 弹窗**全屏空白且返回键失效**（实测）。
    这里给出完整结构：玩家成绩 + 关卡名 + Boss（属性/技能）。
    Boss 数据取自官方塔 questStart 模板（stage_override/vtc2_btl_*.json）
    最后一波里 is_boss 的敌人；技能名/图标来自模板的 enemy_skills。
    """
    import battle_quest as bq
    cfg = _master_config()
    data = data or {}
    stage_id = str(data.get("stage_id") or "")
    stage = None
    try:
        for s in ((cfg.get("stage") or {}).get("data") or []):
            if isinstance(s, dict) and s.get("stage_id") == stage_id:
                stage = s
                break
    except Exception:
        stage = None
    row = None
    for x in ((state.get("userStage") or {}).get("stages") or []):
        if isinstance(x, dict) and x.get("stage_id") == stage_id:
            row = x
            break

    boss = None
    boss_skills = []
    try:
        ov = bq._load_override(stage_id)
    except Exception:
        ov = None
    if isinstance(ov, dict):
        waves = ov.get("waves") or []
        enemies = ((waves[-1] or {}).get("enemies") if waves else []) or []
        be = None
        for e in enemies:
            if isinstance(e, dict) and e.get("is_boss"):
                be = e
                break
        if be is None and enemies:
            be = enemies[-1]
        if isinstance(be, dict):
            attr = _ATTR_BY_NAME.get(str(be.get("attribute") or "").upper(), 4)
            skills = {s.get("enemy_skill_wrapper_id"): s
                      for s in (ov.get("enemy_skills") or [])
                      if isinstance(s, dict)}
            for wid in (be.get("skill_wrapper_ids") or []):
                sk = skills.get(wid)
                if not isinstance(sk, dict):
                    continue
                boss_skills.append({
                    "icon_resource_id": sk.get("icon_resource_id") or "",
                    "description": sk.get("description") or "",
                    "name": sk.get("name") or "",
                    "is_forced": False,
                })
            # ★ 2026-11-19 信息窗口白屏根因（logcat 实测）：
            #   TowerFloorInfoContent.SetupMasteringInfo ->
            #   MeloResourceDefine.Image.GetCardIcon(resource_icon) ->
            #   String.Substring 越界 ArgumentOutOfRangeException。
            #   GetCardIcon 要求「卡片 ID」格式（如 koh_04_red_074），
            #   之前给敌人 model 名（vtc_air_..._g3_b）长度/格式不符直接抛异常，
            #   整个 SetupStart 协程中断 → 全屏空白 + 返回键失效。
            #   先用一个 master 里真实存在的卡 ID 兜底，窗口即可正常渲染。
            boss = {
                "attribute": attr,
                "name": be.get("name") or "",
                "resource_icon": "koh_04_red_074",
                "week_attribute": attr,
                "weak_attributes": [],
                "skill_icon_resource_id_list":
                    [s.get("icon_resource_id") or "" for s in boss_skills],
                "valid_inherence_list": [],
                "use_state_abnormal_list": [],
                "weak_weapon_types": [],
                "down_count": 0,
                "down_turns": [],
            }
    return {
        "score": int((row or {}).get("score") or 0),
        "remain_hp_percentage": int((row or {}).get("remain_hp_percentage") or 100),
        "max_boss_damage": int((row or {}).get("max_boss_damage") or 0),
        "turn": int((row or {}).get("turn") or 0),
        "total_damage": int((row or {}).get("total_damage") or 0),
        "grade": int((row or {}).get("grade") or 0),
        "power": 0,
        "defense_point": int((row or {}).get("defense_point") or 0),
        "top_list": [],
        "latest_list": [],
        "league_top_list": [],
        "stage_info": {
            "stage_name": ((stage or {}).get("name") or stage_id),
            "boss": boss,
            "boss_skill_list": boss_skills,
            "skill_card_list": [],
            "grade_reward_list": [],
        },
    }


RESPONSE_HANDLERS["stagerankingGetInfo"] = _h_stageranking_get_info


# ---------------------------------------------------------------- account writes
#
# The calls the client uses to WRITE account state. Until they are handled the
# server answers `{}`, and the client reads that as a failure - HonorSet and
# FavoriteSet responses are literally `{ public bool success; }`, and the
# callback returns that bool - so the change is silently dropped. That is the
# "操作不生效、服务端存档不变" the player reports.
#
# Each one's request/response shape is from dump.cs (cited inline) and the
# request bodies are visible in logs/requests.jsonl.

def _load_foreign_state(save_key: str) -> dict:
    """只读加载**别人**的存档（联机查资料用）。

    刻意不进 _STATES、不 seed、不落盘：
      · 进了 _STATES 就会和那个设备自己的 slot 抢同一个对象
        （_slot() 按 key 复用），两个请求线程会互相覆盖 —— 丢档级别的坑
      · seed 更不行：给一个只是被查询的 id 凭空建一份 4.4 MB 存档

    读失败一律返回 {}，调用方按「资料不存在」处理。
    """
    path = state_path(save_key)
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _profile_target_state(state: dict, data) -> dict:
    """profileGet 要看谁的资料 —— 自己，还是 user_id 指定的别人。

    ProfileGetRequest 带 _user_id（dump.cs:480395），客户端用它打开
    OtherProfileWindow（别人的资料窗口，带好友状态/最后登录）。
    服务端原来完全忽略这个字段，永远回自己的资料。

    这里只负责把「该看谁」解析成一份 state；组装响应的逻辑两边共用，
    免得改一处漏一处。解析不出来就退回自己的资料 —— 宁可显示自己，
    也不要给客户端一份空白。
    """
    want = (data or {}).get("user_id") if isinstance(data, dict) else ""
    if not isinstance(want, str) or not want:
        return state
    try:
        my_uid = (_user_base(state) or {}).get("user_id") or ""
    except Exception:
        my_uid = ""
    if want == my_uid:
        return state                       # 就是自己
    save_key = user_index.lookup(want)
    if not save_key:
        # ★ 不能返回 {} —— _user_base({}) 会从模板克隆一份塞进去，
        #   于是「查一个不存在的 user_id」会凭空冒出一个叫キャプテン的假人。
        #   退回自己的资料：这和改动前的行为一致（那时压根不看 user_id），
        #   至少不会把假数据当真数据显示出去。真机上查不到只可能出现在
        #   索引还没建好的窗口期，日志里留痕。
        print(f"[profile] user_id={want[:12]}... 索引里没有，退回本人资料", flush=True)
        return state
    foreign = _load_foreign_state(save_key)
    if not foreign:
        print(f"[profile] 存档 {save_key} 读不出来，退回本人资料", flush=True)
        return state
    return foreign


def _user_base(state: dict) -> dict:
    """userBase out of the overlay, cloned from the config on first write.

    The overlay only owns keys that start with `user`, so once this seeds
    `userBase` the copy here shadows master_config for good - which is what we
    want for account state.
    """
    ub = state.get("userBase")
    if not isinstance(ub, dict):
        src = _master_config().get("userBase")
        if not isinstance(src, dict):
            return {}
        state["userBase"] = ub = json.loads(json.dumps(src))
    _roll_next_day(ub)
    return ub


def _roll_next_day(ub: dict) -> None:
    """把 next_day_time 推到下一个凌晨 4 点。

    为什么必须这么做：
      MissionDisplay.<OnHomeEnableStartCoroutine>d__42.MoveNext @0x1A6C274
          0x1A6C30C  bl  TryCheckChangeDate(...)
          0x1A6C310  tbz w0, #0, #0x1a6c4b0   ; false -> 直接 return
          0x1A6C4B0  mov w0, wzr
      日期没变时整个任务列表的构建分支（ChangeCategory + 填 cell）都跳过，
      「特别任务」页永远是「没有可显示的任务」。

    以前固定给 4102444800000（2100）是为了压掉「日付が変わりました」弹窗，
    副作用就是任务页永远空。反过来只给「过去」又会让每次启动都弹窗 + 重载。
    所以：过期就推进到下一个 4 点 —— 第一次触发一次刷新，之后稳定。
    """
    import datetime as _dt
    now = _dt.datetime.now()
    try:
        nd = int(ub.get("next_day_time") or 0)
    except (TypeError, ValueError):
        nd = 0
    if nd and nd > int(now.timestamp() * 1000):
        return
    nxt = now.replace(hour=4, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += _dt.timedelta(days=1)
    ub["next_day_time"] = int(nxt.timestamp() * 1000)
    print(f"[state] next_day_time -> {ub['next_day_time']} ({nxt})",
          flush=True)


# 个人资料的三项保存（userChangeName / userChangeMessage / userChangeBirthday）
# 不在这里注册 —— 它们在 menu_handlers.py 的 "PROFILE edits" 一组里，
# 共用一个 _mirror_userbase 落点。之前 _mirror_userbase 写错了结构
# （找 ub["data"]，而 userBase 是扁平的），三样都存不下来；已在那边修好。
# 这里只保留 profileGet 的读取端配合（见 _h_profile_get 的 message）。


def _master_alias(name: str) -> str:
    """驼峰调用名 -> master_config.json 里的下划线键名。

    ★ 为什么需要它：`/api` 的派发是 `name in st` → `name in cfg` → 兜底 `{}`。
    调用名是**驼峰**（`MeloResponseDto` 的字段名），而 master_config.json 的键是
    **下划线**（`card_exp` / `photo_stage` / `memory_board` …）时，两边对不上，
    于是**静默**地每次都回 `{}` —— 客户端不报错，退回去用**内置**的那份数据。
    结果就是「服务端改了主数据，游戏里毫无变化」，而且没有任何日志线索。

    实测踩到的：客户端发 `key='card_exp'`、调用名 `cardExp`，master_config 里
    的键却是 `card_exp`。补了 card_exp 的等级区间也对游戏毫无影响。

    这个转换只在下划线原名查不到时才试，查得到就用原样，所以没有副作用。
    """
    if not name:
        return name
    return _CAMEL_BOUNDARY.sub("_", name).lower()


_CAMEL_BOUNDARY = re.compile(r"(?<!^)(?=[A-Z])")


def _pick_honor_id(honors, want: str) -> str:
    """把 want 规整成 `honors` 里**真实存在**的一个 honor_id。

    ★ 空串会让称号页直接崩 —— 这是实测的，不是推测。

    客户端 ProfileInfo..ctor 是这样标记「装备中」的（@0x187081C）：

        list.Find(x => x.honorId == dto.current_honor.honor_id)   ; 0x1870A00
        if (found != null) found.registered = true;                ; 0x1870A0C
                                                       strb w8,[x0,#0x29]

    而 current_honor 就是服务端 profileGet 出的 `ub["honor_id"]`。
    一旦它是空串（或任何列表里没有的旧 id），**513 条一条都不会被标记**，
    于是打开称号页时：

        set_selectable(true)   @0x1BDA9A4
          -> FindIndex(registered) 返回 -1     @0x1BDAB18
          -> _SelectHonor(-1)                  @0x1BDAB24
          -> GetUserHonorInfo(-1) 分页换算成负下标 @0x1BDB008
          -> List.get_Item(负下标) 抛异常        @0x1BDB014

    app_log 里栈顶显示 `_SelectHonor`（GetUserHonorInfo 是尾调用 `b #0x2389f48`，
    帧被复用），根因全在这里。

    原版第 0 条 emb_default_cmn 就是「初期称号」，空值一律落回它。
    """
    ids = [h.get("honor_id") for h in (honors or [])
           if isinstance(h, dict) and h.get("honor_id")]
    if want and want in ids:
        return want
    if "emb_default_cmn" in ids:
        return "emb_default_cmn"
    return ids[0] if ids else (want or "")


def _h_honor_set(state, data):
    """honorSet - マイプロフィール で「表示する称号」を変えたとき。

    HonorSetRequest{honor_id} (dump.cs:477414, body のキーは slot 0x3F2EC60 の
    字面量 'honor_id') -> HonorSetResponseDto{bool success} (dump.cs:446221)。
    クライアント側の唯一の呼び出し元は
    MyProfileWindow.ShowHonorSelectWindow -> ProfileHonorWindow._RegisterHonor
    -> HonorSetConnection (0x1BDC440 の BL)。
    表示中の称号は userBase.honor_id (UserBaseResponseData 0x98, dump.cs:459048)。

    ★ 空串拒否：「取消选择」时客户端会发空串（或干脆不带这个键），
      照写进 userBase 的话下次打开称号页就崩（见 _pick_honor_id）。
    """
    want = (data or {}).get("honor_id") or ""
    honors = (_master_config().get("userHonor") or {}).get("honors") or []
    honor_id = _pick_honor_id(honors, want)
    if honor_id != want:
        print(f"[honor] 空/未知称号 {want!r} -> 落回 {honor_id!r}", flush=True)
    ub = _user_base(state)
    ub["honor_id"] = honor_id
    _sync_profile(ub)      # ★ 称号也是「别人看到的我」，漏了它资料区就会漂
    print(f"[honor] 表示称号 -> {honor_id!r}", flush=True)
    return {"success": True}


RESPONSE_HANDLERS["honorSet"] = _h_honor_set


def _h_deck_set(state, data):
    """deckSet - 队伍编成でカードを入れ替えたとき。

    DeckSetRequest{name, cards:[{main, sub[]}]}   (dump.cs:472721 / 472759)
      -> DeckSetResponseDto{success}              (dump.cs:439964)

    ★ 这就是「换不了人」的修复。原来没有这个 handler，请求落到
      `empty_responses()["deckSet"]`，而那是 **`{}`** —— 里面没有 `success`。
      客户端 `DeckSetConnection` 拿不到成功标记，界面就停在 connecting
      （`CardDeckDisplay.isConnecting` 0xBE），卡片列表 `locked`（CardListModule 0xC4）
      点不动 —— 表现就是「没有按钮 / 点了没反应」。

      FACT 里把 `DeckSetConnection` 列进「8 个全缺」并标注「DeckSet/GroupSet 最高危」，
      指的就是这件事。

    请求里的 cards 是扁平形式 `{main: "<user_card_id>", sub: ["<id>", ...]}`，
    存档里存的是 `{main: {user_card_id: ...}, sub: [{user_card_id: ...}]}` —— 形状不同，
    这里做转换。key 名同时兼容 `name`/`_name` 和 `cards`/`_cards`，因为
    `DeckSetRequest` 的私有字段带下划线，序列化时是否保留前缀要实测才能确定。
    """
    d = data if isinstance(data, dict) else {}
    name = d.get("name") or d.get("_name") or ""
    cards = d.get("cards") or d.get("_cards") or []
    # ★ 把**原始**请求体也打出来：判断「换人没保存」到底是客户端发错了、
    #   还是它压根就没把界面的改动写进请求。
    print(f"[deck] deckSet name={name!r} {len(cards)} 格  data_keys={list(d)}", flush=True)
    # ★ 2026-10-16：原来只打 cards[0] 和 cards[-1]，中间三格看不见 ——
    #   而「2/3/4 号位保存失效」恰好发生在中间，光靠这两行分不清是
    #   客户端没把改动发出来（A）还是服务端处理错了（B）。
    #   现在每格都打一行：main 的 id 前 12 位 + sub 的条数 + 原始 JSON 片段。
    if cards:
        for _i, _c in enumerate(cards):
            _m = (_c or {}).get("main") if isinstance(_c, dict) else _c
            _s = ((_c or {}).get("sub") or []) if isinstance(_c, dict) else []
            _s = [x for x in _s if x]
            print(f"[deck] raw[{_i}] main={str(_m)[:12]} sub={len(_s)} "
                  f"{json.dumps(_c, ensure_ascii=False)[:170]}", flush=True)

    dd = state.get("userDeck")
    if not isinstance(dd, dict):
        return {"success": False}
    decks = dd.get("deck")
    if not isinstance(decks, list):
        return {"success": False}

    target = None
    for row in decks:
        if isinstance(row, dict) and row.get("deck_name") == name:
            target = row
            break
    if target is None:
        print(f"[deck] ★ 存档里没有 {name!r}，忽略", flush=True)
        return {"success": False}

    # ★★★ `card_id` 必须跟 `user_card_id` 一起写回，只写后一个会**让客户端卡死**。
    #   链路（全实测）：缺 card_id -> `GetUserCard(cardId)` @0x205A174 查不到
    #   -> 那个 slot 变成 null -> `IsChangeDeck()` @0x205D2FC 把 null 当 this 传给
    #   `IsDifferent()` @0x205A5EC -> `cbz x20, #0x205ad90`（NRE 抛异常桩）
    #   -> `CardDeckDisplay.<_SaveDeck>d__42.MoveNext` 协程静默死掉
    #   -> 界面不退出（用户看到的就是「卡死」），而且**请求根本没发出来**
    #   （所以服务端一条日志都没有，_recent_gaps 也报「没有未响应的调用」）。
    card_map = {}
    for c in ((state.get("userCard") or {}).get("cards") or []):
        if isinstance(c, dict) and c.get("user_card_id"):
            card_map[c["user_card_id"]] = c.get("card_id") or ""
    # 兜底：卡池里查不到的，沿用存档里这一格原来的 card_id
    for s in (target.get("cards") or []):
        if not isinstance(s, dict):
            continue
        for part in [s.get("main")] + list(s.get("sub") or []):
            if isinstance(part, dict) and part.get("user_card_id"):
                card_map.setdefault(part["user_card_id"], part.get("card_id") or "")

    converted = []
    for c in cards:
        if not isinstance(c, dict):
            continue
        main = c.get("main")
        if not main:
            continue                      # 空槽不发（客户端自己也会滤掉）
        subs = [s for s in (c.get("sub") or []) if s]
        missing = [x[:8] for x in [main] + subs if not card_map.get(x)]
        if missing:
            print(f"[deck] ★ card_id 查不到: {missing}", flush=True)
        converted.append({
            "main": {"user_card_id": main, "card_id": card_map.get(main, "")},
            "sub": [{"user_card_id": s, "card_id": card_map.get(s, "")} for s in subs],
        })
    if converted:
        # ★★★ 去重 + 补到固定槽位数，两条都是「不然客户端会卡死」的硬要求。
        #   客户端按**固定槽位**维护队伍，`UserDeckInfo.cards`(0x10) 里同一个
        #   user_card_id 出现两次时后一格建不出来（留 null），少一格同样留 null。
        #   而 `ChangeCardDeckDto.IsChangeDeck()` @0x205D2FC 拿 `get_slots()` 的
        #   浅拷贝逐格比，比到 null 就撞 `cbz x20, #0x205ad90`（NRE 抛异常桩）
        #   -> `<_SaveDeck>d__42` 协程死掉 -> 保存不了。
        #   ★ 队长位（i=0）有差异时会立刻 return true，所以「只有队长能保存」。
        seen = set()
        uniq = []
        for c in converted:
            uid = ((c.get("main") or {}).get("user_card_id")) or ""
            if uid and uid in seen:
                print(f"[deck] ★ 去掉重复的卡 {uid[:8]}", flush=True)
                continue
            if uid:
                seen.add(uid)
            uniq.append(c)
        # ★★★ 2026-10-30 用户报「批量卸下成员不能用」。根因就在下面这几行：
        #
        #   补齐的上限原来写死成 `_DECK_SLOTS`，于是「清空成员」永远失效 ——
        #   客户端只发 1 格（剩下队长），服务端硬补回 4 格。实测日志：
        #       [deck] deckSet name='DECK2' 1 格
        #       [deck] ★ 补回一格 03cab639
        #       [deck] ★ 补回一格 2833ff8f
        #       [deck] ★ 补回一格 d70fbffb
        #       [deck] DECK2 后: ['9d555a8d', '03cab639', '2833ff8f', 'd70fbffb']
        #
        #   这段补齐的真实目的**只是抵消去重**（同一个 user_card_id 出现两次会让
        #   客户端 Dictionary 抛 ArgumentException，或者某格留 null 触发
        #   ChangeCardDeckDto.IsChangeDeck() 的 NRE），**不是**「把队伍补满」。
        #   所以上限取 `min(客户端发送格数, _DECK_SLOTS)`：
        #     发 1 格            -> 保留 1 格（清空成员生效）
        #     发 4 格含 1 张重复 -> 补回 4 格（2026-10-16 的 NRE 不复发）
        #     发 5 格            -> 上限仍是 4，超出部分由客户端自己截断
        _target = min(len(cards), _DECK_SLOTS)
        for c in (target.get("cards") or []):        # 不足的用队伍原有的卡补
            if len(uniq) >= _target:
                break
            uid = ((c or {}).get("main") or {}).get("user_card_id") or ""
            if uid and uid not in seen:
                seen.add(uid)
                uniq.append(json.loads(json.dumps(c)))
                print(f"[deck] ★ 补回一格 {uid[:8]}", flush=True)
        # ★★★ 队伍原有的卡**全都在队里**时上面那轮一个也补不进来（候选被 seen 耗光），
        #   格数就停住 —— 上限没到的话从卡池兜底。
        #   实测（2026-10-16）：发 5 格含 1 张重复 -> 去重后 4 张、队里原来那 5 格
        #   全在 seen 里。所以要从卡池兜底补到 `_target`。
        if len(uniq) < _target:
            for c in ((state.get("userCard") or {}).get("cards") or []):
                if len(uniq) >= _target:
                    break
                uid = (c or {}).get("user_card_id") or ""
                if uid and uid not in seen:
                    seen.add(uid)
                    uniq.append({"main": {"user_card_id": uid,
                                          "card_id": c.get("card_id") or ""},
                                 "sub": []})
                    print(f"[deck] ★ 从卡池补一格 {uid[:8]}", flush=True)
        # ★★★ 必须**无条件**赋值，不能写成 `if len(uniq) != len(converted)`。
        #   去重 (-1) 和补格 (+1) 会互相抵消回原长度，那个长度比较就判成
        #   「没改过」—— 重复卡于是原样落库。实测（2026-10-16）：
        #     输入 5 格含 1 张重复 -> 去掉重复的卡 061ccaae -> 补回一格 c1ee98aa
        #     两条日志都打了，但 DECK1 后 仍是 ['061ccaae',…,'061ccaae']
        #   后果就是死机链原样复现：客户端 ChangeCardDeckDto.IsChangeDeck()
        #   @0x205D2FC 逐格比，重复的那格是 null -> cbz x20,#0x205ad90（NRE 桩）
        #   -> <_SaveDeck>d__42 协程死掉 -> 界面不退出且请求根本没发出来。
        converted = uniq

        before = [
            ((s or {}).get("main") or {}).get("user_card_id") or "-"
            for s in (target.get("cards") or [])
        ]
        target["cards"] = converted
        after = [((c.get("main") or {}).get("user_card_id") or "-") for c in converted]
        # 打出前后对比 —— 「换人到底有没有被保存」全靠这两行判断
        print(f"[deck] {name} 前: {[x[:8] for x in before]}", flush=True)
        print(f"[deck] {name} 后: {[x[:8] for x in after]}", flush=True)
        print(f"[deck] {name} 变化: {before != after}", flush=True)
    _recalc_deck_power(state)          # 队伍一改就重算 power
    return {"success": True}


# 一个卡组的固定槽位数。客户端内部按这个数维护队伍；服务端少给一格或给重复的，
# 客户端那格就是 null，一保存就 NRE（见 _h_deck_set 里的注释）。
#
# ★★★ 2026-10-30 从 5 改成 **4**（用户明确要求「把自动编成锁死为四人」）。
#
#   这里一直是 5，就是「点完队伍推荐又变回 5 个人」的根因：
#   客户端只发 4 格，`_h_deck_set` 的补齐逻辑从卡池硬塞第 5 个回来。
#   实测日志：
#       [deck] deckSet name='DECK1' 4 格
#       [deck] ★ 从卡池补一格 6c9ff229
#       [deck] DECK1 后: [... '66055ca4', '6c9ff229']
#
#   原来取 5 是为了躲 NRE（2026-10-16：客户端 5 格、服务端只给 4 格 -> 第 5 格
#   null -> ChangeCardDeckDto.IsChangeDeck() 逐格比时空引用 -> 保存协程死掉）。
#   但那是「客户端 5 格」时代的事。现在日常编队就是 4 格，两边必须一致：
#     · 客户端 `CalculateDeck` @0x21281C0 有 `cmp w9,#5` + `RemoveRange(4, n-4)`，
#       推荐结果超过 4 就截断到 4 —— 客户端自己的设计就是 4 人队。
#     · 贴纸编队 `GetCharacterAbilitySet` @0x207B83C 固定建 4 个卡槽，
#       队伍 5 个人时 `List.set_Item(4)` 越界（ArgumentOutOfRangeException）。
#   所以 4 是唯一自洽的值。
_DECK_SLOTS = 4

RESPONSE_HANDLERS["deckSet"] = _h_deck_set


def _h_deck_select_supporter(state, data):
    """DeckSelectSupporterResponseDto { bool success } —— 选完支援者。

    ★★★ 2026-11-04 用户报「选了其他支援者游戏进不去」。

      客户端在支援者列表里点一个人之后会调 deckSelectSupporter
      （dump.cs:472611 DeckSelectSupporterRequest，body 里只有一个
      `name`；响应 dump.cs:439951 只有 `success`）。服务端原来**根本没有
      这个 handler**，落到空桩 `{}` —— 反序列化后 success=false，客户端
      判定「选择失败」，停在队伍界面进不去。

      这条不是数据问题，是接口缺失：只要 handler 存在并回 success=true，
      选择动作就能通过；真正开战时的支援者卡由 questStart 的
      `_build_supporter_dto` 下发。
    """
    d = data if isinstance(data, dict) else {}
    name = d.get("name") or ""
    if isinstance(state, dict) and name:
        state["_supporter_selected_name"] = name
    print("[supporter] deckSelectSupporter name=%r -> success" % (name,),
          flush=True)
    return {"success": True}


RESPONSE_HANDLERS["deckSelectSupporter"] = _h_deck_select_supporter


def _card_id_map(state) -> dict:
    """user_card_id -> card_id。只写前者会让客户端查表落空变 null（死机链见 _h_deck_set）。"""
    m = {}
    for c in ((state.get("userCard") or {}).get("cards") or []):
        if isinstance(c, dict) and c.get("user_card_id"):
            m[c["user_card_id"]] = c.get("card_id") or ""
    return m


def _group_slot_convert(cards_in, card_map):
    """扁平 {main:"<id>", sub:[...]} -> 存档的嵌套形状，顺带补 card_id、去重。

    和 _h_deck_set 同一个约定：存档里 `main` 是对象不是字符串，
    且 `card_id` 必须跟着一起写。重复的 user_card_id 直接丢掉（客户端那格会是 null）。
    """
    out, seen = [], set()
    for c in (cards_in or []):
        if not isinstance(c, dict):
            continue
        main = c.get("main")
        if isinstance(main, dict):                 # 客户端把存档形状原样发回来
            main = main.get("user_card_id")
        if not main or main in seen:
            continue
        seen.add(main)
        subs = []
        for s in (c.get("sub") or []):
            uid = s.get("user_card_id") if isinstance(s, dict) else s
            if uid and uid not in seen:
                seen.add(uid)
                subs.append({"user_card_id": uid, "card_id": card_map.get(uid, "")})
        out.append({"main": {"user_card_id": main, "card_id": card_map.get(main, "")},
                    "sub": subs})
    return out


# ★★★ 2026-10-24 用户规则：「每次队伍改动计算」。
#
#   背景（反汇编实测，不是推算）：
#     UserDeckTeamInfo..ctor            @0x1E15C8C
#       0x1E15CF8  ldr w8, [x21, #0x30]   ; TeamDto.power
#       0x1E15CFC  str w8, [x22, #0x28]   ; UserDeckTeamInfo.power = dto.power
#     GetUserGroupPowerByTeamCount      @0x1700BC8
#       0x1700C64  ldr w8, [x8, #0x28]    ; team.power
#       0x1700C70  add w21, w8, w21       ; 累加前 teamCount 个
#
#   → 客户端对 power **零计算**，服务端给多少就显示多少。
#   → 存档里 11 份 GROUP1~6 × TEAM1~3 的 power 全是 0，从没人写过，
#     所以虚拟塔编队界面 GroupPower / TeamPower 都显示 0。
#
#   公式：单卡 = (基础体+攻+防) + (记忆板体+攻+防)
#     基础     battle_quest.player_parameters（等级 / 觉醒都算进去）
#     记忆板   userCard.memory_board.parameter
#   GROUP1 实测：TEAM1 = 17405，界面显示的角色属性合计 17698，差 1.7%
#   （差异是贴纸加成，暂不计入）。
#
#   触发点：deckSet / groupSet / spiritdeckSet / abilityGroupMultiSet /
#           abilitySpiritDeckMultiSet —— 队伍一改就重算。
#   **不放在 `/api` 主路径**（用户明确要求只在队伍改动时算）。
def _recalc_deck_power(state: dict) -> None:
    import battle_quest as _bq
    cfg = _master_config()
    _bq.load_card_params(cfg)
    cmap = {c.get("card_id"): c
            for c in ((cfg.get("card") or {}).get("data") or [])
            if isinstance(c, dict) and c.get("card_id")}
    own = {}
    for c in ((state.get("userCard") or {}).get("cards") or []):
        if isinstance(c, dict) and c.get("user_card_id"):
            own[c["user_card_id"]] = c

    cache = {}

    def cp(ucid):
        if not ucid:
            return 0
        v = cache.get(ucid)
        if v is not None:
            return v
        o = own.get(ucid) or {}
        cm = cmap.get(o.get("card_id") or "")
        if not cm:
            cache[ucid] = 0
            return 0
        p = _bq.player_parameters(cm, cm, int(o.get("level") or 1),
                                  int(o.get("phase") or 0))
        mb = (o.get("memory_board") or {}).get("parameter") or {}
        v = (int(p["health"]) + int(mb.get("health") or 0)
             + int(p["attack"]) + int(mb.get("attack") or 0)
             + int(p["defense"]) + int(mb.get("defense") or 0))
        cache[ucid] = v
        return v

    # --- 1. userDeck（主线 / 特训场 / 活动，4 卡位）
    dd = state.get("userDeck")
    if isinstance(dd, dict):
        best = 0
        for dk in (dd.get("deck") or []):
            if not isinstance(dk, dict):
                continue
            tot = 0
            for slot in (dk.get("cards") or []):
                if not isinstance(slot, dict):
                    continue
                m = slot.get("main") or {}
                tot += cp(m.get("user_card_id") if isinstance(m, dict) else m)
            dk["power"] = tot
            if tot > best:
                best = tot
        dd["max_power"] = best

    # --- 2. userGroup（虚拟塔编队，4 卡位 × TEAM）
    ug = state.get("userGroup")
    if isinstance(ug, dict):
        for gname in ("GROUP1", "GROUP2", "GROUP3",
                      "GROUP4", "GROUP5", "GROUP6"):
            g = ug.get(gname)
            if not isinstance(g, dict):
                continue
            # ★ 2026-11-22 用户规则：TEAM3 不存在，只算 TEAM1/TEAM2。
            for tkey in ("TEAM1", "TEAM2"):
                t = g.get(tkey)
                if not isinstance(t, dict):
                    continue
                tot = 0
                for fkey in ("front", "back"):
                    for e in ((t.get(fkey) or {}).get("cards") or []):
                        if not isinstance(e, dict):
                            continue
                        m = e.get("main") or {}
                        tot += cp(m.get("user_card_id")
                                  if isinstance(m, dict) else m)
                t["power"] = tot

    # --- 3. userSpiritDeck（大奖赛 3v3）
    sd = state.get("userSpiritDeck")
    if isinstance(sd, dict):
        best = 0
        for dk in (sd.get("spirit_deck") or []):
            if not isinstance(dk, dict):
                continue
            tot = 0
            for ch in (dk.get("characters") or []):
                for c in ((ch or {}).get("cards") or []):
                    if isinstance(c, dict):
                        tot += cp(c.get("user_card_id") or "")
            dk["power"] = tot
            if tot > best:
                best = tot
        sd["max_power"] = best


def _h_group_set(state, data):
    """groupSet - 「編成」（陣位 / 隊員個人界面）保存。

    请求 GroupSetRequest{name, TEAM1, TEAM2, TEAM3}      （dump.cs:477184）
      TEAMx{front_num, reserved_index, front:{cards[]}, back:{cards[]}}
      cards[] = {main:"<user_card_id>", sub:["<id>", ...]}

    响应 GroupSetResponseDto{group_power}                （dump.cs:446195）
      ★ 字段是 **int group_power**，不是 success —— 回 `{"success":true}`
        客户端读不到战力，回 `{}` 更是什么都没有。

    ★ 这个 handler 原来**根本不存在**，请求落到兜底骨架返回裸 `{}`。
      `GroupSetConnection` 是双响应连接
      （`AbstractMeloApiConnection<GroupSetResponseDto, AbilityGroupMultiSetResponseDto>`，
      dump.cs:557801），构造它的三个协程都在 CardDeckDisplay 段内
      （0x1635A44 / 0x1636148 / 0x1636B54）—— 编成一保存就卡死就是这条。

    存档形状（userGroup，实测 dump）：
      {GROUP1..GROUP6: {TEAM1: {front_num, reserved_index,
                                front:{cards:[]}, back:{cards:[]},
                                time:{create,update}, power, operator_id}, TEAM2, TEAM3},
       current}
    """
    d = data if isinstance(data, dict) else {}
    name = d.get("name") or d.get("_name") or ""
    print(f"[group] groupSet name={name!r} keys={sorted(d.keys())}", flush=True)

    ug = state.get("userGroup")
    if not isinstance(ug, dict):
        return {"group_power": 0}
    target = ug.get(name)
    if not isinstance(target, dict):
        print(f"[group] ★ 存档里没有 {name!r}，忽略", flush=True)
        return {"group_power": 0}

    card_map = _card_id_map(state)

    total_cards = 0
    for tkey in ("TEAM1", "TEAM2", "TEAM3"):
        t_in = d.get(tkey)
        if not isinstance(t_in, dict):
            t_in = d.get("_" + tkey)
        if not isinstance(t_in, dict):
            continue
        t_row = target.get(tkey)
        if not isinstance(t_row, dict):
            t_row = target[tkey] = {}
        for fkey in ("front", "back"):
            f_in = t_in.get(fkey)
            if not isinstance(f_in, dict):
                continue
            f_row = t_row.get(fkey)
            if not isinstance(f_row, dict):
                f_row = t_row[fkey] = {}
            conv = _group_slot_convert(f_in.get("cards"), card_map)
            f_row["cards"] = conv
            total_cards += len(conv)
        for ikey in ("front_num", "reserved_index"):
            if isinstance(t_in.get(ikey), int):
                t_row[ikey] = t_in[ikey]

    # ★ 队伍一改就重算（用户规则：只在队伍改动时算）。
    #   TeamPower = Σ 该 TEAM 的 main 卡战力；GroupPower = 三个 TEAM 之和。
    _recalc_deck_power(state)
    # ★ 2026-11-22 用户规则：一组只有 TEAM1/TEAM2（TEAM3 不存在），只算这两队。
    group_power = 0
    for tkey in ("TEAM1", "TEAM2"):
        t_row = target.get(tkey)
        if isinstance(t_row, dict):
            group_power += int(t_row.get("power") or 0)
    print(f"[group] {name} {total_cards} 张  GroupPower={group_power}", flush=True)
    return {"group_power": int(group_power)}


RESPONSE_HANDLERS["groupSet"] = _h_group_set


def _h_ability_group_multi_set(state, data):
    """abilityGroupMultiSet - 編成の貼紙保存。

    请求 AbilityGroupMultiSetRequest{group_name, cards}   （dump.cs:468771）
      cards[] = {user_card_id, abilities:[{user_ability_id}]}
    响应 AbilityGroupMultiSetResponseDto{success}         （dump.cs:437490）

    和 `abilityMultiSet` 是同一个位置的两套编号：那个写 userDeck，
    这个写 userGroupAbility{GROUP1..6:{cards:[{user_card_id, user_ability_ids}]}}。
    """
    d = data if isinstance(data, dict) else {}
    gname = d.get("group_name") or d.get("_group_name") or ""
    cards = d.get("cards") or d.get("_cards") or []
    want = {}
    for c in cards:
        if not isinstance(c, dict):
            continue
        ucid = c.get("user_card_id")
        if not ucid:
            continue
        want[ucid] = [a.get("user_ability_id")
                      for a in (c.get("abilities") or [])
                      if isinstance(a, dict) and a.get("user_ability_id")]
    print(f"[group] abilityGroupMultiSet group={gname!r} {len(want)} 张卡", flush=True)

    uga = state.get("userGroupAbility")
    if isinstance(uga, dict):
        row = uga.get(gname)
        if isinstance(row, dict):
            row["cards"] = [{"user_card_id": u, "user_ability_ids": ids}
                            for u, ids in want.items()]
    _recalc_deck_power(state)          # 贴纸影响属性，队伍一改就重算
    return {"success": True}


RESPONSE_HANDLERS["abilityGroupMultiSet"] = _h_ability_group_multi_set


def _ensure_ability_list(state: dict) -> dict:
    """确保 state.abilityList 与**当前编成**一致，并保留已装贴纸。

    ★★★ 2026-10-24 用户反馈「主线任务的编队无法安装魅力贴纸」。

      ① master_config.json 的 abilityList 是 **0 行** -> cfg 那份 {"list": []}；
      ② `/api` 派发顺序是 `name in st` -> `name in cfg`，客户端用 masterGet
         拉它时 state 里还没有 -> 落到 cfg 的空表 -> 界面没有任何卡位。

      第一版「只在 list 为空时建一次」实测不够：存档里已经有一份**旧编成**
      留下的 5 个卡位，和当前 userDeck 的 5 个 main 完全不是一个集合
      （实测 DECK1：abilityList 是 65eae026 / b0148876 / 9f6bb3da /
       924a0c80 / 357f485c，userDeck 的 main 是另外 5 个），于是给新编成的
      卡装贴纸仍然存不进去。

      现在**每次 /api 都同步**：
        · 主线编队 userDeck：只取 main —— 贴纸是装给 5 个出战角色的
        · 大奖赛 / 特训场 userSpiritDeck：取全部 cards（它们自带
          user_ability_ids）
      已存在且 ucid 相同的槽位**原样保留**，贴纸不丢；顺序按当前编成排。
    """
    al = state.get("abilityList")
    if not isinstance(al, dict):
        al = {}
        state["abilityList"] = al
    rows = al.get("list")
    if not isinstance(rows, list):
        rows = []
        al["list"] = rows

    # deck_name -> 这一编组应有的 user_card_id 顺序
    need = {}
    ud = state.get("userDeck") or {}
    for dk in (ud.get("deck") or []):
        if not isinstance(dk, dict):
            continue
        nm = dk.get("deck_name") or "DECK1"
        for slot in (dk.get("cards") or []):
            if not isinstance(slot, dict):
                continue
            m = slot.get("main") or {}
            if isinstance(m, dict) and m.get("user_card_id"):
                need.setdefault(nm, []).append(m["user_card_id"])
            # ★★★ 2026-10-24 关键：**sub 也必须建槽位**。
            #
            #   「一键安装」（OnAbilityRecommendButton ->
            #   SelectDeckContent.ChangeRecommendAbility ->
            #   AbilityHelper.GetCharacterAbilitySet(list, userDeck, ...)）
            #   是按 userDeck 里的**全部卡**（5 main + 15 sub = 20 张）
            #   逐张写进输出列表的：
            #
            #       System.Collections.Generic.List`1[T].set_Item(Int32 index, T value)
            #       ArgumentOutOfRangeException: Index was out of range.
            #
            #   上一版只给 main 建了 5 个槽位，写到第 6 张就抛这个异常，
            #   按钮点了完全没反应（客户端 17:24 的日志就是这个栈）。
            for s in (slot.get("sub") or []):
                if isinstance(s, dict) and s.get("user_card_id"):
                    need.setdefault(nm, []).append(s["user_card_id"])

    # ★★★ 2026-10-29 用户报「魅力贴纸编队的贴纸推荐无法正常使用」。
    #
    #   原来这里还把 `userSpiritDeck`（大奖赛 / 特训场）的卡也追加进同一个
    #   deck_name 的 need 列表。它们的 deck_name 也叫 DECK1，于是：
    #
    #       userDeck DECK1       = 20 张（5 main + 15 sub）
    #       userSpiritDeck DECK1 =  9 张
    #       abilityList DECK1    = 27 个槽位   ← 实测
    #
    #   客户端「贴纸推荐」(OnAbilityRecommendButton ->
    #   AbilityHelper.GetCharacterAbilitySet(list, userDeck, ...)) 是拿
    #   userDeck 的 20 张逐张按 index 取 abilityList[i] 的写回输出列表，
    #   槽位比卡多 7 个 -> Index was out of range，按钮点了完全没反应。
    #
    #   spiritDeck 的卡**自带 `user_ability_ids` 字段**（实测每张卡的 keys 是
    #   ['user_card_id', 'card_id', 'user_ability_ids', 'formation']，贴纸就
    #   存在那里），根本不需要 abilityList。所以这里不再追加，abilityList
    #   只跟 userDeck 走，长度恒等于 20。

    by_name = {}
    for r in rows:
        if isinstance(r, dict):
            by_name.setdefault(r.get("deck_name") or "DECK1", r)

    added = 0
    for nm, ids in need.items():
        # ★★★ 2026-10-30 **必须按 user_card_id 去重**。这是实测出来的，
        #   客户端 logcat 里的异常栈说得明明白白：
        #
        #     ArgumentException: An item with the same key has already been added.
        #     Key: 226322c4-dec2-491c-9a0f-ce472056eee4
        #       at System.Collections.Generic.Dictionary`2[TKey,TValue].TryInsert
        #       at Network.UserDeckAbilityInfo..ctor (Melo.Api.AbilityListListResponseData dto)
        #       at Network.UserAllDecksAbilityInfo..ctor (Melo.Api.AbilityListResponseDto dto)
        #       at Network.UserInfo.UpdateUserDeckAbilities
        #       at Network.AbstractMeloApiConnection.OnConnectionSuccess
        #
        #   `UserDeckAbilityInfo` 的内部结构是
        #   `Dictionary<user_card_id, UserDeckAbilityInfo>`，同一个
        #   user_card_id 出现两次 -> TryInsert 直接抛，整个 /api 响应处理
        #   中断，游戏卡在 TOUCH TO START 进不去。
        #
        #   冲突来源：存档 userDeck DECK1 的 slot4.sub 里有另外两个 slot
        #   已经用过的卡（226322c4 / 7a72eadd），展开成 20 张但只有 18 个
        #   不同 user_card_id。
        #
        #   （2026-10-29 那版我曾按「客户端按 index 遍历」的猜测去掉去重，
        #    反而制造了这个崩溃，已回退。）
        _seen = set()
        _uniq = []
        for _u in ids:
            if _u in _seen:
                continue
            _seen.add(_u)
            _uniq.append(_u)
        ids = _uniq
        row = by_name.get(nm)
        if row is None:
            row = {"deck_name": nm, "cards": []}
            rows.append(row)
            by_name[nm] = row
        have = {}
        for c in (row.get("cards") or []):
            if isinstance(c, dict) and c.get("user_card_id"):
                have[c["user_card_id"]] = c
        out = []
        for ucid in ids:
            if ucid in have:
                out.append(have[ucid])          # 保留已装贴纸
            else:
                out.append({"user_card_id": ucid, "abilities": []})
                added += 1
        row["cards"] = out

    if added:
        print("[ability] abilityList 同步：新增 %d 个卡位（编组 %d / 卡位 %d）"
              % (added, len(rows),
                 sum(len(r.get("cards") or []) for r in rows)), flush=True)
    return al


def _apply_ability_set(state, data):
    """把贴纸编队的结果落进**两份**数据，然后由两个 handler 共用。

    客户端读两份，缺一不可（实测分工）：

        abilityList     -> 魅力贴纸编队界面那 6 个框（UI 显示）
        userSpiritDeck  -> 属性加成的数值计算

    ★ `abilityList` 原来只存在于 master_config.json（服务端走 `name in cfg` 分支
      返回它）。handler 只能改 state，所以**第一次调用时把它搬进 state**，
      之后以 state 为准 —— 不然改完没地方存，界面也不会变。

    请求体（dump.cs:469030 / 469373，两个调用同构）：

        {"deck_name": "DECK1",
         "cards": [{"user_card_id": "...", "abilities": [{"user_ability_id": "..."}]}]}
    """
    d = data if isinstance(data, dict) else {}
    deck_name = d.get("deck_name") or d.get("_deck_name") or ""
    cards = d.get("cards") or d.get("_cards") or []
    print(f"[ability] deck_name={deck_name!r} {len(cards)} 张卡", flush=True)

    # 每张卡：user_card_id -> [user_ability_id, ...]
    want = {}
    for c in cards:
        if not isinstance(c, dict):
            continue
        ucid = c.get("user_card_id")
        ids = [a.get("user_ability_id") for a in (c.get("abilities") or [])
               if isinstance(a, dict) and a.get("user_ability_id")]
        if ucid:
            want[ucid] = ids
    if not want:
        return {"success": True}

    # ---- ① abilityList（UI 读的那份）
    #
    # ★★★ 2026-10-24 用户反馈「主线任务的编队无法安装魅力贴纸」。
    #
    #   这里原来是这样初始化的：
    #
    #       al = {"list": list((_master_config().get("abilityList") or {}).get("list") or [])}
    #
    #   而 master 里的 abilityList 是 **0 行**（打印过：`abilityList 0 行`），
    #   于是 `al["list"] == []`，下面的循环一次都不进 —— 贴纸**永远存不进去**，
    #   界面上也永远没有可装的卡位。`_master_config()` 返回的 userAbility 也是
    #   0 行，但存档里 state["userAbility"] 有 1.2 MB / 几千张贴纸，所以问题
    #   不在「没有贴纸」，而在「编队的贴纸槽没人建」。
    #
    #   现在改为：list 为空时，用**玩家当前编成**把槽位建出来。
    #   主线编队走 userDeck（DECK1..），大奖赛编队走 userSpiritDeck，
    #   两份都铺上，客户端读哪个都能找到 user_card_id。
    # ★★★ 2026-10-30 用户报「贴纸还是推荐设置不了」。实测：
    #     服务端日志 `[ability] DECK1 已更新 4 张卡的贴纸` + 返回 success，
    #     但存档 abilityList DECK1 里「已装贴纸的卡 = 0」。
    #
    #   根因：同一个 /api 里客户端按顺序发
    #       deckSet -> abilityMultiSet -> missionCheck -> userDeck -> abilityList
    #   `deckSet` 先把队伍换成了新卡；而 abilityList 是在**请求开始时**
    #   （_api 入口）按**旧 userDeck** 同步的。等 abilityMultiSet 写贴纸时，
    #   它发来的 user_card_id 全是新卡的，abilityList 里没有这些卡位
    #   -> 下面那个 `in want` 判断全部跳过 -> 一张都写不进去。
    #
    #   所以写入前必须按**当前**（已被 deckSet 更新的）userDeck 重新同步一次。
    _ensure_ability_list(state)
    al = state.get("abilityList")
    if not isinstance(al, dict):
        al = {}
        state["abilityList"] = al
    if not al.get("list"):
        rows = []

        # 主线 / 普通编队：userDeck.deck[].cards[] = {main:{...}, sub:[{...}]}
        ud = state.get("userDeck") or {}
        for dk in (ud.get("deck") or []):
            if not isinstance(dk, dict):
                continue
            cards = []
            for slot in (dk.get("cards") or []):
                if not isinstance(slot, dict):
                    continue
                refs = [slot.get("main")] + list(slot.get("sub") or [])
                for ref in refs:
                    if isinstance(ref, dict) and ref.get("user_card_id"):
                        cards.append({"user_card_id": ref["user_card_id"],
                                      "abilities": []})
            if cards:
                rows.append({"deck_name": dk.get("deck_name") or "DECK1",
                             "cards": cards})

        # 大奖赛 / 特训场编队：userSpiritDeck.spirit_deck[].characters[].cards[]
        sd0 = state.get("userSpiritDeck") or {}
        for dk in (sd0.get("spirit_deck") or []):
            if not isinstance(dk, dict):
                continue
            cards = []
            for ch in (dk.get("characters") or []):
                for c in ((ch or {}).get("cards") or []):
                    if isinstance(c, dict) and c.get("user_card_id"):
                        cards.append({"user_card_id": c["user_card_id"],
                                      "abilities": []})
            if cards:
                rows.append({"deck_name": dk.get("deck_name") or "DECK1",
                             "cards": cards})

        al["list"] = rows
        print("[ability] abilityList 为空，已按当前编成建出 %d 个编组 / %d 个卡位"
              % (len(rows), sum(len(r["cards"]) for r in rows)), flush=True)

    _matched = 0
    _al_ids = set()
    for row in (al.get("list") or []):
        if not isinstance(row, dict) or row.get("deck_name") != deck_name:
            continue
        for c in (row.get("cards") or []):
            if not isinstance(c, dict):
                continue
            _al_ids.add(c.get("user_card_id"))
            if c.get("user_card_id") in want:
                c["abilities"] = [{"user_ability_id": x}
                                  for x in want[c["user_card_id"]]]
                _matched += 1
    print("[ability] 匹配 %d/%d 张  deck=%s  客户端卡=%s"
          % (_matched, len(want), deck_name, sorted(want.keys())[:6]),
          flush=True)
    print("[ability] ★ 每张卡的贴纸数: %s"
          % [(u[:8], len(v)) for u, v in list(want.items())[:6]], flush=True)
    print("[ability] abilityList 卡位=%s"
          % sorted(x for x in _al_ids if x)[:6], flush=True)
    if _matched < len(want):
        print("[ability] ★ 没匹配上的: %s"
              % sorted(set(want.keys()) - _al_ids)[:10], flush=True)

    # ---- ② userSpiritDeck（数值那份）
    sd = state.get("userSpiritDeck")
    if isinstance(sd, dict):
        for deck in (sd.get("spirit_deck") or []):
            if not isinstance(deck, dict) or deck.get("deck_name") != deck_name:
                continue
            for ch in (deck.get("characters") or []):
                for c in ((ch or {}).get("cards") or []):
                    if isinstance(c, dict) and c.get("user_card_id") in want:
                        c["user_ability_ids"] = list(want[c["user_card_id"]])

    print(f"[ability] {deck_name} 已更新 {len(want)} 张卡的贴纸", flush=True)
    _recalc_deck_power(state)          # 贴纸影响属性，队伍一改就重算
    return {"success": True}


def _h_ability_multi_set(state, data):
    """abilityMultiSet - 魅力贴纸编队で貼紙を入れ替えたとき。

    ★ 这就是「一换就卡死」的修复。原来没有 handler，请求落到
      `empty_responses()["abilityMultiSet"]`，而那是 `{}` —— 没有 `success`
      （`AbilityMultiSetResponseDto` 只有这一个字段，dump.cs:437583）。
      客户端 `AbilityMultiSetConnection` 拿不到成功标记就停在 connecting，
      整个贴纸界面锁死。和 deckSet 是同一个毛病。
    """
    return _apply_ability_set(state, data)


RESPONSE_HANDLERS["abilityMultiSet"] = _h_ability_multi_set


def _h_ability_spirit_deck_multi_set(state, data):
    """abilitySpiritDeckMultiSet - 同上，只是请求类名不同（dump.cs:469373）。

    两个调用的 body 结构一模一样，共用一套落库逻辑。
    """
    return _apply_ability_set(state, data)


RESPONSE_HANDLERS["abilitySpiritDeckMultiSet"] = _h_ability_spirit_deck_multi_set


# ---------------------------------------------------------------- 贴纸：单个 / 全卸
#
# ★★★ 2026-10-24 用户反馈「一键安装魅力贴纸还是用不了」。
#
#   客户端一共 14 个 ability 请求类（dump.cs:468659~469547），服务端原来只接
#   了 3 个 MultiSet。一键安装/卸下走的是下面这三个，全都没有 handler ——
#   请求落到 empty_responses 的 `{}`，客户端读不到 `success` 就停在 connecting：
#
#       AbilitySetRequest       (469304) { deck_name, user_card_id,
#                                          abilities:[{user_ability_id}] }
#       AbilityUnsetAllRequest  (469455) { deck_name }
#       AbilityUnsetRequest     (469509) { user_ability_ids:[...] }
#
#   三个响应 DTO（437681/437707/437720）都只有一个 `success: bool`。

def _h_ability_set(state, data):
    """abilitySet - 单张卡设置贴纸（一键安装是逐卡调它）。"""
    d = data if isinstance(data, dict) else {}
    ucid = d.get("user_card_id") or ""
    if not ucid:
        print("[ability] abilitySet 缺 user_card_id", flush=True)
        return {"success": False}
    abilities = d.get("abilities") or []
    print("[ability] abilitySet %s <- %d 张贴纸"
          % (ucid, len(abilities)), flush=True)
    return _apply_ability_set(state, {
        "deck_name": d.get("deck_name") or "",
        "cards": [{"user_card_id": ucid, "abilities": abilities}],
    })


RESPONSE_HANDLERS["abilitySet"] = _h_ability_set


def _h_ability_unset_all(state, data):
    """abilityUnsetAll - 卸下该编队里所有卡的贴纸。"""
    d = data if isinstance(data, dict) else {}
    deck_name = d.get("deck_name") or ""
    al = _ensure_ability_list(state)
    n = 0
    for row in (al.get("list") or []):
        if not isinstance(row, dict) or row.get("deck_name") != deck_name:
            continue
        for c in (row.get("cards") or []):
            if isinstance(c, dict) and c.get("abilities"):
                n += len(c["abilities"])
                c["abilities"] = []
    sd = state.get("userSpiritDeck") or {}
    for deck in (sd.get("spirit_deck") or []):
        if not isinstance(deck, dict) or deck.get("deck_name") != deck_name:
            continue
        for ch in (deck.get("characters") or []):
            for c in ((ch or {}).get("cards") or []):
                if isinstance(c, dict):
                    c["user_ability_ids"] = []
    print("[ability] abilityUnsetAll %s 卸下 %d 张" % (deck_name, n), flush=True)
    return {"success": True}


RESPONSE_HANDLERS["abilityUnsetAll"] = _h_ability_unset_all


# ---------------------------------------------------------------- 支援者设定
#
# ★★★ 2026-10-30 用户报「支援者设定无法保存」（支援者＝可以借给其他玩家的那个位置）。
#
#   客户端确实发了请求，但服务端没有 handler —— 落到 empty_responses 的 `{}`，
#   客户端读不到 `success` 就失败。实测日志：
#       << calls: [{'name': 'supporterSet', ...}, {'name': 'userSupporterCard', ...}]
#       -> {"success":true,"supporterSet":{}, ...}      ← 空对象
#
#   请求（dump.cs:485912 SupporterSetRequest）：
#       {supporter_type: int, card: {main, sub[], abilities[], user_partner_skill_id}}
#   响应（dump.cs:457529 SupporterSetResponseDto）：{"success": true}
#
#   存档落点（dump.cs 的 UserSupporterCard）：
#       state["userSupporterCard"] = {"deck": {...}, "front": {...}, "back": {...}}
#   三个槽对应 SupporterType.DECK=0 / FRONT=1 / BACK=2。
#   每个槽的形状（原存档实测）：
#       {"main": {user_card_id, card_id},
#        "sub":  [{user_card_id, card_id}],
#        "abilities": ["<user_ability_id>"],
#        "operator_id": "", "user_partner_skill_id": "", "time": {"update": 0}}
#
#   ★ `main`/`sub` 必须带 card_id —— 和 deckSet 同一个道理（dump.cs 的
#     CardSorter 会拿 card_id 查 master，只有 user_card_id 会落空变 null）。
def _h_supporter_set(state, data):
    """supporterSet - 支援者设定（DECK=0 / FRONT=1 / BACK=2）。"""
    d = data if isinstance(data, dict) else {}
    st = d.get("supporter_type")
    if st is None:
        st = d.get("supporterType")
    card = d.get("card") or d.get("_card") or {}
    print("[supporter] supporterSet type=%r card_keys=%s 请求keys=%s"
          % (st, list(card) if isinstance(card, dict) else card, list(d)), flush=True)

    usc = state.get("userSupporterCard")
    if not isinstance(usc, dict):
        usc = {}
        state["userSupporterCard"] = usc

    # ★★★ 2026-10-30 实测：客户端传的是**字符串枚举名** `"DECK"`，不是数字 0。
    #   日志原样：
    #       [supporter] supporterSet type='DECK' ...
    #   一开始只认 0/1/2，'DECK' 落进兜底分支按 deck 处理 —— 正好蒙对。
    #   但 FRONT/BACK 也会被当成 deck，把 deck 槽覆盖掉。所以两种形式都要认。
    _st = st.strip().upper() if isinstance(st, str) else st
    slot = {0: "deck", 1: "front", 2: "back",
            "DECK": "deck", "FRONT": "front", "BACK": "back"}.get(_st)
    if slot is None:
        try:
            slot = {0: "deck", 1: "front", 2: "back"}.get(int(st))
        except (TypeError, ValueError):
            slot = None
    if slot is None:
        print("[supporter] ★ 不认识的 supporter_type=%r，按 deck 处理" % (st,), flush=True)
        slot = "deck"

    # user_card_id -> card_id；卡池查不到的沿用旧值
    card_map = {}
    for c in ((state.get("userCard") or {}).get("cards") or []):
        if isinstance(c, dict) and c.get("user_card_id"):
            card_map[c["user_card_id"]] = c.get("card_id") or ""
    old = usc.get(slot) or {}
    for part in [old.get("main")] + list(old.get("sub") or []):
        if isinstance(part, dict) and part.get("user_card_id"):
            card_map.setdefault(part["user_card_id"], part.get("card_id") or "")

    def _card(ucid):
        return {"user_card_id": ucid, "card_id": card_map.get(ucid, "")}

    if not isinstance(card, dict):
        card = {}
    main = card.get("main") or ""
    subs = [s for s in (card.get("sub") or []) if s]
    abis = [a for a in (card.get("abilities") or []) if a]

    usc[slot] = {
        "main": _card(main) if main else {"user_card_id": "", "card_id": ""},
        "sub": ([_card(s) for s in subs]
                or [{"user_card_id": "", "card_id": ""}]),
        "abilities": abis,
        "operator_id": "",
        "user_partner_skill_id": card.get("user_partner_skill_id") or "",
        "time": {"update": 0},
    }
    print("[supporter] %s 已保存 main=%s sub=%d abilities=%d"
          % (slot, str(main)[:8], len(subs), len(abis)), flush=True)
    return {"success": True}


RESPONSE_HANDLERS["supporterSet"] = _h_supporter_set


# ---------------------------------------------------------------- 编队套装（预设）
#
# ★★★ 2026-10-30 用户报「保存编队套装无法正常使用」。
#
#   客户端实测发的是 `deckSetPreset`（不是 deckPresetSet / userDeckPresetSet）：
#       << calls: [{'name': 'deckSetPreset', ...}, {'name': 'userDeckPreset', ...}]
#   服务端没有 handler -> 落到 empty_responses 的 `{}` -> 客户端读不到 success。
#
#   请求（dump.cs:472665 DeckSetPresetRequest）：
#       { name: 队伍名(DECK1..), preset_id: 预设ID, preset_name: 预设名 }
#       ★ 不含队伍卡数据 —— 卡组本身还在 userDeck 里，这里只登记「这套叫什么、ID 是几」。
#   响应（dump.cs 的 DeckSetPresetResponseDto）：{"success": true}
#
#   应用预设走 `deckApplyPreset`（dump.cs:472448）：
#       { name: 队伍名, preset_id: 预设ID }
#
#   存档落点：state["userDeckPreset"] 里新增一个 `presets` 列表
#   （原结构里没有这个键，是给我们的私服用；客户端只拿 success，不读它）。
def _h_deck_set_preset(state, data):
    """deckSetPreset - 保存编队套装（预设名 + ID）。"""
    d = data if isinstance(data, dict) else {}
    print("[preset] deckSetPreset 请求体=%s"
          % json.dumps(d, ensure_ascii=False)[:400], flush=True)

    name = d.get("name") or d.get("_name") or ""
    pid = d.get("preset_id") or d.get("_preset_id") or ""
    pname = d.get("preset_name") or d.get("_preset_name") or ""
    print("[preset] name=%r preset_id=%r preset_name=%r"
          % (name, pid, pname), flush=True)

    # ★★★ 2026-10-30 第二次修正：预设必须写进 **userDeckPreset.deck**。
    #
    #   客户端读预设列表走的就是 `userDeckPreset`（dump.cs:460xxx）：
    #       UserDeckPresetResponseDto { UserDeckPresetDeckResponseData[] deck; }
    #       UserDeckPresetDeckResponseData { preset_id, preset_name,
    #                                        cards[], time{update} }
    #       UserDeckPresetDeckCardsResponseData { main{user_card_id,card_id},
    #                                             sub[]{...},
    #                                             user_ability_ids[] }
    #   存档里那个 `userDeckPreset` 的 `deck` 一直是 `[]`，所以界面永远空 ——
    #   这跟「保存没反应」完全吻合。（那个对象里还有 name/message/rank/honor
    #   等玩家资料字段，客户端解析这个 DTO 用不到，原样保留不动。）
    ud = state.get("userDeck") or {}
    cards = None
    for dk in (ud.get("deck") or []):
        if isinstance(dk, dict) and dk.get("deck_name") == name:
            cards = json.loads(json.dumps(dk.get("cards") or []))
            break
    if cards is None:
        print("[preset] ★ 存档里没有队伍 %r，无法保存预设" % (name,), flush=True)
        return {"success": False}

    # user_card_id -> [user_ability_id]，预设的每张卡要带 user_ability_ids
    ab_map = {}
    al = state.get("abilityList") or {}
    for row in (al.get("list") or []):
        if not isinstance(row, dict) or row.get("deck_name") != name:
            continue
        for c in (row.get("cards") or []):
            if isinstance(c, dict) and c.get("user_card_id"):
                ab_map[c["user_card_id"]] = [
                    (a.get("user_ability_id") if isinstance(a, dict) else a)
                    for a in (c.get("abilities") or [])
                    if (a.get("user_ability_id") if isinstance(a, dict) else a)]

    def _conv(slot):
        m = (slot or {}).get("main") or {}
        return {
            "main": {"user_card_id": m.get("user_card_id") or "",
                     "card_id": m.get("card_id") or ""},
            "sub": [{"user_card_id": (s or {}).get("user_card_id") or "",
                     "card_id": (s or {}).get("card_id") or ""}
                    for s in ((slot or {}).get("sub") or [])],
            "user_ability_ids": ab_map.get(m.get("user_card_id") or "", []),
        }

    pr = state.get("userDeckPreset")
    if not isinstance(pr, dict):
        pr = {}
        state["userDeckPreset"] = pr
    presets = pr.get("deck")
    if not isinstance(presets, list):
        presets = []
        pr["deck"] = presets

    entry = {"preset_id": pid, "preset_name": pname,
             "cards": [_conv(c) for c in cards], "time": {"update": 0}}
    for i, e in enumerate(presets):
        if isinstance(e, dict) and e.get("preset_id") == pid:
            presets[i] = entry
            break
    else:
        presets.append(entry)

    print("[preset] %s / %s 已存 %d 格（userDeckPreset.deck 共 %d 个）"
          % (name, pname, len(cards), len(presets)), flush=True)
    return {"success": True}


RESPONSE_HANDLERS["deckSetPreset"] = _h_deck_set_preset


def _h_deck_apply_preset(state, data):
    """deckApplyPreset - 应用编队套装（把预设的卡组写回 userDeck）。"""
    d = data if isinstance(data, dict) else {}
    print("[preset] deckApplyPreset 请求体=%s"
          % json.dumps(d, ensure_ascii=False)[:400], flush=True)

    name = d.get("name") or d.get("_name") or ""
    pid = d.get("preset_id") or d.get("_preset_id") or ""

    pr = state.get("userDeckPreset")
    presets = pr.get("deck") if isinstance(pr, dict) else []
    ent = None
    for e in (presets or []):
        if isinstance(e, dict) and e.get("preset_id") == pid:
            ent = e
            break
    if not ent:
        print("[preset] ★ 没有预设 %r，无法应用" % (pid,), flush=True)
        return {"success": False}

    def _back(pc):
        m = (pc or {}).get("main") or {}
        return {
            "main": {"user_card_id": m.get("user_card_id") or "",
                     "card_id": m.get("card_id") or ""},
            "sub": [{"user_card_id": (s or {}).get("user_card_id") or "",
                     "card_id": (s or {}).get("card_id") or ""}
                    for s in ((pc or {}).get("sub") or [])],
        }

    ud = state.get("userDeck")
    if not isinstance(ud, dict):
        return {"success": False}
    for dk in (ud.get("deck") or []):
        if isinstance(dk, dict) and dk.get("deck_name") == name:
            dk["cards"] = [_back(pc) for pc in (ent.get("cards") or [])]

            # 贴纸也一起恢复：预设里的 user_ability_ids -> abilityList
            by_ucid = {}
            for pc in (ent.get("cards") or []):
                u = ((pc or {}).get("main") or {}).get("user_card_id")
                if u:
                    by_ucid[u] = [
                        (a if isinstance(a, str)
                         else (a or {}).get("user_ability_id"))
                        for a in ((pc or {}).get("user_ability_ids") or [])]
            al = state.get("abilityList") or {}
            for row in (al.get("list") or []):
                if not isinstance(row, dict) or row.get("deck_name") != name:
                    continue
                for c in (row.get("cards") or []):
                    u = c.get("user_card_id") if isinstance(c, dict) else None
                    if u in by_ucid:
                        c["abilities"] = [{"user_ability_id": x}
                                          for x in by_ucid[u] if x]
                break

            _recalc_deck_power(state)
            print("[preset] %s <- %s (%s) 恢复 %d 格"
                  % (name, pid, ent.get("preset_name"), len(dk["cards"])),
                  flush=True)
            return {"success": True}
    print("[preset] ★ 存档里没有队伍 %r" % (name,), flush=True)
    return {"success": False}


RESPONSE_HANDLERS["deckApplyPreset"] = _h_deck_apply_preset


# ---------------------------------------------------------------- 待机室（卡仓库）
#
# ★★★ 2026-10-30 用户报「让正常成员待机没有正常运行」。
#
#   客户端实测发的是 `cardPutAway`，服务端没有 handler -> 落到 empty_responses
#   的 `{}` -> 客户端读不到 success -> 操作被丢弃，成员没进待机室。
#
#   请求（dump.cs:470824 CardPutAwayRequest）：
#       { user_card_ids: ["<user_card_id>", ...] }
#   响应（dump.cs:439151 CardPutAwayResponseDto）：{"success": true}
#
#   存档落点：从 state["userCard"].cards 移到 state["userCardStorage"].cards。
#   每张卡要**原样搬**（保留 level/phase/skill_levels/memory_board），
#   只搬 user_card_id 会变成空壳 -> 待机室里显示「?」。
def _h_card_put_away(state, data):
    """cardPutAway - 把卡放进待机室。"""
    d = data if isinstance(data, dict) else {}
    ids = d.get("user_card_ids") or d.get("_user_card_ids") or []
    print("[storage] cardPutAway 请求 %d 张: %s"
          % (len(ids), [str(x)[:8] for x in ids[:6]]), flush=True)
    if not ids:
        return {"success": False}

    want = set(ids)
    uc = state.get("userCard")
    if not isinstance(uc, dict):
        return {"success": False}
    cards = uc.get("cards") or []
    moved = [c for c in cards
             if isinstance(c, dict) and c.get("user_card_id") in want]
    if not moved:
        print("[storage] ★ 没有匹配的卡", flush=True)
        return {"success": False}

    uc["cards"] = [c for c in cards
                   if not (isinstance(c, dict) and c.get("user_card_id") in want)]

    cs = state.get("userCardStorage")
    if not isinstance(cs, dict):
        cs = {"limit": 1000, "cards": []}
        state["userCardStorage"] = cs
    lst = cs.get("cards")
    if not isinstance(lst, list):
        lst = []
        cs["cards"] = lst
    lst.extend(json.loads(json.dumps(moved)))

    print("[storage] 移入 %d 张，userCard 剩 %d，待机室 %d"
          % (len(moved), len(uc["cards"]), len(lst)), flush=True)
    return {"success": True}


RESPONSE_HANDLERS["cardPutAway"] = _h_card_put_away


def _h_card_take_out(state, data):
    """cardTakeOut - 从待机室把卡拿回队伍列表（用户点「唤出」）。"""
    d = data if isinstance(data, dict) else {}
    ids = (d.get("user_card_ids") or d.get("_user_card_ids")
           or d.get("user_card_id") or d.get("_user_card_id") or [])
    if isinstance(ids, str):
        ids = [ids]
    print("[storage] cardTakeOut 请求 %d 张: %s"
          % (len(ids), [str(x)[:8] for x in ids[:6]]), flush=True)
    if not ids:
        return {"success": False}

    want = set(ids)
    cs = state.get("userCardStorage") or {}
    lst = cs.get("cards") if isinstance(cs, dict) else []
    lst = lst if isinstance(lst, list) else []
    moved = [c for c in lst
             if isinstance(c, dict) and c.get("user_card_id") in want]
    if not moved:
        print("[storage] ★ 待机室里没有匹配的卡", flush=True)
        return {"success": False}

    cs["cards"] = [c for c in lst
                   if not (isinstance(c, dict) and c.get("user_card_id") in want)]
    uc = state.get("userCard")
    if not isinstance(uc, dict):
        uc = {"cards": []}
        state["userCard"] = uc
    ucl = uc.get("cards")
    if not isinstance(ucl, list):
        ucl = []
        uc["cards"] = ucl
    ucl.extend(json.loads(json.dumps(moved)))

    print("[storage] 取出 %d 张，userCard %d，待机室 %d"
          % (len(moved), len(ucl), len(cs["cards"])), flush=True)
    return {"success": True}


RESPONSE_HANDLERS["cardTakeOut"] = _h_card_take_out


def _set_locked(cards, ucid, lock):
    for c in cards or []:
        if isinstance(c, dict) and c.get("user_card_id") == ucid:
            c["locked"] = bool(lock)
            return True
    return False


def _h_card_change_status(state, data):
    """cardChangeStatus - 主卡上锁/解锁。

    请求（dump.cs:470441 CardChangeStatusRequest）：{ user_card_id, lock }
    响应（dump.cs:9680 CardChangeStatusResponseDto）：{ success }
    """
    d = data if isinstance(data, dict) else {}
    ucid = d.get("user_card_id") or d.get("_user_card_id") or ""
    lock = d.get("lock")
    if lock is None:
        lock = d.get("_lock")
    ok = _set_locked(((state.get("userCard") or {}).get("cards")), ucid, lock)
    print("[card] cardChangeStatus %s lock=%r -> %s"
          % (str(ucid)[:8], lock, ok), flush=True)
    return {"success": ok}


RESPONSE_HANDLERS["cardChangeStatus"] = _h_card_change_status


def _h_card_change_status_storage(state, data):
    """cardChangeStatusStorage - 待机室里卡的 上锁/解锁。"""
    d = data if isinstance(data, dict) else {}
    ucid = d.get("user_card_id") or d.get("_user_card_id") or ""
    lock = d.get("lock")
    if lock is None:
        lock = d.get("_lock")
    ok = _set_locked(((state.get("userCardStorage") or {}).get("cards")),
                     ucid, lock)
    print("[card] cardChangeStatusStorage %s lock=%r -> %s"
          % (str(ucid)[:8], lock, ok), flush=True)
    return {"success": ok}


RESPONSE_HANDLERS["cardChangeStatusStorage"] = _h_card_change_status_storage


# ---------------------------------------------------------------- 交换所
#
# ★★★ 2026-10-30 用户报「交换所进不去，黑屏」。
#   客户端发 `exchangeGetCurrentItemList`，服务端没有 handler -> 返回 `{}`
#   -> 客户端拿不到 event_list -> 界面全黑。
#
#   响应（dump.cs:9840）：
#       ExchangeGetCurrentItemListResponseDto { event_list[] }
#       ...EventListResponseData { exchange_id, list[] }
#       ...ListResponseData { exchange_item_id, stock, monthly_stock,
#                             daily_stock, materials[], already_has }
#       ...MaterialsResponseData { exchange_material_id, quantity, stock,
#                                  consumption_type, type, item_id, key_item_id }
#
#   数据源：master `exchange` 表（1049 行），每行有 exchange_id + exchange_items[]。
_EXCHANGE_CACHE = [None]


def _exchange_event_list(state=None):
    """master exchange 表 -> event_list。

    ★★★ 2026-10-30 关键：`materials` **不能为空**！
      客户端 Home.ExchangeItemListVirtualCell.CalcExchangeMaxCount() 会取
      materials[0]，空表直接抛 ArgumentOutOfRangeException（List.get_Item）
      -> 交换所全黑。实测异常栈：
          at List`1[T].get_Item (Int32 index)
          at Home.ExchangeItemListVirtualCell.CalcExchangeMaxCount ()
          at Home.ExchangeDisplay.GetItemCells (Network.ExchangeInfo coinExchange)

    消耗数据在 exchange_items[].consumptions：
        { point[], set[], item[], multi_item[], quartz[],
          exchange_material[], paid_quartz[], key_item[], partner_pt[] }
    每项转成 MaterialsResponseData：
        { exchange_material_id, quantity, stock, consumption_type,
          type, item_id, key_item_id }
    """
    # 玩家持有量（用于 stock）
    owned_item = {}
    owned_mat = {}
    if isinstance(state, dict):
        for e in ((state.get("itemList") or {}).get("list") or []):
            if isinstance(e, dict) and e.get("item_id"):
                owned_item[e["item_id"]] = int(e.get("quantity") or 0)

    out = []
    cfg = _master_config()
    # ★★★ 2026-11-01 用户报「兑换所列表全空白」，实机验证时发现服务端
    #   其实下发了 **1049 个 exchange / 32142 件商品**，整个响应 **8.6 MB**，
    #   经 Cloudflare 隧道必然超时，客户端重试 3 次后放弃 —— 界面就只剩壳子。
    #
    #   master exchange 表每一行都有 `detail.term{start,end}` 和 `detail.is_hidden`：
    #       总 1049 / 过期 700 / 隐藏 167 / 当前有效 182（商品 3464 件）
    #   按这两个条件过滤后响应降到约 0.9 MB，客户端才吃得下。
    import time as _t
    _now = int(_t.time() * 1000)
    for r in (cfg.get("exchange") or {}).get("data") or []:
        if not isinstance(r, dict):
            continue
        _d = r.get("detail") or {}
        if _d.get("is_hidden"):
            continue
        _term = _d.get("term") or {}
        _end = int(_term.get("end") or 0)
        _start = int(_term.get("start") or 0)
        if _end and _end < _now:
            continue
        if _start and _start > _now:
            continue
        items = []
        for it in (r.get("exchange_items") or []):
            if not isinstance(it, dict):
                continue
            iid = it.get("exchange_item_id")
            if not iid:
                continue

            mats = []
            con = it.get("consumptions") or {}
            if isinstance(con, dict):
                for em in (con.get("exchange_material") or []):
                    if not isinstance(em, dict) or not em.get("exchange_material_id"):
                        continue
                    mid = em["exchange_material_id"]
                    mats.append({
                        "exchange_material_id": mid,
                        "quantity": int(em.get("quantity") or 0),
                        # ★ 2026-11-07 兑换所显示「当前没有可兑换的道具」：
                        #   客户端按「能买几个」过滤，玩家没有兑换材料时
                        #   stock=0 会让整条商品被剔除，列表就空了。
                        #   这里给一个显示基准（999），真实消耗仍由兑换
                        #   接口按存档里的实际持有量校验，不会被刷。
                        "stock": max(int(owned_mat.get(mid, 0) or 0), 999),
                        "consumption_type": "exchange_material",
                        "type": "",
                        "item_id": "",
                        "key_item_id": "",
                    })
                for k in ("item", "key_item", "point", "quartz",
                          "paid_quartz", "partner_pt", "multi_item", "set"):
                    for x in (con.get(k) or []):
                        if not isinstance(x, dict):
                            continue
                        _iid = x.get("item_id") or ""
                        _kid = x.get("key_item_id") or ""
                        if not _iid and not _kid and not x.get("quantity"):
                            continue
                        mats.append({
                            "exchange_material_id": "",
                            "quantity": int(x.get("quantity") or 0),
                            "stock": max(int(owned_item.get(_iid, 0) or 0), 999),
                            "consumption_type": k,
                            "type": str(x.get("type") or ""),
                            "item_id": _iid,
                            "key_item_id": _kid,
                        })

            # ★★★ 2026-11-01 用户报「兑换所列表全空白」。
            #
            #   `monthly_stock` / `daily_stock` 原来写死 0。反汇编
            #   `ExchangeItemDisplayBase.GetItemVirtualCells` @0x1CC356C：
            #
            #       01CC3668  ldr w8, [x20, #0x18]   ; stock
            #       01CC366C  cbz w8, #0x1cc3680     ; ==0 -> 售罄分支
            #       01CC3670  ldr w8, [x20, #0x1c]   ; monthly_stock
            #       01CC3674  cbz w8, #0x1cc3680     ; ==0 -> 售罄分支
            #       01CC3678  ldr w8, [x20, #0x20]   ; daily_stock
            #       01CC367C  cbnz w8, #0x1cc36a4    ; !=0 -> 正常渲染
            #
            #   三个库存必须**全部非 0**，客户端才走正常渲染分支。
            #   实测 master 里 exchange_cmn 的 stock=99、其余 item 也都有值，
            #   所以这里把两个周期库存对齐成同一个数值。
            _st = int(it.get("stock") or 0)
            # ★ 2026-11-19 塔兑换所（vtc_*）的 exchange_items 没有 stock 字段，
            #   下发 0 会让客户端判「已达到可兑换上限」（实测弹窗）。
            #   官方其它商品都有 stock（99），这里对缺失项给同样的显示基准。
            if _st <= 0:
                _st = 99
            items.append({
                "exchange_item_id": iid,
                "stock": _st,
                "monthly_stock": _st,
                "daily_stock": _st,
                "materials": mats,
                "already_has": False,
            })
        out.append({"exchange_id": r.get("exchange_id") or "", "list": items})
    return out


def _h_exchange_get_current(state, data):
    el = _exchange_event_list(state)
    n = sum(len(e["list"]) for e in el)
    nm = sum(len(i["materials"]) for e in el for i in e["list"])
    print("[exchange] exchangeGetCurrentItemList -> %d 个 exchange，%d 件商品，%d 条材料"
          % (len(el), n, nm), flush=True)
    return {"event_list": el}


RESPONSE_HANDLERS["exchangeGetCurrentItemList"] = _h_exchange_get_current


def _h_exchange_execute(state, data):
    """exchangeExecute - 兑换所实际兑换（dump.cs:473794 / 473809）。

    请求：{ exchange_id, exchange_item_id, amount }
    响应：ExchangeExecuteResponseDto（dump.cs:9835）
          { success, rewards, consumptions, new_dresses, new_characters,
            is_upper_limit, link, festival_cards }

    ★ 2026-11-19 虚拟塔兑换所：塔券库存存在 state.userExchangeMaterial
      （questEnd 首通/掉落时写入），这里按 master exchange_items 的
      consumptions 扣材料、按 reward 发货。塔券不足时 success=False，
      客户端显示失败/材料不足。
    """
    import battle_quest  # noqa: F401  (保证 reward 模板已加载)
    d = data or {}
    exchange_id = str(d.get("exchange_id") or "")
    item_id = str(d.get("exchange_item_id") or "")
    try:
        amount = int(d.get("amount") or 1)
    except (TypeError, ValueError):
        amount = 1
    amount = max(1, min(amount, 10))
    cfg = _master_config()
    row = None
    for r in (cfg.get("exchange") or {}).get("data") or []:
        if isinstance(r, dict) and r.get("exchange_id") == exchange_id:
            row = r
            break
    item = None
    if isinstance(row, dict):
        for it in (row.get("exchange_items") or []):
            if isinstance(it, dict) and it.get("exchange_item_id") == item_id:
                item = it
                break
    if not isinstance(item, dict):
        print("[exchange] exchangeExecute 未找到 %s / %s" % (exchange_id, item_id),
              flush=True)
        return {"success": False}
    con = item.get("consumptions") or {}
    # ---- 扣除 exchange_material（塔券等）
    need = {}
    for em in (con.get("exchange_material") or []):
        if not isinstance(em, dict):
            continue
        mid = em.get("exchange_material_id") or ""
        q = int(em.get("quantity") or 0) * amount
        if mid and q > 0:
            need[mid] = need.get(mid, 0) + q
    have = state.get("userExchangeMaterial")
    if not isinstance(have, dict):
        have = {}
        state["userExchangeMaterial"] = have
    for mid, q in need.items():
        if int(have.get(mid) or 0) < q:
            print("[exchange] 材料不足 %s 需要 %d 持有 %d"
                  % (mid, q, int(have.get(mid) or 0)), flush=True)
            return {"success": False, "is_upper_limit": False}
    mats = []
    for mid, q in need.items():
        have[mid] = int(have.get(mid) or 0) - q
        mats.append({"exchange_material_id": mid, "quantity": q})
    # ---- 扣除 item / quartz（goldenticket 之类可能走 item 消耗）
    used_items = []
    item_list = ((state.get("itemList") or {}).get("list") or [])
    for x in (con.get("item") or []) + (con.get("multi_item") or []):
        if not isinstance(x, dict):
            continue
        iid = x.get("item_id") or ""
        q = int(x.get("quantity") or 0) * amount
        if not iid or q <= 0:
            continue
        cur = 0
        for e in item_list:
            if isinstance(e, dict) and e.get("item_id") == iid:
                cur = int(e.get("quantity") or 0)
                if cur < q:
                    print("[exchange] 道具不足 %s 需要 %d 持有 %d"
                          % (iid, q, cur), flush=True)
                    return {"success": False}
                e["quantity"] = cur - q
                used_items.append({"item_id": iid, "quantity": q})
                break
        else:
            print("[exchange] 道具不足 %s" % iid, flush=True)
            return {"success": False}
    used_quartz = []
    for qz in (con.get("quartz") or []):
        q = int((qz or {}).get("quantity") or 0) * amount
        if q <= 0:
            continue
        _add_quartz(state, -q) if False else None  # 不扣宝石（私服免）
    # ---- 发奖（amount 次）
    reward = json.loads(json.dumps(item.get("reward") or {}))
    got = {}
    for _ in range(amount):
        try:
            g = _grant_reward(state, reward)
            for k, v in (g or {}).items():
                got[k] = got.get(k, 0) + int(v)
        except Exception as _exc:
            print("[exchange] 发奖失败: %r" % (_exc,), flush=True)
    print("[exchange] exchangeExecute %s/%s x%d -> %s（扣 %s）"
          % (exchange_id, item_id, amount, got, mats), flush=True)
    return {
        "success": True,
        "rewards": reward,
        "consumptions": {
            "point": [], "set": [], "item": used_items, "multi_item": [],
            "quartz": used_quartz, "exchange_material": mats,
            "paid_quartz": [], "key_item": [], "partner_pt": [],
        },
        "new_dresses": [],
        "new_characters": [],
        "is_upper_limit": False,
        "link": None,
        "festival_cards": [],
    }


RESPONSE_HANDLERS["exchangeExecute"] = _h_exchange_execute


def _h_ability_unset(state, data):
    """abilityUnset - 从所有卡里移除指定 user_ability_id。"""
    d = data if isinstance(data, dict) else {}
    ids = set(d.get("user_ability_ids") or [])
    if not ids:
        return {"success": True}
    al = _ensure_ability_list(state)
    n = 0
    for row in (al.get("list") or []):
        for c in ((row or {}).get("cards") or []):
            if not isinstance(c, dict):
                continue
            old = c.get("abilities") or []
            keep = [a for a in old
                    if (a.get("user_ability_id") if isinstance(a, dict) else a)
                    not in ids]
            n += len(old) - len(keep)
            c["abilities"] = keep
    sd = state.get("userSpiritDeck") or {}
    for deck in (sd.get("spirit_deck") or []):
        for ch in (deck.get("characters") or []):
            for c in ((ch or {}).get("cards") or []):
                if isinstance(c, dict) and c.get("user_ability_ids"):
                    c["user_ability_ids"] = [x for x in c["user_ability_ids"]
                                             if x not in ids]
    print("[ability] abilityUnset 移除 %d 张" % n, flush=True)
    return {"success": True}


RESPONSE_HANDLERS["abilityUnset"] = _h_ability_unset


def _h_spiritdeck_set(state, data):
    """spiritdeckSet - 大奖赛队伍编成的保存（PvpDeckDisplay._SaveDeck）。

    ★ 它走的不是 pvpDeckSet，而是 spiritdeckSet：
      PvpDeckSetConnection : AbstractMeloApiConnection<
          SpiritdeckSetResponseDto, AbilitySpiritDeckMultiSetResponseDto>
      构造参数 (name, members, abilities) —— 两个请求在同一批里发。

    请求（SpiritdeckSetRequest，dump.cs:483838）：
        {"name": "<DeckType>",
         "characters": [{"cards": [{"user_card_id": "...", "formation": 1|2|3}]}]}

    响应（SpiritdeckSetResponseDto，dump.cs:455649）：{"success": true}

    原来没有这个 handler，请求落到空桩 -> success 缺失 -> 保存不生效
    （「大奖赛队伍系统逻辑没跑完整」）。
    """
    name = (data or {}).get("name") or ""
    chars_in = (data or {}).get("characters") or []
    if not name:
        print("[spiritdeck] 缺 name，忽略", flush=True)
        return {"success": False}

    # user_card_id -> card_id（请求里只带 user_card_id）
    id2card = {}
    uc = state.get("userCard")
    if isinstance(uc, dict):
        for c in (uc.get("cards") or []):
            if isinstance(c, dict) and c.get("user_card_id"):
                id2card[c["user_card_id"]] = c.get("card_id") or ""

    # card_id -> initial_parameter 之和，同 (角色,站位) 去重时挑高的那张；
    # 同时收 spirit_deck_type（决定这张卡能不能坐上场位）。
    # 只在本函数里构建一次，避免每张卡都遍历 1,611 行 card 表。
    card_pow = {}
    card_sdt = {}
    for r in ((_master_config().get("card") or {}).get("data") or []):
        if not isinstance(r, dict):
            continue
        par = r.get("initial_parameter")
        _cid = r.get("card_id") or ""
        card_pow[_cid] = (
            sum(v for v in par.values() if isinstance(v, int))
            if isinstance(par, dict) else 0)
        card_sdt[_cid] = r.get("spirit_deck_type")

    sd = state.get("userSpiritDeck")
    if not isinstance(sd, dict):
        sd = {"current": name, "spirit_deck": [],
              "defense": name, "defense_gp": name, "max_power": 0}
        state["userSpiritDeck"] = sd

    # 旧贴纸列表按 user_card_id 保留（另一个请求改的是这一列）
    old_ab = {}
    for deck in (sd.get("spirit_deck") or []):
        if not isinstance(deck, dict):
            continue
        for ch in (deck.get("characters") or []):
            for c in ((ch or {}).get("cards") or []):
                if isinstance(c, dict) and c.get("user_card_id"):
                    old_ab[c["user_card_id"]] = c.get("user_ability_ids") or []

    # ★★★ 2026-10-24 修正：**一个 characters[i] = 一个角色，不是一个卡**。
    #
    #   客户端 UserPvpDeckMemberInfo..ctor(UserSpiritDeckSpiritDeckCharactersResponseData)
    #   @0x19B19C8 是这么定 characterId 的：
    #       0x019B1A64  ldr  x0, [x8, #0x18]   ; cards[0].card_id
    #       0x019B1A98  mov  w1, wzr           ; startIndex = 0
    #       0x019B1A94  mov  w2, #3            ; length     = 3
    #       0x019B1AA0  bl   #0x2594B74       ; string.Substring(0, 3)
    #       0x019B1AA4  str  x0, [x19, #0x10]  ; characterId = card_id[:3]
    #   即 characterId = card_id 前三位（`nat_02_red_030` -> `nat`），也就是
    #   **角色 ID**。之后它把 cards[] 里的每一张按
    #       0x019B1B18  bl #0x2B09A40          ; Dictionary.Add(formation, cardInfo)
    #   塞进 `Dictionary<TeamFormationType, UserPvpDeckCardInfo>` ——
    #   **同一个 character 里同为 FRONT 的两张卡会抛
    #   ArgumentException: An item with the same key has already been added.**
    #
    #   ★★★ 2026-10-24 第三次修正 —— 用户给出的规则：
    #     **「大奖赛的卡槽有 9 张，上场 3 张」**
    #   9 = 3 个角色 × 3 个站位（FRONT / BACK / ASSIST），
    #   上场 3 = 3 个 FRONT。所以 `characters` 的语义是「角色」，
    #   每个角色的 cards 字典最多 3 项，key 是站位。
    #
    #   前两版各错一半：
    #     · v1 自动把同角色多余的卡挪到 BACK/ASSIST —— 结果 ASSIST 放的是
    #       自己的卡。PvpDeckEditMemberDto..ctor @0x1C9B220：
    #           0x01C9B32C  cmp  w21, #3          ; formation == ASSIST
    #           0x01C9B338  ldr  x0, [x20, #0x18] ; ASSIST 卡的 card_id
    #           0x01C9B34C  bl   #0x2594b74       ; Substring(0,3)
    #           0x01C9B350  str  x0, [x19, #0x20] ; assistCharacterId
    #       于是 assistCharacterId == characterId，界面报
    #       「pvp_deck.assist_category_same_warning / 其他组合已设置同系统
    #        的主辅助技能，因此无法选择」→ 玩家看到「辅助角色提示重复」。
    #     · v2 每角色只留 1 张 —— 把 9 个槽压成了 3 个。
    #
    #   正确策略：**按 (角色, 站位) 二维保留**。客户端发来哪个站位就存哪个，
    #   服务端绝不替它分配空槽 —— 一旦自己填 ASSIST 就会踩上面的雷。
    #   同 (角色, 站位) 重复时保留卡牌参数最高的那张（客户端 Dictionary.Add
    #   对同一 key 会抛 ArgumentException，必须去重）。
    #
    #   formation：TeamFormationType NONE=0 FRONT=1 BACK=2 ASSIST=3。
    #   JsonUtility 只认整数，缺字段落 FRONT。
    #
    # ★★★ 2026-10-25 实测（用户跑通 9 张的关键，两次踩坑记录）：
    #
    #   ① **客户端的 `characters` 语义确实是「角色」，3 个 character × 3 张卡
    #      是唯一被认可的形状。** 反过来写成「9 个 character × 1 张卡」时，
    #      UI 只把前 3 个渲染成三个 PAIR 的 1st，另外 6 个直接丢弃
    #      （实测：power 4419 的 9 character 数据，界面显示「三个 1st 都有，
    #      其余的都空」）。所以服务端永远按 3 组 × 最多 3 站位存。
    #
    #   ② **自动编队（PvpDeckSelectContent.ChangeRecommendDeck →
    #      CardSortUtil.CreateRecommendDeckPvp @0x212A538）只填 FRONT 和
    #      ASSIST，从不生成 formation=2（BACK）。** 证据：12:16:05 客户端
    #      自己保存的自动编队结果 = 6 张，formation 只有 {1:3, 3:3}、
    #      零个 2；算法处理完 type==1（战斗卡）后直接跳到 type==2（辅助卡），
    #      中间没有 BACK 段。
    #      -> 用户要的「9 张」必须由服务端/存档直接给出，不能指望自动编队。
    #
    #   ③ 辅助位（ASSIST）的三条硬约束（任何一条不满足就报
    #      pvp_deck.assist_category_same_warning）：
    #        a. ASSIST 卡的 card_id[:3] != 本 character 的 characterId
    #        b. 3 张 ASSIST 卡的 card_id[:3] 互不相同
    #        c. 3 张 ASSIST 卡的 pvp_passive_skills.skill1 互不相同
    #           （判重比较的是 SkillInfo.assistCategory <- pvp_passive_skill
    #            .category，见下方 2026-10-25 的另一段说明）
    #
    #   ④ 辅助位那两个橙色技能槽空着，**不是数据缺**：那 6 个技能的 id /
    #      name / icon_resource_id 全在（如 hammer_black_s_darkness），
    #      release_count 也已经是 1。真正空的是 `pvp_passive_skill.effect_list`
    #      ——536 行全空（从客户端缓存反推出来的骨架，没抓回效果列表）。
    slots = {}
    order = []
    for ch in chars_in:
        for c in ((ch or {}).get("cards") or []):
            if not isinstance(c, dict):
                continue
            ucid = c.get("user_card_id") or ""
            if not ucid:
                continue
            cid = id2card.get(ucid, "")
            char_id = cid[:3] if len(cid) >= 3 else cid
            form = c.get("formation")
            if not isinstance(form, int):
                form = 1
            # ★★★ 2026-10-24 用户给出的完整规则（必须跑通）：
            #
            #   大奖赛 赛季赛 / 代表赛：
            #       9 个卡位  = 3 个角色 × 3 个站位（FRONT / BACK / ASSIST）
            #       3 个出击位 = 3 个 FRONT
            #
            #   第 1 特训场（玩家对战）：
            #       16 个卡位 = 4 个角色 × 4 个站位（NONE / FRONT / BACK / ASSIST）
            #       4 个出击位 = 4 个 FRONT
            #
            #   TeamFormationType（dump.cs:811346）正好是 4 个值：
            #       NONE=0  FRONT=1  BACK=2  ASSIST=3
            #   16 不是 4×3，必须把 NONE(0) 也算进去，否则永远凑不齐。
            #   所以这里**绝不能**把同角色的多张卡强制压成同一个站位。
            #
            #   CardSpiritDeckType（dump.cs:809574）：
            #       NONE   = 0   普通卡，任意站位
            #       BATTLE = 1   出击卡，坐 FRONT
            #       ASSIST = 2   辅助卡，坐 ASSIST
            #
            #   只纠正一种明显错误的组合：ASSIST 卡被放进了非 ASSIST 的站位。
            #   BATTLE 卡**不强制改** —— 它的 FRONT/BACK/NONE 由玩家自己在界面上
            #   摆，服务端一改就会把 16 张里同角色的多张挤到同一个 key 上，
            #   反而丢卡（v3 之前的实测就是丢在 Dictionary.Add 上）。
            _sdt = card_sdt.get(cid)
            if _sdt == 2 and form != 3:
                form = 3          # ASSIST 卡只能坐辅助位
            if char_id not in order:
                order.append(char_id)
            key = (char_id, form)
            entry = {
                "user_card_id": ucid,
                "card_id": cid,
                "user_ability_ids": list(old_ab.get(ucid) or []),
                "formation": form,
            }
            prev = slots.get(key)
            if prev is None:
                slots[key] = entry
            elif card_pow.get(cid, 0) > card_pow.get(prev["card_id"], 0):
                slots[key] = entry          # 同角色同站位，留参数高的

    new_chars = []
    for char_id in order:
        forms = sorted(f for (cid_, f) in slots if cid_ == char_id)
        new_chars.append({"cards": [slots[(char_id, f)] for f in forms]})

    # ★★★ 2026-10-25：**补齐 BACK，让「成员自动」也能填满 9 张**。
    #
    #   客户端的自动编队 CardSortUtil.CreateRecommendDeckPvp @0x212A538
    #   只生成 FRONT(1) 和 ASSIST(3)，**从来不生成 BACK(2)** —— 实测它保存的
    #   编队是 6 张，formation 只有 {1:3, 3:3}，零个 2。所以玩家点「成员自动」
    #   永远只能填 6 张，跟数据无关。
    #
    #   这里兜底：客户端发来不足 9 张时，给**缺 BACK 的角色**从它自己的
    #   BATTLE(type=1) 卡里补一张（优先战力高的、且未被本队使用）。
    #   已经有 BACK 的手动编队不受影响；凑满 9 张就停。
    _used_uc = {c["user_card_id"] for ch in new_chars for c in ch["cards"]}
    _battle_pool = {}
    for _c in ((state.get("userCard") or {}).get("cards") or []):
        if not isinstance(_c, dict):
            continue
        _uc = _c.get("user_card_id") or ""
        _cid = _c.get("card_id") or ""
        if not _uc or _uc in _used_uc:
            continue
        if card_sdt.get(_cid) != 1:      # 只拿战斗位卡，辅助卡不能坐 BACK
            continue
        _battle_pool.setdefault(_cid[:3], []).append(_c)
    for _lst in _battle_pool.values():
        _lst.sort(key=lambda c: -card_pow.get(c.get("card_id") or "", 0))

    for _ch in new_chars:
        if sum(len(x["cards"]) for x in new_chars) >= 9:
            break
        _forms = {x.get("formation") for x in _ch["cards"]}
        if 2 in _forms or 1 not in _forms:
            continue                     # 已有 BACK，或这个 character 没有 FRONT
        _chid = (_ch["cards"][0].get("card_id") or "")[:3]
        _cands = _battle_pool.get(_chid) or []
        if not _cands:
            continue
        _pick = _cands.pop(0)
        _puc = _pick.get("user_card_id")
        _ch["cards"].append({
            "user_card_id": _puc,
            "card_id": _pick.get("card_id") or "",
            "user_ability_ids": list(old_ab.get(_puc) or []),
            "formation": 2,
        })
        _ch["cards"].sort(key=lambda x: x["formation"])
        print("[spiritdeck] 自动补 BACK: %s -> %s"
              % (_chid, _pick.get("card_id")), flush=True)

    # ★★★ 2026-10-25：**把「纯 ASSIST 的 character」合并回它前面的 character**。
    #
    #   客户端自动编队发来的形状是 6 个 character：3 个「FRONT(+BACK)」+
    #   3 个「纯 ASSIST」，两者交替出现。但 UI 只有 3 个 PAIR，
    #   而 pvp_handlers._pvp_deck_cards 下发时是按 card_id[:3] 分组、
    #   只取 max_chars=3 个角色 —— 6 个 character 会被切成
    #       sio(FRONT+BACK) + mat(ASSIST) + non(FRONT+BACK) = 5 张
    #   玩家看到的就是「只编了 5 张」。
    #
    #   合并后：3 个 character × 3 站位（FRONT/BACK/ASSIST），
    #   客户端重读就是 9 张。幂等：已经是 3 个 character 的不受影响。
    if len(new_chars) > 3:
        _merged = []
        for _ch in new_chars:
            _forms = {x.get("formation") for x in _ch["cards"]}
            if 3 in _forms and 1 not in _forms and _merged:
                # 纯 ASSIST character：挂到前面那个角色上
                _host = _merged[-1]
                _hforms = {x.get("formation") for x in _host["cards"]}
                if 3 not in _hforms:
                    _host["cards"].extend(
                        c for c in _ch["cards"] if c.get("formation") == 3)
                    _host["cards"].sort(key=lambda x: x["formation"])
                    continue
            _merged.append(_ch)
        print("[spiritdeck] 合并 ASSIST character: %d -> %d 个角色"
              % (len(new_chars), len(_merged)), flush=True)
        new_chars = _merged

    target = None
    for deck in (sd.get("spirit_deck") or []):
        if isinstance(deck, dict) and deck.get("deck_name") == name:
            target = deck
            break
    if target is None:
        target = {"deck_name": name, "characters": [],
                  "time": {"update": 0}, "power": 0}
        sd.setdefault("spirit_deck", []).append(target)
    target["characters"] = new_chars

    _recalc_deck_power(state)          # 队伍一改就重算 power
    print("[spiritdeck] %s: %d characters, %d cards, power=%r"
          % (name, len(new_chars), sum(len(c["cards"]) for c in new_chars),
             target.get("power")),
          flush=True)
    return {"success": True}


RESPONSE_HANDLERS["spiritdeckSet"] = _h_spiritdeck_set


# 大奖赛的 GP 编队槽位数 —— 用户 2026-10-31：「大奖赛的 gp 编队只有 5 个 deck」。
# 客户端 `PvpDeckContent` 的 GP 页签只列 DECK1..DECK5，所以 defense_gp
# 只允许指向这五个；超出范围的 name 一律拒绝，避免指针指到一个界面上
# 根本看不见的编组（那会表现为「改了编组但战斗里还是旧的」）。
GP_DECK_NAMES = ("DECK1", "DECK2", "DECK3", "DECK4", "DECK5")


def _h_spiritdeck_select_gp_defense(state, data):
    """spiritdeckSelectGpDefense - 玩家在大奖赛编组界面选中的那一套。

    ★★★ 2026-10-31：这个 handler **一直不存在**。docs/HANDLER_GAPS.md 里
      记的是「裸 {}（最差）」。客户端 `PvpDeckContent.ChangeDeckCor`
      选完编组后调它，服务端不处理，于是 `userSpiritDeck.defense_gp`
      永远停在初始值 —— 玩家改的大奖赛编组**根本不会上场**。

    请求（SpiritdeckSelectGpDefenseRequest, dump.cs:483784）：
        {"name": "DECKx"}
    响应（SpiritdeckSelectGpDefenseResponseDto, dump.cs:455636）：
        {"success": true}

    注意它和 `spiritdeckSet` 是两件事：
        spiritdeckSet              → 保存某套编组的**内容**（characters）
        spiritdeckSelectGpDefense  → 改**指针**，决定哪一套被大奖赛使用
    只做前者不做后者，就是「存档里改了、战斗里没变」。
    """
    name = (data or {}).get("name") or ""
    if not name:
        print("[spiritdeck] selectGpDefense 缺 name，忽略", flush=True)
        return {"success": False}
    if name not in GP_DECK_NAMES:
        print("[spiritdeck] selectGpDefense 非法 name=%r（GP 只有 %s）"
              % (name, "/".join(GP_DECK_NAMES)), flush=True)
        return {"success": False}
    sd = state.get("userSpiritDeck")
    if not isinstance(sd, dict):
        sd = {"current": name, "spirit_deck": [],
              "defense": name, "defense_gp": name, "max_power": 0}
        state["userSpiritDeck"] = sd
    old = sd.get("defense_gp")
    sd["defense_gp"] = name
    print("[spiritdeck] defense_gp: %r -> %r" % (old, name), flush=True)
    return {"success": True}


def _h_spiritdeck_select_defense(state, data):
    """spiritdeckSelectDefense - PVP 防御编组的选择。

    和上面同一个缺口（HANDLER_GAPS 里也是裸 `{}`）。
    请求 SpiritdeckSelectDefenseRequest（dump.cs:483730）：{"name": "DECKx"}
    响应 SpiritdeckSelectGpDefenseResponseDto 同款：{"success": true}
    PVP 防御编组不受 5 个的限制（那是 GP 专属约束），这里只校验非空。
    """
    name = (data or {}).get("name") or ""
    if not name:
        print("[spiritdeck] selectDefense 缺 name，忽略", flush=True)
        return {"success": False}
    sd = state.get("userSpiritDeck")
    if not isinstance(sd, dict):
        sd = {"current": name, "spirit_deck": [],
              "defense": name, "defense_gp": name, "max_power": 0}
        state["userSpiritDeck"] = sd
    old = sd.get("defense")
    sd["defense"] = name
    print("[spiritdeck] defense: %r -> %r" % (old, name), flush=True)
    return {"success": True}


RESPONSE_HANDLERS["spiritdeckSelectGpDefense"] = _h_spiritdeck_select_gp_defense
RESPONSE_HANDLERS["spiritdeckSelectDefense"] = _h_spiritdeck_select_defense


def _h_favorite_set(state, data):
    """favoriteSet - お気に入りメンバーの設定。

    FavoriteSetRequest{character_ids} -> FavoriteSetResponseDto{success}。
    クライアントは同じバッチの中で続けて favoriteList を読み返すので、
    ここで state を更新すれば同じ応答の中で反映される
    (logs/requests.jsonl の 15:21:26 / 15:41:46 に実例がある)。
    """
    ids = [c for c in ((data or {}).get("character_ids") or []) if c]
    fl = state.get("favoriteList")
    if not isinstance(fl, dict):
        fl = state["favoriteList"] = {"list": [], "is_actually_empty": False,
                                      "allow_random": True}
    fl["list"] = [{"character_id": c} for c in ids]
    fl["is_actually_empty"] = not ids
    print(f"[favorite] -> {ids}", flush=True)
    return {"success": True}


RESPONSE_HANDLERS["favoriteSet"] = _h_favorite_set


def _favorite_ids(state) -> list:
    fl = state.get("favoriteList") or {}
    out = []
    for e in (fl.get("list") or []):
        if isinstance(e, dict) and e.get("character_id"):
            out.append(e["character_id"])
    return out


def _h_mypage_favorite_list(state, data):
    """mypageFavoriteList - ホーム画面に出すメンバー。

    MypageFavoriteListResponseDto (dump.cs:447026) は
        {list: [{character_id, dresses: [{dress_type, dress_id}]}],
         is_actually_empty, allow_random}
    で、`dresses` を持っているのはホームが実際に着せるから。

    favoriteSet が書き込む favoriteList とは **別の呼び出し** で、こちらは
    master_config に固定の 4 人 (miy/sio/wak/myu) が入っていた。そのため
    お気に入りを直美に変えても、ホームは先頭の miy を出し続けていた
    — 「存档は変わったのに看板娘が変わらない」の正体。
    """
    ids = _favorite_ids(state)

    cfg_rows = {}
    for row in ((_master_config().get("mypageFavoriteList") or {}).get("list") or []):
        if isinstance(row, dict) and row.get("character_id"):
            cfg_rows[row["character_id"]] = row.get("dresses") or []

    char_dresses = {}
    for c in ((state.get("userCharacter") or {}).get("characters") or []):
        if isinstance(c, dict) and c.get("character_id"):
            char_dresses[c["character_id"]] = c.get("dresses") or []

    out = []
    for cid in ids:
        dresses = char_dresses.get(cid) or cfg_rows.get(cid) or []
        out.append({"character_id": cid, "dresses": dresses})

    # ★ 2026-11-09 诊断：把每个看板娘下发的服装一起打出来，和 [profile] 那行对照
    print(f"[mypageFavorite] -> "
          f"{[(o['character_id'],
               [(d.get('dress_type'), d.get('dress_id')) for d in o['dresses']])
              for o in out]}", flush=True)
    if not out:
        # 誰も選んでいない: 空を返すとホームが立ち絵を出せないので既定 4 人を返す
        out = [{"character_id": k, "dresses": v} for k, v in cfg_rows.items()]
        return {"list": out, "is_actually_empty": True, "allow_random": True}

    fl = state.get("favoriteList") or {}
    return {"list": out, "is_actually_empty": False,
            "allow_random": bool(fl.get("allow_random", True))}


RESPONSE_HANDLERS["mypageFavoriteList"] = _h_mypage_favorite_list


def _h_favorite_random(state, data):
    """favoriteChangeRandomStatus - お気に入りのランダム表示を切り替える。

    FavoriteChangeRandomStatusRequest はパラメータなしのトグルで、
    FavoriteChangeRandomStatusResponseDto{allow_random} (dump.cs:9915) を返す。
    `{}` を返すと allow_random=false になり、ランダム表示が選べなくなる。
    """
    fl = state.get("favoriteList")
    if not isinstance(fl, dict):
        fl = state["favoriteList"] = {"list": [], "is_actually_empty": True,
                                      "allow_random": True}
    fl["allow_random"] = not bool(fl.get("allow_random", True))
    print(f"[favorite] allow_random -> {fl['allow_random']}", flush=True)
    return {"allow_random": fl["allow_random"]}


RESPONSE_HANDLERS["favoriteChangeRandomStatus"] = _h_favorite_random


def _h_character_set_dress(state, data):
    """characterSetDress - 着せ替え。

    CharacterSetDressRequest{character_id, dresses: [{dress_type, dress_id}]}
        -> CharacterSetDressResponseDto{success}   (dump.cs:9714)

    Two things go wrong if this is left unhandled:

    1. `success` is handed straight back as the connection's result
       (`<_StartCharacterSetDressConnection>b__32_0` @ 0x19D96C0 does
       `return dto.success`), so an unhandled `{}` reads as a failed change.

    2. The same batch re-reads `userCharacter`, so unless the new outfit is
       written into the overlay HERE, that reply carries the old `dresses` and
       the client snaps back to the previous outfit. Same write/read mismatch
       that made the 看板娘 look stuck.

    `dress_type` is a DressType *name* ("BODY"/"HAIR"/"FACE"), which is how
    userCharacter already spells it. Slots not mentioned in the request keep
    their current value, so a one-piece change does not clear the rest.
    """
    data = data or {}
    char_id = data.get("character_id") or ""
    if not char_id:
        print("[dress] characterSetDress 没有 character_id", flush=True)
        return {"success": False}

    uc = state.get("userCharacter")
    if not isinstance(uc, dict):
        src = _master_config().get("userCharacter")
        if not isinstance(src, dict):
            print("[dress] 没有 userCharacter 可用", flush=True)
            return {"success": False}
        state["userCharacter"] = uc = json.loads(json.dumps(src))

    # DressChangeFavoriteStatus uses `dresses`, the Photo/Vr variants use `list`
    incoming = data.get("dresses") or data.get("list") or []

    for c in uc.get("characters") or []:
        if not isinstance(c, dict) or c.get("character_id") != char_id:
            continue
        by_type = {}
        for d in c.get("dresses") or []:
            if isinstance(d, dict) and d.get("dress_type"):
                by_type[d["dress_type"]] = d.get("dress_id") or ""
        for d in incoming:
            if isinstance(d, dict) and d.get("dress_type"):
                by_type[d["dress_type"]] = d.get("dress_id") or ""
        c["dresses"] = [{"dress_type": t, "dress_id": v}
                        for t, v in by_type.items()]
        print(f"[dress] {char_id} -> "
              f"{[(d['dress_type'], d['dress_id']) for d in c['dresses']]}",
              flush=True)
        return {"success": True}

    print(f"[dress] {char_id} 不在 userCharacter 里", flush=True)
    return {"success": False}


RESPONSE_HANDLERS["characterSetDress"] = _h_character_set_dress


def _card_master_row(card_id):
    """card master row for an id (the table is ~1611 rows)."""
    for row in ((_master_config().get("card") or {}).get("data") or []):
        if isinstance(row, dict) and row.get("card_id") == card_id:
            return row
    return None


def _profile_battle_card(state, ref, owned_by_id):
    """Build one BattleCardDto from a deck slot's {user_card_id, card_id}.

    ProfileDeckInfo..ctor (0x186FFE0) and UserCardInfo..ctor (0x17053A4) both
    dereference their argument with no null branch: their `cbz` targets
    (0x1870164 / 0x17054B0) sit *past* the function's own `ret`, i.e. they are
    the shared `bl #0x15481A4` ThrowNullReferenceException block.
    BattleCardSkillLevelsInfo..ctor (0x1E0D488 -> 0x1E0D4C0) is the same shape.

    So a null `supporter.main` aborts ProfileInfo..ctor and the page never
    opens -- which is what the hardcoded `{"main": None}` did. Everything below
    is read from the account's own userCard row plus the card master, so no id
    is invented.
    """
    if not isinstance(ref, dict):
        return None
    row = owned_by_id.get(ref.get("user_card_id"))
    if row is None:
        return None
    card_id = row.get("card_id") or ref.get("card_id") or ""
    master = _card_master_row(card_id) or {}
    return {
        "user_card_id": row.get("user_card_id") or "",
        "card_id": card_id,
        "name": master.get("name") or "",
        "level": int(row.get("level") or 1),
        "phase": int(row.get("phase") or 1),
        "exp": int(row.get("exp") or 0),
        "skill_levels": row.get("skill_levels") or {
            "skill1": 1, "skill2": 0, "skill3": 0},
        "parameter": master.get("initial_parameter") or {
            "speed": 0, "health": 0, "attack": 0, "defense": 0},
        "memory_board": row.get("memory_board") or {},
        "spirit_board": row.get("spirit_board") or {},
        "resource_ids": [],
        "voice": [],
    }


def _h_profile_get(state, data):
    """profileGet - マイプロフィール画面。

    `{}` だと ProfileGetResponseDto の全フィールドが null になり、画面が開かない。
    特に supporter.main と favorite は cbz の飛び先が関数の ret より後ろ
    (= ThrowNullReferenceException ブロック) なので、null を返すと必ず落ちる。
    以前はここが `{"main": None}` 固定で、それがプロフィールが真っ白になる
    直接の原因だった。今は userDeck / userCard / card master から組む。

    current_honor は必ず非 null で返すこと。get_registeredUserHonorInfo が
    honor_id をこれと突き合わせて「装備中」を判定する。
    """
    # 联机：请求里带 user_id 就是看**别人**的资料（OtherProfileWindow）。
    # 下面组装响应的逻辑两边共用，只是换一份 state 来读。
    #
    # ★ 先记下「我是谁」—— state 马上会被换成对方的，而 friend_status
    #   是**两个人之间**的关系，光有对方算不出来。
    viewer_uid = ""
    try:
        viewer_uid = (_user_base(state) or {}).get("user_id") or ""
    except Exception:
        viewer_uid = ""
    state = _profile_target_state(state, data)
    ub = _user_base(state)
    # ★ 联机：资料字段以**独立的资料区**为准。
    #   查别人时上面已经把 state 换成了对方的存档，但那是 5 MB 的全量解析；
    #   好友列表翻一遍就是几百 MB。profiles.json 只有这几个字段，读它是常数开销。
    #   建档 / 改名 / 改签名 / 换照片都会同步过去（见 _sync_profile），
    #   所以两边一致；资料区里没有这个人时才回退到存档里的值。
    _tgt_uid = ub.get("user_id") or ""
    if _tgt_uid:
        _prof = profiles.get(_tgt_uid)
        if _prof:
            ub = dict(ub)          # 拷贝，别改到 state 里那份
            for _k in ("name", "message", "honor_id", "captain_birthday"):
                if _prof.get(_k) not in (None, ""):
                    ub[_k] = _prof[_k]
            if _prof.get("rank"):
                ub["rank"] = _prof["rank"]
            if _prof.get("best_photo_id"):
                ub["_best_photo_id"] = _prof["best_photo_id"]
    honor_src = state.get("userHonor") or _master_config().get("userHonor") or {}
    honors = honor_src.get("honors") or []

    owned = {}
    for c in ((state.get("userCard") or {}).get("cards") or []):
        if isinstance(c, dict) and c.get("user_card_id"):
            owned[c["user_card_id"]] = c

    # the deck the profile shows is the one currently selected
    decks = ((state.get("userDeck") or {}).get("deck")) or []
    current = (state.get("userDeck") or {}).get("current") or "DECK1"
    deck_cards = []
    for d in decks:
        if isinstance(d, dict) and d.get("deck_name") == current:
            deck_cards = d.get("cards") or []
            break
    if not deck_cards and decks:
        deck_cards = (decks[0] or {}).get("cards") or []

    main_ref = (deck_cards[0] or {}).get("main") if deck_cards else None
    supporter_main = _profile_battle_card(state, main_ref, owned)
    sub_cards = []
    for slot in deck_cards[1:]:
        c = _profile_battle_card(state, (slot or {}).get("main"), owned)
        if c:
            sub_cards.append(c)

    # The favorite panel: ProfileFavoriteInfo..ctor (0x1870270 -> 0x1870404) has
    # the same past-the-ret null trap, so this cannot be an empty object either.
    # `feeling` and `dress_type` are parsed as enum *names*, so they are copied
    # in the spelling userCharacter already uses (JOYFUL / BODY / HAIR / FACE).
    #
    # ★ 看板娘 = ホーム先頭の子。以前は userCharacter.characters の**先頭**を
    #   拾っていたが、あれは「持っている全キャラ」を id 順に並べただけなので
    #   どの存档でも必ず miy になり、ホームの看板娘（nao / yui / non …）と
    #   一致しなかった。今は favoriteList.list の先頭（= mypageFavoriteList が
    #   ホームに出す 1 人目）から引く。
    by_cid = {}
    for c in ((state.get("userCharacter") or {}).get("characters") or []):
        if isinstance(c, dict) and c.get("character_id"):
            by_cid[c["character_id"]] = c
    fav_char = None
    for _cid in _favorite_ids(state):
        if _cid in by_cid:
            fav_char = by_cid[_cid]
            break
    if fav_char is None:            # お気に入り未設定 → 旧挙動にフォールバック
        for c in ((state.get("userCharacter") or {}).get("characters") or []):
            if isinstance(c, dict) and c.get("character_id"):
                fav_char = c
                break
    favorite = {"character_id": "", "feeling": "", "intimacy": {}, "dresses": []}
    if fav_char:
        favorite = {
            "character_id": fav_char.get("character_id") or "",
            "feeling": fav_char.get("feeling") or "NORMAL",
            "intimacy": fav_char.get("intimacy") or {
                "level": 1, "exp": 0, "min": 0, "max": 0},
            "dresses": [{"dress_type": d.get("dress_type"),
                         "dress_id": d.get("dress_id")}
                        for d in (fav_char.get("dresses") or [])
                        if isinstance(d, dict) and d.get("dress_id")],
        }

    # ★ 2026-11-09 诊断：档案背景看板娘的服装到底下发了什么
    #   用户报「主页看板娘和档案的角色相同、衣服不同」。服务端这里和
    #   mypageFavoriteList 都读 userCharacter[].dresses，理论同源；
    #   先把这个值和 userCharacter 里全部槽位都打出来，重现一次就能对比。
    _fc = fav_char or {}
    print("[profile] favorite=%s dresses=%s | 各槽位 BODY: %s"
          % (favorite.get("character_id"),
             [(d.get("dress_type"), d.get("dress_id"))
              for d in (favorite.get("dresses") or [])],
             {k: next((d.get("dress_id") for d in (v or [])
                       if isinstance(d, dict) and d.get("dress_type") == "BODY"),
                      "")
              for k, v in _fc.items()
              if isinstance(v, list) and k.endswith("dresses")}),
          flush=True)

    # ★ 2026-11-06 诊断：确认客户端拿到的 best_photo_id 到底是不是空
    print("[profile] %r 的 best_photo_id=%r"
          % (ub.get("name"), state.get("_best_photo_id")), flush=True)
    return {
        "name": ub.get("name", ""),
        # 原本写死空串 —— 于是 userChangeMessage 存下来的签名永远显示不出来。
        # 改从 userBase 读，和 _h_change_message 写的键对应。
        "message": ub.get("message", ""),
        "rank": int(ub.get("rank") or 1),
        # ★ 空串 = 客户端一条都匹配不上 -> 称号页打不开，见 _pick_honor_id
        "current_honor": {"honor_id": _pick_honor_id(honors, ub.get("honor_id") or ""),
                          "vtc_rank": 0},
        "honor": honors,
        # ★ 原来是模板里的 FSUBEP —— 19 份存档**全都一样**，等于没有 ID。
        #   现在换成自己（或正在看的这个人）的 8 位账号码。
        #   查别人时走 _load_foreign_state()，那边没经过 _ensure_account_code，
        #   所以这里用 _account_code_of 自己算；查不到才回退存档里的值。
        "invitation_id": (_account_code_of(ub.get("user_id") or "")
                          or ub.get("invitation_id", "")),
        # ★ 2026-11-14：原来写死 0 —— 客户端「最终登录」永远显示 1970。
        #   现在从 saves.last_seen 取（毫秒），和好友列表同一个数据源。
        "last_access_time": _last_seen_ms(ub.get("user_id") or ""),
        # 我和被看的这个人之间是什么关系（FriendStatus，dump.cs:810547）。
        # 原来写死 0 = FRIEND，于是**任何人**的资料都显示成「好友」，
        # OtherProfileWindow 上的关注/取关按钮状态也是错的。
        # 看自己时 keep 0（客户端当自述用，别破坏它的显示）。
        "friend_status": (0 if (not ub.get("user_id") or ub.get("user_id") == viewer_uid)
                          else friends.status_between(viewer_uid,
                                                      ub.get("user_id") or "")),
        "grade_id": "",
        "deck": [],
        "supporter": {
            "main": supporter_main,
            "sub": sub_cards,
            "skill_ai_id": "",
            "formation": 0,
        },
        "favorite": favorite,
        # 最佳照片 —— DTO 里只有一个 user_photo_id（dump.cs:447915），
        # 照片本体在客户端侧（原来是 Firebase Storage，已随官方停服下线），
        # 服务端只记「选中的是哪一张」。由 photoUpdate 写入。
        # 没设置过时给 None：客户端对 best_photo 有判空（cbz）。
        "best_photo": ({"user_photo_id": _bp} if (_bp := state.get("_best_photo_id"))
                       else None),
        "is_top_tower_league": False,
        "is_top_tower_league_all": False,
        "captain_birthday": ub.get("captain_birthday"),
    }


RESPONSE_HANDLERS["profileGet"] = _h_profile_get


def _h_friend_search(state, data):
    """friendSearch - 用 ID 搜好友（游戏内那个搜索框）。

    请求 FriendSearchRequest{search_id}            （dump.cs:476251）
      字段就是 `string search_id` —— 客户端输入框的白名单里有
      0x30-0x39 / 0x41-0x5A / 0x61-0x7A（实测 InputValidate @0x1DC2BC4），
      所以 8 位 base32 的唯一码可以原样输进去。

    响应 FriendSearchResponseDto{user, card}       （dump.cs:444040）
      user = FriendSearchUserResponseData          （dump.cs:444090）
        {user_id, name, message, birthday, grade_id, friend_status,
         rank, honor:{honor_id, vtc_rank}, last_login, is_favorite,
         is_new_friend, is_top_tower_league, is_top_tower_league_all}
      card = FriendSearchCardResponseData          （dump.cs:444054）
        {card_id, user_card_id, attribute, card_type, rarity, phase,
         level, skill_levels{skill1,skill2,skill3}, memory_board}

    ★ 搜的就是唯一码。userBase.user_id 已经全量换成它了
      （tools/user_id_to_code.py，2026-10-16），所以 user_index 里
      存的键就是码，lookup 一次直达。

    ★ 搜不到时**不能回自己** —— 那是 profileGet 的做法（宁可显示自己也不给空白），
      但搜索框里搜一个不存在的 ID，客户端会弹「找不到」，回自己反而会让人
      以为搜到了自己。所以这里返回两个 null，让它走 _CreateFriendNotFoundPopup
      （FriendSearchResultDisplay 里那个）。

    ★ card 用对方**当前队伍的第一张卡**表示。字段按 DTO 逐个填齐，
      不留 null —— 这个工程里 null 对象是死机链的常客（见 FACT 的
      「空数组 = null」那一节）。
    """
    d = data if isinstance(data, dict) else {}
    raw = d.get("search_id") or d.get("_search_id") or ""
    print(f"[friend] friendSearch search_id={raw!r}", flush=True)

    # 玩家可能输成 7f3k-2m9q / 7F3K 2M9Q —— 归一化后才是索引里的键
    want = ""
    try:
        want = accounts.normalize_code(raw)
    except Exception:
        want = ""
    if not want:
        # ★ 2026-10-21 用户要求「好友搜索加一个账号昵称搜索」。
        #   输入不是 8 位账号码时当成昵称，去资料区（profiles.json）找。
        #   资料区是权威：玩家改名后别人搜到的必须是新名字，不能翻存档里
        #   那份可能过期的（和 profileGet 一样）。精确 > 前缀 > 包含。
        try:
            want = profiles.find_by_name(raw)
        except Exception as exc:
            print(f"[friend]   昵称查找失败 {raw!r}: {exc!r}", flush=True)
            want = ""
        if want:
            print(f"[friend]   昵称 {raw!r} -> {want}", flush=True)
        else:
            print("[friend]   search_id 既不是账号码也不是昵称", flush=True)
            return {"user": None, "card": None}

    save_key = user_index.lookup(want)
    if not save_key:
        print(f"[friend]   {want} 在索引里没有", flush=True)
        return {"user": None, "card": None}

    foreign = _load_foreign_state(save_key)
    if not foreign:
        print(f"[friend]   存档 {save_key} 读不出来", flush=True)
        return {"user": None, "card": None}

    ub = _user_base(foreign)
    viewer_uid = (_user_base(state) or {}).get("user_id") or ""

    # 资料区是权威（和 profileGet 一个道理）：昵称/签名改过之后，
    # 别人搜到看到的必须是新值，不能翻存档里那份可能过期的。
    prof = {}
    try:
        prof = profiles.get(want) or {}
    except Exception:
        prof = {}

    def pick(key, fallback=""):
        v = prof.get(key)
        if v not in (None, ""):
            return v
        return ub.get(key, fallback)

    # 称号：没设过就给个空形状而不是 None —— ProfileHonorInfo 那两个字段
    # 客户端是直接读的，null 会 NRE（_pick_honor_id 那边同样的教训）。
    honor_id = pick("honor_id") or ""
    if not honor_id:
        try:
            honors = ((foreign.get("userHonor") or {}).get("honors")) or []
            honor_id = _pick_honor_id(honors, "")
        except Exception:
            honor_id = ""

    # 关系状态：FRIEND=0 / FOLLOW=1 / FOLLOWER=2 / UNRELATED=3（dump.cs:810547）
    if not viewer_uid or viewer_uid == want:
        st = 0                       # 搜自己：当自述，别破坏客户端显示
    else:
        try:
            st = friends.status_between(viewer_uid, want)
        except Exception:
            st = 3

    user_out = {
        "user_id": want,
        "name": pick("name"),
        "message": pick("message"),
        "birthday": pick("captain_birthday") or "",
        "grade_id": pick("grade_id") or "",
        "friend_status": st,
        "rank": int(pick("rank") or 1),
        "honor": {"honor_id": honor_id, "vtc_rank": 0},
        # ★ 2026-11-14：原来写死 0 —— 搜索结果里的最后登录永远 1970。
        "last_login": _last_seen_ms(want),
        "is_favorite": False,
        "is_new_friend": False,
        "is_top_tower_league": bool(ub.get("is_top_tower_league")),
        "is_top_tower_league_all": bool(ub.get("is_top_tower_league_all")),
    }

    # 代表卡 = 对方当前队伍的第一格
    card_out = {
        "card_id": "", "user_card_id": "", "attribute": "RED",
        "card_type": "NORMAL", "rarity": 1, "phase": 1, "level": 1,
        "skill_levels": {"skill1": 1, "skill2": 1, "skill3": 1},
        "memory_board": {},
    }
    try:
        decks = ((foreign.get("userDeck") or {}).get("deck")) or []
        cur = ((foreign.get("userDeck") or {}).get("current")) or "DECK1"
        row = next((x for x in decks
                    if isinstance(x, dict) and x.get("deck_name") == cur), None)
        if row is None and decks:
            row = decks[0]
        slots = (row or {}).get("cards") or []
        ucid = ((slots[0] or {}).get("main") or {}).get("user_card_id") if slots else ""
        if ucid:
            owned = {}
            for c in ((foreign.get("userCard") or {}).get("cards") or []):
                if isinstance(c, dict) and c.get("user_card_id"):
                    owned[c["user_card_id"]] = c
            card = owned.get(ucid) or {}
            card_out["user_card_id"] = ucid
            card_out["card_id"] = card.get("card_id") or ""
            card_out["attribute"] = (card.get("attribute") or "RED")
            card_out["card_type"] = (card.get("card_type") or "NORMAL")
            for k in ("rarity", "phase", "level"):
                v = card.get(k)
                if isinstance(v, int) and v > 0:
                    card_out[k] = v
    except Exception as exc:
        print(f"[friend]   代表卡组装失败 {exc!r}", flush=True)

    print(f"[friend]   -> {user_out['name']!r} rank={user_out['rank']} "
          f"status={st} card={card_out['card_id']!r}", flush=True)
    return {"user": user_out, "card": card_out}


RESPONSE_HANDLERS["friendSearch"] = _h_friend_search


# ------------------------------------------------- VR水鉄砲 好友排行榜
#
# VrwaterGetRankingRequest  { sequence, _vr_water_stage_id, _offset, _limit }
# VrwaterGetRankingResponseDto {
#     int rank;      // 自己的名次
#     int count;     // 榜单总人数
#     VrwaterGetRankingListResponseData[] list;
# }
# list[] { user_id, name, rank, score,
#          honor {honor_id, vtc_rank},
#          card  {card_id, user_card_id, attribute, card_type, rarity, phase,
#                 level, skill_levels{skill1..3}, memory_board{...}} }
#
# ★ 2026-11-09：用户报「水铁炮关卡的好友排行榜没有显示」。
#   好友数据本来就有（friends.json 的 follows/followers，都是真实玩家），
#   每个玩家的水铁炮成绩也各自存在 user_states/<save_key>.json 的
#   userVrWaterStages 里 —— 只要把两边接上就能出真实榜单。
#   之前 vr_handlers.py 里那个只回自己一条的简化版被这里覆盖。
def _h_vrwater_ranking(state, data):
    d = data if isinstance(data, dict) else {}
    sid = (d.get("vr_water_stage_id") or d.get("stage_id") or "")

    me = _user_base(state) or {}
    my_uid = me.get("user_id") or ""

    def score_of(st):
        for r in (st or {}).get("userVrWaterStages") or []:
            if isinstance(r, dict) and r.get("vr_water_stage_id") == sid:
                try:
                    return int(r.get("score") or 0)
                except (TypeError, ValueError):
                    return 0
        return 0

    def name_of(uid, st=None):
        """资料区优先（改名后要显示新名），其次 userBase，最后兜底。"""
        try:
            p = profiles.get(uid) or {}
            if p.get("name"):
                return str(p["name"])
        except Exception:
            pass
        try:
            if st:
                n = (_user_base(st) or {}).get("name")
                if n:
                    return str(n)
        except Exception:
            pass
        return "队长"

    def honor_of(st):
        """玩家当前装备的称号（userBase.honor_id）。

        ★ 2026-11-11 用户报「水铁炮好友排行榜的标签没有更改，都是一样样的」：
          原来这里写死 honor_id=""，客户端只好对每一行都画默认「キャプテン」。
          存档里每个玩家的 userBase.honor_id 是各自设置过的称号
          （23078RKD5C=emb_default_cmn，25079RPDCC=emb_love-70_non 等），
          直接透传即可。
        """
        try:
            return str((_user_base(st) or {}).get("honor_id") or "")
        except Exception:  # noqa: BLE001
            return ""

    entries = [(my_uid, name_of(my_uid, state), score_of(state), state)]

    seen = {my_uid}
    for fn in (friends.follows_of, friends.followers_of):
        try:
            for u in fn(my_uid) or []:
                if not u or u in seen:
                    continue
                seen.add(u)
                sk = user_index.lookup(u)
                if not sk:
                    continue
                fst = _load_foreign_state(sk)
                if not fst:
                    continue
                entries.append((u, name_of(u, fst), score_of(fst), fst))
        except Exception as exc:  # noqa: BLE001
            print(f"[vrwaterRanking] 好友遍历失败 {exc!r}", flush=True)

    entries.sort(key=lambda x: -x[2])

    # ★★★ 2026-11-09：排行榜「界面空白」的真正根因不是服务端没收到请求，
    #   而是客户端解析响应时 NRE。手机 app_log 的异常栈：
    #     UserCardMemoryBoardInfo._SetUserCardInherence(MemoryBoardInherencesResponseData)
    #     UserCardMemoryBoardInfo..ctor(MemoryBoardDto, string)
    #     UserCardInfo..ctor(VrwaterGetRankingListCardResponseData)
    #     VrwaterGetRankingInfo..ctor(...)   ← 整条链断在这里
    #   反汇编 UserCardMemoryBoardInfo._SetUserCardInherence (RVA 0x1E0CF20)：
    #     0x1E0CF88  ldr  x1, [x19, #0x10]   ; cardId
    #     0x1E0CF90  bl   CardInfo.GetCardInfo(cardId)
    #     0x1E0CF94  cbz  x0, #0x1e0d068    ; 查不到 → 跳 NRE 桩 0x15481A4
    #   之前这里写死 card_id=""，必然查不到卡 → 每行都崩 → 列表空。
    #   现在改成取该玩家存档里第一张真实卡；取不到才用兜底卡（主表第 1 行）。
    #
    #   其它已核对的必填项（RVA 0x1706258 / 0x1F79798 / 0x1F79670）：
    #     card.skill_levels 为 null → 崩（0x17062CC），必须给；
    #     card.memory_board 为 null → 整段跳过（0x17062E8），安全；
    #     data.card / data.honor 为 null → 跳过，安全；
    #     data.list 为 null 或空数组 → 跳过，安全。
    _FALLBACK_CARD = "miy_01_red_001"

    # ★★★ 2026-11-09 用户报「水铁炮的排行榜头像不是存档自己的头像」★★★
    #
    #   上一版取的是 userCard.cards[0] —— 那是背包里的**第一张**，纯粹按存档
    #   内部的存放顺序，跟玩家在「支援卡（サポーターカード）」界面设的
    #   头像卡毫无关系。实测 23078RKD5C：
    #       userCard.cards[0]                    = non_04_green_175   ← 旧代码
    #       userSupporterCard.front.main.card_id = myu_55_blue_020    ← 玩家设的
    #   两个完全不是同一张。
    #
    #   真实的头像槽位在存档的 userSupporterCard 里，三个格子：
    #       front.main  {user_card_id, card_id}   ← 表（别人看到的就是这个）
    #       back.main   {user_card_id, card_id}   ← 里
    #       deck.main   {user_card_id, card_id}   ← 卡组模式，可以为空串
    #   优先级 front → back → deck → 背包第一张 → 兜底卡。
    #
    #   attribute / card_type / rarity 三个字段 userCard.cards 里**没有**，
    #   要从 master `card` 表按 card_id 查（DTO 里它们是枚举 int，
    #   VrwaterGetRankingListCardResponseData.attribute // 0x20 = Attribute）。
    _card_master = {}
    try:
        for _r in (_master_config().get("card") or {}).get("data") or []:
            if isinstance(_r, dict) and _r.get("card_id"):
                _card_master[_r["card_id"]] = _r
    except Exception:  # noqa: BLE001
        pass

    def _int(v, d=0):
        try:
            return int(v)
        except (TypeError, ValueError):
            return d

    def _profile_main_ref(st):
        """角色档案（profileGet）里那张卡的引用 —— main.py:7648 同一套取法。

        ★★★ 2026-11-09 用户「直接接入角色档案不好吗」★★★
          _h_profile_get 的 supporter.main 取的是
              userDeck.deck[当前卡组].cards[0].main
          排行榜必须给同一张，否则玩家会看到「档案一个样、排行榜另一个样」。
          实测 23078RKD5C 三个候选来源互不相同：
              userDeck 当前卡组第一格   wak_25_red_020      ← 档案，采用
              userSupporterCard.front  myu_55_blue_020
              userCard.cards[0]        non_04_green_175    ← 最初那版，全错
        """
        ud = st.get("userDeck") or {}
        decks = ud.get("deck") or []
        cur = ud.get("current") or "DECK1"
        row = next((d for d in decks
                    if isinstance(d, dict) and d.get("deck_name") == cur), None)
        if row is None and decks:
            row = decks[0]
        slots = (row or {}).get("cards") or []
        return (slots[0] or {}).get("main") if slots else None

    def _owned_cards(st):
        uc = st.get("userCard") or {}
        arr = uc.get("cards") if isinstance(uc, dict) else uc
        owned = {}
        for c in (arr or []):
            if isinstance(c, dict) and c.get("user_card_id"):
                owned[c["user_card_id"]] = c
        return owned

    def _card(st):
        """排行榜那一行的卡 —— 和「角色档案」完全同一个来源。"""
        st = st or {}
        owned = _owned_cards(st)

        ref = _profile_main_ref(st)
        battle = _profile_battle_card(st, ref, owned) or {}

        # 兜底顺序：支援卡 front → back → deck → 背包第一张。
        # 只有档案那张卡在该玩家背包里查不到时才走这里，避免整行空掉。
        if not battle:
            usc = st.get("userSupporterCard") or {}
            for slot in ("front", "back", "deck"):
                m0 = ((usc.get(slot) or {}).get("main")) or {}
                if isinstance(m0, dict) and m0.get("card_id"):
                    ref = m0
                    battle = _profile_battle_card(st, m0, owned) or {}
                    if battle:
                        break
        if not battle and owned:
            first = next(iter(owned.values()))
            ref = {"user_card_id": first.get("user_card_id"),
                   "card_id": first.get("card_id")}
            battle = _profile_battle_card(st, ref, owned) or {}

        cid = str(battle.get("card_id")
                  or (ref or {}).get("card_id") or "")
        ucid = str(battle.get("user_card_id")
                   or (ref or {}).get("user_card_id") or "")
        if not cid:
            cid = _FALLBACK_CARD

        m = _card_master.get(cid) or {}
        mb = battle.get("memory_board")
        if not isinstance(mb, dict):
            mb = {}
        inh = mb.get("inherences")
        if not isinstance(inh, dict):
            inh = {}
        sl = battle.get("skill_levels")
        if not isinstance(sl, dict):
            sl = {}

        return {
            "card_id": cid,
            "user_card_id": ucid or cid,
            "attribute": _int(m.get("attribute"), 0),
            "card_type": _int(m.get("card_type"), 0),
            "rarity": _int(m.get("rarity"), 0),
            "phase": _int(battle.get("phase"), 1),
            "level": _int(battle.get("level"), 1),
            "skill_levels": {
                "skill1": _int(sl.get("skill1"), 0),
                "skill2": _int(sl.get("skill2"), 0),
                "skill3": _int(sl.get("skill3"), 0),
            },
            "memory_board": {
                "parameter": mb.get("parameter") or {},
                "skills": mb.get("skills") or {},
                "skill_release_count": mb.get("skill_release_count") or {},
                "inherences": inh,
                "unlock": bool(mb.get("unlock")),
                "complete": bool(mb.get("complete")),
            },
        }

    out = []
    my_rank = 1
    for i, (uid, nm, sc, est) in enumerate(entries):
        if uid == my_uid:
            my_rank = i + 1
        out.append({
            "user_id": uid,
            "name": nm,
            "rank": i + 1,
            "score": sc,
            "honor": {"honor_id": honor_of(est), "vtc_rank": 0},
            "card": _card(est),
        })

    print(f"[vrwaterRanking] stage={sid!r} me={my_uid!r} "
          f"榜上 {len(out)} 人 我的名次={my_rank} "
          f"分数={[(r['name'], r['score']) for r in out]}", flush=True)
    return {"rank": my_rank, "count": len(out), "list": out}


RESPONSE_HANDLERS["vrwaterGetRanking"] = _h_vrwater_ranking


# ------------------------------------------------------- 最佳照片（photo*）
#
# 客户端设置「最佳照片」分三步（FireBaseUploader._Execute，dump.cs:812454）：
#
#   1. photoCreate   PhotoCreateRequest{character_id, photo_stage_id, dress_ids}
#                    -> PhotoCreateResponseDto{user_photo_id}        ← 服务端给 id
#   2. 把照片传到 Firebase Storage（gs://alterna-storage）
#   3. photoUpdate   PhotoUpdateRequest{user_photo_id, exists_to_storage,
#                                      best_photo}
#                    -> PhotoUpdateResponseDto{bool success}         ← 登记
#
# ★ 第 2 步的后端随官方停服一起没了（字面量里就是 gs://alterna-storage），
#   客户端连不上，于是整条链以
#       Firebaseへのアップロードかサーバへのuuid送信失敗
#   告终，界面弹「上传失败」。那一步在客户端里，服务端够不着。
#
# 这里补的是第 1、3 步：原来 photoCreate 根本没有 handler，落到空骨架，
# 客户端连 uuid 都拿不到 —— 连上传都不会开始。

def _photo_uid_candidates(state) -> list:
    """照片目录可能用到的所有用户 id，按优先级。

    ★ 2026-11-29 关键修复：客户端上传时 object name 里那段 userId **不是**
      userBase.user_id，而是 8 位邀请码（invitation_id）。实证：
        · photos/ff87190b —— 客户端上传落到这里，对应 F2560FGF 的 invitation_id
        · photos/a1917af93f23f1f949ff250a003ea10a —— 服务端 _ensure_photo_dir
          用 user_id 预建的 32 位目录，永远是空的
      而 _photo_file_exists 原来只拿 user_id 去查 → 对「user_id ≠ invitation_id」
      的账号（模板继承来的老号，如 NX789J）永远查不到文件 →
      userPhoto.exists_to_storage 恒 false → 客户端认为照片没上传成功。
      这里把三个候选都给出来，存在性检查逐个试、预建目录逐个建。
    """
    ub = state.get("userBase") if isinstance(state, dict) else None
    if not isinstance(ub, dict):
        return []
    out = []
    # ★ 不要加 parrot_user_id：模板里所有玩家都是同一个值（18392039），
    #   加进来会让所有人共用一个照片目录，exists 检查也会串号。
    for k in ("invitation_id", "user_id"):
        v = ub.get(k)
        if isinstance(v, str) and v and v not in out:
            out.append(v)
    return out


def _photo_file_exists_any(state, photo_id: str) -> bool:
    """照片文件是否在任一候选目录下。"""
    for uid in _photo_uid_candidates(state):
        if _photo_file_exists(uid, photo_id):
            return True
    return False


def _photo_rows(state):
    """把 state 里的 _user_photos 归一化成 dict 列表。

    ★ 2026-11-05：旧存档里 _user_photos 存的是纯 id 字符串（["a1b2..."]），
      新格式要带 character_id / photo_stage_id / create 才能喂给 userPhoto。
      这里两种都认，读的时候统一转成 dict，不主动改存档。
    """
    rows = state.get("_user_photos")
    if not isinstance(rows, list):
        rows = state["_user_photos"] = []
    # ★ 2026-11-06：exists_to_storage 必须**每次按磁盘实际文件重算**。
    #   上一版对 dict 记录原样透传，photoCreate 写进去的 false 就永远不变 ——
    #   22:16 实测文件已经落盘 169940 字节，userPhoto 仍回 false，客户端据此
    #   认为照片不在存储里，列表空、最佳照片框一直转圈。
    out = []
    for r in rows:
        if isinstance(r, dict):
            row = dict(r)
            row["exists_to_storage"] = _photo_file_exists_any(
                state, row.get("user_photo_id") or "")
            out.append(row)
        elif isinstance(r, str):
            out.append({"user_photo_id": r, "character_id": "",
                        "photo_stage_id": "",
                        "exists_to_storage": _photo_file_exists_any(state, r),
                        "create": 0})
    return out


def _h_photo_create(state, data):
    """photoCreate —— 生成一张照片 id 并记账。

    ★ 2026-11-05 用户报「之前几个版本的最佳照片都点不开了」：
      原来只 append 一个字符串 id，`userPhoto`（照片列表）又没有 handler，
      客户端打开「最佳照片」拿不到任何照片记录，界面直接点不开。
      现在存完整的 dict，并补上 userPhoto。

    ★ 2026-11-07 用户拍板方案 B（覆盖模式）：
      每次拍照复用同一个 base id，只把 `_<毫秒时间戳>` 版本后缀换掉，
      照片列表永远只有 1 条，磁盘上也永远只有 1 个 `<base>.jpg`。
      后缀不能省 —— 客户端下载前会按 user_photo_id 查本地缓存，
      id 完全不变的话它会一直显示旧图。
    """
    req = data if isinstance(data, dict) else {}
    # 建目录统一交给 _ensure_photo_dir（_state 每次请求都会调，这里再兜一次底）
    _ensure_photo_dir(state)
    rows = state.get("_user_photos")
    if not isinstance(rows, list):
        rows = state["_user_photos"] = []
    prev = ""
    if rows:
        last = rows[-1]
        prev = (last.get("user_photo_id") if isinstance(last, dict) else last) or ""
    base = _photo_base_id(prev) or uuid.uuid4().hex
    now_ms = int(time.time() * 1000)
    pid = "%s_%d" % (base, now_ms)
    rows[:] = [{
        "user_photo_id": pid,
        "character_id": req.get("character_id") or "",
        "photo_stage_id": req.get("photo_stage_id") or "",
        "exists_to_storage": False,
        "create": now_ms,
    }]
    # 之前设过最佳照片就跟着指向这张，否则 profileGet 仍返回旧 id
    if state.get("_best_photo_id"):
        state["_best_photo_id"] = pid
        _ub = _user_base(state)
        _ub["_best_photo_id"] = pid
        _sync_profile(_ub)
    return {"user_photo_id": pid}


def _h_user_photo(state, data):
    """userPhoto —— 照片列表（个人资料「最佳照片」入口的数据源）。

    UserPhotoResponseDto { photos: UserPhotoPhotosResponseData[] }
        user_photo_id / character_id / photo_stage_id /
        exists_to_storage / best_photo / time{create}
    （dump.cs:461459 / 461472 / 461490）

    ★ 2026-11-05：这个接口之前完全没注册 handler，客户端请求落到 catchall
      拿到空骨架 → 照片列表 0 条 → 「最佳照片」点不开。
    """
    best = state.get("_best_photo_id") or ""
    out = []
    for r in _photo_rows(state):
        pid = r.get("user_photo_id") or ""
        if not pid:
            continue
        # ★ 2026-11-30 用户报「朋友点完设最佳就卡住」：存档里有一条
        #   exists_to_storage=false 的旧记录（照片 id 属于别的账号，磁盘上没有
        #   对应文件）。客户端拿到这种 id 会去下载缩略图，404 后重试/等待，
        #   整个照片界面卡住 —— 而且连 photoCreate 都不会发出来。
        #   服务端这里只下发**磁盘上真实存在**的照片，坏记录直接不返回。
        if not r.get("exists_to_storage"):
            continue
        out.append({
            "user_photo_id": pid,
            "character_id": r.get("character_id") or "",
            "photo_stage_id": r.get("photo_stage_id") or "",
            "exists_to_storage": True,
            "best_photo": pid == best,
            "time": {"create": int(r.get("create") or 0)},
        })
    return {"photos": out}


def _h_photo_update(state, data):
    """photoUpdate —— 登记 / 取消最佳照片。

    best_photo=True 是「设成最佳」，False 是取消。exists_to_storage 表示
    照片在不在云端存储里 —— 我们这边永远是 false（Firebase 没了），
    但那个字段只是给客户端自己看的，服务端不据它做判断。
    """
    req = data if isinstance(data, dict) else {}
    pid = req.get("user_photo_id") or ""
    ub = _user_base(state)
    if pid and req.get("best_photo"):
        state["_best_photo_id"] = pid
        ub["_best_photo_id"] = pid
        _sync_profile(ub)
    elif pid and state.get("_best_photo_id") == pid:
        state.pop("_best_photo_id", None)
        ub.pop("_best_photo_id", None)
        _sync_profile(ub)
    return {"success": True}


def _h_photo_remove(state, data):
    """photoRemove —— 删掉一张照片（兼容旧的字符串 id 和新的 dict）。"""
    req = data if isinstance(data, dict) else {}
    pid = req.get("user_photo_id") or ""
    rows = state.get("_user_photos")
    if pid and isinstance(rows, list):
        rows[:] = [r for r in rows
                   if (r.get("user_photo_id") if isinstance(r, dict) else r) != pid]
    if pid and state.get("_best_photo_id") == pid:
        state.pop("_best_photo_id", None)
    return {"success": True}


RESPONSE_HANDLERS["photoCreate"] = _h_photo_create
RESPONSE_HANDLERS["photoUpdate"] = _h_photo_update
RESPONSE_HANDLERS["photoRemove"] = _h_photo_remove
RESPONSE_HANDLERS["userPhoto"] = _h_user_photo

# Which call names the overlay is allowed to own.
#
# The overlay wins over master_config forever once a key is seeded, so seeding
# the wrong key permanently shadows the config: a later fix to master_config
# stops propagating. That is exactly what happened when `abilityList` and
# `mypageGetMypageIcon` - which are read-only *queries*, not account state - got
# seeded with their old blank values and kept the client logging
# "Enum Parse Failed! type:DeckType value:" after the config had been fixed.
#
# Rule: only genuine account state goes in the overlay. Everything else is
# derived or static and must keep reading through to master_config.
USER_STATE_PREFIX = "user"
# Add names here (or register a handler) as each one gains real write support.
USER_STATE_EXTRA = set()


def owns_state(name: str) -> bool:
    return (name in STATE_HANDLERS or name in USER_STATE_EXTRA
            or name.startswith(USER_STATE_PREFIX))

STATE_PERSIST_EVERY = int(os.environ.get("AG2_STATE_PERSIST_EVERY", "1"))
_state_writes = {"n": 0}


DEFAULT_CONFIG = {
    "list_mode": "empty",          # "empty" | "url"
    # ★ 2026-12-04 纯净交付：原来写死开发机的内网地址。
    #   实际运行时由 octo_config.json 覆盖；这里只作兜底。
    "database_url": os.environ.get("AG2_DATABASE_URL", ""),
    "revision": 0,
}


def _octo_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(OCTO_CONFIG, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    except (OSError, json.JSONDecodeError):
        pass
    return cfg


def _proto(payload: bytes):
    return Response(content=payload, media_type="application/x-protobuf")


@app.get("/v1/revision/{app_id}")
async def octo_revision(app_id: str, request: Request):
    """The version check the client runs before deciding to update at all.

    OctoManager.<IsLatestDb>b__0 (0x217FE7C) computes

        isLatest = (serverRevision < 1) || (localDbRevision == serverRevision)

    so when this endpoint 404s the client falls back to 0, `0 < 1` holds, and
    it concludes it is already up to date -- the update never starts and
    /v1/list is never even requested (observed: a wiped install asked for
    nothing at all here).

    Answered with the same database protobuf /v1/list serves, so the revision
    is present no matter which field the client reads it from, and a stale
    local copy always compares as stale.
    """
    body = await request.body()
    data, src = _database_wire_bytes()
    if data is None:
        _log_octo(request, body, {"revision_for": app_id, "error": "pdb missing"})
        return Response(status_code=404)
    _log_octo(request, body, {
        "revision_for": app_id, "bytes": len(data), "source": src,
        "mode": "database",
    })
    return _proto(data)


@app.get("/v1/list/{app_id}/{revision}")
async def octo_list(app_id: str, revision: str, request: Request):
    cfg = _octo_config()
    mode = cfg.get("list_mode", "empty")

    # state is what tells the client whether to actually fetch: LATEST(3) most
    # likely reads as "you are already current", UPDATE(2) as "download this".
    state = int(cfg.get("state", octo_proto.UPDATE))

    if mode == "empty":
        body = octo_proto.encode_url_list([])
    elif mode == "url":
        body = octo_proto.encode_url_list(
            [
                octo_proto.encode_url(
                    revision=int(cfg.get("revision", 0)),
                    url=cfg["database_url"],
                    state=state,
                )
            ]
        )
    elif mode == "multi":
        # several entries, in case the client picks the highest revision it
        # does not already have
        entries = cfg["entries"]
        body = octo_proto.encode_url_list(
            [
                octo_proto.encode_url(
                    revision=int(e.get("revision", 0)),
                    url=e["url"],
                    state=int(e.get("state", octo_proto.UPDATE)),
                )
                for e in entries
            ]
        )
    elif mode == "database":
        # The client does NOT walk Url entries.
        #
        # OctoManager.StartDbUpdate hands whatever this endpoint returns
        # straight to DataManager.ApplyToDatabase, and that method's first act
        # is StaticSerializer.Deserialize<Database>(bytes) @ 0x1F50F80 on the
        # raw response -- the bytes argument is the callback parameter itself
        # (0x217FE38: mov x1, x20), never a downloaded bundle.
        #
        # So /v1/list has to answer with the database protobuf. A
        # UrlList{Url{...}} pointer deserialises into nothing usable, the local
        # database stays empty, every GetItemByName() returns null, and the
        # client never even reaches the cache check that would download a
        # missing bundle. That was the whole reason nothing downloaded.
        #
        # Cost control. The full database is 8.3 MB and gzip only gets it to
        # 4.9 MB -- it is mostly md5s and URLs -- which measures ~27 s over the
        # tunnel. Paying that on every boot is what stalled the phone that
        # already had the data. A device reporting the current revision does
        # not need the entries again, so it gets an empty diff instead.
        data, _src = _database_wire_bytes()
        try:
            local_rev = int(revision)
        except (TypeError, ValueError):
            local_rev = 0
        try:
            server_rev = int(cfg.get("revision", 0))
        except (TypeError, ValueError):
            server_rev = 0
        if data and server_rev > 0 and local_rev >= server_rev:
            # StartDbUpdate passes reset = (revision == 0) to ApplyToDatabase
            # (0x217FE40: cmp w8,#0 / cset w2,eq), so a non-zero local revision
            # takes the MERGE path and an empty assetBundleList leaves that
            # device's entries untouched.
            #
            # urlFormat is assigned rather than merged -- DataManager.SetUrls
            # stores it -- so it still has to travel in the stub, or the device
            # loses the base URL its bundle downloads are built from.
            body = octo_proto.encode_database(
                revision=server_rev,
                url_format=BUNDLE_URL_FORMAT,
            )
        else:
            body = data or b""
    else:
        body = b""

    entry = {
        "method": request.method,
        "path": request.url.path,
        "query": str(request.url.query),
        "client": request.client.host if request.client else None,
        "content_type": request.headers.get("content-type", ""),
        "headers": dict(request.headers),
        "body_len": 0,
        "body_text": None,
        "body_hex": "",
        "octo": {"app_id": app_id, "revision": revision, "mode": mode,
                 "resp_bytes": len(body),
                 # Prefix only. Once /v1/list started answering with the 8 MB
                 # database, hex-encoding the whole body put ~17 MB into
                 # requests.jsonl per request -- the file reached 252 MB before
                 # anyone looked. The prefix is enough to eyeball a protobuf.
                 "resp_hex": body[:64].hex(),
                 "resp_hex_len": len(body)},
    }
    raw = await request.body()
    entry["body_len"] = len(raw)
    _record(entry, raw)
    return _proto(body)


# ------------------------------------------------------- offline data source
#
# The post-shutdown offline build (6.0.3) shipped with a full Octo cache on the
# device:
#     files/octo/pdb/{appId}/{version}/octocacheevai   encrypted master database
#     files/octo/v1/{appId}/{tag}/{hexname}/{md5name}  plain UnityFS asset bundles
#
# appId=32 / version=16 match the client's own "Octo/OctoManager: Setup 32 with:
# version=16" line, so these files are schema-compatible with our 5.9.1 client.
#
# Key point: the asset bundles are UNENCRYPTED UnityFS, and the master database
# is decrypted by the client itself. Serving these bytes verbatim removes any
# need to reverse the crypto.

OFFLINE_ROOT = os.environ.get(
    "AG2_OFFLINE_ROOT",
    # ★ 这是**目录联接（Junction）**，不是普通目录：
    #     D:\ag2severs\octo_assets  ->  <离线树>\files\octo
    #   下面三处都按它拼，所以改资源位置时**只改 junction 指向**，
    #   tools\ 里另外 30 多个脚本也走这个路径，代码零改动。
    #   ⚠️ 2026-10-20：旧 target（百度网盘解压出来的那份）已经不存在，
    #   悬空的 junction 会让 os.path.exists() 返回 True 但列不出内容；
    #   离线树现在在 D:\ag2done\data\jp.co.cyberagent.alternajp\files\octo。
    #
    # ★ 2026-11-30：绝对路径 -> os.path.join(HERE, ...)，为迁移到 Linux 做准备。
    #   在 Windows 上 HERE 就是 D:\ag2severs，解析结果与原字面量完全一致，
    #   行为零变化。Linux 上只需保证 octo_assets 与 main.py 同目录即可。
    os.path.join(HERE, "octo_assets"),
)
PDB_FILE = os.path.join(OFFLINE_ROOT, "pdb", "32", "16", "octocacheevai")
# Plaintext (SecureFile Mode.Raw) database, produced by tools/build_raw_db.py.
#
# ⚠️ 2026-10-09：原来指向 D:\ag2work\ —— 那是「一次性排查脚本，可随时删」的目录。
#   文件被清掉后 _database_bytes() 会**静默**回退到 AES 原件，客户端解不开、
#   本地库变空、连一个 blob 请求都不发。requests.jsonl 里 10-08 一整天 71 条
#   外部请求的 resp_hex 全是 01bd55d3…（密文），10-02~10-07 那 238 条则是
#   08a003…，分界点就是文件消失的那天。放在临时目录 = 迟早再犯一次。
#   重建：uv run --with cryptography python tools/build_raw_db.py --verify
#
# ★ 2026-11-30：绝对路径 -> os.path.join(HERE, ...)，为迁移到 Linux 做准备。
#   Windows 上解析结果与原来的 D:\ag2severs\octocacheevai_raw 完全一致。
#   环境变量 AG2_PDB_RAW 可覆盖（迁移时不想放同目录可以用）。
PDB_RAW_FILE = os.environ.get(
    "AG2_PDB_RAW", os.path.join(HERE, "octocacheevai_raw"))

_blob_index = None
_blob_lock = None


def blob_index():
    """basename -> full path, built once (80k files, so only on first blob hit)."""
    global _blob_index, _blob_lock
    if _blob_index is not None:
        return _blob_index
    if _blob_lock is None:
        import threading
        _blob_lock = threading.Lock()
    with _blob_lock:
        if _blob_index is None:      # another thread may have won the race
            t0 = time.time()
            # ★ 2026-10-05：先试磁盘缓存。遍历 4.9 GB / 24 万个文件要 60~90 秒，
            #   而服务端每次重启都要重来一遍 —— 期间任何请求都被拖慢。
            #   缓存文件用资源树的 mtime 做指纹，树变了自动失效；
            #   要强制重建就设 AG2_BLOB_INDEX_REBUILD=1。
            # ⚠️ 缓存**必须放在 OFFLINE_ROOT 外面**：指纹取的是 OFFLINE_ROOT 的
            #    mtime，把文件写进这个目录会立刻改掉自己的指纹，
            #    下次启动必然判定失效（踩过这个坑）。
            _cache = os.path.join(os.path.dirname(os.path.abspath(OFFLINE_ROOT)),
                                  "blob_index.pkl")
            try:
                _root_mt = os.path.getmtime(OFFLINE_ROOT)
            except OSError:
                _root_mt = 0
            # ★ 2026-10-30：索引里多了「bundle 名」这一层，数据来自
            #   octocacheevai_raw，所以清单的 mtime 也必须进指纹 ——
            #   否则换了一份清单（bundle 增删）而资源树没动时，
            #   缓存会一直用旧的名字表，新资源照样 404。
            #   老缓存的 mt 是单个 float，跟元组比较必然不等，会自动重建一次。
            try:
                _pdb_mt = os.path.getmtime(PDB_RAW_FILE)
            except OSError:
                _pdb_mt = 0
            _fp = (_root_mt, _pdb_mt)
            if not os.environ.get("AG2_BLOB_INDEX_REBUILD"):
                try:
                    import pickle
                    with open(_cache, "rb") as fh:
                        blob = pickle.load(fh)
                    if blob.get("mt") == _fp and isinstance(blob.get("idx"), dict):
                        _blob_index = blob["idx"]
                        print("[offline] blob index loaded from cache: %d entries in %.2fs"
                              % (len(_blob_index), time.time() - t0), flush=True)
                        return _blob_index
                except (OSError, ValueError, ImportError, AttributeError, EOFError):
                    pass
            idx = {}
            # ★ 2026-10-05：这个 os.walk 是纯 Python 循环，**从不主动让出 GIL**。
            #   服务端一启动就在后台线程里跑它（见 _warm_blob_index），
            #   结果 245,556 个文件索引 60~90 秒期间，请求线程被饿死 ——
            #   玩家第一个 /api（72 MB 响应）来不及生成，客户端超时就退出了，
            #   表现就是「每次重启服务端后游戏进不去」。
            #   每 128 个目录 sleep 10 ms 让出 CPU，总开销约 +3 秒，
            #   但请求处理不再被阻塞。
            _walk_n = 0
            for dirpath, _dirs, files in os.walk(os.path.join(OFFLINE_ROOT, "v1")):
                _walk_n += 1
                if (_walk_n & 0x7F) == 0:
                    time.sleep(0.01)
                for fn in files:
                    idx.setdefault(fn, os.path.join(dirpath, fn))
                # Each TAG directory holds TWO files: the bundle itself, named
                # after its md5, and an 8-byte `.meta` the client writes beside
                # it. Taking files[0] grabbed the .meta and served 8 bytes of
                # garbage with a 200 for every objectName lookup.
                #
                # The directory name is hex('A' + objectName) -- the same string
                # the client substitutes for {o} in the database's urlFormat --
                # so a bundle fetch arrives as /v1/ab/<directory name> and must
                # resolve to the bundle, not to the directory. The bare
                # objectName is indexed too, in case the client sends that form.
                base = os.path.basename(dirpath)
                if not base:
                    continue
                try:
                    decoded = bytes.fromhex(base).decode("utf-8")
                except (ValueError, UnicodeDecodeError):
                    continue
                if not (decoded.startswith("A") and len(decoded) > 1):
                    continue    # not a TAG dir; buckets are "8", "A", "32", "v1"
                target = ""
                for fn in files:
                    if len(fn) == 32 and all(c in "0123456789abcdef" for c in fn):
                        target = os.path.join(dirpath, fn)
                        break
                if target:
                    idx.setdefault(base, target)
                    idx.setdefault(decoded[1:], target)

            # ★★ 2026-10-30 用户拍板方案 A：把 bundle 名也补进索引。
            #
            #   客户端请求闹钟语音有**两种形式**，实测日志：
            #       GET /v1/32/2/416272336B6B72/3e039dba...       <- 能返回
            #       GET /v1/32/2/416272336B6B72/vo_alm_air_03_246_alarm-01.wav   <- 404
            #   资源明明是同一个（磁盘上 801,682 字节那份），只是第二种用的是
            #   **bundle 名**，而索引里只有 md5 / hexdir / 裸 objectName 三种键。
            #
            #   octocacheevai_raw 里 81,036 条记录带 name(field 3) 和
            #   objectName(field 11)，用 md5 反查它们在磁盘上的文件，
            #   把这两个名字都塞进去，这一族请求就全命中了。
            #   读 7.6 MB + 解析 8 万条约 0.3 秒，而且跑在后台线程
            #   （_warm_blob_index），不影响任何请求。
            try:
                _n = 0
                if os.path.isfile(PDB_RAW_FILE):
                    with open(PDB_RAW_FILE, "rb") as _fh:
                        _raw = _fh.read()
                    for _name, _md5, _obj in octo_proto.iter_bundles(_raw):
                        _p = idx.get(_md5)
                        if not _p:
                            continue        # md5 不在磁盘上，名字也没用
                        for _k in (_name, _obj):
                            if _k and _k not in idx:
                                idx[_k] = _p
                                _n += 1
                    print("[offline] bundle 名索引 +%d 键" % _n, flush=True)
            except Exception as _exc:
                print("[offline] bundle 名索引失败: %r" % (_exc,), flush=True)

            _blob_index = idx
            print(f"[offline] indexed {len(idx):,} blob entries under {OFFLINE_ROOT} "
                  f"in {time.time() - t0:.1f}s", flush=True)
            # 落盘，供下次启动秒开
            try:
                import pickle
                with open(_cache, "wb") as fh:
                    pickle.dump({"mt": _fp, "idx": idx}, fh,
                                protocol=pickle.HIGHEST_PROTOCOL)
                print("[offline] blob index cached -> %s" % _cache, flush=True)
            except OSError as e:
                print("[offline] 索引缓存写入失败: %s" % e, flush=True)
    return _blob_index


def _warm_blob_index():
    """Build the index in the background so /assets does not stall the first visitor.

    Walking 4.9 GB takes ~60 s; doing it lazily means whoever opens /assets first
    waits that long. A daemon thread costs nothing when unused and is done by the
    time a real person clicks anything.
    """
    try:
        blob_index()
    except Exception as e:
        print(f"[offline] 预热索引失败: {type(e).__name__}: {e}", flush=True)


import threading as _threading
_threading.Thread(target=_warm_blob_index, daemon=True, name="blob-index-warm").start()


def _log_octo(request: Request, raw: bytes, extra: dict):
    entry = {
        "method": request.method,
        "path": request.url.path,
        "query": str(request.url.query),
        "client": request.client.host if request.client else None,
        "content_type": request.headers.get("content-type", ""),
        "headers": dict(request.headers),
        "body_len": len(raw),
        "body_text": raw.decode("utf-8", "replace") if raw else None,
        "body_hex": raw[:256].hex(),
        "octo": extra,
    }
    _record(entry, raw)


# Where a client should fetch a missing bundle from. Every placeholder the
# original template had is kept -- {v}, {type}, {o}, {g} -- so whatever the
# client's substitution routine looks for, it still finds.
#
# {o} must stay the LAST path segment. octo_blob() resolves a bundle from the
# basename of the path, and the index answers to all three forms the client
# might send: hex('A'+objectName), the bare objectName, or the md5.
BUNDLE_URL_FORMAT = os.environ.get(
    "AG2_BUNDLE_URL",
    "http://ag2jp.xyz/v1/ab/{v}/{type}/{o}?generation={g}&alt=media",
)

_db_cache = {"mtime": None, "path": None, "data": None, "rev": None}


def _database_wire_bytes():
    """The database as the client wants it over HTTP: BARE protobuf.

    PDB_RAW_FILE is a SecureFile container -- a 0x00 mode byte in front and the
    container's 03 03 03 trailer behind -- and that framing belongs to the FILE,
    because SecureFile.GetReader strips it when loading from disk.

    A response body does not go through that reader. The client hands it
    straight to StaticSerializer.Deserialize<Database> (0x1F50F80), so shipping
    the container bytes makes it parse a protobuf whose first key is an invalid
    field-0 -- which is why /v1/list was being answered correctly (8 MB, right
    revision) and the device still ended up with an empty database.

    Returns (bytes, source_path) or (None, None).
    """
    data, src = _database_bytes()
    if data is None:
        return None, None
    if data[:1] == b"\x00":
        data = data[1:]
    if data.endswith(b"\x03\x03\x03"):
        data = data[:-3]
    return data, src


def _database_bytes():
    """The database protobuf, with urlFormat pointed at this server.

    Written this way rather than editing the stored file so the original stays
    pristine and the rewrite is auditable in one place. Cached by mtime: 8 MB
    plus a full top-level walk is not something to redo per request.

    Returns (bytes, source_path), or (None, None) when no database exists.
    """
    path = PDB_RAW_FILE if os.path.exists(PDB_RAW_FILE) else PDB_FILE
    if not os.path.exists(path):
        return None, None
    mtime = os.path.getmtime(path)
    # ★ 2026-10-30 revision 也要进缓存键。只改 octo_config.json 里的号、
    #   raw 文件不动时，光看 mtime 会一直发旧号，必须重启服务端才生效 ——
    #   重启要 30 秒还会打断正在玩的玩家，代价太大。
    try:
        _want_rev = int(_octo_config().get("revision") or 0)
    except Exception:
        _want_rev = 0
    if (_db_cache["mtime"] != mtime or _db_cache["path"] != path
            or _db_cache.get("rev") != _want_rev):
        with open(path, "rb") as f:
            data = f.read()
        # Only the Raw form is plaintext protobuf. The AES original must go out
        # untouched or the client's AESCrypt (already stubbed out in this build)
        # would have to decrypt something we had corrupted.
        if path == PDB_RAW_FILE:
            try:
                data = octo_proto.rewrite_url_format(data, BUNDLE_URL_FORMAT)
            except Exception as exc:
                print(f"[octo] urlFormat 重写失败，改发原始数据库: {exc!r}", flush=True)
            # ★★ 2026-10-30 零资源版新手机进不去游戏的真实原因。
            #   raw 里 field 1 写死 453，octo_config.json 也是 453 ->
            #   `local_rev >= server_rev` -> /v1/list 回 67 字节空 stub ->
            #   客户端以为资源齐全，一个 /v1/ab/ 都不下。
            #   这里把服务端 config 里的号写进下发的清单，两处就同步了：
            #   客户端拿到 rev=N 的全量、落地记成 N，下次 local=N >= server=N
            #   就照常回 stub，不会每次冷启动重下 7.6 MB。
            try:
                if _want_rev > 0:
                    data = octo_proto.rewrite_revision(data, _want_rev)
            except Exception as exc:
                print(f"[octo] revision 重写失败: {exc!r}", flush=True)
        _db_cache.update(mtime=mtime, path=path, data=data, rev=_want_rev)
    return _db_cache["data"], path


@app.get("/v1/database/{version}")
async def octo_database_real(version: str, request: Request):
    """Serve the asset database in SecureFile's Raw (mode 0) form.

    This build's System.Security.Cryptography is stubbed - AESCrypt construction
    and RijndaelManagedTransform both throw CryptographicException - so a
    mode-1 (AESWithMD5) database can never be opened on the device. SecureFile
    also defines Mode.Raw = 0, which GetReader reads straight through with no
    cipher, so ship the plaintext protobuf with a 0x00 prefix instead.

    PDB_RAW_FILE is produced by tools/build_raw_db.py from the decrypted
    database; if it is absent we fall back to the encrypted original -- which
    looks like it works (same 8 MB, same revision) but leaves every client with
    an empty database, so treat a missing raw file as an incident, not a degrade.

    The urlFormat field inside is rewritten to BUNDLE_URL_FORMAT on the way out,
    so a client that wants one missing bundle asks us instead of the long-dead
    CDN the field still names.
    """
    body = await request.body()
    data, path = _database_bytes()
    if data is None:
        _log_octo(request, body, {"database": version, "error": "pdb missing"})
        return Response(status_code=404)
    _log_octo(request, body, {
        "database": version, "bytes": len(data), "source": path,
        "mode": "raw" if path == PDB_RAW_FILE else "aes",
        "url_format": BUNDLE_URL_FORMAT if path == PDB_RAW_FILE else None,
    })
    return Response(content=data, media_type="application/octet-stream")


@app.get("/v1/{rest:path}")
async def octo_blob(rest: str, request: Request):
    """Serve any cached Octo blob straight out of the offline data tree."""
    raw = await request.body()
    name = rest.rsplit("/", 1)[-1]
    path = blob_index().get(name)
    # ★ 2026-10-09：闹钟语音走 `SoundNotificationUtil.CopySoundFileAsync`，它给
    #   Java 插件的文件名是 `<md5>.wav`（R 布局），客户端下载时也请求带后缀的名字。
    #   而离线树里落盘的是**裸 md5**，索引里没有 `.wav` 键 —— 实测
    #   `/v1/32/3/524D…/48d020f5….wav` 直接 404。查不到就剥掉扩展名再查一次
    #   （md5 是 32 位十六进制、本身不含点，剥了不会误伤别的资源）。
    if path is None:
        stem, dot, _ext = name.rpartition(".")
        if dot and stem:
            path = blob_index().get(stem)
            if path:
                print(f"[octo] {name} -> 按裸 md5 命中 {stem}", flush=True)
    # ★ 2026-10-29：blob_index() 是**进程内**缓存，只在启动时遍历一次，
    #   之后往离线树里放新文件它看不见（指纹取的是 OFFLINE_ROOT 的 mtime，
    #   而新增文件只改子目录 mtime）。改一个资源的 md5 后客户端按新名字来取
    #   就会 404。这里按请求路径直接在树上找一次兜底，命中就照常发文件，
    #   免去重启服务端才能生效。
    if path is None:
        cand = os.path.join(OFFLINE_ROOT, "v1", rest)
        if os.path.isfile(cand):
            path = cand
            print(f"[octo] {name} -> 索引未命中，按路径直接找到", flush=True)
    if path and os.path.isfile(path):
        from fastapi.responses import FileResponse
        # ★ 2026-10-29：用 FileResponse 而不是自己 read() 再 Response。
        #
        #   客户端的下载器会发 `range: bytes=0-`（requests.jsonl 实测），
        #   它靠 206 + Content-Range 计算进度。原来的写法对任何 Range
        #   都回 200 + 全量，客户端 CalculateProgress() 拿不到总大小，
        #   直接 NullReferenceException（日志实测 2026-10-29 02:40:40）。
        #   FileResponse 原生支持 Range（206 / Content-Range / 416）。
        _log_octo(request, raw, {"blob": rest, "hit": True,
                                 "bytes": os.path.getsize(path), "src": path})
        # ★ 2026-10-31：给 Cloudflare 边缘缓存铺路。
        #
        #   实测中国大陆走 CF 免费版被路由到 SEA 节点，回源只有 126 KB/s；
        #   而资源一旦命中 CF 边缘缓存就不再回源，实测能到 300 KB/s。
        #
        #   只对**不可变**的两类路径下发缓存头：
        #     /v1/32/{type}/{hexdir}/{md5}   —— URL 里带内容 md5
        #     /v1/ab/{v}/{type}/{obj}        —— URL 里带 ?generation=
        #   清单（list/revision）时刻在变，绝不能缓存，所以不在这个前缀里。
        #
        #   1 小时而不是 1 年：`/v1/ab/` 的 URL 只有 bundle 名，内容更新后
        #   若 generation 没跟着改，长缓存会让客户端一直拿旧包。1 小时是
        #   「一次进界面几十个请求」和「改了资源多久生效」之间的折中。
        _hdr = {}
        if rest.startswith(("32/", "ab/")):
            _hdr["Cache-Control"] = "public, max-age=3600"
        return FileResponse(path, media_type="application/octet-stream",
                            headers=_hdr)
    _log_octo(request, raw, {"blob": rest, "hit": False})
    return Response(status_code=404)


# ------------------------------------------------------- asset browser (dev)
#
# Purely for inspection - not part of any game protocol. Lets the offline tree be
# browsed and downloaded from a normal browser, which is how the battle-side
# data (skill / skill_effect / skill_ai / stage / card) gets pulled apart.
#
# Bundle names come from the decrypted database (octo_db.json), which maps
# name -> md5; the file itself lives at
#   OFFLINE_ROOT/v1/32/{bucket}/hex('A'+objectName)/{md5}
# and blob_index() already knows every one of them by md5.

# ★ 2026-11-30：与 battle_quest.DB_JSON 同一套回退链，为迁移 Linux 做准备。
#   AG2_DB_JSON > 同目录 octo_db.json > D:\ag2work\octo_db.json（Windows 原位置）。
DB_JSON = (os.environ.get("AG2_DB_JSON")
           or next((_p for _p in (os.path.join(HERE, "octo_db.json"),
                                  r"D:\ag2work\octo_db.json")
                    if os.path.exists(_p)),
                   os.path.join(HERE, "octo_db.json")))
_bundle_names = None


def bundle_names():
    """bundle name -> md5, loaded from the decrypted database once."""
    global _bundle_names
    if _bundle_names is None:
        try:
            import json as _json
            with open(DB_JSON, "r", encoding="utf-8") as f:
                db = _json.load(f)
            _bundle_names = {
                b["name"]: b.get("md5")
                for b in db.get("assetBundleList", [])
                if b.get("name") and b.get("md5")
            }
        except Exception:
            _bundle_names = {}
    return _bundle_names


@app.get("/assets")
async def asset_browser(q: str = "", limit: int = 300):
    """Search bundle names; click through to download the raw UnityFS file."""
    names = bundle_names()
    idx = blob_index()
    hits = sorted(n for n in names if q.lower() in n.lower()) if q else sorted(names)
    total = len(hits)
    shown = hits[:limit]

    rows = []
    for n in shown:
        md5 = names[n]
        path = idx.get(md5)
        if not path or not os.path.isfile(path):
            rows.append(f"<li><code>{n}</code> <span style=color:#c00>文件缺失</span></li>")
            continue
        size = os.path.getsize(path)
        rows.append(
            f'<li><a href="/assets/{md5}">{n}</a> '
            f'<span style=color:#888>{size:,} B</span></li>'
        )

    html = f"""<!doctype html><meta charset=utf-8>
<title>AG2 资源浏览</title>
<style>
 body{{font:14px/1.6 system-ui,sans-serif;margin:24px;background:#1b1f24;color:#ddd}}
 a{{color:#6cf}} input{{padding:6px 10px;width:360px;font-size:14px}}
 code{{color:#fc6}} ul{{padding-left:20px}} li{{margin:2px 0}}
 .info{{color:#888;margin:12px 0}}
</style>
<h2>AG2 离线资源树</h2>
<div class=info>
  共 {len(names):,} 个 bundle，当前显示 {len(shown):,} / {total:,}
</div>
<form><input name=q value="{q}" placeholder="搜索 bundle 名，如 skill / card / bg_"><button>搜索</button></form>
<ul>{''.join(rows)}</ul>
"""
    return Response(content=html, media_type="text/html; charset=utf-8")


@app.get("/assets/{md5}")
async def asset_download(md5: str):
    """Download one bundle by its md5 (the on-disk file name)."""
    path = blob_index().get(md5)
    if not path or not os.path.isfile(path):
        return Response(status_code=404)
    with open(path, "rb") as f:
        data = f.read()
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{md5}"'},
    )


# --------------------------------------------------------------- karaoke MV
#
# StageMoviePlayCommand（dump.cs:321868）在 PreExecute @0x228EE14 里这样取文件：
#
#     0x228EEF0  new Uri(url)                    ; url = {staturl}/movie/sng_non_01.mp4
#     0x228EF00  uri.get_AbsolutePath()          ; ?A / ?B 这些 query 在这里丢掉
#     0x228EF34  GetFileNameWithoutExtension(..) ; "sng_non_01"
#     0x228EF4C  GetExtension(..)                ; ".mp4"
#     0x228EF90  MD5Hex("sng_non_01")            ; 10a6cab892ec4edecaff5df7a31569f8
#     0x228EF80  uri.get_AbsoluteUri()           ; 完整 URL（**含** query）
#     0x228EFB0  ResourceManager.RegisterTemporary(uri, md5 + ".mp4")
#     0x228EFB4  _movieFile = 它
#     0x228F588  StageManager.LoadMovieAsync(id, targetName, _filePath, cb)
#
# 要害在 RegisterTemporary @0x2284B4C：它只查内存字典
# （0x2284C04 Dictionary.TryGetValue），**不查文件系统** —— 所以每次播放都得
# 真的把这个 URL 取回来一次。
#
# 而它以前落到文件末尾的 catch_all，拿回的是 {"success":true} 那 16 字节，
# AVProVideo 打不开 —— 屏幕上就是那块蓝色。设备 files/octo/stage_movie/ 里
# 那份 4.9 MB 真文件是 Octo CDN 那条路下的，这条 URL 用不到它。
# （同一个兜底坑过三次了：HEAD /apk、/page/*，现在是 /movie/*。）
#
# 文件名 -> md5 的对应（18 首逐条核过，和资源树/设备上的 19 个 mp4 一一对上）：
#     sng_sak_01 -> 565789da3e4090448d87233c65343db0
#     sng_non_01 -> 10a6cab892ec4edecaff5df7a31569f8
MOVIE_ROOT = os.path.join(OFFLINE_ROOT, "stage_movie")


@app.api_route("/movie/{name:path}", methods=["GET", "HEAD"])
async def stage_movie(name: str):
    """卡拉OK MV：/movie/<歌名>.mp4 -> stage_movie/<md5(歌名)>.mp4"""
    import hashlib

    from fastapi.responses import FileResponse

    stem = name.split("?")[0]
    if stem.lower().endswith(".mp4"):
        stem = stem[:-4]
    # 只收纯文件名，挡掉 ../ 之类的穿越
    if not stem or "/" in stem or "\\" in stem:
        return Response(status_code=404)
    path = os.path.join(MOVIE_ROOT,
                        hashlib.md5(stem.encode("utf-8")).hexdigest() + ".mp4")
    if not os.path.isfile(path):
        return Response(status_code=404)
    return FileResponse(path, media_type="video/mp4")


@app.api_route("/stage_movie/{name:path}", methods=["GET", "HEAD"])
async def stage_movie_direct(name: str):
    """卡拉OK MV 的另一种取法：/stage_movie/<md5>.mp4 -> stage_movie/<md5>.mp4

    ★ 2026-10-30：日志里抓到过
        GET /stage_movie/10a6cab892ec4edecaff5df7a31569f8.mp4
      但服务端只有 /movie/{歌名}.mp4 这一条路由，这个形式直接落到文件末尾的
      catch-all，拿回 16 字节 {"success":true} —— AVProVideo 打不开，
      屏幕上是那块蓝色（和 6706-6709 行记的是同一个坑）。

      文件本来就在 MOVIE_ROOT 下、名字就是 md5，按原名发即可。

      只收纯文件名：挡掉 ../ 穿越（MOVIE_ROOT 是平的，没有子目录）。
      找不到一律 404，**不能再落到 catch-all 发假 200** —— 那正是
      这个问题一直没暴露的原因。
    """
    from fastapi.responses import FileResponse

    stem = name.split("?")[0].strip()
    if (not stem or "/" in stem or "\\" in stem
            or stem.startswith(".") or ".." in stem):
        return Response(status_code=404)
    path = os.path.join(MOVIE_ROOT, stem)
    if not os.path.isfile(path):
        return Response(status_code=404)
    media = ("video/mp4" if stem.lower().endswith(".mp4")
             else "application/octet-stream")
    return FileResponse(path, media_type=media)


# --------------------------------------------------------------- 扭蛋轮播图
#
# 客户端怎么取它，反汇编里是明摆着的：
#
#   MeloBannerUtility.LoadImage(string path, cb)         @0x1A2EBC0
#     0x1A2ED68  bl   GetLocalUnix()                     ; 当前时间
#     0x1A2EDA0  bl   string.Concat(path, "?v=", 时间)    ; 拼防缓存参数
#     0x1A2EDC8  bl   FileDownloadConnection(那个字符串)
#   FileDownloadConnection._Connect 的 MoveNext          @0x22A32E4
#     0x22A33EC  ldr   x21, [x21, #0x18]                 ; x21 = _filePath
#     0x22A3420  bl    new WWW(url = _filePath, ...)     ; ★ 原样当 URL 用
#
# ★★ 所以 gachaList 里 banners[].image_path **就是一条 URL**，不是 Octo 资源名。
#    原版填的是 /banner/<4位>/<40位hex> —— 服务器日志里抓到过两条
#    GET /banner/0000/bf600b07... 的请求（UA 是 UnityWebRequest）。
#
#    而 tools/fix_gacha.py 当初往里写的是**资源名**
#    （img_ui_gacha_popup_1912_03_01，那张图本身还不存在）。客户端把它当相对
#    URL 去 GET -> 落到文件末尾的 catch_all -> 拿回 16 字节 {"success":true}
#    -> 图永远是空的，而 game log 只报 BannerImage download error。<图名>。
#
# 现在把树里的 img_ui_gacha_popup_* 解成 PNG 落在 static/banner/（35 张全解出来了，
# 376x100），image_path 指向这里。
BANNER_ROOT = os.path.join(HERE, "static", "banner")


@app.api_route("/banner/preview", methods=["GET", "HEAD"])
async def banner_preview():
    """所有可用 banner 的预览页 —— 挑图用。

    ★ 这个路由必须**先**注册：/banner/{category}/{name} 是两段路径参数，
      虽然 /banner/preview 只有一段不会撞上，但顺序写清楚省得以后加路由踩坑。
      它在 127.0.0.1 和局域网可看；公网走白名单。
    """
    # 缩略图（.thumb.jpg）不能混进列表；官网裁出来的图是 .jpg 也要收
    files = sorted(fn for fn in os.listdir(BANNER_ROOT)
                   if fn.lower().endswith((".png", ".jpg"))
                   and not fn.endswith(".thumb.jpg"))

    def cells(seq):
        """一组图。用缩略图显示（原图 303 张要几十 MB），点开看原图。
        每张带组内序号，方便说「第 N 张」。"""
        out = []
        for i, fn in enumerate(seq, 1):
            stem = fn[:-4]
            out.append(
                '<a href="/banner/0000/%s" target="_blank" '
                'style="display:inline-block;margin:6px 10px 8px 0;'
                'vertical-align:top;text-decoration:none">'
                '<div style="font:11px/1.5 ui-monospace,Consolas,monospace;'
                'color:#556;max-width:340px;overflow:hidden">'
                '<b style="color:#1b6fa8">#%d</b> %s</div>'
                '<img src="/banner/0000/%s.thumb.jpg" loading="lazy" '
                'decoding="async" '
                'style="max-width:340px;background:#fff;border:1px solid #ccd">'
                '</a>' % (fn, i, stem, stem))
        return "\n".join(out)

    def section(label, seq):
        if not seq:
            return ""
        return ('<h3 style="font:15px/1.4 sans-serif;color:#0d4f80;margin:24px 0 6px;'
                'border-left:4px solid #1b6fa8;padding-left:8px">%s'
                '<span style="color:#889;font-weight:400;font-size:12px"> · %d 张</span>'
                '</h3>%s' % (label, len(seq), cells(seq)))

    taken = set()
    sections = []

    def by_year(prefix, suffix, label):
        """一坨几百张没法找，按名字里的 4 位年月拆成小组。
        0000 是通用的（不属于任何活动），单列一组。"""
        seq = [fn for fn in files
               if fn.startswith(prefix) and fn.endswith(suffix) and fn not in taken]
        taken.update(seq)
        g = {}
        for fn in seq:
            ym = fn[len(prefix):len(prefix) + 4]
            g.setdefault("通用" if ym == "0000" else "20" + ym[:2], []).append(fn)
        for k in sorted(g):
            sections.append(section("%s %s" % (label, k), g[k]))

    by_year("img_eve_", "_key.png", "活动主视觉")
    by_year("img_tut_eve_", ".png", "活动玩法说明图")
    # img_tut_gacha_* 名字里有 tut 但**不是教程** —— 实测是每期扭蛋主打卡的
    # 宣传图（方图，带星级 + 卡名 + 角色名，如【月下の花嫁】結衣 ★4）。
    by_year("img_tut_gacha_", ".png", "扭蛋宣传图（每期主打卡）")

    # 其余按前缀分组
    GROUPS = [
        # 官网 lp.alterna.amebagames.com 的素材，都已裁成 376x100。
        # 两批来源不同：
        #   web_img_bn_gacha_*  活动**详情页**里的扭蛋横幅（原 568x140），
        #                       带「初回無料」「★4確定」这些游戏内术语 —— 就是要找的那种
        #   web_<其它>          活动**列表页**的大图（原 984x360），整张活动宣传
        ("web_img_bn_gacha_", "★ 官网扭蛋宣传图（原 568x140，已裁 376x100）"),
        ("web_", "官网素材（活动列表页大图，已裁 376x100）"),
        ("img_eve_", "活动 Logo / 标题图"),
        ("img_ui_gacha_popup_", "扭蛋宣传图（横条 376x100，原本就是轮播用的）"),
        ("img_ui_banner_", "功能入口图（vr-spa / collabo 等）"),
        ("img_card_", "卡面（方图 384x384）"),
        ("img_chr_", "角色立绘（竖图 512x1024）"),
        ("img_bg_", "背景（方图 1024x1024）"),
        ("img_ui_list_", "UI 列表图"),
        ("img_drs_", "服装 / 变身立绘"),
    ]
    for pre, label in GROUPS:
        got = [fn for fn in files if fn.startswith(pre) and fn not in taken]
        taken.update(got)
        sections.append(section(label, got))

    rest = [fn for fn in files if fn not in taken]
    sections.append(section("其它", rest))

    html = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>图库预览</title></head>'
            '<body style="margin:0;padding:14px;background:#eef1f4">'
            '<h2 style="font:17px/1.4 sans-serif;color:#1b6fa8;margin:0 0 4px">'
            '可用图 %d 张</h2>'
            '<p style="font:13px/1.7 sans-serif;color:#556;margin:0">'
            '点图看原尺寸。说「<b>活动主视觉 2019 第 3 张</b>」或念文件名，'
            '我就把它配到轮播上。</p>'
            '%s</body></html>') % (len(files), "\n".join(sections))
    print("[page] /banner/preview -> %d 张" % len(files), flush=True)
    return _html_page(html)


@app.api_route("/banner/{category}/{name}", methods=["GET", "HEAD"])
async def banner_image(category: str, name: str):
    """扭蛋轮播图：/banner/<任意分类>/<文件名> -> static/banner/<文件名>

    category 段客户端会填（原版是 0000），我们不用它，但要吃下这一段，
    否则两条路径段会落到 catch_all。
    """
    from fastapi.responses import FileResponse

    # 只认纯文件名，挡掉 ../ 穿越（同上面的 /movie/）
    raw = name.split("?")[0]
    stem = os.path.basename(raw)
    if not stem or stem != raw:
        return Response(status_code=404)
    path = os.path.join(BANNER_ROOT, stem)
    if not os.path.isfile(path):
        return Response(status_code=404)
    # 预览页用的是 .thumb.jpg 缩略图（原图 303 张要几十 MB），类型不能写死
    media = ("image/jpeg" if stem.lower().endswith((".jpg", ".jpeg"))
             else "image/png")
    return FileResponse(path, media_type=media)


# ------------------------------------------------------------- in-app pages
#
# The client opens several screens in a WebView rather than building them in
# Unity. The page names are string literals that sit right next to "/page/" in
# the string table, together with the real host:
#
#     https://web.alterna.amebagames.com  +  /page/  +  notice
#     notice / notice_detail / notice_bug / notice_pr / notice_other
#     help / help_list / help_detail / inquiry / rule / rule_beta
#     settlement / specific_trade / in_app_purchase
#
# The dex points that host at this server, so every one of them used to land on
# the JSON catch-all and render as a blank popup. Serve real HTML instead.

PAGE_NAMES = {
    "notice": "お知らせ",
    "notice_detail": "お知らせ",
    "notice_bug": "不具合",
    "notice_pr": "PR",
    "notice_other": "その他",
    "help": "ヘルプ",
    "help_list": "ヘルプ",
    "help_detail": "ヘルプ",
    "inquiry": "お問い合わせ",
    "rule": "利用規約",
    "rule_beta": "利用規約",
    "settlement": "特定商取引法に基づく表記",
    "specific_trade": "特定商取引法に基づく表記",
    "in_app_purchase": "アプリ内課金",
}


# 「公告」标签页 = /page/notice。
# 客户端里 InformationWindow.OnClickNoticeBtn 打开的是 INFO_URL = MakeHtmlUrl("notice")。
# 两个标签分工：
#     /page/notice      → 本页（服务器公告：最近更新 + 运行说明）
#     /page/notice_bug  → NOTICE_HTML_ZH（已实现功能清单，数字实时统计）
NOTICE_HTML_NEWS = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>公告</title>
<style>
 /* ★ 2026-10-20：改成可透视背景（用户要求）。
    WebView 的 html/body 都设 transparent，让游戏窗口自身的背景透出来；
    卡片用半透明白保证文字可读，标题加浅色文字阴影。 */
 html{{background:rgba(247,249,250,.96)}}
 body{{margin:0;padding:16px 18px 28px;background:rgba(247,249,250,.96);color:#1a2a33;
      font:15px/1.75 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}}
 h1{{margin:0 0 4px;font-size:20px;color:#0d4d78;text-shadow:0 1px 2px rgba(255,255,255,.85)}}
 .sub{{color:#3d4f59;font-size:12px;margin-bottom:16px;text-shadow:0 1px 2px rgba(255,255,255,.85)}}
 h2{{margin:22px 0 8px;font-size:16px;padding-left:9px;border-left:4px solid #1b6fa8;
     text-shadow:0 1px 2px rgba(255,255,255,.85)}}
 ul{{margin:0;padding-left:20px}} li{{margin:4px 0}}
 .box{{background:rgba(255,255,255,.78);border:1px solid rgba(150,165,172,.85);
       border-radius:8px;padding:12px 14px;margin:10px 0}}
 .date{{color:#1b6fa8;font-weight:600;margin-right:6px}}
 footer{{margin-top:24px;color:#999;font-size:12px;text-align:center}}
</style></head><body>
<h1>妃十三学园 2　复刻版</h1>
<div class="sub">服务器公告 / 客户端 v5.9.1</div>

<div class="box">
官方服务已于 <b>2021 年 10 月 31 日</b> 终止。本服务器由存档数据重建，
完全在本地运行，不向外部服务发起任何通信。
</div>

{account_block}


<h2>最近更新</h2>
<ul>
{changelog_list}
</ul>
<p style="margin-top:10px">
  <a href="/page/changelog">查看全部更新日志（{changelog_count} 条）</a>
</p>

<h2>运行说明</h2>
<ul>
<li>服务器完全在本地运行，不向外部发起任何通信。</li>
<li><b>每台设备一份独立存档</b>，互不影响；存档在服务器上，卸载重装不会丢档。</li>
<li>所需资源<b>按需下载</b>：缺哪块下哪块，屏幕会出现
    <b>DATA DOWNLOADING</b> 进度条，属于正常现象，下过一次即进缓存。</li>
</ul>

<h2>仍在调整</h2>
<ul>
<li><b>塔 / 部分活动</b> ─ 主数据为空，只有画面</li>
<li><b>VR 水鉄砲</b> ─ 战斗内的部分表现仍在调整</li>
</ul>

<footer>本地复刻服务器 / 非官方 / 存档保存目的</footer>
</body></html>
"""

# 客户端里「不具合報告」那个标签实际打开的页面是
#     InformationWindow.OnClickBugReportBtn -> MeloWebView.ReloadHTML(INFO_BUG_URL)
#     INFO_BUG_URL = MakeHtmlUrl("notice_bug")      (字面量在 0x3E97A60)
# 所以这一页就是 /page/notice_bug。原来它返回 404（当作空分类），现在改成中文版公告。
NOTICE_HTML_ZH = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>须知</title>
<style>
 /* ★ 2026-10-20：body 改成 transparent（配合 cn.34 客户端的 WebView 透明补丁）。
    卡片用半透明白保证文字可读。 */
 body{{margin:0;padding:16px 18px 28px;background:rgba(247,249,250,.96);color:#222;
      font:15px/1.75 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}}
 h1{{margin:0 0 4px;font-size:20px;color:#1b6fa8}}
 .sub{{color:#777;font-size:12px;margin-bottom:16px}}
 h2{{margin:22px 0 8px;font-size:16px;padding-left:9px;border-left:4px solid #1b6fa8}}
 ul{{margin:0;padding-left:20px}} li{{margin:3px 0}}
 .ok{{color:#1a8a3a;font-weight:600}}
 .no{{color:#b04a4a}}
 .box{{background:rgba(255,255,255,.78);border:1px solid rgba(150,165,172,.85);border-radius:8px;padding:12px 14px;margin:10px 0}}
 footer{{margin-top:24px;color:#999;font-size:12px;text-align:center}}
</style></head><body>
<h1>妃十三学园 2　复刻版</h1>
<div class="sub">离线私服 / 客户端 v5.9.1</div>

<div class="box">
本页是复刻版服务器的说明。官方服务已于 <b>2021 年 10 月 31 日</b> 终止。
下面是<b>当前版本可用的功能</b>清单，数字由服务器按实际主数据实时统计。
</div>

<div class="box" style="border-color:#1b6fa8">
<b>2026-11-20 更新</b><br>
<b>商店打开闪退已修复</b> ─ 此前点「商店」必定闪退：恢复购买流程把 Google Play
返回的错误对象当成了购买数据，错误码被当成商品 ID 发出，客户端序列化时崩溃。
现在恢复流程识别到非购买对象会直接跳过。<b>商店内所有页面均可正常打开</b>。<br>
<b>「特别礼包」页补上商品</b> ─ 此前显示「没有可显示的商品」，
现在服务端下发<b>限时豪华礼包</b>与<b>每周强化礼包</b>两件商品。<br>
安装包（<a href="/apk">下载页</a>）可直接覆盖安装，存档在服务器上，不会丢。
</div>

<div class="box" style="border-color:#1b6fa8">
<b>2026-11-18 更新</b><br>
<b>BOSS 战技能演出结束后镜头停在 Boss 待机位</b> ─ 此前 BOSS 战放完技能，
镜头会被复位到普通战斗的待机位，和 Boss 战里角色与敌人的实际站位对不上，
看起来像镜头跑偏。<b>普通战斗的镜头完全不变</b>，BOSS 战停在 Boss 待机位。
探索「晓之圣域」里的 BOSS 格同样生效。<br>
安装包（<a href="/apk">下载页</a>）可直接覆盖安装，存档在服务器上，不会丢。
</div>

<div class="box" style="border-color:#1b6fa8">
<b>2026-11-16 更新</b><br>
这几天修了一批<b>战斗和剧情</b>上的问题：<br>
① <b>技能演出结束后镜头回到战斗视角</b> ─ 此前放完技能镜头会停在贴近地面的低角度、
敌人跑出画面，要等下一波才恢复；现在演出结束立刻复位，<b>演出本身的运镜不变</b>。<br>
② <b>回合结束后镜头被拉到远景</b> ─ 清空一波敌人时偶尔切到贴地远景，
原因是普通敌人被误判成 Boss 战，已修复。<br>
③ <b>主线故事列表加入序章</b> ─ 18 话序章排在列表最下方、第一章的下面，
左侧标签显示「序章」。<br>
④ <b>重新登录后教程不再重复播放</b>。<br>
⑤ <b>主页白屏已修复</b> ─ 主数据缺失的 128 个字段已补齐。<br>
⑥ <b>故事界面背景恢复显示</b> ─ 此前进入故事界面背景是全黑的。<br>
安装包（<a href="/apk">下载页</a>）可直接覆盖安装，存档在服务器上，不会丢。
</div>

<h2>已可用的功能</h2>
<ul>
<li><span class="ok">✓</span> <b>主页</b> ─ 3D 背景、角色模型、顶部 UI</li>
<li><span class="ok">✓</span> <b>成员</b> ─ {chars} 位角色</li>
<li><span class="ok">✓</span> <b>换装</b> ─ 服装 {dress} 件</li>
<li><span class="ok">✓</span> <b>卡片</b> ─ {card} 张</li>
<li><span class="ok">✓</span> <b>技能</b> ─ {skill} 个（效果 {effect} 个）</li>
<li><span class="ok">✓</span> <b>交流</b> ─ 角色剧情 {cstory} 篇 / 卡片剧情 {kstory} 篇</li>
<li><span class="ok">✓</span> <b>主线剧情</b> ─ 剧本 {story} 本</li>
<li><span class="ok">✓</span> <b>任务</b> ─ {area} 章 / {stage} 关，<b>全部已解锁</b></li>
<li><span class="ok">✓</span> <b>关卡选择 → 队伍 → 助战 → 出击</b> ─ 完整流程</li>
<li><span class="ok">✓</span> <b>战斗</b> ─ 3D 战斗场景，可以实际打</li>
<li><span class="ok">✓</span> <b>抽卡</b> ─ 单抽 / 十连，带抽卡动画</li>
<li><span class="ok">✓</span> <b>商店 / 交换所</b></li>
<li><span class="ok">✓</span> <b>我的房间</b> ─ 3D 房间、家具摆放、可保存</li>
<li><span class="ok">✓</span> <b>大奖赛</b> ─ 衣装盛（代表战）/ 第 1 特训场（玩家对战）/
    第 2 特训场（PvE），三个竞技场入口均可进入</li>
<li><span class="ok">✓</span> <b>PvP 编成与服装盘</b> ─ 技能图标、技能详情正常显示</li>
<li><span class="ok">✓</span> <b>拍照模式</b> ─ 姿势 {posing} 种</li>
<li><span class="ok">✓</span> <b>VR 卡拉OK</b> ─ {karaoke} 首</li>
<li><span class="ok">✓</span> <b>VR リフレ</b> ─ 按摩</li>
<li><span class="ok">✓</span> <b>VR 水鉄砲</b> ─ 关卡与成员选择</li>
<li><span class="ok">✓</span> <b>VR ラウンジ</b> ─ 角色小故事</li>
<li><span class="ok">✓</span> <b>设置</b> ─ 本地保存并同步到服务器</li>
<li><span class="ok">✓</span> <b>训练</b> ─ 5 种训练均可进入，呼啦圈 / 跳绳 / 竹刀 /
    瑜伽动作与高级·超级图标正常显示</li>
<li><span class="ok">✓</span> <b>独立存档</b> ─ 每台设备一份，互不影响</li>
<li><span class="ok">✓</span> <b>资源按需下载</b> ─ 缺哪个下哪个，共 {bundles} 个资源包</li>
</ul>

<h2>存档说明</h2>
<ul>
<li><b>每台设备一份独立存档。</b>第一次登录时服务器会为这台设备单独生成一份，
    之后进度只写在这一份里。</li>
<li>换设备玩 = 全新开始，不会覆盖、也看不到别的设备的进度。</li>
<li>存档在服务器上，同一台设备卸载重装<b>不会丢档</b>。</li>
</ul>

<h2>资源下载说明</h2>
<ul>
<li>资源按需下载：缺哪个下哪个，第一次进某个界面会现场下载那一块，
    屏幕出现 <b>DATA DOWNLOADING</b> 进度条，属于正常现象。</li>
<li>下过一次就进缓存，之后同样的操作不用再等。
    全部资源约 12 GB，但正常游玩不会一次下完。</li>
</ul>

<h2>仍在调整</h2>
<ul>
<li><span class="no">△</span> <b>塔 / 部分活动</b> ─ 主数据为空，只有画面</li>
<li><span class="no">△</span> <b>VR 水鉄砲</b> ─ 战斗内的部分表现仍在调整</li>
</ul>

<h2>关于本复刻版</h2>
<ul>
<li>官方服务器已于 2021-10-31 15:00 终止。</li>
<li>本服务器完全在本地运行，不向外部发起任何通信。</li>
<li>资源取自官方离线构建 (6.0.3) 的分发数据。</li>
<li>部分主数据（技能数值、关卡构成）原本已随主数据一起丢失，
    这部分是根据官方设定表与社区数据库复原或生成的，已在代码中逐项标注。</li>
</ul>

<footer>本地复刻服务器 / 非官方</footer>
</body></html>
"""


# --------------------------------------------------------------- 使用条款
#
# ★ 2026-11-13 用户要求：教程「开始之前」的条款对话框里有个「利用規約」按钮，
#   点开应该是一份**正式的使用条款**，而不是复刻版功能说明。
#   这里单独定义 RULE_HTML，挂到 /page/rule 与 /page/rule_beta。
#   客户端按钮文字「利用規約」在 APK 的 data.unity3d 里，另行汉化为「使用条款」。
RULE_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>使用条款</title>
<style>
 body{margin:0;padding:16px 18px 28px;background:rgba(247,249,250,.96);color:#222;
      font:15px/1.75 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}
 h1{margin:0 0 4px;font-size:20px;color:#1b6fa8}
 .sub{color:#777;font-size:12px;margin-bottom:16px}
 h2{margin:22px 0 8px;font-size:16px;padding-left:9px;border-left:4px solid #1b6fa8}
 ul{margin:0;padding-left:22px} li{margin:3px 0}
 .box{background:rgba(255,255,255,.78);border:1px solid rgba(150,165,172,.85);border-radius:8px;padding:12px 14px;margin:10px 0}
 footer{margin-top:28px;color:#999;font-size:12px;text-align:center}
</style></head><body>
<h1>使用条款</h1>
<div class="sub">妃十三学园 2 复刻版 / 最后更新：2026 年 11 月 13 日</div>

<div class="box">
本使用条款（以下称「本条款」）规定了「妃十三学园 2 复刻版」（以下称「本服务」）的使用条件。
使用本服务即视为同意本条款的全部内容。
</div>

<h2>第 1 条（适用）</h2>
<ul>
<li>本条款适用于本服务的使用。</li>
<li>使用本服务即视为同意本条款的全部内容。</li>
<li>本服务为非官方复刻服务器，与 CyberAgent, Inc. 及原运营方无任何关系。</li>
</ul>

<h2>第 2 条（定义）</h2>
<ul>
<li>「本服务」：妃十三学园 2 复刻版服务器及其相关功能。</li>
<li>「用户」：使用本服务的人。</li>
<li>「存档」：用户在本服务中的游戏进度数据。</li>
</ul>

<h2>第 3 条（使用许可）</h2>
<ul>
<li>本服务免费向所有用户提供。</li>
<li>本服务仅限个人、非商业用途。</li>
<li>本服务不提供任何形式的商业服务或付费内容。</li>
</ul>

<h2>第 4 条（账号与存档）</h2>
<ul>
<li>每台设备生成一份独立存档。</li>
<li>存档保存在服务器端。</li>
<li>用户应自行管理设备与存档。</li>
<li>本服务不保证存档的完整性、持久性。</li>
<li>因维护、故障、版本更新等导致的数据丢失，本服务不承担责任。</li>
<li>请勿将本服务作为唯一的存档保存手段。</li>
</ul>

<h2>第 5 条（禁止事项）</h2>
<div>用户不得进行以下行为：</div>
<ul>
<li>将本服务用于商业目的。</li>
<li>攻击、扫描、恶意请求服务器。</li>
<li>二次分发、转售客户端或资源。</li>
<li>干扰其他玩家的正常使用。</li>
<li>利用漏洞、外挂或修改工具获取不正当利益。</li>
<li>冒充运营者或其他用户。</li>
<li>其他违反法律法规或公序良俗的行为。</li>
</ul>

<h2>第 6 条（数据收集与隐私）</h2>
<ul>
<li>本服务会记录必要的访问日志（IP 地址、设备信息、请求记录）。</li>
<li>这些数据仅用于服务运营与故障排查。</li>
<li>本服务不会将用户数据用于商业目的或提供给第三方。</li>
<li>本服务不使用 Cookie 或追踪技术进行广告投放。</li>
</ul>

<h2>第 7 条（服务变更与终止）</h2>
<ul>
<li>本服务可能在不事先通知的情况下变更、暂停或终止。</li>
<li>本服务的功能、数据、条款可能随时更新。</li>
<li>因服务变更或终止造成的任何损失，本服务不承担责任。</li>
</ul>

<h2>第 8 条（免责）</h2>
<ul>
<li>本服务按「现状」提供，不对可用性、稳定性、准确性作任何保证。</li>
<li>因使用或无法使用本服务而产生的任何直接或间接损失，本服务不承担责任。</li>
<li>本服务不提供任何形式的官方支持。</li>
</ul>

<h2>第 9 条（知识产权）</h2>
<ul>
<li>游戏内容（角色、剧情、音乐、图像等）的著作权归原权利人所有。</li>
<li>本服务仅用于学习与研究，不对上述内容主张任何权利。</li>
<li>如权利人提出异议，本服务将立即停止相关内容的提供。</li>
</ul>

<h2>第 10 条（违规处理）</h2>
<ul>
<li>用户违反本条款时，本服务可采取警告、限制使用、封禁等措施。</li>
<li>因违规行为造成的损失，由用户自行承担。</li>
</ul>

<h2>第 11 条（条款变更）</h2>
<ul>
<li>本服务保留随时修改本条款的权利。</li>
<li>修改后的条款自发布之日起生效。</li>
<li>继续使用本服务即视为同意修改后的条款。</li>
</ul>

<h2>第 12 条（准据法）</h2>
<ul>
<li>本条款的解释与适用，以本服务运营者的解释为准。</li>
<li>因本服务产生的争议，由运营者与用户友好协商解决。</li>
</ul>

<h2>附则</h2>
<div>本条款自 2026 年 11 月 13 日起生效。</div>

<footer>妃十三学园 2 复刻版 / 非官方 / 2026-11-13</footer>
</body></html>
"""


# 「PR」标签页。客户端里点这个标签走的是
#     InformationWindow.OnClickPRBtn -> MeloWebView.ReloadHTML(INFO_PR_URL)
#     INFO_PR_URL = MakeHtmlUrl("notice_pr")
# （已用反汇编核对：0x195BE24 调用 get_INFO_PR_URL() @0x1F13D14，字面量
#   "page/" "notice_bug" "notice_detail" "notice_other" "notice_pr" 在
#   global-metadata.dat 0x4BB15 处相邻存放。）
# 原来它返回 404（当空分类处理），现在改成中文的「当前可实现功能」文档。
# 标签文字 PR -> 実現 走客户端内置 CSV 的 ui.popup.pr.title（服务端同名 key 会被覆盖，
# 见 MeloDataManager.UpdateLocalization @0x1625C84 的 LoadCSV(merge:true)）。
NOTICE_HTML_PR = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>当前可实现功能</title>
<style>
 /* ★ 2026-10-20：body 改成 transparent（配合 cn.34 客户端的 WebView 透明补丁）。
    卡片用半透明白保证文字可读。 */
 body{{margin:0;padding:16px 18px 28px;background:rgba(247,249,250,.96);color:#222;
      font:15px/1.75 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}}
 h1{{margin:0 0 4px;font-size:20px;color:#1b6fa8}}
 .sub{{color:#777;font-size:12px;margin-bottom:16px}}
 h2{{margin:22px 0 8px;font-size:16px;padding-left:9px;border-left:4px solid #1b6fa8}}
 ul{{margin:0;padding-left:20px}} li{{margin:3px 0}}
 .ok{{color:#1a8a3a;font-weight:600}}
 .no{{color:#b04a4a}}
 .box{{background:rgba(255,255,255,.78);border:1px solid rgba(150,165,172,.85);border-radius:8px;padding:12px 14px;margin:10px 0}}
 .num{{color:#1b6fa8;font-weight:600}}
 footer{{margin-top:24px;color:#999;font-size:12px;text-align:center}}
</style></head><body>
<h1>妃十三学园 2　复刻版</h1>
<div class="sub">私服 / 客户端 v5.9.1 ── 当前可实现功能一览</div>

<div class="box" style="border-color:#1b6fa8;background:#eef6fc">
<b>本服务器现已接入公网。</b>不论在什么网络下（家宽、4G/5G 流量、境外），
只要客户端里的地址指向本服务器，就能直接游玩，<b>不再需要同一個 WiFi</b>。
</div>

<div class="box">
本页只列<b>现在真的能打开、能玩到的内容</b>，没做完的一律不写进来。
所有数字由服务器按本地主数据<b>实时统计</b>，不吹。
</div>

<h2>存档</h2>
<ul>
<li><b>每台设备一份独立存档。</b>第一次登录时，服务器会给这台设备单独生成一份存档，
    之后所有进度只写在这一份里。</li>
<li>换一台设备玩 = 全新开始，<b>不会覆盖、也看不到别的设备的进度</b>。</li>
<li>存档保存在服务器上，卸载重装客户端<b>不会丢档</b>（同一台设备）。</li>
<li>想换个开局，或想把某台设备的存档重置，找管理员处理。</li>
</ul>

<h2>资源下载</h2>
<ul>
<li><b>资源是按需下载的。</b>缺哪个下哪个，第一次进某个界面会现场下载那一块，
    屏幕上会出现 <b>DATA DOWNLOADING</b> 进度条，下完自动继续。</li>
<li>之后再有同样的操作就<b>不用再等</b>了 ─ 那一块已经在本地缓存里。</li>
<li>全部资源合计约 12 GB，但正常游玩<b>不会一次下完</b>，
    也<b>不需要等它下完才开始玩</b>。</li>
<li>资源全部来自本服务器，不依赖任何外部 CDN。</li>
<li>服务器地址已内置在客户端里，装好即可用，无需手动配置。
    首次启动会从服务器拉取主数据，约需 20–30 秒，之后进入标题画面。</li>
</ul>

<h2>可以正常使用</h2>
<ul>
<li><span class="ok">✓</span> <b>标题画面</b> ─ 启动 → 公告窗 → 进入游戏</li>
<li><span class="ok">✓</span> <b>加载界面漫画</b> ─ 每次进入随机一张，共 102 张</li>
<li><span class="ok">✓</span> <b>主页</b> ─ 3D 角色模型、背景、底部导航</li>
<li><span class="ok">✓</span> <b>成员</b> ─ {chars} 位角色，卡面 / 等级 / 亲密度</li>
<li><span class="ok">✓</span> <b>任务</b> ─ {area} 章 / {stage} 关，<b>全部已解锁</b></li>
<li><span class="ok">✓</span> <b>关卡选择</b> ─ 章节列表 → 关卡列表 → 出击前确认</li>
<li><span class="ok">✓</span> <b>队伍选择</b> ─ 编队、副武器、能力</li>
<li><span class="ok">✓</span> <b>助战选择</b> ─ 好友 / 支援角色列表</li>
<li><span class="ok">✓</span> <b>战斗</b> ─ 出击、3D 战斗场景，<b>可以真的打</b></li>
<li><span class="ok">✓</span> <b>抽卡</b> ─ 单抽 / 十连，<b>有抽卡动画</b>，卡面与 3D 角色随机</li>
<li><span class="ok">✓</span> <b>商店 / 充值</b> ─ 商品列表、交換所、分页</li>
<li><span class="ok">✓</span> <b>我的房间</b> ─ 3D 房间、地板墙壁天花板窗户、
    家具摆放、<b>可保存</b></li>
<li><span class="ok">✓</span> <b>个人档案</b> ─ 称号、队伍、好感角色</li>
<li><span class="ok">✓</span> <b>背包</b> ─ 持有道具一览</li>
<li><span class="ok">✓</span> <b>换装界面（着替）</b> ─ 可打开，服装 {dress} 件</li>
<li><span class="ok">✓</span> <b>交流</b> ─ 角色剧情 {cstory} 篇 / 卡片剧情 {kstory} 篇</li>
<li><span class="ok">✓</span> <b>主线剧情</b> ─ 剧本 {story} 本</li>
<li><span class="ok">✓</span> <b>拍照模式</b> ─ 姿势 {posing} 种</li>
<li><span class="ok">✓</span> <b>VR 卡拉OK</b> ─ {karaoke} 首</li>
<li><span class="ok">✓</span> <b>VR リフレ</b> ─ 按摩，含マッサージ選択</li>
<li><span class="ok">✓</span> <b>VR 水鉄砲</b> ─ 关卡选择 → 成员选择</li>
<li><span class="ok">✓</span> <b>VR ラウンジ</b> ─ 相机已修，角色小故事可看</li>
<li><span class="ok">✓</span> <b>VR 换装</b> ─ 已解锁</li>
<li><span class="ok">✓</span> <b>闹钟</b> ─ 可设置并触发</li>
<li><span class="ok">✓</span> <b>大奖赛</b> ─ 衣装盛（代表战）/ 第 1 特训场（玩家对战）/
    第 2 特训场（PvE），三个竞技场入口均可进入</li>
<li><span class="ok">✓</span> <b>PvP 编成与服装盘</b> ─ 技能图标、技能详情正常显示</li>
<li><span class="ok">✓</span> <b>训练</b> ─ 5 种训练均可进入，道具与图标正常显示</li>
<li><span class="ok">✓</span> <b>设置</b> ─ 本地保存并同步到服务器</li>
</ul>

<h2>主数据 / 资源规模</h2>
<ul>
<li><span class="ok">✓</span> 卡片 <span class="num">{card}</span> 张</li>
<li><span class="ok">✓</span> 技能 <span class="num">{skill}</span> 个（效果 {effect} 个）</li>
<li><span class="ok">✓</span> 服装 <span class="num">{dress}</span> 件</li>
<li><span class="ok">✓</span> 资源包 <span class="num">{bundles}</span> 个，<b>全部在本地，缺失 0</b></li>
<li><span class="ok">✓</span> <b>不依赖任何外部服务</b> ─ 数据全部来自本机，主数据缓存 {saves} 份</li>
</ul>

<h2>还不能用 / 仍在修</h2>
<ul>
<li><span class="no">△</span> <b>塔 / 部分活动</b> ─ 主数据为空，界面能开但没内容</li>
<li><span class="no">△</span> <b>章节美术区</b> ─ 原版影片文件没有随资源包发行，无法复原</li>
</ul>

<h2>说明</h2>
<ul>
<li>官方服务已于 2021-10-31 15:00 终止，本服务器为个人存档用途的复刻实现。</li>
<li>数据与美术资源取自官方离线构建 (6.0.3) 的分发数据，版权归原权利人所有。</li>
<li>部分主数据（技能数值、关卡构成）原始数据已丢失，
    这部分按官方设定表与社区数据库复原或生成，已在代码中逐项标注。</li>
</ul>

<footer>本地复刻服务器 / 非官方 / 仅供存档研究</footer>
</body></html>
"""


# ★ 2026-10-21 性能修复：实测 `_notice_numbers()` 单次 1299 ms，因为每个
#   /page/* 请求都要 json.load 两个大文件：
#       saves_decrypted/b682170e….json（story 表 35.8 MB）
#       DB_JSON（Octo db 30.45 MB）
#   而 /page/help 本身只要 5 KB 响应 —— 1.5 秒里有 1.3 秒花在这两个解析上
#   （对比 /__admin/health 走不到这里，只要 35 ms）。
#   这两个数字在运行期不会变，按文件 mtime 缓存；文件被重新解包替换时自动失效。
_NOTICE_STATIC: dict = {"sig": None, "story": 0, "bundles": 0, "saves": 0}


def _notice_static() -> dict:
    story_path = os.path.join(HERE, "saves_decrypted",
                              "b682170e0a32222cebf8a1fad2664d77.json")
    save_dir = os.path.join(HERE, "saves_decrypted")
    sig = []
    for p in (story_path, DB_JSON, save_dir):
        try:
            sig.append(os.path.getmtime(p))
        except OSError:
            sig.append(None)
    sig = tuple(sig)
    if _NOTICE_STATIC.get("sig") == sig and sig[0] is not None:
        return _NOTICE_STATIC

    story = 0
    try:
        with open(story_path, "r", encoding="utf-8") as f:
            story = len(json.load(f).get("data") or [])
    except (OSError, json.JSONDecodeError, AttributeError):
        pass

    bundles = 0
    try:
        bundles = len(json.load(open(DB_JSON, "r", encoding="utf-8")).get("assetBundleList") or [])
    except (OSError, json.JSONDecodeError):
        pass

    saves = 0
    try:
        saves = sum(1 for f in os.listdir(save_dir)
                    if f.endswith(".json") and f != "_index.json")
    except OSError:
        pass

    _NOTICE_STATIC.update(sig=sig, story=story, bundles=bundles, saves=saves)
    return _NOTICE_STATIC


def _notice_numbers() -> dict:
    """Live counts for the notice page, so it never advertises stale numbers."""
    cfg = _master_config()

    def n(key, sub="data"):
        v = cfg.get(key)
        if isinstance(v, dict):
            for k in (sub, "list", "cards", "dresses", "voices"):
                if isinstance(v.get(k), list):
                    return len(v[k])
            return 0
        return 0

    static = _notice_static()
    story = static["story"]
    bundles = static["bundles"]
    saves = static["saves"]

    return {
        "dress": n("dress"), "card": n("card"), "skill": n("skill"),
        "effect": n("skill_effect"), "cstory": n("character_story"),
        "kstory": n("card_story"), "story": story, "area": n("area"),
        "stage": n("stage"), "posing": n("photo_posing"),
        "karaoke": n("vr_karaoke"), "saves": saves, "bundles": bundles,
        # counted live: the roster grew from the shipped 23 to 40 once the
        # collaboration characters referenced by character_camera were added
        "chars": n("character"),
    }


# On boot the client opens FOUR of these WebViews back to back - notice,
# notice_bug, notice_pr and notice_other, the four notice categories it has
# hardcoded. The device's WebView cache proves it:
#
#   http://192.168.1.10//////////////page/notice
#   http://192.168.1.10//////////////page/notice_bug
#   http://192.168.1.10//////////////page/notice_pr
#
# and each one produced a popup. Answering 404 for the empty categories is what
# collapses the ENTRY notice to a single page.
#
# notice_pr 已于 v30 移出这个集合：它现在服务中文的「当前可实现功能」文档。
# 2026-10-08: notice_pr 放回这个集合 —— 那时把客户端 tab 数 3→2，「実現」标签
#   不再显示，这一页也就没人打开。
# ★ 2026-11-10: 又移出来了。现在装的是**原版 APK**，公告窗口 3 个 tab 都在，
#   「実現」点开就是 /page/notice_pr —— 留在集合里只会返回 404 空白。
#   移出后由下面 PR_PAGES 那段接管，返回中文「当前可实现功能」。
EMPTY_NOTICE_PAGES = {"notice_other", "notice_detail"}

# 「PR」标签 = /page/notice_pr
# ★ 2026-10-08:「実現」标签已从客户端移除（改 libil2cpp.so 的
#   InformationMenu.Create 把 tab 数 3→2），所以这一页不再被打开。
#   保留定义以便恢复。
PR_PAGES = {"notice_pr"}

# 「公告」标签 = /page/notice（InformationWindow.OnClickNoticeBtn）
# 2026-10-08 起给这一页独立内容（服务器公告），在此之前的默认分支把它
# 和 notice_bug 挤在同一份功能清单上，两个标签点开一模一样。
NEWS_PAGES = {"notice"}

# 中文版挂在 notice_bug 上：客户端里「不具合報告」这个标签打开的正是
#   InformationWindow.OnClickBugReportBtn -> ReloadHTML(INFO_BUG_URL)
#   INFO_BUG_URL = MakeHtmlUrl("notice_bug")
# 所以改这一页的内容 = 换掉那个标签点开看到的东西。标签文字本身走
# localization 表的 ui.popup.bugreport.title（=「务必通知」）。
# ★ 2026-11-18 用户要求：「务必通知」页面改成**使用条款**，所以
#   notice_bug 从 ZH_PAGES 移到 RULE_PAGES（见下）。
ZH_PAGES = set()

# 使用条款：客户端「开始之前」对话框里的「利用規約」按钮打开 /page/rule。
# ★ 2026-11-13 用户要求：这一页要从「复刻版功能说明」换成**正式的使用条款**。
# ★ 2026-11-18 用户要求：「务必通知」（notice_bug）也改成使用条款。
RULE_PAGES = {"rule", "rule_beta", "notice_bug"}


# ======================================================== 玩家账号页 /page/account
#
# 游戏是 IL2CPP 编译的，**没有账号登录 UI，也无法加**（改 APK 成本极高）。
# 但游戏内 WebView 打开 /page/* 时服务端能认出是哪台设备 —— 实测 WebView 的
# UA 是 `Mozilla/5.0 (Linux; Android 13; 23078RKD5C Build/...; wv)`，机型就在
# 里面；再叠一层来源 IP 的租约。所以账号的「看」和「绑」都放在网页里做。
#
# ★ 三条硬约束，都是实测踩出来的：
#
#   1. 没装 python-multipart —— `await request.form()` 会直接
#      AssertionError。用 urllib.parse.parse_qs(await request.body()) 手解，
#      和项目其它地方一致。
#
#   2. WebView 默认禁用 JavaScript（setJavaScriptEnabled(false)，而我们改不了
#      客户端）。整页必须**纯服务端渲染 + 原生 <form method="post">**，
#      零 <script>。POST 之后用 303 重定向（POST-Redirect-GET），否则 WebView
#      会弹「是否重新提交表单」。
#
#   3. 变更端点强制要求 `x-requested-with: jp.co.cyberagent.alternajp`
#      （实测的 WebView 头，见 requests.jsonl）。HTML 表单跨站提交**无法设置
#      自定义头**，所以这同时是一道硬 CSRF 防线 —— 比任何 token 都省事。

WEBVIEW_HEADER = "jp.co.cyberagent.alternajp"

ACCOUNT_STYLE = """
 body{margin:0;padding:18px 18px 34px;background:rgba(247,249,250,.96);color:#222;
      font:15px/1.75 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}
 h1{margin:0 0 4px;font-size:20px;color:#1b6fa8}
 h2{margin:22px 0 8px;font-size:16px;padding-left:9px;border-left:4px solid #1b6fa8}
 .sub{color:#777;font-size:12px;margin-bottom:14px}
 .box{background:rgba(255,255,255,.78);border:1px solid rgba(150,165,172,.85);border-radius:8px;padding:14px 16px;margin:10px 0}
 .code{font-size:26px;letter-spacing:3px;font-weight:700;color:#1b6fa8;
       font-family:Consolas,"Courier New",monospace}
 .warn{background:#fff8e6;border-color:#f0d48a}
 .err{background:#fdecec;border-color:#f0a8a8}
 .ok{background:#eef8f0;border-color:#a8d8b4}
 label{display:block;margin:10px 0 3px;font-size:13px;color:#456}
 input{width:100%;box-sizing:border-box;padding:9px 11px;font-size:16px;
       border:1px solid #cfd8e0;border-radius:6px;font-family:inherit}
 button{margin-top:14px;padding:11px 22px;font-size:16px;border:0;border-radius:6px;
        background:#1b6fa8;color:#fff;font-family:inherit}
 button.ghost{background:#fff;color:#1b6fa8;border:1px solid #cfd8e0}
 table{width:100%;border-collapse:collapse;font-size:13px;margin-top:6px}
 td,th{text-align:left;padding:4px 8px;border-top:1px solid #eef2f6}
 footer{margin-top:24px;color:#999;font-size:12px;text-align:center}
"""


def _acct_page(title, body, status=200):
    # no-store matters more here than anywhere else on the site: this page
    # renders WHICH ACCOUNT THIS DEVICE IS BOUND TO. Cached in the WebView, a
    # phone handed to a friend would show the previous player's account code.
    return Response(
        content=("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                 "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                 "<title>%s</title><style>%s</style></head><body>%s"
                 "<footer>复刻服务器 / 非官方 / 仅供存档研究</footer></body></html>"
                 % (title, ACCOUNT_STYLE, body)),
        status_code=status, media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store, must-revalidate",
                 "Pragma": "no-cache"})


def _who(request):
    """这台设备是谁 —— 返回 {key, devid, model, account}。

    devid 通道带机型闸门（同 NAT 出口可能挂着别人的租约），拿不到就退回
    UA key 的别名表。都拿不到就是一个空账号 —— 页面会显示「还没账号」。
    """
    key = _current_device.get() or ""
    devid = _current_devid.get()
    model = _current_model.get()
    acc = {}
    if devid:
        acc = accounts.account_of_device(devid)
        if acc:
            dm = (acc.get("devices", {}).get(devid) or {}).get("model") or ""
            if model and dm and model != dm:
                acc = {}          # 机型对不上：可能串台了，退回别名通道
    if not acc and key:
        acc = accounts.account_of_key(key)
    return {"key": key, "devid": devid, "model": model, "account": acc}


def _may_change(request) -> bool:
    """这个请求允许做变更（建账号/绑定/改口令）吗。

    默认只认游戏内 WebView —— 浏览器原生表单提交**无法设置自定义头**，
    所以要求 `x-requested-with: jp.co.cyberagent.alternajp` 本身就是一道硬
    CSRF 防线，比任何 token 都省事（攻击者没法让受害者的浏览器带上它）。

    ★ 但本机/局域网放行：运维要能自己建账号、排查问题，而公网上没有谁能
      伪造成 loopback 或 RFC1918（那是 TCP 层的事实，不是头部声明的）。
      这跟 ip_control 的保命通道是同一条思路。
    """
    if (request.headers.get("x-requested-with") or "").strip() == WEBVIEW_HEADER:
        return True
    try:
        return ip_control.is_always_allowed(ip_control.client_ip(request))
    except Exception:
        return False


def _parse_form(raw: bytes) -> dict:
    """手解 application/x-www-form-urlencoded 体。

    项目没装 python-multipart，`await request.form()` 会直接 AssertionError。
    传已经读好的 body 进来，不碰 Request 对象。
    """
    import urllib.parse
    return {k: v[0] for k, v in urllib.parse.parse_qs(
        (raw or b"").decode("utf-8", "replace"), keep_blank_values=True).items()}


def _account_body(who, msg="", err=""):
    """账号页主体。已绑定 / 未绑定两种形态。"""
    acc = who["account"]
    key = who["key"] or "(未知)"
    head = ""
    if err:
        head += '<div class="box err">%s</div>' % err
    if msg:
        head += '<div class="box ok">%s</div>' % msg

    if acc:
        code = accounts.format_code(acc["code"])
        devs = acc.get("devices") or {}
        rows = "".join(
            "<tr><td>%s</td><td>%s</td><td>%s</td></tr>"
            % (d, (v.get("label") or v.get("model") or "?"),
               time.strftime("%m-%d %H:%M", time.localtime(v.get("bound", 0))))
            for d, v in list(devs.items())[:20]) or \
            "<tr><td colspan='3' style='color:#999'>还没有绑定设备</td></tr>"
        body = head + """
<h1>账号</h1>
<div class="sub">本机存档：%s</div>

<div class="box">
  <div style="font-size:13px;color:#456">你的账号</div>
  <div class="code">%s</div>
  <div style="margin-top:8px;color:#666;font-size:13px">
    在另一台设备上打开本页，输入这串账号和你的口令，就能继续玩同一份存档。
  </div>
</div>

<h2>已绑定的设备（%d）</h2>
<div class="box"><table>
<tr><th>设备凭证</th><th>机型</th><th>绑定时间</th></tr>%s
</table></div>

<h2>修改口令</h2>
<div class="box">
  <form method="post" action="account/action">
    <input type="hidden" name="act" value="setpw">
    <label>新口令（至少 6 位，别用你其它网站的密码）</label>
    <input name="pw" type="password" maxlength="32" autocomplete="off">
    <button>修改</button>
  </form>
</div>

<h2>本设备退出账号</h2>
<div class="box warn">
  退出后本设备会回到自己的那份存档（服务器上仍然保留，不会丢）。
  <form method="post" action="account/action">
    <input type="hidden" name="act" value="unbind">
    <button class="ghost">退出账号</button>
  </form>
</div>
""" % (key, code, len(devs), rows)
    else:
        body = head + """
<h1>账号</h1>
<div class="sub">本机存档：%s</div>

<div class="box">
  这台设备还没有账号。建一个账号，存档就能带到别的手机上继续玩 ——
  换手机、重装游戏都不会丢。
</div>

<div class="box">
  <form method="post" action="account/action">
    <input type="hidden" name="act" value="create">
    <button>创建账号（用当前这份存档）</button>
  </form>
</div>

<h2>已经有一个账号？</h2>
<div class="box">
  <form method="post" action="account/pair">
    <label>账号</label>
    <input name="code" maxlength="12" autocapitalize="characters"
           autocomplete="off" placeholder="XXXX-XXXX">
    <label>口令</label>
    <input name="pw" type="password" maxlength="32" autocomplete="off">
    <button>在这台设备上登录</button>
  </form>
</div>
""" % key
    return body


def _account_page(request):
    who = _who(request)
    return _acct_page("账号", _account_body(who))


def _account_block(request) -> str:
    """公告页里的账号摘要卡片。

    ★ 2026-10-16：这里原来挂了一个「打开账号页」的链接，去掉了 ——
      玩家不该被从游戏里赶到一个网页上操作。存档的唯一码直接显示在这里，
      换设备时在游戏内那三个入口里输就行（见 main.py 的 _handle_migration）。

      本函数只负责**显示**，不做任何写操作。
    """
    who = _who(request)
    acc = who["account"]
    # ★ 2026-11-14 v2：优先显示 saves 表的 8 位码（描述：存档主键 = 8 位码）
    _v2 = ""
    try:
        _devid = _current_devid.get() or ""
        if _devid:
            _v2 = accounts.save_of_device(_devid)
    except Exception:
        _v2 = ""
    if _v2:
        _row = accounts.get_save(_v2)
        bound = 1 if _row.get("owner_devid") else 0
        line = ('你的账号 <b class="code" style="font-size:19px">%s</b>'
                ' · 账号 ID %s · 已绑定 %d 台设备'
                % (accounts.format_code(_v2),
                   _row.get("account_id") or "-", bound))
        tip = "换手机时用它继续玩同一份存档。"
    elif acc:
        line = ('你的账号 <b class="code" style="font-size:19px">%s</b>'
                ' · 已绑定 %d 台设备'
                % (accounts.format_code(acc["code"]), len(acc.get("devices") or {})))
        tip = "换手机时用它继续玩同一份存档。"
    else:
        line = "这台设备还没有账号"
        tip = "建一个账号，存档就能带到别的手机上继续玩，换机重装都不会丢。"
    return ('<div class="box">'
            '<div style="font-weight:600;margin-bottom:4px">账号</div>'
            '%s<br><span style="font-size:13px;color:#666">%s</span>'
            '</div>' % (line, tip))


def _aliases_for(who):
    """本机可能出现过的 key 全部登记，免得换条通道就丢了账号。"""
    out = []
    key = (who.get("key") or "").strip()
    if key and key != "_default":
        out.append(key)
    m = (who.get("model") or "").strip()
    if m:
        out.append(re.sub(r"[^A-Za-z0-9_.\-]", "_", m)[:48])
    return [k for k in dict.fromkeys(out) if k]      # 去重保序


@app.post("/page/account/action")
async def page_account_action(request: Request):
    """创建账号 / 改口令 / 退出账号。"""
    if not _may_change(request):
        return _acct_page("账号", '<div class="box err">请从游戏内打开本页，'
                                 '或从服务器本机访问。</div>', status=403)
    form = _parse_form(await request.body())
    act = (form.get("act") or "").strip()
    who = _who(request)
    ip, ua = _current_client_ip.get(), _current_ua.get()

    if act == "back":
        return RedirectResponse("account", status_code=303)

    if act == "create":
        if who["account"]:
            return _acct_page("账号", _account_body(who, err="这台设备已经有账号了"))
        al = _aliases_for(who)
        if not al:
            return _acct_page("账号", _account_body(
                who, err="认不出本机的存档名，请先完整进入一次游戏再回来"))
        r = accounts.create(save_key=al[0], aliases=al,
                            devids=[who["devid"]] if who["devid"] else [],
                            model=who["model"], ip=ip, ua=ua,
                            note="玩家在 /page/account 自建")
        if not r.get("ok"):
            return _acct_page("账号", _account_body(who, err="创建失败：%s" % r.get("error")))
        msg = ("账号已创建。<br>账号 <b class=\"code\">%s</b><br>"
               "口令 <b class=\"code\">%s</b>"
               "<br><span style=\"font-size:13px;color:#666\">"
               "请抄下来或截图 —— 换手机时要用它。之后可以随时在本页改成好记的。"
               "</span>" % (accounts.format_code(r["code"]), r["password"]))
        return _acct_page("账号", _account_body(_who(request), msg=msg))

    if act == "setpw":
        if not who["account"]:
            return _acct_page("账号", _account_body(who, err="这台设备还没有账号"))
        ok, m = accounts.set_password(who["account"]["code"], form.get("pw") or "")
        return _acct_page("账号", _account_body(
            _who(request), msg="口令已修改" if ok else "", err="" if ok else m))

    if act == "unbind":
        if not who["devid"]:
            return _acct_page("账号", _account_body(
                who, err="本机没有设备凭证（可能是旧版共用凭证），无法解绑"))
        ok, m = accounts.unbind_device(who["devid"])
        if ok:
            _save_state()          # 切回去之前先把本机这份落盘
        return _acct_page("账号", _account_body(
            _who(request), msg="已退出账号，本设备回到自己的存档" if ok else "",
            err="" if ok else m))

    return _acct_page("账号", _account_body(who, err="未知操作"))


@app.post("/page/account/pair")
async def page_account_pair(request: Request):
    """把本设备绑到一个已有账号。两段确认：先渲染确认页，再提交 confirm=1。"""
    if not _may_change(request):
        return _acct_page("账号", '<div class="box err">请从游戏内打开本页，'
                                 '或从服务器本机访问。</div>', status=403)
    form = _parse_form(await request.body())
    who = _who(request)
    code_raw = (form.get("code") or "").strip()
    pw = form.get("pw") or ""
    code = accounts.normalize_code(code_raw)

    if not code:
        return _acct_page("账号", _account_body(who, err="账号格式不对（应为 8 位，如 7F3K-2M9Q）"))
    if not accounts.check_password(code, pw):
        # 不区分「账号不存在」和「口令不对」—— 少给一条枚举线索
        return _acct_page("账号", _account_body(who, err="账号或口令不对"))

    target = accounts.lookup(code)
    if form.get("confirm") != "1":
        # 第一段：只渲染确认页，**不改任何状态**
        cur = who["key"] or "(未知)"
        warn = ""
        if target.get("save_key") != cur:
            warn = ('<div class="box warn" style="margin-top:10px">'
                    '本机现在的存档 <b>%s</b> 将不再被读取 —— '
                    '它在服务器上仍然保留，不会丢，但游戏里看不到它了。</div>' % cur)
        body = """
<h1>确认绑定</h1>
<div class="box">
  <p>本设备（机型 <b>%s</b>）即将改为读写账号
     <b class="code">%s</b> 的存档：<b>%s</b></p>
  %s
</div>
<form method="post" action="pair">
  <input type="hidden" name="code" value="%s">
  <input type="hidden" name="pw" value="%s">
  <input type="hidden" name="confirm" value="1">
  <button>确认绑定</button>
</form>
<form method="post" action="action">
  <input type="hidden" name="act" value="back">
  <button class="ghost">取消</button>
</form>
""" % (who["model"] or "未知", accounts.format_code(code),
       target.get("save_key"), warn, code, pw)
        return _acct_page("确认绑定", body)

    # 第二段：真的执行。顺序是先落盘再绑定。
    devid = who["devid"]
    if not devid:
        return _acct_page("账号", _account_body(
            who, err="本机没有设备凭证（旧版共用凭证不能绑定，请重装客户端）"))
    _save_state()                       # ① 把本机这份未落盘的改动写掉
    ok, m = accounts.bind_device(code, devid, model=who["model"],
                                 label=who["model"], ip=_current_client_ip.get(),
                                 ua=_current_ua.get(), by="page")   # ② 写账号
    if not ok:
        return _acct_page("账号", _account_body(who, err="绑定失败：%s" % m))
    for k in _aliases_for(who):         # ③ 把这台设备可能出现的 key 都登记上
        accounts.add_alias(code, k)
    return RedirectResponse("account", status_code=303)


# ======================================================== 网络自检 / 自动修复
#
# 玩家报「进不去」时，最常见的是三种完全不同的病因，而它们在服务端日志里
# 长得几乎一样（日志没有时间戳，行数又是混杂的）：
#   A. 手机根本没连上来    —— Wi-Fi / DNS / 服务端没起来
#   B. 连上了、login 了，但之后不再说话 —— 客户端卡住
#   C. 一直在通信，只是某个界面报错  —— 那是具体功能的问题
# 这个页面把「最后一次说话是什么时候、说的什么」直接摆出来，一眼分开。
# 还能一键重置主数据版本，强制客户端下次启动重拉全量（治「清完缓存不下载」）。


def _repair_page(request, msg="", err=""):
    now = time.time()
    last = float(_ACTIVITY.get("ts") or 0)
    cnt = int(_ACTIVITY.get("count") or 0)

    if not last:
        ago_txt = "（本次服务端启动后还没有客户端连过）"
        verdict = ('<div class="box err"><b>没有任何客户端连上来。</b><br>'
                   '先确认手机浏览器能打开这个地址，再确认游戏连着同一个 Wi-Fi。</div>')
    else:
        ago = int(now - last)
        if ago < 120:
            ago_txt = "%d 秒前" % ago
        elif ago < 7200:
            ago_txt = "%d 分钟前" % (ago // 60)
        else:
            ago_txt = "%d 小时前" % (ago // 3600)
        ago_txt += " · %s %s · %s" % (_ACTIVITY.get("method") or "",
                                      _ACTIVITY.get("path") or "",
                                      _ACTIVITY.get("ip") or "")
        if ago < 120:
            verdict = ('<div class="box ok"><b>客户端刚刚还在通信。</b>'
                       '服务端这边是通的 —— 如果游戏还是进不去，问题在客户端。</div>')
        elif ago < 3600:
            verdict = ('<div class="box warn"><b>客户端已经 %d 分钟没说话。</b><br>'
                       '游戏没开 / 卡在加载页 / 手机网络断了，三者之一。</div>' % (ago // 60))
        else:
            verdict = ('<div class="box warn"><b>客户端已经 %d 小时没说话。</b></div>'
                       % (ago // 3600))

    mv = _master_version()
    who = _who(request)
    acc = who.get("account") or {}
    acc_txt = (accounts.format_code(acc["code"]) if acc else "未绑定")

    body = """
<h1>网络自检</h1>
<div class="sub">这一页只读，不改任何东西（除非你按下面的按钮）。</div>
%s
%s
%s
<div class="box">
  <table style="width:100%%;border-collapse:collapse;font-size:14px">
    <tr><td style="color:#666">客户端最后说话</td><td><b>%s</b></td></tr>
    <tr><td style="color:#666">本次启动累计请求</td><td><b>%d</b></td></tr>
    <tr><td style="color:#666">master 版本</td><td><code>%s</code></td></tr>
    <tr><td style="color:#666">你的地址</td><td><code>%s</code></td></tr>
    <tr><td style="color:#666">本机账号</td><td><b>%s</b></td></tr>
  </table>
</div>

<h2>一键修复</h2>
<form method="post" action="repair/action">
  <input type="hidden" name="act" value="reset_master">
  <button>重置主数据版本（下次启动重新下载 73 MB）</button>
</form>
<div class="sub">游戏里出现「数据不对 / 界面空白 / 卡在加载」时试这个。
它会强制客户端丢掉本地主数据缓存，从服务器重新拉一遍。耗时约 1 分钟。</div>

<h2>怎么用这一页</h2>
<div class="box">
  <p><b>1.</b> 在手机浏览器打开 <code>http://ag2jp.xyz/page/repair</code>（或你连的服务器地址）</p>
  <p><b>2.</b> 看上面的「客户端最后说话」——</p>
  <p style="margin-left:18px">· <b>几十秒内</b> → 服务器通着，去游戏里找具体功能的问题<br>
     · <b>几分钟到几小时</b> → 游戏卡住了，用下面的「重启游戏」<br>
     · <b>本次启动后没有</b> → 手机连不到服务器，检查 Wi-Fi / 换个网络试</p>
  <p><b>3.</b> 还是不行就插 USB 用 <code>tools\\repair_client.ps1</code>（会自动检查网络、抓日志、重启游戏）</p>
</div>
""" % (verdict, ('<div class="box ok">%s</div>' % msg) if msg else "",
       ('<div class="box err">%s</div>' % err) if err else "",
       ago_txt, cnt, mv, ip_control.client_ip(request) or "?", acc_txt)
    return _acct_page("网络自检", body)


@app.post("/page/repair/action")
async def page_repair_action(request: Request):
    """自检页上的修复按钮。目前只有「重置主数据版本」一个动作。"""
    if not _may_change(request):
        return _repair_page(request, err="请从游戏内打开本页，或从服务器本机访问。")
    form = _parse_form(await request.body())
    act = (form.get("act") or "").strip()

    if act == "reset_master":
        old = _master_version()
        new = "r%d" % int(time.time())
        if not _set_master_version(new):
            return _repair_page(request, err="写入失败（磁盘只读？）")
        print("[repair] master 版本 %r -> %r" % (old, new), flush=True)
        return _repair_page(
            request,
            msg="主数据版本已重置：%s → %s。请<strong>彻底关掉游戏</strong>"
                "（最近任务里划掉）再打开，它就会重新拉取全量主数据。" % (old, new))

    return _repair_page(request, err="未知操作：%r" % act)


# （原版 Ameba 账号系统 URL 的接管代码 2026-10-16 已删除）
#
# 删掉的是一组 `@app.api_route` 重定向：
#     /accounts/{rest}  /regist/{rest}  /reminder/{rest}  /login/app/{rest}
# 它们把 /accounts/registration、/login/app/success、/reminder/password/input.do、
# /regist/registerIntro*.do、/regist/webviewapp/done.html 全部 303 到 /page/account。
#
# 为什么要删：注释里当时写的「客户端硬编码了这些地址」**已经过时**。
# 判据（2026-10-16 实测）：拿 8 个片段 —— accounts/registration、login/app/success、
# reminder/password、regist/registerIntro、registerIntro、input.do、webviewapp、
# registration —— 在 libil2cpp.so / global-metadata.dat / data.unity3d **三个文件里
# 逐个裸搜**，唯一命中的是 metadata 里的 `registrationInfo` / `m_registrationInfo`，
# 那是 .NET 的 CancellationTokenRegistration 字段名，与账号系统无关。
#
# 若将来接回旧客户端、又需要这层接管，从 git/备份里恢复这段即可 —— 逻辑就是
# 无条件 RedirectResponse("/page/account", status_code=303)。


def _help_title(topic: str) -> str:
    """`ui.help.<topic>` 的中文标题；查不到返回空串。

    ★ 为什么这里只有标题，没有正文 —— 挖过三个地方，都是零：

        Octo 资源树   80993 bundle + 861 resource，HTML/TXT/JSON/XML/CSS 类资源 **0 个**
                      （全树只有 852 个 wav / 10 个 mp4 / 1 个 atlas，外加一个图标
                        img_ui_icon_help-map）
        离线存档      105 个解密表里命中的那个 .bin，里面那 85 条就是 localization 本身
        客户端 APK    MakeHtmlUrl() 只是拼 URL，没有任何内嵌文章

    正文原本是**官方 web host 上的网页**（客户端请求 /page/help_detail/<topic> 就是去取它），
    停服时随官网一起下线了，没有进入过任何离线分发包 —— 这是存档性质的损失，补不回来。

    但 85 个 ui.help.* 标题活在 localization 表里，且 topic 跟客户端请求的字符串**逐字对应**
    （help_detail/chara_help2 <-> ui.help.chara_help2「什么是交流？」）。接上它，
    玩家至少能确认自己点开的是哪个功能页，而不是看到一份跟哪个功能都无关的通用说明。
    """
    cfg = _master_config()
    words = (((cfg.get("localization") or {}).get("data") or [{}])[0].get("words")) or []
    # 逗号不能省：ui.help.alarm 和 ui.help.alarm_help 两个键都存在，
    # 用 startswith("ui.help.alarm") 会命中错的那个。
    prefix = "ui.help.%s," % topic
    for w in words:
        if isinstance(w, str) and w.startswith(prefix):
            return w[len(prefix):]
    return ""


# 帮助目录的中文标题。键 = localization 里 ui.help.<topic> 的 topic。
# 2026-12-03 用户要求「把帮助界面的日文改成中文」：客户端本地只保留日文标题，
# 这里按 topic 覆盖成中文；没收录的 topic 仍回落日文标题。
_HELP_TITLES_ZH = {
    "ability_reset": "魅力贴纸等级重置是什么？",
    "affinity": "亲密度是什么？",
    "alarm": "使用须知",
    "alarm_help": "使用须知",
    "ar_photo": "AR 摄影是什么？",
    "arena2_help": "第2特训场是什么？",
    "arena_help": "第1特训场是什么？",
    "arena_promotion": "如何升格？",
    "battle_dress": "战斗换装是什么？",
    "bb_tower_help": "虚拟塔 TypeG 是什么？",
    "beginner_tower_help": "新手塔任务是什么？",
    "bigboss_help": "大讨伐是什么？",
    "bond_content": "与 Alternate 的羁绊是什么？",
    "chance_item": "机会道具是什么？",
    "chara_change": "换装是什么？",
    "chara_help2": "交流是什么？",
    "chara_intimacy": "亲密度是什么？",
    "chara_story": "成员故事是什么？",
    "custom_room_dress": "房间服装是什么？",
    "custom_room_furniture_set": "家具设置方法",
    "custom_room_furniture_shop": "家具购买方法",
    "custom_room_top": "作战房间是什么？",
    "custom_room_visit": "好友访问是什么？",
    "ec": "天月的试炼是什么？",
    "event_top": "关于活动",
    "festival_battle-history": "对战履历是什么？",
    "festival_card_deck": "队伍是什么？",
    "festival_exchange_stock": "红白战专用成员是什么？",
    "festival_help": "红白战是什么？",
    "fitness_dress": "训练营服装是什么？",
    "fitness_top": "训练营是什么？",
    "gacha_arena": "特训场扭蛋是什么？",
    "gacha_box": "活动扭蛋是什么？",
    "group_help": "小组是什么？",
    "group_photo": "小组摄影是什么？",
    "hp_tower_help": "虚拟塔 TypeD 是什么？",
    "mapevent_help": "关于地图活动",
    "memory_board": "才能开花是什么？",
    "menu_exchange": "交换所是什么？",
    "menu_friend": "好友是什么？",
    "menu_home_setting": "主页设置是什么？",
    "menu_story": "故事是什么？",
    "mission_help": "任务是什么？",
    "permanent_box_gacha": "抽奖所是什么？",
    "photo_help": "摄影是什么？",
    "photo_help_standalone": "摄影是什么？",
    "picnic_help": "远征是什么？",
    "pvp_deck": "大奖赛队伍编成是什么？",
    "pvp_gp_top": "代表战是什么？",
    "pvp_member_top": "大奖赛成员是什么？",
    "pvp_season_top": "赛季战是什么？",
    "pvp_spirit_board": "服装盘是什么？",
    "pvp_top": "大奖赛是什么？",
    "quest_help": "关卡是什么？",
    "quest_support": "支援者是什么？",
    "refle_character": "美容护理是什么？",
    "refle_dress": "按摩服装是什么？",
    "siege_help": "与老师一起活动是什么？",
    "summer_vacation": "阳光度假村是什么？",
    "survival_help": "晓之圣域是什么？",
    "team_album": "相册是什么？",
    "team_bloom": "才能开花是什么？",
    "team_board": "才能盘是什么？",
    "team_bye": "告别是什么？",
    "team_help": "队伍编成技巧",
    "team_limitbreak": "界限突破是什么？",
    "team_management": "告别与待命室是什么？",
    "team_powerup": "强化是什么？",
    "team_register": "队伍编成技巧",
    "team_seal": "魅力贴纸是什么？",
    "team_sealbox": "贴纸盒是什么？",
    "team_sealdown": "魅力贴纸出售是什么？",
    "team_sealin": "贴纸收纳是什么？",
    "team_sealout": "贴纸取出是什么？",
    "team_sealup": "魅力贴纸强化是什么？",
    "team_storage": "成员待命室是什么？",
    "tower_help": "虚拟塔是什么？",
    "training_help": "训练是什么？",
    "union_help": "虚拟竞技场是什么？",
    "vr_dressing": "VR 换装是什么？",
    "vr_sleep_dress": "VR 陪睡服装是什么？",
    "vr_sleep_select": "VR 陪睡是什么？",
    "vr_sp_motion": "回忆姿势是什么？",
    "vr_water_shooting_dress": "VR 水铁炮服装是什么？",
    "vr_water_shooting_top": "VR 水铁炮是什么？",
}


def _help_topics() -> list:
    """`localization` 里全部 `ui.help.<topic>,<标题>` -> [(topic, 标题)]。

    ★ 2026-10-30 用户报「技能一览点开无法正常显示」。实测客户端点它请求的是
      `/page/help`（不带 detail），而路由把它丢进默认分支 -> NOTICE_HTML_ZH
      （公告须知）—— 内容跟帮助完全无关。
      这里把所有已知的帮助条目列出来，至少能确认自己点的是哪一项。
    """
    try:
        cfg = _master_config()
        words = (((cfg.get("localization") or {}).get("data")
                  or [{}])[0].get("words")) or []
    except Exception:
        return []
    out = []
    for w in words:
        if not isinstance(w, str) or not w.startswith("ui.help."):
            continue
        head, sep, title = w.partition(",")
        if not sep:
            continue
        topic = head[len("ui.help."):]
        if topic and title:
            out.append((topic, _HELP_TITLES_ZH.get(topic, title)))
    return out


HELP_INDEX_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>帮助</title>
<style>
 html,body{{background:rgba(247,249,250,.96)}}
 body{{margin:0;padding:16px 18px 28px;color:#1a2a33;
      font:15px/1.75 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}}
 h1{{margin:0 0 4px;font-size:20px;color:#0d4d78}}
 .sub{{color:#3d4f59;font-size:12px;margin-bottom:14px}}
 .box{{background:rgba(255,255,255,.9);border:1px solid rgba(150,165,172,.85);
       border-radius:8px;padding:12px 14px;margin:10px 0}}
 li{{margin:5px 0}}
 a{{color:#1b6fa8;text-decoration:none}}
 footer{{margin-top:22px;color:#999;font-size:12px;text-align:center}}
</style></head><body>
<h1>帮助 · 目录</h1>
<div class="sub">共 {count} 项（标题来自游戏内置 localization 表）</div>
<div class="box">
原版正文在官方服务器上（2021-10-31 停服后随官网下线），
客户端安装包 / 离线资源树 / 离线存档里都没有留存，只保住了标题。
</div>
<ul>
{items}
</ul>
<footer>本地复刻服务器 / 非官方 / 仅供存档研究</footer>
</body></html>
"""


HELP_TOPIC_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
 /* ★ 2026-10-20：改成可透视背景（用户要求）。
    WebView 的 html/body 都设 transparent，让游戏窗口自身的背景透出来；
    卡片用半透明白保证文字可读，标题加浅色文字阴影。 */
 html{{background:rgba(247,249,250,.96)}}
 body{{margin:0;padding:16px 18px 28px;background:rgba(247,249,250,.96);color:#1a2a33;
      font:15px/1.75 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}}
 h1{{margin:0 0 4px;font-size:20px;color:#0d4d78;text-shadow:0 1px 2px rgba(255,255,255,.85)}}
 .sub{{color:#3d4f59;font-size:12px;margin-bottom:16px;text-shadow:0 1px 2px rgba(255,255,255,.85)}}
 h2{{margin:22px 0 8px;font-size:16px;padding-left:9px;border-left:4px solid #1b6fa8;
     text-shadow:0 1px 2px rgba(255,255,255,.85)}}
 ul{{margin:0;padding-left:20px}} li{{margin:4px 0}}
 .box{{background:rgba(255,255,255,.78);border:1px solid rgba(150,165,172,.85);
       border-radius:8px;padding:12px 14px;margin:10px 0}}
 a{{color:#1b6fa8}}
 footer{{margin-top:24px;color:#999;font-size:12px;text-align:center}}
</style></head><body>
<h1>{title}</h1>
<div class="sub">游戏内帮助</div>

<div class="box">
这一页在原版里是<b>官方服务器上的帮助文章</b>。官方服务已于
<b>2021 年 10 月 31 日</b> 终止，正文随官网一并下线 ——
客户端安装包、离线资源树、离线存档里都没有留存，只保住了标题。
</div>

<h2>可以去哪里</h2>
<ul>
<li><a href="/page/notice">复刻版功能清单</a> ─ 现在能玩到什么</li>
<li><a href="/page/account">账号与存档</a> ─ 换设备怎么把进度带走</li>
</ul>

<footer>本地复刻服务器 / 非官方 / 仅供存档研究</footer>
</body></html>
"""


def _html_page(body: str) -> Response:
    """Every /page/* HTML exit goes through here.

    `no-store` is not decoration. The device's WebView really does cache these
    responses -- its cache is where the old `//////page/notice` URL was found --
    and this route used to answer 16 bytes of JSON. Without no-store, a player
    who opened a help screen before the fix would keep seeing the blank page
    afterwards, and the fix would look like it did nothing.
    """
    return Response(content=body, media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-store, must-revalidate",
                             "Pragma": "no-cache"})


# ★★ 两条路由叠在同一个函数上，是为了「带子路径的 page」。
#
#   客户端的 MakeHtmlUrl(name) 里，name **可以带斜杠**。服务器日志里实证过两次：
#
#       GET /page/help_detail/chara_memory
#       GET /page/help_detail/summer_vacation
#
#   而 starlette 的 {name} 用的是默认 str 转换器，**不跨斜杠** —— 于是这种请求
#   一路落到文件末尾的 catch_all，拿回 16 字节 {"success":true}。
#
#   要命的是状态码是 **200**：WebView 拿到的是一坨 application/json，
#   渲染出来就是白屏，而客户端连一个错误都报不出来（这就是「部分页面点开
#   只有白屏」）。{rest:path} 能吃到斜杠，两条合起来覆盖全部形状。
#
#   装饰器是自下而上应用的，但两条不会互相遮蔽：{name} 不匹配带斜杠的路径，
#   所以 /page/help 走第二条，/page/help_detail/xxx 走第一条。
@app.api_route("/page/{name}", methods=["GET", "HEAD"])
@app.api_route("/page/{name}/{rest:path}", methods=["GET", "HEAD"])
async def inapp_page(name: str, request: Request, rest: str = ""):
    """WebView screens the client opens by literal page name."""
    #   rest 只有带子路径的路由会填；单段时 label 就是 name，日志格式不变。
    label = "%s/%s" % (name, rest) if rest else name
    if name == "stages":
        #   ★ 2026-11-21 用户要求：把每个小怪关卡和 Boss 关卡的可操作数据做成网页。
        #   页面本体在 static/stages.html（自包含，fetch 同目录的 JSON 和图标），
        #   静态出口由文件末尾的 /static 白名单路由负责 —— 这里只负责把页面送出去。
        print("[page] stages -> 关卡数据站", flush=True)
        p = os.path.join(HERE, "static", "stages.html")
        if not os.path.isfile(p):
            return Response(status_code=404)
        with open(p, "rb") as f:
            return Response(content=f.read(),
                            media_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-store, must-revalidate",
                                     "Pragma": "no-cache"})
    if name == "account":
        print("[page] account -> 账号页", flush=True)
        return _account_page(request)
    if name == "repair":
        #   ★ 2026-10-22：玩家连不上时的自检页。必须能**在一切正常之前**打开，
        #   所以它不依赖任何客户端状态，只读服务端内存里的 _ACTIVITY。
        print("[page] repair -> 网络自检", flush=True)
        return _repair_page(request)
    if name in EMPTY_NOTICE_PAGES:
        print(f"[page] {label} -> 404 (空分类，不弹)", flush=True)
        return Response(status_code=404)
    if name == "help_detail":
        #   /page/help_detail/<topic> —— 客户端 MakeHtmlUrl("help_detail/" + topic)。
        #   原版正文随官网下线，单篇页面只剩标题、基本是空白。
        #   ★ 2026-12-02 用户要求：全部指向通常帮助目录 /page/help。
        t = _help_title(rest) or rest or "(无主题)"
        print(f"[page] {label} -> 302 /page/help（原「{t}」）", flush=True)
        return RedirectResponse("/page/help", status_code=302)
    if name in ("help", "help_list"):
        #   ★ 2026-10-30：这两页原来落到下面的默认分支 -> 公告须知，跟帮助无关。
        topics = _help_topics()
        items = "\n".join(
            '<li><a href="/page/help_detail/%s">%s</a></li>' % (tp, ti)
            for tp, ti in topics) or "<li>（没有可用的帮助条目）</li>"
        print("[page] %s -> 帮助目录 %d 项" % (label, len(topics)), flush=True)
        return _html_page(HELP_INDEX_HTML.format(count=len(topics), items=items))
    if name == "changelog":
        # ★ 2026-10-30 用户要求新增的「更新日志」页：项目开展以来的全部更新。
        print("[page] changelog -> 更新日志 %d 条" % len(CHANGELOG), flush=True)
        return _html_page(CHANGELOG_HTML.format(
            count=len(CHANGELOG), items=_changelog_cards()))
    nums = _notice_numbers()
    # 账号入口只挂在公告页。其它模板没有这个占位符 —— str.format 会忽略
    # 多余的 kwargs，所以统一塞进去是安全的。
    nums["account_block"] = _account_block(request)
    # ★ 2026-10-30：公告页只放最近 10 条，其余在 /page/changelog。
    #   同样靠「多余 kwargs 被忽略」，ZH/PR 模板不受影响。
    nums["changelog_list"] = _changelog_items(10)
    nums["changelog_count"] = len(CHANGELOG)
    if name in RULE_PAGES:
        print(f"[page] {name} -> 中文「使用条款」", flush=True)
        return _html_page(RULE_HTML)
    if name in NEWS_PAGES:
        print(f"[page] {name} -> 中文「公告」", flush=True)
        return _html_page(NOTICE_HTML_NEWS.format(**nums))
    if name in PR_PAGES:
        print(f"[page] {name} -> 中文「当前可实现功能」", flush=True)
        return _html_page(NOTICE_HTML_PR.format(**nums))
    if name in ZH_PAGES:
        print(f"[page] {name} -> 中文 HTML", flush=True)
        return _html_page(NOTICE_HTML_ZH.format(**nums))
    # ★ 默认也返回中文。
    #   客户端硬编码了 14 个页面名（见上面的 PAGE_NAMES）：notice / notice_detail /
    #   notice_bug / notice_pr / notice_other / help / help_list / help_detail /
    #   inquiry / rule / rule_beta / settlement / specific_trade / in_app_purchase。
    #   以前默认分支返回的是**日文**的 NOTICE_HTML —— 于是「お知らせ」标签点开
    #   整页日文（就是用户报的「提醒界面是日文」）。
    #   现在统一给中文：这些页面在复刻版里本来就都是同一份说明，
    #   日文版留着只会让玩家看到看不懂的字。
    print(f"[page] {label} -> 中文 HTML ({nums['stage']} stages)", flush=True)
    return _html_page(NOTICE_HTML_ZH.format(**nums))


# The notice POPUP is a different mechanism from the /page/ WebView: it is driven
# by the `media` master, where rows with media_type == 1 are image notices and the
# client downloads `image_path` itself. Every such row shipped with a
# https://storage.googleapis.com/alterna/contents/... URL, which cannot resolve
# offline, so the popup rendered as blank grey - four times, once per row that
# passed its time condition.
#
# tools/build_notice_image.py renders the version's feature list to
# static/notice.png, and the `media` table is reduced to that single row.
STATIC_DIR = os.path.join(HERE, "static")


@app.api_route("/notice.png", methods=["GET", "HEAD"])
async def notice_image():
    path = os.path.join(STATIC_DIR, "notice.png")
    if not os.path.exists(path):
        return Response(status_code=404)
    with open(path, "rb") as f:
        data = f.read()
    return Response(content=data, media_type="image/png",
                    headers={"Cache-Control": "no-cache"})


# ------------------------------------------------------------ Parrot platform
#
# CyberAgent's "Parrot" platform API, used by the Java-side CAB bridge SDK for
# device registration and user tokens. Recovered from ParrotAbstractApi.smali:
#
#   baseUrl(PRODUCT) = https://parrot.amebagames.com/api/v1/
#   headers          : x-parrot-application-id, x-parrot-device-id, x-parrot-signature
#   signature        : HMAC-SHA256(key = device.id + device.token, msg = json body)
#
# Observed register request:
#   POST /api/v1/register
#   {"data":{"device":{"model":{"name":"23078RKD5C"},
#                      "os":{"name":"Android","version":"13"}},
#            "log":{"common":{"client_ip":"..."}}},
#    "method":"device.register"}
#
# Expected response (ParrotRegisterResponse -> ParrotDevice):
#   {"device":{"id":"...","token":"..."}}
#
# The server mints id+token, so it always knows the HMAC key for later calls.

# 以前这里是写死的一对 ("ag2-local-device-0001" / "ag2-local-token-0001")，所有
# 设备共用 —— 现在挪去了 devices.py 的 LEGACY_ID / LEGACY_TOKEN，因为那对值已
# 经装进现有两台测试机的本地存档，删掉就等于把它们锁在门外。
# 新装的客户端走下面的 /api/v1/register 领各自的唯一凭证。


@app.post("/api/v1/register")
async def parrot_register(request: Request):
    """新装的客户端来领自己的凭证。

    客户端只在本地没有 device.id 时才走这里（实测：装完那天一次，之后再也
    不来），拿到的 id+token 它自己存着，以后每次启动都用它签 /api/v1/device。
    所以这里是「下发白名单模块」唯一的时机。

    谁能领：只有已经过了密码门的地址。没过的回 403 且什么都不给 —— 这个判据
    必须在 handler 里做，因为 /api/v1/* 在 ip_control.check 里是豁免的
    （见那里为什么必须豁免）。
    """
    raw = await request.body()
    ip = ip_control.client_ip(request)
    ua = request.headers.get("user-agent", "")

    if not ip_control.is_permitted(ip):
        print(f"[dev] 拒绝注册 {ip}（该地址还没过密码门）", flush=True)
        entry = {
            "method": request.method,
            "path": request.url.path,
            "query": str(request.url.query),
            "client": request.client.host if request.client else None,
            "content_type": request.headers.get("content-type", ""),
            "headers": dict(request.headers),
            "body_len": len(raw),
            "body_text": raw.decode("utf-8", "replace"),
            "body_hex": raw[:256].hex(),
            "parrot": {"handler": "register", "refused": ip},
        }
        _record(entry, raw)
        return JSONResponse({"success": False}, status_code=403)

    model = ""
    try:
        model = str((json.loads(raw) or {})["data"]["device"]["model"]["name"] or "")
    except (ValueError, KeyError, TypeError):
        pass

    dev = devices.mint(model=model, ua=ua, ip=ip)
    ip_control.lease_add(ip, dev["id"])

    body = {"device": {"id": dev["id"], "token": dev["token"]}}
    entry = {
        "method": request.method,
        "path": request.url.path,
        "query": str(request.url.query),
        "client": request.client.host if request.client else None,
        "content_type": request.headers.get("content-type", ""),
        "headers": dict(request.headers),
        "body_len": len(raw),
        "body_text": raw.decode("utf-8", "replace"),
        "body_hex": raw[:256].hex(),
        "parrot": {"handler": "register", "minted": dev["id"], "model": model,
                   "resp": body},
    }
    _record(entry, raw)
    return JSONResponse(body)


PARROT_CONFIG = os.path.join(HERE, "parrot_config.json")


def _parrot_response(path: str, api_method: str) -> dict:
    """Response body for a Parrot call, from parrot_config.json.

    Defaults to {} because several response DTOs are empty classes - e.g.
    ParrotApplicationCreateResponse declares no fields, so {} is a complete and
    correct answer. Keeping it in a file means new shapes can be tried without
    restarting the server.
    """
    cfg = {}
    try:
        with open(PARROT_CONFIG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass
    by_path = cfg.get("by_path", {})
    if path in by_path:
        return by_path[path]
    return cfg.get("by_method", {}).get(api_method, cfg.get("default", {}))


# ============================================== 「データ引継ぎ」三个入口
#
# 标题画面左下角「账号」→ 那三个按钮，走的是 Parrot API（/api/v1/*），
# body 里的 method 形如 migration.create / migration.apply /
# migration.googlePlay.*（从 dex 里挖出来的 16 个）。
#
# 请求 DTO（jadx 反编译 classes2.dex 实测）：
#     ParrotMigrationIdPass { String id;   String pass; }  两个都非空才 isValid
#     ParrotMigrationKey    { String key; }                key 非空才 isValid
# 响应 DTO：
#     ParrotMigrationCreateResponse { ParrotMigrationToken migration; }
#         ParrotMigrationToken.isValid() = !isEmpty(token)
#     ParrotMigrationApplyResponse extends ParrotUserTokenValidatable
#         -> 形状必须是 {"user": {"token": "..."}}
#
# 本地实现直接接到 accounts.py：
#     create -> 给本机现在这份存档建账号（已有就复用），账号码当 token 发回
#     apply  -> id 当账号码、pass 当口令；校验通过就把**本机设备**绑过去，
#               绑定之后 accounts.resolve() 会让这台设备读写那份存档
#
# ★ 「账号登录」（Google Play）不走这里 —— 那是本地 GMS SDK，服务端拦不到。
_MIGR_ID_KEYS = ("id", "user_id", "userid", "account", "account_id", "code")
_MIGR_PASS_KEYS = ("pass", "password", "pw", "token", "migration_pass")
_MIGR_KEY_KEYS = ("key", "migration_key", "link_token", "device_link_token")


def _migr_pick(node, names, depth=0):
    """递归找第一个命中的非空字符串字段。

    客户端的请求体嵌套层数没定死（可能包在 data/migration/... 里），
    所以不写死路径 —— 迁移相关的字段名足够独特，宽匹配不会误伤。
    """
    if depth > 5:
        return ""
    if isinstance(node, dict):
        for n in names:
            v = node.get(n)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for v in node.values():
            got = _migr_pick(v, names, depth + 1)
            if got:
                return got
    elif isinstance(node, list):
        for v in node[:8]:
            got = _migr_pick(v, names, depth + 1)
            if got:
                return got
    return ""


def _parrot_uid_of_save(code: str) -> str:
    """8 位码 -> ParrotUserId.uid（客户端「发行换机密码」界面的「你的ID」）。

    ★ 2026-11-14：「发行密码」客户端发的 method 是 `migration.user.create`
      （反编译 t.smali:2370），响应 DTO 是 ParrotUserMigrationCreateResponse：
          public ParrotUserId user;
          public ParrotUserMigrationToken migration;   // {token}
          isValid() = user != null && user.isValid()
                      && migration != null && migration.isValid()
      只回 {"migration":{"token":...}} 会让 isValid() 返回 false，
      客户端拿不到结果，界面卡住不出东西。

    ★ 2026-11-14 用户拍板：uid 直接返回 8 位码本身。
      原来返回存档里的 parrot_user_id（JYO = 18392039），那是原版编号；
      私服的账号体系是「8 位码 + 密码」，两套编号并存会让玩家混，
      界面上显示的「你的ID」必须和他手里那个码一致。
      ParrotUserId.isValid() 只要求非空，返回码完全合法。
    """
    return code or ""


def _handle_migration(api_method: str, body_text: str, devid: str, ip: str) -> dict:
    """处理 migration.* —— 返回 Parrot 形状的响应。"""
    try:
        body = json.loads(body_text)
    except (json.JSONDecodeError, TypeError):
        body = {}

    is_create = api_method.endswith(".create")
    # ★ 2026-11-14：数据关联密码实际发的 method 是 `device.connect.setting`
    #   （反编译 jp.co.cyberagent.base.t 实证：newUri("device") + method 字段）。
    #   body 形如 {"data":{"migration":{"id":"...","pass":"..."}},"method":"device.connect.setting"}，
    #   _migr_pick 递归能找到 id / pass。原来不认它 → 回 {} → 客户端 NPE 崩溃。
    is_apply = (api_method.endswith(".apply") or api_method.endswith(".get")
                or api_method == "device.connect.setting")

    # ★ 2026-11-14：「账号管理 → 发行密码 → 设置密码」发的 method 是
    #   `migration.user.setting`（t.smali: ParrotUserMigrationApply ->
    #   "migration.user.setting"）。响应 DTO 是 ParrotUserMigrationApplyResponse
    #   -> {"user":{"token":...}}。
    #   它和 apply 不同：**只保存密码，不转移设备**。原来走最底下的兜底
    #   （回 token 就完事），玩家界面显示发行成功、服务端却没存 —— 之后
    #   拿这个「ID + 密码」去「输入密码」登录必然失败。
    if api_method == "migration.user.setting":
        _want = _migr_pick(body, _MIGR_ID_KEYS)
        _pw = _migr_pick(body, _MIGR_PASS_KEYS)
        _code = ""
        try:
            _code = accounts.normalize_code(_want)
            _ok, _msg = accounts.set_save_password(_code, _pw)
        except Exception as _exc:
            _ok, _msg = False, repr(_exc)
        print(f"[migr] user.setting id={_want!r} code={_code!r} "
              f"pass={'*' * len(_pw)} -> {_ok} {_msg}", flush=True)
        return {"user": {"token": "ag2-local-usertoken-0001" if _ok else ""}}

    if is_create:
        # ★ 2026-11-14 v2：设备已认领 8 位码 -> 直接返回它（这就是「发行密码」
        #   要展示给玩家的存档码，描述：账号的唯一认证就是这 8 位码）。
        try:
            _v2 = accounts.save_of_device(devid) if devid else ""
        except Exception:
            _v2 = ""
        if _v2:
            _uid = _parrot_uid_of_save(_v2)
            print(f"[migr] create v2 返回设备存档码 {accounts.format_code(_v2)} "
                  f"uid={_uid!r}", flush=True)
            return {"user": {"uid": _uid},
                    "migration": {"token": accounts.format_code(_v2)}}
        # 旧逻辑（兼容还没迁移的）
        save_key = _current_device.get() or ""
        try:
            acc = accounts.find_by_save_key(save_key)
        except Exception:
            acc = {}
        if acc:
            code = acc.get("code")
            print(f"[migr] create 复用已有账号 {accounts.format_code(code)} "
                  f"(save_key={save_key})", flush=True)
        else:
            r = accounts.create(save_key=save_key, devids=[devid] if devid else [],
                                model=_current_model.get(), ip=ip,
                                ua="", note="migration.create")
            if not r.get("ok"):
                print(f"[migr] create 失败: {r.get('error')}", flush=True)
                return {"migration": {"token": ""}}
            code = r.get("code")
            print(f"[migr] create 新建账号 {accounts.format_code(code)} "
                  f"（口令 {r.get('password')!r}）", flush=True)
        return {"user": {"uid": _parrot_uid_of_save(code)},
                "migration": {"token": accounts.format_code(code)}}

    if is_apply:
        want = _migr_pick(body, _MIGR_ID_KEYS)
        pw = _migr_pick(body, _MIGR_PASS_KEYS)
        key = _migr_pick(body, _MIGR_KEY_KEYS)
        print(f"[migr] apply id={want!r} pass={'*' * len(pw)} key={key!r} "
              f"devid={devid!r} ip={ip}", flush=True)

        # ① 「IP地址登录」：没给 id/pass，按来源地址找它关联过的设备
        if not want:
            # ★ 函数名是 lease_device（不是 lease_devid）。它会在同 /64 有多台
            #   设备时返回 ""，那种情况就不猜，让玩家用账号登录。
            guessed = ip_control.lease_device(ip)
            if guessed:
                devid = guessed
                print(f"[migr]   IP 登录 -> 用租约里的设备 {devid}", flush=True)
            else:
                print("[migr]   没有 id，租约里也没设备 —— 失败", flush=True)
                return {"user": {"token": ""}}

        # ② 校验存档 + 口令（★ v2：优先用 saves 表的 8 位码）
        code = accounts.normalize_code(want)
        save = accounts.get_save(code)
        if save:
            stored = save.get("pw") or ""
            # ★ 2026-11-14 用户要求「关联一次后密码失效、每次关联都要重新设置」：
            #   bind_save 成功后会把 saves[code]["pw"] 清空。空密码这里必须
            #   拒绝 —— 否则清空后的存档变成「无密码放行」，谁拿到 8 位码
            #   都能把设备绑过去。
            if not stored:
                print("[migr]   该存档没有有效密码，需先「发行密码」重新设置",
                      flush=True)
                return {"user": {"token": ""}}
            if pw and not accounts.check_pw(stored, pw):
                print("[migr]   口令不对", flush=True)
                return {"user": {"token": ""}}
            ok, msg = accounts.bind_save(devid, code, pw=pw, ip=ip)
            print(f"[migr]   bind_save -> {ok} {msg}", flush=True)
            if not ok:
                return {"user": {"token": ""}}
            return {"user": {"token": "ag2-local-usertoken-0001"},
                    "migration": {"key": "ag2-migration-key-0001"}}

        acc = accounts.get(code)
        if not acc:
            print(f"[migr]   账号 {want!r} 不存在", flush=True)
            return {"user": {"token": ""}}
        # ★★★ 口令**选填**（2026-10-16 定的方案）：
        #
        #   * 账号没设口令（自动发的那些 —— accounts.create(no_password=True)
        #     存的是空串）-> 只认码，填不填都放行
        #   * 账号有口令 + 玩家填了 -> 必须对
        #   * 账号有口令 + 玩家没填 -> 放行（"选填"就是这个意思）
        #
        #   这样「注册」和「引继」就合并成同一件事了：玩家在游戏内
        #   「存档登录」里输 8 位码即可，不需要先去网站建账号。
        # ★ 字段名是 "pw" 不是 "password"（见 accounts.create 里 acc 字典的构造）
        stored = acc.get("pw") or ""
        if stored and pw and not accounts.check_pw(stored, pw):
            print("[migr]   口令不对", flush=True)
            return {"user": {"token": ""}}

        # ③ 把本机绑过去
        ok, msg = accounts.bind_device(code, devid, model=_current_model.get(),
                                       ip=ip, by="migration")
        print(f"[migr]   bind_device -> {ok} {msg}", flush=True)
        if not ok:
            return {"user": {"token": ""}}
        # ★ 2026-11-14：`device.connect.setting` 的响应 DTO 是
        #   ParrotDeviceConnectApplyResponse（extends ParrotUserTokenValidatable，
        #   多一个 `migration: ParrotMigrationKey`）。客户端
        #   ParrotBase.applyDeviceConnect 里会读 `resp.migration.key` 存本地，
        #   少了它直接 NPE 崩溃（实测 logcat: Attempt to read field
        #   'java.lang.String ...ParrotMigrationKey.key' on a null object reference）。
        return {"user": {"token": "ag2-local-usertoken-0001"},
                "migration": {"key": "ag2-migration-key-0001"}}

    # 其余 migration.* （setting / notFound / deviceDiffer …）先回空形状
    return {"user": {"token": "ag2-local-usertoken-0001"}}


@app.api_route("/api/v1/{method:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def parrot_generic(method: str, request: Request):
    # ★ 2026-11-11：全量 master 下发完成后的复位，放在这里 ——
    #   /api/v1/device 走的是这个专门路由，根本不经过 _reply
    #   （_reply 只被 catch_all → _handle 调用）。之前放在 _reply 开头，
    #   永远不执行，版本号一直不复位。
    #   时机 = 客户端下一次冷启动的第一个 /api/v1/device 握手。
    #
    # ★★★ 2026-11-21 用户要求：**客户端每次启动都重拉全量 master**。
    #   握手就是每次冷启动的第一个请求，这里换一个新版本号：
    #   客户端 MasterVersionInfo._before 每次启动都是空，见到非空版本
    #   就 _changed=true，走全量下载。同一轮会话里只有握手这一次 bump，
    #   之后 /api 返回的版本恒定，不会中途撕裂成 client.master_version。
    if method.rstrip("/") == "device":
        # ★ 2026-12-02：11-30 用户拍板「临时关闭每次启动重拉全量」时只改了
        #   _reply 里的分支，漏了这里 —— /api/v1/device 走的是本路由，于是
        #   每次冷启动仍然 bump，客户端每次重拉 56 MB 主数据，云手机拉不完
        #   -> client.convert.json / title start failed（卡标题）。
        #   与 _reply 保持一致：只有 master_rebump_on.txt 存在时才 bump。
        if os.path.exists(os.path.join(HERE, "master_rebump_on.txt")):
            new_v = "r%d" % int(time.time())
            if _set_master_version(new_v):
                print("[master] 新会话握手，版本号 -> %s（客户端重拉全量）" % new_v,
                      flush=True)
        if os.path.exists(MASTER_RESET_FILE):
            try:
                os.remove(MASTER_RESET_FILE)
            except OSError:
                pass
    raw = await request.body()
    text = raw.decode("utf-8", "replace")
    api_method = ""
    try:
        api_method = json.loads(text).get("method", "")
    except (json.JSONDecodeError, AttributeError):
        pass

    # ★ 诊断：「データ引継ぎ」那三个按钮（migration.*）到底发什么。
    #   通用那行只打前 83 个字符，看不出请求体结构；这里对 migration 单独打全。
    #   抓准了再换成真正的迁移逻辑（接到 accounts.py 上）。
    if "migration" in api_method or "migration" in text[:400].lower():
        print(f"[migr] {request.method} {request.url.path} "
              f"method={api_method!r} len={len(raw)}", flush=True)
        print(f"[migr]   body = {text[:1500]}", flush=True)

    # ★ 2026-11-14：数据关联密码实际发的 method 是 `device.connect.setting`
    #   （反编译 jp.co.cyberagent.base.t 实证：newUri("device") + 该 method 字段），
    #   不是 migration.*。原来只认 migration.* → 走 _parrot_response → 返回 {}
    #   → 客户端解析 migration.key 时 NPE 崩溃。这里一并接进来。
    if api_method.startswith("migration.") or api_method == "device.connect.setting":
        # ★ 真逻辑（接 accounts.py）—— 不再用 parrot_config 里的固定值。
        #   它在底下还会被验签结果复写：没过签名一律回 {}，见下面。
        resp = _handle_migration(
            api_method, text,
            request.headers.get("x-parrot-device-id", ""),
            ip_control.client_ip(request))
    else:
        resp = _parrot_response(request.url.path, api_method)

    # 验签：客户端签的是 HMAC-SHA256(device.id + device.token, json body)，
    # 而发出这个 token 的正是我们，所以这里能验真 —— 不知道 token 就伪造不
    # 出签名。整个「设备凭证」方案的安全基础就是这一条。
    # 实测 230/230 条 /api/v1/device 都签对了，公式没错。
    sig = request.headers.get("x-parrot-signature", "")
    devid = request.headers.get("x-parrot-device-id", "")
    sig_ok = devices.verify(devid, raw, sig)
    ip = ip_control.client_ip(request)

    if sig_ok:
        # 认得这台设备 -> 给它的来源地址续一张租约。这一步才是真正的放行：
        # /api/v1/device 自己不需要（check 里豁免了），需要的是它后面那些不带
        # 签名的请求 —— /v1/list/16/416 是 UnityPlayer UA、/api 只有 UA，都只能
        # 靠 IP 认。手机换网络会换 IP，凭证不会，所以每次冷启动都来这里续一次。
        ip_control.lease_add(ip, devid)
        # ★ 同一台手机的另一个协议栈出口也一起认领。
        # 实测（2026-10-04 新手机 NX789J）：同一次冷启动里
        #   POST /api/v1/device  走 IPv6 240e:478:...    （Java/OkHttp）
        #   GET  /v1/list/16/0   走 IPv4 49.93.123.175   （Unity/UnityWebRequest）
        # 而凭证只挂在 /api/v1/device 上，所以只给当次 IP 续租的话，Unity 那条
        # 永远续不到、永远 403，游戏停在取 DB 那一步。
        # 被挡下的那些 game 类地址已经由 ip_control.check() 记进待认领池。
        claimed = ip_control.claim_pending(devid)
        if claimed:
            print(f"[dev] 认领同设备的其他出口: {claimed}", flush=True)
        devices.touch(devid, ip)
    else:
        # ★ 2026-10-22 修复「客户端无限重试握手 / 卡在加载界面」。
        #
        # 客户端把 `/api/v1/device` 的响应 `{"user":{"token":...}}` 当作握手成功；
        # 拿到 `{}` 就判定失败并**不停重试**（用户实测的行为）。
        # 而设备本地存的 devid/token 一旦和服务端对不上（服务端换过 devices.json、
        # 重装过、或者客户端缓存了更早的凭证），验签就永远不过 —— 旧代码在这里
        # 回 `{}`，于是客户端**永远出不来**。
        #
        # 关键在于：ip_control 的准入控制 2026-10-05 已经整套关掉了
        # （check() 直接 return None），所以「验签失败」在功能上没有任何拦截效果，
        # 它只影响租约记录。既然不拦，就没必要用一个会让客户端死循环的响应去拒绝。
        #
        # 只对握手端点放行；migration.* 那几个响应里有真正的 user token，
        # 继续按原来的规则回 {}（伪造 device-id 仍然骗不到它们）。
        if request.url.path.rstrip("/").endswith("/api/v1/device"):
            resp = _parrot_response(request.url.path, api_method)
            print(f"[dev] 验签失败但放行握手（避免客户端死循环）"
                  f" {ip} devid={devid!r}", flush=True)
        else:
            # 没通过就什么都不给：这几个响应里有 user token，不该发给不知道
            # token 的人。（这也保证伪造 device-id 只能骗到这一个请求本身。）
            resp = {}
            if devid or sig:
                print(f"[dev] 验签失败 {ip} devid={devid!r} method={api_method}",
                      flush=True)

    entry = {
        "method": request.method,
        "path": request.url.path,
        "query": str(request.url.query),
        "client": request.client.host if request.client else None,
        "content_type": request.headers.get("content-type", ""),
        "headers": dict(request.headers),
        "body_len": len(raw),
        "body_text": text,
        "body_hex": raw[:256].hex(),
        "parrot": {
            "handler": "generic",
            "api_method": api_method,
            "resp": resp,
            "sig_ok": sig_ok,
            "device": devid,
        },
    }
    _record(entry, raw)
    return JSONResponse(resp)






# ------------------------------------------------------- 关卡数据站的静态出口
#
# ★ 2026-11-21 用户要求把关卡/敌人数据做成网站（/page/stages）。
#   static/ 目录合计 646 MB（banner_cache、banners、banner live 等），
#   **绝对不能整体开放** —— 这里只放行数据站用到的三样：
#       static/stages.html
#       static/stage_site_data.json
#       static/stage_icons/<一层>.png
#   其余路径一律 404，`..` 与绝对路径由 normpath 后的一致性检查挡住。
@app.api_route("/static/{path:path}", methods=["GET", "HEAD"])
async def stage_site_static(path: str):
    from fastapi.responses import FileResponse
    root = os.path.join(HERE, "static")
    allowed = (path in ("stages.html", "stage_site_data.json",
                        "stage_edit.json", "mob_list.json", "boss_list.json")
               or (path.startswith("stage_icons/")
                   and path.count("/") == 1
                   and path.endswith(".png")))
    full = os.path.normpath(os.path.join(root, path))
    if not allowed or not full.startswith(root + os.sep) or not os.path.isfile(full):
        return Response(status_code=404)
    return FileResponse(full)


# NOTE: the catch-all must stay last — FastAPI matches routes in registration
# order, so anything declared after it would be shadowed. It also has to accept
# every method: the Growthbeat SDK uses PUT (e.g. /4/clients/{id}/attach), and a
# GET/POST-only catch-all answers those with 405.
_CATCHALL_SEEN: dict = {}      # 路径 -> 上次打印时间（60 秒去重，见 catch_all）


# ---------------------------------------------------------------- Firebase
# ★★★ 2026-10-31 用户要求「Firebase 连 ag2jp.xyz」。
#
# 背景：客户端冷启动时 `FirebaseInstallations.registerFidWithServer`
# 去连 firebaseinstallations.googleapis.com，国内网络连不上会一直
# SocketTimeoutException + 重试，标题界面的 LOADING 卡几十秒到几分钟。
#
# 处理：把 dex 里的域名换成 ag2jp.xyz（apktool 重编译，见 _dex_patch_fb.py），
# 让 SDK 连到我们自己的服务器；这里补上它要的三个接口，否则 SDK 解析失败：
#     java.lang.NullPointerException: Attempt to invoke virtual method
#     'java.lang.String com.google.firebase.installations.remote.TokenResult.getToken()'
#     FATAL EXCEPTION: firebase-installations-executor-2
#
# 协议（Firebase Installations REST）：
#     POST   /v1/projects/{project}/installations                      创建
#     POST   /v1/projects/{project}/installations/{fid}/authTokens:generate
#     DELETE /v1/projects/{project}/installations/{fid}                删除
#
# 字段名是 camelCase（fid / refreshToken / authToken / expiresIn），
# 少一个 SDK 就 NPE。值本身不需要真实 —— 本地服不校验 Firebase token。
_FIREBASE_FID = "ag2-local-fid-0001"


@app.post("/v1/projects/{project}/installations")
async def _fb_create_installation(project: str):
    print("[firebase] create installation project=%r" % project, flush=True)
    return JSONResponse({
        "fid": _FIREBASE_FID,
        "refreshToken": "ag2-local-refresh-token-0001",
        "authToken": {
            "token": "ag2-local-auth-token-0001",
            "expiresIn": "604800s",
        },
    })


@app.post("/v1/projects/{project}/installations/{fid}/authTokens:generate")
async def _fb_generate_auth_token(project: str, fid: str):
    print("[firebase] authTokens:generate project=%r fid=%r" % (project, fid),
          flush=True)
    return JSONResponse({
        "token": "ag2-local-auth-token-0001",
        "expiresIn": "3600s",
    })


@app.delete("/v1/projects/{project}/installations/{fid}")
async def _fb_delete_installation(project: str, fid: str):
    print("[firebase] delete installation project=%r fid=%r" % (project, fid),
          flush=True)
    return JSONResponse({"fid": fid})


@app.api_route(
    "/{full_path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def catch_all(full_path: str, request: Request):
    """兜底：所有没匹配到路由的请求都从这里过，回 {"success":true}（16 字节）。

    ★★ 2026-10-30 用户拍板「只加日志、不改状态码」。

      这个假 200 已经把同一个问题藏起来四次了，注释里每次都写着「同一兜底坑」：
          HEAD /apk   -> okhttp 以为文件只有 16 字节，从不发 GET
          /page/*     -> 帮助页永远白屏
          /movie/*    -> AVProVideo 打不开，屏幕上蓝块
          /stage_movie/{md5}.mp4 -> 同上（今天刚修）
      共同点：客户端要的路径服务端没有，**回的却是成功**，于是没人发现。

      改状态码有风险（Growthbeat/Firebase 那类 SDK 可能把 404 当失败重试），
      所以这里只做一件事：把「真实客户端」落到兜底的路径打到控制台 ——
      扫描器那 100 多种 wp-login/.env 之类不记，否则刷屏。

      同一路径 60 秒内只打一行（`/tr/` 这类埋点一次启动就几百条）。
      进程内去重，两个 uvicorn 进程各有各的，够用。
    """
    try:
        _ua = request.headers.get("user-agent") or ""
        _real = (_ua.startswith("UnityPlayer/")
                 or (_ua.startswith("Dalvik/") and "Android" in _ua)
                 or (_ua.startswith("Mozilla/5.0") and "Android" in _ua
                     and "wv)" in _ua))
        if _real:
            _p = "/" + (full_path or "")
            _now = time.time()
            if _now - _CATCHALL_SEEN.get(_p, 0.0) > 60.0:
                _CATCHALL_SEEN[_p] = _now
                print("[catchall] %s %s  ua=%s"
                      % (request.method, _p, _ua[:60]), flush=True)
    except Exception:
        pass
    return await _handle(request)
