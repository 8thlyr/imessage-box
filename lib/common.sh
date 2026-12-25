# shellcheck shell=bash disable=SC2034  # variables are used by the scripts that source this
# Shared config, logging and helpers for imessage-box scripts. Sourced, never run.

BOX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB="$BOX_DIR/lib"
STATE_DIR="${STATE_DIR:-$BOX_DIR/state}"

# Config: box.conf in the repo (or $BOX_CONF) overrides these defaults.
BOX_CONF="${BOX_CONF:-$BOX_DIR/box.conf}"
# shellcheck source=/dev/null
[[ -f "$BOX_CONF" ]] && . "$BOX_CONF"

VM_NAME="${VM_NAME:-imessage-box}"
STATE_DIR="${STATE_DIR:-$BOX_DIR/state}"
CACHE_DIR="${CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/imessage-box}"

MACOS="${MACOS:-ventura}"            # recovery shortname for fetch-macOS-v2.py; only ventura is tested
RAM_MB="${RAM_MB:-4096}"
CPUS="${CPUS:-2}"
# Check before deriving cgroup limits: malformed numbers otherwise abort Bash
# arithmetic before preflight can tell the user which setting is wrong.
for setting in CPUS RAM_MB; do
  if [[ ! "${!setting}" =~ ^(0|[1-9][0-9]{0,8})$ ]]; then
    printf 'Invalid %s in %s: expected a decimal integer\n' "$setting" "$BOX_CONF" >&2
    return 1
  fi
done
unset setting
# During install/recovery/firstboot, use more host CPUs (power of 2, capped at 8) and >= 4096 MB RAM
# when the host has headroom, then drop back to CPUS/RAM_MB for steady-state run mode.
_auto_install_cpus() {
  local n=2 p=1
  n="$(nproc 2>/dev/null || echo 2)"
  while (( p * 2 <= n && p * 2 <= 8 )); do p=$((p * 2)); done
  (( p < CPUS )) && p="$CPUS"
  echo "$p"
}
INSTALL_CPUS="${INSTALL_CPUS:-$(_auto_install_cpus)}"
INSTALL_RAM_MB="${INSTALL_RAM_MB:-}"
DISK_GB="${DISK_GB:-64}"
DISK_BUS="${DISK_BUS:-nvme}"         # nvme (default: faster IOPS + native macOS TRIM -> ~11 GB base) or sata
NICE="${NICE:-10}"

# Systemd cgroup caps (applied to the installed unit; leave a value empty to omit that limit).
MEM_HIGH_MB="${MEM_HIGH_MB-$((RAM_MB + 512))}"
MEM_MAX_MB="${MEM_MAX_MB-$((RAM_MB + 1024))}"
MEM_SWAP_MAX_MB="${MEM_SWAP_MAX_MB-1024}"
CPU_QUOTA="${CPU_QUOTA-$((CPUS * 85))%}"
IO_WEIGHT="${IO_WEIGHT-50}"
OOM_SCORE_ADJUST="${OOM_SCORE_ADJUST-200}"

BIND_ADDR="${BIND_ADDR:-127.0.0.1}"  # host address for BlueBubbles + VNC; a tailnet IP is a good choice
BB_PORT="${BB_PORT:-1234}"           # host port forwarded to BlueBubbles (guest 1234)
VNC_PORT="${VNC_PORT:-5910}"         # must be 5900-5999 (QEMU display = port - 5900)
VNC_MODE="${VNC_MODE:-ondemand}"     # ondemand: VNC off in steady state (toggle with ./vm.sh vnc on|off); always: always listening
SSH_PORT="${SSH_PORT:-2222}"         # guest ssh, always bound to 127.0.0.1
PROV_PORT="${PROV_PORT:-8767}"       # install-time file server, 127.0.0.1 only (guest sees it as 10.0.2.2)
SERVER_URL="${SERVER_URL:-}"         # URL BlueBubbles advertises to clients; default http://BIND_ADDR:BB_PORT

