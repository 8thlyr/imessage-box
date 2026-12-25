#!/bin/bash
# Guest-side BlueBubbles updater for macOS Ventura (Bash 3.2 compatible).
# Driven over SSH by host ./update.sh. Replaces only BlueBubbles.app; never upgrades macOS
# and never touches Apple ID / iMessage data or VM identity.
#
#   guest/update.sh probe
#   guest/update.sh init-stage
#   guest/update.sh apply STAGE_DIR EXPECTED_VERSION EXPECTED_SHA256
#   guest/update.sh rollback
#   guest/update.sh cleanup-stage STAGE_DIR
#   guest/update.sh check-tunnels
#   guest/update.sh --help
set -euo pipefail
umask 077

APP="${GUEST_APP_PATH:-/Applications/BlueBubbles.app}"
APP_PARENT="$(dirname "$APP")"
HOME_DIR="${HOME:-/Users/$(id -un)}"
SUPPORT_DIR="$HOME_DIR/Library/Application Support"
BB_DATA_DIR="${GUEST_BB_DATA_DIR:-$SUPPORT_DIR/bluebubbles-server}"
BB_DB="$BB_DATA_DIR/config.db"
UPDATE_BASE="${GUEST_UPDATE_BASE:-$SUPPORT_DIR/imessage-box-update}"
LOCK_DIR="$UPDATE_BASE/lock"
BACKUP_DIR="$UPDATE_BASE/backup"
KEEPALIVE_LABEL="local.imessagebox.keepalive"
KEEPALIVE_PLIST="${GUEST_KEEPALIVE_PLIST:-$HOME_DIR/Library/LaunchAgents/${KEEPALIVE_LABEL}.plist}"
KEEPALIVE_MISS="${GUEST_KEEPALIVE_MISS:-/tmp/imessage-box-bb-miss}"
KEEPALIVE_PAUSED_FILE="$UPDATE_BASE/keepalive.paused"
RECLAIM_LOCK_DIR="$UPDATE_BASE/lock.reclaim"
STOP_WAIT_S="${GUEST_STOP_WAIT_S:-1}"
EXPECTED_BUNDLE_ID="com.BlueBubbles.BlueBubbles-Server"
SYS_TCC_DB="${GUEST_SYS_TCC_DB:-/Library/Application Support/com.apple.TCC/TCC.db}"
USR_TCC_DB="${GUEST_USR_TCC_DB:-$SUPPORT_DIR/com.apple.TCC/TCC.db}"

LOCK_HELD=0
RECLAIM_HELD=0
KEEPALIVE_PAUSED=0
ACTIVE_STAGE=""
APP_PREV=""
BACKUP_NEW_DIR=""
BACKUP_ROTATED=0
BACKUP_PREV=""
OBSOLETE_PREV_APP=""
OBSOLETE_BACKUP_PREV=""
TCC_REFRESHED=0
SUDO_PW=""

die() { printf 'guest-update ERROR: %s\n' "$*" >&2; exit 1; }
warn() { printf 'guest-update WARN: %s\n' "$*" >&2; }

sha256_file() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print tolower($1)}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print tolower($1)}'
  else
    die "neither shasum nor sha256sum is available in guest"
  fi
}

plist_read() {
  defaults read "$1" "$2" 2>/dev/null || true
}

ver_ge() {
  awk -v a="$1" -v b="$2" 'BEGIN {
    na = split(a, xa, ".")
    nb = split(b, xb, ".")
    n = (na > nb ? na : nb)
    for (i = 1; i <= n; i++) {
      va = (i <= na ? xa[i] + 0 : 0)
      vb = (i <= nb ? xb[i] + 0 : 0)
      if (va > vb) exit 0
      if (va < vb) exit 1
    }
    exit 0
  }'
}

ensure_update_base() {
  mkdir -p "$UPDATE_BASE"
  chmod 700 "$UPDATE_BASE"
}

validate_stage_dir() {
  local d="$1"
  case "$d" in
    "$UPDATE_BASE"/stage.*) ;;
    *) die "refusing stage path outside $UPDATE_BASE" ;;
  esac
  case "$d" in
    *..* ) die "refusing unsafe stage path" ;;
  esac
  [ -d "$d" ] || die "stage directory does not exist: $d"
}

dir_is_stale() {
  [ -d "$1" ] && find "$1" -maxdepth 0 -mmin +1 2>/dev/null | grep -q .
}

write_lock_pid() {
  printf '%s\n' "$$" > "$1/pid.tmp"
  mv -f "$1/pid.tmp" "$1/pid"
}

