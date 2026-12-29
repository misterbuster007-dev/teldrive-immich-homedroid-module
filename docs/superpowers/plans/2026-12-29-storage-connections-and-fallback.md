# Storage Connections and Immich Read Fallback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Give Immich one stable path per original, automatically read verified backup copies, and make storage account lifecycle actions safe and clear.

**Architecture:** Keep the existing mover, rclone transfer jobs, Immich records, and layout apply machinery. Put a small read resolver behind a private local mount, with a durable catalog of verified locations. Stage account connections separately until identity and the proposed layout are verified.

**Tech Stack:** Python standard library, SQLite, existing Android rclone/FUSE, Magisk, wizard HTML/JavaScript, Homedroid Immich.

**Spec:** [Approved design](../specs/2026-12-29-storage-connections-and-fallback-design.md)

## Global Constraints

- The live Xiaomi now serves another user. The approved device probe uses disposable local files in a private mount namespace. Do not mount inside the live library, stop services, write to Telegram, change credentials, or deploy as part of this test.
- Skip a split with a missing session before submitting writes. Continue on healthy splits. With none available, preserve the phone originals. Read fallback does not make a backup eligible for writes.
- Keep existing Immich database paths, copy schedules, and recovery schedules. Preserve the old links and layout for rollback until migration is verified.
- A replica must have a matching content identity. Names, file sizes, and successful listings alone cannot establish that. No automatic permanence, promotion, or account retirement.
- Preserve existing account keys on same-account reauth. A new account gets a new identity and remote, including when it occupies a previously used row number.

## Review Focus

- A live primary disconnects mid-video. Task 1 tests range offsets and an already-open file.
- A same-name, same-size replica has different bytes. Task 2 tests rejection.
- The only split with a journaled pending upload loses its session. Task 3 tests preservation and safe reassignment after retirement.
- A replacement login succeeds but its retained key belongs to a different account. Task 4 tests refusal before Apply.
- A restore is interrupted while links and catalog state are being installed. Task 5 tests reopening the library with the original links.

### Task 1: Prove the stable path on the Xiaomi with dummy files

**Probe result:** The installed rclone mounted a loopback dummy source in a private Xiaomi mount namespace. A full file read passed as the Immich UID. An uncached range read on the same open file switched to the verified backup after the primary was disabled. With both sources disabled, the read failed and did not use an incorrect same-size copy. The scratch SELinux impersonation was blocked, so actual Immich photo and video reads remain unverified. No live library paths were used.

**Immich video probe:** The candidate's range server and catalog ran on the Xiaomi in the Immich API mount namespace with two local copies of one generated 25-second clip. Only the disposable user's uploaded video was linked to the test mount. Original playback worked with the dummy primary disabled, and seeking from about 5 seconds to 13 seconds let playback continue past 17 seconds. The phone recorded 75 reads from the verified backup and 77 earlier primary reads. The test video went to Trash, the dummy mount and scratch files were removed, and the production stable mount and existing library links were kept out of the test.

**Review fixes:** Reconnect the stable mount after the loopback server port changes. Give each source a bounded read budget and reserve worker capacity separately for each account. Include stable-path originals in retirement previews and verify replacement bytes before publishing the replacement location.

**Files:** Create an isolated fixture at `tests/storage/test_stable_read_probe.py`. Use the installed rclone and fusermount3 without modifying the module.

**Interfaces:** `stable_path/<relative path>` is readable by the Immich UID. The disposable range server supports listing, HEAD and GET with byte ranges over loopback. It accepts primary and backup fixture sources and a fault switch for each.

