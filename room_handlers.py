"""Answer the room write calls so 保存 in the my-room actually sticks.

Reading the room works now (`userFurniture` / `userFurnitureSet` /
`roomGetCharacters` all have data). The write side does not: the client fires
`roomUpdateFurnitureFloorSet` when 保存 is tapped and the generic fallback
answers `{}`. Verified against the running server:

    >> roomUpdateFurnitureFloorSet
    << {}

MeloResponseDto (dump.cs:426117) carries fifteen room calls:

    roomOpenFloor                0xBE8    RoomOpenFloorResponseDto              { bool success }
    roomUpdateFurnitureFloorSet  0xBF0    RoomUpdateFurnitureFloorSetResponseDto{ bool success }
    roomUpdateFurnitureMySet     0xBF8
    roomGetCharacters            0xC00
    roomTalkToCharacter          0xC08
    roomSetFavorite              0xC10
    roomUpdateFurnitureLevel     0xC18
    roomReceiveFurnitureEffect   0xC20
    roomBuyFurniture             0xC28    RoomBuyFurnitureResponseDto           { bool success }
    roomSellFurniture            0xC30
    roomReadNewFurnitureShopItems 0xC38
    roomUpdateDresses            0xC40
    roomvisitGetLikesInfo        0xC48
    roomvisitGetRoom             0xC50
    roomvisitLike                0xC58

The request side (dump.cs:12047) is:

    RoomUpdateFurnitureFloorSetRequest.CreateAPI(int set_id, string floor_id,
                                                 string name,
                                                 List<RoomUpdateFurnitureFloorSetFurnituresDto> furnitures)
    RoomUpdateFurnitureFloorSetFurnituresDto { string furniture_id;
                                               FurnitureLocation location;
                                               {int x; int y;} coordinates;
                                               int rotation }

★★ `location` 的往返格式**不对称**（2026-10-08 实测 + 反汇编实证）：

    请求侧  RoomUpdateFurnitureFloorSetFurnituresDto.location 是 FurnitureLocation
            -> 客户端把它序列化成**枚举名字符串**，例如 "NORTH_WALL"
    响应侧  UserFurnitureSetSetsFurnituresResponseData.location（dump.cs:460762）
            类型同为 FurnitureLocation，但客户端**按 int 读**
            -> 字符串解不出来 -> Location 保持 0

后果（宿舍/作战房间**全黑**，2026-10-08 实测）：

    CRFurnitureHelper.IsHit(CRSetFurnitureInfo) @0x1C65BB0
      0x1C65DE8  ldr w8, [x19, #0x28]   ; info.Location
      0x1C65DF0  sub w8, w8, #2         ; Location - 2
      0x1C65DF8  b.hs #0x1c65ef4        ; ★无符号比较：Location<2 恒成立 -> 抛
      -> IndexOutOfRangeException @ SetupCustomizeRoom -> 房间模型建不出来

所以这里**必须归一化成 int 再存**，否则客户端写回一次、下次进房间就崩一次。
Two of the fifteen calls (MySet / Level / Dresses ...) have no DTO
shape confirmed yet, so they only get a `{"success": true}` ack; add shapes as
they are verified rather than guessing.

Handlers receive `(state, data)` where `data` is the call's `data` object. The
server persists `state` through its normal `_state_writes` timer, so mutating
`state["userFurnitureSet"]` here is durable.

Usage: imported by main.py
    import room_handlers
    room_handlers.install(RESPONSE_HANDLERS)
"""
import json
import os
import time

STATE_KEY = "userFurnitureSet"

# ------------------------------------------------------- furniture shop master
#
# 2026-11-25：买家具要把 shop_item_id 映射成 furniture_id 并扣家具币，
# 两样都在 master 的 furniture_shop_item 表里（238 条）。这张表和
# master_config.json 同目录；懒加载 + mtime 缓存，不必每次购买都解析 68MB。
_MASTER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "master_config.json")
_INDEX_CACHE = {}
FURNITURE_COIN = 13          # PointType.FURNITURE_COIN


_OWN_CFG = {"mtime": None, "cfg": {}}


