#!/usr/bin/env bash
# Offline community compatibility database for imessage-box (no network, no auto-submit).
#   ./compat.sh list [FILTERS...] [--json]         search/filter verified hardware & distro reports
#   ./compat.sh collect --status working|failed [--stage STAGE] [--preview|--write --yes|--output FILE --yes]
#                                                  build and preview an opt-in anonymized report
#   ./compat.sh validate [PATH...]                 validate report JSON file(s) or database offline
#   ./compat.sh import FILE [--dry-run]            validate and import a report into compatibility/reports/
#
# Filters for list: -q/--search, --vendor, --cpu, --distro, --status, --stage, --disk-bus, --nested, --ram-bucket
# Honors BOX_CONF and STATE_DIR. Nothing is ever sent over the network or committed automatically.
set -euo pipefail
. "$(dirname "$0")/lib/common.sh"

usage() { sed -n '2,10p' "$0"; }

if (( $# == 0 )); then
  usage
  exit 0
fi

case "$1" in
  -h|--help) usage; exit 0 ;;
esac

export STATE_DIR DISK_BUS
export COMPAT_REPORTS_DIR="${COMPAT_REPORTS_DIR:-$BOX_DIR/compatibility/reports}"

exec python3 "$LIB/compat.py" "$@"
