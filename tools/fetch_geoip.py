"""下载 GeoIP 城市库（DB-IP Lite City，mmdb 格式）。

为什么是 DB-IP 而不是 MaxMind
-----------------------------
MaxMind 的 GeoLite2 要注册账号换 license key（实测直连返回 401），
ip2region 在 GitHub 上拉不动。DB-IP Lite 是 CC BY 4.0、无需注册、直连可下，
且 mmdb 与 MaxMind 同构 —— geoip2 / maxminddb 库能不加改动地读它。

覆盖范围：城市级。精度不如商业库，但对"这台设备从哪个省连过来"够用。

DB-IP 按月发版，文件名带年月。脚本按当前月份回退尝试前 3 个月，
避免月初还没有当月文件时直接失败。

用法
----
    uv run python tools/fetch_geoip.py            # 下载并解压到 D:\\ag2severs\\geoip
    uv run python tools/fetch_geoip.py --check    # 只看现有库的状态
    uv run python tools/fetch_geoip.py --auto     # 超过 STALE_DAYS 天才下载（给计划任务用）

挂计划任务用 --auto：它平时什么都不做，到期才下那 57 MB。DB-IP 按月发版，
45 天的阈值保证不会因为月初还没发版就白跑一趟。
"""
import argparse
import gzip
import io
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

# --auto 的过期阈值。DB-IP 按月发版，45 天意味着最多晚半个月拿到新版，
# 但绝不会因为"这个月还没发"而反复重下。
STALE_DAYS = 45

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

DEST_DIR = r"D:\ag2severs\geoip"
UA = {"User-Agent": "ag2server-geoip-fetch"}


def months_back(n):
    """返回从当前月起往前第 n 个月的 'YYYY-MM'。"""
    t = time.localtime()
    y, m = t.tm_year, t.tm_mon - n
    while m <= 0:
        m += 12
        y -= 1
    return "%04d-%02d" % (y, m)


def download(url, label):
    print("  GET %s" % url, flush=True)
    req = urllib.request.Request(url, headers=UA)
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=120) as r:
        total = int(r.headers.get("content-length") or 0)
        buf = io.BytesIO()
        got = 0
        last = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            buf.write(chunk)
            got += len(chunk)
            if total and got - last > (5 << 20):
                last = got
                el = max(0.01, time.time() - t0)
                print("     %5.1f%%  %s / %s  (%.0f KB/s)"
                      % (100.0 * got / total, _h(got), _h(total), got / el / 1024),
                      flush=True)
    print("  <- %s in %.1fs" % (_h(got), time.time() - t0), flush=True)
    return buf.getvalue()


def _h(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f%s" % (n, u)
        n /= 1024.0
    return "%.1fTB" % n


def check():
    if not os.path.isdir(DEST_DIR):
        print("还没有 %s" % DEST_DIR)
        return 1
    found = [f for f in os.listdir(DEST_DIR) if f.endswith(".mmdb")]
    if not found:
        print("%s 里没有 .mmdb" % DEST_DIR)
        return 1
    for f in found:
        p = os.path.join(DEST_DIR, f)
        print("  %-44s %s  %s" % (f, _h(os.path.getsize(p)),
                                  time.strftime("%Y-%m-%d",
                                                time.localtime(os.path.getmtime(p)))))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--auto", action="store_true",
                    help="超过 %d 天才重新下载；没到期就直接退出" % STALE_DAYS)
    args = ap.parse_args()

    if args.check:
        return check()

    os.makedirs(DEST_DIR, exist_ok=True)
    final = os.path.join(DEST_DIR, "dbip-city-lite.mmdb")

    if os.path.exists(final):
        age_days = (time.time() - os.path.getmtime(final)) / 86400.0
        if args.auto and age_days < STALE_DAYS:
            print("现有库 %.1f 天（阈值 %d 天），不更新。" % (age_days, STALE_DAYS))
            return 0
        if not args.auto:
            print("已有 %s（%.1f 天前下载，%s）"
                  % (final, age_days, _h(os.path.getsize(final))))
            print("要刷新就删掉它再跑一次；或加 --auto 让它自己判断。")
            return 0
        print("现有库已 %.1f 天，超过 %d 天阈值，重新下载。" % (age_days, STALE_DAYS))

    # 下到 .new，验完再换 —— 直接写 final 的话，下载中途断网就把正在用的库
    # 毁了一半，而服务端是 mmap 打开它的。
    tmp = final + ".new"

    print("下载 DB-IP Lite City（mmdb，约 60 MB）")
    data = None
    used = None
    for n in range(0, 4):
        ym = months_back(n)
        url = "https://download.db-ip.com/free/dbip-city-lite-%s.mmdb.gz" % ym
        try:
            data = download(url, ym)
            used = ym
            break
        except urllib.error.HTTPError as e:
            print("     HTTP %d，换上一个月" % e.code)
        except Exception as e:
            print("     失败 %s" % str(e)[:70])
            break

    if data is None:
        print("\n都没下到。DB-IP 需要直连 download.db-ip.com，检查网络。")
        return 1

    print("\n解压中…")
    mmdb = gzip.decompress(data)
    with open(tmp, "wb") as f:
        f.write(mmdb)
    print("   %s -> %s (%s)" % (used, tmp, _h(len(mmdb))))

    # 先验再换。服务端是 mmap 打开 final 的，换掉之前得确认这份新的真能读、
    # 且抽查得到地址 —— 下一份坏库比旧库更糟。
    try:
        import maxminddb
    except ImportError:
        print("\n（装了 maxminddb 才能验证内容；直接换上，服务端会自行判断）")
        os.replace(tmp, final)
        print("   -> %s" % final)
        return 0

    print("\n抽样查询:")
    ok = True
    with maxminddb.open_database(tmp) as db:
        for ip in ("223.24.201.70", "113.31.186.197", "49.229.201.240",
                   "8.8.8.8", "240e:478:4a00:837:44e4:afff:feac:13b8"):
            rec = db.get(ip) or {}
            if not rec:
                ok = False
            c = rec.get("country", {}).get("names", {})
            city = (rec.get("city") or {}).get("names", {})
            sub = [s.get("names", {}) for s in (rec.get("subdivisions") or [])]
            prov = sub[0].get("zh-CN") or sub[0].get("en") if sub else ""
            print("   %-46s %s / %s / %s"
                  % (ip, c.get("zh-CN") or c.get("en") or "-",
                     prov or "-", city.get("zh-CN") or city.get("en") or "-"))

    if not ok:
        os.remove(tmp)
        print("\n抽查有地址查不出来，判定这份库不可用，已丢弃；旧库原样保留。")
        return 1

    os.replace(tmp, final)
    print("\n   -> %s" % final)
    print("   服务端要重启才会用上新库（mmap 是在首次查询时打开的）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