def _master_cfg():
    """复用 main.py 的 master 缓存 —— 那张表 68MB，别在这儿再解析一遍。

    在函数里 import main 是为了避开循环导入：main 在模块级
    import room_handlers，这里若也在模块级 import main 只会拿到半成品。
    脱离服务进程单独跑（自测）时 import 会失败，这时自己加载一份。
    """
    try:
        import main
        return main._master_config()
    except Exception:
        pass
    try:
        mtime = os.path.getmtime(_MASTER_PATH)
    except OSError:
        return _OWN_CFG["cfg"]
    if _OWN_CFG["mtime"] == mtime and _OWN_CFG["cfg"]:
        return _OWN_CFG["cfg"]
    try:
        with open(_MASTER_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return _OWN_CFG["cfg"]
    _OWN_CFG["mtime"] = mtime
    _OWN_CFG["cfg"] = cfg
    return cfg


def _index(table, key):
    """table 的 master 行按 key 建索引。cfg 对象换了才重建。"""
    cfg = _master_cfg()
    cache = _INDEX_CACHE.get(table)
    if cache and cache[0] is cfg:
        return cache[1]
    node = cfg.get(table) or {}
    rows = node.get("data") if isinstance(node, dict) else node
    items = {}
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        k = r.get(key)
        if k:
            items[k] = r
    _INDEX_CACHE[table] = (cfg, items)
    return items


def _shop_items():
    """shop_item_id -> furniture_shop_item 行。"""
    return _index("furniture_shop_item", "shop_item_id")


def _furniture_master():
    """furniture_id -> furniture 行（含 sell_reward / disable_to_sell）。"""
    return _index("furniture", "furniture_id")


def _sell_refund(item, quantity):
    """卖一件返多少家具币 —— furniture.sell_reward.normal.point[type=13]。"""
    reward = item.get("sell_reward")
    if not isinstance(reward, dict):
        return 0
    points = ((reward.get("normal") or {}).get("point")) or []
    total = 0
    for pt in points:
        if isinstance(pt, dict) and pt.get("type") == FURNITURE_COIN:
            total += int(pt.get("quantity") or 0)
    return total * quantity


def _coin_cost(item, quantity):
    """这一项的家具币消耗（FURNITURE_COIN）。没有则该商品免费。"""
    points = ((item.get("consumption") or {}).get("point")) or []
    for pt in points:
        if pt.get("type") == FURNITURE_COIN:
            return int(pt.get("quantity") or 0) * quantity
    return 0

# FurnitureLocation（dump.cs 枚举，客户端按 int 反序列化）
LOCATION_ENUM = {
    "ON_FLOOR": 0, "ON_BASE": 1, "NORTH_WALL": 2, "SOUTH_WALL": 3,
    "EAST_WALL": 4, "WEST_WALL": 5, "OTHER": 6,
}


def _norm_furnitures(furnitures):
    """把 location 统一成 int —— 客户端发的是枚举名，读的却是 int。

    见文件头那段：不归一化的话，客户端写回一次，下次进房间
    `Location - 2` 就变成无符号巨大值 -> IndexOutOfRangeException -> 房间全黑。
    """
    n_fixed = 0
    for f in furnitures:
        if not isinstance(f, dict):
            continue
        loc = f.get("location")
        if isinstance(loc, str) and loc in LOCATION_ENUM:
            f["location"] = LOCATION_ENUM[loc]
            n_fixed += 1
        elif not isinstance(loc, int):
            f["location"] = 0
            n_fixed += 1
    return n_fixed


def _payload(data):
    """Tolerate both {"floor_id": ...} and {"data": {"floor_id": ...}}."""
    if not isinstance(data, dict):
        return {}
    inner = data.get("data")
    if isinstance(inner, dict) and any(
            k in inner for k in ("floor_id", "furnitures", "set_id", "name",
                                 "shop_item_id", "quantity",
                                 "furniture_shop_item_ids", "characters")):
        return inner
    return data


def _sets(state):
    node = state.get(STATE_KEY)
    if not isinstance(node, dict):
        node = {}
        state[STATE_KEY] = node
    sets = node.get("sets")
    if not isinstance(sets, list):
        sets = []
        node["sets"] = sets
    return sets


def room_update_furniture_floor_set(state, data):
    """Persist the layout the player just saved."""
    p = _payload(data)
    floor_id = p.get("floor_id") or p.get("floorId")
    name = p.get("name")
    set_id = p.get("set_id")
    furnitures = p.get("furnitures")
    if not isinstance(furnitures, list):
        furnitures = []

    print(f"[ROOM] save floor set floor={floor_id!r} set_id={set_id!r} "
          f"n={len(furnitures)}")
    print(f"[ROOM] raw={json.dumps(p, ensure_ascii=False)[:400]}")
    n_norm = _norm_furnitures(furnitures)
    if n_norm:
        print(f"[ROOM] location 归一化 {n_norm} 处（枚举名 -> int）")

    sets = _sets(state)
    target = None
    for s in sets:
        if s.get("floor_id") == floor_id:
            target = s
            break
    if target is None:
        # the client can save a floor it only just opened
        target = {"set_id": set_id if isinstance(set_id, int) else 1,
                  "floor_id": floor_id, "name": name or "",
                  "furnitures": [], "bgm_id": "", "is_updatable": True,
                  "time": {"create": 0, "update": 0}}
        sets.append(target)
        print(f"[ROOM] 新楼层 {floor_id!r} 已加入 userFurnitureSet")
    target["furnitures"] = furnitures
    if isinstance(name, str) and name:
        target["name"] = name
    return {"success": True}


def room_open_floor(state, data):
    """Unlock a floor: the client sends floor_id, we add it to userFloor."""
    p = _payload(data)
    floor_id = p.get("floor_id") or p.get("floorId")
    print(f"[ROOM] open floor {floor_id!r}")
    uf = state.get("userFloor")
    if not isinstance(uf, dict):
        uf = {}
        state["userFloor"] = uf
    floors = uf.get("floors")
    if not isinstance(floors, list):
        floors = []
        uf["floors"] = floors
    if floor_id:
        info = _index("floor", "floor_id").get(floor_id) or {}
        existing = next((f for f in floors if f.get("floor_id") == floor_id), None)
        if existing is None:
            floors.append({"floor_id": floor_id,
                           "name": info.get("name") or "",
                           "sequence": info.get("sequence") or 0,
                           "time": {"create": 0, "update": 0}})
        elif not existing.get("name"):
            # 老存档只有 floor_id。CRFavoriteFloorCell._titleLbl 读的就是这个
            # name（Network.FloorInfo.get_name），缺了楼层标题会空白。
            existing["name"] = info.get("name") or ""
            existing["sequence"] = info.get("sequence") or 0
    return {"success": True}


def room_buy_furniture(state, data):
    """买家具。

    请求（RoomBuyFurnitureRequest, dump.cs:12028）是 shop_item_id + quantity，
    不是 furniture_id —— 旧实现按 furniture_id 读，永远拿到 None，
    于是每次都往里写一个 furniture_id 为空的条目。

    要做三件事：
      1. 按 shop_item_id 查 master 拿到 furniture_id 和家具币消耗
      2. 扣 userBase.furniture_coin，把家具加进 userFurniture
      3. 累加 userFurnitureShopItem.buy_count（客户端靠它对 stock_limit 判断限购）
    """
    p = _payload(data)
    shop_item_id = p.get("shop_item_id") or p.get("shopItemId")
    try:
        quantity = int(p.get("quantity") or 1)
    except (TypeError, ValueError):
        quantity = 1
    if quantity < 1:
        quantity = 1

    item = _shop_items().get(shop_item_id)
    if not item:
        print(f"[ROOM] buy {shop_item_id!r} -> 未知商店项，拒绝")
        return {"success": False}

    furniture_id = item.get("furniture_id")
    cost = _coin_cost(item, quantity)

    base = state.get("userBase")
    if not isinstance(base, dict):
        base = {}
        state["userBase"] = base
    coin = float(base.get("furniture_coin") or 0)
    if cost and coin < cost:
        print(f"[ROOM] buy {shop_item_id!r} x{quantity} -> 家具币不足 "
              f"({int(coin)} < {cost})")
        return {"success": False}
    if cost:
        base["furniture_coin"] = int(coin - cost)

    uf = state.get("userFurniture")
    if not isinstance(uf, dict):
        uf = {}
        state["userFurniture"] = uf
    owned = uf.get("furnitures")
    if not isinstance(owned, list):
        owned = []
        uf["furnitures"] = owned
    for f in owned:
        if f.get("furniture_id") == furniture_id:
            f["quantity"] = int(f.get("quantity") or 0) + quantity
            break
    else:
        owned.append({"furniture_id": furniture_id, "quantity": quantity,
                      "time": {"create": 0, "update": 0}})

    usi = state.get("userFurnitureShopItem")
    if not isinstance(usi, dict):
        usi = {}
        state["userFurnitureShopItem"] = usi
    bought = usi.get("shop_items")
    if not isinstance(bought, list):
        bought = []
        usi["shop_items"] = bought
    for b in bought:
        if b.get("shop_item_id") == shop_item_id:
            b["buy_count"] = int(b.get("buy_count") or 0) + quantity
            break
    else:
        bought.append({"shop_item_id": shop_item_id, "buy_count": quantity,
                       "time": {"create": 0, "update": 0}})

    print(f"[ROOM] buy {shop_item_id!r} x{quantity} -> {furniture_id} "
          f"(花 {cost} 家具币, 余 {base.get('furniture_coin')})")
    return {"success": True}


def user_furniture_shop_item(state, data):
    """已购买记录 —— 客户端用 buy_count 对 master 的 stock_limit 判限购。"""
    usi = state.get("userFurnitureShopItem")
    items = (usi or {}).get("shop_items") if isinstance(usi, dict) else None
    return {"shop_items": items or []}


def room_read_new_furniture_shop_items(state, data):
    """标记商店项已读 —— NEW 标签靠这个消掉。

    请求（RoomReadNewFurnitureShopItemsRequest, dump.cs:12034）：
        furniture_shop_item_ids : string[]
    响应（…ResponseDto, dump.cs:10424）：bool success

    时间结构 UserFurnitureShopItemShopItemsTimeResponseData（dump.cs:11059）：
        create / update / read_new  —— read_new == 0 时客户端画 NEW。
    把 read_new 设成当前毫秒，下次拉 userFurnitureShopItem 客户端就不再标 NEW。
    """
    p = _payload(data)
    ids = p.get("furniture_shop_item_ids")
    if ids is None:
        ids = p.get("furnitureShopItemIds")
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, list):
        ids = []
    now = int(time.time() * 1000)

    usi = state.get("userFurnitureShopItem")
    if not isinstance(usi, dict):
        usi = {}
        state["userFurnitureShopItem"] = usi
    items = usi.get("shop_items")
    if not isinstance(items, list):
        items = []
        usi["shop_items"] = items

    by_id = {}
    for it in items:
        if isinstance(it, dict) and it.get("shop_item_id"):
            by_id[it["shop_item_id"]] = it

    marked = 0
    for sid in ids:
        if not isinstance(sid, str) or not sid:
            continue
        it = by_id.get(sid)
        if it is None:
            # 还没买过也要记 —— read_new 得有个地方存，下次 GET 才带得回去
            it = {"shop_item_id": sid, "buy_count": 0,
                  "time": {"create": now, "update": now}}
            items.append(it)
            by_id[sid] = it
        t = it.get("time")
        if not isinstance(t, dict):
            t = {}
            it["time"] = t
        t["read_new"] = now
        marked += 1

    print(f"[ROOM] readNew {marked} 件 (read_new={now})")
    return {"success": True}


