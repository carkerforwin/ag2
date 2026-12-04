# `refle_handlers.py`

**作用**：按摩（リフレ）

> 按摩（リフレ）的两个动作接口。

| 项 | 值 |
|---|---|
| 规模 | 308 行 / 14.6 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（1 个）

`install`

## 注册的 API（4 个）

`refleEnd`, `refleGet`, `refleGetContentList`, `refleStart`

## 模块说明（源码 docstring）

```
按摩（リフレ）的两个动作接口。

七张 refle_* 主数据表已经从离线包装进 master_config（见
tools/build_refle_master.py），但客户端进按摩后还要这两个响应：

    refleGetContentList  ❌ 原本裸 {}  -> 这是"关卡列表"，空着就是"没有关卡"
    refleStart           ❌ 原本裸 {}  -> 开始一次按摩

DTO 来自 dump.cs：

    RefleGetContentListResponseDto { RefleGetContentListCharacterListResponseData[] character_list; }
        { string character_id; int bond_level; {int current,min,max;} bond_point;
          { int level; bool is_lock; bool is_new; string refle_content_id; }[] content_list; }
    RefleStartResponseDto { string refle_id; }

内容按角色分组、直接来自 refle_content 表（134 行 / 22 个角色），所以列表里的
每一项都是真实的 `refle_content_id`（例如 air_asmr_02），不是编的。
`is_lock` 一律给 false —— 锁住的话玩家还是点不进去，等于没修。

    import refle_handlers
    refle_handlers.install(RESPONSE_HANDLERS, _master_config)
```

## 要点与坑

- 按摩：refleGet / refleGetContentList / refleEnd。
