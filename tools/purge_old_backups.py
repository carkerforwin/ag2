"""把过期（默认 3 天）的存档备份移进回收目录。

用户 2026-10-09 要求：「服务器游戏存档 3 天未修改自动删除」，
选定「只清历史备份 + 先移到回收目录」——**活跃存档一律不碰**
（`user_states/<设备>.json` 和根目录的 `user_state.json` 都不在扫描范围内）。

★ 判据为什么不能用 mtime
------------------------
备份是 `shutil.copy2` 做的，**它保留原文件的 mtime**。所以一个今天刚生成的
备份，mtime 可能显示成四天前。实测 `user_states` 下 54 个备份：

    ctime 与文件名时间戳一致            46 个
    mtime 比真实创建时间早 1 天以上      13 个

具体例子：
    `4.20f1__...json.before_delete_20261009_131929`
        mtime = 2026-10-05 03:27   ← 看着早该删
        ctime = 2026-10-09 13:19   ← 实际今天刚生成

拿 mtime 判过期，那 13 个会被立刻清掉。所以按这个顺序取时间：

    1. 文件名里的 `before_<tag>_YYYYMMDD_HHMMSS`  —— 备份脚本自己写的，最权威
    2. `st_ctime`                                  —— NTFS 创建时间，实测与 1 一致
    （`st_mtime` 永不使用）

用法
----
    uv run python tools/purge_old_backups.py              # 只看清单（默认 dry-run）
    uv run python tools/purge_old_backups.py --apply      # 移进回收目录
    uv run python tools/purge_old_backups.py --days 7     # 改过期阈值
    uv run python tools/purge_old_backups.py --apply --trash-days 30
                                                          # 顺带真删回收目录里
                                                          # 移入超过 30 天的

自动跑（每天 04:30，先确认一次 dry-run 的输出再挂）：
    schtasks /create /tn "AG2-purge-backups" /sc daily /st 04:30 /f ^
      /tr "cmd /c cd /d D:\\ag2severs && uv run python tools\\purge_old_backups.py --apply --trash-days 30"
"""
import argparse
import glob
import io
import json
import os
import re
import shutil
import sys
import time

# 强制 UTF-8 输出。Windows 下 Python 重定向到文件时默认走系统编码（cp936），
# 于是中文按 GBK 落盘 —— 而 fetch_geoip.py 显式写了 UTF-8，两个 cron 日志
# 编码不一致，读的时候按哪种解都有乱码。统一成 UTF-8。
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

HERE = r"D:\ag2severs"
STATES = os.path.join(HERE, "user_states")
TRASH = os.path.join(STATES, "_purged")

# 备份文件名的尾巴：before_<tag>_YYYYMMDD_HHMMSS
STAMP = re.compile(r"_(\d{8})_(\d{6})$")

# 扫这些位置里的 *.before_*。**不含活跃存档**。
SCAN = [
    os.path.join(STATES, "*.before_*"),
    os.path.join(HERE, "user_state.json.before_*"),
    os.path.join(HERE, "master_config.json.before_*"),
    os.path.join(HERE, "ip_control.json.before_*"),
    os.path.join(HERE, "empty_responses.json.before_*"),
]


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f TB" % n