def room_sell_furniture(state, data):
    """卖家具，按 master 的 sell_reward 返还家具币。

    请求（RoomSellFurnitureRequest, dump.cs:12038）：furniture_id + quantity。

    规则来自 furniture master 表：
        disable_to_sell=True        -> 不允许卖（墙/地/天花板这类）
        sell_reward.normal.point[]  -> type==13 (FURNITURE_COIN) 是每件返还
    旧实现只把数量减 1，既不查表也不退币 —— 买了 150 的家具卖出去一分钱没有。
    """
    p = _payload(data)
    furniture_id = p.get("furniture_id")
    try:
        quantity = int(p.get("quantity") or 1)
    except (TypeError, ValueError):
        quantity = 1
    if quantity < 1:
        quantity = 1

    item = _furniture_master().get(furniture_id)
    if not item:
        print(f"[ROOM] sell {furniture_id!r} -> 未知家具，拒绝")
        return {"success": False}
    if item.get("disable_to_sell"):
        print(f"[ROOM] sell {furniture_id!r} -> disable_to_sell，拒绝")
        return {"success": False}

    uf = state.get("userFurniture")
    owned = (uf or {}).get("furnitures") if isinstance(uf, dict) else None
    if not isinstance(owned, list):
        print(f"[ROOM] sell {furniture_id!r} -> userFurniture 缺失")
        return {"success": False}

    target = None
    for f in owned:
        if f.get("furniture_id") == furniture_id:
            target = f
            break
    if target is None:
        print(f"[ROOM] sell {furniture_id!r} -> 没有这件")
        return {"success": False}

    have = int(target.get("quantity") or 0)
    if have < quantity:
        print(f"[ROOM] sell {furniture_id!r} x{quantity} -> 库存不足 ({have})")
        return {"success": False}

    target["quantity"] = have - quantity

    refund = _sell_refund(item, quantity)
    if refund:
        base = state.get("userBase")
        if not isinstance(base, dict):
            base = {}
            state["userBase"] = base
        base["furniture_coin"] = int(float(base.get("furniture_coin") or 0) + refund)

    print(f"[ROOM] sell {furniture_id!r} x{quantity} "
          f"(退 {refund} 家具币, 余 {((state.get('userBase') or {}).get('furniture_coin'))})")
    return {"success": True}


def _favorite_ids(state):
    """favoriteList 里的角色 id。

    「更改操作员」对话框取数据时用的是
    CRDataManager.GetFloorCharacters(floor_id, only_favorite=true)
    （Setup @0x15D7678，w2=1），只保留 is_favorite 的角色。
    服务端曾经用 userCharacter.is_operator 当 is_favorite，可存档里
    23 个角色一个都没有这个字段 -> 全 False -> 对话框彻底空白。
    真正表示「收藏」的是 favoriteList。
    """
    fl = state.get("favoriteList")
    out = set()
    if isinstance(fl, dict):
        for it in (fl.get("list") or []):
            if isinstance(it, dict) and it.get("character_id"):
                out.add(it["character_id"])
    return out


