#!/usr/bin/env bash
# Is the box working? VM, BlueBubbles API and the iMessage account it detects.
#   ./status.sh                 full status (includes a 0.5 s live CPU sample)
#   ./status.sh --fast          skip live CPU sampling and report ps average CPU (for health polling)
#   ./status.sh --json [--fast] machine-readable JSON status (schema 1, no secrets or PII)
# Exit status: 0 all good, 1 VM or BlueBubbles down, 2 up but not signed in to iMessage.
set -uo pipefail
. "$(dirname "$0")/lib/common.sh"

ARGS=()
for a in "$@"; do
  case "$a" in
    --fast|--json) ARGS+=("$a") ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) die "unknown option: $a (see --help)" ;;
  esac
done

LOCAL_ADDR="$(local_addr)"
CLIENT_URL="$(server_url)"
exec env \
  VM_NAME="$VM_NAME" \
  VMD="$VMD" \
  SECRETS="$SECRETS" \
  QMP_SOCK="$QMP_SOCK" \
  PIDFILE="$PIDFILE" \
  BIND_ADDR="$BIND_ADDR" \
  LOCAL_ADDR="$LOCAL_ADDR" \
  BB_PORT="$BB_PORT" \
  VNC_PORT="$VNC_PORT" \
  VNC_MODE="$VNC_MODE" \
  CLIENT_URL="$CLIENT_URL" \
  STATUS_CPU_SAMPLE_S="${STATUS_CPU_SAMPLE_S:-0.5}" \
  python3 "$LIB/status.py" "${ARGS[@]}"