try_acquire_lock() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    write_lock_pid "$LOCK_DIR"
    LOCK_HELD=1
    return 0
  fi
  return 1
}

lock_is_stale() {
  local d="$1" old_pid=""
  [ -d "$d" ] || return 1
  if [ -f "$d/pid" ]; then
    old_pid="$(cat "$d/pid" 2>/dev/null || true)"
    case "$old_pid" in
      ''|*[!0-9]*)
        dir_is_stale "$d"
        return $?
        ;;
      *)
        ! kill -0 "$old_pid" 2>/dev/null
        return $?
        ;;
    esac
  fi
  dir_is_stale "$d"
}

acquire_lock() {
  ensure_update_base
  if try_acquire_lock; then
    return 0
  fi
  # Serialize stale-lock reclamation so concurrent workers cannot delete a live lock.
  if ! mkdir "$RECLAIM_LOCK_DIR" 2>/dev/null; then
    if lock_is_stale "$RECLAIM_LOCK_DIR"; then
      rm -rf "$RECLAIM_LOCK_DIR"
      mkdir "$RECLAIM_LOCK_DIR" 2>/dev/null \
        || die "another guest BlueBubbles update is already running (lock: $LOCK_DIR)"
    else
      die "another guest BlueBubbles update is already running (lock: $LOCK_DIR)"
    fi
  fi
  RECLAIM_HELD=1
  write_lock_pid "$RECLAIM_LOCK_DIR"

  local got=0
  if lock_is_stale "$LOCK_DIR"; then
    rm -rf "$LOCK_DIR"
    if try_acquire_lock; then
      got=1
    fi
  fi
  rm -rf "$RECLAIM_LOCK_DIR"
  RECLAIM_HELD=0
  [ "$got" -eq 1 ] && return 0
  die "another guest BlueBubbles update is already running (lock: $LOCK_DIR)"
}

resume_keepalive() {
  if [ "$KEEPALIVE_PAUSED" -eq 1 ] || { [ "$LOCK_HELD" -eq 1 ] && [ -f "$KEEPALIVE_PAUSED_FILE" ]; }; then
    KEEPALIVE_PAUSED=0
    local uid_n
    uid_n="$(id -u)"
    if [ -f "$KEEPALIVE_PLIST" ]; then
      if launchctl bootstrap "gui/$uid_n" "$KEEPALIVE_PLIST" >/dev/null 2>&1 \
        || launchctl load "$KEEPALIVE_PLIST" >/dev/null 2>&1; then
        rm -f "$KEEPALIVE_PAUSED_FILE"
      fi
    else
      rm -f "$KEEPALIVE_PAUSED_FILE"
    fi
  fi
}

pause_keepalive() {
  [ -f "$KEEPALIVE_PLIST" ] || return 0
  local uid_n
  uid_n="$(id -u)"
  if launchctl print "gui/$uid_n/$KEEPALIVE_LABEL" >/dev/null 2>&1; then
    launchctl bootout "gui/$uid_n" "$KEEPALIVE_PLIST" >/dev/null 2>&1 \
      || launchctl unload "$KEEPALIVE_PLIST" >/dev/null 2>&1 || die "could not pause guest keepalive"
    : > "$KEEPALIVE_PAUSED_FILE"
    chmod 600 "$KEEPALIVE_PAUSED_FILE" 2>/dev/null || true
    KEEPALIVE_PAUSED=1
  elif [ -f "$KEEPALIVE_PAUSED_FILE" ]; then
    KEEPALIVE_PAUSED=1
  fi
}

restore_backup_prev() {
  if [ "$BACKUP_ROTATED" -eq 1 ]; then
    BACKUP_ROTATED=0
    rm -rf "$BACKUP_DIR"
    if [ -n "$BACKUP_PREV" ] && [ -d "$BACKUP_PREV" ]; then
      mv "$BACKUP_PREV" "$BACKUP_DIR" || true
    fi
    BACKUP_PREV=""
  fi
}

restore_app_prev() {
  local prev="$APP_PREV"
  [ -n "$prev" ] && [ -d "$prev" ] || return 0
  APP_PREV=""
  rm -rf "$APP"
  if ! mv "$prev" "$APP" 2>/dev/null; then
    move_bundle "$prev" "$APP" || true
  fi
  if [ "$TCC_REFRESHED" -eq 1 ]; then
    TCC_REFRESHED=0
    refresh_tcc_grants "$APP" || true
  fi
  start_app || true
}

