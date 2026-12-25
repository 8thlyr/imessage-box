#!/usr/bin/env bash
# Opt-in host recovery watchdog for imessage-box (never enabled by default).
#   ./recover.sh check [--dry-run]                      one pass for manual use or cron
#   ./recover.sh watch [--interval SEC] [--dry-run]     foreground loop (default 60 s)
#   ./recover.sh enable [--interval SEC] [--dry-run]    install + start user systemd timer
#   ./recover.sh disable [--dry-run]                    stop + remove user systemd timer
#   ./recover.sh status                                 show persisted counters, cooldown, budget and timer
#   ./recover.sh reset                                  clear persisted failure/budget state
#   ./recover.sh privilege                              print least-privilege polkit/sudoers setup
#
# Safety: accounts for the 60 s guest LaunchAgent keepalive (2 misses = ~120 s); acts only on
# sustained outages with persisted counters, cooldown and a rolling restart budget; serializes
# on $STATE_DIR/install.lock; never starts an intentionally stopped VM; never restarts on
# iMessage sign-out, bad credentials, full host/guest disk, or host port/bind faults.
#
# Tunables (box.conf or env): RECOVER_FAIL_THRESHOLD (3), RECOVER_MIN_OUTAGE_S (150),
#   RECOVER_COOLDOWN_S (300), RECOVER_BUDGET_MAX (3), RECOVER_BUDGET_WINDOW_S (3600),
#   RECOVER_BB_MAX_ATTEMPTS (1), RECOVER_WATCH_INTERVAL (60),
#   RECOVER_HOST_MIN_FREE_MB (128), RECOVER_GUEST_MIN_FREE_MB (128).
# Exit codes: 0 healthy/skipped/recovered, 1 error/action failed, 2 bad usage,
#             3 non-recoverable fault (iMessage sign-out, bad credentials, host port fault, full disk, budget exhausted).
set -euo pipefail
. "$(dirname "$0")/lib/common.sh"

RECOVER_FAIL_THRESHOLD="${RECOVER_FAIL_THRESHOLD:-3}"
RECOVER_MIN_OUTAGE_S="${RECOVER_MIN_OUTAGE_S:-150}"
RECOVER_COOLDOWN_S="${RECOVER_COOLDOWN_S:-300}"
RECOVER_BUDGET_MAX="${RECOVER_BUDGET_MAX:-3}"
RECOVER_BUDGET_WINDOW_S="${RECOVER_BUDGET_WINDOW_S:-3600}"
RECOVER_BB_MAX_ATTEMPTS="${RECOVER_BB_MAX_ATTEMPTS:-1}"
RECOVER_WATCH_INTERVAL="${RECOVER_WATCH_INTERVAL:-60}"
RECOVER_HTTP_TIMEOUT="${RECOVER_HTTP_TIMEOUT:-10}"
RECOVER_SSH_TIMEOUT="${RECOVER_SSH_TIMEOUT:-10}"
RECOVER_HOST_MIN_FREE_MB="${RECOVER_HOST_MIN_FREE_MB:-128}"
RECOVER_GUEST_MIN_FREE_MB="${RECOVER_GUEST_MIN_FREE_MB:-128}"
RECOVER_DIR="$STATE_DIR/recover"
RECOVER_STATE="$RECOVER_DIR/state.json"
RECOVER_LOG="$LOGS/recover.log"
RECOVER_VM_SH="${RECOVER_VM_SH:-$BOX_DIR/vm.sh}"
[[ "$VM_NAME" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ ]] || die "invalid VM_NAME"

usage() { sed -n '2,21p' "$0"; }
die_usage() { printf '%s %sERROR:%s %s\n' "$(date '+%H:%M:%S')" "$C_R" "$C_0" "$*" >&2; exit 2; }
is_pos_int() { [[ "$1" =~ ^[1-9][0-9]*$ ]]; }
is_nonneg_int() { [[ "$1" =~ ^[0-9]+$ ]]; }
now_epoch() { echo "${RECOVER_NOW:-$(date +%s)}"; }

validate_config() {
  is_pos_int "$RECOVER_FAIL_THRESHOLD" || die "RECOVER_FAIL_THRESHOLD must be a positive integer"
  is_nonneg_int "$RECOVER_MIN_OUTAGE_S" || die "RECOVER_MIN_OUTAGE_S must be a non-negative integer"
  is_nonneg_int "$RECOVER_COOLDOWN_S" || die "RECOVER_COOLDOWN_S must be a non-negative integer"
  is_pos_int "$RECOVER_BUDGET_MAX" || die "RECOVER_BUDGET_MAX must be a positive integer"
  is_pos_int "$RECOVER_BUDGET_WINDOW_S" || die "RECOVER_BUDGET_WINDOW_S must be a positive integer"
  is_nonneg_int "$RECOVER_BB_MAX_ATTEMPTS" || die "RECOVER_BB_MAX_ATTEMPTS must be a non-negative integer"
  is_pos_int "$RECOVER_WATCH_INTERVAL" || die "RECOVER_WATCH_INTERVAL must be a positive integer"
  is_pos_int "$RECOVER_HTTP_TIMEOUT" || die "RECOVER_HTTP_TIMEOUT must be a positive integer"
  is_pos_int "$RECOVER_SSH_TIMEOUT" || die "RECOVER_SSH_TIMEOUT must be a positive integer"
  is_nonneg_int "$RECOVER_HOST_MIN_FREE_MB" || die "RECOVER_HOST_MIN_FREE_MB must be a non-negative integer"
  is_nonneg_int "$RECOVER_GUEST_MIN_FREE_MB" || die "RECOVER_GUEST_MIN_FREE_MB must be a non-negative integer"
}

audit_log() {
  [[ "$DRY_RUN" == 1 ]] && return 0
  [[ -d "$LOGS" ]] || mkdir -p "$LOGS" 2>/dev/null || return 0
  printf '%s %s\n' "$(date -Is)" "$*" >> "$RECOVER_LOG" 2>/dev/null || true
}

acquire_lock() {
  have flock || return 0
  if [[ "$DRY_RUN" == 1 ]]; then
    [[ -f "$STATE_DIR/install.lock" ]] || return 0
    exec 9<"$STATE_DIR/install.lock"
    if ! flock -s -n 9; then
      exec 9<&-
      return 1
    fi
    return 0
  fi
  exec 9>>"$STATE_DIR/install.lock"
  if ! flock -n 9; then
    exec 9>&-
    return 1
  fi
  return 0
}

release_lock() {
  exec 9>&-
  trap - RETURN
}

