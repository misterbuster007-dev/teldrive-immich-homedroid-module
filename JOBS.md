# Job list (kept current)

Status: [ ] todo, [~] doing, [x] done. One job per line.

## Group 1 - Encryption for new uploads

- [x] Wizard first-run config adds `[uploads] encryption-required = true` (default ON).
- [x] Wizard first-run has "Encrypt new uploads" checkbox (checked by default).
- [x] Wizard has an upload encryption on/off section (restarts Teldrive).
- [x] Bot has an "Encryption" menu button and `/encryption` command.
- [x] Deploy changed wizard/bot files to the phone (including refactored shared helpers).
- [x] Turn encryption ON in live phone config and restart Teldrive.
- [x] Verify recent uploads: four files from the live mover log reported `encryption=true` in Teldrive and all four opened through their Immich upload links.
- [ ] After testing, plan the wipe and encrypted re-upload of the existing test media. A read-only count found 39,763 unencrypted and 28 encrypted active file records. Verify the originals and agree on which split and backup drives, Telegram data and local records are in scope before deleting anything. Verify removal of the old Telegram file chunks as well as removal from the database index.
- [x] Clarify the encryption switch in the main wizard. Show whether new uploads are encrypted and explain that existing files keep their current state.

## Group 2 - Backup and restore

- [x] Online bootstrap store: push/pull implemented and tested against local Postgres.
- [x] Organize backup roles documented in AGENTS.md.
- [x] Bootstrap password lock: online payload encrypted with user password.
- [ ] Restore sources list: Telegram bot parts + any drive (rclone copy).
- [x] Drive restore: export a small per-drive index into the encrypted bootstrap and use it in a temporary Teldrive server with a disposable Homedroid PostgreSQL database.
- [x] Real Telegram bot and drive recovery test. Both restored 40 Teldrive tables into disposable Homedroid databases. Drive: 41,497 file records. Bot: 41,517. Both had 39,783 active file records, matching the live count. The drive fetch used only the small bootstrap index. No temporary database or role remained.
- [~] Restore the bot token and chat ID from the encrypted bootstrap. The original credentials were recovered into the clean phone and accepted by Telegram. The automatic restore change is in the PC source.
- [ ] Restore persistent module settings alongside the databases: backup schedule, destinations, retention, online store settings, backup key and bootstrap password, and the bot's daily summary time. Keep the wizard login created on the new device so restore does not replace it.
- [x] Preserve local originals and other non-regenerable Immich data. The clean restore recovered 2 Immich users. On the Xiaomi, sample originals, thumbnails and encoded videos passed both local and Telegram Drive C copy-and-restore tests with real rclone and SELinux labeling. Generated files were skipped when the option was off. The temporary Drive C test folder was removed.
- [ ] Keep old process IDs, lock files, pending confirmations, caches and wizard browser sessions out of a restore. Reuse valid Telegram drive sessions, and prompt for sign-in when they expire. Keep phone unlock PINs out of the bundle and retain the separate encrypted unlock option.
- [~] Let the on-phone wizard enable remote access without a bot for Tailscale, local Wi-Fi, or both. The isolated wizard suite covered configurable duration, network settings and closing access. On the Xiaomi, Homedroid's Tailscale forwarder was classified as remote and received HTTP 403 for password reset. Verify access from a device on local Wi-Fi too.
- [x] Reauthenticate the Telegram account for the selected recovery drive. In the real Drive C test, a disposable recovery database had no saved sessions or bots. The user signed in, the account matched the index, and the unchanged rclone API key downloaded and verified every bundle file.
- [~] Separate Telegram session sign-in from rclone API key provisioning. The regular PC wizard now keeps existing rclone connections and offers session-only sign-in. Test the live flow with a disposable account before release.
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
  Immich uses `http://127.0.0.2:3003` on the Xiaomi. The user confirmed that Refresh faces worked on individual photos and some faces appeared in People. The module now offers optional installation and boot startup for the separate, verified v3.2.4 ARM64 image. The managed service passed the local health check after deployment and returned on its own after the 2026-12-28 reboot; Immich logged it healthy again. The phone module.prop is v0.2.67 and release v0.2.67 carries the ML files. Release v0.2.66 stays on commit f6c6ead without ML. Keep library-wide jobs off until requested.
- [x] WhatsApp upload: no module code writes `teldrive-c:WhatsApp`; growth is from manual rclone copy or size polling.
- [ ] Termux Postgres removal (deferred).
- [x] Candidate v0.2.65 (version code 67) passed the clean isolated Magisk install and the live reboot check. Immich, Teldrive, rclone mounts, and the wizard were available after unlock.
- [x] Clean untracked test scripts in PC project root.
- [ ] Update `AGENTS.md` / docs at the end.

## Agreed wizard, bot, and storage work