cleanup() {
  restore_app_prev
  restore_backup_prev
  if [ -n "$BACKUP_NEW_DIR" ] && [ -e "$BACKUP_NEW_DIR" ]; then
    rm -rf "$BACKUP_NEW_DIR"
    BACKUP_NEW_DIR=""
  fi
  if [ -n "$OBSOLETE_PREV_APP" ] && [ -e "$OBSOLETE_PREV_APP" ]; then
    rm -rf "$OBSOLETE_PREV_APP"
    OBSOLETE_PREV_APP=""
  fi
  if [ -n "$OBSOLETE_BACKUP_PREV" ] && [ -e "$OBSOLETE_BACKUP_PREV" ]; then
    rm -rf "$OBSOLETE_BACKUP_PREV"
    OBSOLETE_BACKUP_PREV=""
  fi
  resume_keepalive
  if [ -n "$ACTIVE_STAGE" ] && [ -d "$ACTIVE_STAGE" ]; then
    rm -rf "$ACTIVE_STAGE"
  fi
  if [ "$RECLAIM_HELD" -eq 1 ]; then
    rm -rf "$RECLAIM_LOCK_DIR"
    RECLAIM_HELD=0
  fi
  if [ "$LOCK_HELD" -eq 1 ]; then
    rm -rf "$LOCK_DIR"
    LOCK_HELD=0
  fi
}
on_signal() {
  exit "$((128 + $1))"
}
trap cleanup EXIT
trap 'on_signal 2' INT
trap 'on_signal 15' TERM
trap 'on_signal 1' HUP

move_bundle() {
  local src="$1" dst="$2" dst_tmp
  if [ ! -e "$dst" ] && mv "$src" "$dst" 2>/dev/null; then
    return 0
  fi
  dst_tmp="${dst}.tmp.$$"
  rm -rf "$dst_tmp"
  if mv "$src" "$dst_tmp" 2>/dev/null; then
    :
  elif ditto "$src" "$dst_tmp"; then
    rm -rf "$src"
  else
    rm -rf "$dst_tmp"
    return 1
  fi
  rm -rf "$dst"
  mv "$dst_tmp" "$dst"
}

restore_db_from_file() {
  local src="$1" db_tmp="${BB_DB}.restore.$$"
  [ -f "$src" ] && [ -d "$BB_DATA_DIR" ] || return 0
  rm -f "$db_tmp"
  if ! cp -p "$src" "$db_tmp" || ! chmod 600 "$db_tmp" || ! mv -f "$db_tmp" "$BB_DB"; then
    rm -f "$db_tmp"
    return 1
  fi
  rm -f "$BB_DB-wal" "$BB_DB-shm"
}

app_running() {
  pgrep -f "$APP/Contents/MacOS/" >/dev/null 2>&1
}

stop_app() {
  if ! app_running; then
    return 0
  fi
  osascript -e 'quit app "BlueBubbles"' >/dev/null 2>&1 || true
  local i=0
  while [ "$i" -lt 10 ]; do
    app_running || return 0
    sleep "$STOP_WAIT_S"
    i=$((i + 1))
  done
  pkill -f "$APP/Contents/MacOS/" 2>/dev/null || true
  i=0
  while [ "$i" -lt 5 ]; do
    app_running || return 0
    sleep "$STOP_WAIT_S"
    i=$((i + 1))
  done
  pkill -9 -f "$APP/Contents/MacOS/" 2>/dev/null || true
  if app_running; then
    sleep "$STOP_WAIT_S"
    if app_running; then die "BlueBubbles is still running; will not replace it"; fi
  fi
}

start_app() {
  rm -f "$KEEPALIVE_MISS"
  open -g -a "$APP"
}

read_sudo_pw_if_requested() {
  if [ "${GUEST_SUDO_PW_STDIN:-0}" = "1" ]; then
    IFS= read -r SUDO_PW || true
  fi
}

sip_disabled() {
  command -v csrutil >/dev/null 2>&1 && csrutil status 2>/dev/null | grep -qi disabled
}

run_as_root() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  elif [ -n "$SUDO_PW" ]; then
    sudo -S -p "" "$@" <<EOF
$SUDO_PW
EOF
  else
    sudo -n "$@"
  fi
}

csreq_of() {
  if command -v codesign >/dev/null 2>&1; then
    codesign -d -r- "$1" 2>&1 | sed -n 's/^designated => //p' || true
  fi
}

