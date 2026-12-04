# Start the AG2 server on IPv4 AND IPv6.
#
# Why two processes: uvicorn takes a single --host. On Linux, binding `::` gives
# a dual-stack socket (IPV6_V6ONLY defaults to 0) and serves both families. On
# Windows IPV6_V6ONLY defaults to 1, so `--host ::` serves IPv6 only -- measured:
# after binding `::` the IPv6 URL answered 200 while the LAN address stopped
# connecting entirely.
#
# Windows does permit 0.0.0.0:80 and [::]:80 to be held at the same time, so the
# fix is two uvicorn processes over the same app.
#
#   IPv4  0.0.0.0:80   -- the LAN clients and the current APK
#   IPv6  [::]:80      -- the public 240e:... address, for remote players
#
# ASCII-only on purpose: Windows PowerShell 5.1 reads BOM-less files as ANSI and
# non-ASCII here would corrupt parsing.

param(
    [int]$Port = 80,
    # NOTE: keep this file ASCII-only -- PowerShell 5.1 reads BOM-less files as
    # ANSI and non-ASCII here breaks the param block outright.
    #
    # $V6Addr / $V4Addr used to be hard-coded. The ISP re-delegated the prefix
    # (4a40:3925 -> 4a90:1d06) and DHCP moved the LAN address
    # (192.168.1.10 -> .47/.45), so the health checks at the bottom were
    # probing addresses that no longer exist and always timed out -- while the
    # server itself was perfectly fine. Worse, the /64 fed to AG2_ADMIN_IPS was
    # derived from the stale string, so admin pages over the public IPv6 got
    # rejected. Both are auto-detected now; pass them explicitly to override.
    [string]$V6Addr = "",
    [string]$V4Addr = ""
)

$ErrorActionPreference = "Continue"
$here = "D:\ag2severs"

# ---- auto-detect the addresses the health checks should use ----
# Public (global unicast) IPv6, preferring a stable one: RouterAdvertisement
# gives both a temporary (privacy, Random suffix) and a stable (Link suffix)
# address; the DHCPv6 one is the most stable of all.
if (-not $V6Addr) {
    $cand = Get-NetIPAddress -AddressFamily IPv6 -ErrorAction SilentlyContinue |
        Where-Object {
            $_.IPAddress -notmatch '^fe80' -and $_.IPAddress -notmatch '^::1' -and
            $_.AddressState -eq 'Preferred' -and $_.PrefixOrigin -ne 'WellKnown'
        }
    $pick = $cand | Where-Object { $_.SuffixOrigin -eq 'Dhcp' } | Select-Object -First 1
    if (-not $pick) { $pick = $cand | Where-Object { $_.SuffixOrigin -eq 'Link' } | Select-Object -First 1 }
    if (-not $pick) { $pick = $cand | Select-Object -First 1 }
    if ($pick) { $V6Addr = $pick.IPAddress }
    Write-Output "detected IPv6 = $V6Addr  (iface $($pick.InterfaceAlias))"
}

# LAN IPv4 to probe. Prefer the one the phone would use.
if (-not $V4Addr) {
    $c4 = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object {
            $_.IPAddress -notmatch '^127\.' -and $_.AddressState -eq 'Preferred' -and
            $_.PrefixOrigin -ne 'WellKnown'
        }
    $pick4 = $c4 | Where-Object { $_.InterfaceAlias -match 'WLAN|Wi-Fi|Wireless' } | Select-Object -First 1
    if (-not $pick4) { $pick4 = $c4 | Select-Object -First 1 }
    if ($pick4) { $V4Addr = $pick4.IPAddress }
    Write-Output "detected IPv4 = $V4Addr  (iface $($pick4.InterfaceAlias))"
}

# uv lives in Cherry's bin dir, which is NOT on the User/Machine PATH -- it is
# only injected into Cherry's own shell. So `Get-Command uv` resolves fine when
# run from inside Cherry (and during development) but returns nothing when the
# user double-clicks a .bat from Explorer. That made the server silently fail
# to start: Start-Process -FilePath $null throws, the listener never comes up,
# and the user only sees "port 80 not connecting".
# Resolve it explicitly, with Get-Command as a fallback.
$uv = Join-Path $env:USERPROFILE ".cherrystudio\bin\uv.exe"
if (-not (Test-Path $uv)) {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { $uv = $cmd.Source }
}
if (-not $uv -or -not (Test-Path $uv)) {
    Write-Output "!! uv not found (looked at $env:USERPROFILE\.cherrystudio\bin\uv.exe and PATH)"
    exit 1
}
Write-Output "uv = $uv"

