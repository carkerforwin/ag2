# `menu_handlers.py`

**作用**：主界面 MENU 全部按钮（含教程 / 支援者 / 相册）

> Server support for every button on the home screen's "≡ MENU".

| 项 | 值 |
|---|---|
| 规模 | 3256 行 / 153.5 KB |
| 依赖模块 | `battle_quest`, `friends`, `main`, `story_scripts` |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（84 个）

`affinityUpdate`, `bannerGet`, `bannerList`, `boxgachaDraw`, `boxgachaGet`, `boxgachaGetAppearanceList`, `boxgachaList`, `boxgachaProceed`, `cardGet`, `characterMark`, `checkMigration`, `commonSettings`, `eventGet`, `eventGetEventAbility`, `exchangeExecute`, `exchangeGetItemList`, `festivalGet`, `friendCount`, `friendFavorite`, `friendFollow`, `friendList`, `friendRemove`, `friendSearch`, `friendUnfavorite`, `gachaReadTutorial`, `giftOpen`, `giftSell`, `giftSortList`, `invitationGet`, `invitationGetRegistrationStatus`, `invitationRegister`, `itemUse`, `mediaMark`, `missionGetReceivableCount`, `missionMarkEvent`, `missionProceed`, `missionProvideRewards`, `mypageBannerList`, `mypageGetMypageIcon`, `mypageMarkMypageIcon`
 … 共 84 个

## 模块说明（源码 docstring）

```
Server support for every button on the home screen's "≡ MENU".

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
         17 MISSION            MissionDisplay
```

## 要点与坑

- 注册 71 个 handler，`install()` 是唯一入口。
- **教程支援者**：`supporter_list` 在 `is_tutorial_bot` 时清空列表，只返回 MELO（挂初始 6 张 1★ 卡）。
- **相册 / 最佳照片**：`userPhoto` 过滤坏记录（`exists_to_storage`）。
- **教程发卡**：`_grant_initial_cards()` 发 6 张初始卡。
- `_HERE = os.path.dirname(os.path.abspath(__file__))` —— 本模块的路径锚点。