HOST_DISK_FAULT=""
check_host_disk() {
  HOST_DISK_FAULT=""
  (( RECOVER_HOST_MIN_FREE_MB > 0 )) || return 0
  local check_dir="$STATE_DIR" kb=""
  while [[ ! -d "$check_dir" && "$check_dir" != / ]]; do check_dir="$(dirname "$check_dir")"; done
  if have df; then
    kb="$(df -P -k "$check_dir" 2>/dev/null | awk 'NR==2{print $4}')"
  fi
  if [[ ! "$kb" =~ ^[0-9]+$ ]] && have python3; then
    kb="$(python3 - "$check_dir" <<'PY' 2>/dev/null
import os, sys
st = os.statvfs(sys.argv[1])
print((st.f_bavail * st.f_frsize) // 1024)
PY
)" || kb=""
  fi
  [[ "$kb" =~ ^[0-9]+$ ]] || return 0
  local avail_mb=$(( kb / 1024 ))
  if (( avail_mb < RECOVER_HOST_MIN_FREE_MB )); then
    HOST_DISK_FAULT="host disk full or critically low under $STATE_DIR (${avail_mb} MB free, need at least ${RECOVER_HOST_MIN_FREE_MB} MB)"
    return 1
  fi
  return 0
}

# state_ctl OP NOW [ARG1] [ARG2] [ARG3]
# Outputs tab-separated fields: fails outage_s bb_attempts budget_used cooldown_left last_action last_action_at last_reason manual_pending last_error_at last_error
state_ctl() {
  local op="$1" now="$2" a1="${3:-}" a2="${4:-}" a3="${5:-}"
  python3 - "$RECOVER_STATE" "$op" "$now" "$RECOVER_COOLDOWN_S" "$RECOVER_BUDGET_WINDOW_S" "$a1" "$a2" "$a3" <<'PY'
import errno, json, os, sys, tempfile

path, op, now_s, cool_s, win_s, a1, a2, a3 = sys.argv[1:9]
now, cool, win = int(now_s), int(cool_s), int(win_s)
default = {
    "consecutive_failures": 0,
    "first_failure_at": 0,
    "last_failure_at": 0,
    "last_reason": "",
    "last_action": "",
    "last_action_at": 0,
    "last_error": "",
    "last_error_at": 0,
    "bb_recover_attempts": 0,
    "manual_restart_pending": False,
    "actions": [],
}

def as_int(val, fallback=0):
    if isinstance(val, bool) or not isinstance(val, int):
        return fallback
    return val

def as_str(val, fallback=""):
    return val if isinstance(val, str) else fallback

def clean_field(val):
    return " ".join(val.split()) if val else "-"

def load():
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return dict(default)
        out = dict(default)
        for k in ("consecutive_failures", "first_failure_at", "last_failure_at", "last_action_at", "last_error_at", "bb_recover_attempts"):
            out[k] = max(0, as_int(d.get(k), 0))
        for k in ("last_reason", "last_action", "last_error"):
            out[k] = as_str(d.get(k), "")
        out["manual_restart_pending"] = bool(d.get("manual_restart_pending")) if isinstance(d.get("manual_restart_pending"), bool) else False
        raw_actions = d.get("actions")
        out["actions"] = raw_actions if isinstance(raw_actions, list) else []
        return out
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return dict(default)

def save(d):
    parent = os.path.dirname(path)
    tmp = None
    fd = None
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".state.", dir=parent)
        os.fchmod(fd, 0o600)
        f = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with f:
            json.dump(d, f, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            sys.stderr.write(
                f"ERROR: cannot write recovery state {path}: no space left on host disk; "
                f"free host disk space under STATE_DIR ({os.path.dirname(parent)}) or run ./vm.sh compact\n"
            )
            sys.exit(28)
        sys.stderr.write(f"ERROR: cannot write recovery state {path}: {exc.strerror or exc}\n")
        sys.exit(1)

d = load()
cutoff = now - win
d["actions"] = [
    a for a in d["actions"]
    if isinstance(a, dict) and not isinstance(a.get("at"), bool) and isinstance(a.get("at"), int) and cutoff <= a["at"] <= now
]

dirty = False
if op == "reset":
    d = dict(default)
    dirty = True
elif op == "clear":
    clear_manual = (a1 != "keep-manual")
    clear_error = (a1 == "healthy")
    if (
        d["consecutive_failures"]
        or d["first_failure_at"]
        or d["bb_recover_attempts"]
        or d["last_reason"]
        or (clear_manual and d["manual_restart_pending"])
        or (clear_error and (d["last_error"] or d["last_error_at"]))
    ):
        d["consecutive_failures"] = 0
        d["first_failure_at"] = 0
        d["bb_recover_attempts"] = 0
        d["last_reason"] = ""
        if clear_manual:
            d["manual_restart_pending"] = False
        if clear_error:
            d["last_error"] = ""
            d["last_error_at"] = 0
        dirty = True
elif op in ("fail", "peek-fail"):
    d["consecutive_failures"] = d["consecutive_failures"] + 1
    if not d["first_failure_at"] or d["first_failure_at"] > now:
        d["first_failure_at"] = now
    d["last_failure_at"] = now
    d["last_reason"] = a1
    if a1 != "manual-restart-incomplete":
        d["manual_restart_pending"] = False
    dirty = (op == "fail")
elif op == "record-action":
    d["actions"].append({"at": now, "action": a1, "reason": a2})
    d["last_action"] = a1
    d["last_action_at"] = now
    d["last_reason"] = a2
    if a1 == "bb-restart":
        d["bb_recover_attempts"] = d["bb_recover_attempts"] + 1
    elif a1 == "vm-restart" and a3 == "manual":
        d["manual_restart_pending"] = True
    dirty = True
elif op == "record-error":
    d["last_error"] = a1
    d["last_error_at"] = now
    dirty = True
elif op == "action-ok":
    if a1 == "vm-restart":
        d["bb_recover_attempts"] = 0
        d["consecutive_failures"] = 0
        d["first_failure_at"] = 0
        d["manual_restart_pending"] = False
        dirty = True
    if d["last_error"] or d["last_error_at"]:
        d["last_error"] = ""
        d["last_error_at"] = 0
        dirty = True
elif op != "read":
    sys.exit(2)

if dirty:
    save(d)

outage_s = max(0, now - d["first_failure_at"]) if d["first_failure_at"] else 0
last_act_at = d["last_action_at"]
cool_left = max(0, cool - (now - last_act_at)) if last_act_at and now >= last_act_at else 0
fields = [
    str(d["consecutive_failures"]),
    str(outage_s),
    str(d["bb_recover_attempts"]),
    str(len(d["actions"])),
    str(cool_left),
    clean_field(d["last_action"]),
    str(last_act_at),
    clean_field(d["last_reason"]),
    "1" if d["manual_restart_pending"] else "0",
    str(d["last_error_at"]),
    clean_field(d["last_error"]),
]
print("\t".join(fields))
PY
}

