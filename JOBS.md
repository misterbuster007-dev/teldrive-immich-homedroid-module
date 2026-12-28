# Job list (kept current)

Status: [ ] todo, [~] doing, [x] done. One job per line.

## Group 1 - Encryption for new uploads

- [x] Wizard first-run config adds `[uploads] encryption-required = true` (default ON).
- [x] Wizard first-run has "Encrypt new uploads" checkbox (checked by default).
- [x] Wizard has an upload encryption on/off section (restarts Teldrive).
- [x] Bot has an "Encryption" menu button and `/encryption` command.
- [x] Deploy changed wizard/bot files to the phone (including refactored shared helpers).
- [x] Turn encryption ON in live phone config and restart Teldrive.
- [ ] Test one new upload: `encryption=true`, file opens.
- [ ] After testing, plan the wipe and re-upload of the existing unencrypted test media. Confirm the original files are available and agree on the exact wipe scope before deleting anything.
- [x] Clarify the encryption switch in the main wizard. Show whether new uploads are encrypted and explain that existing files keep their current state.

## Group 2 - Backup and restore

- [x] Online bootstrap store: push/pull implemented and tested against local Postgres.
- [x] Organize backup roles documented in AGENTS.md.
- [x] Bootstrap password lock: online payload encrypted with user password.
- [ ] Restore sources list: Telegram bot parts + any drive (rclone copy).
- [x] Drive restore: export a small per-drive index into the encrypted bootstrap and use it in a temporary Teldrive server with a disposable Homedroid PostgreSQL database.
- [x] Real Telegram bot and drive recovery test. Both restored 40 Teldrive tables into disposable Homedroid databases. Drive: 41,497 file records. Bot: 41,517. Both had 39,783 active file records, matching the live count. The drive fetch used only the small bootstrap index. No temporary database or role remained.
- [ ] Reauthenticate expired Telegram sessions from the recovery wizard and retry the selected drive.
- [~] Restore source choice in wizard: file or online bootstrap. Drive restore pending.
- [x] Pre-restore safety snapshot.
- [x] Fix upload failure marking backup OK / empty bootstrap.
- [x] Fix part sorting (>99 parts).
- [x] Fix `_kill_teldrive` trusting pid file / supervisor restart mid-restore.
- [x] Stop Immich during wizard Immich restore.
- [x] Create Immich DB if missing on clean device.
- [x] Create `immich_db_pass.txt` on clean device.
- [x] All drives with rclone_remote can be backup destinations.
- [x] Stream encrypt/decrypt (no whole file in memory).
- [x] Clean Magisk reinstall on the Xiaomi, using Homedroid PostgreSQL 14 and one encrypted bootstrap. The restored index had 39,783 active Teldrive file records and 9,054 Immich assets.
- [x] Test the transaction_timeout compatibility filter against disposable PostgreSQL 14.25. A dump fixture containing the newer setting restored successfully to both databases.
- [x] Wizard bootstrap date list in UI.

## Group 3 - Other open jobs

- [ ] Face recognition: 3,315 failed jobs (no ML service on phone).
- [x] WhatsApp upload: no module code writes `teldrive-c:WhatsApp`; growth is from manual rclone copy or size polling.
- [ ] Termux Postgres removal (deferred).
- [ ] Release packaging, version bump in `module.prop`.
- [x] Clean untracked test scripts in PC project root.
- [ ] Update `AGENTS.md` / docs at the end.

## Agreed wizard, bot, and storage work

- [ ] Reconcile the PC package with phone v0.2.62. Preserve the SELinux link fix and include the backup engine in the release source.
- [x] Carry over the phone-only daily PostgreSQL dump schedule in the PC supervisor. Record success after the helper finishes and retry failures.
- [~] Allow wizard password reset on the phone at 127.0.0.1. Loopback reset and session invalidation passed the local test. Bot Open/Close controls are pending.
- [x] Hide wizard content while checking login and setup status. Show only New Teldrive setup and Restore from backup on a fresh install.
- [~] Offer local Homedroid PostgreSQL with a separate Teldrive database, or an external PostgreSQL URL. PC setup wiring added. Fresh-device verification pending.
- [ ] Keep at least one storage account, including single-account setups. Show account readiness after Telegram login and rclone verification. Put connection test and repair on the account row.
- [ ] Keep the active layout until Apply. Preview and Apply must use the same proposed layout and show any blockers.
- [ ] Split Backups into Back up and Restore. Show schedule, retention, destinations, and results per destination.
- [ ] Offer saved bot access first for restore. On a fresh phone, offer Telegram sign-in or bot token and backup chat ID. Pin the latest encrypted bootstrap in the backup chat.
- [ ] Offer local saved bootstraps by date, manual upload, and configured online PostgreSQL. Unlock the bootstrap before listing its recorded bundle sources.
- [ ] Support drive recovery before the full database is available. If a Telegram session expires, prompt for that account's login and let the user retry or choose another source.
- [ ] Restore Immich links separately. For an optional Immich database restore, verify Immich is installed and PostgreSQL is ready before changing either database.
- [ ] Offer an automatic encrypted bootstrap copy in online PostgreSQL, a separate destination for the full bundle, and an optional media copy outside Telegram.
- [ ] Polish wizard labels, instructions, and layout. Move bot settings to Backups and split diagnostics from phone unlock tools.
- [ ] Keep Status, Backups, Wizard access, Update, and Unlock phone on the bot home screen. Move occasional actions to Tools. Keep Back up now and confirmed Restore latest, with a link to the full restore wizard.
- [ ] Verify remote upload before removing the phone copy. Check that mounts respond, guard cleanup against incomplete link scans, and show the last successful media copy.
- [x] Pass isolated WSL PostgreSQL 14.25 smoke tests for local setup, encrypted bootstrap inspection, bot and configured-drive fixtures, Immich readiness, database and symlink restore, and the default upload encryption setting.
- [~] Verify on a fresh Homedroid install. The bundled PostgreSQL 14 client runs inside the Homedroid image. Setup and restore now prefer it instead of Termux. Verify bot and drive recovery with real accounts, including a drive without an existing Teldrive index.
- [ ] Release to GitHub main after verification. Existing v0.2.61 through v0.2.63 tags all point to the same commit, with different ZIP digests. Create the next tag from the verified release commit.
- [x] Verify the encrypted recovery copy outside the phone. Move the old local data aside, uninstall and reboot, reinstall, and restore via the fresh wizard. Keep the rollback data pending cleanup. Both split drives mounted, and Immich's UID could read a sample from each. Immich used /data and the image upload folder contained zero real files.
- [ ] Improve PostgreSQL readiness diagnostics on existing Homedroid devices. The clean test found stale locks in both the fresh data directory and the retained image's socket directory, with a PID reused by another process. Verify graceful shutdown before reboot. Offer a narrow repair only when neither the PID nor the socket belongs to a running PostgreSQL server.
- [ ] Run the install, reboot, mounts, restore and uninstall test on KernelSU. The Magisk test passed. Test additional root managers separately before listing them as supported.

## Notes

- Live config on phone: `/data/adb/teldrive-immich/.teldrive/config.toml`.
- Backups on `teldrive-c` and bot are test data; user may wipe all data.
- All old file rows are `encryption=false`. Turning the switch ON only affects new uploads.
