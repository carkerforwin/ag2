"""Watch who connects, and be able to turn them away.

The trap this exists to avoid
-----------------------------
cloudflared runs on this machine and forwards to 127.0.0.1, so `request.client.host`
is loopback for EVERY public visitor. Recording that would show one single client
no matter how many people are playing. The real address only exists in the headers
Cloudflare adds, so that is what gets read.

Two jobs
--------
* observe -- per-address counters, first/last seen, paths, user agent, so you can
  see who is actually using the server.
* control -- a block list and an allow list, each accepting single addresses or
  CIDR ranges, with three modes: off / blacklist / whitelist.

Whitelist mode has a door
-------------------------
Refusing every unknown address outright would make the server unusable, so in
whitelist mode an address that is on neither list is asked for the password
once.  It is a one-shot question:

    correct  -> the address is written to the allow list and served from then on
    wrong    -> the address is written to the block list, permanently

There is no retry on purpose -- a scanner that finds the port gets exactly one
guess, and a guess is all a scan ever is.  The cost is that a typo locks you out
too, which is why the form says so in as many words.

The password lives in DEFAULT_PASSWORD below, overridable with
AG2_ACCESS_PASSWORD so it can be rotated without editing this file.

The prompt is a GET form, not a POST, because check() runs inside a synchronous
middleware where `await request.form()` does not exist.  A GET puts the answer
in the query string, which can be read without waiting.

Safety rules baked in, because getting these wrong locks you out of your own box:
  * loopback and the LAN are always allowed, in every mode -- this is the way
    back in after a typo, so the gate can never actually lock you out
  * a bad pattern in a list is skipped with a warning, never fatal
  * /__admin is never blocked by this module (admin_guard already governs it),
    so a mis-typed rule cannot cost you the interface that fixes it

State lives in ip_control.json next to the server and is rewritten atomically.

Usage from the server:
    import ip_control
    ip_control.note(request)              # after deciding to serve
    deny = ip_control.check(request)      # None = allow, else a Response
"""
import hmac
import ipaddress
import json
import os
import re
import threading
import time

from fastapi import Response
from fastapi.responses import JSONResponse

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "ip_control.json")

MODES = ("off", "blacklist", "whitelist")

# Never subject these to the lists -- see the safety note above.
ALWAYS_ALLOW = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128",
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "fc00::/7", "fe80::/10",
))

PROXY_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-real-ip")

# ------------------------------------------------------------- the front door
#
# Only whitelist mode uses these.  See the module docstring for the rules.
PASSWORD_ENV = "AG2_ACCESS_PASSWORD"
# ★ 2026-12-04 纯净交付：默认密码已清空（原来写死了开发者的 QQ 号）。
#   密码门当前被 check() 的短路关闭，但**恢复密码门前必须先设 AG2_ACCESS_PASSWORD**，
#   否则空串会让「空密码」直接通过。
DEFAULT_PASSWORD = ""
PARAM = "k"                 # the query field the GET form submits
KEY_HEADER = "x-ag2-key"    # same answer, for curl/scripts


def access_password() -> str:
    """Read per call, so the password can be rotated without a restart."""
    return (os.environ.get(PASSWORD_ENV) or "").strip() or DEFAULT_PASSWORD


def secret_ok(supplied: str) -> bool:
    """Constant-time compare -- a timing signal here would leak the password."""
    want = access_password()
    return hmac.compare_digest(supplied.encode("utf-8"), want.encode("utf-8"))


def wants_html(request) -> bool:
    """Is this a browser, or a client?

    A browser gets a page it can type into; anything else gets a plain refusal,
    so a game client does not mistake an HTML login page for a successful
    response and carry on with garbage.
    """
    return "text/html" in (request.headers.get("accept") or "")