- [ ] On the PC, build fixtures for two identical byte streams, a truncated stream, and an unavailable source. Assert that reading at offsets 0, middle, and EOF returns the expected bytes and that a remote error never appears as EOF.
- [ ] Run the fixture against the existing direct split-path behavior and confirm no alternate source can be read after loss of the primary.
- [ ] Try the existing rclone HTTP mount against a minimal loopback range server in a private mount namespace. Use a uniquely named scratch tree outside Immich storage. The server selects a matching fixture source before returning bytes. Use bounded reads and limit the test to dummy files.
- [ ] Test on Xiaomi with a dummy image and seekable video as the Immich UID. Verify SELinux and mount visibility for Immich's process namespace, or record any identity or namespace gap. Hold an open file descriptor, fault the primary, and check the next uncached read. Also check video seeks, a timeout, two unavailable copies, and unaffected files. Dump aggregate diagnostics only. Remove the scratch tree and stop only the test processes.
- [ ] Record the result in the job log. A pass requires fallback through the same mounted path with correct bytes. If rclone caching, Android permissions, or a mid-read failure prevents this, stop before integrating and document the failing case. Do not treat a successful root read or cached read as a pass.

### Task 2: Catalog verified copies and expose stable reads

**Candidate status:** Built `media_read_catalog.py`, `media_read_server.py`, and `media_read_mount.py`. The catalog is a transactional SQLite manifest of expected SHA-256, size, and verified locations. The loopback range server serves verified ranges and falls back on missing, stale, or failed locations. The supervisor starts the read-only rclone HTTP mount at `.teldrive-stable` and refuses an ordinary directory. WSL tests cover same-size mismatch, stale versions, primary failure, two backups with one readable, concurrent reads, and both sources missing. Startup is checked with a disposable server and a mock mount check. This was not run on the live Xiaomi library.

**Files:** Create `teldrive-module-zip/media_read_catalog.py` and `teldrive-module-zip/media_read_server.py` after Task 1 selects the mount technique. Modify `teldrive-module-zip/teldrive-immich.sh`, `service.sh`, and `customize.sh` as required for the new service and ZIP contents.

**Interfaces:** `VerifiedLocation` contains account ID, remote path, and verified object identity. `put_primary(relative_path, content_identity, location)` publishes the primary. `put_replica(relative_path, content_identity, location)` rejects a different identity. `read_range(relative_path, offset, length)` returns bytes from verified locations or raises a bounded read error.

- [ ] Add tests for a same-size mismatch, stale version identity, primary failure after open, two backup locations with only one readable, concurrent reads, and both sources missing. Assert returned ranges are identical to the expected bytes.
- [ ] Implement a transactional catalog behind those operations. Use a strong hash of the original and a remote version or equivalent evidence to detect replacements. Verify full bytes when the backend cannot supply comparable hashes. Keep verification outside the read fast path.
- [ ] Wire the proven mount and start/stop it in the module with a dedicated scratch/cache path. Fail startup if the stable path would resolve to an ordinary empty directory. Confirm a fresh start and restart with a disposable catalog.

### Task 3: Integrate mover, copy verification, and outage handling

**Candidate status:** Built mover and sweeper integration. The mover registers the primary checksum and version, then replaces the local original with a labeled link to the stable mount only after the stable path is readable by the Immich user. It keeps the original otherwise. Drives with a missing session are skipped while healthy splits continue. Journal entries tied to unavailable splits stay in place. Backup copies are registered as replicas only after a full-byte checksum match. Failed or replaced copies lose eligibility. The orphan sweep protects stable links and catalog paths on every account. WSL tests cover these cases plus retired-drive reassignment. This was not run on live accounts or the live library.

**Files:** Modify `teldrive-module-zip/immich-teldrive-mover.py`, `rclone_mount.py`, and `immich-teldrive-orphan-sweep.sh`.

**Interfaces:** The mover calls Task 2 to publish the primary before linking and publishes replicas after verification. The sweeper consults catalogued remote paths and existing upload links. Existing symlink handling remains usable until migration.

