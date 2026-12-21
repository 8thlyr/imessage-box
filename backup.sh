#!/usr/bin/env bash
# Encrypted host-migration backup and restore (age-encrypted sparse archive).
#   ./backup.sh create FILE (-r RECIPIENT | -R PATH | -i IDENTITY | -p)
#   ./backup.sh restore FILE [-i IDENTITY]... [--skip-config]
#
# Backups include SMBIOS & guest identity (secrets/), disks & backing chain,
# NVRAM (OVMF_VARS/OVMF_CODE), OpenCore images, progress markers, and box.conf.
# The VM and its systemd service must already be stopped before create or restore.
#
# Create options:
#   -r, --recipient RECIPIENT   encrypt to an age or SSH public key (repeatable)
#   -R, --recipients-file PATH  encrypt to recipients listed in PATH (repeatable)
#   -i, --identity PATH         encrypt to an age/SSH identity file (repeatable)
#   -p, --passphrase            encrypt interactively with a passphrase
#
# Restore options:
#   -i, --identity PATH         decrypt with an age/SSH identity file (repeatable)
#   --skip-config               do not restore box.conf (keep existing host config)
#
# Honors BOX_CONF and STATE_DIR. Restored config is never executed automatically.
set -euo pipefail
. "$(dirname "$0")/lib/common.sh"

usage() {
  sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

check_vm_stopped() {
  local pid svc_state=""
  if have systemctl; then
    if systemctl is-active --quiet "$VM_NAME.service" 2>/dev/null; then
      die "$VM_NAME.service is active; stop it first (sudo systemctl stop $VM_NAME.service)"
    fi
    svc_state="$(systemctl is-active "$VM_NAME.service" 2>/dev/null || true)"
    case "$svc_state" in
      active|activating|reloading|deactivating)
        die "$VM_NAME.service is $svc_state; stop it first (sudo systemctl stop $VM_NAME.service)"
        ;;
    esac
  fi
  if pid="$(vm_pid)"; then
    die "$VM_NAME is still running (pid $pid); stop it first (./vm.sh stop)"
  fi
}

require_tools() {
  local c
  for c in age qemu-img tar python3; do
    have "$c" || die "missing required tool: $c"
  done
}

cmd_create() {
  local file="" passphrase=0
  local py_args=()
  while (( $# )); do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      -r|--recipient)
        (( $# >= 2 )) || die "$1 requires a value"
        py_args+=(--recipient "$2"); shift ;;
      --recipient=*)
        py_args+=(--recipient "${1#--recipient=}") ;;
      -R|--recipients-file)
        (( $# >= 2 )) || die "$1 requires a path"
        py_args+=(--recipients-file "$2"); shift ;;
      --recipients-file=*)
        py_args+=(--recipients-file "${1#--recipients-file=}") ;;
      -i|--identity)
        (( $# >= 2 )) || die "$1 requires a path"
        py_args+=(--identity "$2"); shift ;;
      --identity=*)
        py_args+=(--identity "${1#--identity=}") ;;
      -p|--passphrase)
        passphrase=1 ;;
      --)
        shift
        if (( $# )); then
          [[ -z "$file" ]] || die "unexpected extra argument: $1"
          file="$1"; shift
        fi
        (( $# == 0 )) || die "unexpected extra argument: $1"
        break ;;
      -*)
        die "unknown option: $1 (see --help)" ;;
      *)
        [[ -z "$file" ]] || die "unexpected extra argument: $1"
        file="$1" ;;
    esac
    shift
  done
  [[ -n "$file" ]] || { usage >&2; exit 2; }
  (( passphrase )) && py_args+=(--passphrase)

  refuse_root "./backup.sh"
  require_tools
  check_vm_stopped
  python3 "$LIB/backup.py" create \
    --state-dir "$STATE_DIR" \
    --box-conf "$BOX_CONF" \
    --vm-name "$VM_NAME" \
    ${py_args[@]+"${py_args[@]}"} \
    -- "$file"
  ok "backup ready: $file"
}

cmd_restore() {
  local file="" skip_config=0
  local py_args=()
  while (( $# )); do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      -i|--identity)
        (( $# >= 2 )) || die "$1 requires a path"
        py_args+=(--identity "$2"); shift ;;
      --identity=*)
        py_args+=(--identity "${1#--identity=}") ;;
      --skip-config)
        skip_config=1 ;;
      --)
        shift
        if (( $# )); then
          [[ -z "$file" ]] || die "unexpected extra argument: $1"
          file="$1"; shift
        fi
        (( $# == 0 )) || die "unexpected extra argument: $1"
        break ;;
      -*)
        die "unknown option: $1 (see --help)" ;;
      *)
        [[ -z "$file" ]] || die "unexpected extra argument: $1"
        file="$1" ;;
    esac
    shift
  done
  [[ -n "$file" ]] || { usage >&2; exit 2; }
  (( skip_config )) && py_args+=(--skip-config)

  refuse_root "./backup.sh"
  require_tools
  check_vm_stopped
  python3 "$LIB/backup.py" restore \
    --state-dir "$STATE_DIR" \
    --box-conf "$BOX_CONF" \
    ${py_args[@]+"${py_args[@]}"} \
    -- "$file"
  ok "restore complete (review $BOX_CONF, then run ./vm.sh apply-config or ./vm.sh start)"
}

case "${1:-}" in
  -h|--help) usage; exit 0 ;;
  create) shift; cmd_create "$@" ;;
  restore) shift; cmd_restore "$@" ;;
  "") usage >&2; exit 2 ;;
  *) die "unknown command: $1 (see --help)" ;;
esac
