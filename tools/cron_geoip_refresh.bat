@echo off
rem Refresh the DB-IP city database when the local copy is older than 45 days.
rem
rem --auto makes this a no-op on most runs, so it is safe to schedule daily.
rem DB-IP publishes monthly; the 45-day threshold means we pick up a new
rem release within about two weeks of it appearing, without re-downloading
rem 57 MB every day.
rem
rem --with maxminddb is required: fetch_geoip.py verifies the new database by
rem actually querying it before replacing the live one. A broken download must
rem not clobber a working library.
rem
rem No server restart needed -- geoip_lookup._db() stats the file on every call
rem and reopens it when the mtime changes.

setlocal
cd /d D:\ag2severs

if not exist logs mkdir logs

"%USERPROFILE%\.cherrystudio\bin\uv.exe" run --with maxminddb python tools\fetch_geoip.py --auto >> logs\cron_geoip.log 2>&1

rem Only %TIME% -- see the note in cron_purge_backups.bat: %DATE% is localized
rem and lands in the OEM codepage, which mangles a UTF-8 log.
echo [%TIME%] exit=%ERRORLEVEL% >> logs\cron_geoip.log
endlocal
