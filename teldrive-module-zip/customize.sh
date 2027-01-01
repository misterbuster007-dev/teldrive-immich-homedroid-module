# shellcheck shell=busybox
# shellcheck disable=SC2034

SKIPUNZIP=1

main() {
  local temp
  local tarball="cpython-arm64.tar.xz"

  cd "${MODPATH}" || abort "! Failed to change directory to module path"

  # Unzip initial files
  # uninstall.sh is generated below with the installed data path.
  if ! unzip "${ZIPFILE}" module.prop env.sh post-fs-data.sh service.sh cpython-arm64.tar.xz cacert.pem teldrive-immich.sh immich-teldrive-mover.sh immich-teldrive-mover.py immich-teldrive-orphan-sweep.sh immich-media-detect.py immich-media-watch.py immich-ml.py telegram_common.py telegram-bot.py telegram_recovery.py telegram-recovery-deps.zip layout-apply.py storage_retirement.py media_read_catalog.py media_read_server.py media_read_mount.py media_migration.py storage_progress.py storage_switch_job.py replica_backfill.py replica_batch.py replica_index.py telegram_replication.py rclone_mount.py backup-engine.py wizard-server.py wizard.html td-unlock.html accounts.json.template fusermount3 rclone-arm64 teldrive-arm64 system/etc/resolv.conf >/dev/null 2>&1; then
    abort "! Failed to extract initial module files from ZIP"
  fi
  for required in env.sh cpython-arm64.tar.xz rclone-arm64 teldrive-arm64 fusermount3; do
    [ -s "${MODPATH}/${required}" ] || abort "! Module ZIP is missing ${required}"
  done

  . ./env.sh || abort "! Failed to load environment configurations"

  # Create dirs before mktemp (TMPDIR points into TD_HOME)
  mkdir -p "${TD_HOME}/.tmp" "${TD_HOME}/.config" "${TD_HOME}/.cache" \
           "${TD_HOME}/bin" "${TD_HOME}/etc" "${TD_HOME}/.teldrive" "${TD_STATE}"

  # Code lives only in the module folder. Remove stale code copies from TD_HOME.
  rm -f "${TD_HOME}/immich-teldrive-mover.sh" "${TD_HOME}/immich-teldrive-mover.py" \
        "${TD_HOME}/immich-media-detect.py" "${TD_HOME}/immich-media-watch.py" \
        "${TD_HOME}/telegram_common.py" "${TD_HOME}/telegram-bot.py" \
        "${TD_HOME}/immich-teldrive-orphan-sweep.sh" "${TD_HOME}/layout-apply.py" \
        "${TD_HOME}/backup-engine.py"

  # Extract CPython
  temp=$(mktemp -d -p "${TMPDIR:-/tmp}") || abort "! Failed to create temporary directory"

  ui_print "- Extracting CPython build..."
  ui_print "  This may take a while..."

  if ! unzip -p "${ZIPFILE}" "${tarball}" | tar -xJC "${temp}" --strip-components 1; then
    abort "! Failed to extract CPython build"
  fi

  # Replace an old CPython tree so a reinstall over an existing module works.
  rm -rf "${PYTHONHOME}"
  mkdir -p "${PYTHONHOME}"
  ui_print "- Installing CPython..."

  if ! find "${temp}" -mindepth 1 -maxdepth 1 -exec mv {} "${PYTHONHOME}/" +; then
    rm -rf "${PYTHONHOME}"
    abort "! Failed to install CPython"
  fi

  rm -rf "${temp}"

  # fusermount3 goes into the module bin so rclone can mount without
  # another module.
  if [ -f "${MODPATH}/fusermount3" ]; then
    cp -f "${MODPATH}/fusermount3" "${TD_HOME}/bin/fusermount3"
    chmod 755 "${TD_HOME}/bin/fusermount3"
  fi

  # Ship the patched rclone and teldrive binaries so the module does not
  # depend on another app or on a download.
  if [ -f "${MODPATH}/rclone-arm64" ]; then
    cp -f "${MODPATH}/rclone-arm64" "${TD_RCLONE}"
    chmod 755 "${TD_RCLONE}"
  fi
  if [ -f "${MODPATH}/teldrive-arm64" ]; then
    cp -f "${MODPATH}/teldrive-arm64" "${TD_TELDRIVE}"
    chmod 755 "${TD_TELDRIVE}"
  fi

  # Set permissions
  chown -Rf root:root "${PYTHONHOME}"

  # Move cacert
  mkdir -p "${PYTHONHOME}/etc/ssl"
  mv -f cacert.pem "${PYTHONHOME}/etc/ssl/cacert.pem"

  # resolv.conf for Teldrive (module copy)
  if [ ! -s "${TD_RESOLV}" ]; then
    printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' > "${TD_RESOLV}"
  fi

  # Install scripts
  chmod 755 "${MODPATH}/teldrive-immich.sh" "${MODPATH}/immich-teldrive-mover.sh" "${MODPATH}/immich-teldrive-orphan-sweep.sh"
  chmod 644 "${MODPATH}/layout-apply.py" "${MODPATH}/storage_retirement.py" "${MODPATH}/media_read_catalog.py" "${MODPATH}/media_read_server.py" "${MODPATH}/media_read_mount.py" "${MODPATH}/media_migration.py" "${MODPATH}/storage_progress.py" "${MODPATH}/rclone_mount.py" "${MODPATH}/backup-engine.py" "${MODPATH}/wizard-server.py" "${MODPATH}/wizard.html" "${MODPATH}/td-unlock.html" "${MODPATH}/system/etc/resolv.conf"
  chmod 600 "${MODPATH}/accounts.json.template"

  # Code lives only in the module folder. TD_HOME holds state only.
  # Keep a template copy in TD_HOME for first-run account creation.
  cp -f "${MODPATH}/accounts.json.template" "${TD_HOME}/accounts.json.template"
  chmod 644 "${TD_HOME}/accounts.json.template"

  if [ ! -f "${TD_HOME}/accounts.json" ]; then
    cp -f "${MODPATH}/accounts.json.template" "${TD_HOME}/accounts.json"
    chmod 600 "${TD_HOME}/accounts.json"
  fi

  # Move a saved role from the retired split value to primary.
  for acct_file in "${TD_HOME}/accounts.json" "${TD_STATE}/layout-pending.json" "${TD_STATE}/layout-pending.json.applying"; do
    [ -f "$acct_file" ] || continue
    sed -i 's/"role"[[:space:]]*:[[:space:]]*"split"/"role": "primary"/g' "$acct_file"
  done

  # Proot comes from Homedroid. Copy it into the module bin if it is there.
  if [ -f "/data/user/0/dev.homedroid/files/bin/proot" ]; then
    cp -f "/data/user/0/dev.homedroid/files/bin/proot" "${TD_PROOT}"
    chmod 755 "${TD_PROOT}"
  fi

  # Symlink python to a known location
  ln -sf "${PYTHONHOME}/bin/python3" "${MODPATH}/python3"

  # Write uninstall
  echo "rm -rf '${TD_HOME}'" > "${MODPATH}/uninstall.sh"

  ui_print "- Installation complete!"
  ui_print "  Python: ${PYTHONHOME}/bin/python3"
  ui_print "  Home:   ${TD_HOME}"
  ui_print "  Reboot to start the service."
}

main