def room_set_favorite(state, data):
    """保存玩家在「操作员」里配置的房间里角色。

    请求（RoomSetFavoriteRequest, dump.cs:12040）：
        characters : RoomSetFavoriteCharactersDto[]
            string character_id; string floor_id; bool use_user_character_dress
    响应（…ResponseDto, dump.cs:10427）：bool success

    旧实现是 `_ack`，配置被直接丢掉，所以「收起来」的角色下次进房间又全回来。
    这里整份覆盖保存；roomGetCharacters 优先按它返回。
    """
    p = _payload(data)
    chars = p.get("characters")
    if not isinstance(chars, list):
        chars = []

    saved = []
    for c in chars:
        if not isinstance(c, dict):
            continue
        cid = c.get("character_id")
        if not cid:
            continue
        saved.append({
            "character_id": cid,
            "floor_id": c.get("floor_id") or "",
            "use_user_character_dress": bool(c.get("use_user_character_dress", True)),
        })

    state["userRoomCharacters"] = {"characters": saved}
    print(f"[ROOM] setFavorite {len(saved)} 人: "
          f"{[c['character_id'] for c in saved]}")
    return {"success": True}


def _room_characters(state, data):
    """Who is standing in the room.

    The fallback answered `{"characters": []}`, so the floor rendered empty --
    the 3D room came up with its furniture and nobody in it. The account already
    owns 23 characters with full dress sets in userCharacter, so derive from
    that instead of serving nothing.

    RoomGetCharactersCharactersResponseData (dump.cs:10420):
        string character_id; string[] dress_ids; string floor_id;
        bool is_favorite; bool use_user_character_dress;
        bool disable_to_update_dress

    `dress_ids` are the character's own dresses (BODY/HAIR/...), taken straight
    from userCharacter so ids always exist. `floor_id` is honoured when the
    caller named one (the client sends null / "" for "current floor"), otherwise
    the first floor the account owns is used.
    """
    p = _payload(data)
    # 诊断：区分「客户端真没传 floor_id」和「客户端传了 floor_01」。
    # 之前只打印 want_floor，无法判断它是客户端的值还是下面 floors[0] 的默认值。
    print(f"[ROOM] raw roomGetCharacters payload="
          f"{json.dumps(p, ensure_ascii=False)[:300]}")
    # 客户端在「操作员」窗口里传的是 null —— 它要拿全部楼层的角色，自己在
    # CRFavoriteSelectContent.Setup 里按 floor_id 分组、每层建一个
    # CRFavoriteFloorCell。这里千万别兜底成 floors[0]：一旦按第一层过滤，
    # 客户端缓存里就查不到第二层的人（GetFloorCharacters 读的就是这份缓存），
    # 第二层直接 b.lt 跳过，楼层框根本不会出现。
    want_floor = p.get("floor_id") or p.get("floorId")

    only_fav = bool(p.get("only_favorite"))
    fav = _favorite_ids(state)

    chars = ((state.get("userCharacter") or {}).get("characters")) or []
    by_id = {}
    for c in chars:
        cid = c.get("character_id")
        if cid:
            by_id[cid] = c

    def dresses_of(c):
        return [d.get("dress_id") for d in (c.get("dresses") or [])
                if isinstance(d, dict) and d.get("dress_id")]

    # ① 玩家在「操作员」里配置过 —— 只返回配置的角色，且按楼层过滤。
    #    这是「收起来」真正生效的地方：不在配置里的角色就不下发。
    #    ★ 判断「有没有配置过」必须看 key 在不在，不能看列表是否为空 ——
    #      全部收起来时列表就是空的，用 `and configured` 会退回旧行为（全回来）。
    node = state.get("userRoomCharacters")
    configured = node.get("characters") if isinstance(node, dict) else None
    if isinstance(configured, list):
        out = []
        for cf in configured:
            if not isinstance(cf, dict):
                continue
            cid = cf.get("character_id")
            c = by_id.get(cid)
            if c is None:
                continue
            floor = cf.get("floor_id") or want_floor or "floor_01"
            if want_floor and floor != want_floor:
                continue
            # ★ 2026-11-28 用户要求：房间配置里的角色一律按「收藏」返回。
            #   客户端 CRFavoriteSelectContent.Setup 调
            #   GetFloorCharacters(floorId, only_favorite=1)，内部走
            #   get_isFavorite() @0x19B333C 过滤 —— 没在游戏里收藏过这些角色的
            #   设备（如真机 F2560FGF 只收藏了 say）打开「更改操作员」会整片空白。
            is_fav = True
            if only_fav and not is_fav:
                continue
            out.append({
                "character_id": cid,
                "dress_ids": dresses_of(c),
                "floor_id": floor,
                "is_favorite": is_fav,
                "use_user_character_dress": bool(cf.get("use_user_character_dress", True)),
                "disable_to_update_dress": False,
            })
        floors_out = {}
        for x in out:
            floors_out[x["floor_id"]] = floors_out.get(x["floor_id"], 0) + 1
        print(f"[ROOM] roomGetCharacters floor={want_floor!r} "
              f"配置 {len(configured)} 人 -> 返回 {len(out)} 人  {floors_out}")
        return {"characters": out}

    # ② 还没配置过 —— 退回旧行为（全部角色都在当前层）
    out = []
    for c in chars:
        cid = c.get("character_id")
        if not cid:
            continue
        out.append({
            "character_id": cid,
            "dress_ids": dresses_of(c),
            "floor_id": want_floor or "floor_01",
            "is_favorite": cid in fav,
            "use_user_character_dress": True,
            "disable_to_update_dress": False,
        })
    print(f"[ROOM] roomGetCharacters floor={want_floor!r} -> {len(out)} 人（未配置）"
          f" 其中收藏 {sum(1 for x in out if x['is_favorite'])} 人")
    return {"characters": out}


def _ack(state, data):
    return {"success": True}


# ---------------------------------------------------------- 我的套装 / 好友访问
#
# ★ 2026-11-28 用户要求：「我的套装」「好友访问」的逻辑全部落地。
#
# roomUpdateFurnitureMySet（dump.cs:482620）请求：
#     int set_id; string name; List<...FurnituresDto> furnitures
#   响应只有 success（dump.cs:450570）。存进 userFurnitureSet.sets，
#   按 set_id + 空 floor_id 匹配（楼层套装 set_id 也是 1，必须靠 floor_id 区分）。
#
# roomvisitGetLikesInfo（dump.cs:4505xx）响应：
#     likes_count / today_likes_count / today_do_likes_count /
#     follows[] / followers[] / likes_users[] / do_likes_users[]
#   数据源：friends.json 的 follow 关系；点赞本身没有真实数据（0 / 空数组）。
#
# roomvisitGetRoom（dump.cs:10438）响应：
#     user_id / name / likes_count / able_to_do_likes / floors[]
#   数据源：对方存档的 userFloor + userRoomCharacters + userCharacter(dresses)
#          + userFurnitureSet（按 floor_id 拼）。

