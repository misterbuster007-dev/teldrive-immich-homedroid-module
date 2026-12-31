"""Staged migration of Immich upload links to the stable read mount.

The old link target and the catalog are snapshotted before any link changes.
A file is converted only after its catalog identity is published (when needed)
and the Immich user can read its stable path. Old links stay usable while the
migration is incomplete or after a rollback.
"""
import hashlib
import json
import os
import shlex
import subprocess
import time

from media_read_catalog import CatalogError, MediaCatalog, safe_relative, version_for_stat
from media_read_mount import STABLE_NAME, readable_as_immich, stable_dir, stable_file_path


class MigrationError(RuntimeError):
    pass


def sha256_file(path, chunk=1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _label_for(parent):
    if not os.path.exists("/system/bin/getprop"):
        return None
    try:
        output = subprocess.check_output(["ls", "-dZ", parent], text=True, timeout=5)
        for token in output.split():
            if token.startswith("u:object_r:"):
                return token
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _swap_link(link_path, target):
    parent = os.path.dirname(link_path)
    old = os.lstat(link_path) if os.path.lexists(link_path) else None
    tmp = link_path + ".stable-new-link"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(os.path.relpath(target, parent), tmp)
    try:
        if old is not None:
            os.chown(tmp, old.st_uid, old.st_gid, follow_symlinks=False)
        label = _label_for(parent)
        if label:
            subprocess.run(["chcon", "-h", label, tmp], check=True, timeout=5)
        os.replace(tmp, link_path)
    finally:
        if os.path.islink(tmp):
            os.unlink(tmp)


def _write_json(path, data):
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    os.replace(temp, path)


class LinkMigration:
    def __init__(self, storage, upload, state, catalog_path, accounts, snapshot_path=None,
                 verify_stable=None, check_mounted=None, log=None, before_swap=None):
        self.storage = storage
        self.upload = upload
        self.state = state
        self.catalog_path = catalog_path
        self.accounts = accounts
        self.snapshot_path = snapshot_path or os.path.join(state, "stable-migration.json")
        self.verify_stable = verify_stable or (
            lambda path, rel, size: readable_as_immich(path, size))
        self.check_mounted = check_mounted
        self.log = log or (lambda message: None)
        self.before_swap = before_swap

    def graph(self):
        accounts = self.accounts.get("accounts", []) or []
        primaries = {a["mount"]: a for a in accounts
                  if a.get("role") == "primary" and a.get("mount") and a.get("rclone_remote")}
        return accounts, primaries

    def classify(self, link_path):
        target = os.readlink(link_path)
        base = os.path.dirname(link_path)
        resolved = target if os.path.isabs(target) else os.path.normpath(os.path.join(base, target))
        storage = os.path.normpath(self.storage)
        if not resolved.startswith(storage + os.sep):
            return None
        rest = resolved[len(storage) + 1:]
        parts = rest.split(os.sep, 1)
        if len(parts) != 2:
            return None
        top, tail = parts
        if top == STABLE_NAME:
            return ("stable", tail)
        marker = "/" + top + "/immich/upload/"
        full = "/" + rest
        if marker in full:
            rel = full.split("/" + top + "/immich/upload/", 1)[1]
            return ("legacy", top, rel)
        return None

    def all_links(self):
        found = []
        if not os.path.isdir(self.upload):
            return found
        for root, _dirs, files in os.walk(self.upload):
            for name in files:
                path = os.path.join(root, name)
                if os.path.islink(path):
                    found.append(path)
        return sorted(found)

    def _load_snapshot(self, catalog, write=True):
        try:
            with open(self.snapshot_path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get("links"), dict):
                return data
        except (OSError, ValueError):
            pass
        data = {"version": 1, "created": time.time(),
                "catalog": catalog.export_data() if catalog else None,
                "links": {}}
        if write:
            _write_json(self.snapshot_path, data)
        return data

    def _publish_catalog_entry(self, catalog, rel, mount, account):
        """Enroll a legacy file after full byte verification, once."""
        entry = catalog.get_file(rel)
        if entry:
            return entry
        source = os.path.join(self.storage, mount, "immich", "upload", *rel.split("/"))
        try:
            info = os.stat(source)
            if not os.path.isfile(source) or info.st_size < 0:
                raise OSError("source is not a regular file")
            checksum = sha256_file(source)
            version = version_for_stat(info)
            catalog.put_primary(rel, checksum, info.st_size, account["id"],
                                account["rclone_remote"], rel, version)
        except (OSError, CatalogError) as error:
            raise MigrationError(f"Cannot verify {rel}: {error}") from error
        return catalog.get_file(rel)

    def migrate(self, limit=None, plan=False, video_first=False, owner=None, max_source_bytes=None,
                refresh_stable=None):
        catalog_exists = os.path.exists(self.catalog_path)
        catalog = MediaCatalog(self.catalog_path) if (catalog_exists or not plan) else None
        _accounts, primaries = self.graph()
        if self.check_mounted is not None and not self.check_mounted():
            raise MigrationError("The stable read mount is not active.")
        snapshot = self._load_snapshot(catalog, write=not plan)
        if not plan:
            _write_json(self.snapshot_path, snapshot)
        result = {"converted": 0, "already": 0, "skipped": 0, "failed": 0, "plan": plan}
        processed = 0
        links = self.all_links()
        if video_first:
            links.sort(key=lambda path: os.path.splitext(path)[1].lower()
                       not in {".mp4", ".mov", ".m4v", ".mkv", ".webm"})
        for link_path in links:
            if limit is not None and processed >= limit:
                break
            rel_upload = os.path.relpath(link_path, self.upload).replace(os.sep, "/")
            if owner is not None and rel_upload.split("/", 1)[0] != owner:
                continue
            try:
                safe_relative(rel_upload)
            except CatalogError:
                result["skipped"] += 1
                continue
            kind = self.classify(link_path)
            if not kind:
                result["skipped"] += 1
                continue
            if kind[0] == "stable":
                result["already"] += 1
                continue
            _, mount, rel = kind
            if rel != rel_upload:
                result["skipped"] += 1
                self.log(f"skip link with mismatched path {rel_upload}")
                continue
            account = primaries.get(mount)
            if not account:
                result["skipped"] += 1
                self.log(f"skip link to non-primary mount {mount}: {rel_upload}")
                continue
            if max_source_bytes is not None:
                try:
                    if os.stat(link_path).st_size > max_source_bytes:
                        result["skipped"] += 1
                        continue
                except OSError:
                    result["skipped"] += 1
                    continue
            processed += 1
            try:
                if plan:
                    entry = catalog.get_file(rel) if catalog is not None else None
                    if entry:
                        stable_path = stable_file_path(self.storage, rel)
                        if not self.verify_stable(stable_path, rel, entry["size"]):
                            raise MigrationError("stable path is not readable")
                    elif not os.path.isfile(link_path):
                        raise MigrationError("legacy target is not readable")
                    result["converted"] += 1
                    continue
                entry = self._publish_catalog_entry(catalog, rel, mount, account)
                stable_path = stable_file_path(self.storage, rel)
                readable = self.verify_stable(stable_path, rel, entry["size"])
                if not readable and refresh_stable:
                    refresh_stable()
                    readable = self.verify_stable(stable_path, rel, entry["size"])
                if not readable:
                    raise MigrationError("stable path is not readable as the Immich user")
                old_target = os.readlink(link_path)
                info = os.lstat(link_path)
                snapshot["links"][rel_upload] = {
                    "old_target": old_target, "uid": info.st_uid, "gid": info.st_gid}
                # Write the old mapping before switching the link.
                _write_json(self.snapshot_path, snapshot)
                if self.before_swap:
                    self.before_swap(rel_upload)
                _swap_link(link_path, stable_path)
                result["converted"] += 1
                if result["converted"] % 20 == 0:
                    self.log(f"Stable migration converted {result['converted']} links so far")
            except (OSError, MigrationError, CatalogError) as error:
                result["failed"] += 1
                self.log(f"kept legacy link for {rel_upload}: {error}")
        if not plan:
            snapshot["updated"] = time.time()
            snapshot.pop("in_progress", None)
            _write_json(self.snapshot_path, snapshot)
        return result

    def rollback(self, plan=False):
        try:
            with open(self.snapshot_path, encoding="utf-8") as handle:
                snapshot = json.load(handle)
        except (OSError, ValueError):
            return {"restored": 0, "failed": 0, "plan": plan}
        result = {"restored": 0, "failed": 0, "plan": plan}
        for rel, item in (snapshot.get("links") or {}).items():
            try:
                safe_relative(rel)
            except CatalogError:
                result["failed"] += 1
                continue
            link_path = os.path.join(self.upload, *rel.split("/"))
            old_target = item.get("old_target")
            if not old_target:
                result["failed"] += 1
                continue
            kind = self.classify(link_path) if os.path.islink(link_path) else None
            if kind and kind[0] != "stable":
                # Link is already back on a legacy path.
                result["restored"] += 1
                continue
            if not kind and os.path.lexists(link_path):
                result["failed"] += 1
                continue
            if plan:
                result["restored"] += 1
                continue
            try:
                parent = os.path.dirname(link_path)
                os.makedirs(parent, exist_ok=True)
                tmp = link_path + ".stable-old-link"
                if os.path.lexists(tmp):
                    os.unlink(tmp)
                os.symlink(old_target, tmp)
                try:
                    if "uid" in item and "gid" in item:
                        os.chown(tmp, item["uid"], item["gid"], follow_symlinks=False)
                    label = _label_for(parent)
                    if label:
                        subprocess.run(["chcon", "-h", label, tmp], check=True, timeout=5)
                    os.replace(tmp, link_path)
                finally:
                    if os.path.islink(tmp):
                        os.unlink(tmp)
                result["restored"] += 1
            except OSError as error:
                result["failed"] += 1
                self.log(f"rollback failed for {rel}: {error}")
        if not plan:
            snapshot["rolled_back"] = time.time()
            _write_json(self.snapshot_path, snapshot)
        return result
