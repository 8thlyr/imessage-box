#!/usr/bin/env bash
# imessage-box updater: one-command checked updates for host scripts and guest BlueBubbles.
# Never upgrades macOS (Ventura stays pinned) and preserves VM identity, iMessage sign-in and data.
#
#   ./update.sh             update host scripts (ff-only from origin/master) and guest BlueBubbles
#   ./update.sh --check     read-only check of available host/guest updates and compatibility
#   ./update.sh --rollback  roll back the last update (guest BlueBubbles + non-destructive git)
#   ./update.sh --help      show this help
#
# Config overrides in box.conf (or $BOX_CONF): BB_VERSION, BB_SHA256, UPDATE_REMOTE,
# UPDATE_BRANCH, UPDATE_REPO_URL, STATE_DIR, CACHE_DIR, BIND_ADDR, BB_PORT, SSH_PORT.
set -euo pipefail

# Preserve caller env overrides before lib/common.sh sets defaults.
_ENV_BB_VERSION_SET="${BB_VERSION+1}"
_ENV_BB_VERSION="${BB_VERSION-}"
_ENV_BB_SHA256_SET="${BB_SHA256+1}"
_ENV_BB_SHA256="${BB_SHA256-}"
_ENV_BB_ZIP_SET="${BB_ZIP+1}"
_ENV_BB_ZIP="${BB_ZIP-}"

# shellcheck source=lib/common.sh
. "$(dirname "$0")/lib/common.sh"

UPDATE_REMOTE="${UPDATE_REMOTE:-origin}"
UPDATE_BRANCH="${UPDATE_BRANCH:-master}"
UPDATE_REPO_URL="${UPDATE_REPO_URL:-}"
UPDATE_API_TIMEOUT_S="${UPDATE_API_TIMEOUT_S:-60}"
UPDATE_API_POLL_S="${UPDATE_API_POLL_S:-2}"
UPDATE_DIR="$STATE_DIR/update"
LAST_UPDATE_FILE="$UPDATE_DIR/last-update.env"
GUEST_UPDATER="$BOX_DIR/guest/update.sh"

# Runtime globals populated by helper functions.
TARGET_BB_VERSION=""
TARGET_BB_SHA256=""
TARGET_BB_ZIP=""
GUEST_OS_VERSION=""
GUEST_ARCH=""
GUEST_APP_EXISTS=0
GUEST_APP_VERSION=""
GUEST_APP_BUNDLE_ID=""
GUEST_SIP_STATUS=""
GUEST_BACKUP_EXISTS=0
GUEST_BACKUP_VERSION=""
GUEST_FREE_KB=0
GUEST_TUNNEL_RUNNING=0
LOCAL_SHA=""
REMOTE_SHA=""
HOST_STATUS=""
HOST_SKIP_REASON=""
HOST_SKIP_HINT=""
HOST_BEHIND=0
API_VERSION=""
API_PRIVATE_API=0
API_HELPER_CONNECTED=0
ACTIVE_TMP_PART=""
ACTIVE_STAGE_DIR=""
UNDO_HOST_PENDING=0
UNDO_HOST_BRANCH=""
UNDO_HOST_OLD_SHA=""
UNDO_HOST_NEW_SHA=""
GUEST_APPLY_STARTED=0
GUEST_ROLLBACK_TARGET_VER=""
ACTIVE_CHILD_PID=""
IN_CLEANUP=0

gssh() {
  guest_ssh "$@" 9>&-
}

bb_api_safe() {
  bb_api "${1:-ping}" 9>&-
}

# Run a potentially slow command in its own process group so SIGINT/SIGTERM interrupts wait
# immediately and cleanup can terminate the whole child tree (e.g. ssh) without orphans.
run_interruptible() {
  local rc=0 was_monitor=0
  case $- in *m*) was_monitor=1 ;; esac
  set -m
  "$@" <&0 &
  ACTIVE_CHILD_PID=$!
  if (( ! was_monitor )); then set +m; fi
  wait "$ACTIVE_CHILD_PID" || rc=$?
  ACTIVE_CHILD_PID=""
  return "$rc"
}

cleanup_on_exit() {
  if [[ -n "$ACTIVE_TMP_PART" ]]; then
    rm -f "$ACTIVE_TMP_PART" 2>/dev/null || true
    ACTIVE_TMP_PART=""
  fi
}

cleanup_on_signal() {
  local sig="$1"
  (( IN_CLEANUP )) && exit $((128 + sig))
  IN_CLEANUP=1
  trap '' INT TERM HUP
  warn "interrupted (signal $sig); cleaning up"
  if [[ -n "$ACTIVE_CHILD_PID" ]]; then
    local cpid="$ACTIVE_CHILD_PID"
    ACTIVE_CHILD_PID=""
    kill -TERM -- "-$cpid" 2>/dev/null || kill -TERM "$cpid" 2>/dev/null || true
    local i=0
    while (( i < 10 )) && kill -0 "$cpid" 2>/dev/null; do
      sleep 0.1
      i=$((i + 1))
    done
    kill -KILL -- "-$cpid" 2>/dev/null || kill -KILL "$cpid" 2>/dev/null || true
    wait "$cpid" 2>/dev/null || true
  fi
  cleanup_on_exit
  if [[ -n "$ACTIVE_STAGE_DIR" ]]; then
    gssh "bash -s -- cleanup-stage $(printf '%q' "$ACTIVE_STAGE_DIR")" < "$GUEST_UPDATER" >/dev/null 2>&1 || true
    ACTIVE_STAGE_DIR=""
  fi
  local guest_ok_for_host_undo=1
  if (( GUEST_APPLY_STARTED )); then
    GUEST_APPLY_STARTED=0
    if ! rollback_guest_if_applied "$GUEST_ROLLBACK_TARGET_VER" "interruption"; then
      warn "host rollback skipped because guest BlueBubbles could not be rolled back"
      guest_ok_for_host_undo=0
    fi
  fi
  if (( UNDO_HOST_PENDING && guest_ok_for_host_undo )); then
    UNDO_HOST_PENDING=0
    warn "rolling back host scripts to ${UNDO_HOST_OLD_SHA:0:7}"
    if git_rollback_nondestructive "$UNDO_HOST_BRANCH" "$UNDO_HOST_OLD_SHA" "$UNDO_HOST_NEW_SHA"; then
      ok "host scripts restored to ${UNDO_HOST_OLD_SHA:0:7}"
    else
      warn "automatic host rollback failed; repo remains at ${UNDO_HOST_NEW_SHA:0:7}"
    fi
  fi
  exit $((128 + sig))
}
trap cleanup_on_exit EXIT
trap 'cleanup_on_signal 2' INT
trap 'cleanup_on_signal 15' TERM
trap 'cleanup_on_signal 1' HUP