# can_restart_vm_systemd: returns 0 if current user can non-interactively restart $VM_NAME.service.
can_restart_vm_systemd() {
  [[ $EUID -eq 0 ]] && return 0
  if have pkcheck && pkcheck --action-id org.freedesktop.systemd1.manage-units \
    --process "$$" --detail unit "$VM_NAME.service" --detail verb restart >/dev/null 2>&1; then
    return 0
  fi
  if have sudo; then
    local sudo_rules=""
    if sudo_rules="$(sudo -n -l 2>/dev/null)" && [[ -n "$sudo_rules" ]]; then
      if python3 - "$VM_NAME.service" "$sudo_rules" <<'PY' 2>/dev/null
import re, sys

svc, text = sys.argv[1], sys.argv[2]
for raw in text.splitlines():
    line = raw.strip()
    if "NOPASSWD:" not in line:
        continue
    m = re.match(r"^\(([^)]+)\)\s*(.*)$", line)
    if m:
        runas, rest = m.group(1), m.group(2)
        if not re.search(r"\b(root|ALL)\b", runas):
            continue
    else:
        rest = line
    parts = re.split(r"\b(NOPASSWD|PASSWD):", rest)
    nopass = False
    for part in parts:
        if part == "NOPASSWD":
            nopass = True
            continue
        if part == "PASSWD":
            nopass = False
            continue
        if not nopass:
            continue
        for entry in part.split(","):
            cmd = re.sub(r"^(?:[A-Z_]+:\s*)+", "", entry.strip())
            if not cmd:
                continue
            if cmd == "ALL":
                sys.exit(0)
            toks = cmd.split()
            base = toks[0].rsplit("/", 1)[-1]
            if base == "systemctl":
                if len(toks) == 1 or toks[1:] == ["restart", svc]:
                    sys.exit(0)
sys.exit(1)
PY
      then
        return 0
      fi
    fi
  fi
  return 1
}

# service_state: prints "none" or "<enabled>:<active>"
service_state() {
  have systemctl || { echo "none"; return 0; }
  systemctl cat "$VM_NAME.service" >/dev/null 2>&1 || { echo "none"; return 0; }
  local en act
  en="$(systemctl is-enabled "$VM_NAME.service" 2>/dev/null || true)"
  act="$(systemctl is-active "$VM_NAME.service" 2>/dev/null || true)"
  echo "${en:-unknown}:${act:-unknown}"
}

HOST_PORT_FAULT=""
check_host_port_running() {
  local addr="$1" port="$2" vpid="$3" lines
  HOST_PORT_FAULT=""
  if ! bind_addr_assigned "$BIND_ADDR"; then
    HOST_PORT_FAULT="BIND_ADDR $BIND_ADDR is not assigned on any host interface"
    return 1
  fi
  have ss || return 0
  lines="$(ss -Hltnp "sport = :$port" 2>/dev/null | awk -v addr="$addr" -v port="$port" '
    {
      la = $4
      if (la == addr ":" port || la == "[" addr "]:" port || la == "0.0.0.0:" port || la == "*:" port || la == "[::]:" port) {
        print $0
      }
    }
  ')"
  if [[ -z "$lines" ]]; then
    HOST_PORT_FAULT="nothing is listening on $addr:$port while VM pid $vpid is running"
    return 1
  fi
  if grep -q 'pid=' <<<"$lines" && ! grep -qE "pid=${vpid}([^0-9]|$)" <<<"$lines"; then
    HOST_PORT_FAULT="port $addr:$port is owned by another process, not VM pid $vpid"
    return 1
  fi
  return 0
}

check_host_port_stopped() {
  HOST_PORT_FAULT=""
  if ! bind_addr_assigned "$BIND_ADDR"; then
    HOST_PORT_FAULT="BIND_ADDR $BIND_ADDR is not assigned on any host interface"
    return 1
  fi
  if have ss && ! port_free "$BIND_ADDR" "$BB_PORT"; then
    HOST_PORT_FAULT="port $BIND_ADDR:$BB_PORT is already in use by another process"
    return 1
  fi
  if [[ "$VNC_MODE" == always ]] && have ss && ! port_free "$BIND_ADDR" "$VNC_PORT"; then
    HOST_PORT_FAULT="port $BIND_ADDR:$VNC_PORT is already in use by another process"
    return 1
  fi
  if have ss && ! port_free 127.0.0.1 "$SSH_PORT"; then
    HOST_PORT_FAULT="port 127.0.0.1:$SSH_PORT is already in use by another process"
    return 1
  fi
  return 0
}

BB_HTTP_CODE=""
BB_HTTP_BODY=""
bb_http_get() {
  local endpoint="$1" raw rc=0
  BB_HTTP_CODE="000"
  BB_HTTP_BODY=""
  raw="$(curl -sS -m "$RECOVER_HTTP_TIMEOUT" -G -w $'\n%{http_code}' \
    "$(local_url)/api/v1/$endpoint" \
    --data-urlencode "password@$SECRETS/bluebubbles-password" 2>/dev/null)" || rc=$?
  (( rc == 0 )) || return "$rc"
  BB_HTTP_CODE="${raw##*$'\n'}"
  if [[ "$raw" == *$'\n'* ]]; then
    BB_HTTP_BODY="${raw%$'\n'*}"
  fi
  return 0
}

bb_info_state() {
  python3 -c '
import json, sys
payload = json.load(sys.stdin)
data = payload.get("data") if isinstance(payload, dict) else None
if not isinstance(data, dict):
    sys.exit(1)
print("signed-in" if data.get("detected_imessage") else "logged-out")
' <<<"$1"
}

GUEST_DISK_FAULT=""
GUEST_DISK_FREE_MB=""

guest_disk_probe_cmd() {
  local min_kb=$(( RECOVER_GUEST_MIN_FREE_MB * 1024 ))
  # shellcheck disable=SC2016
  printf 'df_full=$({ df -Pk /System/Volumes/Data 2>/dev/null || df -Pk "$HOME" 2>/dev/null || df -Pk / 2>/dev/null; } | awk -v min=%s '\''NR==2 && $4 ~ /^[0-9]+$/ && ($4 + 0) < min { print int($4 / 1024) }'\''); if [ -n "$df_full" ]; then echo "PROBE_DISK_FULL:$df_full"; exit 0; fi' "$min_kb"
}

guest_disk_error_msg() {
  local mb="$1"
  printf "guest disk (/System/Volumes/Data) full or critically low (%s MB free, need at least %s MB); free space inside macOS via './vm.sh ssh' (clean caches/logs/attachments) and run './vm.sh compact', or './vm.sh reset'; not restarting" \
    "$mb" "$RECOVER_GUEST_MIN_FREE_MB"
}

# check_guest_disk: checks free space on the guest macOS Data volume over SSH.
# Sets GUEST_DISK_FAULT and GUEST_DISK_FREE_MB and returns 1 when below threshold; returns 0 otherwise.
check_guest_disk() {
  GUEST_DISK_FAULT=""
  GUEST_DISK_FREE_MB=""
  (( RECOVER_GUEST_MIN_FREE_MB > 0 )) || return 0
  [[ -r "$SECRETS/guest_ssh_ed25519" ]] || return 0
  local out rc=0 cmd
  cmd="$(guest_disk_probe_cmd)"
  if have timeout; then
    out="$(timeout "$RECOVER_SSH_TIMEOUT" "${GSSH[@]}" "$cmd" 2>/dev/null 9>&-)" || rc=$?
  else
    out="$("${GSSH[@]}" "$cmd" 2>/dev/null 9>&-)" || rc=$?
  fi
  (( rc == 0 )) || return 0
  case "$out" in
    *PROBE_DISK_FULL:*)
      local mb="${out#*PROBE_DISK_FULL:}"
      mb="${mb%%[^0-9]*}"
      GUEST_DISK_FREE_MB="${mb:-0}"
      GUEST_DISK_FAULT="guest disk (/System/Volumes/Data) full or critically low (${GUEST_DISK_FREE_MB} MB free, need at least ${RECOVER_GUEST_MIN_FREE_MB} MB)"
      return 1
      ;;
  esac
  return 0
}