def created_at(path):
    """备份真正生成的时刻，返回 (datetime, 依据)。mtime 永不参与。"""
    name = os.path.basename(path)
    m = STAMP.search(name)
    if m:
        try:
            return (time.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"), "文件名")
        except ValueError:
            pass
    return (time.localtime(os.stat(path).st_ctime), "ctime")


def collect(days):
    cutoff = time.time() - days * 86400
    trash_abs = os.path.abspath(TRASH)
    out = []
    seen = set()
    for pat in SCAN:
        for p in glob.glob(pat):
            p = os.path.abspath(p)
            # 三重保险：去重、必须是文件、绝不动回收目录里的东西
            if p in seen or not os.path.isfile(p) or p.startswith(trash_abs):
                continue
            # 第四重：没有 .before_ 的一律跳过（防止 SCAN 写错时误伤活跃存档）
            if ".before_" not in os.path.basename(p):
                continue
            seen.add(p)
            t, how = created_at(p)
            out.append({
                "path": p,
                "when": time.strftime("%Y-%m-%d %H:%M:%S", t),
                "ts": time.mktime(t),
                "how": how,
                "size": os.path.getsize(p),
                "expired": time.mktime(t) < cutoff,
            })
    out.sort(key=lambda r: r["ts"])
    return out


def move_to_trash(rows):
    day = time.strftime("%Y%m%d")
    dest_dir = os.path.join(TRASH, day)
    os.makedirs(dest_dir, exist_ok=True)
    moved, failed = [], []
    for r in rows:
        src = r["path"]
        name = os.path.basename(src)
        dst = os.path.join(dest_dir, name)
        # 同名（同一天跑两次）就加序号，不覆盖
        n = 1
        while os.path.exists(dst):
            stem, ext = os.path.splitext(name)
            dst = os.path.join(dest_dir, "%s__%d%s" % (stem, n, ext))
            n += 1
        try:
            shutil.move(src, dst)
            moved.append({"from": src, "to": dst,
                          "bytes": r["size"], "created": r["when"],
                          "created_from": r["how"]})
        except Exception as exc:
            failed.append((src, repr(exc)))

    man = os.path.join(dest_dir, "manifest.json")
    hist = []
    if os.path.exists(man):
        try:
            with open(man, "r", encoding="utf-8") as f:
                hist = json.load(f)
        except (OSError, ValueError):
            hist = []
    hist.append({
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(moved),
        "bytes": sum(m["bytes"] for m in moved),
        "files": moved,
    })
    with open(man, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=1)
    return dest_dir, moved, failed


def clean_trash(days):
    """真删回收目录里移入超过 days 天的批次。按批次目录名判，不看 mtime。"""
    if days <= 0:
        return [], []
    cutoff = time.time() - days * 86400
    gone, kept = [], []
    if not os.path.isdir(TRASH):
        return gone, kept
    for name in sorted(os.listdir(TRASH)):
        d = os.path.join(TRASH, name)
        if not os.path.isdir(d):
            continue
        try:
            t = time.mktime(time.strptime(name, "%Y%m%d"))
        except ValueError:
            kept.append((name, "目录名不是日期，跳过"))
            continue
        sz = sum(os.path.getsize(os.path.join(dp, f))
                 for dp, _dn, fns in os.walk(d) for f in fns)
        if t < cutoff:
            gone.append((name, sz, d))
        else:
            kept.append((name, sz))
    return gone, kept


def main():
    ap = argparse.ArgumentParser(description="清理过期的存档备份（默认只看不动）")
    ap.add_argument("--days", type=int, default=3, help="多少天没动就算过期（默认 3）")
    ap.add_argument("--apply", action="store_true", help="真的移进回收目录")
    ap.add_argument("--trash-days", type=int, default=0,
                    help="回收目录里移入超过这么多天的真删掉（默认 0 = 不动）")
    args = ap.parse_args()

    print("=" * 92)
    print("扫描位置（活跃存档不在其中，永不触碰）:")
    for pat in SCAN:
        print("   %s" % pat)
    print("=" * 92)

    rows = collect(args.days)
    exp = [r for r in rows if r["expired"]]
    alive = [r for r in rows if not r["expired"]]

    print("\n共 %d 个备份，其中 %s 的 %d 个超过 %d 天\n"
          % (len(rows), "过期", len(exp), args.days))
    print("%-19s %-7s %10s  %s" % ("生成时间", "依据", "大小", "文件"))
    print("-" * 92)
    for r in rows:
        mark = "  [删]" if r["expired"] else ""
        print("%-19s %-7s %10s  %s%s"
              % (r["when"], r["how"], human(r["size"]),
                 os.path.basename(r["path"])[:58], mark))

    print("\n过期 %d 个 / %s     未过期 %d 个 / %s"
          % (len(exp), human(sum(r["size"] for r in exp)),
             len(alive), human(sum(r["size"] for r in alive))))

    if not args.apply:
        print("\n(这是 dry-run。加 --apply 才会移进 %s)" % TRASH)
    else:
        if exp:
            dest, moved, failed = move_to_trash(exp)
            print("\n已移入 %s" % dest)
            print("   移动 %d 个 / %s" % (len(moved), human(sum(m["bytes"] for m in moved))))
            if failed:
                print("   失败 %d 个：" % len(failed))
                for p, e in failed[:10]:
                    print("      %s  %s" % (p, e))
            print("   清单: %s" % os.path.join(dest, "manifest.json"))
        else:
            print("\n没有过期的，什么都没动。")

    if args.trash_days > 0:
        print("\n" + "=" * 92)
        print("回收目录 %s（移入超过 %d 天的真删）" % (TRASH, args.trash_days))
        gone, kept = clean_trash(args.trash_days)
        for name, sz in kept:
            print("   保留 %s  %s" % (name, human(sz) if isinstance(sz, int) else sz))
        if not args.apply:
            for name, sz, _d in gone:
                print("   [将删] %s  %s" % (name, human(sz)))
            if gone:
                print("   (加 --apply 执行)")
        else:
            for name, sz, d in gone:
                try:
                    shutil.rmtree(d)
                    print("   已删 %s  %s" % (name, human(sz)))
                except Exception as exc:
                    print("   删除失败 %s  %r" % (name, exc))
        if not gone and not kept:
            print("   (回收目录还不存在或为空)")

    print("\n回收目录当前占用: %s" % (
        human(sum(os.path.getsize(os.path.join(dp, f))
                  for dp, _dn, fns in os.walk(TRASH) for f in fns))
        if os.path.isdir(TRASH) else "0 B（还没有）"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
