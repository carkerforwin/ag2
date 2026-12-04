@echo off
rem Daily maintenance: move save backups older than 3 days into the recycle
rem directory, then hard-delete recycle batches older than 30 days.
rem
rem Why a .bat wrapper instead of putting the whole command in schtasks /tr:
rem uv.exe lives under the user profile, and this machine's profile path
rem contains non-ASCII characters plus a full-width comma. schtasks does not
rem quote that reliably. %USERPROFILE% expands at run time, so this file
rem itself stays pure ASCII (which cmd.exe needs anyway).
rem
rem Log is appended, not truncated -- logs\cron_purge.log is how you tell
rem whether the task has been running at all.

setlocal
cd /d D:\ag2severs

if not exist logs mkdir logs

"%USERPROFILE%\.cherrystudio\bin\uv.exe" run python tools\purge_old_backups.py --apply --trash-days 30 >> logs\cron_purge.log 2>&1

rem Only %TIME% -- it is pure ASCII. %DATE% expands to a localized string
rem ("周五" on this machine) in the OEM codepage, and mixing that into a file
rem that Python writes as UTF-8 leaves mangled bytes. The date is in Task
rem Scheduler's own history anyway, and `schtasks /query /v` shows it.
echo [%TIME%] exit=%ERRORLEVEL% >> logs\cron_purge.log
endlocal
