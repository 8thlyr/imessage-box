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
    exit 1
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
VM_START_ERR="$STATE_DIR/vm-start-error.log"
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
      elif have python3; then
        ip="$(python3 - <<'PY' 2>/dev/null
import fcntl, os, re, socket, struct

def from_route():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("1.1.1.1", 80))
        addr = s.getsockname()[0]
        if addr and not addr.startswith("127.") and addr != "0.0.0.0":
            return addr
    except OSError:
        return ""
    finally:
        s.close()
    return ""

def from_ifaces():
    skip = re.compile(r"^(lo|tailscale|docker|br-|veth|virbr)")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for name in sorted(os.listdir("/sys/class/net")):
            if skip.match(name):
                continue
            try:
                ifreq = struct.pack("256s", name.encode("utf-8")[:15])
                addr = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, ifreq)[20:24])
                if not addr.startswith(("127.", "169.254.")) and addr != "0.0.0.0":
                    return addr
            except OSError:
                continue
    except OSError:
        return ""
    finally:
        s.close()
    return ""

print(from_route() or from_ifaces())
PY
)" || ip=""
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

_as_root() { if [[ $EUID -eq 0 ]]; then "$@"; else sudo "$@"; fi; }

# validate_unit_config: verify VM and systemd unit/cgroup settings before rendering or installing a unit.
validate_unit_config() {
  local bad=0 p pvar pval
  local vm_name_re='^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$'
  local port_re='^[1-9][0-9]{0,4}$'
  local vnc_port_re='^59[0-9]{2}$'
  local nice_re='^(0|-?[1-9][0-9]?)$'
  local oom_re='^(0|-?[1-9][0-9]{0,3})$'
  local pos_int_re='^[1-9][0-9]{0,8}$'
  local nonneg_int_re='^(0|[1-9][0-9]{0,8})$'
  local quota_re='^([1-9][0-9]*(\.[0-9]+)?|0\.[0-9]*[1-9][0-9]*)%$'
  local io_re='^[1-9][0-9]{0,4}$'

  if [[ "$VM_NAME" == *$'\n'* || ! "$VM_NAME" =~ $vm_name_re ]] || (( ${#VM_NAME} > 200 )); then
    warn "VM_NAME must start with a letter, digit or underscore and contain only letters, digits, '.', '_' or '-' (got $VM_NAME)"
    bad=1
  fi
  if [[ -z "$BIND_ADDR" || "$BIND_ADDR" == *[[:space:]]* ]]; then
    warn "BIND_ADDR must be a non-empty host address without whitespace (got $BIND_ADDR)"
    bad=1
  fi
  if [[ "$SERVER_URL" == *$'\n'* ]]; then
    warn "SERVER_URL cannot contain newlines"
    bad=1
  fi
  if [[ "$VNC_PORT" == *$'\n'* || ! "$VNC_PORT" =~ $vnc_port_re ]]; then
    warn "VNC_PORT must be 5900-5999 (got $VNC_PORT)"
    bad=1
  fi
  for p in "BB_PORT:$BB_PORT" "SSH_PORT:$SSH_PORT"; do
    pvar="${p%%:*}"
    pval="${p#*:}"
    if [[ "$pval" == *$'\n'* || ! "$pval" =~ $port_re ]] || (( pval > 65535 )); then
      warn "$pvar must be 1-65535 (got $pval)"
      bad=1
    fi
  done
  if [[ "$CPUS" == *$'\n'* || ! "$CPUS" =~ $pos_int_re ]] || (( CPUS < 1 )); then
    warn "CPUS must be >= 1 (got $CPUS)"
    bad=1
  fi
  if [[ "$RAM_MB" == *$'\n'* || ! "$RAM_MB" =~ $pos_int_re ]] || (( RAM_MB < 2048 )); then
    warn "RAM_MB must be >= 2048 (got $RAM_MB)"
    bad=1
  fi
  if [[ "$DISK_BUS" != sata && "$DISK_BUS" != nvme ]]; then
    warn "DISK_BUS must be sata or nvme (got $DISK_BUS)"
    bad=1
  fi
  if [[ "$VNC_MODE" != ondemand && "$VNC_MODE" != always ]]; then
    warn "VNC_MODE must be ondemand or always (got $VNC_MODE)"
    bad=1
  fi
  if [[ -n "$NICE" ]]; then
    if [[ ! "$NICE" =~ $nice_re ]] || (( NICE < -20 || NICE > 19 )); then
      warn "NICE must be an integer from -20 to 19 (got $NICE)"
      bad=1
    fi
  fi
  if [[ -n "$OOM_SCORE_ADJUST" ]]; then
    if [[ ! "$OOM_SCORE_ADJUST" =~ $oom_re ]] || (( OOM_SCORE_ADJUST < -1000 || OOM_SCORE_ADJUST > 1000 )); then
      warn "OOM_SCORE_ADJUST must be empty or an integer from -1000 to 1000 (got $OOM_SCORE_ADJUST)"
      bad=1
    fi
  fi
  if [[ -n "$MEM_HIGH_MB" && ! "$MEM_HIGH_MB" =~ $pos_int_re ]]; then
    warn "MEM_HIGH_MB must be empty or a positive integer in MiB (got $MEM_HIGH_MB)"
    bad=1
  fi
  if [[ -n "$MEM_MAX_MB" && ! "$MEM_MAX_MB" =~ $pos_int_re ]]; then
    warn "MEM_MAX_MB must be empty or a positive integer in MiB (got $MEM_MAX_MB)"
    bad=1
  fi
  if [[ -n "$MEM_SWAP_MAX_MB" && ! "$MEM_SWAP_MAX_MB" =~ $nonneg_int_re ]]; then
    warn "MEM_SWAP_MAX_MB must be empty or a non-negative integer in MiB (got $MEM_SWAP_MAX_MB)"
    bad=1
  fi
  if [[ -n "$CPU_QUOTA" && ! "$CPU_QUOTA" =~ $quota_re ]]; then
    warn "CPU_QUOTA must be empty or a positive percentage like 150% (got $CPU_QUOTA)"
    bad=1
  fi
  if [[ -n "$IO_WEIGHT" ]]; then
    if [[ ! "$IO_WEIGHT" =~ $io_re ]] || (( IO_WEIGHT < 1 || IO_WEIGHT > 10000 )); then
      warn "IO_WEIGHT must be empty or an integer from 1 to 10000 (got $IO_WEIGHT)"
      bad=1
    fi
  fi
  return "$bad"
}

# render_systemd_unit: print the systemd unit body for the current config.
render_systemd_unit() {
  validate_unit_config || return 1
  local after="network-online.target" limits=""
  # Systemd splits Exec* and Environment on whitespace and expands % specifiers.
  local conf script state
  conf="$(abs_path "$BOX_CONF")"
  state="$(abs_path "$STATE_DIR")"
  [[ "$conf$BOX_DIR$state" != *$'\n'* ]] || die "systemd paths cannot contain newlines"
  script="$(systemd_quote_exec "$BOX_DIR/vm.sh")"
  have systemctl && systemctl cat tailscaled.service >/dev/null 2>&1 && after+=" tailscaled.service"
  [[ -n "$NICE" ]] && limits+=$'\n'"Nice=$NICE"
  [[ -n "$OOM_SCORE_ADJUST" ]] && limits+=$'\n'"OOMScoreAdjust=$OOM_SCORE_ADJUST"
  [[ -n "$MEM_HIGH_MB" ]] && limits+=$'\n'"MemoryHigh=${MEM_HIGH_MB}M"
  [[ -n "$MEM_MAX_MB" ]] && limits+=$'\n'"MemoryMax=${MEM_MAX_MB}M"
  [[ -n "$MEM_SWAP_MAX_MB" ]] && limits+=$'\n'"MemorySwapMax=${MEM_SWAP_MAX_MB}M"
  [[ -n "$CPU_QUOTA" ]] && limits+=$'\n'"CPUQuota=$CPU_QUOTA"
  [[ -n "$IO_WEIGHT" ]] && limits+=$'\n'"IOWeight=$IO_WEIGHT"
  cat <<EOF
# VM config: BIND_ADDR=$BIND_ADDR BB_PORT=$BB_PORT SSH_PORT=$SSH_PORT VNC_PORT=$VNC_PORT VNC_MODE=$VNC_MODE CPUS=$CPUS RAM_MB=$RAM_MB DISK_BUS=$DISK_BUS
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

_rollback_systemd_unit() {
  local unit="$1" had_unit="$2" unit_changed="$3" backup="$4" was_active="$5" was_enabled="$6" restart_service="$7" on_rollback="${8:-}"
  if (( restart_service )); then
    _as_root systemctl stop "$VM_NAME.service" 2>/dev/null || true
    if (( ! was_enabled )); then
      _as_root systemctl disable "$VM_NAME.service" 2>/dev/null || true
    fi
  fi
  if [[ -n "$on_rollback" ]]; then
    "$on_rollback" || true
  fi
  if (( unit_changed )); then
    if (( had_unit )) && [[ -n "$backup" && -f "$backup" ]]; then
      if ! (umask 022; _as_root tee "$unit" >/dev/null < "$backup") 2>/dev/null \
        || ! _as_root chmod 644 "$unit" 2>/dev/null; then
        warn "failed to restore $unit during rollback"
      fi
    else
      _as_root rm -f "$unit" 2>/dev/null || warn "failed to remove $unit during rollback"
    fi
    _as_root systemctl daemon-reload 2>/dev/null || true
  fi
  if (( restart_service )); then
    _as_root systemctl reset-failed "$VM_NAME.service" 2>/dev/null || true
    if (( was_active )); then
      if _as_root systemctl start "$VM_NAME.service" 2>/dev/null; then
        warn "rolled back $unit and restored $VM_NAME.service"
      else
        warn "rolled back $unit, but failed to restore $VM_NAME.service"
      fi
    fi
  fi
  if [[ -n "$backup" ]]; then
    rm -f "$backup"
  fi
}

# apply_systemd_unit MODE [ON_ROLLBACK]: validate, write, verify and reload/restart $VM_NAME.service,
# rolling back the unit file and restoring the previous service if systemd reload or restart fails.
# MODE is "install" (enable + start if inactive; enable + restart if active & changed) or
# "apply" (update unit; restart if active; never start a stopped service).
apply_systemd_unit() {
  local mode="${1:?missing mode}"
  local on_rollback="${2:-}"
  local unit="/etc/systemd/system/$VM_NAME.service"
  local body cur_unit="" backup="" had_unit=0 unit_changed=0 was_active=0 was_enabled=0 need_restart=0
  local enabled_state="" load_state=""

  if ! validate_unit_config; then
    if [[ -n "$on_rollback" ]]; then "$on_rollback" || true; fi
    die "invalid systemd unit/cgroup configuration in $BOX_CONF"
  fi
  if ! body="$(render_systemd_unit)"; then
    if [[ -n "$on_rollback" ]]; then "$on_rollback" || true; fi
    die "could not render systemd unit"
  fi

  if [[ -e "$unit" ]]; then
    had_unit=1
    backup="$(mktemp)"
    if [[ -r "$unit" ]]; then
      if ! cat "$unit" > "$backup" 2>/dev/null; then
        rm -f "$backup"
        if [[ -n "$on_rollback" ]]; then "$on_rollback" || true; fi
        die "could not back up $unit"
      fi
    else
      if ! _as_root cat "$unit" > "$backup" 2>/dev/null; then
        rm -f "$backup"
        if [[ -n "$on_rollback" ]]; then "$on_rollback" || true; fi
        die "could not read $unit via sudo"
      fi
    fi
    cur_unit="$(cat "$backup" 2>/dev/null || true)"
  fi

  if systemctl is-active --quiet "$VM_NAME.service" 2>/dev/null; then
    was_active=1
  fi
  enabled_state="$(systemctl is-enabled "$VM_NAME.service" 2>/dev/null || true)"
  if [[ "$enabled_state" == enabled || "$enabled_state" == enabled-runtime ]]; then
    was_enabled=1
  fi

  if [[ ! -e "$unit" || "$cur_unit" != "$body" || ! -r "$unit" ]]; then
    unit_changed=1
  fi

  if (( unit_changed )); then
    if ! (umask 022; _as_root tee "$unit" >/dev/null <<<"$body") \
      || ! _as_root chmod 644 "$unit"; then
      _rollback_systemd_unit "$unit" "$had_unit" "$unit_changed" "$backup" "$was_active" "$was_enabled" 0 "$on_rollback"
      if [[ "$mode" == install ]]; then
        die "could not write $unit via sudo (re-run from a shell with sudo access, or pass --no-service)"
      fi
      die "could not write $unit"
    fi
    if ! _as_root systemctl daemon-reload; then
      _rollback_systemd_unit "$unit" "$had_unit" "$unit_changed" "$backup" "$was_active" "$was_enabled" 0 "$on_rollback"
      die "systemctl daemon-reload failed; rolled back $unit"
    fi
  fi

  load_state="$(systemctl show -p LoadState --value "$VM_NAME.service" 2>/dev/null || true)"
  if [[ "$load_state" != loaded ]]; then
    _rollback_systemd_unit "$unit" "$had_unit" "$unit_changed" "$backup" "$was_active" "$was_enabled" 0 "$on_rollback"
    die "systemd rejected $unit (LoadState=${load_state:-unknown}); rolled back"
  fi

  if [[ "$mode" == apply ]]; then
    if (( unit_changed )); then
      ok "updated $unit from $BOX_CONF"
    else
      ok "$unit already matches $BOX_CONF"
    fi
  fi

  if [[ "$mode" == install ]]; then
    if (( ! was_active )); then
      "$BOX_DIR/vm.sh" stop >/dev/null 2>&1 || true   # a VM started outside systemd
      if ! _as_root systemctl enable --quiet "$VM_NAME.service"; then
        _rollback_systemd_unit "$unit" "$had_unit" "$unit_changed" "$backup" "$was_active" "$was_enabled" 1 "$on_rollback"
        die "could not enable $VM_NAME.service (see: systemctl status $VM_NAME.service)"
      fi
      if ! _as_root systemctl start "$VM_NAME.service"; then
        _rollback_systemd_unit "$unit" "$had_unit" "$unit_changed" "$backup" "$was_active" "$was_enabled" 1 "$on_rollback"
        die "failed to start $VM_NAME.service (see: journalctl -xeu $VM_NAME.service)"
      fi
    else
      if ! _as_root systemctl enable --quiet "$VM_NAME.service"; then
        _rollback_systemd_unit "$unit" "$had_unit" "$unit_changed" "$backup" "$was_active" "$was_enabled" 0 "$on_rollback"
        die "could not enable $VM_NAME.service (see: systemctl status $VM_NAME.service)"
      fi
      if (( unit_changed )) || ! vm_runtime_matches; then
        need_restart=1
      fi
      if (( need_restart )); then
        log "restarting $VM_NAME.service to apply updated configuration"
        if ! _as_root systemctl restart "$VM_NAME.service"; then
          _rollback_systemd_unit "$unit" "$had_unit" "$unit_changed" "$backup" "$was_active" "$was_enabled" 1 "$on_rollback"
          die "failed to restart $VM_NAME.service with updated configuration"
        fi
        ok "$VM_NAME.service restarted"
      fi
    fi
    if [[ -n "$backup" ]]; then rm -f "$backup"; fi
    ok "$VM_NAME.service enabled and running (starts with the host)"
    return 0
  fi

  if (( was_active )); then
    log "restarting $VM_NAME.service to apply changes"
    if ! _as_root systemctl restart "$VM_NAME.service"; then
      _rollback_systemd_unit "$unit" "$had_unit" "$unit_changed" "$backup" "$was_active" "$was_enabled" 1 "$on_rollback"
      die "failed to restart $VM_NAME.service with updated configuration"
    fi
    ok "$VM_NAME.service restarted"
  fi
  if [[ -n "$backup" ]]; then rm -f "$backup"; fi
  return 0
}

# port_free ADDR PORT [IGNORE_ADDR]: returns 0 if nothing is listening on ADDR:PORT
# (or wildcard on PORT), ignoring one listener matching IGNORE_ADDR:PORT (e.g. the running VM).
port_free() {
  # Consume the entire listing under pipefail. Scoped listeners can have
  # an interface suffix (e.g. 100.64.0.1%tailscale0:1234).
  have ss || return 0
  ss -Hltn "sport = :$2" 2>/dev/null | awk -v addr="$1" -v port="$2" -v ignore="${3:-}" '
    BEGIN {
      gsub(/[][]/, "", addr)
      gsub(/[][]/, "", ignore)
    }
    {
      host = $4
      if (!sub(":" port "$", "", host)) next
      gsub(/[][]/, "", host)
      sub(/%.*/, "", host)
      if (ignore != "" && !ignored &&
          (host == ignore || (ignore == "0.0.0.0" && host == "*") || (ignore == "::" && host == "*"))) {
        ignored = 1
        next
      }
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

# vm_runtime_ports: print "<bb_addr> <bb_port> <ssh_port> <vnc_addr> <vnc_port>" for the running VM,
# using "-" for any field not present on the QEMU command line.
vm_runtime_ports() {
  local pid cmdline
  pid="$(vm_pid)" || return 1
  [[ -r "/proc/$pid/cmdline" ]] || return 1
  cmdline="$(tr '\0' '\n' < "/proc/$pid/cmdline" 2>/dev/null)" || return 1
  awk '
    BEGIN { bb_addr = "-"; bb_port = "-"; ssh_port = "-"; vnc_addr = "-"; vnc_port = "-" }
    prev == "-netdev" {
      if (match($0, /hostfwd=tcp:[^,]+:[0-9]+-:1234(,|$)/)) {
        s = substr($0, RSTART, RLENGTH)
        sub(/^hostfwd=tcp:/, "", s)
        sub(/-:1234,?$/, "", s)
        i = match(s, /:[0-9]+$/)
        if (i) {
          bb_addr = substr(s, 1, i - 1)
          gsub(/[][]/, "", bb_addr)
          bb_port = substr(s, i + 1)
        }
      }
      if (match($0, /hostfwd=tcp:[^,]+:[0-9]+-:22(,|$)/)) {
        s = substr($0, RSTART, RLENGTH)
        sub(/^hostfwd=tcp:/, "", s)
        sub(/-:22,?$/, "", s)
        i = match(s, /:[0-9]+$/)
        if (i) { ssh_port = substr(s, i + 1) }
      }
    }
    prev == "-vnc" && $0 !~ /^none(,|$)/ {
      s = $0
      sub(/,.*/, "", s)
      i = match(s, /:[0-9]+$/)
      if (i) {
        vnc_addr = substr(s, 1, i - 1)
        gsub(/[][]/, "", vnc_addr)
        vnc_port = 5900 + substr(s, i + 1)
      }
    }
    { prev = $0 }
    END { print bb_addr, bb_port, ssh_port, vnc_addr, vnc_port }
  ' <<<"$cmdline"
}

# vm_runtime_matches: returns 0 if the running VM matches current steady-state runtime config.
vm_runtime_matches() {
  local pid cmdline
  pid="$(vm_pid)" || return 0
  [[ -r "/proc/$pid/cmdline" ]] || return 0
  cmdline="$(tr '\0' '\n' < "/proc/$pid/cmdline" 2>/dev/null)" || return 0
  [[ -n "$cmdline" ]] || return 0
  grep -Fxq -- "user,id=net0,hostfwd=tcp:$BIND_ADDR:$BB_PORT-:1234,hostfwd=tcp:127.0.0.1:$SSH_PORT-:22" <<<"$cmdline" || return 1
  awk -v ram="$RAM_MB" 'prev == "-m" && $0 == ram { found = 1 } { prev = $0 } END { exit !found }' <<<"$cmdline" || return 1
  awk -v smp="$CPUS,cores=$CPUS,sockets=1,threads=1" 'prev == "-smp" && $0 == smp { found = 1 } { prev = $0 } END { exit !found }' <<<"$cmdline" || return 1
  awk 'BEGIN { unsafe = 0 } prev == "-drive" && /(^|,)cache=unsafe(,|$)/ { unsafe = 1 } { prev = $0 } END { exit unsafe }' <<<"$cmdline" || return 1
  return 0
}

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

# _bb_live_server_address: print BlueBubbles' reported server_address from /api/v1/server/info.
# Returns 0 if server/info includes a string server_address, 2 if server/info succeeded without
# server_address, or 1 if server/info was unreachable or invalid.
_bb_live_server_address() {
  local info
  info="$(bb_api server/info 2>/dev/null || true)"
  [[ -n "$info" ]] || return 1
  python3 - "$info" <<'PY'
import json, sys
try:
    payload = json.loads(sys.argv[1])
except json.JSONDecodeError:
    sys.exit(1)
d = payload.get("data") if isinstance(payload, dict) else None
if not isinstance(d, dict):
    sys.exit(1)
addr = d.get("server_address")
if isinstance(addr, str):
    print(addr)
    sys.exit(0)
sys.exit(2)
PY
}

# sync_guest_server_address [WAIT_S]: wait for BlueBubbles to finish booting, ensure its
# guest config.db server_address matches $(server_url), and verify the live server responds.
sync_guest_server_address() {
  local wait_s="${1:-180}"
  local url sq_url rc=0 i tries ssh_tries ssh_ready=0 bb_up=0 live_rc=0 live_url="" force_restart=0
  url="$(server_url)"
  [[ "$url" != *$'\n'* ]] || die "SERVER_URL cannot contain newlines"
  vm_running || return 0
  if [[ ! -r "$SECRETS/guest_ssh_ed25519" ]]; then
    warn "guest SSH key missing ($SECRETS/guest_ssh_ed25519); skipping BlueBubbles server_address sync"
    return 0
  fi
  if [[ ! -r "$SECRETS/bluebubbles-password" ]]; then
    warn "BlueBubbles password missing ($SECRETS/bluebubbles-password); cannot verify BlueBubbles"
    return 1
  fi
  tries=$(( (wait_s + 1) / 2 ))
  if (( tries < 1 )); then tries=1; fi
  # Wait for BlueBubbles to finish booting before touching config.db over SSH: macOS sshd
  # starts before loginwindow finishes auto-login and launches the Aqua LaunchAgent.
  if bb_api ping 2>/dev/null | grep -q pong; then
    bb_up=1
  else
    log "waiting for the VM to boot and BlueBubbles to answer"
    for ((i = 0; i < tries; i++)); do
      sleep 2
      vm_running || break
      if bb_api ping 2>/dev/null | grep -q pong; then
        bb_up=1
        break
      fi
    done
  fi
  if (( ! bb_up )); then
    warn "BlueBubbles is not answering on $(local_addr):$BB_PORT; could not update server_address to $url"
    return 1
  fi
  live_rc=0
  live_url="$(_bb_live_server_address)" || live_rc=$?
  if (( live_rc == 0 )) && [[ "$live_url" != "$url" ]]; then
    force_restart=1
  fi
  ssh_tries=$(( tries < 30 ? tries : 30 ))
  for ((i = 0; i < ssh_tries; i++)); do
    if timeout 10 "${GSSH[@]}" true >/dev/null 2>&1; then
      ssh_ready=1
      break
    fi
    vm_running || break
    sleep 2
  done
  if (( ! ssh_ready )); then
    warn "guest SSH not reachable on 127.0.0.1:$SSH_PORT; could not update BlueBubbles server_address to $url"
    return 1
  fi
  sq_url="$(python3 -c 'import shlex, sys; print(shlex.quote(sys.argv[1]))' "$url")"
  guest_ssh "bash -s -- $sq_url $force_restart" <<'EOF' || rc=$?
set -eu
url="$1"
force_restart="${2:-0}"
DB="$HOME/Library/Application Support/bluebubbles-server/config.db"
[ -f "$DB" ] || exit 2
cur="$(sqlite3 -cmd ".timeout 5000" "$DB" "SELECT value FROM config WHERE name='server_address' LIMIT 1;")"
if [ "$cur" = "$url" ] && [ "$force_restart" != 1 ]; then
  exit 0
fi
osascript -e 'quit app "BlueBubbles"' >/dev/null 2>&1 || true
sleep 2
pkill -f BlueBubbles.app 2>/dev/null || true
sleep 1
if [ "$cur" != "$url" ]; then
  esc="$(printf '%s' "$url" | sed "s/'/''/g")"
  sqlite3 -cmd ".timeout 5000" "$DB" "UPDATE config SET value='$esc' WHERE name='server_address'; INSERT INTO config (name, value) SELECT 'server_address', '$esc' WHERE NOT EXISTS (SELECT 1 FROM config WHERE name='server_address');"
fi
open -g -a /Applications/BlueBubbles.app
exit 10
EOF
  case "$rc" in
    0)
      log "BlueBubbles server_address already matches $url"
      return 0
      ;;
    10)
      local bb_ready=0
      for ((i = 0; i < 30; i++)); do
        if bb_api ping 2>/dev/null | grep -q pong; then
          live_rc=0
          live_url="$(_bb_live_server_address)" || live_rc=$?
          if (( live_rc == 2 )) || { (( live_rc == 0 )) && [[ "$live_url" == "$url" ]]; }; then
            bb_ready=1
            break
          fi
        fi
        vm_running || break
        sleep 2
      done
      if (( ! bb_ready )); then
        if (( live_rc == 0 )) && [[ "$live_url" != "$url" ]]; then
          warn "BlueBubbles is still reporting server_address '${live_url:-<empty>}' instead of '$url'"
        else
          warn "updated BlueBubbles server_address to $url, but BlueBubbles is not answering on $(local_addr):$BB_PORT"
        fi
        return 1
      fi
      ok "updated BlueBubbles server_address to $url"
      return 0
      ;;
    2)
      warn "BlueBubbles config.db not found in guest; skipping server_address update"
      return 0
      ;;
    *)
      warn "failed to update BlueBubbles server_address in guest (exit $rc)"
      return 1
      ;;
  esac
}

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