csreq_hex() {
  local req tmp hex
  req="$(csreq_of "$1")"
  [ -n "$req" ] || return 1
  command -v csreq >/dev/null 2>&1 || return 1
  ensure_update_base
  tmp="$(mktemp "$UPDATE_BASE/csreq.XXXXXX")" || return 1
  if ! printf '%s\n' "$req" | csreq -r- -b "$tmp" >/dev/null 2>&1; then
    rm -f "$tmp"
    return 1
  fi
  if command -v xxd >/dev/null 2>&1; then
    if ! hex="$(xxd -p "$tmp" | tr -d ' \t\r\n')"; then
      rm -f "$tmp"
      return 1
    fi
  elif command -v od >/dev/null 2>&1; then
    if ! hex="$(od -An -tx1 -v "$tmp" | tr -d ' \t\r\n')"; then
      rm -f "$tmp"
      return 1
    fi
  else
    rm -f "$tmp"
    return 1
  fi
  rm -f "$tmp"
  [ -n "$hex" ] || return 1
  case "$hex" in
    *[!0-9a-fA-F]*) return 1 ;;
  esac
  printf '%s\n' "$hex"
}

tcc_insert_sql() {
  local svc="$1" client="$2" req_hex="$3" itype="NULL" iid="UNUSED" ireq="NULL"
  if [ -n "${4:-}" ]; then
    itype="0"
    iid="$4"
    ireq="X'$5'"
  fi
  printf "INSERT OR REPLACE INTO access (service, client, client_type, auth_value, auth_reason, auth_version, csreq, policy_id, indirect_object_identifier_type, indirect_object_identifier, indirect_object_code_identity, flags, last_modified) VALUES ('%s', '%s', 0, 2, 3, 1, X'%s', NULL, %s, '%s', %s, 0, CAST(strftime('%%s','now') AS INTEGER));" \
    "$svc" "$client" "$req_hex" "$itype" "$iid" "$ireq"
}

run_usr_tcc_as_root() {
  local db="$1" sql="$2" owner
  owner="$(id -u):$(id -g)"
  # shellcheck disable=SC2016
  run_as_root sh -c '
    db="$1" sql="$2" owner="$3"
    PATH="$PATH:/usr/sbin"
    umask 022
    rc=0
    sqlite3 "$db" "$sql" </dev/null >/dev/null || rc=$?
    for side in "$db-wal" "$db-shm" "$db-journal"; do
      [ -e "$side" ] && chown "$owner" "$side" 2>/dev/null || true
    done
    exit "$rc"
  ' _ "$db" "$sql" "$owner"
}

refresh_tcc_grants() {
  local app_path="$1" bb_id="$EXPECTED_BUNDLE_ID"
  local bb_hex="" msg_hex="" se_hex="" sys_sql="" usr_sql="" tcc_ok=1
  command -v sqlite3 >/dev/null 2>&1 || return 1
  bb_hex="$(csreq_hex "$app_path" || true)"
  [ -n "$bb_hex" ] || return 1
  msg_hex="$(csreq_hex /System/Applications/Messages.app || true)"
  se_hex="$(csreq_hex "/System/Library/CoreServices/System Events.app" || true)"

  if run_as_root test -f "$SYS_TCC_DB" >/dev/null 2>&1; then
    sys_sql="PRAGMA busy_timeout=5000; $(tcc_insert_sql kTCCServiceSystemPolicyAllFiles "$bb_id" "$bb_hex") $(tcc_insert_sql kTCCServiceAccessibility "$bb_id" "$bb_hex")"
    run_as_root sqlite3 "$SYS_TCC_DB" "$sys_sql" >/dev/null || tcc_ok=0
  else
    tcc_ok=0
  fi

  if [ -f "$USR_TCC_DB" ] || run_as_root test -f "$USR_TCC_DB" >/dev/null 2>&1; then
    usr_sql="PRAGMA busy_timeout=5000; $(tcc_insert_sql kTCCServiceAddressBook "$bb_id" "$bb_hex")"
    if [ -n "$msg_hex" ]; then
      usr_sql="$usr_sql $(tcc_insert_sql kTCCServiceAppleEvents "$bb_id" "$bb_hex" com.apple.MobileSMS "$msg_hex")"
    else
      tcc_ok=0
    fi
    if [ -n "$se_hex" ]; then
      usr_sql="$usr_sql $(tcc_insert_sql kTCCServiceAppleEvents "$bb_id" "$bb_hex" com.apple.systemevents "$se_hex")"
    else
      tcc_ok=0
    fi
    if [ -f "$USR_TCC_DB" ] && sqlite3 "$USR_TCC_DB" "$usr_sql" >/dev/null 2>&1; then
      :
    elif [ "$(id -u)" -ne 0 ] && run_usr_tcc_as_root "$USR_TCC_DB" "$usr_sql"; then
      :
    else
      tcc_ok=0
    fi
  else
    tcc_ok=0
  fi

  if command -v killall >/dev/null 2>&1; then
    killall tccd >/dev/null 2>&1 || true
    run_as_root killall tccd >/dev/null 2>&1 || true
  fi

  [ "$tcc_ok" -eq 1 ]
}