# guest_probe_bb: checks guest SSH reachability, guest free disk space, and guest-local BB status.
# Prints one of: guest-disk-full:<mb> | guest-bb-up | guest-bb-down | guest-auth-err | ssh-auth-err | guest-hung
guest_probe_bb() {
  if [[ ! -r "$SECRETS/guest_ssh_ed25519" ]]; then
    echo "ssh-auth-err"
    return 0
  fi
  local out err_file rc=0 cmd=""
  err_file="$(mktemp)"
  if (( RECOVER_GUEST_MIN_FREE_MB > 0 )); then
    cmd="$(guest_disk_probe_cmd); "
  fi
  # shellcheck disable=SC2016
  cmd+='PW="$HOME/Library/Application Support/imessage-box-bb.pw"; [ -r "$PW" ] || { echo PROBE_NOPW; exit 0; }; raw=$(curl -sS -m 5 -G -w "\n%{http_code}" http://127.0.0.1:1234/api/v1/ping --data-urlencode "password@$PW" 2>/dev/null) || { echo PROBE_DOWN; exit 0; }; code=${raw##*$'\''\n'\''}; body=${raw%$'\''\n'\''*}; case "$code" in 200) printf "%s" "$body" | grep -q pong || { echo PROBE_DOWN; exit 0; } ;; 401|403) echo PROBE_AUTH; exit 0 ;; *) echo PROBE_DOWN; exit 0 ;; esac; raw=$(curl -sS -m 5 -G -w "\n%{http_code}" http://127.0.0.1:1234/api/v1/server/info --data-urlencode "password@$PW" 2>/dev/null) || { echo PROBE_DOWN; exit 0; }; code=${raw##*$'\''\n'\''}; body=${raw%$'\''\n'\''*}; case "$code" in 200) printf "%s" "$body" | grep -q '\''"data"[[:space:]]*:[[:space:]]*{'\'' && echo PROBE_UP || echo PROBE_DOWN ;; 401|403) echo PROBE_AUTH ;; *) echo PROBE_DOWN ;; esac'
  if have timeout; then
    out="$(timeout "$RECOVER_SSH_TIMEOUT" "${GSSH[@]}" "$cmd" 2>"$err_file" 9>&-)" || rc=$?
  else
    out="$("${GSSH[@]}" "$cmd" 2>"$err_file" 9>&-)" || rc=$?
  fi
  local err=""
  [[ -r "$err_file" ]] && err="$(cat "$err_file")"
  rm -f "$err_file"
  if (( rc != 0 )); then
    if grep -qiE 'permission denied|host key verification failed|remote host identification has changed|authentication failed|unprotected private key|load key' <<<"$err"; then
      echo "ssh-auth-err"
    else
      echo "guest-hung"
    fi
    return 0
  fi
  case "$out" in
    *PROBE_DISK_FULL:*)
      local mb="${out#*PROBE_DISK_FULL:}"
      mb="${mb%%[^0-9]*}"
      echo "guest-disk-full:${mb:-0}"
      ;;
    *PROBE_UP*) echo "guest-bb-up" ;;
    *PROBE_AUTH*|*PROBE_NOPW*) echo "guest-auth-err" ;;
    *) echo "guest-bb-down" ;;
  esac
}

LAST_ACTION_ERROR=""

recover_bb_ssh() {
  if [[ "$DRY_RUN" == 1 ]]; then
    log "[dry-run] would restart BlueBubbles inside guest over SSH"
    return 0
  fi
  local rc=0
  local script
  script=$(cat <<'EOF'
osascript -e 'quit app "BlueBubbles"' >/dev/null 2>&1 || true
sleep 2
pkill -f BlueBubbles.app 2>/dev/null || true
sleep 2
rm -f /tmp/imessage-box-bb-miss
/usr/bin/open -g -a /Applications/BlueBubbles.app
EOF
)
  if have timeout; then
    timeout "$((RECOVER_SSH_TIMEOUT + 15))" "${GSSH[@]}" bash -s <<<"$script" 9>&- || rc=$?
  else
    "${GSSH[@]}" bash -s <<<"$script" 9>&- || rc=$?
  fi
  if (( rc != 0 )); then
    LAST_ACTION_ERROR="failed to restart BlueBubbles inside guest via SSH (exit $rc)"
    warn "$LAST_ACTION_ERROR"
  fi
  return "$rc"
}

restart_vm_systemd() {
  if [[ "$DRY_RUN" == 1 ]]; then
    log "[dry-run] would restart $VM_NAME.service via systemd"
    return 0
  fi
  local err_file err="" rc=0
  if [[ $EUID -eq 0 ]]; then
    err_file="$(mktemp)"
    systemctl restart "$VM_NAME.service" >/dev/null 2>"$err_file" 9>&- || rc=$?
    [[ -r "$err_file" ]] && err="$(tr '\n' ' ' < "$err_file" | sed 's/[[:space:]]*$//')"
    rm -f "$err_file"
    if (( rc == 0 )); then
      return 0
    fi
    LAST_ACTION_ERROR="systemctl restart $VM_NAME.service failed: ${err:-exit $rc}"
    warn "$LAST_ACTION_ERROR"
    return 1
  fi
  err_file="$(mktemp)"
  systemctl --no-ask-password restart "$VM_NAME.service" >/dev/null 2>"$err_file" 9>&- || rc=$?
  [[ -r "$err_file" ]] && err="$(tr '\n' ' ' < "$err_file" | sed 's/[[:space:]]*$//')"
  rm -f "$err_file"
  if (( rc == 0 )); then
    return 0
  fi
  if grep -qiE 'access denied|interactive authentication|authentication|not permitted|permission denied|polkit' <<<"$err"; then
    if have sudo; then
      local s_err_file s_err="" s_rc=0
      s_err_file="$(mktemp)"
      sudo -n systemctl restart "$VM_NAME.service" >/dev/null 2>"$s_err_file" 9>&- || s_rc=$?
      [[ -r "$s_err_file" ]] && s_err="$(tr '\n' ' ' < "$s_err_file" | sed 's/[[:space:]]*$//')"
      rm -f "$s_err_file"
      if (( s_rc == 0 )); then
        return 0
      fi
      if [[ -n "$s_err" ]] && ! grep -qiE 'password is required|not allowed to execute|not in the sudoers|authentication' <<<"$s_err"; then
        LAST_ACTION_ERROR="systemctl restart $VM_NAME.service failed: $s_err"
        warn "$LAST_ACTION_ERROR"
        return 1
      fi
    fi
    LAST_ACTION_ERROR="cannot restart $VM_NAME.service non-interactively (configure polkit or scoped sudoers; see './recover.sh privilege')"
    warn "$LAST_ACTION_ERROR"
    return 1
  fi
  LAST_ACTION_ERROR="systemctl restart $VM_NAME.service failed: ${err:-exit $rc}"
  warn "$LAST_ACTION_ERROR"
  return 1
}