_STATE_DIR = os.environ.get(
    "AG2_STATE_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_states"))


def _load_other_state(uid):
    """只读地加载另一个玩家的存档。"""
    try:
        import user_index
        key = user_index.lookup(uid or "")
    except Exception:
        key = ""
    if not key:
        return {}
    p = os.path.join(_STATE_DIR, key + ".json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _list_user(uid, st=None):
    """构造 ListUserDto（dump.cs:10661）。

    st 可以由调用方预先读好传进来（一次请求里同一个人只读一遍存档）。
    """
    if st is None:
        st = _load_other_state(uid)
    if not st:
        return None
    ub = st.get("userBase") or {}
    # 称号（列表里的标签）：profiles 是权威（玩家改过称号后别人看到的必须是
    # 新值），取不到退回存档的 userBase.honor_id，再不行从 userHonor 里挑
    # 第一个真实存在的 —— 空串会让客户端对每行都画默认「キャプテン」。
    honor_id = ""
    try:
        import profiles as _profiles
        honor_id = (_profiles.get(uid) or {}).get("honor_id") or ""
    except Exception:
        honor_id = ""
    if not honor_id:
        honor_id = ub.get("honor_id") or ""
    if not honor_id:
        for h in ((st.get("userHonor") or {}).get("honors")) or []:
            if isinstance(h, dict) and h.get("honor_id"):
                honor_id = h["honor_id"]
                break
    return {
        "user_id": uid,
        "name": ub.get("name") or "",
        "friend_status": 1,
        "rank": int(ub.get("rank") or 1),
        "honor": {"honor_id": honor_id, "vtc_rank": 0},
        "last_login": 0,
        "is_new_friend": False,
        "is_top_tower_league": bool(ub.get("is_top_tower_league")),
        "is_top_tower_league_all": bool(ub.get("is_top_tower_league_all")),
        "room_likes_count": 0,
    }


def _empty_card():
    """ListUserCardDto 的空形状（dump.cs:10663）。"""
    return {
        "user_card_id": "",
        "card_id": "",
        "level": 1,
        "phase": 1,
        "skill_levels": {"skill1": 1, "skill2": 1, "skill3": 1},
        "memory_board": {},
    }


def _card_of(uid, st=None):
    """ListUserCardDto —— 对方当前队伍第一格当代表卡（列表里的头像）。

    原来一律回 _empty_card()，好友访问里所有人都是同一张默认图。
    现在按存档的真实队伍取：userDeck.deck[current].cards[0].main.user_card_id
    -> userCard.cards 里的 card_id / level / phase（和 friendSearch 同一套）。
    """
    card = _empty_card()
    if st is None:
        st = _load_other_state(uid)
    if not st:
        return card
    try:
        deck = st.get("userDeck") or {}
        decks = deck.get("deck") or []
        cur = deck.get("current") or "DECK1"
        row = next((x for x in decks
                    if isinstance(x, dict) and x.get("deck_name") == cur), None)
        if row is None and decks:
            row = decks[0]
        slots = (row or {}).get("cards") or []
        ucid = ""
        if slots and isinstance(slots[0], dict):
            ucid = (slots[0].get("main") or {}).get("user_card_id") or ""
        if not ucid:
            return card
        owned = {}
        for c in ((st.get("userCard") or {}).get("cards") or []):
            if isinstance(c, dict) and c.get("user_card_id"):
                owned[c["user_card_id"]] = c
        c = owned.get(ucid) or {}
        card["user_card_id"] = ucid
        card["card_id"] = c.get("card_id") or ""
        for k in ("level", "phase"):
            v = c.get(k)
            if isinstance(v, int) and v > 0:
                card[k] = v
    except Exception as exc:
        print(f"[ROOM] 代表卡组装失败 {uid}: {exc!r}", flush=True)
    return card


def room_update_furniture_my_set(state, data):
    """保存「我的套装」。"""
    p = _payload(data)
    try:
        set_id = int(p.get("set_id") or 0)
    except (TypeError, ValueError):
        set_id = 0
    if not set_id:
        return {"success": False}
    name = p.get("name") or ""
    furnitures = p.get("furnitures")
    if not isinstance(furnitures, list):
        furnitures = []
    print(f"[ROOM] save my set set_id={set_id} name={name!r} "
          f"n={len(furnitures)}", flush=True)
    n_norm = _norm_furnitures(furnitures)
    if n_norm:
        print(f"[ROOM] location 归一化 {n_norm} 处（枚举名 -> int）", flush=True)
    sets = _sets(state)
    target = None
    for s in sets:
        if (isinstance(s, dict) and s.get("set_id") == set_id
                and not s.get("floor_id")):
            target = s
            break
    if target is None:
        target = {"set_id": set_id, "floor_id": "", "name": name,
                  "furnitures": [], "bgm_id": "", "is_updatable": True,
                  "time": {"create": 0, "update": 0}}
        sets.append(target)
        print(f"[ROOM] 新套装 set_id={set_id} 已加入 userFurnitureSet", flush=True)
    target["furnitures"] = furnitures
    if isinstance(name, str) and name:
        target["name"] = name
    return {"success": True}


# ---------------------------------------------------------------- Like 记录
# 点赞单独存 room_likes.json，不碰玩家存档：
#     {"version": 1, "likes": {"<to_uid>": [{"from": "<uid>", "time": <ms>}]}}
# 「今日」按服务器本地日期算。同一对 from→to 同一天只记一条（防刷）。
DAILY_LIKE_LIMIT = 5

_LIKES_FILE = os.environ.get(
    "AG2_ROOM_LIKES",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "room_likes.json"))


def _likes_load():
    try:
        with open(_LIKES_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            d = {}
    except (OSError, ValueError):
        d = {}
    if not isinstance(d.get("likes"), dict):
        d["likes"] = {}
    return d


def _likes_save(d):
    tmp = _LIKES_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _LIKES_FILE)
    except OSError as exc:
        print(f"[ROOM] 写 like 记录失败: {exc!r}", flush=True)


def _day_of(ms):
    """毫秒时间戳 -> 本地日期字符串。"""
    try:
        return time.strftime("%Y-%m-%d", time.localtime((ms or 0) / 1000.0))
    except (OverflowError, OSError, ValueError):
        return ""


def _like_records(d, uid):
    recs = (d.get("likes") or {}).get(uid)
    return recs if isinstance(recs, list) else []