cmd_probe() {
  local os_ver arch app_exists=0 app_ver="" app_id="" sip_st="unknown"
  local backup_exists=0 backup_ver="" free_kb=0 tunnel=0
  os_ver="$(sw_vers -productVersion 2>/dev/null || true)"
  arch="$(uname -m 2>/dev/null || true)"
  if [ -d "$APP" ] && [ -f "$APP/Contents/Info.plist" ]; then
    app_exists=1
    app_ver="$(plist_read "$APP/Contents/Info.plist" CFBundleShortVersionString)"
    app_id="$(plist_read "$APP/Contents/Info.plist" CFBundleIdentifier)"
  fi
  if command -v csrutil >/dev/null 2>&1; then
    if csrutil status 2>/dev/null | grep -qi disabled; then
      sip_st="disabled"
    elif csrutil status 2>/dev/null | grep -qi enabled; then
      sip_st="enabled"
    fi
  fi
  if [ -d "$BACKUP_DIR/BlueBubbles.app" ] && [ -f "$BACKUP_DIR/BlueBubbles.app/Contents/Info.plist" ]; then
    backup_exists=1
    backup_ver="$(plist_read "$BACKUP_DIR/BlueBubbles.app/Contents/Info.plist" CFBundleShortVersionString)"
  fi
  if [ -d "$APP_PARENT" ]; then
    free_kb="$(df -P -k "$APP_PARENT" 2>/dev/null | awk 'NR==2{print $4}')"
  fi
  if pgrep -lf 'cloudflared|ngrok|zrok' >/dev/null 2>&1; then
    tunnel=1
  fi
  printf 'OS_VERSION=%s\n' "$os_ver"
  printf 'ARCH=%s\n' "$arch"
  printf 'APP_EXISTS=%s\n' "$app_exists"
  printf 'APP_VERSION=%s\n' "$app_ver"
  printf 'APP_BUNDLE_ID=%s\n' "$app_id"
  printf 'SIP_STATUS=%s\n' "$sip_st"
  printf 'BACKUP_EXISTS=%s\n' "$backup_exists"
  printf 'BACKUP_VERSION=%s\n' "$backup_ver"
  printf 'FREE_KB=%s\n' "${free_kb:-0}"
  printf 'TUNNEL_RUNNING=%s\n' "$tunnel"
}

cmd_init_stage() {
  ensure_update_base
  local d
  d="$(mktemp -d "$UPDATE_BASE/stage.XXXXXX")"
  chmod 700 "$d"
  printf '%s\n' "$d"
}