restart_vm_manual() {
  if [[ "$DRY_RUN" == 1 ]]; then
    log "[dry-run] would restart manual VM via $RECOVER_VM_SH stop && start"
    return 0
  fi
  local rc=0
  if "$RECOVER_VM_SH" stop 9>&-; then
    "$RECOVER_VM_SH" start 9>&- || rc=$?
  else
    rc=$?
  fi
  if (( rc != 0 )); then
    LAST_ACTION_ERROR="failed to restart manual VM via $RECOVER_VM_SH (exit $rc)"
    warn "$LAST_ACTION_ERROR"
  fi
  return "$rc"
}

vm_restart_mode() {
  local svc_active="$1"
  if [[ "$svc_active" == active || "$svc_active" == failed ]]; then
    echo systemd
  else
    echo manual
  fi
}

# run_vm_restart SVC_ACTIVE
run_vm_restart() {
  local svc_active="$1"
  if [[ "$(vm_restart_mode "$svc_active")" == systemd ]]; then
    restart_vm_systemd
  else
    restart_vm_manual
  fi
}

clear_outage() {
  local now="$1" mode="${2:-}"
  [[ "$DRY_RUN" == 1 ]] && return 0
  state_ctl clear "$now" "$mode" >/dev/null || true
}

record_error() {
  local now="$1" msg="$2"
  [[ "$DRY_RUN" == 1 ]] && return 0
  state_ctl record-error "$now" "$msg" >/dev/null || true
}

# Charge the attempt before acting: failures and interrupted restarts count too.
# Only reset escalation/failure streak after a VM restart actually succeeds.
attempt_recovery() {
  local action="$1" why="$2" at="$3" mode="${4:-}"
  shift 4
  if [[ "$DRY_RUN" != 1 ]]; then
    local st_rc=0
    state_ctl record-action "$at" "$action" "$why" "$mode" >/dev/null || st_rc=$?
    if (( st_rc == 28 )); then return 3; elif (( st_rc != 0 )); then return 1; fi
  fi
  LAST_ACTION_ERROR=""
  if ! "$@"; then
    local err_msg="${LAST_ACTION_ERROR:-$action failed ($why)}"
    record_error "$at" "$err_msg"
    audit_log "action-failed action=$action reason=$why error=$err_msg"
    return 1
  fi
  if [[ "$DRY_RUN" != 1 ]]; then
    state_ctl action-ok "$at" "$action" >/dev/null || true
  fi
  audit_log "action=$action reason=$why"
}

handle_outage() {
  local now="$1" reason="$2" svc_active="$3" vm_is_up="$4"
  local op="fail"
  [[ "$DRY_RUN" == 1 ]] && op="peek-fail"
  local state_out fails outage_s bb_att budget_used cool_left _la _lat _lr _mp _leat _le st_rc=0
  state_out="$(state_ctl "$op" "$now" "$reason")" || st_rc=$?
  if (( st_rc == 28 )); then
    return 3
  elif (( st_rc != 0 )); then
    return 1
  fi
  IFS=$'\t' read -r fails outage_s bb_att budget_used cool_left _la _lat _lr _mp _leat _le <<<"$state_out"

  if (( fails < RECOVER_FAIL_THRESHOLD || outage_s < RECOVER_MIN_OUTAGE_S )); then
    log "outage ($reason): $fails/$RECOVER_FAIL_THRESHOLD checks, ${outage_s}s/${RECOVER_MIN_OUTAGE_S}s min outage; waiting (guest keepalive grace)"
    return 0
  fi
  if (( cool_left > 0 )); then
    log "outage ($reason): sustained ($fails checks, ${outage_s}s), cooldown active (${cool_left}s left); waiting"
    return 0
  fi
  if (( budget_used >= RECOVER_BUDGET_MAX )); then
    local msg="outage ($reason): restart budget exhausted ($budget_used/$RECOVER_BUDGET_MAX in ${RECOVER_BUDGET_WINDOW_S}s); manual intervention required (run './recover.sh reset' after fixing)"
    warn "$msg"
    audit_log "budget-exhausted reason=$reason used=$budget_used/$RECOVER_BUDGET_MAX"
    record_error "$now" "$msg"
    return 3
  fi

  local rmode target_label
  rmode="$(vm_restart_mode "$svc_active")"
  target_label="$VM_NAME"
  [[ "$rmode" == systemd ]] && target_label="$VM_NAME.service"

  if (( ! vm_is_up )); then
    # Stopped/dead VM under systemd, crashed manual VM, or incomplete manual restart; verify host bind/ports first.
    if ! check_host_port_stopped; then
      local msg="host port fault ($HOST_PORT_FAULT); not restarting $target_label"
      warn "$msg"
      audit_log "host-port-fault detail=$HOST_PORT_FAULT"
      if [[ "$reason" == manual-restart-incomplete ]]; then
        clear_outage "$now" keep-manual
      else
        clear_outage "$now"
      fi
      record_error "$now" "$msg"
      return 3
    fi
    log "sustained outage ($reason, $fails checks, ${outage_s}s); restarting $target_label"
    attempt_recovery vm-restart "$reason" "$now" "$rmode" run_vm_restart "$svc_active" || return $?
    [[ "$DRY_RUN" == 1 ]] || ok "restarted $target_label"
    return 0
  fi

  # VM is running and host port is owned by the VM, but BB API is down.
  # Probe inside the guest over SSH before taking any restart action.
  local gprobe
  gprobe="$(guest_probe_bb)"
  case "$gprobe" in
    guest-disk-full:*)
      local gmb="${gprobe#guest-disk-full:}"
      local msg
      msg="$(guest_disk_error_msg "$gmb")"
      warn "$msg"
      audit_log "guest-disk-full free_mb=$gmb"
      clear_outage "$now"
      record_error "$now" "$msg"
      return 3
      ;;
    guest-bb-up)
      if [[ "$reason" == bb-info-down ]]; then
        log "BlueBubbles server/info recovered on guest probe while host ping succeeded; skipping restart"
        return 0
      fi
      local msg
      msg="BlueBubbles is healthy inside guest (127.0.0.1:1234) but unreachable on $(local_addr):$BB_PORT (host port/firewall fault); not restarting"
      warn "$msg"
      audit_log "host-port-fault detail=guest-bb-up-host-unreachable"
      clear_outage "$now"
      record_error "$now" "$msg"
      return 3
      ;;
    guest-auth-err)
      local msg="BlueBubbles rejected guest credentials (401/403 or missing password file); not restarting"
      warn "$msg"
      audit_log "bad-credentials detail=guest-auth-err"
      clear_outage "$now"
      record_error "$now" "$msg"
      return 3
      ;;
    ssh-auth-err)
      local msg="guest SSH authentication/key error; refusing to escalate to VM restart"
      warn "$msg"
      audit_log "bad-credentials detail=ssh-auth-err"
      clear_outage "$now"
      record_error "$now" "$msg"
      return 3
      ;;
    guest-bb-down)
      if (( bb_att < RECOVER_BB_MAX_ATTEMPTS )); then
        log "sustained BlueBubbles outage ($fails checks, ${outage_s}s); recovering BlueBubbles via guest SSH (attempt $((bb_att + 1))/$RECOVER_BB_MAX_ATTEMPTS)"
        attempt_recovery bb-restart "$reason" "$now" "" recover_bb_ssh || return $?
        [[ "$DRY_RUN" == 1 ]] || ok "restarted BlueBubbles inside guest via SSH"
        return 0
      fi
      log "BlueBubbles still down after $bb_att SSH recovery attempt(s); escalating to VM restart"
      attempt_recovery vm-restart bb-escalate "$now" "$rmode" run_vm_restart "$svc_active" || return $?
      return 0
      ;;
    guest-hung)
      log "sustained outage ($fails checks, ${outage_s}s) and guest SSH unreachable; escalating to VM restart"
      attempt_recovery vm-restart guest-hung "$now" "$rmode" run_vm_restart "$svc_active" || return $?
      return 0
      ;;
  esac
}

