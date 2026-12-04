"""Hand-rolled protobuf encoding for the Octo asset-delivery protocol.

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
"""
from __future__ import annotations

WIRE_VARINT = 0
WIRE_I64 = 1
WIRE_LEN = 2
WIRE_I32 = 5

# Data.State -- bundle/resource level, five values (dump.cs:227054).
NONE, ADD, UPDATE, LATEST, DELETE = 0, 1, 2, 3, 4

# Url.State -- a DIFFERENT enum at the list level, and it has only TWO values
# (dump.cs:227179):
#
#     Url.State  LATEST = 1   OLD = 2
#
# Do not feed the Data.State numbers into a Url. The server shipped state=3 for
# a while, which is not one of the two values the client can branch on, so the
# entry matched neither LATEST nor OLD.
URL_LATEST, URL_OLD = 1, 2


def _varint(n: int) -> bytes:
    if n < 0:
        n += 1 << 64
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def f_int(field: int, value: int) -> bytes:
    if value == 0:
        return b""
    return _tag(field, WIRE_VARINT) + _varint(value)


def f_str(field: int, value: str) -> bytes:
    if not value:
        return b""
    raw = value.encode("utf-8")
    return _tag(field, WIRE_LEN) + _varint(len(raw)) + raw


def f_msg(field: int, payload: bytes) -> bytes:
    return _tag(field, WIRE_LEN) + _varint(len(payload)) + payload


def f_rep_int(field: int, values) -> bytes:
    return b"".join(f_int(field, v) for v in values)


def f_rep_msg(field: int, payloads) -> bytes:
    return b"".join(f_msg(field, p) for p in payloads)


def f_rep_str(field: int, values) -> bytes:
    return b"".join(f_str(field, v) for v in values)


# ---------------------------------------------------------------- messages

def encode_url(revision: int = 0, url: str = "", state: int = LATEST) -> bytes:
    return f_int(1, revision) + f_str(2, url) + f_int(3, state)


def encode_url_list(urls=()) -> bytes:
    return f_rep_msg(1, urls)


def encode_data(
    id: int = 0,
    filepath: str = "",
    name: str = "",
    size: int = 0,
    crc: int = 0,
    md5: str = "",
    priority: int = 0,
    tagid=(),
    dependencie=(),
    object_name: str = "",
    generation: int = 0,
    upload_version_id: int = 0,
    state: int = LATEST,
) -> bytes:
    """Encode one Database.assetBundleList entry.

    ★ 字段编号以**磁盘上真实的 octocacheevai_raw 为准**，不是按 protobuf-net
    声明顺序推出来的。2026-10-27 逐字节解析第一条记录得到：

        field 1  wire0  id
        field 3  wire2  name
        field 4  wire0  size
        field 5  wire0  crc
        field 6  wire0  0            （保留位，恒 0）
        field 8  wire0  tagid        （重复）
        field 9  wire0  dependencie  （重复）
        field 10 wire2  md5          （32 位十六进制字符串）
        field 11 wire2  objectName   （6 位短码）
        field 12 wire0  generation   （微秒时间戳）
        field 13 wire0  uploadVersionId
        field 14 wire0  state

    旧版本把 md5 写在 6、objectName 写在 10、generation 写在 11 —— 全部错位，
    客户端读到 field 6（期望 int）拿到 md5 字符串会解析失败。
    filepath(2) / priority(7) 在真实数据里从不出现，保留参数但不再输出。
    """
    _ = filepath, priority          # 真实数据库里没有这两个字段
    return (
        f_int(1, id)
        + f_str(3, name)
        + f_int(4, size)
        + f_int(5, crc)
        + b"\x30\x00"               # field 6 = 0，原始记录里显式写出（不省略）
        + f_rep_int(8, tagid)
        + f_rep_int(9, dependencie)
        + f_str(10, md5)
        + f_str(11, object_name)
        + f_int(12, generation)
        + f_int(13, upload_version_id)
        + f_int(14, state)
    )


def encode_database(
    revision: int = 0,
    asset_bundles=(),
    tagnames=(),
    resources=(),
    url_format: str = "",
) -> bytes:
    return (
        f_int(1, revision)
        + f_rep_msg(2, asset_bundles)
        + f_rep_str(3, tagnames)
        + f_rep_msg(4, resources)
        + f_str(5, url_format)
    )


def _read_varint(buf: bytes, i: int):
    v = 0
    sh = 0
    while True:
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << sh
        sh += 7
        if not b & 0x80:
            return v, i


