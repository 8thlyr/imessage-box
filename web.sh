#!/usr/bin/env bash
# Local management web console for imessage-box (off by default, 127.0.0.1 only).
#   ./web.sh [--port PORT]   start local web UI on 127.0.0.1 (default port 8768)
#   ./web.sh --help          show this help
set -euo pipefail
. "$(dirname "$0")/lib/common.sh"

usage() {
  sed -n '2,4p' "$0"
}

PORT="${WEB_PORT:-8768}"
while (( $# > 0 )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --port)
      (( $# >= 2 )) || die "--port requires a port number"
      PORT="$2"; shift 2 ;;
    --port=*)
      PORT="${1#*=}"; shift ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done

if ! [[ "$PORT" =~ ^(0|[1-9][0-9]{0,4})$ ]] || (( PORT > 65535 )); then
  die "invalid port: $PORT (expected 0-65535)"
fi

refuse_root "./web.sh"
have python3 || die "python3 is required"

exec python3 "$LIB/web.py" \
  --port "$PORT" \
  --box-dir "$BOX_DIR" \
  --box-conf "$BOX_CONF" \
  --state-dir "$STATE_DIR" \
  --vm-name "$VM_NAME"
