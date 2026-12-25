#!/usr/bin/env bash
# Host-side queryable SQLite database for imessage-box (synced from BlueBubbles REST API).
#
#   ./db.sh sync [--full] [--page-size N] [--json]       backfill or incrementally sync from BlueBubbles
#   ./db.sh stats [--json]                               show counts, DB size and sync state
#   ./db.sh chats [--search Q] [--unread] [--json]       list chats ordered by recent activity
#   ./db.sh messages [--chat Q] [--sender Q] [--since T] query messages with filters
#   ./db.sh thread CHAT [--limit N] [--since T] [--json] read a chat chronologically
#   ./db.sh search QUERY [--chat Q] [--since T] [--json] SQLite FTS5 full-text search
#   ./db.sh attachments [--chat Q] [--mime M] [--json]   list attachment metadata
#   ./db.sh contacts [--search Q] [--json]               list synced contacts
#   ./db.sh sql "SELECT ..." [--json]                    run a read-only SQL query
#   ./db.sh serve [--host 127.0.0.1] [--port 1235]       start local read-only HTTP JSON API
#   ./db.sh rebuild-fts                                  rebuild FTS5 full-text search index
#   ./db.sh render-systemd [--sync-interval 2min] [--with-http]  print systemd unit/timer templates
#
# Uses BOX_CONF, BIND_ADDR, BB_PORT, DB_PATH, DB_HTTP_HOST, DB_HTTP_PORT and state/secrets/bluebubbles-password from lib/common.sh.
# Pass --db PATH before the subcommand to override DB_PATH.
set -euo pipefail
. "$(dirname "$0")/lib/common.sh"

usage() {
  sed -n '2,18p' "$0"
}

render_systemd() {
  local interval="$DB_SYNC_INTERVAL" with_http=0
  while (( $# > 0 )); do
    case "$1" in
      --sync-interval) shift; [[ $# -gt 0 ]] || die "missing value for --sync-interval"; interval="$1" ;;
      --with-http) with_http=1 ;;
      -h|--help) echo "usage: ./db.sh render-systemd [--sync-interval 2min] [--with-http]"; return 0 ;;
      *) die "unknown option for render-systemd: $1" ;;
    esac
    shift
  done
  printf '# /etc/systemd/system/%s-db-sync.service\n' "$VM_NAME"
  render_db_sync_service
  printf '\n# /etc/systemd/system/%s-db-sync.timer\n' "$VM_NAME"
  render_db_sync_timer "$interval"
  if (( with_http )); then
    printf '\n# /etc/systemd/system/%s-db-http.service\n' "$VM_NAME"
    render_db_http_service
  fi
}

db_path="$DB_PATH"
while (( $# > 0 )); do
  case "$1" in
    --db)
      shift
      [[ $# -gt 0 ]] || die "missing path for --db"
      db_path="$1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      break
      ;;
  esac
done

cmd="${1:-}"
[[ -n "$cmd" ]] || { usage; exit 2; }

if [[ "$cmd" == render-systemd ]]; then
  shift
  render_systemd "$@"
  exit 0
fi

# For sync, verify BlueBubbles is reachable via lib/common.sh's bb_api helper when using default password file.
api_url="http://$(local_addr):$BB_PORT"
pw_file="$SECRETS/bluebubbles-password"

if [[ "$cmd" == sync && " $* " != *" --help "* && " $* " != *" -h "* ]]; then
  [[ -r "$pw_file" ]] || die "BlueBubbles password file not found at $pw_file (is imessage-box installed?)"
  bb_api ping 2>/dev/null | grep -q pong || die "BlueBubbles is not answering on $(local_addr):$BB_PORT"
fi

if [[ "$cmd" == serve && " $* " != *" --help "* && " $* " != *" -h "* ]]; then
  shift
  exec python3 "$LIB/imsgdb.py" \
    --db "$db_path" \
    --api-url "$api_url" \
    --password-file "$pw_file" \
    serve --host="$DB_HTTP_HOST" --port="$DB_HTTP_PORT" "$@"
fi

exec python3 "$LIB/imsgdb.py" \
  --db "$db_path" \
  --api-url "$api_url" \
  --password-file "$pw_file" \
  "$@"