def _like_add(to_uid, from_uid):
    """记录一条赞；同一天同一对只记一次。返回是否真的新增。"""
    d = _likes_load()
    recs = _like_records(d, to_uid)
    today = _day_of(time.time() * 1000)
    for r in recs:
        if (isinstance(r, dict) and r.get("from") == from_uid
                and _day_of(r.get("time")) == today):
            return False
    recs.append({"from": from_uid, "time": int(time.time() * 1000)})
    d.setdefault("likes", {})[to_uid] = recs
    _likes_save(d)
    return True


def _like_totals(uid):
    """(总赞数, 今日收到的赞数)"""
    d = _likes_load()
    recs = _like_records(d, uid)
    today = _day_of(time.time() * 1000)
    n_today = sum(1 for r in recs
                  if isinstance(r, dict) and _day_of(r.get("time")) == today)
    return len(recs), n_today


def _today_do_likes(from_uid):
    """我今天送出去的赞数。"""
    d = _likes_load()
    today = _day_of(time.time() * 1000)
    n = 0
    for recs in (d.get("likes") or {}).values():
        for r in (recs or []):
            if (isinstance(r, dict) and r.get("from") == from_uid
                    and _day_of(r.get("time")) == today):
                n += 1
    return n


def _liked_today(to_uid, from_uid):
    d = _likes_load()
    today = _day_of(time.time() * 1000)
    for r in _like_records(d, to_uid):
        if (isinstance(r, dict) and r.get("from") == from_uid
                and _day_of(r.get("time")) == today):
            return True
    return False


def room_visit_likes_info(state, data):
    """「好友访问」- 自己的点赞信息。"""
    uid = (state.get("userBase") or {}).get("user_id") or ""
    try:
        import friends as _friends
        follow_ids = _friends.follows_of(uid)
        follower_ids = _friends.followers_of(uid)
    except Exception:
        follow_ids, follower_ids = [], []
    # 同一个人只读一遍存档（各 5MB）：先按 uid 缓存，两处复用。
    cache = {}

    def _st_of(x):
        if x not in cache:
            cache[x] = _load_other_state(x)
        return cache[x]

    def _uf(x):
        st = _st_of(x)
        return _list_user(x, st), _card_of(x, st)

    follows = []
    for x in follow_ids:
        u, c = _uf(x)
        if u:
            follows.append({"user": u, "card": c})
    followers = []
    for x in follower_ids:
        u, c = _uf(x)
        if u:
            followers.append({"user": u, "card": c})

    # ★ 2026-11-29：计数不再写死 0。likes_users = 赞过我的人，
    #   do_likes_users = 我赞过的人；时间戳用毫秒（与存档其它 time 一致）。
    d = _likes_load()
    likes_users = []
    for r in _like_records(d, uid):
        frm = (r.get("from") or "") if isinstance(r, dict) else ""
        if not frm:
            continue
        u, c = _uf(frm)
        if u:
            likes_users.append({"user": u, "card": c, "has_notice": False,
                                "likes_time": int(r.get("time") or 0)})
    do_likes_users = []
    for to_uid, recs in (d.get("likes") or {}).items():
        for r in (recs or []):
            if not isinstance(r, dict) or r.get("from") != uid:
                continue
            u, c = _uf(to_uid)
            if u:
                do_likes_users.append({"user": u, "card": c,
                                       "likes_time": int(r.get("time") or 0)})

    likes_total, likes_today = _like_totals(uid)
    do_today = _today_do_likes(uid)
    print(f"[ROOM] visit likes info: follows={len(follows)} "
          f"followers={len(followers)} likes={likes_total} "
          f"today={likes_today} do_today={do_today}", flush=True)
    return {
        "likes_count": likes_total,
        "today_likes_count": likes_today,
        "today_do_likes_count": do_today,
        "follows": follows,
        "followers": followers,
        "likes_users": likes_users,
        "do_likes_users": do_likes_users,
    }


def _pick_random_uid(state):
    """随机访问时挑一个服务器上有存档的其他玩家；没有别人就回退到自己。

    ★ user_index 可能比 user_states 旧（索引 74 人、存档只有 32 份），
      直接随机会选中「索引里有、存档已删」的玩家，房间数据为空，
      客户端拿到空 floors 后 SetBGM / SetPickupCharacterMotions 空引用崩死。
      所以先过滤掉存档文件不存在的条目。
    """
    import random
    import user_index
    me = ""
    if isinstance(state, dict):
        me = (state.get("userBase") or {}).get("user_id") or ""
    cands = []
    for (u, k) in user_index.all_pairs():
        if not u or u == me or not k:
            continue
        if os.path.exists(os.path.join(_STATE_DIR, k + ".json")):
            cands.append(u)
    if not cands:
        return me
    return random.choice(cands)