- [ ] Reconcile the PC package with phone v0.2.62. Preserve the SELinux link fix and include the backup engine in the release source.
- [x] Verify thumbnail regeneration after the live SELinux repair. The user confirmed that manually refreshing a restored photo's thumbnail works. The repair verified labels on 9,042 upload links and 8,689 parent folders. The restore source applies the destination upload label explicitly and reports labeling failures.
- [x] Carry over the phone-only daily PostgreSQL dump schedule in the PC supervisor. Record success after the helper finishes and retry failures.
- [~] Allow wizard password reset on the phone at 127.0.0.1. Loopback reset and session invalidation passed the local test. Bot Open/Close controls are pending.
- [x] Hide wizard content while checking login and setup status. Show only New Teldrive setup and Restore from backup on a fresh install.
- [~] Offer local Homedroid PostgreSQL with a separate Teldrive database, or an external PostgreSQL URL. PC setup wiring added. Fresh-device verification pending.
- [ ] Keep at least one storage account, including single-account setups. Show account readiness after Telegram login and rclone verification. Put connection test and repair on the account row.
- [~] Keep the active layout until Apply. The isolated wizard suite verified draft save, Preview and rejection of an outdated preview. On the Xiaomi, Apply migrated two dummy files through a temporary rclone mount and kept both sources. Verify the complete wizard and supervisor flow before release.
- [ ] Split Backups into Back up and Restore. Show schedule, retention, destinations, and results per destination.
- [ ] Offer saved bot access first for restore. On a fresh phone, offer Telegram sign-in or bot token and backup chat ID. Pin the latest encrypted bootstrap in the backup chat.
- [ ] Offer local saved bootstraps by date, manual upload, and configured online PostgreSQL. Unlock the bootstrap before listing its recorded bundle sources.
- [ ] Support drive recovery before the full database is available. If a Telegram session expires, prompt for that account's login and let the user retry or choose another source.
- [ ] Restore Immich links separately. For an optional Immich database restore, verify Immich is installed and PostgreSQL is ready before changing either database.
- [ ] Offer an automatic encrypted bootstrap copy in online PostgreSQL, a separate destination for the full bundle, and an optional media copy outside Telegram.
- [ ] Polish wizard labels, instructions, and layout. Move bot settings to Backups and split diagnostics from phone unlock tools.
- [x] Keep Status, Backups, Wizard access, Update, and Unlock phone on the bot home screen. Tools pages return to Tools. Keep Back up now and confirmed Restore latest, with a link to the restore wizard. Verified the installed menu definitions after restarting the bot on the Xiaomi.
- [x] Keep the unlock HTML download in the wizard and leave its key out of restore. The Xiaomi's pre-reinstall and current unlock keys differed. Download a fresh HTML file after a clean reinstall.
- [x] Verify remote upload before removing the phone copy. On the Xiaomi, two dummy files were uploaded and linked through a real rclone mount, and a conflicting destination left the local original intact. An incomplete cleanup scan deleted nothing. Only a dummy orphan seen in two scans was deleted. The wizard suite verified that it exposes the last successful local media-copy timestamp.
- [x] Pass isolated WSL PostgreSQL 14.25 smoke tests for local setup, encrypted bootstrap inspection, bot and configured-drive fixtures, Immich readiness, database and symlink restore, and the default upload encryption setting.
- [~] Verify on a fresh Homedroid install. Setup and restore prefer the PostgreSQL 14 client in the Homedroid image. The current recovery code downloaded and decrypted all three real Drive C bundle files using only its saved index in a disposable database, both with the saved session and after a new Telegram sign-in. Test the final package install and wizard flow before publishing.
- [ ] Release to GitHub main after verification. Existing v0.2.61 through v0.2.63 tags all point to the same commit, with different ZIP digests. Create the next tag from the verified release commit.
- [x] Verify the encrypted recovery copy outside the phone. Move the old local data aside, uninstall and reboot, reinstall, and restore via the fresh wizard. Keep the rollback data pending cleanup. Both split drives mounted, and Immich's UID could read a sample from each. Immich used /data and the image upload folder contained zero real files.
- [~] Improve PostgreSQL readiness diagnostics on existing Homedroid devices. Setup and restore now distinguish a listening PostgreSQL socket from possible stale startup files associated with a reused PID. The isolated test passed. Verify graceful shutdown on the phone and keep any lock repair restricted to a confirmed stopped server.
- [ ] Run the install, reboot, mounts, restore and uninstall test on KernelSU. The Magisk test passed. Test additional root managers separately before listing them as supported.

## Notes

- Live config on phone: `/data/adb/teldrive-immich/.teldrive/config.toml`.
- Backups on `teldrive-c` and bot are test data; user may wipe all data.
- All old file rows are `encryption=false`. Turning the switch ON only affects new uploads.
