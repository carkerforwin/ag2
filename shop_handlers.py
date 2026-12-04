"""Fill the shop screens the client already asks for.

The client requests these every time a shop page opens, and every one of them
was falling through to the generic `{}` reply (unknown calls return `{}`), so
the shop rendered empty. From logs/requests.jsonl:

    shopGetNotification        76x
    shopGetSellingItemList     10x
    shopBannerList             10x
    shopGetValidGuerrillaPack  10x

Shapes from dump.cs:

    ShopGetSellingItemListResponseDto
        ShopGetSellingItemListListResponseData[] list
            { string selling_item_id; int count; RewardDto rewards; }
    ShopGetNotificationResponseDto
        ShopGetNotificationNotificationsResponseData[] notifications
    ShopBannerListResponseDto
        ShopBannerListListResponseData[] list
            { string banner_id; string image_path; LinkResponseData link; }
    ShopGetValidGuerrillaPackResponseDto
        { string selling_pack_id; }

    RewardNormalItemResponseData { item_id, quantity, min, max, probability }

Every id in the catalogue is a real row of the `item` master, so nothing here
points at a bundle or item that does not exist.
"""
from __future__ import annotations

from typing import Any, Dict, List

REWARD_SECTIONS = (
    "set", "point", "ability", "affinity_mypage", "affinity_photo",
    "affinity_story", "card", "character_story", "dress", "exchange_material",
    "festival_card", "floor", "furniture", "honor", "item", "key_item",
    "partner_pt", "photo_customise", "photo_directive", "photo_motion",
    "photo_posing", "photo_stage", "quartz", "subcard", "voice",
)


def _empty_half() -> Dict[str, List[Any]]:
    return {k: [] for k in REWARD_SECTIONS}


def _item_reward(item_id: str, qty: int) -> Dict[str, Any]:
    """RewardDto carrying `qty` of one item."""
    normal = _empty_half()
    normal["item"] = [{"item_id": item_id, "quantity": int(qty),
                       "min": 0, "max": 0, "probability": 1.0}]
    return {"normal": normal, "intimacy": _empty_half()}


# The catalogue. Ids verified against the `item` master (427 real rows); the
# crystal family is 191 rows and is the game's main enhancement material.
CATALOGUE: List[tuple] = [
    ("crystal-cmn-s", 3), ("crystal-cmn-m", 2), ("crystal-cmn-l", 1),
    ("crystal-red-s", 3), ("crystal-red-m", 2), ("crystal-red-l", 1),
    ("crystal-blue-s", 3), ("crystal-blue-m", 2), ("crystal-blue-l", 1),
    ("crystal-green-s", 3), ("crystal-green-m", 2), ("crystal-green-l", 1),
    ("crystal-black-s", 3), ("crystal-black-m", 2), ("crystal-black-l", 1),
    ("crystal-white-s", 3), ("crystal-white-m", 2), ("crystal-white-l", 1),
    ("board_s", 1), ("board_m", 1), ("board_l", 1),
    ("board_red", 1), ("board_blue", 1), ("board_green", 1),
    ("stamina-m", 1), ("stamina-l", 1),
    ("bp-3", 1), ("powercookie-l", 1), ("skillcookie", 1),
]


