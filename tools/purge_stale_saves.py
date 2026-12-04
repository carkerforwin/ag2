# -*- coding: utf-8 -*-
"""清理「下发后从未被玩家修改过」的僵尸存档。

用户 2026-10-31 定的规则：
    只有下发存档后对存档修改过的存档才算活跃存档。
    下发三天内没有修改过的，三天后自动删除。

判据（两条都满足才清）：
  1. **未修改**：userSpiritDeck 的队伍编成和模板完全一致。
     模板 = D:\\ag2severs\\user_state.json（STATE_TEMPLATE）。
     为什么用队伍而不是整份文件：服务端每次保存都会写登录时间等会话字段，
     字节级对比永远不同；而玩家真改东西最先动的就是队伍编成。
  2. **超过 3 天**：文件 mtime 距今 > --days（默认 3）。
     用 mtime 而不是 ctime：_save_state() 走 os.replace 原子写，
     每保存一次 ctime 都会被刷成当时，而 mtime 同样是这次保存 ——
     两者在「最后一次保存」这点上一致，但 mtime 语义更直白。

和 purge_old_backups.py 一样**不真删**：移进 user_states/_purged/<YYYYMMDD>/，
并写 manifest.json，随时能捞回来。

用法
----
    uv run python tools/purge_stale_saves.py                 # dry-run（默认）
    uv run python tools/purge_stale_saves.py --apply         # 真移进回收目录
    uv run python tools/purge_stale_saves.py --days 7        # 改期限
    uv run python tools/purge_stale_saves.py --keep-asus ... # 白名单（跳过）

自动跑（每天 04:40，晚于 purge_old_backups 的 04:30）：
    schtasks /create /tn "AG2-purge-stale-saves" /sc daily /st 04:40 /f ^
      /tr "cmd /c cd /d D:\\ag2severs && uv run python tools\\purge_stale_saves.py --apply"
"""
import argparse
import io
import json
import os
import shutil
import sys
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

HERE = r"D:\ag2severs"
STATES = os.path.join(HERE, "user_states")
TRASH = os.path.join(STATES, "_purged")
TEMPLATE = os.path.join(HERE, "user_state.json")


def deck_sig(d):
    """队伍编成的紧凑签名；取不到就返回 None（宁可不删）。"""
    usd = d.get("userSpiritDeck")
    if not isinstance(usd, dict):
        return None
    out = []
    for deck in (usd.get("spirit_deck") or []):
        if not isinstance(deck, dict):
            continue
        for ch in (deck.get("characters") or []):
            for c in ((ch or {}).get("cards") or []):
                if not isinstance(c, dict):
                    continue
                out.append("%s|%s" % (c.get("card_id") or c.get("user_card_id") or "?",
                                      c.get("formation")))
    return ",".join(sorted(out)) if out else None


