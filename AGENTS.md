# AGENTS.md - project notes for agents

Read this first. It is the short map of this project. Details for the PC
and for releases are in `ENVIRONMENT.md`.

## What this project is

- `teldrive-immich-homedroid-module`: a Magisk/KernelSU module for Homedroid
  on a rooted Xiaomi phone. It runs one Teldrive server, mounts Telegram
  accounts with rclone, and moves Immich photos there. Code is in
  `teldrive-module-zip/`.
- Teldrive keeps its file index in a Postgres database. It now runs on the
  phone in Homedroid Postgres (127.0.0.1:5432, database teldrive); Supabase
  is kept only as a backup copy. File chunks stay in Telegram. The index is
  needed to see files: without it the Telegram channel is only chunks.
- Roles: the primary account (`teldrive-c`) stores files and is mounted into
  Immich storage. Backup accounts (`teldrive-a`, `teldrive-b`) get a copy of
  all primary files; they are not mounted on the phone.
- Phone services: Teldrive API `:8090` (all remotes point here), rclone
  mounts in Immich storage, mover, orphan sweeper, Telegram bot, wizard
  `:8091`.

## How to reach the phone (works, no popup, no passphrase)

Use Windows OpenSSH from Git Bash. The key has no passphrase prompt with
this command:

```
"C:/Windows/System32/OpenSSH/ssh.exe" -o BatchMode=yes -o ConnectTimeout=10 \
  -i C:/Users/Richard/.ssh/xiaomi_termux -p 8024 \
  u0_a289@homedroid.tail905207.ts.net "<cmd>"
```

- Root command: wrap with `su -c '<cmd>'`. It works without a popup.
  Example: `... "su -c 'tail -n 5 /data/adb/teldrive-immich/immich-teldrive-mover.log'"`
- Do NOT use `request_elevation` for phone work. The user does not want
  popups; SSH + `su -c` is enough.
- Do not use the shared terminal (`t-fb1acf03`) for phone loops unless
  needed. It needs `eval $(ssh-agent -s) && ssh-add ~/.ssh/xiaomi_termux`
  once per session (passphrase typed by the user).
- Push a file from PC to phone without passphrase:
  `powershell.exe -NoProfile -Command "Get-Content -Raw '<pc file>' | & 'C:/Windows/System32/OpenSSH/ssh.exe' -o BatchMode=yes -i 'C:/Users/Richard/.ssh/xiaomi_termux' -p 8024 u0_a289@homedroid.tail905207.ts.net 'cat > /data/data/com.termux/files/home/<name>'"`
  Then `su -c 'cp ... /data/adb/modules/teldrive-immich/...'`.
- Phone is often locked. Use `-o ConnectTimeout=10`. `head -c` over a FUSE
  link is slow (1-2 s); `readlink` is fast. `ps -A | grep` often misses
  shell scripts; use log file growth to check.
- Phone Tailscale: `100.94.100.15` (`homedroid.tail905207.ts.net`).
  PC Tailscale: `100.97.22.109`.

## Phone paths

- Module data: `/data/adb/teldrive-immich`
  - mover log: `immich-teldrive-mover.log`, backup log: `immich-teldrive-backup.log`
  - config: `.teldrive/config.toml` (never print keys)
  - rclone conf: `etc/rclone.conf`, rclone: `bin/rclone`
  - python: `usr/bin/python3`, state: `.state/`
- Module folder: `/data/adb/modules/teldrive-immich` (installed mover:
  `immich-teldrive-mover.py`, supervisor: `teldrive-immich.sh`)
- Immich storage: `/data/user/0/dev.homedroid/files/appdata/immich/storage`
  - uploads: `upload/` (symlinks), mounts: `teldrive-a/`, `teldrive-b/`
  - old empty dirs `teldrive/`, `.teldrive-b/` are left over (do not matter)
  - Immich uid: `10276`; Homedroid app uid 10276, Termux uid `u0_a289`
- Immich server log: `/data/user/0/dev.homedroid/files/logs/immich-server.log`
- Termux home: `/data/data/com.termux/files/home/` (scripts pushed there)

## PC side

- PC mounts: `T:` = teldrive-a, `U:` = teldrive-b, `V:` = teldrive-c,
  built by `C:\tools\rclone-teldrive\rclone.exe` (has the teldrive backend).
  Remotes in `C:/Users/Richard/AppData/Roaming/rclone/rclone.conf` use
  `api_host = http://100.94.100.15:8090` (the phone Teldrive server).
  So PC mounts need the phone online too.