# admin_guard trusts loopback and RFC1918 by default. This machine's own public
# IPv6 prefix is not "private" by definition, so without this the admin pages
# return 403 when reached at http://[240e:...]/ -- confusing, since that address
# only routes back here anyway (external inbound IPv6 is dropped upstream).
# Comma separated CIDRs; leave AG2_ADMIN_TOKEN unset to keep remote admin shut.
if (-not $env:AG2_ADMIN_IPS) {
    $prefix = ($V6Addr -split '/')[0]
    # trim the host part down to the /64 the ISP delegates
    $parts = $prefix -split ':'
    if ($parts.Count -ge 4) {
        $env:AG2_ADMIN_IPS = ($parts[0..3] -join ':') + '::/64'
    }
}
Write-Output "AG2_ADMIN_IPS = $env:AG2_ADMIN_IPS"

# Player accounts (accounts.py). Three modes:
#   off     resolve() is the identity function -- byte-for-byte the old behaviour
#   shadow  resolve and log the mapping, but keep using the old save key
#   on      take effect
# Ships as off so a deploy changes nothing; raise to shadow to watch the
# [acct] lines in the logs before committing. Both listeners share these.
# 2026-10-10: off -> shadow. Seven accounts were migrated from the existing
# saves (tools/account_migrate.py), and shadow logs the mapping each request
# would take while still writing to the old key. Watch the [acct] lines for a
# while, then raise to on.
if (-not $env:AG2_ACCOUNTS_MODE) { $env:AG2_ACCOUNTS_MODE = "on" }
Write-Output "AG2_ACCOUNTS_MODE = $env:AG2_ACCOUNTS_MODE"

# Remote admin for /__admin/*, which is otherwise local-only (see
# admin_guard.py for why the check cannot just be "is the peer loopback").
# Kept here so the token survives a restart instead of having to be exported
# by hand; presented as `?t=<token>` or the X-AG2-Admin header.
# Printed as a boolean on purpose -- this output ends up in logs.
if (-not $env:AG2_ADMIN_TOKEN) {
    $env:AG2_ADMIN_TOKEN = "CHANGE_ME_b0e70e8055464eb0"
}
Write-Output "AG2_ADMIN_TOKEN = $(if ($env:AG2_ADMIN_TOKEN) { '(set)' } else { '(unset)' })"

# Serve clients at /apk so a phone can install them by URL.
# Unset or pointing at a missing file makes the route 404.
#
#   AG2_APK_PATH         -> /apk           v2: CN build with on-demand asset download
#   AG2_APK_OFFLINE_PATH -> /apk/offline   offline community build, package renamed so
#                                          it can be installed alongside the CN build
#
# This used to point at D:\ag2work\perasset_signed.apk -- an older build with no
# translation, so downloading from the site still gave a Japanese UI.
# 2026-10-07: switched to the released builds under releases\.
# 2026-10-07: v1 -> v2. Both are the same 89,253,817 bytes and differ in exactly
#   8 bytes of libil2cpp.so: v1 has the IsCached patch (0x1F83F88 = 52800040,
#   "mov w0,#2 ; ret" = always CacheState.Latest) which makes the client believe
#   every asset is already cached, so it NEVER downloads a missing one -- it just
#   waits forever. v2 reverts those 8 bytes to the original prologue. IsExpired
#   stays patched on purpose (present assets are never re-downloaded).
#   Serving v1 from the site would hand out a build that silently hangs on any
#   asset the local cache lacks.
#
# NOTE: keep this file ASCII-only. PowerShell 5.1 reads BOM-less files as ANSI
# and non-ASCII characters here break parsing (it broke the script once already).
if (-not $env:AG2_APK_PATH) {
    $cand = "D:\ag2severs\releases\AG2JP_v2_CN_ondemand.apk"
    if (Test-Path $cand) { $env:AG2_APK_PATH = $cand }
}
if (-not $env:AG2_APK_OFFLINE_PATH) {
    $cand = "D:\ag2severs\releases\AG2JP_offline_coexist_aligned.apk"
    if (Test-Path $cand) { $env:AG2_APK_OFFLINE_PATH = $cand }
}
Write-Output "AG2_APK_PATH = $env:AG2_APK_PATH"
Write-Output "AG2_APK_OFFLINE_PATH = $env:AG2_APK_OFFLINE_PATH"
# orjson: main.py prefers it for the big /api response (337 MB -> 131 MB peak,
# 3x faster, byte-identical output). It is optional -- main.py falls back to the
# stdlib when the import fails -- so a missing wheel degrades instead of breaking.
# maxminddb backs geoip_lookup (the "real address" column on /__admin/monitor).
# It reads the DB-IP lite mmdb fetched by tools/fetch_geoip.py. Optional by
# design: _geo_text swallows the ImportError, so a missing wheel just leaves
# that one column blank instead of breaking the route.
$common = @("run", "--with", "fastapi", "--with", "uvicorn", "--with", "protobuf",
            "--with", "orjson", "--with", "maxminddb",
            # UnityPy + Pillow: when /banner/ finds no PNG in static/banner_cache,
            # main.py's _banner_from_octo unpacks the same-named resource out of
            # the Octo tree, so settings arena/colosseum.top_banner_image_path
            # can name an Octo resource directly.
            #
            # KEEP THIS BLOCK ASCII-ONLY. These lines used to hold Chinese
            # comments in this BOM-less UTF-8 file. PowerShell 5.1 read them as
            # ANSI, the mangled bytes merged the comment into the following
            # line, and "--with UnityPy --with Pillow" ended up INSIDE the
            # comment -- which is exactly why the server still lacked UnityPy
            # after the flags were added. Verified with
            # [Parser]::ParseFile: 0 errors, but the tokens were gone.
            "--with", "UnityPy", "--with", "Pillow",
            "uvicorn", "main:app", "--port", "$Port")

