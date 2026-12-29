"""Clean up connections after a committed layout change."""

import configparser
import hashlib
import os
import tempfile


def managed_remotes(accounts):
    return {account.get("rclone_remote") for account in accounts if account.get("rclone_remote")}


def retirement_records(previous, active, config_path):
    config = configparser.ConfigParser(interpolation=None)
    config.read(config_path, encoding="utf-8")
    retained = managed_remotes(active)
    records = []
    for account in previous:
        remote = account.get("rclone_remote")
        if not remote or remote in retained:
            continue
        record = {field: account[field] for field in ("id", "mount", "rclone_remote", "telegram_username") if field in account}
        key = config.get(remote, "api_key", fallback="")
        digest = account.get("key_digest") or (hashlib.sha256(key.encode()).hexdigest() if key else "")
        if digest:
            record["key_digest"] = digest
        records.append(record)
    return records


def cleanup_retired_accounts(previous, active, config_path, unmount, revoke):
    config = configparser.ConfigParser(interpolation=None)
    config.read(config_path, encoding="utf-8")
    pending = []
    changed = False
    active_mounts = {account.get("mount") for account in active}
    for account in retirement_records(previous, active, config_path):
        remote = account["rclone_remote"]
        mount = account.get("mount")
        try:
            if mount and mount not in active_mounts:
                unmount(mount)
        except OSError:
            pending.append(account)
            continue

        digest = account.get("key_digest")
        try:
            if digest:
                revoke(account, digest)
        except OSError:
            pending.append(account)
        # A retry needs only the key fingerprint. Keep retired secrets out of
        # the live config even when the server could not revoke them immediately.
        if config.remove_section(remote):
            changed = True
    if changed:
        fd, temp = tempfile.mkstemp(dir=os.path.dirname(os.fspath(config_path)))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                config.write(handle)
            os.replace(temp, config_path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
    return pending
