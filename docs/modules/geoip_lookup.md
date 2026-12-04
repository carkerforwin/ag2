# `geoip_lookup.py`

**作用**：IP 归属地查询

> 把 IP 翻成省市 —— 给设备连接监视器用。

| 项 | 值 |
|---|---|
| 规模 | 188 行 / 8.5 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（2 个）

`lookup`, `available`

## 模块说明（源码 docstring）

```
把 IP 翻成省市 —— 给设备连接监视器用。

数据源是 DB-IP Lite City（mmdb），获取方式见 tools/fetch_geoip.py。它和 MaxMind
同构，所以 maxminddb 直接能读。

为什么省市要自己翻中文
----------------------
DB-IP 只在 **country** 这一层带 zh-CN，实测三个层级的 names 键：

    country.names      ['de','en','es','fa','fr','ja','ko','pt-BR','ru','zh-CN']
    subdivisions[0]    ['en']
    city.names         ['en']

所以「中国」查出来是中文，而「Jiangsu / Nanjing」是英文。下面的 _REGION / _CITY
两张表把它们补上。**查不到就原样显示英文** —— 猜一个错的省比显示英文更糟，
用户拿着错地址去排查会走偏。

库进不来时 lookup() 返回 None，调用方按「未知」处理，不影响页面其它列。
```

## 要点与坑

- 读 `geoip/dbip-city-lite.mmdb`（maxminddb 可选，缺了则该列空白）。
- 环境变量 `AG2_GEOIP_DB` 可覆盖路径。