def room_visit_get_room(state, data):
    """「好友访问」- 读取对方房间。"""
    p = _payload(data)
    target = p.get("user_id") or ""
    if not target:
        # 好友列表为空时客户端「随机访问」传空字符串：从服务器随机选一个玩家
        target = _pick_random_uid(state)
        print(f"[ROOM] visit get room: 空 user_id -> 随机 {target!r}", flush=True)
    other = _load_other_state(target)
    if not other:
        print(f"[ROOM] visit get room: 找不到 {target!r}", flush=True)
        # 客户端带了一个失效的 user_id（好友列表/索引比存档旧）：
        # 换成随机有效玩家，绝不给客户端空的 floors（会引发空引用卡死）。
        fallback = _pick_random_uid(state)
        if fallback and fallback != target:
            target = fallback
            other = _load_other_state(target)
            print(f"[ROOM] visit get room: 回退到随机 {target!r}", flush=True)
    if not other:
        print(f"[ROOM] visit get room: 依然找不到 {target!r}", flush=True)
        return {"user_id": target, "name": "", "likes_count": 0,
                "able_to_do_likes": False, "floors": []}

    ub = other.get("userBase") or {}
    floors_src = ((other.get("userFloor") or {}).get("floors")) or []
    chars_src = ((other.get("userRoomCharacters") or {}).get("characters")) or []

    char_by_floor = {}
    for c in chars_src:
        if isinstance(c, dict) and c.get("character_id"):
            f = c.get("floor_id") or ""
            char_by_floor.setdefault(f, []).append(c["character_id"])

    uchars = ((other.get("userCharacter") or {}).get("characters")) or []
    dress_by_id = {}
    for c in uchars:
        if isinstance(c, dict) and c.get("character_id"):
            dress_by_id[c["character_id"]] = [
                d.get("dress_id") for d in (c.get("dresses") or [])
                if isinstance(d, dict) and d.get("dress_id")
            ]

    sets = ((other.get("userFurnitureSet") or {}).get("sets")) or []
    furn_by_floor, bgm_by_floor = {}, {}
    for s in sets:
        if not isinstance(s, dict):
            continue
        f = s.get("floor_id") or ""
        if f:
            furn_by_floor[f] = s.get("furnitures") or []
            bgm_by_floor[f] = s.get("bgm_id") or ""

    floors = []
    for fl in floors_src:
        if not isinstance(fl, dict):
            continue
        fid = fl.get("floor_id") or ""
        chars = [{"character_id": cid, "dress_ids": dress_by_id.get(cid, [])}
                 for cid in char_by_floor.get(fid, [])]
        furns = []
        for fu in furn_by_floor.get(fid, []):
            if not isinstance(fu, dict):
                continue
            loc = fu.get("location")
            furns.append({
                "furniture_id": fu.get("furniture_id") or "",
                "location": loc if isinstance(loc, int) else 0,
                "coordinates": fu.get("coordinates") or {"x": 0, "y": 0},
                "rotation": fu.get("rotation") or 0,
            })
        floors.append({"floor_id": fid, "characters": chars,
                       "furnitures": furns,
                       "bgm_id": bgm_by_floor.get(fid, "")})

    # ★ 2026-11-29：返回目标的真实获赞数；能不能赞取决于今日额度
    #   和「今天是否已经赞过他」。
    me = (state.get("userBase") or {}).get("user_id") or ""
    likes_total, _likes_today = _like_totals(target)
    can_like = (bool(me) and target != me
                and _today_do_likes(me) < DAILY_LIKE_LIMIT
                and not _liked_today(target, me))
    print(f"[ROOM] visit get room: {target!r} name={ub.get('name')!r} "
          f"floors={len(floors)} likes={likes_total} can_like={can_like}",
          flush=True)
    return {
        "user_id": target,
        "name": ub.get("name") or "",
        "likes_count": likes_total,
        "able_to_do_likes": can_like,
        "floors": floors,
    }


# ---------------------------------------------------- 请求列表（お願いリスト）
# 房间菜单「请求列表」= cr.furniture_top.button.wish = お願いリスト。
# 列表项来自 wishReceivedList，客户端构建每一格时要求：
#   character_id 在客户端角色数据里、wish_id 在 master 的 wish 表里，
#   任何一项查不到都会**整项跳过**（不发请求、不报错，只是列表里没有）。
# status 语义（dump.cs WishStatus）：
#   0 NOT_RECEIVED / 1 RECEIVED / 2 CLEAR / 3 FINISHED
#   客户端 isClear = (status == 2)；status != 2 时按钮文字是「挑战」，
#   == 2 时是「报告」。
_WISH_ROWS = None


def _wish_master_rows():
    """master 的 wish 表（只取 wish_id 非空的行），进程内缓存。"""
    global _WISH_ROWS
    if _WISH_ROWS is not None:
        return _WISH_ROWS
    rows = []
    try:
        import main
        cfg = main._master_config()
        node = cfg.get("wish") or {}
        data = node.get("data") if isinstance(node, dict) else None
        if isinstance(data, list):
            rows = [r for r in data
                    if isinstance(r, dict) and r.get("wish_id")]
    except Exception as exc:
        print(f"[ROOM] 读 master wish 失败: {exc!r}", flush=True)
    _WISH_ROWS = rows
    return rows


def _state_wishes(state):
    """存档里的愿望状态：{character_id: {"wish_id": str, "status": int}}。"""
    node = state.get("_wishes")
    if not isinstance(node, dict):
        node = {}
        state["_wishes"] = node
    return node


def _wish_payload_list(p, key):
    """兼容 {"key": [...]} 和 {"data": {"key": [...]}} 两种请求体。"""
    v = p.get(key)
    if v is None and isinstance(p.get("data"), dict):
        v = p["data"].get(key)
    return v if isinstance(v, list) else []


# 领奖后同一角色愿望的冷却时间（12 小时）
_WISH_COOLDOWN_MS = 12 * 3600 * 1000

# 没有可用 3D 模型的角色，不进「请求列表」。
# 据 octo_db.json 的 assetBundleList：dal（永恒·达利亚）只有 8 个资源包、
# lil（Marvelous·莉莉）只有 7 个（body/face/hair 各一套），其他角色 91~152 个。
# 这两个在请求列表里显示为空模型，2026-12-02 用户要求删掉。
_NO_MODEL_CHARS = {"dal", "lil"}


def _favorite_ids(state):
    """玩家「最喜爱」角色（favoriteList.list）的 character_id 列表。"""
    node = state.get("favoriteList")
    ids = []
    if isinstance(node, dict):
        rows = node.get("list")
        if isinstance(rows, list):
            for r in rows:
                if isinstance(r, dict):
                    cid = r.get("character_id") or ""
                    if cid:
                        ids.append(cid)
    return ids


def wish_received_list(state, data):
    """「请求列表」：返回全部角色的愿望，最喜爱角色排最前。

    ★ 2026-12-02 用户要求：
      - 列表塞满全部角色，favoriteList（最喜爱）的角色排在最前面；
      - 领奖后该角色进入 12 小时冷却：期间不出现在列表里（消失）；
      - 冷却结束自动恢复（status 重置为 1，按钮回到「挑战」）。

    status: 1 RECEIVED（显示「挑战」）/ 2 CLEAR（显示「报告」）/ 3 FINISHED。
    """
    chars = (state.get("userCharacter") or {}).get("characters") or []
    favs = _favorite_ids(state)
    rows = _wish_master_rows()
    store = _state_wishes(state)
    # 全部角色顺序：收藏在前，其余按存档顺序，去重。
    # dal / lil 没有可用 3D 模型，跳过（见 _NO_MODEL_CHARS）。
    order = []
    seen = set()
    for cid in favs:
        if cid in _NO_MODEL_CHARS:
            continue
        if cid and cid not in seen:
            seen.add(cid)
            order.append(cid)
    for c in chars:
        if not isinstance(c, dict):
            continue
        cid = c.get("character_id") or ""
        if cid in _NO_MODEL_CHARS:
            continue
        if cid and cid not in seen:
            seen.add(cid)
            order.append(cid)
    # 分配：所有角色都有一条愿望（已分配过的保留原 wish）。
    i = 0
    for cid in order:
        if cid in store or not rows:
            continue
        w = rows[i % len(rows)]
        i += 1
        store[cid] = {"wish_id": w.get("wish_id") or "", "status": 1}
    now = int(time.time() * 1000)
    out = []
    hidden = 0
    for cid in order:
        w = store.get(cid)
        if not isinstance(w, dict) or not w.get("wish_id"):
            continue
        fa = w.get("finished_at")
        if isinstance(fa, (int, float)):
            if now - fa < _WISH_COOLDOWN_MS:
                # 领奖后的 12 小时冷却：该角色不出现在列表里。
                hidden += 1
                continue
            # 冷却结束：恢复成可挑战。
            w["status"] = 1
            w.pop("finished_at", None)
        elif int(w.get("status") or 1) == 3:
            # 旧数据（没有 finished_at 的历史 FINISHED）：直接恢复。
            w["status"] = 1
        out.append({
            "character_id": cid,
            "wish_id": w["wish_id"],
            "card_story_id": "",
            "progress": 0,
            "status": int(w.get("status") or 1),
        })
    print(f"[ROOM] wishReceivedList: {len(out)} 条（全部 {len(order)} 角色，"
          f"冷却隐藏 {hidden} 个，收藏 {len(favs)} 个）", flush=True)
    return {"list": out}