- [ ] Test an expired/missing-session split next to a healthy one. Assert no write is sent to the ineligible split and healthy writes continue. With no eligible splits, assert all originals remain. On confirmed retirement, test reassigning a local journaled original to a healthy split without removing the original before verification.
- [ ] Verify and register the primary's content identity, then atomically replace the local original with a labeled link to the stable mount after the Immich user can read it. Continue to accept legacy links.
- [ ] Keep existing backup copy jobs and record a replica only after it matches. Confirm a failed or partial copy cannot serve reads. Verify the orphan sweep protects files referenced through the stable mount, including files with an unavailable primary.

### Task 4: Connect, replace, and retire in the wizard

**Candidate status:** Account connection and retirement cleanup pass isolated regression tests. Retirement prepares a retry record before committing the new layout, then unmounts only retired rclone mounts, removes retired rclone configuration, revokes the exact managed key on Homedroid PostgreSQL, and removes retired destinations and mover assignments. Existing Telegram sessions without wizard-managed session IDs are preserved. Remote key revocation for external PostgreSQL remains pending for manual completion. The live configuration and library have not been changed.

**Files:** Modify `teldrive-module-zip/wizard-server.py`, `wizard.html`, and `layout-apply.py`.

**Interfaces:** A staged connection binds the app account ID, verified Telegram user ID, role, and remote ID. Apply consumes a verified staged connection and a preview. The current connection stays usable while a replacement is prepared.

- [ ] Test first-run Connect with one split, same-account Reconnect retaining its key, a successful login with a stale wrong-owner key, and Remove followed by Add in the same row. Assert wrong-owner Apply is refused and the previous active layout survives.
- [ ] Wrap existing login and key creation in Connect and Reconnect actions. Use a new remote on Replace. Ensure verified ownership is checked again before Apply.
- [ ] Use the current layout preview/copy/apply machinery for Replace and Retire. Show source, destination, recoverable and missing counts, and progress. Test a retry after interruption and a failed replacement with an intact old mapping.
- [ ] Test permanently lost split retirement without its session. Require explicit acknowledgement of missing files, preserve their Immich records, retain their known locations, and resolve or keep safe any pending local originals. Verify the replacement backup seeds from healthy splits and verified replicas.

### Task 5: Migration, encrypted recovery, and rollback

**Candidate status:** Built `media_migration.py`, layout-apply commands `--migrate-stable` and `--rollback-stable` with optional `--limit`, catalog export in `configs.tar.gz.enc` as `media-catalog.json`, and catalog import on restore. Old bundles without a catalog keep legacy links. Migration snapshots old link targets and catalog state before switching, enrolls legacy files by full checksum after confirmation, and converts links only after the stable path is readable. Rollback restores old targets and re-applies owner and SELinux labels where present. WSL tests cover legacy links, partial batch conversion and resume, interruption between catalog and link updates, rollback, and old bundles. The exact candidate ZIP (SHA-256 `d4d52656afcf524cc6c9927360afaad2fdbb09f1707aa200b908eb9e361b049d`) passed isolated Magisk customization on the Xiaomi and contained all four new modules. A live reboot migration was not run.

**Files:** Modify `teldrive-module-zip/backup-engine.py` and `layout-apply.py`. Use the existing recovery bundle and installer.

**Interfaces:** The encrypted config bundle carries the catalog snapshot together with the symlink manifest. Older bundles without a catalog retain direct split links. Migration snapshots the old links and catalog before switching.

- [ ] Test legacy links/bundles, partial stable link conversion, and interruption between catalog and link updates. Assert rollback can restore the old mapping and destination SELinux labels without changing Immich paths.
- [ ] Wire catalog export/import and staged migration. Activate links only after the stable path is readable by the Immich UID. Verify retry and rollback across reboot on dummy files.
- [ ] Build and test the exact ZIP in isolation. Record the Android test, source and ZIP hash, rollback steps, and the behavior of a read when all accounts or Teldrive are unavailable. Live migration and release require a separate rollout decision after reviewing the isolated results.