def rewrite_url_format(raw: bytes, new_format: str) -> bytes:
    """Replace field 5 (urlFormat) of an encoded Database, leaving the rest byte-identical.

    The database that ships on the device has the long-dead official CDN baked
    into this one field:

        https://d27zeb5uofrx7i.cloudfront.net/melo-stg-{v}-{type}/{o}?generation={g}&alt=media

    A client that decides to fetch a missing bundle builds its URL from this
    template, so pointing it at our own server is what makes per-asset download
    possible. Re-encoding the whole 8 MB message would work too, but re-writing
    one field is exact and cannot perturb the 81,854 entries.

    Only the top-level fields are walked; the repeated messages are skipped by
    length, so this never has to understand them.

    The SecureFile Raw container puts a 0x00 byte in front of the protobuf; it
    is preserved as-is.
    """
    prefix = b"\x00" if raw[:1] == b"\x00" else b""
    body = raw[len(prefix):]

    payload = new_format.encode("utf-8")
    encoded = f_msg(5, payload)

    out = bytearray()
    i = 0
    seen = False
    tail = b""
    while i < len(body):
        start = i
        try:
            key, i = _read_varint(body, i)
            fld, wire = key >> 3, key & 7
            if wire == WIRE_VARINT:
                _v, i = _read_varint(body, i)
            elif wire == WIRE_LEN:
                ln, i = _read_varint(body, i)
                if i + ln > len(body):
                    raise ValueError("length runs past the end")
                i += ln
            elif wire == WIRE_I32:
                i += 4
            elif wire == WIRE_I64:
                i += 8
            else:
                raise ValueError(f"wire type {wire}")
            if i > len(body):
                raise ValueError("overrun")
        except (ValueError, IndexError):
            # The Raw container appends three 0x03 bytes after the message, and
            # 0x03 decodes as a group-start key -- not something a Database ever
            # uses. Keep the remainder verbatim and stop: it sits past field 5,
            # so nothing we still care about can be hiding in it.
            tail = body[start:]
            break

        if fld == 5:
            out.extend(encoded)
            seen = True
        else:
            out.extend(body[start:i])

    if not seen:
        out.extend(encoded)
    return prefix + bytes(out) + tail


def rewrite_revision(raw: bytes, new_revision: int) -> bytes:
    """Replace field 1 (revision) of an encoded Database, everything else byte-identical.

    ★ 2026-10-30 零资源版 APK（releases/cn.45_octozero）装出来的新手机进不去游戏：
      它内置清单的 revision 是 453，而 octo_config.json 里也写着 453 ——
      octo_list() 的 `local_rev >= server_rev` 成立，回一个 67 字节空 stub，
      客户端于是认为「资源一个都不缺」，日志里 /v1/list/16/453 连问 4 次、
      /v1/ab/ 一次都没有。清单空的 -> GetItemByName() 全 null -> 根本走不到
      下载那一步。

    要让它重新拉清单，只能把服务端报的号抬上去。但光改 config 不够：
    下发的 Database 里 field 1 还是 453，客户端落地后又把自己记成 453，
    下次冷启动照样 `< 454`，每次都要重下 7.6 MB。所以两处必须同步，
    这里在下发前改写，raw 文件保持原样。

    实测布局：`00 08 c5 03 …`（SecureFile prefix + field1 varint 453）。
    万一哪天布局不是这样，原样返回，不猜。
    """
    prefix = b"\x00" if raw[:1] == b"\x00" else b""
    body = raw[len(prefix):]
    i = 0
    try:
        key, i = _read_varint(body, i)
        fld, wire = key >> 3, key & 7
        if fld != 1 or wire != WIRE_VARINT:
            return raw
        _old, i = _read_varint(body, i)
    except (IndexError, ValueError):
        return raw
    return prefix + f_int(1, int(new_revision)) + body[i:]


def _parse_bundle_entry(payload: bytes):
    """一条 Database.assetBundleList 记录 -> (name, md5, objectName)。"""
    name = md5 = obj = ""
    i = 0
    n = len(payload)
    while i < n:
        try:
            key, i = _read_varint(payload, i)
        except IndexError:
            break
        fld, wire = key >> 3, key & 7
        if wire == WIRE_VARINT:
            try:
                _v, i = _read_varint(payload, i)
            except IndexError:
                break
        elif wire == WIRE_LEN:
            try:
                ln, i = _read_varint(payload, i)
            except IndexError:
                break
            val = payload[i:i + ln]
            i += ln
            if fld == 3:
                name = val.decode("utf-8", "replace")
            elif fld == 10:
                md5 = val.decode("utf-8", "replace")
            elif fld == 11:
                obj = val.decode("utf-8", "replace")
        elif wire == WIRE_I32:
            i += 4
        elif wire == WIRE_I64:
            i += 8
        else:
            break
    return name, md5, obj


def iter_bundles(raw: bytes):
    """Yield (name, md5, objectName) for every entry in a Database protobuf.

    ★ 2026-10-30 给 main.py 的 blob_index() 补「bundle 名 -> 文件路径」用。

      客户端请求闹钟语音的**第二种形式**是 `<资源名>.wav`，实测：
          GET /v1/32/2/416272336B6B72/vo_alm_air_03_246_alarm-01.wav
      而 blob_index 原来只索引 md5 / hexdir / 裸 objectName 三种键，
      资源名一个都查不到 —— 5 个闹钟语音全部 404，可资源明明就在磁盘上
      （同一目录的无后缀形式是能返回的）。

      这里只做解析，塞索引的事由调用方按 md5 -> 已有路径 去映射。
    """
    prefix = b"\x00" if raw[:1] == b"\x00" else b""
    body = raw[len(prefix):]
    if body.endswith(b"\x03\x03\x03"):
        body = body[:-3]
    i = 0
    n = len(body)
    while i < n:
        try:
            key, i = _read_varint(body, i)
        except IndexError:
            return
        fld, wire = key >> 3, key & 7
        if wire == WIRE_VARINT:
            try:
                _v, i = _read_varint(body, i)
            except IndexError:
                return
        elif wire == WIRE_LEN:
            try:
                ln, i = _read_varint(body, i)
            except IndexError:
                return
            payload = body[i:i + ln]
            i += ln
            if fld == 2:
                yield _parse_bundle_entry(payload)
        elif wire == WIRE_I32:
            i += 4
        elif wire == WIRE_I64:
            i += 8
        else:
            return
