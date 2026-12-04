# `octo_proto.py`

**作用**：Octo 资源协议 protobuf 编码

> Hand-rolled protobuf encoding for the Octo asset-delivery protocol.

| 项 | 值 |
|---|---|
| 规模 | 359 行 / 11.5 KB |
| 依赖模块 | 无 |
| 被依赖 | `main` |

## 公开函数（13 个）

`f_int`, `f_str`, `f_msg`, `f_rep_int`, `f_rep_msg`, `f_rep_str`, `encode_url`, `encode_url_list`, `encode_data`, `encode_database`, `rewrite_url_format`, `rewrite_revision`, `iter_bundles`

## 模块说明（源码 docstring）

```
Hand-rolled protobuf encoding for the Octo asset-delivery protocol.

Schemas recovered from dump.cs (Octo.Proto namespace). protobuf-net assigns
field numbers in declaration order, which matches the private-field order:

    Url      1 revision(int32)  2 url(string)  3 state(enum)
    UrlList  1 url(repeated Url)
    Database 1 revision  2 assetBundleList(repeated Data)  3 tagname(repeated string)
             4 resourceList(repeated Data)  5 urlFormat(string)
    Data     1 id  2 filepath  3 name  4 size  5 crc  6 md5  7 priority
             8 tagid(repeated int32)  9 dependencie(repeated int32)
             10 objectName  11 generation  12 uploadVersionId  13 state

    State    NONE=0 ADD=1 UPDATE=2 LATEST=3 DELETE=4
```

## 要点与坑

- 手写 protobuf 编码（不依赖 .proto 文件）。
- `encode_url_list` / `encode_database` / `rewrite_revision` 是 Octo CDN 的响应构造。
