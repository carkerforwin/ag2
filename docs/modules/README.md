# 模块索引

服务端共 31 个 Python 模块。按职责分组：

## 核心运行时

| 模块 | 说明 | 行数 |
|---|---|---:|
| [`main.py`](main.md) | 服务端主程序（入口 / 中间件 / 存档 / 照片 / Octo CDN） | 14555 |
| [`accounts.py`](accounts.md) | 账号与存档体系（8 位码、设备凭证、1:1 转移） | 783 |
| [`devices.py`](devices.md) | 设备凭证（铸造 / 验签 / 吊销） | 186 |
| [`user_index.py`](user_index.md) | user_id ↔ 存档 key 索引 | 196 |
| [`profiles.py`](profiles.md) | 玩家资料区（联机看别人） | 207 |
| [`friends.py`](friends.md) | 关注 / 好友关系表 | 249 |
| [`ip_control.py`](ip_control.md) | IP 访问控制（黑白名单 / 租约 / 网关） | 1288 |
| [`admin_guard.py`](admin_guard.md) | /__admin 后台访问控制 | 122 |

## 战斗与关卡

| 模块 | 说明 | 行数 |
|---|---|---:|
| [`battle_quest.py`](battle_quest.md) | 关卡与战斗数据装配（questStart / questEnd） | 2018 |
| [`battle_model.py`](battle_model.md) | 战斗数值模型（从 master settings 恢复） | 325 |
| [`battle_voice.py`](battle_voice.md) | 战斗语音 DTO 构造 | 324 |
| [`pvp_handlers.py`](pvp_handlers.md) | 实时 PVP（对手池 / 对战 / 排行） | 2679 |
| [`exploration_handlers.py`](exploration_handlers.md) | 晓之圣域（探索 / survival） | 1282 |
| [`tower_handlers.py`](tower_handlers.md) | 虚拟塔（tower） | 312 |

## 界面与功能

| 模块 | 说明 | 行数 |
|---|---|---:|
| [`menu_handlers.py`](menu_handlers.md) | 主界面 MENU 全部按钮（含教程 / 支援者 / 相册） | 3256 |
| [`room_handlers.py`](room_handlers.md) | 我的房间（家具 / 楼层 / 来访 / 愿望） | 1365 |
| [`shop_handlers.py`](shop_handlers.md) | 商店与内购（道具 / 体力 / BP / 扭蛋券） | 492 |
| [`gacha_handlers.py`](gacha_handlers.md) | 扭蛋抽卡 | 354 |
| [`dress_handlers.py`](dress_handlers.md) | 换装 / 服装标记 | 321 |
| [`training_handlers.py`](training_handlers.md) | 训练（トレーニング） | 303 |
| [`fitness_handlers.py`](fitness_handlers.md) | 健身（フィットネス） | 112 |
| [`refle_handlers.py`](refle_handlers.md) | 按摩（リフレ） | 308 |
| [`ec_handlers.py`](ec_handlers.md) | 试炼（EC / 天月试炼） | 284 |
| [`serial_handlers.py`](serial_handlers.md) | 序列码 | 92 |
| [`story_handlers.py`](story_handlers.md) | 剧情播放 | 275 |
| [`vr_handlers.py`](vr_handlers.md) | VR（水铁炮 / 沙滩排球 / 卡拉OK） | 1373 |
| [`gap_handlers.py`](gap_handlers.md) | 兜底补漏接口（arena / ability / colosseum 等） | 1741 |

## 数据与协议

| 模块 | 说明 | 行数 |
|---|---|---:|
| [`octo_proto.py`](octo_proto.md) | Octo 资源协议 protobuf 编码 | 359 |
| [`story_scripts.py`](story_scripts.md) | VR / 剧情脚本数据 | 212 |

## 工具

| 模块 | 说明 | 行数 |
|---|---|---:|
| [`geoip_lookup.py`](geoip_lookup.md) | IP 归属地查询 | 188 |
| [`mem_tune.py`](mem_tune.md) | 进程内存调优（Windows 专用） | 160 |
