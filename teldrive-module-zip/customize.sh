# shellcheck shell=busybox
# shellcheck disable=SC2034

SKIPUNZIP=1

main() {
  local temp
  local tarball="cpython-arm64.tar.xz"

  cd "${MODPATH}" || abort "! Failed to change directory to module path"

  # Unzip initial files
  if ! unzip "${ZIPFILE}" module.prop env.sh post-fs-data.sh service.sh uninstall.sh cpython-arm64.tar.xz cacert.pem teldrive-immich.sh immich-teldrive-mover.sh immich-teldrive-orphan-sweep.sh layout-apply.py wizard-server.py wizard.html accounts.json.template fusermount3 >/dev/null 2>&1; then
    abort "! Failed to extract initial module files from ZIP"
  fi

  . ./env.sh || abort "! Failed to load environment configurations"

  # Extract CPython
  temp=$(mktemp -d -p "${TMPDIR:-/tmp}") || abort "! Failed to create temporary directory"

  ui_print "- Extracting CPython build..."
  ui_print "  This may take a while..."

  if ! unzip -p "${ZIPFILE}" "${tarball}" | tar -xJC "${temp}" --strip-components 1; then
    abort "! Failed to extract CPython build"
  fi

  mkdir -p "${PYTHONHOME}"
  ui_print "- Installing CPython..."

  if ! find "${temp}" -mindepth 1 -maxdepth 1 -exec mv {} "${PYTHONHOME}/" +; then
    rm -rf "${PYTHONHOME}"
    abort "! Failed to install CPython"
  fi

  rm -rf "${temp}"

  # Install fusermount3 so rclone can mount without the rclone.mount module
  if [ -f "${MODPATH}/fusermount3" ]; then
    mkdir -p "${TD_PREFIX:-/data/data/com.termux/files/usr}/bin"
    cp -f "${MODPATH}/fusermount3" "${TD_PREFIX:-/data/data/com.termux/files/usr}/bin/fusermount3"
    chmod 755 "${TD_PREFIX:-/data/data/com.termux/files/usr}/bin/fusermount3"
  fi

  # Set permissions
  chown -Rf root:root "${PYTHONHOME}"

  # Move cacert
  mkdir -p "${PYTHONHOME}/etc/ssl"
  mv -f cacert.pem "${PYTHONHOME}/etc/ssl/cacert.pem"

  # Create dirs
  mkdir -p "${HOME}/.tmp" "${HOME}/.config" "${HOME}/.cache"

  # Install scripts to module path (already there from unzip)
  chmod 755 "${MODPATH}/teldrive-immich.sh" "${MODPATH}/immich-teldrive-mover.sh" "${MODPATH}/immich-teldrive-orphan-sweep.sh"
  chmod 644 "${MODPATH}/layout-apply.py" "${MODPATH}/wizard-server.py" "${MODPATH}/wizard.html"
  chmod 600 "${MODPATH}/accounts.json.template"

  # Symlink python to a known location
  ln -sf "${PYTHONHOME}/bin/python3" "${MODPATH}/python3"

  # Write uninstall
  echo "rm -rf '${HOME}'" > "${MODPATH}/uninstall.sh"

  ui_print "- Installation complete!"
  ui_print "  Python: ${PYTHONHOME}/bin/python3"
  ui_print "  Reboot to start the service."
}

main