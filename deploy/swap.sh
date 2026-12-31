# shellcheck shell=bash
# Swap space locked with a key made at each start and never written down.
# Sourced by deploy.sh.
#
# Memory that does not fit is written to the swap file, whatever it holds. Unlocked, it
# stays readable on the disk, and in every copy of the disk the provider takes.

SWAP_NAME="${SWAP_NAME:-${SITE_NAME}-swap}"
SWAP_FILE="${SWAP_FILE:-/${SITE_NAME}.swap}"
FSTAB="${FSTAB:-/etc/fstab}"
CRYPTTAB="${CRYPTTAB:-/etc/crypttab}"

_open_swap() { # as systemd does from CRYPTTAB at each start
  cryptsetup open --type plain --cipher aes-xts-plain64 --key-size 512 --sector-size 4096 \
    --key-file /dev/urandom "${SWAP_FILE}" "${SWAP_NAME}" \
    && mkswap "/dev/mapper/${SWAP_NAME}" >/dev/null && swapon "/dev/mapper/${SWAP_NAME}"
}

_swap_is_locked() { # ours is open and in use
  local device; device="$(readlink -e "/dev/mapper/${SWAP_NAME}")" || return 1
  grep -q "^${device}[[:space:]]" "${SWAPS:-/proc/swaps}"
}

lock_swap() { # replaces plain swap files; a swap partition is the owner's to change
  local plain size_mb free_mb
  plain="$(swapon --show=NAME,TYPE --noheadings 2>/dev/null | awk '$2 == "file" {print $1}')"
  if _swap_is_locked; then # a deploy before this one got as far as here
    _name_swap; _retire_plain_swap "${plain}"
    return 0
  fi
  if [ -z "${plain}" ]; then
    grep -q "^${SWAP_NAME}[[:space:]]" "${CRYPTTAB}" 2>/dev/null || return 0
    cryptsetup close "${SWAP_NAME}" 2>/dev/null || true
    _open_swap || warn "this server has no swap: ${SWAP_FILE} could not be opened"
    return 0
  fi
  if ! command -v cryptsetup >/dev/null 2>&1 && ! ensure_installed cryptsetup cryptsetup; then
    warn "swap stays readable on the disk: cryptsetup is not available"
    return 0
  fi
  size_mb="$(swapon --show=NAME,TYPE,SIZE --bytes --noheadings | awk '$2 == "file" {s += $3} END {print int(s / 1048576)}')"
  free_mb="$(df -Pm "$(dirname "${SWAP_FILE}")" | awk 'NR == 2 {print $4}')"
  if [ "${free_mb}" -lt "$((size_mb + 2048))" ]; then
    warn "swap stays readable on the disk: replacing it needs $((size_mb + 2048)) MB free and there are ${free_mb}"
    return 0
  fi

  # The new one is in use before the old one goes, so nothing has to fit into memory.
  log "locking swap space (${size_mb} MB)"
  (umask 077; fallocate -l "${size_mb}M" "${SWAP_FILE}" || dd if=/dev/zero of="${SWAP_FILE}" bs=1M count="${size_mb}" status=none)
  chmod 600 "${SWAP_FILE}"
  if ! _open_swap; then
    cryptsetup close "${SWAP_NAME}" 2>/dev/null || true
    rm -f "${SWAP_FILE}"
    warn "swap stays readable on the disk: this kernel would not lock it"
    return 0
  fi
  _name_swap
  _retire_plain_swap "${plain}"
  log "swap space is locked"
}

_name_swap() { # what opens it at the next start
  sed -i "/^${SWAP_NAME}[[:space:]]/d" "${CRYPTTAB}" 2>/dev/null || true
  echo "${SWAP_NAME} ${SWAP_FILE} /dev/urandom plain,swap,nofail,cipher=aes-xts-plain64,size=512,sector-size=4096" >> "${CRYPTTAB}"
  grep -q "^/dev/mapper/${SWAP_NAME}[[:space:]]" "${FSTAB}" \
    || echo "/dev/mapper/${SWAP_NAME} none swap sw,nofail 0 0" >> "${FSTAB}"
  systemctl daemon-reload >/dev/null 2>&1 || true
}

_retire_plain_swap() { # _retire_plain_swap <files>
  local file
  for file in $1; do
    if swapoff "${file}"; then
      awk -v f="${file}" '!($1 == f && $3 == "swap")' "${FSTAB}" > "${FSTAB}.new" \
        && cat "${FSTAB}.new" > "${FSTAB}"
      rm -f "${FSTAB}.new"
      # What was written there is overwritten, not only forgotten.
      shred -n 1 -u "${file}" 2>/dev/null || rm -f "${file}"
    else
      warn "${file} is still in use as swap; the next deploy tries again"
    fi
  done
  systemctl daemon-reload >/dev/null 2>&1 || true
}