Write-Output "=== stopping anything on port $Port ==="
$conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($conn) {
    foreach ($p in ($conn.OwningProcess | Sort-Object -Unique)) {
        Write-Output "  kill pid $p"
        taskkill /PID $p /T /F 2>&1 | Out-Null
    }
    Start-Sleep -Seconds 4
}

# stdout and stderr are captured per listener. Without this the [ip] and [MW]
# lines -- including "wrong password, permanently banned <ip>" -- went to a
# hidden window and were lost, which is exactly the trail you need when the
# whitelist turns someone away. Two processes, so two files: Windows will not
# let two writers share a redirect target.
Write-Output "=== starting IPv4 listener on 0.0.0.0:$Port ==="
Start-Process -FilePath $uv -ArgumentList ($common + @("--host", "0.0.0.0")) `
    -WorkingDirectory $here -WindowStyle Hidden `
    -RedirectStandardOutput "$here\logs\server_v4.log" `
    -RedirectStandardError  "$here\logs\server_v4.err.log"

Start-Sleep -Seconds 6

# 2026-12-02: NO second uvicorn any more. Two processes each cache the save
# (user_states/*.json) in memory; concurrent /api calls let one process overwrite
# the other's write -> wish status flapped between old and new (list showed
# "challenge" after completing, only a restart fixed it). IPv6 now enters the
# SAME single IPv4 process through a user-mode TCP forwarder:
#   tools\ipv6_forward.py listens on [::]:80 and forwards to 127.0.0.1:80.
# Keep this file ASCII-only (PS 5.1 reads BOM-less files as ANSI).
Write-Output "=== starting IPv6 forwarder [::]:$Port -> 127.0.0.1:$Port ==="
Start-Process -FilePath $uv -ArgumentList @("run", "--python", "3.12.13", "python", "$here\tools\ipv6_forward.py") `
    -WorkingDirectory $here -WindowStyle Hidden `
    -RedirectStandardOutput "$here\logs\ipv6_forward.log" `
    -RedirectStandardError  "$here\logs\ipv6_forward.err.log"

Start-Sleep -Seconds 26

Write-Output ""
Write-Output "=== listeners ==="
Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
    Select-Object LocalAddress, LocalPort, OwningProcess | Format-Table -AutoSize

# Loopback is the only check that always means "the server is up": it is never
# subject to the access policy, so a failure here is a real failure.
#
# The probe path used to be /page/notice_pr, which now answers 404 on purpose
# (EMPTY_NOTICE_PAGES in main.py hides that notice category), so every restart
# printed three bogus FAILED lines. /page/help always renders, so it is the
# one to probe.
Write-Output "=== loopback ==="
try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1/page/help" -TimeoutSec 10 -UseBasicParsing
    Write-Output "  HTTP $($r.StatusCode)  $($r.RawContentLength) bytes"
} catch { Write-Output "  FAILED: $($_.Exception.Message)" }

Write-Output "=== LAN IPv4 ($V4Addr) ==="
if ($V4Addr) {
    try {
        $r = Invoke-WebRequest -Uri "http://$V4Addr/page/help" -TimeoutSec 10 -UseBasicParsing
        Write-Output "  HTTP $($r.StatusCode)  $($r.RawContentLength) bytes"
    } catch { Write-Output "  FAILED: $($_.Exception.Message)" }
} else {
    Write-Output "  (no LAN IPv4 detected)"
}

# 403 here is the CORRECT answer, not a fault. ip_control runs in whitelist
# mode, and this machine's public address only joins the allow list after it
# has been through the password gate once. Reporting it as a failure used to
# make a healthy restart look broken.
Write-Output "=== public IPv6 ($V6Addr) -- 403 = whitelist gate, expected ==="
if ($V6Addr) {
    try {
        $r = Invoke-WebRequest -Uri "http://[$V6Addr]/page/help" -TimeoutSec 10 -UseBasicParsing
        Write-Output "  HTTP $($r.StatusCode)  $($r.RawContentLength) bytes"
    } catch {
        $code = $_.Exception.Response.StatusCode.value__
        if ($code -eq 403) { Write-Output "  HTTP 403  (whitelist gate -- expected)" }
        else { Write-Output "  FAILED: $($_.Exception.Message)" }
    }
} else {
    Write-Output "  (no public IPv6 detected)"
}