GUEST_USER="${GUEST_USER:-imsg}"
GUEST_FULLNAME="${GUEST_FULLNAME:-iMessage}"
GUEST_TZ="${GUEST_TZ:-}"             # default: the host's time zone
SMBIOS_MODEL="${SMBIOS_MODEL:-iMacPro1,1}"
SIP="${SIP:-off}"                    # off lets firstboot grant BlueBubbles its privacy permissions without clicks
PRIVATE_API="${PRIVATE_API:-1}"      # 1 enables BlueBubbles Private API (tapbacks, typing, edits, unsends; requires SIP=off)
SNAPSHOT="${SNAPSHOT:-1}"            # keep a clean post-install base image; `./vm.sh reset` returns to it
COMPRESS_BASE="${COMPRESS_BASE:-1}"  # zstd-compress the read-only base.qcow2 (~27 GB -> ~21 GB)
TRIM_GUEST="${TRIM_GUEST:-1}"        # disable Spotlight, Time Machine, animations, Siri, Photos ML, audio spin & telemetry
INSTALL_TIMEOUT_MIN="${INSTALL_TIMEOUT_MIN:-150}"

# Pinned downloads (bump together with a test run).
OSXKVM_REPO="${OSXKVM_REPO:-https://github.com/kholia/OSX-KVM.git}"
OSXKVM_COMMIT="${OSXKVM_COMMIT:-4c378a4b5e0b219783683012bec680325eb40719}"
OPENCORE_VERSION="${OPENCORE_VERSION:-1.0.8}"
OPENCORE_SHA256="${OPENCORE_SHA256:-2011e8b7216ecb2645d97ea710df965947edd406846e92050b9bc4190be6d27b}"
BB_VERSION="${BB_VERSION:-1.9.12}"
BB_SHA256="${BB_SHA256:-7078ea4302b4df6ab4b236bdaea84440aabf95b2a07b281919fd0ef8822e958c}"

VMD="$STATE_DIR/vm"
DBD="$STATE_DIR/db"
DB_PATH="${DB_PATH:-$DBD/imessage.sqlite3}"
DB_HTTP_HOST="${DB_HTTP_HOST:-127.0.0.1}"
DB_HTTP_PORT="${DB_HTTP_PORT:-1235}"
DB_SYNC_INTERVAL="${DB_SYNC_INTERVAL:-2min}"
SECRETS="$STATE_DIR/secrets"
LOGS="$STATE_DIR/logs"
SHOTS="$STATE_DIR/shots"
PROGRESS="$STATE_DIR/progress"
SERVE="$STATE_DIR/serve"
EVENTS="$LOGS/guest-events.log"
QMP_SOCK="$VMD/qmp.sock"
QMP_TOOL="$VMD/qmp-tools.sock"
PIDFILE="$VMD/qemu.pid"
OSXKVM="$CACHE_DIR/OSX-KVM-${OSXKVM_COMMIT:0:12}"
MACOS_DIR="$CACHE_DIR/macos-$MACOS"
INSTALLER_IMG="$MACOS_DIR/BaseSystem.img"
BB_ZIP="$CACHE_DIR/BlueBubbles-$BB_VERSION-mac.zip"

DRY_RUN="${DRY_RUN:-0}"

if [[ -t 2 ]]; then C_B=$'\e[1m' C_R=$'\e[31m' C_Y=$'\e[33m' C_G=$'\e[32m' C_0=$'\e[0m'; else C_B='' C_R='' C_Y='' C_G='' C_0=''; fi
log()  { printf '%s %s\n' "$(date '+%H:%M:%S')" "$*" >&2; }
step() { printf '\n%s==> %s%s\n' "$C_B" "$*" "$C_0" >&2; }
ok()   { printf '%s %s%s%s\n' "$(date '+%H:%M:%S')" "$C_G" "$*" "$C_0" >&2; }
warn() { printf '%s %sWARN:%s %s\n' "$(date '+%H:%M:%S')" "$C_Y" "$C_0" "$*" >&2; }
die()  { printf '%s %sERROR:%s %s\n' "$(date '+%H:%M:%S')" "$C_R" "$C_0" "$*" >&2; exit 1; }

# run CMD...: execute, or print it under --dry-run.
run() { if [[ "$DRY_RUN" == 1 ]]; then printf '  [dry-run] %s\n' "$*" >&2; else "$@"; fi; }

have() { command -v "$1" >/dev/null 2>&1; }

boxctl() { python3 "$LIB/boxctl.py" "$@"; }

ensure_state_dirs() {
  umask 077
  mkdir -p "$STATE_DIR" "$VMD" "$DBD" "$SECRETS" "$LOGS" "$SHOTS" "$PROGRESS" "$SERVE" "$CACHE_DIR"
  chmod 700 "$STATE_DIR" "$DBD" "$SECRETS" "$SERVE"
}

