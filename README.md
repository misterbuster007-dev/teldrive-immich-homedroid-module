# teldrive-immich-homedroid-module

Magisk/KernelSU module for Homedroid. It runs one Teldrive process for many Telegram accounts, splits or backs up files for Immich, and includes a local web wizard. It does not need Termux.

## What is in the zip

- One module zip with all needed files: patched `rclone`, `teldrive`, bundled Python, `proot` support, `fusermount3`, mover, orphan sweeper, and the wizard.
- A clean installer. It does not copy old Termux files. It creates new keys on a fresh setup.

## Install

1. Remove the old module and old module data if you want a clean start. See "Clean start" below.
2. Install the module zip in Magisk or KernelSU.
3. Reboot the phone.
4. Open the wizard on the phone: `http://127.0.0.1:8091/`.
5. On first use, create a wizard username and password. This login is separate from Telegram. After that, log in with it.

The wizard listens on all interfaces on port `8091`, so it also works from Tailscale and your local network. Use the phone's Tailscale IP or MagicDNS name, for example `http://100.x.x.x:8091/`. Keep the wizard login private. You can set `TD_WIZARD_HOST=127.0.0.1` if you want localhost only.

## What you need before you start

### 1. Your own Telegram app

Do not use another person's Telegram app ID.

1. Open https://my.telegram.org.
2. Log in with your Telegram phone number.
3. Open "API development tools".
4. Create an app if you do not have one.
5. Copy the API ID (a number) and the API hash.

Put them in the wizard first-run form. Each Telegram account still logs in with its own phone number and code in the wizard.

### 2. A Supabase database

Teldrive keeps its file index in Postgres. Supabase gives you a hosted Postgres database.

1. Create a new free project at https://supabase.com.
2. Wait until the project is ready.
3. Click **Connect** at the top of the project page.
4. Choose "Transaction pooler". It uses port 6543 and works on IPv4.
5. Replace `[YOUR-DATABASE-PASSWORD]` in the URI with your database password. Copy the full URI.
6. Paste the URI in the wizard. The wizard adds the needed parameters.

If your password contains special characters such as `@`, `?`, `#`, `/`, `&`, `%`, or a space, paste it as it is. The wizard encodes the password for you. Do not encode it by hand.

Supabase only shows the URI with a placeholder, not your password. You set the password when you create the project. If you forgot it, reset it in Supabase under Settings, Database.

The Supabase project is the file index. Telegram holds the file chunks. The wizard key backup only saves `config.toml`. It does not save your photos or the file index. If you move to a new phone, you need the same Supabase database and the old `config.toml` keys (or restore the keys in the wizard).

### Warning: do not reuse an old Supabase project with new keys

If you reuse an old Supabase project and do not restore the old config:
- Old file rows stay in that database.
- A new first-run makes new keys. Old rows may become unreadable.
- Old Telegram chunks become orphaned in practice, because the new keys and index cannot read them.
- A new file with the same path can conflict with an old row. Teldrive does not merge them.
- The orphan sweeper can delete old files that become visible but have no Immich link after 7 days.

For a clean setup, use a new Supabase project. If you want the old files, restore the old config keys or keep the old config.

### Rclone config location

The module keeps rclone remotes in `/data/adb/teldrive-immich/etc/rclone.conf`. After you log in to an account in the wizard, the wizard writes that account's remote there. If the file is missing and an old Termux config exists at `/data/data/com.termux/files/home/.config/rclone/rclone.conf`, the supervisor and the wizard copy it into the module path at start.

## Split and backup accounts

Each Telegram account has a role.

- **split**: stores files. Each new file goes to the split account with the least bytes. Every split account is mounted with rclone so Immich can read it.
- **backup**: gets a full copy of every split account. It is not mounted. Use it to keep a second copy.

You need at least one split account. You can have 1 to 10 accounts. Add accounts in the wizard, type the Telegram username (without `@`), and save the layout. The wizard adds the username to Teldrive allowed users and restarts Teldrive. After you add, remove, or change an account, use **Preview storage change**, then **Apply storage change**.

The module uses one Teldrive process for all accounts. Teldrive keeps the accounts separate by user.

## First setup in the wizard

1. **First run**: enter your Telegram API ID, API hash, and Supabase database URL. Click **Create config and start Teldrive**.
2. **Choose your setup**: choose split and backup accounts. Save the layout.
3. **Log in with Telegram**: pick an account, enter its phone number with country code, then enter the Telegram code and two-step password if asked. Login creates the real rclone remote for that account.
4. **Back up keys**: optional. Create the `teldrive_keys` table in Supabase first. Then enter the Supabase URL, API key, and a password of at least 6 characters. Click **Back up keys**. The wizard saves an encrypted copy of `config.toml`.
5. **Restore keys**: use this on a clean install. It reads the newest saved config and overwrites the config file on the phone. Restart the phone or module after restore. Restore is manual. It does not run on startup.
6. **Advanced and diagnostics**: closed at the bottom of the page. Use it only to repair or test an rclone remote, or to show diagnostics. Split accounts must have a working remote because they are mounted for Immich.

Secrets are not shown in the wizard. The backup password is not stored. The wizard has its own username and password, made on first use. The session uses an HttpOnly cookie for 7 days.

## Missing or reset Immich storage

The module does not create the main Immich storage folder. It waits for Immich to create its own folder and files, owned by `10276`.

If the storage folder is missing, empty, or has the wrong owner, the module logs a warning in `supervisor.log` and pauses mounts, the mover, and the sweeper. Teldrive and the wizard can stay up. The supervisor checks again every 60 seconds. When valid Immich storage is back, it mounts the split accounts and resumes the mover and sweeper by itself. No reboot or reinstall is needed.

Do not delete Immich storage while the module is running. Remove or disable the module first.

## Clean start

To remove the module and its data:
1. Remove the module in Magisk or KernelSU.
2. Reboot.
3. If needed, delete old files:
   - `/data/adb/modules/teldrive-immich`
   - `/data/adb/teldrive-immich`
4. Reboot again.
5. Install the module zip.

Do not delete your Immich storage unless you have a backup.

## Files and logs

- Module data: `/data/adb/teldrive-immich`
- Module folder: `/data/adb/modules/teldrive-immich`
- Config: `/data/adb/teldrive-immich/.teldrive/config.toml`
- Accounts: `/data/adb/modules/teldrive-immich/accounts.json`
- Mover log: `/data/adb/teldrive-immich/immich-teldrive-mover.log`
- Supervisor log: `/data/adb/modules/teldrive-immich/supervisor.log`

The orphan sweeper deletes remote files under `immich/upload` when no Immich symlink points to them and they are older than 7 days. It runs at most once per day and only when a split mount is active.