cmd_cleanup_stage() {
  [ $# -ge 1 ] || die "cleanup-stage requires STAGE_DIR"
  validate_stage_dir "$1"
  rm -rf "$1"
}

cmd_check_tunnels() {
  if pgrep -lf 'cloudflared|ngrok|zrok' >/dev/null 2>&1; then
    die "unexpected tunnel process (cloudflared/ngrok/zrok) is running in guest"
  fi
}

cmd_apply() {
  [ $# -eq 3 ] || die "apply requires STAGE_DIR EXPECTED_VERSION EXPECTED_SHA256"
  local stage_dir="$1" expected_ver="$2" expected_sha="$3"
  read_sudo_pw_if_requested
  validate_stage_dir "$stage_dir"
  ACTIVE_STAGE="$stage_dir"
  acquire_lock

  local zip_path="$stage_dir/bluebubbles.zip"
  [ -f "$zip_path" ] || die "staged archive missing: $zip_path"
  chmod 600 "$zip_path"

  local actual_sha expected_sha_lc
  actual_sha="$(sha256_file "$zip_path")"
  expected_sha_lc="$(printf '%s' "$expected_sha" | tr 'A-F' 'a-f')"
  [ "$actual_sha" = "$expected_sha_lc" ] || die "guest checksum mismatch for staged BlueBubbles archive"

  local zip_kb free_kb min_kb
  zip_kb="$(du -k "$zip_path" | awk '{print $1}')"
  free_kb="$(df -P -k "$APP_PARENT" | awk 'NR==2{print $4}')"
  min_kb="${GUEST_MIN_FREE_KB:-$((zip_kb * 4 + 65536))}"
  if [ "${free_kb:-0}" -lt "$min_kb" ]; then
    die "insufficient disk space on $APP_PARENT (${free_kb:-0} KB free, need at least $min_kb KB)"
  fi

  local extract_dir="$stage_dir/extract"
  mkdir -p "$extract_dir"
  chmod 700 "$extract_dir"
  ditto -x -k "$zip_path" "$extract_dir" || die "failed to extract BlueBubbles archive with ditto"

  local staged_app="$extract_dir/BlueBubbles.app"
  [ -d "$staged_app" ] && [ -f "$staged_app/Contents/Info.plist" ] \
    || die "extracted archive does not contain BlueBubbles.app/Contents/Info.plist"

  local new_ver new_id new_exec min_os os_ver
  new_ver="$(plist_read "$staged_app/Contents/Info.plist" CFBundleShortVersionString)"
  new_id="$(plist_read "$staged_app/Contents/Info.plist" CFBundleIdentifier)"
  new_exec="$(plist_read "$staged_app/Contents/Info.plist" CFBundleExecutable)"
  min_os="$(plist_read "$staged_app/Contents/Info.plist" LSMinimumSystemVersion)"
  os_ver="$(sw_vers -productVersion 2>/dev/null || true)"

  [ "$new_ver" = "$expected_ver" ] || die "staged BlueBubbles version ($new_ver) does not match expected ($expected_ver)"
  [ "$new_id" = "$EXPECTED_BUNDLE_ID" ] || die "unexpected bundle identifier: $new_id (expected $EXPECTED_BUNDLE_ID)"
  [ -n "$new_exec" ] && [ -x "$staged_app/Contents/MacOS/$new_exec" ] \
    || die "staged app executable missing or not executable: Contents/MacOS/${new_exec:-?}"
  if [ -n "$min_os" ] && [ -n "$os_ver" ]; then
    if ! ver_ge "$os_ver" "$min_os"; then
      die "BlueBubbles $new_ver requires macOS $min_os, but guest is running macOS $os_ver (imessage-box does not upgrade macOS)"
    fi
  fi

  if command -v xattr >/dev/null 2>&1; then
    xattr -dr com.apple.quarantine "$staged_app" 2>/dev/null || true
  fi

  local old_req="" new_req="" old_ver=""
  if [ -d "$APP" ] && [ -f "$APP/Contents/Info.plist" ]; then
    old_ver="$(plist_read "$APP/Contents/Info.plist" CFBundleShortVersionString)"
    old_req="$(csreq_of "$APP")"
    new_req="$(csreq_of "$staged_app")"
  fi
  [ -w "$APP_PARENT" ] || die "$APP_PARENT is not writable by $(id -un)"
  if [ -e "$APP" ] && [ ! -w "$APP" ]; then
    die "$APP is not writable by $(id -un)"
  fi

  pause_keepalive
  stop_app

  local backup_new="$UPDATE_BASE/backup.new"
  local backup_prev="$UPDATE_BASE/backup.prev"
  local app_prev="${APP}.prev.$$"
  APP_PREV=""
  BACKUP_NEW_DIR=""
  BACKUP_ROTATED=0
  BACKUP_PREV=""
  TCC_REFRESHED=0
  rm -rf "$backup_new" "$backup_prev" "$app_prev"
  mkdir -p "$backup_new"
  chmod 700 "$backup_new"
  BACKUP_NEW_DIR="$backup_new"

  # Include committed pages still in the WAL. Finish and rotate the backup before touching $APP.
  if [ -f "$BB_DB" ]; then
    if ! (cd "$backup_new" && sqlite3 "$BB_DB" '.backup config.db'); then
      BACKUP_NEW_DIR=""
      rm -rf "$backup_new"
      start_app || true
      die "could not back up config.db"
    fi
    chmod 600 "$backup_new/config.db"
  fi
  if ! ditto "$APP" "$backup_new/BlueBubbles.app"; then
    BACKUP_NEW_DIR=""
    rm -rf "$backup_new"
    start_app || true
    die "could not back up $APP"
  fi
  printf 'BACKUP_VERSION=%s\n' "$old_ver" > "$backup_new/meta.env"
  chmod 600 "$backup_new/meta.env"

  if [ -d "$BACKUP_DIR" ]; then
    if ! mv "$BACKUP_DIR" "$backup_prev"; then
      BACKUP_NEW_DIR=""
      rm -rf "$backup_new"
      start_app || true
      die "could not rotate previous BlueBubbles backup"
    fi
    BACKUP_PREV="$backup_prev"
    BACKUP_ROTATED=1
  fi
  if ! mv "$backup_new" "$BACKUP_DIR"; then
    restore_backup_prev
    BACKUP_NEW_DIR=""
    rm -rf "$backup_new"
    start_app || true
    die "could not install new BlueBubbles backup"
  fi
  BACKUP_NEW_DIR=""
  BACKUP_ROTATED=1

  if [ -d "$APP" ]; then
    APP_PREV="$app_prev"
    if ! mv "$APP" "$app_prev"; then
      APP_PREV=""
      restore_backup_prev
      start_app || true
      die "could not move current $APP aside"
    fi
  fi

  if ! move_bundle "$staged_app" "$APP"; then
    warn "failed to place new BlueBubbles.app; restoring previous version"
    rm -rf "$APP"
    if [ -d "$app_prev" ]; then
      mv "$app_prev" "$APP" || move_bundle "$BACKUP_DIR/BlueBubbles.app" "$APP" || true
    elif [ -d "$BACKUP_DIR/BlueBubbles.app" ]; then
      move_bundle "$BACKUP_DIR/BlueBubbles.app" "$APP" || true
    fi
    APP_PREV=""
    restore_backup_prev
    rm -rf "$app_prev"
    start_app || true
    die "failed to move staged BlueBubbles.app into $APP"
  fi

  if [ -n "$old_req" ] && [ -n "$new_req" ] && [ "$old_req" != "$new_req" ]; then
    if sip_disabled; then
      TCC_REFRESHED=1
      if ! refresh_tcc_grants "$APP"; then
        warn "BlueBubbles code signature requirement changed, but automatic TCC refresh failed; verify macOS privacy permissions over VNC"
      fi
    else
      warn "BlueBubbles code signature requirement changed and SIP is enabled; verify macOS privacy permissions over VNC"
    fi
  fi

  if ! start_app; then
    warn "failed to launch updated BlueBubbles.app; restoring previous version"
    rm -rf "$APP"
    if [ -d "$app_prev" ]; then
      mv "$app_prev" "$APP" || move_bundle "$BACKUP_DIR/BlueBubbles.app" "$APP" || true
    elif [ -d "$BACKUP_DIR/BlueBubbles.app" ]; then
      move_bundle "$BACKUP_DIR/BlueBubbles.app" "$APP" || true
    fi
    APP_PREV=""
    restore_db_from_file "$BACKUP_DIR/config.db" || true
    if [ "$TCC_REFRESHED" -eq 1 ]; then
      TCC_REFRESHED=0
      refresh_tcc_grants "$APP" || true
    fi
    restore_backup_prev
    rm -rf "$app_prev"
    start_app || true
    die "failed to launch updated BlueBubbles.app"
  fi
  # New app is running and backup is already committed in $BACKUP_DIR.
  APP_PREV=""
  BACKUP_ROTATED=0
  BACKUP_PREV=""
  TCC_REFRESHED=0
  OBSOLETE_PREV_APP="$app_prev"
  OBSOLETE_BACKUP_PREV="$backup_prev"
  rm -rf "$backup_prev" "$app_prev"
  OBSOLETE_PREV_APP=""
  OBSOLETE_BACKUP_PREV=""
  resume_keepalive
  printf 'APPLIED_VERSION=%s\n' "$new_ver"
}

cmd_rollback() {
  read_sudo_pw_if_requested
  acquire_lock
  [ -d "$BACKUP_DIR/BlueBubbles.app" ] && [ -f "$BACKUP_DIR/BlueBubbles.app/Contents/Info.plist" ] \
    || die "no guest BlueBubbles backup available at $BACKUP_DIR"
  [ -w "$APP_PARENT" ] || die "$APP_PARENT is not writable by $(id -un)"
  if [ -e "$APP" ] && [ ! -w "$APP" ]; then
    die "$APP is not writable by $(id -un)"
  fi

  local restored_ver rollback_tmp rollback_db db_tmp="" cur_req="" bak_req="" rollback_tcc_refreshed=0
  restored_ver="$(plist_read "$BACKUP_DIR/BlueBubbles.app/Contents/Info.plist" CFBundleShortVersionString)"
  if [ -d "$APP" ]; then
    cur_req="$(csreq_of "$APP")"
  fi
  bak_req="$(csreq_of "$BACKUP_DIR/BlueBubbles.app")"
  rollback_tmp="${APP}.rollback.$$"
  rollback_db="$UPDATE_BASE/rollback-prev.db"
  rm -rf "$rollback_tmp" "$rollback_db"

  pause_keepalive
  stop_app

  # Stage DB restore and snapshot current DB before touching the app or live DB.
  if [ -f "$BACKUP_DIR/config.db" ] && [ -d "$BB_DATA_DIR" ]; then
    if [ -f "$BB_DB" ]; then
      if ! (cd "$UPDATE_BASE" && sqlite3 "$BB_DB" '.backup rollback-prev.db'); then
        rm -f "$rollback_db"
        start_app || true
        die "could not back up current config.db before rollback"
      fi
      chmod 600 "$rollback_db"
    fi
    db_tmp="${BB_DB}.restore.$$"
    rm -f "$db_tmp"
    if ! cp -p "$BACKUP_DIR/config.db" "$db_tmp" || ! chmod 600 "$db_tmp"; then
      rm -f "$db_tmp" "$rollback_db"
      start_app || true
      die "failed to stage backup config.db during rollback"
    fi
  fi

  if [ -d "$APP" ]; then
    if ! mv "$APP" "$rollback_tmp"; then
      rm -f "$db_tmp" "$rollback_db"
      start_app || true
      die "failed to move current $APP aside during rollback"
    fi
  fi

  if ! move_bundle "$BACKUP_DIR/BlueBubbles.app" "$APP"; then
    warn "failed to restore backup BlueBubbles.app; putting previous bundle back"
    rm -rf "$APP"
    if [ -d "$rollback_tmp" ]; then
      mv "$rollback_tmp" "$APP" || move_bundle "$rollback_tmp" "$APP" || true
    fi
    rm -f "$db_tmp" "$rollback_db"
    start_app || true
    die "failed to restore backup into $APP"
  fi

  if [ -n "$db_tmp" ]; then
    if ! mv -f "$db_tmp" "$BB_DB"; then
      warn "failed to replace config.db during rollback; reverting bundle"
      rm -f "$db_tmp"
      move_bundle "$APP" "$BACKUP_DIR/BlueBubbles.app" || true
      if [ -d "$rollback_tmp" ]; then
        mv "$rollback_tmp" "$APP" || move_bundle "$rollback_tmp" "$APP" || true
      fi
      rm -f "$rollback_db"
      start_app || true
      die "failed to replace config.db during rollback"
    fi
    rm -f "$BB_DB-wal" "$BB_DB-shm"
  fi

  if [ -n "$cur_req" ] && [ -n "$bak_req" ] && [ "$cur_req" != "$bak_req" ]; then
    if sip_disabled; then
      rollback_tcc_refreshed=1
      if ! refresh_tcc_grants "$APP"; then
        warn "BlueBubbles code signature requirement changed on rollback, but automatic TCC refresh failed; verify macOS privacy permissions over VNC"
      fi
    else
      warn "BlueBubbles code signature requirement changed on rollback and SIP is enabled; verify macOS privacy permissions over VNC"
    fi
  fi

  if ! start_app; then
    warn "failed to launch restored BlueBubbles.app; reverting rollback"
    move_bundle "$APP" "$BACKUP_DIR/BlueBubbles.app" || true
    if [ -d "$rollback_tmp" ]; then
      mv "$rollback_tmp" "$APP" || move_bundle "$rollback_tmp" "$APP" || true
    fi
    if [ -f "$rollback_db" ]; then
      restore_db_from_file "$rollback_db" || true
    fi
    if [ "$rollback_tcc_refreshed" -eq 1 ]; then
      refresh_tcc_grants "$APP" || true
    fi
    rm -f "$rollback_db"
    start_app || true
    die "failed to launch restored BlueBubbles.app"
  fi

  rm -rf "$rollback_tmp" "$BACKUP_DIR" "$rollback_db"
  resume_keepalive
  printf 'RESTORED_VERSION=%s\n' "$restored_ver"
}

case "${1:-}" in
  probe) shift; cmd_probe "$@" ;;
  init-stage) shift; cmd_init_stage "$@" ;;
  apply) shift; cmd_apply "$@" ;;
  rollback) shift; cmd_rollback "$@" ;;
  cleanup-stage) shift; cmd_cleanup_stage "$@" ;;
  check-tunnels) shift; cmd_check_tunnels "$@" ;;
  -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
  *) sed -n '2,12p' "$0" >&2; exit 2 ;;
esac
