# AGENTS.md - project notes for agents

Read this first. It is the short map of this project. Details for the PC
and for releases are in `ENVIRONMENT.md`.

## What this project is

- `teldrive-immich-homedroid-module`: a Magisk/KernelSU module for Homedroid
  on a rooted Xiaomi phone. It runs one Teldrive server, mounts Telegram
  accounts with rclone, and moves Immich photos there. Code is in
  `teldrive-module-zip/`.
- Teldrive keeps its file index in a Postgres database. It now runs on the
  phone (Termux Postgres on 127.0.0.1:5433); Supabase is kept only as a
  backup copy. File chunks stay in Telegram. The index is needed to see
  files: without it the Telegram channel is only chunks.
- Roles: split accounts (`teldrive-a`, `teldrive-b`) store files and are
  mounted into Immich storage. The backup account (`teldrive-c`) gets a copy
  of all split files; it is not mounted on the phone.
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
- Latest release in this session: v0.2.61.

## Hard rules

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
  (because links were unreadable/pointing wrong).

## Reboot and unlock

- After a phone reboot, Termux Postgres lives in credential-encrypted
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
