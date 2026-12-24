#!/system/bin/sh
# Early boot: make sure /etc/resolv.conf has nameservers for Teldrive.
MODDIR="${0%/*}"
[ -f "${MODDIR}/env.sh" ] && . "${MODDIR}/env.sh"

RESOLV="${TD_RESOLV:-${MODDIR}/etc/resolv.conf}"
if [ ! -s "${RESOLV}" ]; then
  mkdir -p "$(dirname "${RESOLV}")" 2>/dev/null
  printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' > "${RESOLV}" 2>/dev/null
fi

# The module ships system/etc/resolv.conf so Magisk overlays /etc/resolv.conf.
# Recreate it if it is missing, so the overlay has a file on the next boot.
if [ ! -s "${MODDIR}/system/etc/resolv.conf" ]; then
  mkdir -p "${MODDIR}/system/etc" 2>/dev/null
  printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' > "${MODDIR}/system/etc/resolv.conf" 2>/dev/null
fi

# The Magisk overlay normally provides /etc/resolv.conf. If it did not apply,
# bind-mount our copy (best effort; /etc may be a symlink to /system/etc).
if [ -s "${RESOLV}" ] && [ -f /etc/resolv.conf ]; then
  if ! grep -qs '^nameserver' /etc/resolv.conf; then
    mount --bind "${RESOLV}" /etc/resolv.conf 2>/dev/null
  fi
fi
exit 0
