# shellcheck shell=sh
# Module paths. All runtime data lives under $TD_HOME so the module does not
# need Termux. Termux paths are only used for migration and as a fallback.

export TD_HOME="/data/adb/teldrive-immich"
export TD_STATE="${TD_HOME}/.state"
export TD_CONFIG="${TD_HOME}/.teldrive/config.toml"
export TD_RCONF="${TD_HOME}/etc/rclone.conf"
export TD_RESOLV="${TD_HOME}/etc/resolv.conf"
export TD_TELDRIVE="${TD_HOME}/bin/teldrive"
export TD_RCLONE="${TD_HOME}/bin/rclone"
export TD_PROOT="${TD_HOME}/bin/proot"
export TD_FUSERMOUNT="${TD_HOME}/bin/fusermount3"
export TD_ACCOUNTS="/data/adb/modules/teldrive-immich/accounts.json"
export TD_STORAGE="/data/user/0/dev.homedroid/files/appdata/immich/storage"
export TD_LOG="/data/adb/modules/teldrive-immich/supervisor.log"

export TD_TERMUX_HOME="/data/data/com.termux/files/home"
export TD_TERMUX_PREFIX="/data/data/com.termux/files/usr"

export HOME="${TD_HOME}"

export PYTHONHOME="${HOME}/usr"

export PATH="${TD_HOME}/bin:${HOME}/usr/bin:${HOME}/.local/bin:${PATH}"
export LD_LIBRARY_PATH="${HOME}/usr/lib:${LD_LIBRARY_PATH}"

export PIP_ROOT_USER_ACTION="ignore"

export SSL_CERT_FILE="${PYTHONHOME}/etc/ssl/cacert.pem"

export XDG_BIN_HOME="${HOME}/.local/bin"
export XDG_CACHE_HOME="${HOME}/.cache"
export XDG_CONFIG_HOME="${HOME}/.config"
export XDG_DATA_HOME="${HOME}/.local/share"
export XDG_STATE_HOME="${HOME}/.local/state"

mkdir -p "${HOME}/.tmp" 2>/dev/null
export TMPDIR="${HOME}/.tmp"
export TELDRIVE_TMPDIR="${HOME}/.tmp"
# proot uses /tmp by default, which does not exist on Android.
export PROOT_TMP_DIR="${HOME}/.tmp"

hash -r 2>/dev/null