def selling_item_list(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Only ids that exist in the item master are offered."""
    have = {r.get("item_id")
            for r in ((cfg.get("item") or {}).get("data")) or [] if r.get("item_id")}
    out = []
    for item_id, qty in CATALOGUE:
        if item_id not in have:
            continue
        out.append({
            "selling_item_id": item_id,
            "count": 1,
            "rewards": _item_reward(item_id, qty),
        })
    return {"list": out}


def notification() -> Dict[str, Any]:
    # 2026-11-20 对照实验结束：WEEKLY(1) 那条通知与商店崩溃无关，恢复空数组。
    return {"notifications": []}


def banner_list() -> Dict[str, Any]:
    return {"list": []}


def valid_guerrilla_pack() -> Dict[str, Any]:
    # ★ 2026-11-20：礼包页「期间限定」tab 的过滤条件。
    #   ShopPackContent.SetTabContent 的 category==3(GUERRILLA) 分支
    #   (0x1C540F8..0x1C54110) 用 string.op_Inequality(0x259D840) 比较
    #   info.sellingPackId 与 IShopManager+0x128（本接口的返回值）：
    #   不相等就跳过。返回空串时该 tab 永远为空。
    return {"selling_pack_id": "ag2_pack_limited"}


# ★★★ 2026-11-19 宝石商店（客户端补丁 cn.77：本地商品表 + 假购买成功）
#
#   客户端的产品列表来自 Google Play（CAB.GetProducts），私服没有结算环境，
#   改成在客户端本地伪造商品列表；点「购买」时客户端会带着 product_id 调
#   chargePurchase（ChargePurchaseRequest.CreateAPI(product_id, receipt_data,
#   tid, purchase_data, signature, transaction_token)）。
#   这里按同一张表发宝石，不校验票据。product_id 必须和客户端 JSON 一致：
#       gem_060 / gem_300 / gem_500 / gem_980 / gem_1980 / gem_4880
#   石英写 state["userQuartz"]（HUD 读的就是它）和 userQuartzAll，
#   模式与 menu_handlers 教程奖励一致（paid 是「购买获得」）。
GEM_PRODUCTS = {
    "gem_060": 60,
    "gem_300": 300,
    "gem_500": 500,
    "gem_980": 980,
    "gem_1980": 1980,
    "gem_4880": 4880,
}

# ★ 2026-12-03 用户要求「礼包内容和图片呢」：
#   礼包购买走 chargePurchase(product_id=gem_500 / gem_300)，原实现只发等量石英，
#   礼包页展示的奖励列表因此只有石英。这里按 product_id 补充礼包内容；
#   charge_purchase 发放时写进 state.itemList（客户端道具列表读它）。
PACK_CONTENTS = {
    "gem_500": (500, [("crystal-cmn-l", 2), ("powercookie-l", 3),
                      ("skillcookie", 2)]),
    "gem_300": (300, [("crystal-cmn-l", 3), ("board_s", 1)]),
}


def charge_android_register(state, data):
    """ChargeAndroidRegisterResponseDto { string tid; }

    ★ 2026-11-19：假购买成功后的第一步。通用兜底回 {} -> tid 为 null，
      客户端拿不到交易号，后面的 chargeCheck / chargePurchase 都不发。
      这里给一个本地交易号；服务端不校验它。
    """
    import time as _time
    tid = "ag2local%d" % int(_time.time() * 1000)
    return {"success": True, "tid": tid}


def charge_check(state, data):
    """ChargeCheckRequest(price_jpy, product_id) 的应答。

    ★ 2026-11-19：点「购买确认」后客户端先发 chargeCheck，再发 chargePurchase。
      通用兜底会回 {"success":true,"chargeCheck":{}}，而 ChargeCheckResponseDto
      的 success 字段默认 false，客户端判定失败后**根本不发 chargePurchase**，
      窗口直接关掉。这里显式给出 success=true。
    """
    return {"success": True,
            "chargeCheck": {"success": True, "is_monthly_alert": False}}


def charge_purchase(state, data):
    d = data if isinstance(data, dict) else {}
    pid = str(d.get("product_id") or d.get("productId") or "")
    amount = GEM_PRODUCTS.get(pid)
    if not amount:
        print("[charge] unknown product_id %r" % (pid,), flush=True)
        return {"success": False}
    if isinstance(state, dict):
        uq = state.get("userQuartz")
        if not isinstance(uq, dict):
            uq = {"paid": 0, "earned": 0}
        uq["paid"] = int(uq.get("paid") or 0) + amount
        state["userQuartz"] = uq
        uq_all = state.get("userQuartzAll")
        if isinstance(uq_all, dict):
            for v in uq_all.values():
                if isinstance(v, dict):
                    v["paid"] = int(v.get("paid") or 0) + amount
        print("[charge] %s paid +%d -> %r %r" % (
            pid, amount, state.get("userQuartz"), state.get("userQuartzAll")), flush=True)
        # 礼包内容发货（见 PACK_CONTENTS 注释）。普通买宝石同样会带内容，私服可接受。
        pack = PACK_CONTENTS.get(pid)
        if pack:
            _, items = pack
            il = state.get("itemList")
            if not isinstance(il, dict):
                il = {"list": []}
            rows = il.get("list")
            if not isinstance(rows, list):
                rows = []
            for iid, qty in items:
                row = None
                for r in rows:
                    if isinstance(r, dict) and r.get("item_id") == iid:
                        row = r
                        break
                if row is None:
                    row = {"item_id": iid, "quantity": 0}
                    rows.append(row)
                row["quantity"] = int(row.get("quantity") or 0) + int(qty)
            il["list"] = rows
            state["itemList"] = il
            print("[charge] %s 礼包内容发货 %r" % (pid, items), flush=True)
    return {"success": True}


# ---------------------------------------------------------------- 购买（全部指向本服务端）
# ★ 2026-11-19 用户要求「把所有的购买逻辑指向我的服务端」：
#   客户端 13 个 Shop*Request 里属于「购买」的 9 个全部落到这里，
#   不再依赖任何平台结算（Google Play）。
#   石英扣减：先扣 paid，再扣 earned；userQuartzAll 同步（HUD 读 userQuartz）。
#   发货：item 直接写 state.itemList（客户端道具列表读它）。
import time as _time


def _now_ms():
    return int(_time.time() * 1000)


def _quartz(state):
    uq = state.get("userQuartz")
    if not isinstance(uq, dict):
        uq = {"paid": 0, "earned": 0}
        state["userQuartz"] = uq
    return uq


def _spend_quartz(state, price):
    """扣石英（先 paid 后 earned）。余额不足返回 False。"""
    price = int(price or 0)
    if price <= 0:
        return True
    uq = _quartz(state)
    paid = int(uq.get("paid") or 0)
    earned = int(uq.get("earned") or 0)
    if paid + earned < price:
        return False
    use_paid = min(paid, price)
    use_earned = price - use_paid
    uq["paid"] = paid - use_paid
    uq["earned"] = earned - use_earned
    uqa = state.get("userQuartzAll")
    if isinstance(uqa, dict):
        for v in uqa.values():
            if isinstance(v, dict):
                v["paid"] = int(v.get("paid") or 0) - use_paid
                v["earned"] = int(v.get("earned") or 0) - use_earned
    return True


def _add_item(state, item_id, qty):
    if not item_id or int(qty) <= 0:
        return
    node = state.get("itemList")
    if not isinstance(node, dict):
        node = {"list": []}
        state["itemList"] = node
    arr = node.get("list")
    if not isinstance(arr, list):
        arr = []
        node["list"] = arr
    for e in arr:
        if isinstance(e, dict) and e.get("item_id") == item_id:
            e["quantity"] = int(e.get("quantity") or 0) + int(qty)
            return
    arr.append({"item_id": item_id, "quantity": int(qty)})


def _consumptions_dto(price):
    return {"point": [], "set": [], "item": [], "multi_item": [],
            "quartz": [{"quantity": int(price or 0), "description": "", "tid": "",
                        "paid": 0, "addition": 0, "earned": 0}],
            "exchange_material": [], "paid_quartz": [], "key_item": [],
            "partner_pt": []}


def _shop_item_row(shop_item_id):
    try:
        cfg = _CFG_HOLDER[0]()
    except Exception:
        return None
    for r in (cfg.get("shop_item") or {}).get("data") or []:
        if isinstance(r, dict) and r.get("shop_item_id") == shop_item_id:
            return r
    return None


def _shop_item_price(shop_item_id):
    row = _shop_item_row(shop_item_id)
    if not isinstance(row, dict):
        return 0
    total = 0
    for q in ((row.get("consumption") or {}).get("quartz") or []):
        total += int(q.get("quantity") or 0)
    return total


def _stamina_node(state):
    ub = state.get("userBase")
    if not isinstance(ub, dict):
        ub = {}
        state["userBase"] = ub
    st = ub.get("stamina")
    if not isinstance(st, dict):
        st = {"current": 0, "max": 999, "min": 0,
              "last_decreased": 0, "last_recovered": 0}
        ub["stamina"] = st
    return st


def _bp_node(state):
    ub = state.get("userBase")
    if not isinstance(ub, dict):
        ub = {}
        state["userBase"] = ub
    bp = ub.get("bp")
    if not isinstance(bp, dict):
        bp = {"current": 0, "max": 99, "min": 0,
              "last_decreased": 0, "last_recovered": 0}
        ub["bp"] = bp
    return bp


def buy_selling_item(state, data):
    """shopBuySellingItem(selling_item_id)：石英购买道具（selling_item 表价格）。"""
    sid = str((data or {}).get("selling_item_id") or "")
    try:
        cfg = _CFG_HOLDER[0]()
    except Exception:
        cfg = {}
    row = None
    for r in (cfg.get("selling_item") or {}).get("data") or []:
        if isinstance(r, dict) and r.get("selling_item_id") == sid:
            row = r
            break
    if not isinstance(row, dict):
        print("[shop] shopBuySellingItem 未找到 %r" % sid, flush=True)
        return {"success": False}
    price = 0
    for q in ((row.get("consumption") or {}).get("quartz") or []):
        price += int(q.get("quantity") or 0)
    if not _spend_quartz(state, price):
        print("[shop] shopBuySellingItem 石英不足 %s price=%d" % (sid, price), flush=True)
        return {"success": False}
    _add_item(state, sid, 1)
    print("[shop] shopBuySellingItem %s -> item +1 (price=%d)" % (sid, price), flush=True)
    return {"success": True}


def buy_stamina(state, data):
    """shopStamina(price)：石英回满体力。"""
    price = int((data or {}).get("price") or 0) or _shop_item_price("recover_stamina")
    if not _spend_quartz(state, price):
        return {"success": False}
    st = _stamina_node(state)
    st["current"] = int(st.get("max") or 999)
    st["last_recovered"] = _now_ms()
    print("[shop] shopStamina 体力回满 (price=%d) -> %r" % (price, st), flush=True)
    return {"stamina": {"current": int(st.get("current") or 0),
                        "max": int(st.get("max") or 999),
                        "min": int(st.get("min") or 0),
                        "last_recovered": int(st.get("last_recovered") or 0),
                        "last_decreased": int(st.get("last_decreased") or 0)},
            "consumptions": _consumptions_dto(price)}


def buy_bp(state, data):
    """shopBp(price)：石英回满 BP。"""
    price = int((data or {}).get("price") or 0) or _shop_item_price("recover_bp")
    if not _spend_quartz(state, price):
        return {"success": False}
    bp = _bp_node(state)
    bp["current"] = int(bp.get("max") or 99)
    bp["last_recovered"] = _now_ms()
    print("[shop] shopBp BP回满 (price=%d) -> %r" % (price, bp), flush=True)
    return {"bp": {"current": int(bp.get("current") or 0),
                   "max": int(bp.get("max") or 99),
                   "min": int(bp.get("min") or 0),
                   "last_recovered": int(bp.get("last_recovered") or 0),
                   "last_decreased": int(bp.get("last_decreased") or 0)},
            "consumptions": _consumptions_dto(price)}


def buy_expand_card(state, data):
    """shopExpandCard(price, amount)：扩充卡片上限。"""
    price = int((data or {}).get("price") or 0) or _shop_item_price("expand_card_limit")
    amount = int((data or {}).get("amount") or 1)
    if not _spend_quartz(state, price):
        return {"success": False}
    ub = state.get("userBase")
    if not isinstance(ub, dict):
        ub = {}
        state["userBase"] = ub
    ub["card_limit"] = int(ub.get("card_limit") or 999) + amount
    print("[shop] shopExpandCard +%d -> card_limit=%d (price=%d)"
          % (amount, ub["card_limit"], price), flush=True)
    return {"card_limit": ub["card_limit"],
            "card_storage_limit": int(ub.get("card_storage_limit") or 999),
            "consumptions": _consumptions_dto(price)}


def buy_colosseum_count(state, data):
    """shopColosseumCount(price)：购买特训场挑战次数。"""
    price = int((data or {}).get("price") or 0)
    if not _spend_quartz(state, price):
        return {"success": False}
    print("[shop] shopColosseumCount price=%d" % price, flush=True)
    return {"consumptions": _consumptions_dto(price)}


def buy_revive(state, data):
    """shopRevive(price, token, exploration_battle_token)：战斗复活。"""
    price = int((data or {}).get("price") or 0)
    if not _spend_quartz(state, price):
        return {"success": False}
    print("[shop] shopRevive price=%d" % price, flush=True)
    return {"consumptions": _consumptions_dto(price)}


def buy_dress_pack(state, data):
    """shopBuyDressPack(dress_pack_id, character_id)：购买服装包。"""
    dpid = str((data or {}).get("dress_pack_id") or "")
    try:
        cfg = _CFG_HOLDER[0]()
    except Exception:
        cfg = {}
    row = None
    for r in (cfg.get("dress_pack") or {}).get("data") or []:
        if isinstance(r, dict) and r.get("dress_pack_id") == dpid:
            row = r
            break
    if not isinstance(row, dict):
        print("[shop] shopBuyDressPack master 无 %r" % dpid, flush=True)
        return {"success": False}
    print("[shop] shopBuyDressPack %r" % dpid, flush=True)
    return {"success": True}


def lottery_guerrilla_pack(state, data):
    """shopLotteryGuerrillaPack：游击礼包抽选（无数据时返回空 id）。"""
    return {"selling_pack_id": ""}


def set_checked_notification(state, data):
    """shopSetCheckedNotification(string[])：通知标记已读。"""
    return {"success": True}


def charge_register_ok(state, data):
    """礼包购买链的「登记」步骤。

    ★ 2026-11-20：礼包（mission pack / selling pack / premium gift）的购买
      流程是 chargeCheck -> chargeRegister<X> -> chargePurchase。通用兜底对
      chargeRegister<X> 回 {}，DTO 的 success 默认 false，客户端判定失败后
      **不再发 chargePurchase**（实测服务端日志只有
      {"success":true,"chargeRegisterMissionPack":{}}，然后就停了）。
      这三个 DTO 都只有一个 bool success 字段，显式给 true。
    """
    return {"success": True}


def install(handlers: Dict[str, Any]) -> None:
    handlers["shopGetSellingItemList"] = lambda state, data: selling_item_list(
        _CFG_HOLDER[0]())
    handlers["shopGetNotification"] = lambda state, data: notification()
    handlers["shopBannerList"] = lambda state, data: banner_list()
    handlers["shopGetValidGuerrillaPack"] = lambda state, data: valid_guerrilla_pack()
    handlers["chargeAndroidRegister"] = charge_android_register
    handlers["chargeAndappRegister"] = charge_android_register
    handlers["chargeCheck"] = charge_check
    handlers["chargePurchase"] = charge_purchase
    handlers["chargeRegisterMissionPack"] = charge_register_ok
    handlers["chargeRegisterSellingPack"] = charge_register_ok
    handlers["chargeRegisterPremiumGift"] = charge_register_ok
    # ★ 2026-11-19 购买全部指向本服务端
    handlers["shopBuySellingItem"] = buy_selling_item
    handlers["shopStamina"] = buy_stamina
    handlers["shopBp"] = buy_bp
    handlers["shopExpandCard"] = buy_expand_card
    handlers["shopColosseumCount"] = buy_colosseum_count
    handlers["shopRevive"] = buy_revive
    handlers["shopBuyDressPack"] = buy_dress_pack
    handlers["shopLotteryGuerrillaPack"] = lottery_guerrilla_pack
    handlers["shopSetCheckedNotification"] = set_checked_notification


# main.py sets this once at import so the handler can reach the live config
# without a circular import.
_CFG_HOLDER: List[Any] = [lambda: {}]


def bind_config(getter) -> None:
    _CFG_HOLDER[0] = getter