# Refuse running host-state/unit creation as root unless ALLOW_ROOT=1:
# umask 077 + User=$(id -un) would leave state/, secrets/, QMP sockets and the service root-owned.
refuse_root() {
  local prog="${1:-./install.sh}"
  [[ $EUID -eq 0 && "${ALLOW_ROOT:-0}" != 1 ]] || return 0
  if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != root ]]; then
    die "do not run $prog with sudo; run it as your normal user ($SUDO_USER) — it invokes sudo only where needed, and running as root leaves $STATE_DIR and $VM_NAME.service root-owned (set ALLOW_ROOT=1 to override)"
  fi
  die "do not run $prog as root; run it as your normal user — it invokes sudo only where needed, and running as root leaves $STATE_DIR and $VM_NAME.service root-owned (set ALLOW_ROOT=1 to override)"
}

# Progress markers make install.sh resumable.
is_done() { [[ -f "$PROGRESS/$1" ]]; }
mark()    { [[ "$DRY_RUN" == 1 ]] || date -Is > "$PROGRESS/$1"; }
unmark()  { rm -f "$PROGRESS/$1"; }

# Address the host uses to reach the forwarded ports itself.
local_addr() { if [[ "$BIND_ADDR" == 0.0.0.0 ]]; then echo 127.0.0.1; else echo "$BIND_ADDR"; fi; }
local_url() {
  local addr
  addr="$(local_addr)"
  [[ "$addr" != *:* ]] || addr="[$addr]"
  printf 'http://%s:%s\n' "$addr" "$BB_PORT"
}
server_url() { echo "${SERVER_URL:-$(local_url)}"; }

# resolve_bind_addr SPEC: map loopback|tailscale|lan or an IP to a host bind address.
resolve_bind_addr() {
  local spec="$1" ip=""
  case "$spec" in
    loopback|localhost|local) echo "127.0.0.1" ;;
    tailscale|ts)
      if have tailscale; then ip="$(tailscale ip -4 2>/dev/null | head -1 || true)"; fi
      if [[ -z "$ip" ]] && have ip; then
        ip="$(ip -4 -o addr show dev tailscale0 2>/dev/null | awk '{sub(/\/.*/, "", $4); print $4; exit}')"
      fi
      [[ -n "$ip" ]] || die "could not find a Tailscale IPv4 address (is tailscaled connected?)"
      echo "$ip"
      ;;
    lan)
      if have ip; then
        ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')"
        if [[ -z "$ip" ]]; then
          ip="$(ip -4 -o addr show scope global 2>/dev/null | awk '$2 !~ /^(lo|tailscale|docker|br-|veth|virbr)/ {sub(/\/.*/, "", $4); print $4; exit}')"
        fi
      fi
      [[ -n "$ip" ]] || die "could not detect a LAN IPv4 address (pass an explicit IP with --bind <ip>)"
      echo "$ip"
      ;;
    *) echo "$spec" ;;
  esac
}

# Match the local address, not the peer or broadcast. Drain ip's output under pipefail.
bind_addr_assigned() {
  [[ "$1" == 127.0.0.1 || "$1" == 0.0.0.0 ]] && return 0
  ip -o addr show to "$1" 2>/dev/null | awk -v target="$1" '
    $3 == "inet" || $3 == "inet6" {
      sub(/\/.*/, "", $4)
      if ($4 == target) found = 1
    }
    END { exit !found }
  '
}

