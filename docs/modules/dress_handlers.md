# `dress_handlers.py`

**作用**：换装 / 服装标记

> 着せ替え / dress handlers for the AG2 private server.

| 项 | 值 |
|---|---|
| 规模 | 321 行 / 12.8 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 模块说明（源码 docstring）

```
着せ替え / dress handlers for the AG2 private server.

Loaded from main.py with three lines (nothing else in main.py changes):

    import dress_handlers
    dress_handlers.install(STATE_HANDLERS, RESPONSE_HANDLERS, _master_config)
    for _n, _h in dress_handlers.RESPONSE_HANDLERS.items():
        RESPONSE_HANDLERS[_n] = _h

...or simply `dress_handlers.install(globals())` right after _master_config is
defined (see install() below for the one accepted calling convention).

Every request/response shape here was read out of dump.cs, not guessed:

  characterSetDress          {character_id, dresses:[{dress_type,dress_id}]}      -> {success}
  characterSetPhotoDress     {list:[{character_id, dresses:[{dress_id}]}]}        -> {success}
  characterSetVrDress        {list:[{character_id, dresses:[{dress_id}]}]}        -> {success}
  characterSetBattleDress    {list:[{character_id, dresses:[{dress_id}]}]}        -> {success}
  characterSetArDress        {list:[{character_id, dresses:[{dress_id}]}]}        -> {success}
  dressChangeFavoriteStatus  {dresses:[{dress_id, is_favorite}]}                  -> {success}
  dressMarkAsAlreadyFit      {dresses:[{dress_id, fitting_id}]}                   -> {dresses:[{dress_id,fitting_id,count}]}
  dressMark                  {character_id}                                       -> {success}
  dressProvideAppealRewards  {dress_appeal_id, dress_ids}                         -> {rewards:RewardDto}

The four "mode" calls (photo/vr/battle/ar) carry only a `dress_id` per item, but
the matching userCharacter arrays (photo_dresses / vr_dresses / battle_dresses /
ar_dresses) carry `{dress_type, dress_id}`. So the dress_type has to be resolved
from the dress master -- dress master `type` is a *string* of the DressType
ordinal ("0".."8"), see dump.cs DressType @ TypeDefIndex 20092.

Leaving any of these unhandled answers `{}`, which the client deserialises as
success=false, and for dressMarkAsAlreadyFit / dressProvideAppealRewards leaves
null arrays/ob
```

## 要点与坑

- 8 个换装 handler：战斗服 / 私服 / 拍照服 / VR 服 / 收藏 / 标记。
