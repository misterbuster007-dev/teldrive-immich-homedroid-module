# Environment notes (for this project)

## Homedroid PostgreSQL startup locks

The wizard reports a reachable PostgreSQL socket, an occupied TCP port, or possible stale startup files separately. The offline repair is available in the module's `backup-engine.py`. Stop Immich in Homedroid, then use Android Settings to force-stop Homedroid before running the repair as root.

```sh
. /data/adb/modules/teldrive-immich/env.sh
"$PYTHONHOME/bin/python3" "$TD_MODDIR/backup-engine.py" repair-local-postgres-locks
```

The command refuses to proceed unless Android reports Homedroid force-stopped, the socket and port are quiet, and no PostgreSQL process is running. It preserves recognizable lock files beside their original locations and prints those paths. Reopen Homedroid to let PostgreSQL create new locks.

## Telegram recovery when a backup is unpinned

Open the wizard locally or over Tailscale. Under **Restore from backup**, choose **Sign in to Telegram** with the account that can already read the backup chat. Enter the Telegram API ID and hash on a fresh setup. An existing setup can reuse its configured Telegram app details. Search the backup bot's @username, the backup chat ID, or `me` for Saved Messages. Select the encrypted recovery file and enter its backup password to inspect and choose the bundle source.

The sign-in is temporary. The wizard keeps it in memory and closes it after selection, cancellation, or expiry. The ZIP bundles the pinned pure-Python Telegram client. A clean build obtains its dependencies with hashes from `requirements-telegram-recovery.txt`.

## Python and build
- Python is installed in WSL, not Windows. Windows `python` is only a Store stub.
- Always run Python in WSL:
  `wsl bash -lc "cd /mnt/c/Users/Richard/Downloads/Telegram_cloud_Project && python3 ..."`
- The first WSL start can take about 35 s. Wait for it.
- Compile check: `python3 -m py_compile teldrive-module-zip/telegram-bot.py ...`
- Build the ZIP in WSL with `python3 build_zip.py`. The default output is `teldrive-immich-homedroid-module.zip` in the project root. Use `--output /path/to/candidate.zip` for a test build that leaves the release file in place.
- Node is available in WSL for JS tests.
- `node` and `python3` are in WSL. Do not look for them in Git Bash.

## GitHub release (do this the fast way)
- Get the token in Git Bash from the Windows git credential helper:
  `TOKEN=$(printf 'protocol=https\nhost=github.com\n\n' | git credential fill | sed -n 's/^password=//p')`
- Do NOT use `~/.git-credentials` in WSL. That token is read-only. Release create gives 403 "Resource not accessible by personal access token".
- Never print the token. Put it in a temp header file or a command variable only.
- Create the release (Git Bash, curl):
  `curl -s -X POST -H @/tmp/ghhdr -H "Accept: application/vnd.github+json" -H "Content-Type: application/json" https://api.github.com/repos/misterbuster007-dev/teldrive-immich-homedroid-module/releases -d '{"tag_name":"vX.Y.Z","name":"vX.Y.Z","body":"..."}'`
  where `/tmp/ghhdr` holds `Authorization: Bearer <token>` and no other text.
- Read the release `id` from the reply.
- Upload the asset:
  `curl -sS -X POST -H @/tmp/ghhdr -H "Accept: application/vnd.github+json" -H "Content-Type: application/zip" --data-binary @teldrive-immich-homedroid-module.zip "https://uploads.github.com/repos/misterbuster007-dev/teldrive-immich-homedroid-module/releases/<id>/assets?name=teldrive-immich-homedroid-module.zip"`
- Check that the asset `digest` equals `sha256:<sha256sum of the zip>`.
- Delete `/tmp/ghhdr` after use.
- Release steps: bump both version fields in `teldrive-module-zip/module.prop`, build and checksum the ZIP, finish the phone verification in local `JOBS.md` (not tracked, kept local), push the tested commit to main, then attach the matching ZIP to its GitHub release. Compare the uploaded digest before publishing.
- Quote `sed` expressions in double quotes inside Git Bash, or avoid `sed` with backslashes. Earlier `sed -n 's#...#\1#p'` failed with bad quoting. Prefer the `printf | git credential fill` line above.

## Shell
- For SH/bash commands on the PC, use the terminal on the right (shared terminal).
- PC bash is Git Bash. Use POSIX syntax and forward slashes in paths.
- Long Python or PowerShell scripts: write a file, then run the file.

## Phone (Termux)
- Termux SSH helper is on port 8024 (not 8022).
- Fast path that works without a passphrase prompt, from Git Bash (Windows OpenSSH):
  `"C:/Windows/System32/OpenSSH/ssh.exe" -o BatchMode=yes -o ConnectTimeout=10 -i C:/Users/Richard/.ssh/xiaomi_termux -p 8024 u0_a289@homedroid.tail905207.ts.net "<cmd>"`
  Root: `... "su -c '<cmd>'"` (no popup, no request_elevation needed).
- Shared terminal only (if needed): the ssh-agent socket path changes each restart.
  1. Open the shared terminal (right panel).
  2. Run: `eval $(ssh-agent -s) && ssh-add ~/.ssh/xiaomi_termux`
  3. Type the passphrase when asked.
  4. Then SSH works: `ssh -o BatchMode=yes -p 8024 u0_a289@homedroid.tail905207.ts.net '...'`
- The SSH user is not root. For `/data/adb/...` paths, wrap the command in `su -c "..."`. The su binary is at `/data/data/com.termux/files/usr/bin/su` (not in PATH). Example:
  `ssh ... '/data/data/com.termux/files/usr/bin/su -c "cat /data/adb/modules/teldrive-immich/module.prop"'`
- For pm install, copy the APK to /data/local/tmp/ first (SELinux blocks /sdcard). Then run pm install from there.
- Use `timeout 25` on SSH calls so a locked phone does not hang the turn.
- Phone IP via Tailscale: 100.94.100.15. MagicDNS: homedroid.tail905207.ts.net.
- The Termux terminal on the right is already on the phone.
- PC IP via Tailscale: 100.97.22.109.
- After a reboot the phone must be unlocked once: Homedroid Postgres (port 5432)
  is in credential-encrypted storage, so Teldrive and the mounts start only
  after the first unlock. The supervisor retries Postgres every 60 seconds.
- Homedroid's userspace Tailscale forwards the wizard through loopback.
  Wizard access classifies that connection as remote using its local socket
  owner. Phone-only controls use `http://127.0.0.1:8091/` in a browser on the
  phone.

## Keys and secrets
- `unlock.key` in the project root (gitignored): the shared unlock key. Copy on phone: `/data/adb/teldrive-immich/.state/unlock.key`.
- Never print keys, tokens, passwords, or `config.toml` secrets. Never put them in the zip or in chat.
- Wizard login hash: `/data/adb/teldrive-immich/.state/wizard-auth.json`.
- Telegram bot config on phone: `/data/adb/teldrive-immich/.state/telegram.conf`.
- GitHub token is not stored in the repo. Get it with `git credential fill` (see above).

## Module paths
- Module data: /data/adb/teldrive-immich
- Module folder: /data/adb/modules/teldrive-immich
- Bot/watcher run from module folder.
- Code lives in teldrive-module-zip/ in this repo.
