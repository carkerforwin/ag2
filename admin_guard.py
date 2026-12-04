"""Keep the /__admin/* surface private once the server is reachable publicly.

Why this is not just "check the client IP"
------------------------------------------
cloudflared runs on this same machine and forwards to 127.0.0.1, so every
request that arrives through the tunnel also looks like loopback. Trusting
`request.client.host` would therefore let the entire internet write the save
through POST /__admin/state/{key}.

The distinguishing fact is the forwarded-header set: Cloudflare always adds
`cf-connecting-ip` and `x-forwarded-for`, and a direct LAN call never has them.
So a request is treated as local only when it is both loopback/private *and*
un-proxied.

Two ways in:
  * local, un-proxied  -> allowed (your own machine, the test scripts)
  * AG2_ADMIN_TOKEN set and presented -> allowed from anywhere

Set AG2_ADMIN_TOKEN in the environment to enable remote admin. With it unset
there is no remote path at all, which is the safe default.
"""
import ipaddress
import os

from fastapi.responses import JSONResponse

LOCAL_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128",
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "fc00::/7", "fe80::/10",
))

# Reachable-from-anywhere admin. Read per call so it can change without a restart.
TOKEN_ENV = "AG2_ADMIN_TOKEN"
# Extra ranges to trust, comma separated, for addresses that are not RFC1918 --
# e.g. this machine's own public IPv6 prefix, which is not "private" by any
# standard definition but is still only reachable by this machine (external
# inbound IPv6 is dropped upstream, measured 2026-10-02).
EXTRA_ENV = "AG2_ADMIN_IPS"

# Headers any reverse proxy adds. Their presence means the request travelled
# over the network even if the TCP peer is loopback.
PROXY_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-real-ip")


def admin_token() -> str:
    """Read per call so the token can be changed without a restart."""
    return (os.environ.get(TOKEN_ENV) or "").strip()


def extra_nets():
    """Ranges from AG2_ADMIN_IPS; bad entries are skipped, not fatal."""
    out = []
    for chunk in (os.environ.get(EXTRA_ENV) or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            out.append(ipaddress.ip_network(chunk, strict=False))
        except ValueError:
            print(f"[GUARD] 忽略无法解析的 {EXTRA_ENV} 条目: {chunk!r}", flush=True)
    return tuple(out)


def _peer_ip(request):
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") or ""
    if not host:
        return None
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def is_local_direct(request) -> bool:
    """True for an un-proxied call from loopback, the LAN, or an extra range."""
    for h in PROXY_HEADERS:
        if request.headers.get(h):
            return False
    ip = _peer_ip(request)
    if ip is None:
        return False
    for net in LOCAL_NETS + extra_nets():
        if ip.version == net.version and ip in net:
            return True
    return False


def presented_token(request) -> str:
    t = request.headers.get("x-ag2-admin") or ""
    if t:
        return t.strip()
    q = request.query_params.get("t")
    return (q or "").strip()


def check(request, path: str):
    """Return a response to deny this request, or None to let it through."""
    if not path.startswith("/__admin"):
        return None

    if is_local_direct(request):
        return None

    want = admin_token()
    got = presented_token(request)
    if want and got and got == want:
        return None

    peer = getattr(getattr(request, "client", None), "host", "?")
    why = "bad or missing token" if want else f"no {TOKEN_ENV} configured"
    print(f"[GUARD] blocked {request.method} {path} from {peer} ({why})", flush=True)
    return JSONResponse(
        {"error": "admin interface is local-only",
         "hint": (f"local calls (loopback/RFC1918) are allowed; to reach it from "
                  f"elsewhere set {TOKEN_ENV} and send it as X-AG2-Admin or ?t=, "
                  f"or add the source range to {EXTRA_ENV}"),
         "peer": peer},
        status_code=403,
    )