_VERIFY_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>访问验证</title>
<style>
 *{box-sizing:border-box}
 body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
      background:#12141c;color:#e8e8f0;padding:24px;
      font:16px/1.6 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}
 .box{width:100%;max-width:380px;background:#1b1e29;border:1px solid #2b3040;
      border-radius:14px;padding:28px 24px}
 h1{margin:0 0 8px;font-size:20px}
 p{margin:0 0 18px;color:#a7adc0;font-size:14px}
 input{width:100%;padding:13px 14px;font-size:17px;border-radius:9px;letter-spacing:2px;
       border:1px solid #333a4e;background:#12141c;color:#fff}
 input:focus{outline:none;border-color:#5b6cff}
 button{width:100%;margin-top:12px;padding:13px;font-size:16px;font-weight:600;
        border:0;border-radius:9px;background:#5b6cff;color:#fff}
 button:active{background:#4a58e0}
 .warn{margin:16px 0 0;font-size:12.5px;line-height:1.5;color:#e2a33c}
 .ip{margin:14px 0 0;font-size:12px;color:#6b7285;font-family:ui-monospace,monospace}
</style></head><body>
<div class="box">
  <h1>访问验证</h1>
  <p>这是一台私人服务器，需要密码才能连上。</p>
  <form method="get" action="__ACTION__">
    <input type="password" name="__PARAM__" inputmode="numeric" autocomplete="off"
           autofocus required placeholder="访问密码">
    <button type="submit">验证</button>
  </form>
  <p class="warn">密码错误会<b>直接拉黑</b>，没有重试机会，请确认无误后再提交。</p>
  <p class="ip">你的地址：__IP__</p>
</div></body></html>
"""

_GRANTED_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>验证通过</title>
<style>
 body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
      background:#12141c;color:#e8e8f0;padding:24px;text-align:center;
      font:16px/1.6 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}
 .box{max-width:400px}
 .tick{font-size:52px;line-height:1;color:#3ddc84;margin-bottom:14px}
 h1{margin:0 0 10px;font-size:21px}
 p{margin:0 0 10px;color:#a7adc0;font-size:14px}
 code{background:#1b1e29;border:1px solid #2b3040;border-radius:6px;padding:2px 7px;
      font-family:ui-monospace,monospace;color:#cfd4e6}
</style></head><body>
<div class="box">
  <div class="tick">&#10003;</div>
  <h1>验证通过</h1>
  <p>已记住 <code>__IP__</code>，这台设备/网络以后不用再输密码。</p>
  <p>现在可以回到游戏了。如果游戏还连不上，把它完全关掉再打开一次。</p>
</div></body></html>
"""

_BLOCKED_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>已拒绝</title>
<style>
 body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
      background:#12141c;color:#e8e8f0;padding:24px;text-align:center;
      font:16px/1.6 "SimHei","黑体","Heiti SC","Noto Sans CJK SC","Source Han Sans SC","Microsoft YaHei",sans-serif}
 .box{max-width:400px}
 h1{margin:0 0 10px;font-size:21px;color:#ff6b6b}
 p{margin:0 0 10px;color:#a7adc0;font-size:14px}
 code{background:#1b1e29;border:1px solid #2b3040;border-radius:6px;padding:2px 7px;
      font-family:ui-monospace,monospace;color:#cfd4e6}
</style></head><body>
<div class="box">
  <h1>拒绝访问</h1>
  <p>这个地址已被加入黑名单。</p>
  <p><code>__IP__</code></p>
</div></body></html>
"""


def _page(template: str, ip: str) -> str:
    return (template
            .replace("__ACTION__", "/__verify")
            .replace("__PARAM__", PARAM)
            .replace("__IP__", ip))


def _html(body: str, status_code: int = 200) -> Response:
    return Response(content=body, status_code=status_code,
                    media_type="text/html; charset=utf-8")


def deny(request, ip: str, why: str, status_code: int = 403) -> Response:
    """Refuse, in whichever language the caller speaks."""
    if wants_html(request):
        return _html(_page(_BLOCKED_PAGE, ip), status_code)
    return JSONResponse(
        {"error": "access denied",
         "reason": why,
         "ip": ip,
         "hint": ("this server is in whitelist mode; open it in a browser to "
                  "enter the access password, or send it as X-AG2-Key")},
        status_code=status_code,
    )


def gate(request, ip: str) -> Response:
    """The front door: ask once, remember the answer either way.

    Nothing here holds the state lock.  The caller has already released it --
    allow_add/block_add take the same non-reentrant lock and would deadlock.
    """
    supplied = (request.query_params.get(PARAM) or "").strip() \
        or (request.headers.get(KEY_HEADER) or "").strip()

    if supplied:
        if secret_ok(supplied):
            allow_add(ip)
            print(f"[ip] 密码正确，授权 {ip}", flush=True)
            return _html(_page(_GRANTED_PAGE, ip))
        block_add(ip)
        print(f"[ip] 密码错误，永久拉黑 {ip}", flush=True)
        return deny(request, ip, "wrong password")

    # Not a guess, just an unverified visitor.  Show the browser the form;
    # tell a client plainly that it is not allowed yet.
    if wants_html(request):
        return _html(_page(_VERIFY_PAGE, ip))
    return deny(request, ip, "not on the allow list")


_lock = threading.Lock()
_state = {
    "mode": "off",          # off | blacklist | whitelist
    "block": [],            # addresses or CIDRs denied in blacklist mode
    "allow": [],            # addresses or CIDRs permitted in whitelist mode
    "leases": {},           # ip -> {device, expires, added}  -- device-credential
    "pending": {},          # ip -> 过期时刻；被挡下的疑似同设备另一出口
    "hits": {},             # ip -> {n, first, last, paths, ua, denied}
    # ★ 2026-10-09：自动拉黑的扫描器。**独立于 mode** —— mode=off 的语义是
    # "不做人工的准入控制"，不是"欢迎扫描器"，两件事分开。
    # autoblock 里的地址在任何 mode 下都被 check() 挡下。
    "autoblock": {},        # ip -> {first, last, hits, ua, reason}
    "since": time.time(),
}
# ★ 用文件 mtime 做跨进程同步，而不是 `_loaded` 布尔量。
#
# 服务器跑**两个 uvicorn**（v4 / v6）。原来 `_load()` 只跑一次，于是
# 「进程 A 发的租约 / 加的白名单，进程 B 看不见」—— 而客户端走哪个协议栈是
# 随机分流的，症状就是「同一台设备有时放行、有时 403」，极难查。
# accounts.py 一直是 mtime 感知的，这里补齐。
_mtime = None
_hits_since_save = 0
SAVE_EVERY = 25             # writes are cheap but not free; batch them


# ------------------------------------------------------------------ address

def _in(ip_str: str, nets) -> bool:
    """Membership test against already-parsed networks."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for net in nets:
        if ip.version == net.version and ip in net:
            return True
    return False


# Only our own cloudflared talks to uvicorn over loopback, so only a loopback
# peer can be a proxy whose forwarding headers mean anything.
TRUSTED_PROXY_NETS = tuple(ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128"))


def client_ip(request) -> str:
    """The real client address -- and never one the client got to choose.

    A forwarding header is believed only when the TCP peer is loopback, i.e.
    our own cloudflared.  Anyone who can reach the port directly can put
    whatever they likes in X-Forwarded-For or CF-Connecting-IP; Cloudflare's
    own documentation and a published HestiaCP advisory both note that
    CF-Connecting-IP is forgeable and only meaningful when the request provably
    arrived through Cloudflare.  A whitelist that a hand-written header can
    walk around is not a whitelist, so when the peer is anything else, the peer
    wins -- it is the one value a client cannot invent.
    """
    peer = getattr(getattr(request, "client", None), "host", "") or ""
    if _in(peer, TRUSTED_PROXY_NETS):
        for h in PROXY_HEADERS:
            v = request.headers.get(h)
            if v:
                return v.split(",")[0].strip()
    return peer


def _net(pattern: str):
    """Parse one list entry into a network, or None if it is not usable."""
    pattern = (pattern or "").strip()
    if not pattern:
        return None
    try:
        return ipaddress.ip_network(pattern, strict=False)
    except ValueError:
        return None


def _match(ip_str: str, patterns) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for p in patterns:
        net = _net(p)
        if net and net.version == ip.version and ip in net:
            return True
    return False


def is_always_allowed(ip_str: str) -> bool:
    return _in(ip_str, ALWAYS_ALLOW)


# ------------------------------------------------------------------- state

def _load(force: bool = False):
    """按 mtime 重读。force=True 时无条件读（改状态之前用）。"""
    global _mtime
    try:
        mt = os.path.getmtime(STATE_FILE)
    except OSError:
        mt = None                       # 文件还没建过
    if not force and mt is not None and mt == _mtime:
        return
    if mt is not None:
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            for k in ("mode", "block", "allow", "hits", "leases", "pending",
                      "autoblock"):
                if k in data:
                    _state[k] = data[k]
            if _state.get("mode") not in MODES:
                _state["mode"] = "off"
            if not isinstance(_state.get("leases"), dict):
                _state["leases"] = {}
            if not isinstance(_state.get("pending"), dict):
                _state["pending"] = {}
            _state["since"] = data.get("since", _state["since"])
        except (OSError, ValueError):
            pass
    _mtime = mt


def _save():
    global _mtime
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
        try:
            _mtime = os.path.getmtime(STATE_FILE)
        except OSError:
            _mtime = None
    except OSError as e:
        print(f"[ip] 保存失败: {e}", flush=True)


def snapshot() -> dict:
    with _lock:
        _load()
        return json.loads(json.dumps(_state, ensure_ascii=False))


# ------------------------------------------------------------------- logic

def _scanner_verdict(request, path):
    """非人类就返回一个 403 Response，否则 None。

    用户 2026-10-09 要求：「把 IP 访问加一个拦截非人类的限制」。
    范围选定为「只拦扫描器」—— 不含脚本工具，见下面刻意排除的那几条。

    判据两条，命中任一即拦，并记进 _state["autoblock"]：
      1. UA 命中已知扫描器特征 —— LeakIX / Shodan / Censys / nmap /
         masscan / zgrab / nuclei / sqlmap / nikto / SecurityTrails …
      2. 请求了漏洞探测路径 —— /wp-admin、/.env、/phpmyadmin、/cgi-bin、
         *.php 之类。任何玩家、任何好奇的访客都不会碰这些路径。

    为什么这个范围是安全的（也就是**刻意排除**了什么）：
      * 游戏客户端发的是 "UnityPlayer/2019.4.20f1 (UnityWebRequest/1.0,
        libcurl/7.52.0-DEV)" —— 不含任何扫描器特征
      * 玩家浏览器是常规 Mozilla UA
      * **curl / python-urllib / wget / okhttp 一律不参与判定**。那是工具
        不是扫描器，本机调试和运维都靠它们，拦了会把自己锁在外面 ——
        /__admin 的验证脚本走的就是 python-urllib
      * ALWAYS_ALLOW（loopback / RFC1918）直接放行，保命通道
      * /__admin 有独立 guard，而且那是**解除误拦的入口**，不能在这里挡

    判定失败时的方向是「放行」：宁可漏一个扫描器，不可误伤一个玩家。
    """
    ip = client_ip(request)
    if not ip or is_always_allowed(ip) or path.startswith("/__admin"):
        return None

    ua = request.headers.get("user-agent") or ""
    low = ua.lower()
    reason = ""
    for frag, name in _SCANNER_UA:
        if frag in low:
            reason = name
            break
    if not reason and is_scanner_path(path):
        reason = "探测路径 %s" % path[:48]
    if not reason:
        return None

    now = time.time()
    with _lock:
        _load(force=True)               # ★ 要写，先拿最新的
        rec = _state["autoblock"].setdefault(
            ip, {"first": now, "hits": 0, "ua": ua[:120]})
        rec["last"] = now
        rec["hits"] = rec.get("hits", 0) + 1
        rec["reason"] = reason
        _save()
    print(f"[ip] 拦截非人类 {ip}  {request.method} {path[:60]}  ({reason})",
          flush=True)
    return deny(request, ip, "scanner")


def check(request, path: str):
    """Decide whether to serve this request. None = allow, Response = deny.

    ★ 2026-10-05 用户要求：**把 IP 拦截整套关掉** —— 白名单、黑名单、密码门
      全部不再生效，任何地址都能连。上面那些实现（gate / allow / block /
      lease / hits）代码都还在，只是不再被调用；要恢复就把紧跟的
      `return None` 删掉即可。

    ★ 2026-10-09 新增：**自动拦截扫描器**。这一条**独立于上面的开关** ——
      mode=off 的语义是「不做人工的准入控制」，不是「欢迎扫描器」，两件事
      分开。判据见 _scanner_verdict()，它只认扫描器，不碰游戏客户端、
      浏览器和工具脚本。
    """
    verdict = _scanner_verdict(request, path)
    if verdict is not None:
        return verdict
    return None

    ip = client_ip(request)
    if not ip:
        return None
    # /__admin has its own guard; letting this module 403 it could lock you out
    # of the very interface you would use to undo a bad rule.
    if path.startswith("/__admin"):
        return None
    # Parrot 的设备握手必须能走到 handler，因为它要自己把关：
    #   /api/v1/register  来源地址过了密码门才发凭证（is_permitted）
    #   /api/v1/device    验签通过才给来源地址发租约
    # 放行这两个不等于授权 —— 没通过时 handler 既不发凭证也不续租，随后的
    # /api 和 /v1/list 照旧被这里挡住。
    if path.startswith("/api/v1/"):
        return None
    if is_always_allowed(ip):
        return None

    mode = "off"
    denied = False
    unknown = False
    with _lock:
        _load()
        mode = _state["mode"]
        if mode == "blacklist":
            denied = _match(ip, _state["block"])
        elif mode == "whitelist":
            # Block is tested first: a banned address stays banned even if
            # something later adds it to the allow list by mistake.
            denied = _match(ip, _state["block"])
            if not denied:
                # A device-credential lease counts as known. This is what
                # survives a network change: the phone's address moves, its
                # client credential does not.
                _leases_gc_locked()
                leased = (_state["leases"].get(_lease_key(ip)) or {}).get(
                    "expires", 0) > time.time()
                unknown = not leased and not _match(ip, _state["allow"])
        # mode "off" (and anything unrecognised) falls through to allow

    # Deliberately outside the lock: gate() writes to the lists, and those
    # writers take this same lock, which does not re-enter.
    if unknown:
        # 游戏资源请求被挡下时记一笔：这很可能是**同一台设备的另一个协议栈出口**
        # （Unity 走 IPv4、Java 走 IPv6，实测同一次冷启动里两条都在用）。
        # 它没有身份可验，所以先存着，等 /api/v1/device 验签通过时一起认领。
        # 只记 game 类，扫描器/浏览器的探测不进池子。
        if classify(path) == "game":
            note_pending(ip)
        return gate(request, ip)

    if denied:
        with _lock:
            rec = _state["hits"].setdefault(ip, _blank(ip))
            rec["denied"] = rec.get("denied", 0) + 1
            rec["last"] = time.time()
        print(f"[ip] 拒绝 {ip}  {request.method} {path} (mode={mode})", flush=True)
        return deny(request, ip, "blacklisted" if mode == "blacklist" else "blocked")
    return None


def _blank(ip):
    now = time.time()
    return {"n": 0, "first": now, "last": now, "paths": {}, "ua": "",
            "uas": [], "ua_changes": 0, "denied": 0, "ip": ip,
            "game": 0, "site": 0, "web": 0}


def counts(rec) -> tuple:
    """(game, site, web) for a record, inferring from paths when absent.

    Records written before the three counters existed only have `paths`, so a
    plain lookup would show every one of them as "unknown" and keep them out of
    the bulk-block list forever. Recomputing from the stored path histogram
    gives the same answer the original classify() would have produced.
    """
    if any(k in rec for k in ("game", "site", "web")):
        return rec.get("game", 0), rec.get("site", 0), rec.get("web", 0)
    g = s = w = 0
    for path, n in (rec.get("paths") or {}).items():
        # stored keys may be collapsed forms like "/v1/<blob>"
        probe = path.replace("<blob>", "x").replace("<md5>", "x")
        kind = classify(probe)
        if kind == "game":
            g += n
        elif kind == "web":
            w += n
        else:
            s += n
    return g, s, w


def kind_label(rec) -> str:
    """One-word verdict: is this address a player, a visitor, or a scanner?"""
    g, s, w = counts(rec)
    if g and not w:
        return "玩家"
    if g and w:
        return "玩家+扫描"
    if w and not g and not s:
        return "扫描器"
    if w:
        return "扫描为主"
    if s:
        return "访客"
    return "未知"


def blockable(rec, ip: str, blocked_patterns, local: bool) -> bool:
    """Is banning this address provably harmless?

    Only when it has never touched a game endpoint. An address that plays and
    also scans is left alone -- it might be a player whose client probed
    something, and guessing wrong means banning a real person.
    """
    if local:
        return False
    if blocked_patterns and _match(ip, blocked_patterns):
        return False
    g, _s, w = counts(rec)
    return w > 0 and g == 0


def note(request, path: str) -> None:
    """Record a served request. Cheap; called on the hot path."""
    global _hits_since_save
    ip = client_ip(request)
    if not ip:
        return
    with _lock:
        # ★ 2026-10-21 性能修复：这里原来每次请求都 _load(force=True)，
        #   实测 488 KB 的 ip_control.json 解析一次 35 ms —— 两个 uvicorn
        #   进程加起来每个请求多 70 ms，是「60ms 反馈」达不到的主因之一。
        #   改成和落盘同频（每 SAVE_EVERY 次）才强制合并，其余走 mtime 检查
        #   （0.59 ms）。代价是跨进程的 hits 计数最多滞后 SAVE_EVERY 次，
        #   对统计页无影响。
        if _hits_since_save + 1 >= SAVE_EVERY:
            _load(force=True)           # 写之前先合并别的进程的改动
        else:
            _load()
        rec = _state["hits"].setdefault(ip, _blank(ip))
        rec["n"] = rec.get("n", 0) + 1
        rec["last"] = time.time()
        ua = request.headers.get("user-agent") or ""
        if ua:
            # Keep the latest UA rather than the first. A household behind one
            # NAT address can be a phone one minute and a PC the next, and
            # pinning the first sighting would hide that entirely. The distinct
            # count is kept so "one address, four clients" is visible too.
            if rec.get("ua") and rec["ua"] != ua[:120]:
                seen = rec.setdefault("uas", [])
                if rec["ua"] not in seen:
                    seen.append(rec["ua"])
                    if len(seen) > 6:
                        del seen[:-6]
                rec["ua_changes"] = rec.get("ua_changes", 0) + 1
            rec["ua"] = ua[:120]
        key = _path_key(path)
        paths = rec.setdefault("paths", {})
        paths[key] = paths.get(key, 0) + 1
        if len(paths) > 40:                     # keep the record bounded
            for k in sorted(paths, key=paths.get)[:10]:
                paths.pop(k, None)
        kind = classify(path)
        rec[kind] = rec.get(kind, 0) + 1
        _hits_since_save += 1
        if _hits_since_save >= SAVE_EVERY:
            _hits_since_save = 0
            _save()


def _path_key(path: str) -> str:
    """Collapse the variable parts so the per-IP path table stays readable."""
    if path.startswith("/v1/") and "/list/" not in path and "/database/" not in path:
        return "/v1/<blob>"
    if path.startswith("/assets/"):
        return "/assets/<md5>"
    return path


# Three kinds of traffic, kept apart because they mean different things:
#   game    -- the client talking to the game server; only real players produce it
#   site    -- the landing page, notices, the APK; a human decided to look
#   web     -- anything else, which in practice is automated probing
# The distinction is what makes "block this" a safe button: a pure web address
# has never once called a game endpoint, so banning it cannot hurt a player.
GAME_PREFIXES = (
    "/api", "/login", "/setting", "/checkInterruptedData",
    "/removeInterruptedData", "/v1/", "/tr/",
)
SITE_PREFIXES = (
    "/", "/page/", "/apk", "/assets", "/notice.png", "/favicon.ico", "/__perf",
)


def classify(path: str) -> str:
    if is_scanner_path(path):
        return "web"
    if path.startswith(GAME_PREFIXES):
        return "game"
    return "site"


SCANNER_RE = None


def is_scanner_path(path: str) -> bool:
    """Paths no player and no curious visitor would ever request."""
    global SCANNER_RE
    if SCANNER_RE is None:
        import re as _re
        SCANNER_RE = _re.compile(
            r"(wp-|wordpress|xmlrpc|phpmyadmin|\.env|\.git|shell|eval|"
            r"proxy_subdomain|login\.action|setup\.cgi|vendor/|cgi-bin|"
            r"\.php|\.asp|\.jsp|\.cgi|boaform|HNAP|solr|actuator)",
            _re.I,
        )
    return bool(SCANNER_RE.search(path))


# ------------------------------------------------------- device identification
#
# There is no "device name" field anywhere in the protocol -- the client only
# ever sends the token the server minted for it (ag2-local-*), which identifies
# nobody. What CAN be recovered is the shape of the thing connecting:
#
#   * the User-Agent carries the platform and, on Android, the exact model
#     ("Android 13; 23078RKD5C" == the Redmi test unit)
#   * UnityPlayer/2019.4.20f1 marks the game client specifically
#   * reverse DNS names LAN machines outright (DESKTOP-8DSIIMK.lan) and usually
#     reveals the hosting provider behind a scan
#   * some scanners advertise themselves in the UA (l9scan/leakix, DomainMonitor)
#
# So "device name" here means a best-effort label built from those signals, with
# the raw values kept alongside so nothing is hidden behind a guess.

# Android UAs vary: some put the model straight after the version, others insert
# a locale first ("Android 13; zh-cn; 23078RKD5C Build/..."). Both must match.
_UA_MODEL = re.compile(
    r"Android [\d.]+;\s*(?:[a-zA-Z][a-zA-Z-]{1,7};\s*)?([^;)]+?)(?:\s+Build/|\))"
)
_UA_ANDROID_VER = re.compile(r"Android ([\d.]+)")

# UA fragments that mean "this is not a player".
_SCANNER_UA = (
    ("l9scan", "LeakIX 扫描器"),
    ("leakix", "LeakIX 扫描器"),
    ("domainmonitor", "域名监控"),
    ("nmap", "nmap"),
    ("masscan", "masscan"),
    ("zgrab", "zgrab"),
    ("nuclei", "nuclei"),
    ("sqlmap", "sqlmap"),
    ("nikto", "nikto"),
    ("censys", "Censys"),
    ("shodan", "Shodan"),
    ("internetmeasurement", "互联网测量"),
    ("expanse", "Palo Alto Expanse"),
    ("paloalto", "Palo Alto"),
    ("netsystemsresearch", "NetSystems"),
    ("bitdiscovery", "BitDiscovery"),
    ("securitytrails", "SecurityTrails"),
)

# Scripts, i.e. the server operator or another tool rather than a person.
_SCRIPT_UA = ("python-urllib", "python-httpx", "curl/", "wget/", "go-http-client",
              "java/", "okhttp", "powershell", "libwww-perl", "axios")


def device_label(ua: str) -> str:
    """Short human label for a User-Agent."""
    if not ua:
        return "（无 UA）"
    low = ua.lower()
    for frag, name in _SCANNER_UA:
        if frag in low:
            return name
    if "unityplayer" in low or "unitywebrequest" in low:
        m = _UA_MODEL.search(ua)
        if m:
            return f"游戏客户端 · {m.group(1)}"
        return "游戏客户端"
    if "android" in low:
        m = _UA_MODEL.search(ua)
        ver = _UA_ANDROID_VER.search(ua)
        bits = ["Android"]
        if ver:
            bits.append(ver.group(1))
        if m:
            bits.append(m.group(1))
        return "手机 · " + " ".join(bits)
    for frag in _SCRIPT_UA:
        if frag in low:
            return "脚本/工具"
    if "iphone" in low or "ipad" in low or "ios" in low:
        return "手机 · iOS"

    # Identify the browser before the OS: "Edge on Windows" is more useful than
    # "PC · Windows", and every mainstream browser UA has a real-looking OS in it.
    browser = ""
    for frag, name in (("edg/", "Edge"), ("opr/", "Opera"), ("firefox", "Firefox"),
                       ("chrome", "Chrome"), ("safari", "Safari")):
        if frag in low:
            browser = name
            break
    os_name = ""
    if "windows" in low:
        os_name = "Windows"
    elif "macintosh" in low or "mac os" in low:
        os_name = "macOS"
    elif "linux" in low:
        os_name = "Linux"
    if browser and os_name:
        return f"浏览器 · {browser} ({os_name})"
    if browser:
        return f"浏览器 · {browser}"
    if os_name:
        return f"PC · {os_name}"
    return ua[:28]


def is_scanner_ua(ua: str) -> bool:
    low = (ua or "").lower()
    return any(f in low for f, _ in _SCANNER_UA)


# Chrome 的 User-Agent Reduction 把机型字段替换成单个 "K"（值来自
# "Android <ver>; K)"），部分 WebView 则填 "wv"、桌面 UA 填 "zh-cn" 这类语言标记。
# 它们在正则眼里都是合法捕获，直接显示就成了「设备型号: K」—— 实测
# 49.229.201.240 的型号列就是这么冒出个 "K" 来的。
_NOT_A_MODEL = {"k", "wv", "n", "a", "u", "zh-cn", "en-us", "en", "zh"}


def device_models(rec) -> list:
    """这台地址暴露过的设备型号，去重保序。

    必须把 `ua` 和 `uas` 一起看：`ua` 只留最后一次见到的，而同一台手机常有两种
    UA —— 游戏走 UnityPlayer（字符串里根本没有型号），内置浏览器走 Mozilla
    （型号在 "Android 15; NX789J Build/" 里）。实测 223.24.201.70 的 ua 就是裸
    "UnityPlayer/2019.4.20f1 (...)"，型号只存在于 uas 里；只看 ua 会把它显示成
    「型号未知」，而它其实是一台 I2219。

    只从 UA 里抠，不做任何推断 —— 抠不到就返回空表，由调用方显示「未知」。
    """
    out = []
    seen = set()
    for ua in [rec.get("ua") or ""] + list(rec.get("uas") or []):
        if not ua or ua in seen:
            continue
        seen.add(ua)
        m = _UA_MODEL.search(ua)
        if not m:
            continue
        v = m.group(1).strip()
        if len(v) < 2 or v.lower() in _NOT_A_MODEL:
            continue
        if v not in out:
            out.append(v)
    return out


def label_for(ip: str, ua: str) -> str:
    """Best-effort label for one address, for display in the admin view.

    Deliberately takes plain values rather than a Request: this does a reverse
    DNS lookup on a miss, which must never happen on the request path. Only the
    admin endpoints call it, where a few hundred milliseconds is fine.
    """
    base = device_label(ua)
    name = _ptr_cached(ip)
    if not name:
        return base
    short = name.split(".")[0]
    if not short or short == ip:
        return base
    # A scanner's PTR ("a46db02ec6.scan.leakix.org") is far more informative than
    # its UA, so prefer it; for a LAN host the hostname is the whole point.
    if is_scanner_ua(ua) or name.endswith(".lan") or short.upper().startswith("DESKTOP"):
        return f"{base} · {short}"
    return base


_ptr_cache = {}
_ptr_budget = {"left": 0}


def reset_ptr_budget(n: int = 0) -> None:
    """Allow at most n reverse-DNS lookups for the next render. 0 disables them.

    Defaults to off: gethostbyaddr ignores socket.setdefaulttimeout on Windows
    and can block for many seconds per address, which turned a simple page into
    a 30-second wait. The payoff -- a hostname for the handful of addresses that
    even have a PTR -- is not worth it. Ask for it explicitly with ?ptr=1 when
    you actually need it.
    """
    _ptr_budget["left"] = n


def _ptr_cached(ip: str) -> str:
    if ip in _ptr_cache:
        return _ptr_cache[ip]
    if _ptr_budget["left"] <= 0:
        return ""
    _ptr_budget["left"] -= 1
    # A worker thread with its own timeout, because gethostbyaddr ignores
    # socket.setdefaulttimeout on Windows. shutdown(wait=False) matters: with a
    # plain `with` block, exiting would join the stuck thread and we would wait
    # for the very call we just timed out on.
    import concurrent.futures
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        name = ex.submit(lambda: __import__("socket").gethostbyaddr(ip)[0]
                         ).result(timeout=1.0)
    except Exception:
        name = ""
    finally:
        ex.shutdown(wait=False)
    _ptr_cache[ip] = name
    return name


# ------------------------------------------------------------- list editing

def _add(key, value):
    net = _net(value)
    if not net:
        return False, f"无法解析: {value!r}（需要 IP 或 CIDR，如 1.2.3.4 或 1.2.3.0/24）"
    with _lock:
        _load(force=True)               # ★ 白名单是跨进程共享的，先合并
        if str(net) not in _state[key]:
            _state[key].append(str(net))
            _save()
    return True, str(net)


def _remove(key, value):
    net = _net(value)
    target = str(net) if net else value
    with _lock:
        _load(force=True)               # ★ 同上
        before = len(_state[key])
        _state[key] = [x for x in _state[key] if x != target]
        changed = len(_state[key]) != before
        if changed:
            _save()
    return changed, target


def block_add(value):
    return _add("block", value)


def block_remove(value):
    return _remove("block", value)


def allow_add(value):
    return _add("allow", value)


def allow_remove(value):
    return _remove("allow", value)


# ------------------------------------------------- device-credential leases
#
# 一张租约 = 「这个地址上出现过一台拿得出有效签名的设备」。
# 和 allow 的区别：allow 是人手工/密码门加的，永久；租约是设备每次冷启动
# 自己续的，会过期。放行判定里两者取或。
#
# 为什么需要它：设备凭证只挂在 /api/v1/device 这一个请求上（带
# x-parrot-device-id + HMAC 签名），而真正干活的接口都不带 --
#     /v1/list/16/416   UA 是 UnityPlayer/2019.4.20f1，没有机型也没有签名
#     /api              只有 UA
# 手机换网络后 IP 变了，这两个只能靠 IP 认；验签通过时把当时的来源地址记成
# 租约，正好把它们一起覆盖上。

LEASE_TTL = 30 * 24 * 3600          # 30 天；设备每次冷启动都会来续一次


def _leases_gc_locked():
    """丢掉过期的。调用方必须已经持有 _lock。"""
    now = time.time()
    dead = [k for k, v in _state["leases"].items()
            if not isinstance(v, dict) or v.get("expires", 0) <= now]
    for k in dead:
        del _state["leases"][k]
    return bool(dead)


def _lease_key(ip_str: str):
    """和 allow/block 一样统一存成 CIDR 形式（1.2.3.4 -> 1.2.3.4/32）。"""
    return str(_net(ip_str) or "") or ""


def lease_add(ip_str, device_id="", ttl=None):
    """给这个地址挂一张租约（已存在就续期）。"""
    key = _lease_key(ip_str)
    if not key:
        return False, f"无法解析: {ip_str!r}"
    now = time.time()
    with _lock:
        _load(force=True)               # ★ 租约必须跨进程可见，先合并
        _leases_gc_locked()
        old = _state["leases"].get(key) or {}
        _state["leases"][key] = {
            "device": device_id or old.get("device") or "",
            "added": old.get("added", now),
            "expires": now + (ttl if ttl is not None else LEASE_TTL),
        }
        _save()
    return True, key


def lease_del(ip_str):
    key = _lease_key(ip_str)
    with _lock:
        _load()
        changed = _state["leases"].pop(key, None) is not None
        if changed:
            _save()
    return changed, key


def lease_active(ip_str) -> bool:
    """这个地址有未过期的租约吗。"""
    key = _lease_key(ip_str)
    if not key:
        return False
    with _lock:
        _load()
        _leases_gc_locked()
        rec = _state["leases"].get(key)
        return bool(rec) and rec.get("expires", 0) > time.time()


def leases() -> dict:
    with _lock:
        _load()
        _leases_gc_locked()
        return json.loads(json.dumps(_state["leases"], ensure_ascii=False))


# ------------------------------------------------- 租约 -> 设备（跨进程读）
#
# 为什么不直接用 _state["leases"]：那是**本进程**的内存副本，而服务器跑两个
# uvicorn（v4/v6 各一个）。验签在哪个进程发生不确定，租约就可能写在另一个
# 进程里 —— 而 _load() 是一次性加载，本进程一辈子看不见。
#
# 为什么不干脆把 _load() 改成 mtime 感知：`hits` 是每请求都在累加的内存计数器，
# 反复从磁盘重读会把本进程或另一个进程未落盘的增量冲掉。leases 是低频写、
# 只在会话开始时续，单独缓存它代价小得多。

_lease_read = {"t": 0.0, "mtime": None, "map": {}}
LEASE_READ_TTL = 5.0


def _leases_from_disk() -> dict:
    """{cidr: (device, expires)}，只含未过期且有 device 的。带 5 秒缓存。

    ★ 2026-11-14：值从 device 改成 (device, expires)。lease_device 需要按
      续约时间挑「最近在线的那台」，同 /64 下的历史设备才不会把判定搅乱。
    """
    now = time.time()
    try:
        mt = os.path.getmtime(STATE_FILE)
    except OSError:
        return {}
    c = _lease_read
    if mt == c["mtime"] and (now - c["t"]) < LEASE_READ_TTL:
        return c["map"]
    out = {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        exp = time.time()
        for k, v in (data.get("leases") or {}).items():
            if isinstance(v, dict) and v.get("expires", 0) > exp and v.get("device"):
                out[k] = (v["device"], v.get("expires", 0))
    except (OSError, ValueError):
        return c["map"] or {}
    c.update(t=now, mtime=mt, map=out)
    return out


def lease_device(ip_str: str, v6_prefix: int = 64) -> str:
    """这个地址的租约指向哪台设备。"" = 没有 / 判不出来。

    先精确匹配（/32 或 /128）。**IPv6 允许退一级到 /64** —— 手机每次联网换隐私
    地址（实测 2409:8924:480a:... -> 2409:8924:4873:...），但 /64 是运营商分给
    这个用户的。IPv4 **不退到 /24** —— 那可能是整片 ISP 池，退级等于乱认。

    同一个 /64 上挂着两台以上设备时返回 ""：判不出来就不猜，调用方会退回
    「按 UA 机型解析」那条路。

    ★ 这不是「相信 IP」。租约只在 /api/v1/device 验签通过时才发
    （main.py 里 lease_add），它证明的是「最近在这条链路上有人持着我们发过的
    token」。而且 main.py 那边还要过一道机型闸门（见 accounts.resolve）。
    """
    if not ip_str:
        return ""
    table = _leases_from_disk()
    if not table:
        return ""

    key = _lease_key(ip_str)
    if key and key in table:
        item = table[key]
        return item[0] if isinstance(item, tuple) else item

    # IPv6：退一级到 /64 找
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return ""
    if ip.version != 6:
        return ""
    try:
        net = ipaddress.ip_network("%s/%d" % (ip_str, v6_prefix), strict=False)
    except ValueError:
        return ""
    # ★ 2026-11-14：同一 /64 下往往挂着一串历史隐私地址（实测云手机的
    #   /64 里有 3 个设备凭证）。原来「多台设备一律返回 ""」，导致按设备
    #   凭证独立存档的功能永远走不通。改成取**最近续约的那台** —— 只有当前
    #   在线的设备会调 /api/v1/device 续租约，历史设备不会。
    hits = {}
    for cidr, item in table.items():
        dev = item[0] if isinstance(item, tuple) else item
        exp = item[1] if isinstance(item, tuple) else 0
        try:
            if ipaddress.ip_network(cidr, strict=False).subnet_of(net):
                if exp > hits.get(dev, 0):
                    hits[dev] = exp
        except (ValueError, TypeError):
            continue
    if not hits:
        return ""
    if len(hits) == 1:
        return next(iter(hits))
    return max(hits.items(), key=lambda kv: kv[1])[0]


# -------------------------------------------------- pending (unclaimed) peers
#
# 双栈手机在**同一次启动**里会从两个协议栈出口发请求（实测 2026-10-04）：
#
#   21:06:58  POST /api/v1/device   240e:478:...      Java/OkHttp  -> IPv6
#   21:07:00  GET  /v1/list/16/0    49.93.123.175     Unity/UnityWebRequest -> IPv4
#
# 而设备凭证只挂在 /api/v1/device 上，于是租约只续了 IPv6 那一条 ——
# Unity 那条 IPv4 网络层服务端**从来没见过**，永远续不到，它就被白名单挡住
# （日志里 `GET /v1/list/16/0 -> 403`），游戏停在取 DB 那一步。
#
# 解法：把「白名单挡下的、游戏资源类的」来源地址先放进待认领池；等设备凭证
# 验签通过时，把同一时间窗内的这些地址一起认领成租约。窗口很短（默认 180 秒），
# 且只有正在启动的设备会触发验签，所以蹭用的机会窗口很小。

PENDING_TTL = 180.0         # 秒；一次冷启动里两个出口的间隔通常只有几秒


def _pending_gc_locked():
    now = time.time()
    dead = [k for k, v in _state["pending"].items() if v <= now]
    for k in dead:
        del _state["pending"][k]


def note_pending(ip_str: str) -> None:
    """记下一个「被挡下的、疑似同一设备的另一个出口」。"""
    key = _lease_key(ip_str)
    if not key:
        return
    with _lock:
        _load()
        _pending_gc_locked()
        _state["pending"][key] = time.time() + PENDING_TTL
        # 落盘：只有被挡下的 game 类请求会走到这里（新设备冷启动那几次），
        # 扫描器的路径不属 game，所以不会因为被刷而频繁写盘。
        _save()


def claim_pending(device_id: str, ttl=None) -> list:
    """设备凭证验签通过时调用：把待认领池里的地址全部变成租约。

    返回被认领的地址列表（给日志用）。
    """
    now = time.time()
    claimed = []
    key = ""
    with _lock:
        _load()
        _pending_gc_locked()
        for k, exp in list(_state["pending"].items()):
            if exp <= now:
                continue
            holder = _state["leases"].get(k) or {}
            _state["leases"][k] = {
                "device": device_id or holder.get("device") or "",
                "added": holder.get("added", now),
                "expires": now + (ttl if ttl is not None else LEASE_TTL),
            }
            claimed.append(k)
            del _state["pending"][k]
        if claimed:
            _save()
    return claimed


def pending() -> dict:
    with _lock:
        _load()
        _pending_gc_locked()
        return json.loads(json.dumps(_state["pending"], ensure_ascii=False))


def is_permitted(ip_str: str) -> bool:
    """这个地址够不够格领一张设备凭证 —— 也就是「它过了密码门」。

    和 check() 不同，这里不碰 gate()，只回答一个纯地址问题，给
    /api/v1/register 的 handler 用（它必须自己把关，因为 /api/v1/* 在
    check() 里是豁免的，见那里的注释）。

    ★ mode=off 时必须放行
    --------------------
    「过密码门」这个概念只在 whitelist/blacklist 下成立 —— 那是 gate() 用来
    把新地址收进 allow 的机制，而 mode=off 时 check() 根本不调 gate()。
    所以 off 模式下还拿 allow/leases 判注册，就成了一票否决：

        2026-10-05 关闭拦截（mode=off，allow 被清空）
        2026-10-09 实测：5 个真实地址累计 2672 次 403，全是
                   POST /api/v1/register，日志刷 "[dev] 拒绝注册 …（该地址
                   还没过密码门）"。这些设备能玩游戏（/api、/v1/* 照常），
                   但永远拿不到自己那份设备凭证。
    """
    if not ip_str:
        return False
    if is_always_allowed(ip_str):
        return True
    key = _lease_key(ip_str)
    with _lock:
        _load()
        if _state["mode"] == "off":
            return True
        if _match(ip_str, _state["allow"]):
            return True
        _leases_gc_locked()
        rec = _state["leases"].get(key)
        return bool(rec) and rec.get("expires", 0) > time.time()


def set_mode(mode):
    if mode not in MODES:
        return False, f"模式必须是 {MODES} 之一"
    with _lock:
        _load()
        _state["mode"] = mode
        _save()
    return True, mode


def set_mode_temp(mode, seconds):
    """Switch mode for a while, then revert -- for "let me test this" windows."""
    # Snapshot BEFORE switching.  This used to read a "mode_before_temp" key
    # that nothing ever wrote, so a temporary switch always reverted to "off"
    # instead of to whatever the mode actually was.
    prev = snapshot().get("mode", "off")
    ok, msg = set_mode(mode)
    if not ok:
        return ok, msg

    def revert():
        time.sleep(seconds)
        set_mode(prev)
        print(f"[ip] 临时模式 {mode} 已结束，恢复 {prev}", flush=True)

    threading.Thread(target=revert, daemon=True).start()
    return True, f"{mode}（{seconds} 秒后恢复）"


def forget(ip: str = ""):
    """Drop observation records; empty means all of them."""
    with _lock:
        _load()
        if ip:
            _state["hits"].pop(ip, None)
        else:
            _state["hits"] = {}
        _save()
    return True


def hits_sorted(min_count=1):
    s = snapshot()
    rows = [(ip, r) for ip, r in s["hits"].items() if r.get("n", 0) >= min_count]
    rows.sort(key=lambda kv: -kv[1].get("n", 0))
    return rows, s


# ---------------------------------------------------------- 自动拉黑（扫描器）
#
# 由 _scanner_verdict() 在请求路径上调用，判定命中即写入。独立于 mode：
# 即使 mode=off（全局不做准入控制），这里记下的地址照样被挡。

def autoblock_list() -> list:
    """扫描器黑名单，最近命中的排前面。"""
    with _lock:
        _load()
        rows = [dict(rec, ip=ip) for ip, rec in _state["autoblock"].items()]
    rows.sort(key=lambda r: -r.get("last", 0))
    return rows


def autoblock_clear(ip: str = "") -> int:
    """解除自动拉黑。ip 为空表示全部清掉，返回清掉的条数。"""
    with _lock:
        _load()
        if ip:
            gone = 1 if _state["autoblock"].pop(ip, None) is not None else 0
        else:
            gone = len(_state["autoblock"])
            _state["autoblock"] = {}
        _save()
    return gone


def autoblock_has(ip_str: str) -> bool:
    if not ip_str:
        return False
    with _lock:
        _load()
        return ip_str in _state["autoblock"]