abs_path() {
  if [[ "$1" == /* ]]; then printf '%s\n' "$1"; else printf '%s\n' "$PWD/${1#./}"; fi
}

systemd_quote_env() {
  local s="$1"
  [[ "$s" != *$'\n'* ]] || die "systemd paths cannot contain newlines"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  printf '"%s"' "${s//%/%%}"
}

systemd_quote_exec() {
  systemd_quote_env "${1//\$/\$\$}"
}

# render_systemd_unit: print the systemd unit body for the current config.
render_systemd_unit() {
  local after="network-online.target" limits=""
  # Systemd splits Exec* and Environment on whitespace and expands % specifiers.
  local conf script state
  conf="$(abs_path "$BOX_CONF")"
  state="$(abs_path "$STATE_DIR")"
  [[ "$conf$BOX_DIR$state" != *$'\n'* ]] || die "systemd paths cannot contain newlines"
  script="$(systemd_quote_exec "$BOX_DIR/vm.sh")"
  systemctl cat tailscaled.service >/dev/null 2>&1 && after+=" tailscaled.service"
  [[ -n "$NICE" ]] && limits+=$'\n'"Nice=$NICE"
  [[ -n "$OOM_SCORE_ADJUST" ]] && limits+=$'\n'"OOMScoreAdjust=$OOM_SCORE_ADJUST"
  [[ -n "$MEM_HIGH_MB" ]] && limits+=$'\n'"MemoryHigh=${MEM_HIGH_MB}M"
  [[ -n "$MEM_MAX_MB" ]] && limits+=$'\n'"MemoryMax=${MEM_MAX_MB}M"
  [[ -n "$MEM_SWAP_MAX_MB" ]] && limits+=$'\n'"MemorySwapMax=${MEM_SWAP_MAX_MB}M"
  [[ -n "$CPU_QUOTA" ]] && limits+=$'\n'"CPUQuota=$CPU_QUOTA"
  [[ -n "$IO_WEIGHT" ]] && limits+=$'\n'"IOWeight=$IO_WEIGHT"
  cat <<EOF
[Unit]
Description=imessage-box macOS VM ($VM_NAME)
Wants=$after
After=$after

[Service]
Type=forking
User=$(id -un)
Group=$(id -gn)
Environment=$(systemd_quote_env "BOX_CONF=$conf")
Environment=$(systemd_quote_env "STATE_DIR=$state")
Environment=$(systemd_quote_env "VM_NAME=$VM_NAME")
ExecStart=$script start
ExecStop=$script stop 150
PIDFile=${state//%/%%}/vm/qemu.pid
TimeoutStartSec=300
TimeoutStopSec=200
Restart=on-failure
RestartSec=30
MemoryAccounting=yes
CPUAccounting=yes
IOAccounting=yes${limits}

[Install]
WantedBy=multi-user.target
EOF
}

# port_free ADDR PORT: returns 0 if nothing is listening on ADDR:PORT (or wildcard on PORT).
port_free() {
  # Consume the entire listing under pipefail. Scoped listeners can have
  # an interface suffix (e.g. 100.64.0.1%tailscale0:1234).
  have ss || return 0
  ss -Hltn "sport = :$2" 2>/dev/null | awk -v addr="$1" -v port="$2" '
    {
      host = $4
      if (!sub(":" port "$", "", host)) next
      gsub(/[][]/, "", host)
      sub(/%.*/, "", host)
      if (host == addr || host == "*" || host == "0.0.0.0" || host == "::" ||
          addr == "0.0.0.0" || addr == "::") busy = 1
    }
    END { exit busy }
  '
}

vm_pid() {
  local pid
  [[ -f "$PIDFILE" ]] || return 1
  pid="$(cat "$PIDFILE" 2>/dev/null)" || return 1
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null || return 1
  # Only ever treat our own qemu as "the VM".
  tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -F -- "-name $VM_NAME " >/dev/null || return 1
  echo "$pid"
}
vm_running() { vm_pid >/dev/null; }

# bb_api PATH: call the BlueBubbles REST API with the stored password (never on the command line).
bb_api() {
  curl -fsS -m 10 -G "$(local_url)/api/v1/${1:-ping}" \
    --data-urlencode "password@$SECRETS/bluebubbles-password"
}

