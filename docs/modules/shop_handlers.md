# `shop_handlers.py`

**作用**：商店与内购（道具 / 体力 / BP / 扭蛋券）

> Fill the shop screens the client already asks for.

| 项 | 值 |
|---|---|
| 规模 | 492 行 / 18.9 KB |
| 依赖模块 | 无 |
| 被依赖 | `gacha_handlers`, `main` |

## 公开函数（19 个）

`selling_item_list`, `notification`, `banner_list`, `valid_guerrilla_pack`, `charge_android_register`, `charge_check`, `charge_purchase`, `buy_selling_item`, `buy_stamina`, `buy_bp`, `buy_expand_card`, `buy_colosseum_count`, `buy_revive`, `buy_dress_pack`, `lottery_guerrilla_pack`, `set_checked_notification`, `charge_register_ok`, `install`, `bind_config`

## 注册的 API（20 个）

`chargeAndappRegister`, `chargeAndroidRegister`, `chargeCheck`, `chargePurchase`, `chargeRegisterMissionPack`, `chargeRegisterPremiumGift`, `chargeRegisterSellingPack`, `shopBannerList`, `shopBp`, `shopBuyDressPack`, `shopBuySellingItem`, `shopColosseumCount`, `shopExpandCard`, `shopGetNotification`, `shopGetSellingItemList`, `shopGetValidGuerrillaPack`, `shopLotteryGuerrillaPack`, `shopRevive`, `shopSetCheckedNotification`, `shopStamina`

## 模块说明（源码 docstring）

```
Fill the shop screens the client already asks for.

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
```

## 要点与坑

- 20 个商店接口：道具、体力、BP、扩卡、复活、扭蛋券。
- 家具币不足时拒绝购买；已买过的记录购买次数。