def wish_proceed(state, data):
    """推进愿望：完成条件后把对应角色标成 CLEAR(2)（列表里按钮变「报告」）。"""
    p = _payload(data)
    store = _state_wishes(state)
    n = 0
    for r in _wish_payload_list(p, "requirements"):
        if not isinstance(r, dict):
            continue
        for cid in (r.get("character_ids") or []):
            w = store.get(cid)
            if isinstance(w, dict) and w.get("wish_id"):
                w["status"] = 2
                n += 1
    print(f"[ROOM] wishProceed: {n} 个角色 -> CLEAR", flush=True)
    return {"success": True}


def _character_partner_pt(state, cid):
    for c in ((state.get("userCharacter") or {}).get("characters") or []):
        if isinstance(c, dict) and c.get("character_id") == cid:
            return int(c.get("partner_pt") or 0)
    return 0


def wish_finish(state, data):
    """完成愿望（领奖）：status -> 3，返回每个角色完成后的 partner_pt。"""
    p = _payload(data)
    store = _state_wishes(state)
    rows = {r.get("wish_id"): r for r in _wish_master_rows()}
    out = []
    for cid in _wish_payload_list(p, "character_ids"):
        w = store.get(cid)
        if not isinstance(w, dict) or not w.get("wish_id"):
            continue
        row = rows.get(w["wish_id"]) or {}
        boost = int(row.get("partner_pt") or 0)
        w["status"] = 3
        w["finished_at"] = int(time.time() * 1000)   # 领奖时刻，12 小时冷却起点
        out.append({
            "character_id": cid,
            "cur_partner_pt": _character_partner_pt(state, cid) + boost,
        })
    print(f"[ROOM] wishFinish: {len(out)} 个角色", flush=True)
    return {"characters": out}


def wish_receive(state, data):
    """领取单个角色的愿望（status -> 3）。"""
    p = _payload(data)
    cid = p.get("character_id") or ""
    if not cid and isinstance(p.get("data"), dict):
        cid = p["data"].get("character_id") or ""
    store = _state_wishes(state)
    w = store.get(cid)
    if isinstance(w, dict):
        w["status"] = 3
        w["finished_at"] = int(time.time() * 1000)   # 领奖时刻，12 小时冷却起点
    print(f"[ROOM] wishReceive: {cid!r}", flush=True)
    return {"success": True}


def room_visit_like(state, data):
    """「好友访问」- 给对方的房间点赞。

    RoomvisitLikeResponseDto 只有 cur_coin（当前家具币余额）。客户端在同一个
    批量请求里还会带 roomvisitGetLikesInfo 拿最新计数，所以这里只负责记账。
    """
    p = _payload(data)
    target = p.get("user_id") or ""
    me = (state.get("userBase") or {}).get("user_id") or ""
    coin = (state.get("userBase") or {}).get("furniture_coin") or 0
    if not target or not me or target == me:
        print(f"[ROOM] like: 跳过 target={target!r} me={me!r}", flush=True)
        return {"cur_coin": coin}
    if _today_do_likes(me) >= DAILY_LIKE_LIMIT:
        print(f"[ROOM] like: {me} 今日已达 {DAILY_LIKE_LIMIT} 次上限", flush=True)
        return {"cur_coin": coin}
    added = _like_add(target, me)
    if added:
        # 每次新点赞 +10 家具币（同一天同一对只算一次，防刷）
        ub = state.get("userBase") or {}
        coin = (ub.get("furniture_coin") or 0) + 10
        ub["furniture_coin"] = coin
        state["userBase"] = ub
        print(f"[ROOM] like: {me} -> {target} added=True coin={coin}", flush=True)
    else:
        print(f"[ROOM] like: {me} -> {target} added=False 今天已经赞过", flush=True)
    return {"cur_coin": coin}


def install(handlers):
    handlers["roomUpdateFurnitureFloorSet"] = room_update_furniture_floor_set
    handlers["roomOpenFloor"] = room_open_floor
    handlers["roomBuyFurniture"] = room_buy_furniture
    handlers["roomSellFurniture"] = room_sell_furniture
    handlers["roomGetCharacters"] = _room_characters
    handlers["userFurnitureShopItem"] = user_furniture_shop_item
    handlers["roomReadNewFurnitureShopItems"] = room_read_new_furniture_shop_items
    handlers["roomSetFavorite"] = room_set_favorite
    # ★ 2026-11-28 用户要求：我的套装 / 好友访问 全部落地
    handlers["roomUpdateFurnitureMySet"] = room_update_furniture_my_set
    handlers["roomvisitGetLikesInfo"] = room_visit_likes_info
    handlers["roomvisitGetRoom"] = room_visit_get_room
    handlers["roomvisitLike"] = room_visit_like
    handlers["wishReceivedList"] = wish_received_list
    handlers["wishProceed"] = wish_proceed
    handlers["wishFinish"] = wish_finish
    handlers["wishReceive"] = wish_receive
    # shapes not yet verified -- ack only, never a bare {}
    for name in ("roomUpdateFurnitureLevel",
                 "roomTalkToCharacter",
                 "roomReceiveFurnitureEffect",
                 "roomUpdateDresses"):
        handlers.setdefault(name, _ack)
    return handlers