# OpenSSH parses -o arguments a second time, including % expansions in file names.
guest_known_hosts="${SECRETS//%/%%}/guest_known_hosts"
if [[ "$guest_known_hosts" == *[[:space:]\"\\]* ]]; then
  guest_known_hosts="${guest_known_hosts//\\/\\\\}"
  guest_known_hosts="\"${guest_known_hosts//\"/\\\"}\""
fi
# bb_api_post PATH JSON_BODY: POST JSON to the BlueBubbles REST API using the stored password.
bb_api_post() {
  local path="${1:?missing api path}" body="${2:-{}}"
  python3 - "$SECRETS/bluebubbles-password" "http://$(local_addr):$BB_PORT/api/v1/$path" <<'EOF' | \
    curl -fsS -m 30 -K - -X POST -H 'Content-Type: application/json' --data-binary "$body"
import sys, urllib.parse
with open(sys.argv[1], encoding="utf-8") as f:
    pw = f.read().strip()
print(f'url = "{sys.argv[2]}?password={urllib.parse.quote(pw, safe="")}"')
EOF
}

# render_db_sync_service: print a oneshot systemd service that runs incremental DB sync.
render_db_sync_service() {
  local conf script
  conf="$(abs_path "$BOX_CONF")"
  script="$(systemd_quote_exec "$BOX_DIR/db.sh")"
  cat <<EOF
[Unit]
Description=imessage-box SQLite sync ($VM_NAME)
After=network-online.target $VM_NAME.service
Wants=$VM_NAME.service

[Service]
Type=oneshot
User=$(id -un)
Group=$(id -gn)
UMask=0077
Environment=$(systemd_quote_env "BOX_CONF=$conf")
ExecStart=$script sync
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
EOF
}

# render_db_sync_timer [INTERVAL]: print a systemd timer that triggers incremental DB sync.
render_db_sync_timer() {
  local interval="${1:-$DB_SYNC_INTERVAL}"
  cat <<EOF
[Unit]
Description=Periodic imessage-box SQLite sync ($VM_NAME)

[Timer]
OnBootSec=45s
OnUnitActiveSec=$interval
AccuracySec=15s
Persistent=true

[Install]
WantedBy=timers.target
EOF
}

# render_db_http_service: print a systemd service for the read-only local query HTTP API.
render_db_http_service() {
  local conf script host port
  conf="$(abs_path "$BOX_CONF")"
  script="$(systemd_quote_exec "$BOX_DIR/db.sh")"
  host="$(systemd_quote_exec "$DB_HTTP_HOST")"
  port="$(systemd_quote_exec "$DB_HTTP_PORT")"
  cat <<EOF
[Unit]
Description=imessage-box SQLite read-only HTTP API ($VM_NAME)
After=network-online.target $VM_NAME.service

[Service]
Type=simple
User=$(id -un)
Group=$(id -gn)
UMask=0077
Environment=$(systemd_quote_env "BOX_CONF=$conf")
ExecStart=$script serve --host $host --port $port
Restart=on-failure
RestartSec=10
Nice=10

[Install]
WantedBy=multi-user.target
EOF
}

GSSH=(ssh -i "$SECRETS/guest_ssh_ed25519" -p "$SSH_PORT" -o IdentitiesOnly=yes
  -o UserKnownHostsFile="$guest_known_hosts" -o StrictHostKeyChecking=accept-new
  -o ConnectTimeout=10 -o BatchMode=yes -o LogLevel=ERROR "$GUEST_USER@127.0.0.1")
guest_ssh() { "${GSSH[@]}" "$@"; }

# wait_event STEP TIMEOUT_S [FROM_LINE] [FAIL_REGEX]: wait for a guest report line after FROM_LINE.
# Returns 0 found, 1 timeout, 2 FAIL_REGEX seen. (The install server prints reports as they arrive.)
wait_event() {
  local rc=0 message
  # Guest reports are appended to one log. Read only the new bytes on each wake.
  message="$(python3 - "$EVENTS" "$1" "$2" "${3:-0}" "${4:-}" <<'PY'
import os, re, sys, time

path, step, timeout, skip, fail = sys.argv[1:]
skip = int(skip)
deadline = time.monotonic() + float(timeout)
failure = re.compile(fail) if fail else None
line_no = offset = 0
inode = None
while True:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        st = None
    if st and (st.st_ino != inode or st.st_size != offset):
        if st.st_ino != inode or st.st_size < offset:
            line_no = offset = 0
            inode = st.st_ino
        error = None
        with open(path, "rb") as log:
            log.seek(offset)
            for raw in log:
                if not raw.endswith(b"\n") and time.monotonic() < deadline:
                    break
                offset += len(raw)
                line_no += 1
                if line_no <= skip:
                    continue
                line = raw.decode(errors="replace").rstrip()
                event = line.partition(" ")[2].partition(" ")[0]
                if event == step:
                    sys.exit(0)
                if failure and failure.fullmatch(event):
                    error = line
        if error:
            print(error)
            sys.exit(2)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        sys.exit(1)
    time.sleep(min(0.25, remaining))
PY
)" || rc=$?
  if (( rc == 2 )); then warn "guest reported: $message"; fi
  return "$rc"
}
event_lines() { if [[ -f "$EVENTS" ]]; then wc -l < "$EVENTS"; else echo 0; fi; }