- Scripts: `C:\tools\rclone-teldrive\start-mounts.ps1`,
  Desktop `Start/Stop Teldrive Mounts.bat`.
- VFS cache of V: mount: `C:\Users\Richard\AppData\Local\rclone\vfs\teldrive-c`
  (do not delete; do not stop mounts without the user's OK).
- Plain PC rclone is from WinGet and has no teldrive backend. Use
  `C:\tools\rclone-teldrive\rclone.exe` for teldrive remotes.

## Build and release

- Python, node: run in WSL. Build: `python3 build_zip.py` in WSL.
- Releases: see `ENVIRONMENT.md` (GitHub token from `git credential fill`,
  never print it; bump `module.prop` version; upload asset; check digest).
- The v0.2.65 candidate passed the clean isolated Magisk installer test.
  Complete the post-reboot phone checks before publishing it.

## Backups (backup-engine.py, wizard "3b. Backups", bot "Backups")

- Local setup and restore use Homedroid PostgreSQL. Install and start
  Immich in Homedroid first so its PostgreSQL image and server are ready.
  The module uses PostgreSQL tools from that image when available.
- `backup-engine.py` builds one dated bundle: encrypted `teldrive.sql.gz.enc`,
  encrypted `immich.sql.gz.enc`, encrypted `configs.tar.gz.enc` (config.toml,
  accounts.json, rclone.conf, symlinks.json, info.json).
- Destinations are chosen in the wizard or bot: `bot` (Telegram bot chat,
  parts <= 15 MiB) and/or a backup rclone remote (e.g. `teldrive-c`).
- Off-phone recovery uses a password-encrypted bootstrap file, saved at
  `/data/adb/teldrive-immich/backups/bootstrap/teldrive-bootstrap-<date>.enc`
  and `latest.enc`. It holds essential Teldrive credentials, Telegram bot
  part references, and a small index for each verified drive destination.
  Keep an encrypted copy outside the phone. Never print its contents.
- The wizard can load a saved, uploaded, pinned bot, or online PostgreSQL
  bootstrap. Unlock it before choosing where to download the full bundle.
  Local originals and optional generated media are copied separately.
- Bot: `/backup` menu (nightly on/off, hour -1/+1, destination toggles,
  "Back up now", "Restore latest" with `/backuprestore` confirm). The bot
  loop starts the nightly run at the chosen hour if last_date != today.
- Restore retrieves the full bundle using Telegram bot parts or a drive's
  small index in a disposable local database. If the selected Telegram
  session needs renewal, sign in without rotating the rclone API key.
  Setup verifies Homedroid PostgreSQL readiness. Restore snapshots each
  existing database it will overwrite, applies the destination Android
  security label to upload links and folders, and keeps the wizard login
  created on the destination. Immich database restore is optional. Restore
  skips the newer `SET transaction_timeout` setting on PostgreSQL 14.
- Restore was tested to a scratch DB (teldrive + immich, 20261227 bundle):
  rc=0, 40 tables / 9038 symlinks, teldrive role can read, live DB untouched.
  The clean Magisk reinstall restored 39,783 active Teldrive file records
  and 9,054 Immich assets through the wizard using Homedroid PostgreSQL 14.
  Both split mounts were readable. A later real Drive C test fetched all
  three bundle files after signing in to an isolated index with no session.
  Fresh KernelSU installation remains unverified.

## Daily database backup (pg_backup.sh)

- Local-only dumps to `/data/adb/teldrive-immich/backups/pg/` (no upload).
  The installed v0.2.62 supervisor has a phone-only daily schedule. The PC
  supervisor now also runs the helper daily when installed, recording the
  date after a successful exit so failures can retry.
- Immich database: always dumped if `immich_db_pass.txt` exists (port 5432,
  Homedroid Postgres).
- Teldrive database: dumped only if `pg_pass.txt` exists (port 5432, teldrive role).
  This file exists only when Teldrive uses a local Postgres (Termux or Homedroid).
  Supabase users do not have this file, so no Teldrive dump is made. They rely
  on Supabase as their backup.

## Backup roles

- Phone local Postgres = main index and config.
- Supabase or any online Postgres = off-phone copy of the bootstrap (and a small index copy if needed). Small traffic only.
- Teldrive drives = bulk files.
- Telegram bot = optional bootstrap copy.

## Hard rules

- STOP AND ASK before any design choice, any choice not discussed with the
  user, any live phone change, any file copy to the phone, and any restart.
  If a step takes more than a few minutes, stop and report. Do not work
  silently for 30+ minutes. The user checks progress often.
- Never print secrets: keys, tokens, passwords, `config.toml` values,
  `accounts.json` keys, rclone config keys. Redact before showing config.
- Do not delete the PC VFS cache, do not stop rclone mounts/upload, do not
  delete old phone dirs, without clear user consent.
- Do not start work or builds until the user confirms. The user wants short
  answers and quick back-and-forth. Do not run long silent commands.
- User asks: reply short, simple English (ASD-STE100 style), one idea per
  sentence, no unexplained jargon.
- Do not touch the Immich jobs (checks, scans, face detection) unless asked.

## Supabase egress (why it spiked)

- Supabase free plan fair use: 5.5 GB egress per billing cycle. Current cycle
  shown by user: 02 Dec 2026 - 02 Jan 2027; usage reached ~17 GB. Policy
  takes effect 26 Jan 2027; account is in a grace period now.
- Egress = data sent out of Supabase. Every rclone listing/lookup on Teldrive
  remotes sends index rows from Supabase. Telegram file bytes do not pass
  through Supabase.
- Big sources found:
  1. User's own PowerShell loop ran `rclone size teldrive-c:WhatsApp` every
     30 s (about 24,876 files per call) - stopped by user.
  2. Mover on phone: `rclone size` for splits every `SIZE_CACHE_TTL` (300 s)
     when files are pending; backup size `rclone size` and backup
     `rclone copy` (split -> teldrive-c) every `BACKUP_EVERY` (300 s).
     Each run lists the whole index on both sides.
  3. Orphan sweeper: `rclone lsjson -R` on all remotes, at most once a day.
  4. Immich reading files through mounts, integrity checks, face jobs.
  5. WhatsApp `rclone copy` of 24,876 files itself (existence lookups).
- Bot backup health check (every 5 min) uses `rclone lsd` only - light.
- Tried edits to slow mover/sweeper (BACKUP_EVERY 86400 etc.) but user said
  hold; edits were reverted. Not deployed.
- Chosen plan (not started, needs user go): move Postgres to the phone
  (Termux postgres on 127.0.0.1), dump Supabase `teldrive` schema, load it,
  point Teldrive config URL at it, restart Teldrive + mounts. Phone is always
  on and is already the hub for PC and phone mounts. Keep daily dump backups
  (one on PC, one in Supabase/Telegram). Alternative: Supabase Pro (~$25/mo),
  new Supabase account, or own server.

## Symlink repair (what was wrong)

- Root-created symlinks in Immich `upload/` got the wrong SELinux label, so
  the Immich app user (10276) could not read them. Fix:
  `chcon -h 'u:object_r:app_data_file:s0:c20,c257,c512,c768' <link>`
  (label read from parent dir with `ls -dZ`). Mover now does this after
  creating a symlink: `_fix_symlink_label(path, ref_dir)`.
- 2,610 old symlinks pointed at old mount names (`teldrive/`,
  `.teldrive-b/`) and were rewritten to `../../../../teldrive-a/immich/upload/...`
  or `teldrive-b` where the target exists. All 9,062 symlinks fixed;
  verification: 0 stale targets. Leftover old empty dirs still exist.
- Immich integrity report showed Missing Files 9050, Checksum Mismatch 6419
  (because links were unreadable/pointing wrong). Checksum mismatch is now 0;
  missing-file reports dropped to 0 after the re-check.

## Reboot and unlock

- After a phone reboot, Homedroid Postgres lives in credential-encrypted
  storage. The phone must be unlocked once before Postgres, Teldrive, the
  rclone mounts, and the PC drives (T:, U:, V:) work. The supervisor
  retries Postgres every 60 seconds, so they come up about one minute after
  unlock. Immich storage is also locked until unlock, so the mover and
  backup do not run while locked.

## Open items

- Immich face recognition: phone Homedroid has no ML service (Homedroid
  ships ML disabled); 3,315 jobs failed. Ideas: enable ML/fix image or run
  ML container on PC at Tailscale `http://100.97.22.109:3003`.
- WhatsApp upload: `/c/Users/Richard/Desktop/WhatsApp` (24,876 files, 10.28 GB);
  `rclone copy` to `teldrive-c:WhatsApp` with exclude small files was the plan.
  User saw `teldrive-c:WhatsApp` size still grow while mover backup runs
  (backup covers `immich/upload`, not WhatsApp) - check what writes it before
  changing anything.
- HTML UI for rclone copy: paused, ask before coding.
- Untracked test files in PC project root (`td_*.sh`, `td_*.ps1`, `diag2.sh`,
  `stop`, `Termux Xiaomi.cmd`) are leftover; can be cleaned later.
