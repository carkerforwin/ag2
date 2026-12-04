# `room_handlers.py`

**作用**：我的房间（家具 / 楼层 / 来访 / 愿望）

> Answer the room write calls so 保存 in the my-room actually sticks.

| 项 | 值 |
|---|---|
| 规模 | 1365 行 / 50.6 KB |
| 依赖模块 | `friends`, `main`, `profiles`, `user_index` |
| 被依赖 | `main` |

## 公开函数（16 个）

`room_update_furniture_floor_set`, `room_open_floor`, `room_buy_furniture`, `user_furniture_shop_item`, `room_read_new_furniture_shop_items`, `room_sell_furniture`, `room_set_favorite`, `room_update_furniture_my_set`, `room_visit_likes_info`, `room_visit_get_room`, `wish_received_list`, `wish_proceed`, `wish_finish`, `wish_receive`, `room_visit_like`, `install`

## 注册的 API（16 个）

`roomBuyFurniture`, `roomGetCharacters`, `roomOpenFloor`, `roomReadNewFurnitureShopItems`, `roomSellFurniture`, `roomSetFavorite`, `roomUpdateFurnitureFloorSet`, `roomUpdateFurnitureMySet`, `roomvisitGetLikesInfo`, `roomvisitGetRoom`, `roomvisitLike`, `userFurnitureShopItem`, `wishFinish`, `wishProceed`, `wishReceive`, `wishReceivedList`

## 模块说明（源码 docstring）

```
Answer the room write calls so 保存 in the my-room actually sticks.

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
    响应侧  UserFurnitureSetSetsFurnituresRespo
```

## 要点与坑

- 16 个房间读写接口，`保存` 真正落盘到存档。
- 房间 1 / 房间 2（R1 / R2）可切换，二层默认开放。