cmd_check() {
  while (( $# )); do
    case "$1" in
      --dry-run) DRY_RUN=1 ;;
      -h|--help) usage; exit 0 ;;
      *) die_usage "unknown option for check: $1" ;;
    esac
    shift
  done
  validate_config

  if [[ ! -d "$STATE_DIR" ]]; then
    log "box not installed ($STATE_DIR missing); nothing to check"
    return 0
  fi
  if [[ ! -f "$STATE_DIR/install.lock" ]] && ! check_host_disk; then
    warn "$HOST_DISK_FAULT; free host disk space under STATE_DIR ($STATE_DIR), clear logs/backups, or run ./vm.sh compact; not restarting"
    return 3
  fi
  if ! acquire_lock; then
    log "installer or maintenance lock busy ($STATE_DIR/install.lock); skipping"
    return 0
  fi
  trap release_lock RETURN

  if [[ ! -f "$VMD/disk.qcow2" ]]; then
    log "box not installed yet ($VMD/disk.qcow2 missing); skipping"
    return 0
  fi
  local boot_mode
  boot_mode="$(cat "$VMD/boot-mode" 2>/dev/null || echo run)"
  if [[ "$boot_mode" != run ]]; then
    log "box is in $boot_mode mode (not run); skipping"
    return 0
  fi
  if ! check_host_disk; then
    warn "$HOST_DISK_FAULT; free host disk space under STATE_DIR ($STATE_DIR), clear logs/backups, or run ./vm.sh compact; not restarting"
    return 3
  fi
  if [[ ! -r "$SECRETS/bluebubbles-password" || ! -s "$SECRETS/bluebubbles-password" ]]; then
    warn "missing, empty or unreadable $SECRETS/bluebubbles-password (bad credentials); not restarting"
    return 3
  fi

  local now svc svc_en="" svc_act="" vpid=""
  now="$(now_epoch)"
  svc="$(service_state)"
  if [[ "$svc" != none ]]; then
    svc_en="${svc%%:*}"
    svc_act="${svc#*:}"
    if [[ "$svc_act" == activating || "$svc_act" == deactivating || "$svc_act" == reloading ]]; then
      log "$VM_NAME.service is $svc_act; skipping"
      return 0
    fi
  fi

  if ! vpid="$(vm_pid)"; then
    if [[ "$svc" == none ]]; then
      local st_out _f _o _ba _bu _cl _la _lat _lr manual_pending="0" _leat _le st_rc=0
      st_out="$(state_ctl read "$now")" || st_rc=$?
      if (( st_rc == 28 )); then
        return 3
      elif (( st_rc != 0 )); then
        return 1
      fi
      IFS=$'\t' read -r _f _o _ba _bu _cl _la _lat _lr manual_pending _leat _le <<<"$st_out"
      if [[ "$manual_pending" == 1 ]]; then
        local rc=0
        handle_outage "$now" "manual-restart-incomplete" "" 0 || rc=$?
        return "$rc"
      fi
      if [[ -f "$VMD/manual-stopped" ]]; then
        log "VM $VM_NAME is stopped (manual mode); not starting intentionally stopped VM"
        clear_outage "$now"
        return 0
      fi
      if [[ -f "$VMD/manual-running" || -f "$PIDFILE" ]]; then
        local rc=0
        handle_outage "$now" "vm-dead" "" 0 || rc=$?
        return "$rc"
      fi
      log "VM $VM_NAME is stopped (manual mode); not starting intentionally stopped VM"
      clear_outage "$now"
      return 0
    fi
    if [[ "$svc_act" == active ]]; then
      local rc=0
      handle_outage "$now" "vm-dead" "$svc_act" 0 || rc=$?
      return "$rc"
    fi
    if [[ ( "$svc_en" == enabled || "$svc_en" == enabled-runtime ) && "$svc_act" == failed ]]; then
      local rc=0
      handle_outage "$now" "service-failed" "$svc_act" 0 || rc=$?
      return "$rc"
    fi
    log "VM $VM_NAME is stopped ($VM_NAME.service $svc_en, $svc_act); not starting intentionally stopped VM"
    clear_outage "$now"
    return 0
  fi

  if [[ "$svc" == none && "$DRY_RUN" != 1 && ! -f "$VMD/manual-stopped" && ! -f "$VMD/manual-running" ]]; then
    date -Is > "$VMD/manual-running" 2>/dev/null || true
  fi

  local addr bb_reason="bb-down"
  addr="$(local_addr)"
  if bb_http_get ping; then
    if [[ "$BB_HTTP_CODE" == 401 || "$BB_HTTP_CODE" == 403 ]]; then
      local msg="BlueBubbles rejected credentials (HTTP $BB_HTTP_CODE); not restarting"
      warn "$msg"
      audit_log "bad-credentials detail=http-$BB_HTTP_CODE"
      clear_outage "$now"
      record_error "$now" "$msg"
      return 3
    fi
    if [[ "$BB_HTTP_CODE" == 200 && "$BB_HTTP_BODY" == *pong* ]]; then
      bb_reason="bb-info-down"
      if bb_http_get server/info; then
        if [[ "$BB_HTTP_CODE" == 401 || "$BB_HTTP_CODE" == 403 ]]; then
          local msg="BlueBubbles server/info rejected credentials (HTTP $BB_HTTP_CODE); not restarting"
          warn "$msg"
          audit_log "bad-credentials detail=server-info-http-$BB_HTTP_CODE"
          clear_outage "$now"
          record_error "$now" "$msg"
          return 3
        fi
        local info_st=""
        if [[ "$BB_HTTP_CODE" == 200 ]] && info_st="$(bb_info_state "$BB_HTTP_BODY" 2>/dev/null)"; then
          local faults=()
          if [[ "$info_st" == logged-out ]]; then
            local signout_msg="iMessage not signed in (BlueBubbles up); run './signin.sh' to sign in; not restarting"
            warn "$signout_msg"
            audit_log "imessage-signed-out"
            faults+=("$signout_msg")
          fi
          if ! check_guest_disk; then
            local disk_msg
            disk_msg="$(guest_disk_error_msg "$GUEST_DISK_FREE_MB")"
            warn "$disk_msg"
            audit_log "guest-disk-full free_mb=$GUEST_DISK_FREE_MB"
            faults+=("$disk_msg")
          fi
          if (( ${#faults[@]} > 0 )); then
            local combined_msg="${faults[0]}"
            if (( ${#faults[@]} > 1 )); then
              combined_msg="${faults[0]} | ${faults[1]}"
            fi
            clear_outage "$now"
            record_error "$now" "$combined_msg"
            return 3
          fi
          clear_outage "$now" healthy
          ok "healthy ($VM_NAME pid $vpid, BlueBubbles up)"
          return 0
        fi
      fi
    fi
  fi

  # BlueBubbles probe did not succeed. Rule out host bind/port faults before counting outage.
  if ! check_host_port_running "$addr" "$BB_PORT" "$vpid"; then
    local msg="host port fault ($HOST_PORT_FAULT); not restarting"
    warn "$msg"
    audit_log "host-port-fault detail=$HOST_PORT_FAULT"
    clear_outage "$now"
    record_error "$now" "$msg"
    return 3
  fi

  local rc=0
  handle_outage "$now" "$bb_reason" "$svc_act" 1 || rc=$?
  return "$rc"
}

cmd_watch() {
  local interval="$RECOVER_WATCH_INTERVAL" max_runs=0 runs=0 stop=0
  while (( $# )); do
    case "$1" in
      --interval)
        (( $# >= 2 )) || die_usage "--interval requires seconds"
        interval="$2"; shift ;;
      --interval=*) interval="${1#--interval=}" ;;
      --max-runs)
        (( $# >= 2 )) || die_usage "--max-runs requires a count"
        max_runs="$2"; shift ;;
      --max-runs=*) max_runs="${1#--max-runs=}" ;;
      --dry-run) DRY_RUN=1 ;;
      -h|--help) usage; exit 0 ;;
      *) die_usage "unknown option for watch: $1" ;;
    esac
    shift
  done
  validate_config
  is_pos_int "$interval" || die_usage "--interval must be a positive integer (got: $interval)"
  is_nonneg_int "$max_runs" || die_usage "--max-runs must be a non-negative integer (got: $max_runs)"
  local sleep_pid=""
  trap 'stop=1; [[ -n "${sleep_pid:-}" ]] && kill "$sleep_pid" 2>/dev/null || true' INT TERM
  log "watching $VM_NAME every ${interval}s (dry-run=$DRY_RUN)"
  while (( ! stop )); do
    cmd_check || true
    runs=$((runs + 1))
    if (( max_runs > 0 && runs >= max_runs )); then break; fi
    (( stop )) && break
    sleep "$interval" &
    sleep_pid=$!
    wait "$sleep_pid" 2>/dev/null || true
    sleep_pid=""
  done
  trap - INT TERM
  log "watch stopped after $runs check(s)"
}

user_unit_dir() { echo "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"; }

guard_unit() {
  if [[ -L "$1" ]] || { [[ -e "$1" ]] && ! grep -Fxq '# Generated by imessage-box recover.sh' "$1"; }; then
    die "not an imessage-box recovery unit: $1"
  fi
}

render_user_service() {
  local abs_conf abs_state abs_recover
  abs_conf="$(abs_path "$BOX_CONF")"
  abs_state="$(abs_path "$STATE_DIR")"
  abs_recover="$(abs_path "$BOX_DIR/recover.sh")"
  cat <<EOF
# Generated by imessage-box recover.sh
[Unit]
Description=imessage-box host recovery check ($VM_NAME)

[Service]
Type=oneshot
Environment=$(systemd_quote_env "BOX_CONF=$abs_conf")
Environment=$(systemd_quote_env "STATE_DIR=$abs_state")
Environment=$(systemd_quote_env "VM_NAME=$VM_NAME")
ExecStart=$(systemd_quote_exec "$abs_recover") check
EOF
}

render_user_timer() {
  local interval="$1"
  cat <<EOF
# Generated by imessage-box recover.sh
[Unit]
Description=imessage-box host recovery timer ($VM_NAME)

[Timer]
OnBootSec=180s
OnUnitActiveSec=${interval}s
AccuracySec=15s
Unit=${VM_NAME}-recover.service

[Install]
WantedBy=timers.target
EOF
}

cmd_enable() {
  local interval="$RECOVER_WATCH_INTERVAL"
  while (( $# )); do
    case "$1" in
      --interval)
        (( $# >= 2 )) || die_usage "--interval requires seconds"
        interval="$2"; shift ;;
      --interval=*) interval="${1#--interval=}" ;;
      --dry-run) DRY_RUN=1 ;;
      -h|--help) usage; exit 0 ;;
      *) die_usage "unknown option for enable: $1" ;;
    esac
    shift
  done
  refuse_root "./recover.sh enable"
  validate_config
  is_pos_int "$interval" || die_usage "--interval must be a positive integer (got: $interval)"

  local udir svc_file tmr_file svc_body tmr_body
  udir="$(user_unit_dir)"
  svc_file="$udir/${VM_NAME}-recover.service"
  tmr_file="$udir/${VM_NAME}-recover.timer"
  svc_body="$(render_user_service)"
  tmr_body="$(render_user_timer "$interval")"

  if [[ "$DRY_RUN" == 1 ]]; then
    printf '[dry-run] would write %s:\n%s\n\n[dry-run] would write %s:\n%s\n\n[dry-run] would run: systemctl --user daemon-reload && systemctl --user enable --now %s-recover.timer\n' \
      "$svc_file" "$svc_body" "$tmr_file" "$tmr_body" "$VM_NAME"
    if [[ "$(service_state)" != none ]] && ! can_restart_vm_systemd; then
      warn "user timer lacks non-interactive permission to restart $VM_NAME.service; unattended VM restarts will fail until polkit or scoped sudoers is configured (run './recover.sh privilege')"
    fi
    return 0
  fi
  have systemctl || die "systemctl is required for user systemd timer (use './recover.sh watch' or cron instead)"
  mkdir -p "$udir"
  guard_unit "$svc_file"
  guard_unit "$tmr_file"
  printf '%s\n' "$svc_body" > "$svc_file"
  printf '%s\n' "$tmr_body" > "$tmr_file"
  chmod 644 "$svc_file" "$tmr_file"
  systemctl --user daemon-reload
  systemctl --user enable --now "${VM_NAME}-recover.timer"
  ok "enabled user timer ${VM_NAME}-recover.timer (every ${interval}s)"
  log "for headless boot without user login, enable linger: sudo loginctl enable-linger $(id -un)"
  if [[ "$(service_state)" != none ]] && ! can_restart_vm_systemd; then
    warn "user timer lacks non-interactive permission to restart $VM_NAME.service; unattended VM restarts will fail until polkit or scoped sudoers is configured (run './recover.sh privilege')"
  fi
}

cmd_disable() {
  while (( $# )); do
    case "$1" in
      --dry-run) DRY_RUN=1 ;;
      -h|--help) usage; exit 0 ;;
      *) die_usage "unknown option for disable: $1" ;;
    esac
    shift
  done
  refuse_root "./recover.sh disable"
  local udir svc_file tmr_file
  udir="$(user_unit_dir)"
  svc_file="$udir/${VM_NAME}-recover.service"
  tmr_file="$udir/${VM_NAME}-recover.timer"
  if [[ "$DRY_RUN" == 1 ]]; then
    printf '[dry-run] would disable %s-recover.timer and remove %s and %s\n' "$VM_NAME" "$tmr_file" "$svc_file"
    return 0
  fi
  guard_unit "$svc_file"
  guard_unit "$tmr_file"
  if have systemctl && [[ -f "$tmr_file" || -f "$svc_file" ]]; then
    if [[ -f "$tmr_file" ]] && ! systemctl --user disable --now "${VM_NAME}-recover.timer"; then
      warn "systemctl --user disable failed (no active user systemd session?); removing unit files directly"
    fi
    systemctl --user stop "${VM_NAME}-recover.service" >/dev/null 2>&1 || true
  fi
  local wants_link="$udir/timers.target.wants/${VM_NAME}-recover.timer"
  [[ -L "$wants_link" ]] && rm -f "$wants_link"
  rm -f "$tmr_file" "$svc_file"
  if have systemctl; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
  ok "disabled user timer ${VM_NAME}-recover.timer"
}

cmd_status() {
  case "${1:-}" in
    "") ;;
    -h|--help) usage; exit 0 ;;
    *) die_usage "unknown option for status: $1" ;;
  esac
  validate_config
  local now state_out fails outage_s bb_att budget_used cool_left la lat lr mp leat le
  now="$(now_epoch)"
  state_out="$(state_ctl read "$now")"
  IFS=$'\t' read -r fails outage_s bb_att budget_used cool_left la lat lr mp leat le <<<"$state_out"
  printf 'box          %s (state: %s)\n' "$VM_NAME" "$RECOVER_STATE"
  printf 'failures     %s/%s consecutive (outage %ss/%ss, reason: %s)\n' \
    "$fails" "$RECOVER_FAIL_THRESHOLD" "$outage_s" "$RECOVER_MIN_OUTAGE_S" "$lr"
  printf 'escalation   bb SSH attempts %s/%s before VM restart\n' "$bb_att" "$RECOVER_BB_MAX_ATTEMPTS"
  if [[ "$mp" == 1 ]]; then
    printf 'recovery     manual VM restart incomplete (will retry start after cooldown; ./recover.sh reset to cancel)\n'
  fi
  printf 'cooldown     %ss remaining (last action: %s at %s)\n' "$cool_left" "$la" "$lat"
  if [[ "$le" != "-" ]]; then
    printf 'last error   %s (at %s)\n' "$le" "$leat"
  fi
  printf 'budget       %s/%s actions in last %ss\n' "$budget_used" "$RECOVER_BUDGET_MAX" "$RECOVER_BUDGET_WINDOW_S"
  if [[ -d "$STATE_DIR" ]] && ! check_host_disk; then
    printf 'host disk    WARN: %s\n' "$HOST_DISK_FAULT"
  fi
  if [[ -d "$STATE_DIR" && "$(cat "$VMD/boot-mode" 2>/dev/null || echo run)" == run ]] && vm_running; then
    if ! check_guest_disk; then
      printf 'guest disk   WARN: %s\n' "$GUEST_DISK_FAULT"
    fi
    if [[ -r "$SECRETS/bluebubbles-password" && -s "$SECRETS/bluebubbles-password" ]] \
      && bb_http_get server/info \
      && [[ "$BB_HTTP_CODE" == 200 ]] \
      && [[ "$(bb_info_state "$BB_HTTP_BODY" 2>/dev/null || true)" == logged-out ]]; then
      printf 'iMessage     WARN: iMessage not signed in (run ./signin.sh)\n'
    fi
  fi
  if have systemctl && systemctl --user cat "${VM_NAME}-recover.timer" >/dev/null 2>&1; then
    printf 'user timer   %s-recover.timer %s, %s\n' "$VM_NAME" \
      "$(systemctl --user is-enabled "${VM_NAME}-recover.timer" 2>/dev/null || echo unknown)" \
      "$(systemctl --user is-active "${VM_NAME}-recover.timer" 2>/dev/null || echo unknown)"
  else
    printf 'user timer   not installed (opt-in: ./recover.sh enable)\n'
  fi
}