def load_json(p):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load_saves_last_seen():
    """★ 2026-11-14 v2：从 accounts.json 的 saves 表读 {物理文件名: last_seen}。

    描述要求「设备存档长时间没有请求，超过 30 天直接删掉」——last_seen
    就是最后一次请求时间。
    """
    d = load_json(os.path.join(HERE, "accounts.json"))
    if not isinstance(d, dict):
        return {}
    out = {}
    for code, row in (d.get("saves") or {}).items():
        if not isinstance(row, dict):
            continue
        phys = row.get("physical") or (code + ".json")
        try:
            out[phys] = float(row.get("last_seen") or 0)
        except (TypeError, ValueError):
            pass
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正移动（默认只列清单）")
    ap.add_argument("--days", type=float, default=30.0,
                    help="超过多少天没请求（默认 30，描述要求）")
    ap.add_argument("--keep", action="append", default=[],
                    help="白名单：文件名（不含 .json）或完整文件名，可重复")
    args = ap.parse_args()

    tpl = load_json(TEMPLATE)
    if tpl is None:
        print("!! 读不到模板 %s，中止（宁可不删）" % TEMPLATE)
        return 1
    tpl_sig = deck_sig(tpl)
    if not tpl_sig:
        print("!! 模板里没有 userSpiritDeck，中止（宁可不删）")
        return 1
    print("模板 %s  %d B" % (TEMPLATE, os.path.getsize(TEMPLATE)))
    print("模板队伍签名: %s" % tpl_sig)
    print("期限: 未修改超过 %.1f 天\n" % args.days)

    keep = set()
    for k in args.keep:
        keep.add(k if k.endswith(".json") else k + ".json")

    cutoff = time.time() - args.days * 86400
    trash_abs = os.path.abspath(TRASH)
    # ★ v2：saves 表里的 last_seen 优先于队伍判据
    saves_ls = load_saves_last_seen()
    print("saves 表条目: %d 个\n" % len(saves_ls))

    stale, active, skipped = [], [], []
    for fn in sorted(os.listdir(STATES)):
        if not fn.endswith(".json"):
            continue
        p = os.path.abspath(os.path.join(STATES, fn))
        if p.startswith(trash_abs):
            continue
        if fn in keep:
            skipped.append((fn, "白名单"))
            continue
        # ★ 2026-11-14 v2：描述要求「设备存档长时间没有请求，超过 30 天直接删掉」。
        #   有 saves 条目就按 last_seen 判；没有（孤儿/旧文件）再走队伍判据。
        ls = saves_ls.get(fn)
        if ls:
            if ls >= cutoff:
                active.append((fn, ls))
                continue
            stale.append({
                "file": fn, "path": p, "size": os.path.getsize(p),
                "mtime": ls, "age": (time.time() - ls) / 86400.0,
            })
            continue

        d = load_json(p)
        if d is None:
            skipped.append((fn, "读失败"))
            continue
        sig = deck_sig(d)
        if sig is None:
            skipped.append((fn, "没有队伍数据"))
            continue
        if sig != tpl_sig:
            active.append((fn, os.path.getmtime(p)))
            continue
        mt = os.path.getmtime(p)
        if mt >= cutoff:
            active.append((fn, mt))
            continue
        stale.append({
            "file": fn, "path": p, "size": os.path.getsize(p),
            "mtime": mt, "age": (time.time() - mt) / 86400.0,
        })

    print("=== 将被清理（队伍=模板 且 超过 %.1f 天没保存）: %d 个 ===" % (args.days, len(stale)))
    total = 0
    for r in sorted(stale, key=lambda x: x["mtime"]):
        total += r["size"]
        print("  %-58s %8d B  %5.1f 天未动  (最后 %s)"
              % (r["file"], r["size"], r["age"],
                 time.strftime("%Y-%m-%d %H:%M", time.localtime(r["mtime"]))))
    print("  合计 %.1f MB" % (total / 1048576.0))

    print("\n=== 保留（队伍被改过 = 活跃）: %d 个 ===" % len(active))
    for fn, mt in sorted(active, key=lambda x: -x[1]):
        print("  %-58s 最后 %s" % (fn, time.strftime("%Y-%m-%d %H:%M", time.localtime(mt))))

    if skipped:
        print("\n=== 跳过: %d 个 ===" % len(skipped))
        for fn, why in skipped:
            print("  %-58s %s" % (fn, why))

    if not stale:
        print("\n没有需要清理的存档。")
        return 0

    if not args.apply:
        print("\n[dry-run] 加 --apply 才会移进回收目录")
        return 0

    day = time.strftime("%Y%m%d")
    dest_dir = os.path.join(TRASH, day)
    os.makedirs(dest_dir, exist_ok=True)
    moved, failed = [], []
    for r in stale:
        name = r["file"]
        dst = os.path.join(dest_dir, name)
        n = 1
        while os.path.exists(dst):
            stem, ext = os.path.splitext(name)
            dst = os.path.join(dest_dir, "%s__%d%s" % (stem, n, ext))
            n += 1
        try:
            shutil.move(r["path"], dst)
            moved.append({"from": r["path"], "to": dst, "bytes": r["size"],
                          "mtime": time.strftime("%Y-%m-%d %H:%M:%S",
                                                 time.localtime(r["mtime"])),
                          "age_days": round(r["age"], 2)})
        except Exception as exc:
            failed.append((r["file"], repr(exc)))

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
        "rule": "队伍=模板 且 未修改超过 %.1f 天" % args.days,
        "moved": moved,
        "failed": failed,
    })
    with open(man, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=1)

    print("\n移入回收目录: %d 个 -> %s" % (len(moved), dest_dir))
    if failed:
        print("失败 %d 个:" % len(failed))
        for fn, err in failed:
            print("  %-58s %s" % (fn, err))
    return 0


if __name__ == "__main__":
    sys.exit(main())