normalize_repo_url() {
  local u="$1"
  u="${u%/}"
  u="${u%.git}"
  printf '%s' "$u"
}

check_origin_url() {
  local actual norm expected
  actual="$(git -C "$BOX_DIR" remote get-url "$UPDATE_REMOTE" 2>/dev/null)" \
    || die "git remote '$UPDATE_REMOTE' is not configured in $BOX_DIR"
  norm="$(normalize_repo_url "$actual")"
  if [[ -n "$UPDATE_REPO_URL" ]]; then
    expected="$(normalize_repo_url "$UPDATE_REPO_URL")"
    [[ "$norm" == "$expected" ]] \
      || die "remote '$UPDATE_REMOTE' URL ($actual) does not match configured UPDATE_REPO_URL ($UPDATE_REPO_URL)"
    return 0
  fi
  case "$norm" in
    https://github.com/8thlyr/imessage-box|\
    git@github.com:8thlyr/imessage-box|\
    ssh://git@github.com/8thlyr/imessage-box)
      return 0 ;;
    *)
      die "remote '$UPDATE_REMOTE' URL ($actual) does not match official 8thlyr/imessage-box; restore origin or set UPDATE_REPO_URL in $BOX_CONF" ;;
  esac
}

check_git_clean_and_branch() {
  local expected_branch="${1:-$UPDATE_BRANCH}" git_dir cur_branch dirty
  have git || die "git is not installed"
  git -C "$BOX_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
    || die "$BOX_DIR is not a git working tree"
  git_dir="$(git -C "$BOX_DIR" rev-parse --git-dir)"
  [[ "$git_dir" == /* ]] || git_dir="$BOX_DIR/$git_dir"
  if [[ -e "$git_dir/MERGE_HEAD" || -e "$git_dir/REBASE_HEAD" || -e "$git_dir/CHERRY_PICK_HEAD" || -d "$git_dir/rebase-merge" || -d "$git_dir/rebase-apply" ]]; then
    die "a git merge/rebase/cherry-pick is in progress in $BOX_DIR; finish or abort it before running ./update.sh"
  fi
  cur_branch="$(git -C "$BOX_DIR" symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
  [[ -n "$cur_branch" ]] \
    || die "repo is on a detached HEAD; check out '$expected_branch' before running ./update.sh"
  [[ "$cur_branch" == "$expected_branch" ]] \
    || die "repo is on branch '$cur_branch', expected '$expected_branch'; switch branches or set UPDATE_BRANCH in $BOX_CONF"
  dirty="$(git -C "$BOX_DIR" status --porcelain --untracked-files=normal)"
  [[ -z "$dirty" ]] \
    || die "working tree in $BOX_DIR is not clean; commit, stash, or remove local changes before running ./update.sh"
}

fetch_and_check_host() {
  HOST_STATUS=""
  HOST_SKIP_REASON=""
  HOST_SKIP_HINT=""
  LOCAL_SHA=""
  REMOTE_SHA=""
  HOST_BEHIND=0

  if ! have git; then
    HOST_STATUS="skipped"
    HOST_SKIP_REASON="git is not installed"
    HOST_SKIP_HINT="install git and clone https://github.com/8thlyr/imessage-box, or download a new release archive to upgrade host scripts"
    return 0
  fi
  local git_top box_phys
  git_top="$(git -C "$BOX_DIR" rev-parse --show-toplevel 2>/dev/null || true)"
  if [[ -n "$git_top" ]]; then
    git_top="$(cd "$git_top" && pwd -P)"
  fi
  box_phys="$(cd "$BOX_DIR" && pwd -P)"
  if [[ -z "$git_top" || "$git_top" != "$box_phys" ]]; then
    HOST_STATUS="skipped"
    HOST_SKIP_REASON="not a git checkout"
    HOST_SKIP_HINT="download a new release tarball or git clone https://github.com/8thlyr/imessage-box to upgrade host scripts"
    return 0
  fi

  LOCAL_SHA="$(git -C "$BOX_DIR" rev-parse HEAD 2>/dev/null || true)"
  local cur_branch tag
  cur_branch="$(git -C "$BOX_DIR" symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
  if [[ -z "$cur_branch" ]]; then
    tag="$(git -C "$BOX_DIR" describe --tags --exact-match HEAD 2>/dev/null || true)"
    HOST_STATUS="skipped"
    if [[ -n "$tag" ]]; then
      HOST_SKIP_REASON="detached HEAD at tag $tag (${LOCAL_SHA:0:7})"
    else
      HOST_SKIP_REASON="detached HEAD (${LOCAL_SHA:0:7})"
    fi
    HOST_SKIP_HINT="check out a newer release tag or run 'git checkout $UPDATE_BRANCH' to upgrade host scripts"
    return 0
  fi
  if [[ "$cur_branch" != "$UPDATE_BRANCH" ]]; then
    HOST_STATUS="skipped"
    HOST_SKIP_REASON="on branch '$cur_branch', expected '$UPDATE_BRANCH'"
    HOST_SKIP_HINT="run 'git checkout $UPDATE_BRANCH' or set UPDATE_BRANCH in $BOX_CONF to upgrade host scripts"
    return 0
  fi
  if ! git -C "$BOX_DIR" remote get-url "$UPDATE_REMOTE" >/dev/null 2>&1; then
    HOST_STATUS="skipped"
    HOST_SKIP_REASON="git remote '$UPDATE_REMOTE' is not configured"
    HOST_SKIP_HINT="run 'git remote add $UPDATE_REMOTE https://github.com/8thlyr/imessage-box.git' (or set UPDATE_REMOTE in $BOX_CONF) to upgrade host scripts"
    return 0
  fi

  check_git_clean_and_branch "$UPDATE_BRANCH"
  check_origin_url
  local git_dir
  git_dir="$(git -C "$BOX_DIR" rev-parse --git-dir)"
  [[ "$git_dir" == /* ]] || git_dir="$BOX_DIR/$git_dir"
  if have flock; then
    exec 8>"$git_dir/imessage-box-fetch.lock"
    flock -w 30 8 || { exec 8>&-; die "timed out waiting for git fetch lock ($git_dir/imessage-box-fetch.lock)"; }
  fi
  if ! GIT_TERMINAL_PROMPT=0 git -C "$BOX_DIR" fetch --quiet --no-tags "$UPDATE_REMOTE" "$UPDATE_BRANCH" 8>&- 9>&-; then
    have flock && exec 8>&-
    die "failed to fetch $UPDATE_REMOTE/$UPDATE_BRANCH (check network or remote configuration)"
  fi
  LOCAL_SHA="$(git -C "$BOX_DIR" rev-parse HEAD)"
  REMOTE_SHA="$(git -C "$BOX_DIR" rev-parse FETCH_HEAD)"
  if have flock; then
    exec 8>&-
  fi
  HOST_BEHIND=0
  if [[ "$LOCAL_SHA" == "$REMOTE_SHA" ]]; then
    HOST_STATUS="up-to-date"
  elif git -C "$BOX_DIR" merge-base --is-ancestor "$LOCAL_SHA" "$REMOTE_SHA"; then
    HOST_STATUS="update-available"
    HOST_BEHIND="$(git -C "$BOX_DIR" rev-list --count "$LOCAL_SHA..$REMOTE_SHA")"
  elif git -C "$BOX_DIR" merge-base --is-ancestor "$REMOTE_SHA" "$LOCAL_SHA"; then
    die "local '$UPDATE_BRANCH' (${LOCAL_SHA:0:7}) is ahead of $UPDATE_REMOTE/$UPDATE_BRANCH (${REMOTE_SHA:0:7}); refusing non-fast-forward update"
  else
    die "local '$UPDATE_BRANCH' (${LOCAL_SHA:0:7}) has diverged from $UPDATE_REMOTE/$UPDATE_BRANCH (${REMOTE_SHA:0:7}); resolve manually (update.sh only does fast-forward updates)"
  fi
}

# Parse default BB_VERSION and BB_SHA256 from lib/common.sh (disk or git ref) without executing remote code,
# then apply BOX_CONF and caller environment overrides with lib/common.sh precedence.
resolve_pins() {
  local git_ref="${1:-}" common_text def_ver def_sha eff_ver eff_sha eff_zip parsed
  if [[ -n "$git_ref" ]]; then
    common_text="$(git -C "$BOX_DIR" show "$git_ref:lib/common.sh" 2>/dev/null)" \
      || die "could not read lib/common.sh from $git_ref"
  else
    [[ -r "$BOX_DIR/lib/common.sh" ]] || die "missing $BOX_DIR/lib/common.sh"
    common_text="$(cat "$BOX_DIR/lib/common.sh")"
  fi
  parsed="$(python3 - "$common_text" <<'PY'
import re, sys
text = sys.argv[1]
def find(name):
    m = re.search(rf'^{name}="\$\{{{name}:-([^}}]+)\}}"', text, re.M)
    if m:
        return m.group(1)
    m = re.search(rf'^{name}=["\']?([^"\'\s#]+)["\']?', text, re.M)
    return m.group(1) if m else ""
print(find("BB_VERSION"))
print(find("BB_SHA256"))
PY
)"
  def_ver="$(printf '%s\n' "$parsed" | sed -n '1p')"
  def_sha="$(printf '%s\n' "$parsed" | sed -n '2p' | tr 'A-F' 'a-f')"
  [[ -n "$def_ver" && -n "$def_sha" ]] || die "could not parse pinned BB_VERSION/BB_SHA256 from lib/common.sh"

  # Match lib/common.sh precedence: env sets initial value, BOX_CONF overrides if present, else defaults.
  local conf_vals
  conf_vals="$(
    unset BB_VERSION BB_SHA256 BB_ZIP
    [[ -n "$_ENV_BB_VERSION_SET" ]] && BB_VERSION="$_ENV_BB_VERSION"
    [[ -n "$_ENV_BB_SHA256_SET" ]] && BB_SHA256="$_ENV_BB_SHA256"
    [[ -n "$_ENV_BB_ZIP_SET" ]] && BB_ZIP="$_ENV_BB_ZIP"
    # shellcheck source=/dev/null
    [[ -f "$BOX_CONF" ]] && . "$BOX_CONF"
    printf '%s\n%s\n%s\n' "${BB_VERSION:-}" "${BB_SHA256:-}" "${BB_ZIP:-}"
  )"
  eff_ver="$(printf '%s\n' "$conf_vals" | sed -n '1p')"
  eff_sha="$(printf '%s\n' "$conf_vals" | sed -n '2p' | tr 'A-F' 'a-f')"
  eff_zip="$(printf '%s\n' "$conf_vals" | sed -n '3p')"

  [[ -n "$eff_ver" ]] || eff_ver="$def_ver"
  [[ -n "$eff_sha" ]] || eff_sha="$def_sha"

  [[ "$eff_ver" =~ ^[0-9]+(\.[0-9]+)*([._-][0-9A-Za-z.-]+)?$ ]] \
    || die "invalid BB_VERSION '$eff_ver'"
  [[ "$eff_sha" =~ ^[0-9a-f]{64}$ ]] \
    || die "BB_SHA256 must be a 64-character SHA-256 hex digest (got '${eff_sha:-empty}')"
  if [[ "$eff_ver" != "$def_ver" && "$eff_sha" == "$def_sha" ]]; then
    die "BB_VERSION was overridden to $eff_ver without updating BB_SHA256 (still matches pinned $def_ver); set matching BB_SHA256 in $BOX_CONF"
  fi

  TARGET_BB_VERSION="$eff_ver"
  TARGET_BB_SHA256="$eff_sha"
  TARGET_BB_ZIP="${eff_zip:-$CACHE_DIR/BlueBubbles-$eff_ver-mac.zip}"
}

compare_versions() {
  python3 - "$1" "$2" <<'PY'
import re, sys
def key(v):
    m = re.match(r'^(\d+(?:\.\d+)*)(?:[._-](.+))?$', v)
    if m:
        main, pre = m.group(1), m.group(2) or ""
    else:
        main, _, pre = v.partition("-")
    nums = [int(x) for x in re.findall(r'\d+', main)]
    # Release > prerelease when numeric prefix matches.
    pre_parts = []
    if pre:
        for tok in re.split(r'[._-]', pre):
            pre_parts.append((0, int(tok)) if tok.isdigit() else (1, tok))
    return (nums, 1 if not pre else 0, pre_parts)
a, b = key(sys.argv[1]), key(sys.argv[2])
# Pad numeric tuples to equal length before comparing.
m = max(len(a[0]), len(b[0]))
a = (a[0] + [0] * (m - len(a[0])), a[1], a[2])
b = (b[0] + [0] * (m - len(b[0])), b[1], b[2])
print(-1 if a < b else (1 if a > b else 0))
PY
}

check_guest_prereqs() {
  vm_running || die "VM $VM_NAME is not running; start it with ./vm.sh start before running ./update.sh"
  [[ -r "$SECRETS/guest_ssh_ed25519" ]] || die "missing guest SSH key at $SECRETS/guest_ssh_ed25519 (run ./install.sh first)"
  [[ -r "$SECRETS/bluebubbles-password" ]] || die "missing BlueBubbles password at $SECRETS/bluebubbles-password (run ./install.sh first)"
  [[ -r "$GUEST_UPDATER" ]] || die "missing guest updater script at $GUEST_UPDATER"
}

_parse_guest_probe() {
  local out="$1" k v
  GUEST_OS_VERSION="" GUEST_ARCH="" GUEST_APP_EXISTS=0 GUEST_APP_VERSION=""
  GUEST_APP_BUNDLE_ID="" GUEST_SIP_STATUS="" GUEST_BACKUP_EXISTS=0
  GUEST_BACKUP_VERSION="" GUEST_FREE_KB=0 GUEST_TUNNEL_RUNNING=0
  while IFS='=' read -r k v; do
    case "$k" in
      OS_VERSION) GUEST_OS_VERSION="$v" ;;
      ARCH) GUEST_ARCH="$v" ;;
      APP_EXISTS) GUEST_APP_EXISTS="$v" ;;
      APP_VERSION) GUEST_APP_VERSION="$v" ;;
      APP_BUNDLE_ID) GUEST_APP_BUNDLE_ID="$v" ;;
      SIP_STATUS) GUEST_SIP_STATUS="$v" ;;
      BACKUP_EXISTS) GUEST_BACKUP_EXISTS="$v" ;;
      BACKUP_VERSION) GUEST_BACKUP_VERSION="$v" ;;
      FREE_KB) GUEST_FREE_KB="$v" ;;
      TUNNEL_RUNNING) GUEST_TUNNEL_RUNNING="$v" ;;
    esac
  done <<< "$out"
  [[ -n "$GUEST_OS_VERSION" ]]
}

try_probe_guest() {
  local out
  out="$(gssh 'bash -s -- probe' < "$GUEST_UPDATER" 2>/dev/null)" || return 1
  _parse_guest_probe "$out"
}

probe_guest() {
  local out
  out="$(gssh 'bash -s -- probe' < "$GUEST_UPDATER")" \
    || die "could not reach guest over SSH on 127.0.0.1:$SSH_PORT (check ./vm.sh ssh true)"
  _parse_guest_probe "$out" || die "guest probe returned empty macOS version"
}

run_guest_rollback() {
  local rstage="" rc=0
  if [[ -r "$SECRETS/mac-user-password" ]] \
    && rstage="$(gssh 'bash -s -- init-stage' < "$GUEST_UPDATER" 2>/dev/null)" \
    && [[ -n "$rstage" ]]; then
    if gssh "sh -c 'umask 077; cat > \"\$1\" && chmod 700 \"\$1\"' _ $(printf '%q' "$rstage/guest-update.sh")" < "$GUEST_UPDATER" 2>/dev/null; then
      gssh "GUEST_SUDO_PW_STDIN=1 bash $(printf '%q' "$rstage/guest-update.sh") rollback" < "$SECRETS/mac-user-password" || rc=$?
      gssh "bash -s -- cleanup-stage $(printf '%q' "$rstage")" < "$GUEST_UPDATER" >/dev/null 2>&1 || true
      return "$rc"
    fi
    gssh "bash -s -- cleanup-stage $(printf '%q' "$rstage")" < "$GUEST_UPDATER" >/dev/null 2>&1 || true
  fi
  gssh 'bash -s -- rollback' < "$GUEST_UPDATER"
}

# If guest apply may have switched BlueBubbles to target_ver, roll guest back when a backup exists.
# Returns 0 if guest was not updated, could not be probed, or rolled back cleanly;
# returns 1 if guest is confirmed on target_ver and rollback could not complete.
rollback_guest_if_applied() {
  local target_ver="$1" reason="$2"
  if ! try_probe_guest; then
    warn "could not probe guest state after $reason; check ./status.sh"
    return 0
  fi
  if [[ "$GUEST_APP_VERSION" != "$target_ver" ]]; then
    return 0
  fi
  if [[ "$GUEST_BACKUP_EXISTS" != 1 ]]; then
    warn "guest BlueBubbles is at $target_ver after $reason with no backup to restore"
    return 1
  fi
  warn "rolling back guest BlueBubbles after $reason"
  if run_guest_rollback >/dev/null; then
    ok "guest BlueBubbles restored to ${GUEST_BACKUP_VERSION:-previous version}"
    return 0
  fi
  warn "automatic guest rollback failed after $reason"
  return 1
}

read_api_info() {
  local raw parsed
  API_VERSION="" API_PRIVATE_API=0 API_HELPER_CONNECTED=0
  bb_api_safe ping 2>/dev/null | grep -q pong || return 1
  raw="$(bb_api_safe server/info 2>/dev/null || true)"
  [[ -n "$raw" ]] || return 1
  parsed="$(python3 -c '
import json, sys
payload = json.load(sys.stdin)
d = payload.get("data") if isinstance(payload, dict) else None
if not isinstance(d, dict):
    sys.exit(1)
print(d.get("server_version") or "")
print(1 if d.get("private_api") else 0)
print(1 if d.get("helper_connected") else 0)
' <<<"$raw" 2>/dev/null)" || return 1
  [[ -n "$parsed" ]] || return 1
  API_VERSION="$(printf '%s\n' "$parsed" | sed -n '1p')"
  API_PRIVATE_API="$(printf '%s\n' "$parsed" | sed -n '2p')"
  API_HELPER_CONNECTED="$(printf '%s\n' "$parsed" | sed -n '3p')"
  return 0
}

verify_bb_api() {
  local expected_ver="${1:-}" require_papi="${2:-0}" expect_helper="${3:-0}"
  local deadline now matched=0 helper_wait_until=0 api_up_no_helper=0 last_api_ver=""
  now="$(date +%s)"
  deadline=$((now + UPDATE_API_TIMEOUT_S))
  while true; do
    if read_api_info; then
      if [[ -z "$expected_ver" || "$API_VERSION" == "$expected_ver" ]]; then
        if [[ "$require_papi" == 1 && "$API_PRIVATE_API" != 1 ]]; then
          warn "BlueBubbles Private API reported off after update (was on before)"
          return 1
        fi
        if [[ "$expect_helper" != 1 || "$API_HELPER_CONNECTED" == 1 ]]; then
          matched=1
          break
        fi
        api_up_no_helper=1
        last_api_ver="$API_VERSION"
        if (( helper_wait_until == 0 )); then
          helper_wait_until=$(( $(date +%s) + 10 ))
          (( helper_wait_until > deadline )) && helper_wait_until="$deadline"
        fi
        if (( $(date +%s) >= helper_wait_until )); then
          break
        fi
      fi
    fi
    if (( $(date +%s) >= deadline )); then
      break
    fi
    sleep "$UPDATE_API_POLL_S"
  done
  if (( ! matched )); then
    if (( api_up_no_helper )); then
      warn "BlueBubbles API is up ($last_api_ver), but Private API helper did not reconnect (was connected before update; check ./doctor.sh or ./vm.sh private-api status)"
    fi
    return 1
  fi
  if ! gssh 'bash -s -- check-tunnels' < "$GUEST_UPDATER" >/dev/null 2>&1; then
    warn "unexpected tunnel process detected in guest after BlueBubbles start"
    return 1
  fi
  return 0
}

sha256_matches() {
  local file="$1" expected="$2"
  [[ -f "$file" ]] || return 1
  printf '%s  %s\n' "$expected" "$file" | sha256sum -c --quiet - 2>/dev/null
}

fetch_bb_zip() {
  local ver="$1" sha="$2" out="$3" url tmp
  if sha256_matches "$out" "$sha"; then
    log "using verified cached BlueBubbles $ver ($out)"
    return 0
  fi
  mkdir -p "$(dirname "$out")"
  url="https://github.com/BlueBubblesApp/bluebubbles-server/releases/download/v${ver}/BlueBubbles-${ver}-mac.zip"
  log "downloading BlueBubbles $ver from $url"
  tmp="$(umask 077; mktemp "$(dirname "$out")/.BlueBubbles-${ver}.XXXXXX.part")"
  ACTIVE_TMP_PART="$tmp"
  if ! run_interruptible curl -fL --retry 3 -o "$tmp" "$url" 9>&-; then
    rm -f "$tmp"
    ACTIVE_TMP_PART=""
    warn "failed to download BlueBubbles $ver from $url"
    return 1
  fi
  if ! sha256_matches "$tmp" "$sha"; then
    rm -f "$tmp"
    ACTIVE_TMP_PART=""
    warn "checksum mismatch for BlueBubbles $ver (expected $sha)"
    return 1
  fi
  mv -f "$tmp" "$out"
  ACTIVE_TMP_PART=""
  return 0
}

inspect_bb_zip() {
  local zip_path="$1" expected_ver="$2" guest_os="$3"
  python3 - "$zip_path" "$expected_ver" "$guest_os" <<'PY'
import plistlib, re, sys, zipfile

zip_path, expected_ver, guest_os = sys.argv[1:4]
def ver_tuple(v):
    return tuple(int(x) for x in re.findall(r'\d+', v.partition("-")[0]))

try:
    zf = zipfile.ZipFile(zip_path)
except zipfile.BadZipFile as exc:
    sys.exit(f"corrupt BlueBubbles archive: {exc}")

with zf:
    names = set()
    for info in zf.infolist():
        name = info.filename
        if name.startswith("/") or "\\" in name or ".." in name.split("/"):
            sys.exit(f"unsafe path in BlueBubbles archive: {name}")
        names.add(name)
    plist_name = "BlueBubbles.app/Contents/Info.plist"
    if plist_name not in names:
        sys.exit("BlueBubbles archive is missing BlueBubbles.app/Contents/Info.plist")
    try:
        plist = plistlib.loads(zf.read(plist_name))
    except Exception as exc:
        sys.exit(f"invalid Info.plist in BlueBubbles archive: {exc}")

    bundle_id = str(plist.get("CFBundleIdentifier", ""))
    ver = str(plist.get("CFBundleShortVersionString", ""))
    exe = str(plist.get("CFBundleExecutable", ""))
    min_os = str(plist.get("LSMinimumSystemVersion", ""))

    if bundle_id != "com.BlueBubbles.BlueBubbles-Server":
        sys.exit(f"unexpected CFBundleIdentifier '{bundle_id}' in BlueBubbles archive")
    if ver != expected_ver:
        sys.exit(f"archive version '{ver}' does not match pinned BB_VERSION '{expected_ver}'")
    if not exe or f"BlueBubbles.app/Contents/MacOS/{exe}" not in names:
        sys.exit(f"BlueBubbles executable missing from archive (CFBundleExecutable={exe!r})")
    if min_os and guest_os:
        a, b = ver_tuple(guest_os), ver_tuple(min_os)
        m = max(len(a), len(b))
        a += (0,) * (m - len(a))
        b += (0,) * (m - len(b))
        if a < b:
            sys.exit(
                f"BlueBubbles {ver} requires macOS {min_os}, but guest is running macOS {guest_os} "
                "(update.sh does not upgrade macOS)"
            )
PY
}

git_rollback_nondestructive() {
  local branch="$1" old_sha="$2" new_sha="$3" head_sha
  [[ "$old_sha" != "$new_sha" ]] || return 0
  check_git_clean_and_branch "$branch"
  head_sha="$(git -C "$BOX_DIR" rev-parse HEAD)"
  [[ "$head_sha" == "$new_sha" ]] \
    || die "cannot roll back host scripts: HEAD is ${head_sha:0:7}, expected recorded ${new_sha:0:7} (refusing destructive git reset)"
  git -C "$BOX_DIR" merge-base --is-ancestor "$old_sha" "$new_sha" \
    || die "cannot roll back host scripts: recorded ${old_sha:0:7} is not an ancestor of ${new_sha:0:7}"
  git -C "$BOX_DIR" checkout --quiet --detach "$old_sha" || return 1
  if ! git -C "$BOX_DIR" update-ref -m "imessage-box update rollback" "refs/heads/$branch" "$old_sha" "$new_sha"; then
    git -C "$BOX_DIR" checkout --quiet "$branch" >/dev/null 2>&1 || true
    return 1
  fi
  git -C "$BOX_DIR" checkout --quiet "$branch"
}

save_last_update() {
  local host_updated="$1" guest_updated="$2" branch="$3" old_sha="$4" new_sha="$5" old_bb="$6" new_bb="$7"
  local tmp
  umask 077
  mkdir -p "$UPDATE_DIR"
  chmod 700 "$UPDATE_DIR"
  tmp="$(mktemp "$UPDATE_DIR/.last-update.XXXXXX")"
  cat > "$tmp" <<EOF
UPDATE_TIME=$(date -Is)
HOST_UPDATED=$host_updated
GUEST_UPDATED=$guest_updated
HOST_BRANCH=$branch
HOST_OLD_SHA=$old_sha
HOST_NEW_SHA=$new_sha
BB_OLD_VERSION=$old_bb
BB_NEW_VERSION=$new_bb
EOF
  chmod 600 "$tmp"
  mv -f "$tmp" "$LAST_UPDATE_FILE"
}

acquire_host_lock() {
  ensure_state_dirs
  if have flock; then
    exec 9>"$STATE_DIR/install.lock"
    flock -n 9 || die "another install or update is already running (lock: $STATE_DIR/install.lock)"
  fi
}

cmd_check() {
  step "Checking host scripts and guest BlueBubbles (dry check)"
  fetch_and_check_host
  if [[ "$HOST_STATUS" == "update-available" ]]; then
    printf 'host         update available (%s: %s -> %s, %s commit(s))\n' \
      "$UPDATE_BRANCH" "${LOCAL_SHA:0:7}" "${REMOTE_SHA:0:7}" "$HOST_BEHIND"
    resolve_pins "$REMOTE_SHA"
  elif [[ "$HOST_STATUS" == "skipped" ]]; then
    printf 'host         skipped (%s)\n' "$HOST_SKIP_REASON"
    log "host upgrade: $HOST_SKIP_HINT"
    resolve_pins ""
  else
    printf 'host         up to date (%s @ %s)\n' "$UPDATE_BRANCH" "${LOCAL_SHA:0:7}"
    resolve_pins ""
  fi

  if ! vm_running; then
    printf 'guest        skipped (VM %s is not running; start it with ./vm.sh start to check BlueBubbles)\n' "$VM_NAME"
    printf 'BlueBubbles  pinned %s (sha256: %s...; guest check skipped while VM is stopped)\n' \
      "$TARGET_BB_VERSION" "${TARGET_BB_SHA256:0:12}"
    if sha256_matches "$TARGET_BB_ZIP" "$TARGET_BB_SHA256"; then
      inspect_bb_zip "$TARGET_BB_ZIP" "$TARGET_BB_VERSION" "" \
        || die "cached BlueBubbles archive failed compatibility check"
      printf 'archive      cached (%s)\n' "$TARGET_BB_ZIP"
    else
      printf 'archive      will download BlueBubbles-%s-mac.zip on update\n' "$TARGET_BB_VERSION"
    fi
    ok "dry check passed (guest checks skipped while VM is stopped); nothing was modified"
    return 0
  fi

  check_guest_prereqs
  probe_guest
  printf 'macOS        %s (%s, SIP %s; not upgraded by update.sh)\n' \
    "$GUEST_OS_VERSION" "${GUEST_ARCH:-unknown}" "${GUEST_SIP_STATUS:-unknown}"
  [[ "$GUEST_ARCH" == x86_64 ]] || die "the pinned BlueBubbles release requires an Intel macOS guest"
  if [[ "$GUEST_APP_EXISTS" == 1 && -n "$GUEST_APP_BUNDLE_ID" && "$GUEST_APP_BUNDLE_ID" != "com.BlueBubbles.BlueBubbles-Server" ]]; then
    die "installed app bundle ID is '$GUEST_APP_BUNDLE_ID', expected 'com.BlueBubbles.BlueBubbles-Server'"
  fi
  if (( GUEST_FREE_KB > 0 && GUEST_FREE_KB < 262144 )); then
    warn "guest /Applications volume is low on space (${GUEST_FREE_KB} KB free)"
  fi
  if [[ "$GUEST_TUNNEL_RUNNING" == 1 ]]; then
    warn "unexpected tunnel process (cloudflared/ngrok/zrok) is running in guest"
  fi
  if [[ "$GUEST_BACKUP_EXISTS" == 1 ]]; then
    printf 'backup       guest backup available (BlueBubbles %s)\n' "${GUEST_BACKUP_VERSION:-unknown}"
  fi

  local cmp bb_note="up to date"
  if [[ "$GUEST_APP_EXISTS" != 1 || -z "$GUEST_APP_VERSION" ]]; then
    die "finish installing BlueBubbles with ./install.sh before updating"
  else
    cmp="$(compare_versions "$GUEST_APP_VERSION" "$TARGET_BB_VERSION")"
    if [[ "$cmp" == -1 ]]; then
      bb_note="update available ($GUEST_APP_VERSION -> $TARGET_BB_VERSION)"
    elif [[ "$cmp" == 0 ]]; then
      bb_note="up to date ($GUEST_APP_VERSION)"
    else
      die "installed BlueBubbles ($GUEST_APP_VERSION) is newer than pinned ($TARGET_BB_VERSION); refusing downgrade"
    fi
  fi
  printf 'BlueBubbles  %s (pinned sha256: %s...)\n' "$bb_note" "${TARGET_BB_SHA256:0:12}"

  if sha256_matches "$TARGET_BB_ZIP" "$TARGET_BB_SHA256"; then
    inspect_bb_zip "$TARGET_BB_ZIP" "$TARGET_BB_VERSION" "$GUEST_OS_VERSION" \
      || die "cached BlueBubbles archive failed compatibility check"
    printf 'archive      cached and compatible (%s)\n' "$TARGET_BB_ZIP"
  else
    printf 'archive      will download BlueBubbles-%s-mac.zip on update\n' "$TARGET_BB_VERSION"
  fi

  if read_api_info; then
    printf 'API          up (server %s, private API %s)\n' \
      "$API_VERSION" "$([[ "$API_PRIVATE_API" == 1 ]] && echo on || echo off)"
  else
    warn "BlueBubbles API is not currently answering on $(local_addr):$BB_PORT"
  fi
  ok "dry check passed; nothing was modified"
}

cmd_update() {
  refuse_root "./update.sh"
  acquire_host_lock

  step "Checking host repository and guest state"
  fetch_and_check_host
  if [[ "$HOST_STATUS" == "skipped" ]]; then
    warn "skipping host script update ($HOST_SKIP_REASON); $HOST_SKIP_HINT"
  fi
  check_guest_prereqs
  probe_guest

  local prev_papi=0 prev_helper=0
  if read_api_info; then
    prev_papi="$API_PRIVATE_API"
    prev_helper="$API_HELPER_CONNECTED"
  fi

  [[ "$GUEST_APP_BUNDLE_ID" == "com.BlueBubbles.BlueBubbles-Server" && -n "$GUEST_APP_VERSION" ]] \
    || die "no recognized BlueBubbles server to update; finish ./install.sh first"
  [[ "$GUEST_ARCH" == x86_64 ]] || die "the pinned BlueBubbles release requires an Intel macOS guest"
  # Pre-validate target pins and version direction BEFORE modifying host git history.
  if [[ "$HOST_STATUS" == "update-available" ]]; then
    resolve_pins "$REMOTE_SHA"
  else
    resolve_pins ""
  fi
  if [[ "$GUEST_APP_EXISTS" == 1 && -n "$GUEST_APP_VERSION" ]]; then
    local pre_cmp
    pre_cmp="$(compare_versions "$GUEST_APP_VERSION" "$TARGET_BB_VERSION")"
    if [[ "$pre_cmp" == 1 ]]; then
      die "installed BlueBubbles ($GUEST_APP_VERSION) is newer than pinned ($TARGET_BB_VERSION); refusing downgrade (use ./update.sh --rollback to revert)"
    fi
  fi

  local host_did_update=0 guest_did_update=0 old_bb_ver="$GUEST_APP_VERSION"
  local need_guest=0
  [[ "$GUEST_APP_VERSION" == "$TARGET_BB_VERSION" ]] || need_guest=1

  # Obtain and validate the BlueBubbles archive BEFORE mutating the host git repository.
  if (( need_guest )); then
    step "Preparing BlueBubbles $TARGET_BB_VERSION archive"
    if ! fetch_bb_zip "$TARGET_BB_VERSION" "$TARGET_BB_SHA256" "$TARGET_BB_ZIP"; then
      die "could not obtain verified BlueBubbles $TARGET_BB_VERSION archive"
    fi
    local inspect_err=""
    if ! inspect_err="$(inspect_bb_zip "$TARGET_BB_ZIP" "$TARGET_BB_VERSION" "$GUEST_OS_VERSION" 2>&1)"; then
      die "BlueBubbles compatibility check failed: $inspect_err"
    fi
  fi

  if [[ "$HOST_STATUS" == "update-available" ]]; then
    step "Updating host scripts ($UPDATE_BRANCH: ${LOCAL_SHA:0:7} -> ${REMOTE_SHA:0:7})"
    git -C "$BOX_DIR" merge --ff-only --quiet "$REMOTE_SHA" \
      || die "fast-forward merge failed; host repository was not modified"
    host_did_update=1
    UNDO_HOST_PENDING=1
    UNDO_HOST_BRANCH="$UPDATE_BRANCH"
    UNDO_HOST_OLD_SHA="$LOCAL_SHA"
    UNDO_HOST_NEW_SHA="$REMOTE_SHA"
    ok "host scripts updated (${LOCAL_SHA:0:7} -> ${REMOTE_SHA:0:7})"
  elif [[ "$HOST_STATUS" != "skipped" ]]; then
    log "host scripts already up to date ($UPDATE_BRANCH @ ${LOCAL_SHA:0:7})"
  fi

  undo_host_if_needed() {
    if (( host_did_update )); then
      UNDO_HOST_PENDING=0
      warn "rolling back host scripts to ${LOCAL_SHA:0:7}"
      if git_rollback_nondestructive "$UPDATE_BRANCH" "$LOCAL_SHA" "$REMOTE_SHA"; then
        ok "host scripts restored to ${LOCAL_SHA:0:7}"
      else
        warn "automatic host rollback failed; repo remains at ${REMOTE_SHA:0:7}"
      fi
    fi
  }

  if (( need_guest )); then
    step "Updating BlueBubbles in guest (${old_bb_ver:-none} -> $TARGET_BB_VERSION on macOS $GUEST_OS_VERSION)"
    local stage_dir=""
    if ! stage_dir="$(gssh 'bash -s -- init-stage' < "$GUEST_UPDATER")" || [[ -z "$stage_dir" ]]; then
      undo_host_if_needed
      die "failed to initialize secure staging directory in guest"
    fi
    ACTIVE_STAGE_DIR="$stage_dir"

    log "transferring verified archive to guest over SSH"
    if ! run_interruptible gssh "sh -c 'umask 077; cat > \"\$1\" && chmod 600 \"\$1\"' _ $(printf '%q' "$stage_dir/bluebubbles.zip")" < "$TARGET_BB_ZIP"; then
      gssh "bash -s -- cleanup-stage $(printf '%q' "$stage_dir")" < "$GUEST_UPDATER" >/dev/null 2>&1 || true
      ACTIVE_STAGE_DIR=""
      undo_host_if_needed
      die "failed to transfer BlueBubbles archive to guest over SSH"
    fi

    if ! run_interruptible gssh "sh -c 'umask 077; cat > \"\$1\" && chmod 700 \"\$1\"' _ $(printf '%q' "$stage_dir/guest-update.sh")" < "$GUEST_UPDATER"; then
      gssh "bash -s -- cleanup-stage $(printf '%q' "$stage_dir")" < "$GUEST_UPDATER" >/dev/null 2>&1 || true
      ACTIVE_STAGE_DIR=""
      undo_host_if_needed
      die "failed to transfer guest updater script over SSH"
    fi

    log "applying BlueBubbles $TARGET_BB_VERSION in guest (restarting app, not VM)"
    local apply_cmd apply_rc=0 guest_ok_for_host_undo=1
    apply_cmd="bash $(printf '%q' "$stage_dir/guest-update.sh") apply $(printf '%q' "$stage_dir") $(printf '%q' "$TARGET_BB_VERSION") $(printf '%q' "$TARGET_BB_SHA256")"
    GUEST_APPLY_STARTED=1
    GUEST_ROLLBACK_TARGET_VER="$TARGET_BB_VERSION"
    if [[ -r "$SECRETS/mac-user-password" ]]; then
      run_interruptible gssh "GUEST_SUDO_PW_STDIN=1 $apply_cmd" < "$SECRETS/mac-user-password" || apply_rc=$?
    else
      run_interruptible gssh "$apply_cmd" < /dev/null || apply_rc=$?
    fi
    if (( apply_rc != 0 )); then
      gssh "bash -s -- cleanup-stage $(printf '%q' "$stage_dir")" < "$GUEST_UPDATER" >/dev/null 2>&1 || true
      ACTIVE_STAGE_DIR=""
      if ! rollback_guest_if_applied "$TARGET_BB_VERSION" "guest apply failure"; then
        warn "host rollback skipped because guest BlueBubbles could not be rolled back; inspect with ./doctor.sh"
        guest_ok_for_host_undo=0
      fi
      GUEST_APPLY_STARTED=0
      if (( guest_ok_for_host_undo )); then
        undo_host_if_needed
      else
        UNDO_HOST_PENDING=0
      fi
      die "guest BlueBubbles update failed; verify the guest with ./doctor.sh"
    fi
    ACTIVE_STAGE_DIR=""

    log "verifying BlueBubbles API on $(local_addr):$BB_PORT"
    if ! verify_bb_api "$TARGET_BB_VERSION" "$prev_papi" "$prev_helper"; then
      warn "BlueBubbles $TARGET_BB_VERSION failed post-update API verification; rolling back automatically"
      guest_ok_for_host_undo=1
      if run_guest_rollback; then
        GUEST_APPLY_STARTED=0
        if verify_bb_api "$old_bb_ver" 0 0; then
          ok "guest BlueBubbles restored to ${old_bb_ver:-previous version} and answering"
        else
          warn "guest BlueBubbles rolled back, but API did not answer yet (check ./status.sh)"
        fi
      else
        GUEST_APPLY_STARTED=0
        guest_ok_for_host_undo=0
        warn "automatic guest rollback failed; host rollback skipped (inspect guest over ./vm.sh ssh)"
      fi
      if (( guest_ok_for_host_undo )); then
        undo_host_if_needed
      else
        UNDO_HOST_PENDING=0
      fi
      die "BlueBubbles $TARGET_BB_VERSION failed verification; check the rollback messages above"
    fi
    GUEST_APPLY_STARTED=0
    guest_did_update=1
    ok "BlueBubbles updated to $TARGET_BB_VERSION and API verified"
  else
    log "BlueBubbles $TARGET_BB_VERSION is already installed in guest"
    if ! verify_bb_api "$TARGET_BB_VERSION" 0 0; then
      undo_host_if_needed
      die "BlueBubbles API verification failed on $(local_addr):$BB_PORT (check ./status.sh)"
    fi
  fi

  local host_summary
  if [[ "$HOST_STATUS" == "skipped" ]]; then
    host_summary="skipped"
  elif (( host_did_update )); then
    host_summary="${REMOTE_SHA:0:7}"
  else
    host_summary="${LOCAL_SHA:0:7}"
  fi

  if (( host_did_update || guest_did_update )); then
    local save_branch="" save_old_sha="" save_new_sha=""
    if (( host_did_update )); then
      save_branch="$UPDATE_BRANCH"
      save_old_sha="$LOCAL_SHA"
      save_new_sha="$REMOTE_SHA"
    fi
    save_last_update "$host_did_update" "$guest_did_update" "$save_branch" \
      "$save_old_sha" "$save_new_sha" "$old_bb_ver" "$TARGET_BB_VERSION"
    UNDO_HOST_PENDING=0
    ok "update complete (host=$host_summary, BlueBubbles=$TARGET_BB_VERSION; undo with ./update.sh --rollback)"
  else
    UNDO_HOST_PENDING=0
    ok "already up to date (host=$host_summary, BlueBubbles=$TARGET_BB_VERSION on macOS $GUEST_OS_VERSION)"
  fi
}

cmd_rollback() {
  refuse_root "./update.sh --rollback"
  acquire_host_lock

  [[ -r "$LAST_UPDATE_FILE" ]] \
    || die "no recorded update to roll back ($LAST_UPDATE_FILE not found)"

  local host_updated=0 guest_updated=0 host_branch="" host_old="" host_new="" bb_old="" bb_new="" k v
  while IFS='=' read -r k v; do
    case "$k" in
      HOST_UPDATED) host_updated="$v" ;;
      GUEST_UPDATED) guest_updated="$v" ;;
      HOST_BRANCH) host_branch="$v" ;;
      HOST_OLD_SHA) host_old="$v" ;;
      HOST_NEW_SHA) host_new="$v" ;;
      BB_OLD_VERSION) bb_old="$v" ;;
      BB_NEW_VERSION) bb_new="$v" ;;
    esac
  done < "$LAST_UPDATE_FILE"

  [[ "$host_updated" =~ ^[01]$ && "$guest_updated" =~ ^[01]$ ]] \
    || die "invalid update record"
  (( host_updated == 1 || guest_updated == 1 )) \
    || die "recorded update in $LAST_UPDATE_FILE had no host or guest changes to roll back"

  step "Pre-checking rollback preconditions"
  if (( host_updated )); then
    [[ -n "$host_branch" && "$host_old" =~ ^[0-9a-f]{40}$ && "$host_new" =~ ^[0-9a-f]{40}$ ]] \
      || die "incomplete host rollback metadata in $LAST_UPDATE_FILE"
    check_git_clean_and_branch "$host_branch"
    local cur_head
    cur_head="$(git -C "$BOX_DIR" rev-parse HEAD)"
    [[ "$cur_head" == "$host_new" ]] \
      || die "cannot roll back host scripts: HEAD is ${cur_head:0:7}, expected recorded ${host_new:0:7} (refusing destructive git reset)"
    git -C "$BOX_DIR" merge-base --is-ancestor "$host_old" "$host_new" \
      || die "recorded commit ${host_old:0:7} is not an ancestor of ${host_new:0:7}"
  fi

  if (( guest_updated )); then
    check_guest_prereqs
    probe_guest
    [[ "$GUEST_BACKUP_EXISTS" == 1 ]] \
      || die "no BlueBubbles backup found in guest to restore"
    [[ -n "$bb_old" && "$GUEST_BACKUP_VERSION" == "$bb_old" && "$GUEST_APP_VERSION" == "$bb_new" ]] \
      || die "guest app or backup no longer matches the last update; refusing rollback"
  fi

  if (( guest_updated )); then
    step "Rolling back BlueBubbles in guest (${bb_new:-current} -> ${bb_old:-backup})"
    run_guest_rollback \
      || die "guest BlueBubbles rollback failed; host scripts were left untouched"
    # Guest backup is now consumed; checkpoint progress so a subsequent retry can finish host rollback.
    if (( host_updated )); then
      save_last_update 1 0 "$host_branch" "$host_old" "$host_new" "$bb_old" "$bb_old"
    else
      rm -f "$LAST_UPDATE_FILE"
    fi
    if ! verify_bb_api "$bb_old" 0 0; then
      die "restored BlueBubbles (${bb_old:-backup}) did not pass API verification; host scripts were left untouched"
    fi
    ok "BlueBubbles rolled back to ${bb_old:-backup} and API verified"
  fi

  if (( host_updated )); then
    step "Rolling back host scripts ($host_branch: ${host_new:0:7} -> ${host_old:0:7})"
    git_rollback_nondestructive "$host_branch" "$host_old" "$host_new"
    ok "host scripts rolled back to ${host_old:0:7}"
  fi

  rm -f "$LAST_UPDATE_FILE"
  ok "rollback complete"
}

main() {
  local mode="update"
  while (( $# )); do
    case "$1" in
      --check)
        [[ "$mode" == "update" || "$mode" == "check" ]] || die "cannot combine --check with --$mode"
        mode="check" ;;
      --rollback)
        [[ "$mode" == "update" || "$mode" == "rollback" ]] || die "cannot combine --rollback with --$mode"
        mode="rollback" ;;
      -h|--help)
        sed -n '2,11p' "$0"
        exit 0 ;;
      *)
        die "unknown option: $1 (see --help)" ;;
    esac
    shift
  done

  case "$mode" in
    check) cmd_check ;;
    update) cmd_update ;;
    rollback) cmd_rollback ;;
  esac
}

main "$@"