cmd_reset() {
  case "${1:-}" in
    "") ;;
    -h|--help) usage; exit 0 ;;
    *) die_usage "unknown option for reset: $1" ;;
  esac
  validate_config
  if [[ ! -d "$STATE_DIR" ]]; then
    log "nothing to reset ($STATE_DIR missing)"
    return 0
  fi
  if ! acquire_lock; then
    die "installer or maintenance lock busy ($STATE_DIR/install.lock)"
  fi
  trap release_lock RETURN
  state_ctl reset "$(now_epoch)" >/dev/null
  ok "reset recovery state ($RECOVER_STATE)"
}

cmd_privilege() {
  case "${1:-}" in
    "") ;;
    -h|--help) usage; exit 0 ;;
    *) die_usage "unknown option for privilege: $1" ;;
  esac
  local user sc
  user="$(id -un)"
  sc="$(command -v systemctl 2>/dev/null || echo /usr/bin/systemctl)"
  cat <<EOF
Least-privilege setup for unattended systemd VM restarts of ${VM_NAME}.service
(Choose ONE option; never grant blanket NOPASSWD: ALL or wildcard systemctl rules.)

Option 1 (recommended) — Polkit rule (/etc/polkit-1/rules.d/50-${VM_NAME}-recover.rules):
  polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        action.lookup("unit") == "${VM_NAME}.service" &&
        action.lookup("verb") == "restart" &&
        subject.user == "${user}") {
      return polkit.Result.YES;
    }
  });

Option 2 — Scoped sudoers drop-in (/etc/sudoers.d/${VM_NAME}-recover, mode 0440):
  ${user} ALL=(root) NOPASSWD: ${sc} restart ${VM_NAME}.service
  Validate with: sudo visudo -cf /etc/sudoers.d/${VM_NAME}-recover

Manual VMs (installed with --no-service) need no extra privileges.
For headless user systemd timers, also run: sudo loginctl enable-linger ${user}
EOF
}

case "${1:-}" in
  check) shift; cmd_check "$@" ;;
  watch) shift; cmd_watch "$@" ;;
  enable) shift; cmd_enable "$@" ;;
  disable) shift; cmd_disable "$@" ;;
  status) shift; cmd_status "$@" ;;
  reset) shift; cmd_reset "$@" ;;
  privilege) shift; cmd_privilege "$@" ;;
  -h|--help) usage; exit 0 ;;
  "") usage; exit 2 ;;
  *) die_usage "unknown command: $1 (see --help)" ;;
esac
